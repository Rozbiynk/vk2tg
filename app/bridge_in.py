"""ВК → Telegram. Каждый диалог ВК — своя тема в супергруппе.

Сообщение берём целиком через messages.getById (а не из полей long poll). Медиа сначала по URL —
Telegram скачивает сам; не вышло — скачиваем мы и загружаем файлом; не вышло и так — строка со ссылкой.
Документы всегда скачиваем сами: так в Telegram сохраняется имя файла.
"""
import hashlib
import logging
import time
from datetime import datetime, timezone

from . import formatting as F
from . import reactions as R
from . import cal, rasp, schedule
from .bridge_base import IncomingBridge, MEDIA_MAX
from .tg_client import UPLOAD_LIMIT, TgError, TgNetError, ThreadNotFound, TooBig

log = logging.getLogger('bridge_in')

SIZE_RANK = 'smxopqryzw'   # типы размеров фото ВК от меньшего к большему


def _with_forwards(msg):
    """Сообщение, затем пересланные в нём (вглубь). Ответ на расписание — не расписание."""
    yield msg
    for f in msg.get('fwd_messages') or []:
        yield from _with_forwards(f)


def best_photo(photo):
    o = photo.get('orig_photo') or {}
    if o.get('url'):
        return o['url']
    sizes = [s for s in photo.get('sizes') or [] if s.get('url')]
    if not sizes:
        return None
    rank = lambda s: (s.get('width', 0) * s.get('height', 0), SIZE_RANK.find(s.get('type', '')))
    return max(sizes, key=rank)['url']


def describe(msg):
    """Короткое описание сообщения без текста — для цитаты/пересланного."""
    atts = msg.get('attachments') or []
    if atts:
        return ' '.join(F.attachment_stub(a, msg.get('peer_id', 0)).split(' ')[0] for a in atts[:3])
    if msg.get('fwd_messages'):
        return '[пересланные сообщения]'
    return ''


def _doc_name(doc):
    title = (doc.get('title') or 'file').replace('/', '_')
    ext = doc.get('ext')
    if ext and not title.lower().endswith('.' + ext.lower()):
        title += '.' + ext
    return title


