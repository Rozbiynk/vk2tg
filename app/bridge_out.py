"""Telegram → ВК и MAX: ответы владельца из темы уходят в диалог ВК (или чат MAX — через MaxOut).

Перед messages.send строка с random_id уже записана в msg_map — VK-поток по ней узнаёт эхо и не пересылает
его обратно. random_id выводится из id сообщения в Telegram: если апдейт обработается повторно (сбой
до сохранения offset), ВК не отправит сообщение второй раз.
"""
import html
import logging
import re
import time

from . import formatting as F
from . import reactions as R
from .health import ago
from .tg_client import DOWNLOAD_LIMIT, TgError, TgNetError, ThreadNotFound
from .vk_client import CaptchaNeeded, TokenInvalid, VkError, VkNetError

log = logging.getLogger('bridge_out')

NOT_BOUND = 'Эта тема не привязана к диалогу ВК или MAX'
HELP = ('Пишите в тему — сообщение уйдёт в этот диалог ВК или MAX; ответ свайпом — ответом.\n'
        '/status — состояние моста\n/mute, /unmute — не пересылать / снова пересылать этот чат '
        '(или просто закройте / откройте тему)')


class Unsupported(Exception):
    pass


def random_id_for(chat_id, tg_message_id):
    """Детерминированный int32 > 0 для пары (чат, сообщение)."""
    return (tg_message_id * 2654435761 + abs(chat_id)) % 2147483647 + 1


def parse_command(text, bot_username=None):
    m = re.match(r'^/([A-Za-z_]+)(?:@(\w+))?(?:\s+(.*))?$', (text or '').strip(), re.S)
    if not m:
        return None, None
    if m.group(2) and bot_username and m.group(2).lower() != bot_username.lower():
        return None, None
    return m.group(1).lower(), (m.group(3) or '').strip()