class BridgeIn(IncomingBridge):
    def __init__(self, cfg, db, vk, tg, health=None, avatars=None):
        super().__init__(cfg, db, tg, health, avatars)
        self.vk = vk

    # --- хуки скелета (app/bridge_base.py) ---
    def _chat_row(self, peer):
        return self.db.get_chat(peer)

    def _save_chat(self, peer, thread, title, kind):
        self.db.save_chat(peer, thread, title, kind)

    def _clear_thread(self, peer):
        self.db.clear_thread(peer)

    def _resolve(self, peer, row):
        try:
            return self.vk.peer_info(peer)
        except Exception:
            if not row:
                raise
            return row['kind'], row['title']

    def _key_label(self, peer):
        return f'peer {peer}'

    def _msg_label(self, msg):
        return f'peer {msg["peer_id"]}'

    # --- вход ---
    def handle_id(self, message_id):
        msg = self.vk.get_message(message_id)
        if not msg:
            log.info('message %s: not found (deleted?)', message_id)
            return
        self.handle(msg)

    def handle(self, msg, missed=False):
        mid, peer = msg['id'], msg['peer_id']
        out = bool(msg.get('out'))
        cmid = msg.get('conversation_message_id')
        kind = F.peer_kind(peer)

        if out:
            row = self.db.find_out_by_random(peer, msg.get('random_id'))
            if row:   # эхо ответа, отправленного из Telegram
                self.db.attach_vk(row['id'], mid, cmid)
                self.db.bump_last_vk_id(mid)
                log.info('message %s peer %s: echo of telegram reply', mid, peer)
                return
        if self.db.msg_exists(mid):
            return
        if (out and not self.cfg.mirror_own) or (kind == 'group' and not self.cfg.forward_communities):
            self.db.bump_last_vk_id(mid)
            log.info('message %s peer %s: skipped by settings', mid, peer)
            return
        direction = 'own' if out else 'in'

        if msg.get('action'):
            self._action(msg, direction, missed)
            self.db.bump_last_vk_id(mid)
            return

        chat = self.db.get_chat(peer)
        if chat and chat['status'] != 'active':
            self.db.add_msg(peer, direction, mid, cmid)
            self.db.bump_last_vk_id(mid)
            log.info('message %s peer %s: chat is %s, not forwarded', mid, peer, chat['status'])
            return

        try:
            ids = self._in_topic(peer, lambda thread: self._send_all(thread, msg))
        except ThreadNotFound:
            raise
        except TgError as e:
            # Telegram отверг именно это сообщение (а не «нет связи») — иначе догон повторял бы его
            # после каждого перезапуска. Оставляем строку со ссылкой; не вышло и так — пусть поток упадёт.
            log.warning('message %s peer %s: telegram rejected (%s), sending notice', mid, peer, e.code)
            note = f'⚠️ Сообщение не удалось переслать ({e.description}). Открыть в ВК: {F.peer_link(peer)}'
            ids = self._in_topic(peer, lambda thread: self._stub(thread, None, note, None, bool(out)))
        self.db.add_msg(peer, direction, mid, cmid, tg_ids=ids)
        self.db.bump_last_vk_id(mid)
        if self.health:
            self.health.vk_last_event = time.time()
        log.info('message %s peer %s: forwarded (%s, %d tg msgs%s)', mid, peer, direction, len(ids),
                 ', missed' if missed else '')
        self._rasp(msg)
        if cal.enabled(self.cfg):
            self._cal(msg, peer, ids)        # календарь обновится сам — ответ строкой с моими сменами
        else:
            self._schedule(msg, peer, ids)   # календаря нет — .ics-файлом

    # --- редактирование ---
    def handle_edit_id(self, message_id):
        msg = self.vk.get_message(message_id)
        if msg:
            self.handle_edit(msg)

    def handle_edit(self, msg):
        """Сообщение ВК изменили → копия в Telegram: rich-сообщение правим на месте (Telegram сам пометит
        «изменено»), иначе — ответом на копию с новым текстом."""
        mid, peer = msg['id'], msg['peer_id']
        edited = msg.get('update_time')
        row = self.db.vk_row(mid)
        if edited and not msg.get('action'):
            self._rasp(msg)   # исправленное расписание — сразу на страницу, даже если копию в Telegram не правим
            copy = [row['tg_message_id']] if row and row['tg_message_id'] else None
            if cal.enabled(self.cfg):
                self._cal(msg, peer, copy, edit=True)   # календарь и ответ «что поменялось»
            elif copy and not self._edit_seen(('ics', mid), edited):
                self._schedule(msg, peer, copy, edit=True)   # новый .ics, если смены изменились
        if not edited or msg.get('action') or not row or not row['tg_message_id'] or row['direction'] == 'out':
            return   # не правка, не пересылали или это ответ из Telegram (его копия — сообщение владельца)
        if self._edit_seen(mid, edited):
            return
        chat = self.db.get_chat(peer)
        if not chat or not chat['thread_id'] or chat['status'] != 'active':
            return
        tg_id = row['tg_message_id']
        _, _, _, body, preview = self._parts(msg)
        parts = F.split_message([F.header('✏️ Изменено')], body or describe(msg) or '…')
        outcome = self._relay_edit(chat, tg_id, self.db.part_count(row['id']) <= 1,
                                   lambda: self._send_rich(chat['thread_id'], msg, edit_id=tg_id),
                                   parts, preview, f'message {mid} peer {peer}')
        if outcome == 'rich':
            log.info('message %s peer %s: edited in telegram', mid, peer)
        elif outcome == 'plain':
            log.info('message %s peer %s: edit sent as reply', mid, peer)

    # --- расписание → календарь ---
    def _schedule(self, msg, peer, ids, edit=False):
        """Опциональное расписание (в тексте или пересланном) → .ics ответом на пересланное сообщение.
        edit — сообщение исправили: файл присылаем заново, только если события изменились."""
        name, trigger, prefix = self.cfg.schedule_name, self.cfg.schedule_trigger, self.cfg.schedule_prefix
        if not name or not trigger or not ids:
            return
        for m in _with_forwards(msg):
            if not schedule.is_schedule(m.get('text'), trigger):
                continue
            try:
                sent = datetime.fromtimestamp(m.get('date') or time.time(), timezone.utc)
                events = schedule.parse(m['text'], name, sent, fallback=prefix or 'Событие')
                key = f'ics:{msg["id"]}'
                sig = hashlib.sha1(schedule.to_ics(events, prefix=prefix, now=sent)).hexdigest()   # без DTSTAMP «сейчас»
                if edit and self.db.get_state(key) == sig:
                    return
                thread = self.db.get_chat(peer)['thread_id']
                text = schedule.caption(events, name)
                if edit:
                    text = '✏️ Расписание исправили — ' + text
                if events:
                    data = schedule.to_ics(events, prefix=prefix)
                    self.tg.send_media('document', self.chat_id, (schedule.filename(events, prefix=prefix), data),
                                       thread, F.esc(text[:1000]), ids[0], False)
                else:
                    self.tg.send_message(self.chat_id, F.esc(text), thread, reply_to=ids[0], silent=True)
                self.db.set_state(key, sig)
                log.info('message %s peer %s: schedule%s, %d events', msg['id'], peer, ' edited' if edit else '',
                         len(events))
            except Exception as e:   # календарь — дополнение: сбой не должен ломать пересылку
                log.warning('message %s peer %s: schedule failed (%s)', msg['id'], peer, type(e).__name__)
            return

    # --- реакции ---
    def _rasp(self, msg):
        """Опциональное расписание целиком → дни в rasp_days и rasp.json (сбой не мешает пересылке)."""
        trigger = self.cfg.schedule_trigger
        if not trigger or not self.cfg.rasp_dir:
            return
        for m in _with_forwards(msg):
            if not schedule.is_schedule(m.get('text'), trigger):
                continue
            try:
                n = rasp.store(self.db, m['text'], m.get('date') or time.time(), msg.get('id'))
                if n:
                    rasp.write_json(self.db, self.cfg.rasp_dir, self.cfg.schedule_name)
                log.info('message %s: rasp, %d days saved', msg.get('id'), n)
            except Exception as e:
                log.warning('message %s: rasp failed (%s)', msg.get('id'), type(e).__name__)
            return

    def _cal(self, msg, peer=None, ids=None, edit=False):
        """Мои события → календарь, который обновляется сам (подписка и CalDAV, app/cal.py). Ответом на копию
        расписания: новое — мои смены строками, правка — что поменялось (ничего для меня — молчим)."""
        trigger, name, prefix = self.cfg.schedule_trigger, self.cfg.schedule_name, self.cfg.schedule_prefix
        if not trigger or not name:
            return
        for m in _with_forwards(msg):
            if not schedule.is_schedule(m.get('text'), trigger):
                continue
            try:
                sent_ts = m.get('date') or time.time()
                before, after = cal.store_diff(self.db, m['text'], sent_ts, msg.get('id'), name,
                                               fallback=prefix or 'Событие')
                if before != after:
                    cal.publish(self.db, self.cfg)
                if edit:
                    text = cal.diff_text(before, after)
                else:
                    text = cal.summary(
                        schedule.parse(m['text'], name, datetime.fromtimestamp(sent_ts, timezone.utc),
                                       fallback=prefix or 'Событие'),
                        name)
                if text and ids:
                    thread = self.db.get_chat(peer)['thread_id']
                    self.tg.send_message(self.chat_id, F.esc(text), thread, reply_to=ids[0], silent=True)
                log.info('message %s: calendar%s, %d → %d events', msg.get('id'), ' edit' if edit else '',
                         len(before), len(after))
            except Exception as e:   # календарь — дополнение: сбой не должен ломать пересылку
                log.warning('message %s: calendar failed (%s)', msg.get('id'), type(e).__name__)
            return

    def handle_reaction(self, peer, cmid):
        """Реакции на сообщение ВК изменились → самая частая чужая — реакцией бота на копию в Telegram."""
        row = self.db.vk_row_by_cmid(peer, cmid)
        if not row:
            return
        m = self.vk.message_by_cmid(peer, cmid)
        if not m:
            return
        mine = m.get('reaction_id')
        counts = {}
        for r in m.get('reactions') or []:
            n = (r.get('count') or 0) - (1 if mine and r.get('reaction_id') == mine else 0)
            e = R.vk_to_tg(r.get('reaction_id'))
            if e and n > 0:
                counts[e] = counts.get(e, 0) + n
        emoji = R.bot_reaction(counts, row['direction'])
        try:
            self.tg.react(self.chat_id, row['tg_message_id'], emoji)
        except TgError as e:
            if 'MESSAGE_NOT_MODIFIED' not in e.description and 'REACTION_NOT_MODIFIED' not in e.description:
                log.warning('peer %s cmid %s: reaction not set (%s)', peer, cmid, e)
            return
        log.info('peer %s cmid %s: reaction %s', peer, cmid, 'set' if emoji else 'cleared')

    # --- служебные сообщения бесед ---
    def _action(self, msg, direction, missed):
        peer, mid = msg['peer_id'], msg['id']
        action = msg['action']
        t = action.get('type', '')
        me = self.vk.me()
        member_id = action.get('member_id')
        chat = self.db.get_chat(peer)
        log.info('message %s peer %s: action %s', mid, peer, t)

        if t == 'chat_title_update':
            title = action.get('text') or (chat['title'] if chat else '')
            if chat:
                self.db.set_title(peer, title)
                if chat['thread_id']:
                    try:
                        self.tg.edit_topic(self.chat_id, chat['thread_id'], F.topic_name(title))
                    except ThreadNotFound:
                        self.db.clear_thread(peer)
                    except TgError as e:
                        if 'TOPIC_NOT_MODIFIED' not in e.description:
                            raise
            self.db.add_msg(peer, direction, mid, msg.get('conversation_message_id'))
            return

        if t == 'chat_kick_user' and member_id == me['id']:
            ids = []
            if chat and chat['thread_id'] and chat['status'] != 'archived':
                if msg.get('from_id') == me['id']:
                    text = 'Вы покинули беседу'
                else:
                    a = self.vk.users([msg['from_id']]).get(msg['from_id']) or {}
                    text = f'{a.get("name") or "Кто-то"} {"исключила" if a.get("sex") == 1 else "исключил"} вас из беседы'
                try:
                    ids.append(self.tg.send_message(self.chat_id, F.service_line(text), chat['thread_id'])['message_id'])
                    self.tg.close_topic(self.chat_id, chat['thread_id'])
                except ThreadNotFound:
                    self.db.clear_thread(peer)
            if chat:
                self.db.set_status(peer, 'archived')
            self.db.add_msg(peer, direction, mid, msg.get('conversation_message_id'), tg_ids=ids)
            return

        if t in ('chat_invite_user', 'chat_invite_user_by_link') and member_id == me['id'] \
                and chat and chat['status'] == 'archived':
            self.db.set_status(peer, 'active')
            if chat['thread_id']:
                try:
                    self.tg.reopen_topic(self.chat_id, chat['thread_id'])
                except ThreadNotFound:
                    self.db.clear_thread(peer)
            chat = self.db.get_chat(peer)

        if chat and chat['status'] != 'active':
            self.db.add_msg(peer, direction, mid, msg.get('conversation_message_id'))
            return

        actor_id = msg.get('from_id')
        actor = dict(self.vk.users([actor_id]).get(actor_id) or {'id': actor_id})
        if actor_id == me['id']:
            actor['name'] = 'Я'
        member = None
        if member_id and member_id != me['id']:
            member = dict(self.vk.users([member_id]).get(member_id) or {'id': member_id})
            member['acc'] = (self.vk.users([member_id], case='acc').get(member_id) or {}).get('name')
        elif member_id:
            member = {'id': member_id}
        text = F.action_text(action, actor, member, me=member_id == me['id'] and actor_id != me['id'])
        html = F.service_line(text)
        ids = self._in_topic(peer, lambda thread: [
            self.tg.send_message(self.chat_id, html, thread, silent=True)['message_id']])
        self.db.add_msg(peer, direction, mid, msg.get('conversation_message_id'), tg_ids=ids)

    # --- обычное сообщение ---
    def _sender(self, from_id):
        return self.vk.name(from_id) if from_id else 'Неизвестный'

    def _parts(self, msg, walls=None):
        """Вложения → (фото, документы, голосовые, текст с заглушками, нужно ли превью ссылок).
        walls — список, куда сложить записи со стены (иначе они станут заглушками)."""
        peer = msg['peer_id']
        photos, docs, voices, stubs = [], [], [], []
        for att in msg.get('attachments') or []:
            t = att.get('type')
            a = att.get(t) or {}
            if t == 'photo' and best_photo(a):
                photos.append(best_photo(a))
            elif t == 'doc' and a.get('url'):
                docs.append(a)
            elif t == 'audio_message' and (a.get('link_ogg') or a.get('link_mp3')):
                voices.append(a)
            elif t == 'wall' and walls is not None and a.get('id'):
                walls.append(a)
            else:
                stubs.append(F.attachment_stub(att, peer))
        if msg.get('geo'):
            c = (msg['geo'].get('coordinates') or {})
            stubs.append(f'[геопозиция] https://yandex.ru/maps/?pt={c.get("longitude")},{c.get("latitude")}&z=16'
                         if c else '[геопозиция]')
        text = msg.get('text') or ''
        body = text
        if stubs:
            if any('https://' not in s for s in stubs):   # у заглушки нет своей ссылки — дадим ссылку на диалог
                stubs.append(f'Открыть в ВК: {F.peer_link(peer)}')
            body = '\n'.join(([text] if text else []) + stubs)
        preview = 'http' in text or not stubs
        return photos, docs, voices, body, preview

    def _reply_to(self, msg):
        rm = msg.get('reply_message')
        if not rm:
            return None, None
        return rm, self.db.tg_for_vk(msg['peer_id'], rm.get('id'), rm.get('conversation_message_id'))

    # --- rich message: всё сообщение ВК — одним сообщением Telegram ---
    def _send_rich(self, thread, msg, edit_id=None):
        """edit_id — не отправлять, а заменить им содержимое этого сообщения бота."""
        peer = msg['peer_id']
        out = bool(msg.get('out'))
        walls = []
        photos, docs, voices, body, preview = self._parts(msg, walls)
        pics = []      # [(ключ, URL)] — все фото сообщения и записей
        files = {}     # ключ → (тип, имя файла, bytes) — загружаем вместе с сообщением

        def photo_block(urls):
            keys = []
            for url in urls[:MEDIA_MAX - len(pics) - len(files)]:
                keys.append(f'p{len(pics)}')
                pics.append((keys[-1], url))
            return F.rich_photos([F.PHOTO_SRC + k for k in keys]) if keys else ''

        blocks = []
        if out:
            me = self.vk.me()['id']
            blocks.append(F.rich_header('Я', self._avatar(me), me))
        else:   # и в беседах, и в личке (выбор пользователя 2026-10-05)
            fid = msg.get('from_id')
            blocks.append(F.rich_header(self._sender(fid), self._avatar(fid), fid))
        rm, reply_to = self._reply_to(msg)
        if rm and not reply_to:
            blocks.append(F.rich_quote(rm.get('text') or describe(rm) or '…',
                                       self._sender(rm['from_id']) if rm.get('from_id') else None))
        blocks.append(photo_block(photos))
        blocks.append(F.rich_paragraph(body))
        for i, d in enumerate(docs):
            blocks.append(self._rich_file(files, f'd{i}', d, peer))
        for i, v in enumerate(voices):
            blocks.append(self._rich_voice(files, f'v{i}', v, peer))
        for w in walls:
            blocks.append(self._rich_post(w, photo_block, peer))
        fwd = msg.get('fwd_messages') or []
        if fwd:
            blocks.append(F.rich_fwd([(self._sender(f['from_id']) if f.get('from_id') else None,
                                       ' '.join(x for x in (f.get('text'), describe(f)) if x)) for f in fwd]))
        html = ''.join(blocks)
        if not html:
            return []

        def send(by_url):
            if not by_url:   # фото тоже загружаем сами
                for key, url in pics:
                    try:
                        files[key] = ('photo', f'{key}.jpg', self.vk.download(url, UPLOAD_LIMIT))
                    except (IOError, TooBig) as e:
                        log.warning('peer %s: photo download failed (%s)', peer, type(e).__name__)
            out_html = html
            for key, url in pics:
                src = f'<img src="{F.PHOTO_SRC}{key}"/>'
                if by_url:
                    out_html = out_html.replace(src, f'<img src="{F.esc_attr(url)}"/>')
                elif key in files:
                    out_html = out_html.replace(src, f'<img src="tg://photo?id={key}"/>')
                else:
                    out_html = out_html.replace(src, '')
            out_html = out_html.replace('<tg-collage></tg-collage>', '')
            lost = sum(1 for k, _ in pics if not by_url and k not in files)
            if lost:
                out_html += F.rich_paragraph(f'[фото ×{lost}] не удалось переслать — {F.peer_link(peer)}')
            if edit_id:
                return self.tg.edit_rich(self.chat_id, edit_id, out_html, preview=preview and not pics,
                                         uploads=files or None)['message_id']
            return self.tg.send_rich(self.chat_id, out_html, thread, reply_to=reply_to, silent=out,
                                     preview=preview and not pics, uploads=files or None)['message_id']

        return self._rich_attempt(send, bool(pics), f'peer {peer}')

    def _rich_file(self, files, key, doc, peer):
        name = _doc_name(doc)
        try:
            files[key] = ('document', name, self.vk.download(doc['url'], UPLOAD_LIMIT))
            return F.rich_document(key)
        except TooBig:
            mb = (doc.get('size') or 0) / 1048576
            return F.rich_paragraph(f'📄 {name} ({mb:.0f} МБ) — больше 50 МБ, открыть в ВК: {F.peer_link(peer)}')
        except IOError as e:
            log.warning('peer %s: document download failed (%s)', peer, type(e).__name__)
            return F.rich_paragraph(f'📄 {name} — не удалось переслать, открыть в ВК: {F.peer_link(peer)}')

    def _rich_voice(self, files, key, v, peer):
        ogg = bool(v.get('link_ogg'))
        try:
            data = self.vk.download(v.get('link_ogg') or v.get('link_mp3'), UPLOAD_LIMIT)
        except (IOError, TooBig) as e:
            log.warning('peer %s: voice download failed (%s)', peer, type(e).__name__)
            return F.rich_paragraph(f'🎤 голосовое — не удалось переслать, {F.peer_link(peer)}')
        files[key] = ('voice' if ogg else 'audio', 'voice.ogg' if ogg else 'voice.mp3', data)
        return F.rich_audio(key)

    def _rich_post(self, w, photo_block, peer):
        """Запись со стены: автор с аватаркой, текст, фото, вложения, исходная запись репоста."""
        def split(post):
            urls, stubs = [], []
            for att in post.get('attachments') or []:
                t = att.get('type')
                a = att.get(t) or {}
                if t == 'photo' and best_photo(a):
                    urls.append(best_photo(a))
                else:
                    stubs.append(F.attachment_stub(att, peer))
            return urls, stubs

        author = w.get('from_id') or w.get('owner_id')
        urls, stubs = split(w)
        photos_html = photo_block(urls)
        repost = None
        orig = (w.get('copy_history') or [None])[0]
        if orig:
            o_author = orig.get('from_id') or orig.get('owner_id')
            o_urls, o_stubs = split(orig)
            stubs += o_stubs
            repost = (self._sender(o_author), o_author, orig.get('text'), photo_block(o_urls))
        link = f'https://vk.com/wall{w["owner_id"]}_{w["id"]}' if w.get('owner_id') else None
        return F.rich_post(self._sender(author), self._avatar(author), author, w.get('text'),
                           photos_html, stubs, link, w.get('date'), repost)

    def _avatar(self, vk_id):
        return self.avatars.emoji(vk_id) if self.avatars else None

    # --- обычный HTML: шапка строкой, медиа отдельными сообщениями с подписью ---
    def _send_plain(self, thread, msg):
        peer = msg['peer_id']
        out = bool(msg.get('out'))
        kind = F.peer_kind(peer)
        silent = out   # свои сообщения — без звука

        prefix = []
        if out:
            prefix.append(F.header('Я'))
        elif kind == 'chat':
            prefix.append(F.header(self._sender(msg.get('from_id'))))

        rm, reply_to = self._reply_to(msg)
        if rm and not reply_to:
            prefix.append(F.quote_line(rm.get('text') or describe(rm) or '…'))
        fwd = msg.get('fwd_messages') or []
        if fwd:
            first = fwd[0]
            prefix.append(F.fwd_line(len(fwd), self._sender(first.get('from_id')) if first.get('from_id') else None,
                                     first.get('text') or describe(first)))

        photos, docs, voices, body, preview = self._parts(msg)

        ids = []
        rt = lambda: reply_to if not ids else None
        n_media = len(photos) + len(docs) + len(voices)
        full = F.compose(prefix, body)
        caption = None
        if n_media and F.tg_len(full) <= F.CAPTION_LIMIT:
            caption = full or None
        else:
            for part in F.split_message(prefix, body):
                ids.append(self.tg.send_message(self.chat_id, part, thread, reply_to=rt(), silent=silent,
                                                preview=preview)['message_id'])

        def take_caption():
            nonlocal caption
            c, caption = caption, None
            return c

        # фото: 2+ — альбомом (по 10), иначе по одному
        for i in range(0, len(photos), 10):
            chunk = photos[i:i + 10]
            if len(chunk) >= 2:
                cap = caption
                try:
                    msgs = self.tg.send_media_group(self.chat_id, chunk, thread, caption=cap, reply_to=rt(),
                                                    silent=silent)
                    ids += [m['message_id'] for m in msgs]
                    take_caption()
                    continue
                except ThreadNotFound:
                    raise
                except TgError as e:
                    log.info('peer %s: album by URL rejected (%s), sending one by one', peer, e.code)
            for url in chunk:
                ids += self._media('photo', thread, url, take_caption(), rt(), silent, 'photo.jpg', peer)
        for d in docs:
            ids += self._doc(thread, d, take_caption(), rt(), silent, peer)
        ids += self._send_voices(thread, voices, take_caption, rt, silent, peer)
        return ids

    def _send_voices(self, thread, voices, caption, rt, silent, peer):
        """caption — функция, отдающая подпись один раз (или None)."""
        ids = []
        for v in voices:
            url = v.get('link_ogg') or v.get('link_mp3')
            name = 'voice.ogg' if v.get('link_ogg') else 'voice.mp3'
            kind_ = 'voice' if v.get('link_ogg') else 'document'
            extra = {'duration': v['duration']} if v.get('duration') and kind_ == 'voice' else None
            ids += self._media(kind_, thread, url, caption() if caption else None, rt(), silent, name, peer, extra)
        return ids

    # --- медиа с запасными вариантами ---
    def _media(self, kind, thread, url, caption, reply_to, silent, filename, peer, extra=None):
        try:
            return [self.tg.send_media(kind, self.chat_id, url, thread, caption, reply_to, silent, extra)['message_id']]
        except ThreadNotFound:
            raise
        except TgError as e:
            log.info('peer %s: %s by URL rejected (%s), uploading', peer, kind, e.code)
        data = None
        try:
            data = self.vk.download(url, UPLOAD_LIMIT)
            return [self.tg.send_media(kind, self.chat_id, (filename, data), thread, caption, reply_to, silent,
                                       extra)['message_id']]
        except ThreadNotFound:
            raise
        except (TgError, IOError, TooBig) as e:
            log.warning('peer %s: %s upload failed (%s)', peer, kind, type(e).__name__)
        if kind == 'photo' and data:   # фото, которое Telegram не принял как фото (размеры) — отдаём файлом
            try:
                return [self.tg.send_media('document', self.chat_id, (filename, data), thread, caption, reply_to,
                                           silent)['message_id']]
            except ThreadNotFound:
                raise
            except TgError as e:
                log.warning('peer %s: photo as document failed (%s)', peer, e.code)
        what = {'photo': 'фото', 'voice': 'голосовое'}.get(kind, 'файл')
        return self._stub(thread, caption, f'[{what}] не удалось переслать — {F.peer_link(peer)}', reply_to, silent)

    def _doc(self, thread, doc, caption, reply_to, silent, peer):
        name = _doc_name(doc)
        try:
            data = self.vk.download(doc['url'], UPLOAD_LIMIT)
            return [self.tg.send_media('document', self.chat_id, (name, data), thread, caption, reply_to,
                                       silent)['message_id']]
        except ThreadNotFound:
            raise
        except TooBig:
            mb = (doc.get('size') or 0) / 1048576
            return self._stub(thread, caption, f'[документ] {name} ({mb:.0f} МБ) — больше 50 МБ, '
                                               f'открыть в ВК: {F.peer_link(peer)}', reply_to, silent)
        except (TgError, IOError) as e:
            log.info('peer %s: document upload failed (%s), trying URL', peer, type(e).__name__)
        try:
            return [self.tg.send_media('document', self.chat_id, doc['url'], thread, caption, reply_to,
                                       silent)['message_id']]
        except ThreadNotFound:
            raise
        except TgError as e:
            log.warning('peer %s: document by URL failed (%s)', peer, e.code)
        return self._stub(thread, caption, f'[документ] {name} — не удалось переслать, открыть в ВК: '
                                           f'{F.peer_link(peer)}', reply_to, silent)

    def _stub(self, thread, caption_html, text, reply_to, silent):
        html = F.compose([caption_html] if caption_html else [], text)
        return [self.tg.send_message(self.chat_id, html, thread, reply_to=reply_to, silent=silent,
                                     preview=False)['message_id']]


__all__ = ['BridgeIn', 'best_photo', 'describe', 'TgNetError']