class BridgeOut:
    def __init__(self, cfg, db, vk, tg, health=None, max_out=None):
        self.cfg, self.db, self.vk, self.tg, self.health = cfg, db, vk, tg, health
        self.max_out = max_out
        self.chat_id = cfg.tg_chat_id
        self.pending = {}   # thread_id -> ожидающая капча
        self._bot = None

    def bot_username(self):
        if self._bot is None:
            try:
                self._bot = self.tg.get_me().get('username') or ''
            except Exception:
                return None
        return self._bot

    # --- вход ---
    def handle_update(self, u):
        if u.get('message_reaction'):
            self.handle_reaction(u['message_reaction'])
            return
        msg, edited = u.get('message'), False
        if msg is None:
            msg, edited = u.get('edited_message'), True
        if not msg or (msg.get('chat') or {}).get('id') != self.chat_id:
            return
        thread = msg.get('message_thread_id') if msg.get('is_topic_message') else None
        chat = self.db.chat_by_thread(thread)
        mchat = None if chat else self.db.max_chat_by_thread(thread)

        if 'forum_topic_closed' in msg or 'forum_topic_reopened' in msg:
            closed = 'forum_topic_closed' in msg
            if chat and (chat['status'] == 'active') == closed:
                self.db.set_status(chat['peer_id'], 'muted' if closed else 'active')
                log.info('peer %s: %s (topic %s)', chat['peer_id'], 'muted' if closed else 'active',
                         'closed' if closed else 'reopened')
            elif mchat and (mchat['status'] == 'active') == closed:
                self.db.max_set_status(mchat['chat_id'], 'muted' if closed else 'active')
                log.info('max chat %s: %s (topic %s)', mchat['chat_id'], 'muted' if closed else 'active',
                         'closed' if closed else 'reopened')
            return

        frm = msg.get('from') or {}
        if frm.get('is_bot') or frm.get('id') != self.cfg.owner_tg_id:
            return
        if edited:
            if chat or mchat:
                self._reply(msg, f'Редактирование не переносится в {"ВК" if chat else "MAX"}')
            return

        text = msg.get('text') or msg.get('caption') or ''
        cmd, arg = parse_command(msg.get('text'), self.bot_username())
        if cmd == 'status':
            self._reply(msg, self.status_text(), html_mode=True)
            return
        if cmd in ('help', 'start'):
            self._reply(msg, HELP)
            return
        if cmd in ('mute', 'unmute'):
            if mchat:
                self._mute_max(msg, mchat, cmd == 'mute')
            else:
                self._mute(msg, chat, cmd == 'mute')
            return
        if cmd == 'captcha':
            self._captcha_answer(msg, thread, arg)
            return

        if not chat and not mchat:
            if text or _media_kind(msg):
                self._reply(msg, NOT_BOUND)
            return
        if not text and not _media_kind(msg):
            return   # служебное (закрепление, переименование темы и т. п.)
        if mchat:
            if not self.max_out:
                self._reply(msg, '⚠️ MAX в мосте выключен (нет MAX_PHONE) — сообщение не отправлено')
                return
            self.max_out.send(mchat, msg, text, self._reply, self._react)
            return
        self._send(chat, msg, text)

    def _react(self, msg):
        try:
            self.tg.react(self.chat_id, msg['message_id'], R.SENT)
        except (TgError, TgNetError) as e:
            log.warning('reaction failed: %s', e)

    # --- реакции владельца → ВК / MAX ---
    def handle_reaction(self, r):
        if (r.get('chat') or {}).get('id') != self.chat_id or (r.get('user') or {}).get('id') != self.cfg.owner_tg_id:
            return
        emoji, had = R.chosen(r.get('old_reaction'), r.get('new_reaction'))
        if not emoji and not had:
            return   # только кастомные / платные реакции — переносить нечего
        mid = r['message_id']
        row = self.db.msg_by_tg(mid)
        if row and row['vk_cmid']:
            self._vk_reaction(row, mid, emoji)
            return
        mrow = self.db.max_msg_by_tg(mid)
        if mrow and mrow['max_id'] and self.max_out:
            err = self.max_out.react(mrow, emoji)
            if err:
                self._notice(self.db.max_chat(mrow['chat_id']), mid, err)

    def _vk_reaction(self, row, mid, emoji):
        peer, cmid = row['peer_id'], row['vk_cmid']
        try:
            if emoji:
                rid = R.tg_to_vk(emoji)
                if not rid:
                    self._notice(self.db.get_chat(peer), mid, f'В ВК нет реакции {emoji}')
                    return
                self.vk.send_reaction(peer, cmid, rid)
            else:
                self.vk.delete_reaction(peer, cmid)
        except (VkError, VkNetError) as e:
            log.warning('peer %s cmid %s: reaction not sent: %s', peer, cmid, e)
            self._notice(self.db.get_chat(peer), mid, f'⚠️ Реакция не ушла в ВК: {e}')
            return
        log.info('tg %s -> peer %s cmid %s: reaction %s', mid, peer, cmid, 'set' if emoji else 'removed')

    def _notice(self, chat, reply_to, text):
        """Короткое пояснение в тему ответом на сообщение (у message_reaction нет темы — берём из БД)."""
        try:
            self.tg.send_message(self.chat_id, F.esc(text), chat['thread_id'] if chat else None,
                                 reply_to=reply_to, silent=True, preview=False)
        except TgError as e:
            log.warning('notice failed: %s', e)

    # --- отправка в ВК ---
    def _send(self, chat, msg, text):
        peer = chat['peer_id']
        try:
            attachments = self._attachments(peer, msg)
        except Unsupported as e:
            self._reply(msg, str(e))
            return
        except (TgError, VkError, VkNetError, IOError) as e:
            self._fail(msg, e)
            return

        forward = reply_to = None
        r = msg.get('reply_to_message')
        # в теме каждое сообщение — «ответ» на её первое (служебное) сообщение; это не ответ
        if r and r.get('message_id') != msg.get('message_thread_id'):
            row = self.db.msg_by_tg(r['message_id'])
            if row and row['peer_id'] == peer:
                if row['vk_cmid']:
                    forward = {'peer_id': peer, 'conversation_message_ids': [row['vk_cmid']], 'is_reply': True}
                if row['vk_message_id']:
                    reply_to = row['vk_message_id']

        rid = random_id_for(self.chat_id, msg['message_id'])
        row_id = self.db.add_msg(peer, 'out', vk_random_id=rid, tg_ids=[msg['message_id']])
        args = dict(peer_id=peer, text=text, random_id=rid, attachment=attachments)
        self._try_send(msg, row_id, args, forward, reply_to)

    def _try_send(self, msg, row_id, args, forward=None, reply_to=None, captcha=None):
        peer = args['peer_id']
        captcha = captcha or {}
        try:
            try:
                vk_id = self.vk.send(**args, forward=forward, reply_to=None if forward else reply_to, **captcha)
            except (CaptchaNeeded, TokenInvalid):
                raise
            except VkError as e:
                if not (forward and reply_to):
                    raise
                # ответ через forward не принят — пробуем reply_to
                log.info('peer %s: forward reply rejected (%s), retry with reply_to', peer, e.code)
                vk_id = self.vk.send(**args, reply_to=reply_to, **captcha)
        except CaptchaNeeded as c:
            self._ask_captcha(msg, row_id, args, forward, reply_to, c)
            return
        except (VkError, VkNetError) as e:
            self.db.delete_msg(row_id)
            self._fail(msg, e)
            return
        if vk_id:
            self.db.attach_vk(row_id, vk_id)
        log.info('tg %s -> peer %s: sent (vk %s)', msg['message_id'], peer, vk_id)
        try:
            self.tg.react(self.chat_id, msg['message_id'], R.SENT)
        except (TgError, TgNetError) as e:
            log.warning('reaction failed: %s', e)
        if self.cfg.mark_read_on_reply:
            try:
                self.vk.mark_read(peer)
            except (VkError, VkNetError) as e:
                log.warning('peer %s: markAsRead failed: %s', peer, e)

    def _attachments(self, peer, msg):
        kind = _media_kind(msg)
        if not kind:
            return []
        if kind == 'sticker':
            raise Unsupported('Стикеры не переносятся в ВК')
        if kind == 'photo':
            ph = max(msg['photo'], key=lambda p: (p.get('file_size') or 0, p.get('width', 0) * p.get('height', 0)))
            return [self.vk.upload_photo(peer, 'photo.jpg', self._tg_file(ph))]
        obj = msg[kind]
        if kind == 'voice':
            return [self.vk.upload_doc(peer, 'voice.ogg', self._tg_file(obj), kind='audio_message')]
        default = {'document': 'file', 'video': 'video.mp4', 'animation': 'animation.mp4',
                   'audio': 'audio.mp3', 'video_note': 'video.mp4'}[kind]
        name = obj.get('file_name') or default
        return [self.vk.upload_doc(peer, name, self._tg_file(obj))]

    def _tg_file(self, obj):
        if (obj.get('file_size') or 0) > DOWNLOAD_LIMIT:
            raise Unsupported('Файл больше 20 МБ — бот Telegram не может его скачать')
        f = self.tg.get_file(obj['file_id'])
        return self.tg.download(f['file_path'])

    # --- капча ВК ---
    def _ask_captcha(self, msg, row_id, args, forward, reply_to, c):
        thread = msg.get('message_thread_id')
        log.info('peer %s: captcha requested', args['peer_id'])
        if not c.sid or not c.img:
            self.db.delete_msg(row_id)
            link = f'\n<a href="{html.escape(c.redirect_uri)}">Пройти проверку</a>' if c.redirect_uri else ''
            self._reply(msg, f'⚠️ ВК просит проверку «я не робот».{link}\nПосле неё отправьте сообщение ещё раз.',
                        html_mode=True)
            return
        self.pending[thread] = dict(msg=msg, row_id=row_id, args=args, forward=forward, reply_to=reply_to, sid=c.sid)
        caption = 'ВК просит капчу. Ответьте: <code>/captcha КОД</code>'
        try:
            img = self.vk.download(c.img, 1024 * 1024)
            self.tg.send_media('photo', self.chat_id, ('captcha.jpg', img), thread, caption,
                               reply_to=msg['message_id'])
        except (TgError, IOError) as e:
            log.warning('captcha image failed: %s', type(e).__name__)
            self._reply(msg, f'ВК просит капчу: <a href="{html.escape(c.img)}">картинка</a>. '
                             f'Ответьте: <code>/captcha КОД</code>', html_mode=True)

    def _captcha_answer(self, msg, thread, code):
        p = self.pending.get(thread)
        if not p:
            self._reply(msg, 'Сейчас капча не нужна')
            return
        if not code:
            self._reply(msg, 'Напишите код: /captcha КОД')
            return
        del self.pending[thread]
        self._try_send(p['msg'], p['row_id'], p['args'], p['forward'], p['reply_to'],
                       captcha={'captcha_sid': p['sid'], 'captcha_key': code})

    # --- команды ---
    def _mute(self, msg, chat, mute):
        if not chat:
            self._reply(msg, NOT_BOUND)
            return
        peer = chat['peer_id']
        if mute:
            self.db.set_status(peer, 'muted')
            self._reply(msg, '🔕 Чат заглушён: сообщения из него не пересылаются. /unmute — вернуть')
            try:
                self.tg.close_topic(self.chat_id, chat['thread_id'])
            except (TgError, TgNetError) as e:
                log.warning('close topic failed: %s', e)
        else:
            self.db.set_status(peer, 'active')
            try:
                self.tg.reopen_topic(self.chat_id, chat['thread_id'])
            except (TgError, TgNetError) as e:
                log.warning('reopen topic failed: %s', e)
            self._reply(msg, '🔔 Снова пересылаю сообщения из этого чата')
        log.info('peer %s: %s by command', peer, 'muted' if mute else 'active')

    def _mute_max(self, msg, mchat, mute):
        cid = mchat['chat_id']
        self.db.max_set_status(cid, 'muted' if mute else 'active')
        try:
            if mute:
                self.tg.close_topic(self.chat_id, mchat['thread_id'])
            else:
                self.tg.reopen_topic(self.chat_id, mchat['thread_id'])
        except (TgError, TgNetError) as e:
            log.warning('topic toggle failed: %s', e)
        self._reply(msg, '🔕 Чат заглушён: сообщения из него не пересылаются. /unmute — вернуть' if mute
                    else '🔔 Снова пересылаю сообщения из этого чата')
        log.info('max chat %s: %s by command', cid, 'muted' if mute else 'active')

    def status_text(self):
        h = self.health
        now = time.time()
        lines = ['📊 <b>Мост ВК, MAX ⇄ Telegram</b>' if self.max_out else '📊 <b>Мост ВК ⇄ Telegram</b>']
        if h:
            lines.append(f'Работает: {ago(now - h.started)}')
            if h.vk_state == 'token':
                lines.append('⚠️ ВК: токен отозван, приём из ВК остановлен')
            elif h.vk_state == 'ok' and h.vk_last_poll:
                lines.append(f'ВК: на связи (ответ {ago(now - h.vk_last_poll)} назад)')
            elif h.vk_state == 'ok':
                lines.append('ВК: на связи')
            else:
                lines.append('⏳ ВК: подключение…')
            if h.vk_last_event:
                lines.append(f'Последнее из ВК: {time.strftime("%H:%M", time.localtime(h.vk_last_event))} '
                             f'({ago(now - h.vk_last_event)} назад)')
            else:
                lines.append('Последнее из ВК: с запуска сообщений не было')
        try:
            me = self.vk.check_token()
            lines.append(f'✅ Токен ВК работает ({html.escape(me["name"])})')
        except TokenInvalid:
            lines.append('❌ Токен ВК недействителен — нужен новый')
        except (VkError, VkNetError) as e:
            lines.append(f'⚠️ Токен ВК: не удалось проверить ({html.escape(str(e))})')
        c = self.db.chat_counts()
        lines.append(f'Чаты ВК: {c.get("active", 0)} активных, {c.get("muted", 0)} заглушено, '
                     f'{c.get("archived", 0)} в архиве')
        if self.max_out:
            lines += self._max_status(now)
        return '\n'.join(lines)

    def _max_status(self, now):
        conn = self.max_out.conn
        st = {'ok': 'на связи', 'restarting': '⏳ переподключение…', 'starting': '⏳ подключение…',
              'auth': '❌ сессия недействительна — vk2tg max-login'}.get(conn.state, conn.state)
        lines = [f'MAX: {st}' if conn.state != 'auth' else st.replace('❌', '❌ MAX:', 1)]
        if conn.last_event:
            lines.append(f'Последнее из MAX: {time.strftime("%H:%M", time.localtime(conn.last_event))} '
                         f'({ago(now - conn.last_event)} назад)')
        else:
            lines.append('Последнее из MAX: с запуска сообщений не было')
        c = self.db.max_chat_counts()
        lines.append(f'Чаты MAX: {c.get("active", 0)} активных, {c.get("muted", 0)} заглушено, '
                     f'{c.get("archived", 0)} в архиве')
        return lines

    # --- ответы в тему ---
    def _reply(self, msg, text, html_mode=False):
        try:
            self.tg.send_message(self.chat_id, text if html_mode else F.esc(text),
                                 msg.get('message_thread_id') if msg.get('is_topic_message') else None,
                                 reply_to=msg['message_id'], preview=False)
        except ThreadNotFound:
            pass
        except TgError as e:
            log.warning('reply failed: %s', e)

    def _fail(self, msg, e):
        if isinstance(e, VkError):
            what = f'[{e.code}] {e.message}' if e.code else e.message
        elif isinstance(e, TgError):
            what = 'файл больше 20 МБ' if 'too big' in e.description.lower() else str(e)
        else:
            what = f'нет связи ({e})'
        log.warning('tg %s: not sent: %s', msg.get('message_id'), type(e).__name__)
        self._reply(msg, f'⚠️ Не отправлено в ВК: {what}')


def _media_kind(msg):
    for k in ('photo', 'document', 'voice', 'video', 'animation', 'audio', 'video_note', 'sticker'):
        if msg.get(k):
            return k
    return None
