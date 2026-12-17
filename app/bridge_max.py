"""MAX ⇄ Telegram. Каждый чат MAX — своя тема (фиолетовая, с пометкой «· MAX» в названии).

MaxIn — поток `maxin`: события из очереди MaxConn → сообщения в темы (rich message, как у ВК; не принял
Telegram — обычный HTML). MaxOut — ответы владельца из темы MAX (вызывается из BridgeOut в потоке `tg`).

Эхо: ответ из Telegram MAX присылает и событием. Пока идёт отправка в чат, поток maxin ждёт её конца
(MaxConn.wait_sends) и находит сообщение по id в max_msgs.
"""
import logging
import time

from . import formatting as F
from . import reactions as R
from .bridge_base import IncomingBridge, MEDIA_MAX, RichRejected
from .tg_client import DOWNLOAD_LIMIT, UPLOAD_LIMIT, TgError, TgNetError, ThreadNotFound, TooBig
from .max_client import MaxError, MaxNetError, UPLOAD_TIMEOUT, user_name

log = logging.getLogger('bridge_max')

TOPIC_SUFFIX = ' · MAX'
HISTORY_MAX = 30
OPEN_IN_MAX = 'откройте в MAX'


def _t(a):
    """Тип вложения строкой ('PHOTO', 'FILE'…)."""
    t = getattr(a, 'type', '')
    return getattr(t, 'value', t) or ''


def _extra(obj, *keys):
    """Поле, которого нет в модели PyMax (лишние поля сохраняются в model_extra)."""
    ex = getattr(obj, 'model_extra', None) or {}
    for k in keys:
        if getattr(obj, k, None) is not None:
            return getattr(obj, k)
        if ex.get(k) is not None:
            return ex[k]
    return None


def chat_kind(chat):
    t = getattr(chat, 'type', '')
    t = getattr(t, 'value', t)
    return {'DIALOG': 'user', 'CHAT': 'chat', 'CHANNEL': 'channel'}.get(t, 'chat')


def audio_kind(data):
    """Голосовое MAX → (вид для rich message, имя файла). OGG/Opus Telegram покажет голосовым."""
    if data[:4] == b'OggS':
        return 'voice', 'voice.ogg'
    if data[4:8] == b'ftyp':
        return 'audio', 'voice.m4a'
    if data[:3] == b'ID3' or data[:2] in (b'\xff\xfb', b'\xff\xf3', b'\xff\xf2'):
        return 'audio', 'voice.mp3'
    return 'document', 'voice.bin'


def stub(a):
    """Строка для вложения, которое не переносим файлом."""
    t = _t(a)
    if t == 'STICKER':
        return '[стикер]'
    if t == 'SHARE':
        title = F.cut(getattr(a, 'title', None), 80)
        url = getattr(a, 'url', None) or ''
        return f'[ссылка] {title + " — " if title else ""}{url}'.rstrip()
    if t == 'CONTACT':
        name = getattr(a, 'name', None) or ' '.join(x for x in (getattr(a, 'first_name', None),
                                                                getattr(a, 'last_name', None)) if x)
        return f'[контакт] {name}'.rstrip()
    if t == 'CALL':
        return '[звонок]'
    if t == 'POLL':
        q = _extra(a, 'question', 'title')
        return f'[опрос] {F.cut(q, 100)}' if q else '[опрос]'
    if t == 'VIDEO':
        return f'[видео] — {OPEN_IN_MAX}'
    if t == 'FILE':
        return f'[файл] {getattr(a, "name", "") or ""} — {OPEN_IN_MAX}'
    if t == 'AUDIO':
        return f'[голосовое] — {OPEN_IN_MAX}'
    if t == 'PHOTO':
        return f'[фото] — {OPEN_IN_MAX}'
    return f'[{t.lower() or "вложение"}]'


def describe(m):
    """Короткое описание сообщения без текста — для цитаты/пересланного."""
    atts = [a for a in getattr(m, 'attaches', None) or [] if _t(a) not in ('CONTROL', 'INLINE_KEYBOARD')]
    names = {'PHOTO': '[фото]', 'VIDEO': '[видео]', 'FILE': '[файл]', 'AUDIO': '[голосовое]',
             'STICKER': '[стикер]', 'SHARE': '[ссылка]', 'CONTACT': '[контакт]', 'POLL': '[опрос]',
             'CALL': '[звонок]'}
    return ' '.join(names.get(_t(a), '[вложение]') for a in atts[:3])


def control_text(a, actor, names, me_in):
    """Служебное событие чата. names — {id: имя}; me_in — касается ли событие меня."""
    ev = (getattr(a, 'event', '') or '').lower()
    ids = _extra(a, 'user_ids', 'userIds') or ([_extra(a, 'user_id', 'userId')] if _extra(a, 'user_id', 'userId') else [])
    who = ', '.join(names.get(i, 'участника') for i in ids) or 'участника'
    title = _extra(a, 'title')
    if ev == 'new':
        return f'{actor} создал(а) чат' + (f' «{title}»' if title else '')
    if ev == 'add':
        return f'{actor} добавил(а) {"вас" if me_in else who}'
    if ev == 'remove':
        return f'{actor} исключил(а) {"вас" if me_in else who}'
    if ev == 'leave':
        return f'{actor} вышел(вышла) из чата'
    if ev in ('joinbylink', 'join'):
        return f'{actor} присоединился(лась) по ссылке'
    if ev == 'title':
        return f'{actor} переименовал(а) чат' + (f' в «{title}»' if title else '')
    if ev == 'icon':
        return f'{actor} сменил(а) фото чата'
    if ev == 'pin':
        return f'{actor} закрепил(а) сообщение'
    if ev == 'system':
        return title or 'служебное сообщение'
    return f'{actor}: {ev or "служебное сообщение"}'


class MaxIn(IncomingBridge):
    def __init__(self, cfg, db, conn, tg, health=None, avatars=None):
        super().__init__(cfg, db, tg, health, avatars)
        self.conn = conn

    # --- хуки скелета (app/bridge_base.py) ---
    def _chat_row(self, cid):
        return self.db.max_chat(cid)

    def _save_chat(self, cid, thread, title, kind):
        self.db.max_save_chat(cid, thread, title, kind)

    def _clear_thread(self, cid):
        self.db.max_clear_thread(cid)

    def _resolve(self, cid, row):
        chat = self.conn.chat(cid)
        if chat is not None:
            return chat_kind(chat), self._title(cid, chat)
        if row:
            return row['kind'], row['title']
        raise MaxNetError(f'chat {cid}: нет данных о чате')

    def _topic_title(self, title):
        return title + TOPIC_SUFFIX

    def _topic_kind(self, kind):
        return 'max'

    def _key_label(self, cid):
        return f'max chat {cid}'

    def _msg_label(self, msg):
        return f'max chat {msg.chat_id}'

    # --- вход ---
    def handle_event(self, kind, obj):
        if kind == 'catchup':
            self.catchup(obj)
        elif kind == 'message':
            self.handle(obj)
        elif kind == 'chat':
            self._chat_update(obj)
        elif kind == 'reaction':
            self.handle_reaction(obj.chat_id, int(obj.message_id))
        elif kind == 'edit':
            self.handle_edit(obj)

    def handle_edit(self, msg):
        """Сообщение MAX изменили → rich-копию в Telegram правим на месте, иначе отвечаем на неё новым текстом."""
        cid, mid = msg.chat_id, msg.id
        row = self.db.max_row(cid, mid) if cid is not None else None
        if not row or row['direction'] not in ('in', 'own') or any(_t(a) == 'CONTROL' for a in msg.attaches):
            return
        sig = (msg.text, tuple(_t(a) for a in msg.attaches))
        if self._edit_seen((cid, mid), sig):
            return
        chat_row = self.db.max_chat(cid)
        if not chat_row or not chat_row['thread_id'] or chat_row['status'] != 'active':
            return
        tg_id = row['tg_message_id']

        def rich_edit():
            chat = self.conn.chat(cid)
            kind = chat_kind(chat) if chat is not None else chat_row['kind']
            return self._send_rich(chat_row['thread_id'], msg, kind, edit_id=tg_id)

        _, _, stubs = self._media(msg, msg.attaches)
        body = '\n'.join(x for x in [msg.text] + stubs if x) or describe(msg) or '…'
        parts = F.split_message([F.header('✏️ Изменено')], body)
        outcome = self._relay_edit(chat_row, tg_id, self.db.max_part_count(row['id']) <= 1,
                                   rich_edit, parts, False, f'max {mid} chat {cid}')
        if outcome == 'rich':
            log.info('max %s chat %s: edited in telegram', mid, cid)
        elif outcome == 'plain':
            log.info('max %s chat %s: edit sent as reply', mid, cid)

    def handle(self, msg, missed=False):
        cid, mid = msg.chat_id, msg.id
        if cid is None:
            return
        me = self.conn.me_id
        own = msg.sender == me
        if own:
            self.conn.wait_sends(cid)   # это может быть эхо ответа из Telegram, который ещё записывается
        if self.db.max_msg_exists(cid, mid):
            return
        self._bump(msg)
        chat = self.conn.chat(cid)
        kind = chat_kind(chat) if chat is not None else ('chat' if cid < 0 else 'user')
        if (own and not self.cfg.mirror_own) or (kind == 'channel' and not self.cfg.max_channels):
            self.db.max_add_msg(cid, 'skip', mid)
            log.info('max %s chat %s: skipped by settings', mid, cid)
            return
        direction = 'own' if own else 'in'

        controls = [a for a in msg.attaches if _t(a) == 'CONTROL']
        if controls:
            self._control(msg, controls[0], direction)
            return

        row = self.db.max_chat(cid)
        if row and row['status'] != 'active':
            self.db.max_add_msg(cid, direction, mid)
            log.info('max %s chat %s: chat is %s, not forwarded', mid, cid, row['status'])
            return
        try:
            ids = self._in_topic(cid, lambda thread: self._send_all(thread, msg, kind))
        except ThreadNotFound:
            raise
        except TgError as e:
            log.warning('max %s chat %s: telegram rejected (%s), sending notice', mid, cid, e.code)
            note = f'⚠️ Сообщение из MAX не удалось переслать ({e.description}), {OPEN_IN_MAX}'
            ids = self._in_topic(cid, lambda thread: [self.tg.send_message(
                self.chat_id, F.esc(note), thread, silent=own, preview=False)['message_id']])
        self.db.max_add_msg(cid, direction, mid, ids)
        self.conn.last_event = time.time()
        log.info('max %s chat %s: forwarded (%s, %d tg msgs%s)', mid, cid, direction, len(ids),
                 ', missed' if missed else '')

    def handle_reaction(self, cid, mid):
        """Реакции на сообщение MAX изменились → самая частая чужая — реакцией бота на копию в Telegram."""
        row = self.db.max_row(cid, mid)
        if not row:
            return
        info = self.conn.call(lambda c: c.get_reactions(cid, [mid])) or {}
        ri = info.get(str(mid)) or info.get(mid)
        counts = {}
        for c in (ri.counters if ri else []):
            n = c.count - (1 if ri.your_reaction and R.norm(ri.your_reaction) == R.norm(c.reaction) else 0)
            e = R.to_tg(c.reaction)
            if e and n > 0:
                counts[e] = counts.get(e, 0) + n
        emoji = R.bot_reaction(counts, row['direction'])
        try:
            self.tg.react(self.chat_id, row['tg_message_id'], emoji)
        except TgError as e:
            if 'NOT_MODIFIED' not in e.description:
                log.warning('max chat %s msg %s: reaction not set (%s)', cid, mid, e)
            return
        log.info('max chat %s msg %s: reaction %s', cid, mid, 'set' if emoji else 'cleared')

    def _bump(self, msg):
        cur = int(self.db.get_state('max_last_time', 0) or 0)
        if msg.time and msg.time > cur:
            self.db.set_state('max_last_time', msg.time)

    # --- догон ---
    def catchup(self, chats):
        """После (пере)подключения: новые сообщения чатов, изменившихся с прошлого раза."""
        last = self.db.get_state('max_last_time')
        if last is None:
            newest = max([c.last_message.time for c in chats if c.last_message] or [int(time.time() * 1000)])
            self.db.set_state('max_last_time', newest)
            log.info('first run: starting after %s, history is not forwarded', newest)
            return 0
        last = int(last)
        found = []
        for c in chats:
            lm = c.last_message
            if not lm or lm.time <= last:
                continue
            try:
                hist = self.conn.call(lambda cl, cid=c.id: cl.fetch_history(cid, backward=HISTORY_MAX))
            except (MaxError, MaxNetError) as e:
                log.warning('chat %s: history failed: %s', c.id, e)
                continue
            for m in hist or []:
                if m.chat_id is None:
                    m.chat_id = c.id
                if m.time > last and not self.db.max_msg_exists(c.id, m.id):
                    found.append(m)
        found.sort(key=lambda m: m.time)
        for m in found:
            self.handle(m, missed=True)
        if found:
            log.info('caught up %d missed MAX message(s)', len(found))
        return len(found)

    # --- темы ---
    def _title(self, cid, chat):
        if chat is None:
            return f'Чат {cid}'
        if chat_kind(chat) == 'user':
            others = [int(i) for i in (chat.participants or {}) if int(i) != self.conn.me_id]
            if others:
                return self.conn.name(others[0])
            return 'Избранное' if chat.participants else f'Диалог {cid}'
        return chat.title or f'Чат {cid}'

    def _rename(self, cid, title):
        row = self.db.max_chat(cid)
        if not row or not title or row['title'] == title:
            return
        self.db.max_set_title(cid, title)
        if row['thread_id']:
            try:
                self.tg.edit_topic(self.chat_id, row['thread_id'], F.topic_name(title + TOPIC_SUFFIX))
            except ThreadNotFound:
                self.db.max_clear_thread(cid)
            except TgError as e:
                if 'TOPIC_NOT_MODIFIED' not in e.description:
                    raise
        log.info('max chat %s: renamed', cid)

    def _chat_update(self, chat):
        self.conn.remember_chat(chat)
        if chat_kind(chat) != 'user' and chat.title:
            self._rename(chat.id, chat.title)

    # --- служебные события ---
    def _control(self, msg, a, direction):
        cid, mid, me = msg.chat_id, msg.id, self.conn.me_id
        ev = (getattr(a, 'event', '') or '').lower()
        ids = _extra(a, 'user_ids', 'userIds') or []
        uid = _extra(a, 'user_id', 'userId')
        if uid:
            ids = list(ids) + [uid]
        me_in = me in ids
        log.info('max %s chat %s: control %s', mid, cid, ev)
        row = self.db.max_chat(cid)
        if ev == 'title':
            chat = self.conn.chat(cid, refresh=True)
            self._rename(cid, _extra(a, 'title') or (chat.title if chat is not None else None))
        if (ev == 'remove' and me_in) or (ev == 'leave' and msg.sender == me):
            tg_ids = []
            if row and row['thread_id'] and row['status'] != 'archived':
                text = 'Вы покинули чат' if msg.sender == me else f'{self.conn.name(msg.sender)} исключил(а) вас из чата'
                try:
                    tg_ids.append(self.tg.send_message(self.chat_id, F.service_line(text), row['thread_id'])['message_id'])
                    self.tg.close_topic(self.chat_id, row['thread_id'])
                except ThreadNotFound:
                    self.db.max_clear_thread(cid)
            if row:
                self.db.max_set_status(cid, 'archived')
            self.db.max_add_msg(cid, direction, mid, tg_ids)
            return
        if ev == 'add' and me_in and row and row['status'] == 'archived':
            self.db.max_set_status(cid, 'active')
            if row['thread_id']:
                try:
                    self.tg.reopen_topic(self.chat_id, row['thread_id'])
                except ThreadNotFound:
                    self.db.max_clear_thread(cid)
            row = self.db.max_chat(cid)
        if row and row['status'] != 'active':
            self.db.max_add_msg(cid, direction, mid)
            return
        names = {i: user_name(u) or f'id{i}' for i, u in self.conn.users(ids).items()}
        actor = 'Я' if msg.sender == me else self.conn.name(msg.sender)
        html = F.service_line(control_text(a, actor, names, me_in))
        tg_ids = self._in_topic(cid, lambda thread: [
            self.tg.send_message(self.chat_id, html, thread, silent=True)['message_id']])
        self.db.max_add_msg(cid, direction, mid, tg_ids)

    # --- содержимое сообщения ---
    def _sender(self, uid):
        return 'Я' if uid == self.conn.me_id else self.conn.name(uid)

    def _avatar(self, uid):
        return self.avatars.emoji(uid) if self.avatars and uid else None

    def _link(self, msg):
        """(вид, связанное сообщение, chat_id связи) — ответ или пересылка."""
        link = msg.link
        if not link:
            return None, None, None
        t = getattr(link.type, 'value', link.type)
        return t, link.message, link.chat_id

    def _media(self, msg, atts):
        """Вложения → (фото [(url)], файлы [(вид, имя, получить bytes)], заглушки)."""
        photos, files, stubs = [], [], []
        for a in atts:
            t = _t(a)
            if t in ('CONTROL', 'INLINE_KEYBOARD'):
                continue
            if t == 'PHOTO' and getattr(a, 'base_url', None):
                photos.append(a.base_url)
            elif t == 'FILE':
                if (a.size or 0) > UPLOAD_LIMIT:
                    stubs.append(f'📄 {a.name} ({a.size / 1048576:.0f} МБ) — больше 50 МБ, {OPEN_IN_MAX}')
                else:
                    files.append(('document', a.name or 'file', self._file_getter(msg, a)))
            elif t == 'VIDEO':
                files.append(('video', 'video.mp4', self._video_getter(msg, a)))
            elif t == 'AUDIO' and getattr(a, 'url', None):
                files.append(('audio', None, lambda u=a.url: self.conn.download(u, UPLOAD_LIMIT)))
            else:
                stubs.append(stub(a))
        return photos, files, stubs

    def _file_getter(self, msg, a):
        def get():
            r = self.conn.call(lambda c: c.get_file_by_id(msg.chat_id, msg.id, a.file_id))
            if not r or not r.url:
                raise IOError('max file: нет ссылки')
            return self.conn.download(r.url, UPLOAD_LIMIT)
        return get

    def _video_getter(self, msg, a):
        def get():
            r = self.conn.call(lambda c: c.get_video_by_id(msg.chat_id, msg.id, a.video_id))
            if not r or not r.url:
                raise IOError('max video: нет ссылки')
            return self.conn.download(r.url, UPLOAD_LIMIT)
        return get

    def _fetch(self, kind, name, get, cid):
        """bytes вложения → (вид для Telegram, имя, bytes) или строка-заглушка."""
        what = {'document': '📄 ' + (name or 'файл'), 'video': '🎬 видео', 'audio': '🎤 голосовое'}[kind]
        try:
            data = get()
        except TooBig:
            return f'{what} — больше 50 МБ, {OPEN_IN_MAX}'
        except (IOError, MaxError, MaxNetError) as e:
            log.warning('max chat %s: %s download failed (%s)', cid, kind, type(e).__name__)
            return f'{what} — не удалось переслать, {OPEN_IN_MAX}'
        if kind == 'audio':
            kind, name = audio_kind(data)
        elif kind == 'video':
            kind = 'document'
        return kind, name, data

    def _prefix(self, msg, kind, dialogs=False):
        """(имя для шапки или None, uid). dialogs — шапка и в личке (rich: имя + аватарка, 2026-10-05)."""
        if msg.sender == self.conn.me_id:
            return 'Я', msg.sender
        if kind == 'user' and not dialogs:
            return None, None
        if msg.sender:
            return self._sender(msg.sender), msg.sender
        return self._title(msg.chat_id, self.conn.chat(msg.chat_id)), None

    def _send_rich(self, thread, msg, kind, edit_id=None):
        """edit_id — не отправлять, а заменить им содержимое этого сообщения бота."""
        cid = msg.chat_id
        own = msg.sender == self.conn.me_id
        lt, lm, _ = self._link(msg)
        atts = list(msg.attaches)
        if lt == 'FORWARD' and lm is not None:
            atts += list(lm.attaches)
        photos, getters, stubs = self._media(msg, atts)
        files = {}
        blocks = []
        name, uid = self._prefix(msg, kind, dialogs=True)
        if name:
            blocks.append(F.rich_header(name, self._avatar(uid), anchor=True))
        reply_to = None
        if lt == 'REPLY' and lm is not None:
            reply_to = self.db.max_tg_for(cid, lm.id)
            if not reply_to:
                blocks.append(F.rich_quote(lm.text or describe(lm) or '…',
                                           self._sender(lm.sender) if lm.sender else None))
        keys = [f'p{i}' for i in range(min(len(photos), MEDIA_MAX))]
        if keys:
            blocks.append(F.rich_photos([F.PHOTO_SRC + k for k in keys]))
        body = '\n'.join(x for x in [msg.text] + stubs if x)
        blocks.append(F.rich_paragraph(body))
        for i, (k, n, get) in enumerate(getters):
            got = self._fetch(k, n, get, cid)
            if isinstance(got, str):
                blocks.append(F.rich_paragraph(got))
            else:
                files[f'f{i}'] = got
                blocks.append(F.rich_audio(f'f{i}') if got[0] in ('voice', 'audio') else F.rich_document(f'f{i}'))
        if lt == 'FORWARD' and lm is not None:
            src = _extra(msg.link, 'chat_name') or (self._sender(lm.sender) if lm.sender else None)
            blocks.append(F.rich_fwd([(src, ' '.join(x for x in (lm.text, describe(lm)) if x))]))
        html = ''.join(blocks)
        if not html:
            return []
        pics = list(zip(keys, photos))

        def send(by_url):
            uploads = dict(files)
            out = html
            lost = 0
            for key, url in pics:
                src = f'<img src="{F.PHOTO_SRC}{key}"/>'
                if by_url:
                    out = out.replace(src, f'<img src="{F.esc_attr(url)}"/>')
                    continue
                try:
                    uploads[key] = ('photo', f'{key}.jpg', self.conn.download(url, UPLOAD_LIMIT))
                    out = out.replace(src, f'<img src="tg://photo?id={key}"/>')
                except (IOError, TooBig) as e:
                    log.warning('max chat %s: photo download failed (%s)', cid, type(e).__name__)
                    out = out.replace(src, '')
                    lost += 1
            out = out.replace('<tg-collage></tg-collage>', '')
            if lost:
                out += F.rich_paragraph(f'[фото ×{lost}] не удалось переслать, {OPEN_IN_MAX}')
            if edit_id:
                return self.tg.edit_rich(self.chat_id, edit_id, out, preview=not pics and not files,
                                         uploads=uploads or None)['message_id']
            return self.tg.send_rich(self.chat_id, out, thread, reply_to=reply_to, silent=own,
                                     preview=not pics and not files, uploads=uploads or None)['message_id']

        return self._rich_attempt(send, bool(pics), f'max chat {cid}')

    def _send_plain(self, thread, msg, kind):
        cid = msg.chat_id
        own = msg.sender == self.conn.me_id
        lt, lm, _ = self._link(msg)
        prefix = []
        name, _uid = self._prefix(msg, kind)
        if name:
            prefix.append(F.header(name))
        reply_to = None
        if lt == 'REPLY' and lm is not None:
            reply_to = self.db.max_tg_for(cid, lm.id)
            if not reply_to:
                prefix.append(F.quote_line(lm.text or describe(lm) or '…'))
        atts = list(msg.attaches) + (list(lm.attaches) if lt == 'FORWARD' and lm is not None else [])
        if lt == 'FORWARD' and lm is not None:
            prefix.append(F.fwd_line(1, self._sender(lm.sender) if lm.sender else None, lm.text or describe(lm)))
        photos, getters, stubs = self._media(msg, atts)
        body = '\n'.join(x for x in [msg.text] + stubs if x)
        ids = []
        rt = lambda: reply_to if not ids else None
        for part in F.split_message(prefix, body):
            ids.append(self.tg.send_message(self.chat_id, part, thread, reply_to=rt(), silent=own,
                                            preview=False)['message_id'])
        for url in photos:
            try:
                ids.append(self.tg.send_media('photo', self.chat_id, url, thread, None, rt(), own)['message_id'])
                continue
            except ThreadNotFound:
                raise
            except TgError:
                pass
            try:
                data = self.conn.download(url, UPLOAD_LIMIT)
                ids.append(self.tg.send_media('document', self.chat_id, ('photo.jpg', data), thread, None, rt(),
                                              own)['message_id'])
            except (TgError, IOError, TooBig) as e:
                if isinstance(e, ThreadNotFound):
                    raise
                ids.append(self.tg.send_message(self.chat_id, F.esc(f'[фото] не удалось переслать, {OPEN_IN_MAX}'),
                                                thread, silent=own)['message_id'])
        for k, n, get in getters:
            got = self._fetch(k, n, get, cid)
            if isinstance(got, str):
                ids.append(self.tg.send_message(self.chat_id, F.esc(got), thread, silent=own)['message_id'])
                continue
            tk, tn, data = got
            tk = 'voice' if tk == 'voice' else 'document'
            ids.append(self.tg.send_media(tk, self.chat_id, (tn, data), thread, None, rt(), own)['message_id'])
        return ids


class Unsupported(Exception):
    pass


class MaxOut:
    """Telegram → MAX: сообщение владельца из темы MAX уходит в чат MAX."""

    def __init__(self, cfg, db, conn, tg):
        self.cfg, self.db, self.conn, self.tg = cfg, db, conn, tg
        self.chat_id = cfg.tg_chat_id

    def send(self, row, msg, text, reply, react):
        """reply(msg, text) — ответ в тему; react(msg) — ✍ об успехе."""
        cid = row['chat_id']
        try:
            attachments = self._attachments(msg)
        except Unsupported as e:
            reply(msg, str(e))
            return
        except (TgError, TgNetError, IOError, TooBig) as e:
            reply(msg, f'⚠️ Не отправлено в MAX: {_what(e)}')
            return

        reply_to = None
        r = msg.get('reply_to_message')
        if r and r.get('message_id') != msg.get('message_thread_id'):
            m = self.db.max_msg_by_tg(r['message_id'])
            if m and m['chat_id'] == cid and m['max_id']:
                reply_to = m['max_id']

        row_id = self.db.max_add_msg(cid, 'out', None, [msg['message_id']])
        self.conn.begin_send(cid)
        try:
            sent = self.conn.call(lambda c: c.send_message(cid, text or None, reply_to, attachments or None),
                                  timeout=UPLOAD_TIMEOUT)
            if sent is not None:
                self.db.max_attach(row_id, sent.id)
        except (MaxError, MaxNetError) as e:
            self.db.max_delete_msg(row_id)
            log.warning('tg %s: not sent to MAX: %s', msg.get('message_id'), type(e).__name__)
            reply(msg, f'⚠️ Не отправлено в MAX: {_what(e)}')
            return
        finally:
            self.conn.end_send(cid)
        log.info('tg %s -> max chat %s: sent (max %s)', msg['message_id'], cid, sent and sent.id)
        react(msg)
        if self.cfg.mark_read_on_reply:
            last = self.db.conn.execute(
                "SELECT max_id FROM max_msgs WHERE chat_id=? AND direction='in' AND max_id IS NOT NULL "
                'ORDER BY id DESC LIMIT 1', (cid,)).fetchone()
            if last:
                try:
                    self.conn.call(lambda c: c.read_message(last[0], cid))
                except (MaxError, MaxNetError) as e:
                    log.warning('max chat %s: read failed: %s', cid, e)

    def react(self, row, emoji):
        """Реакция владельца из Telegram на сообщение MAX. Возвращает текст ошибки или None."""
        cid, mid = row['chat_id'], row['max_id']
        try:
            if emoji:
                self.conn.call(lambda c: c.add_reaction(cid, mid, R.tg_to_max(emoji)))
            else:
                self.conn.call(lambda c: c.remove_reaction(cid, mid))
        except (MaxError, MaxNetError) as e:
            log.warning('max chat %s msg %s: reaction not sent: %s', cid, mid, e)
            return f'⚠️ Реакция не ушла в MAX: {_what(e)}'
        log.info('max chat %s msg %s: owner reaction %s', cid, mid, 'set' if emoji else 'removed')
        return None

    def _attachments(self, msg):
        from pymax import File, Photo, Voice
        kind = next((k for k in ('photo', 'document', 'voice', 'video', 'animation', 'audio', 'video_note', 'sticker')
                     if msg.get(k)), None)
        if not kind:
            return []
        if kind == 'sticker':
            raise Unsupported('Стикеры не переносятся в MAX')
        if kind == 'photo':
            ph = max(msg['photo'], key=lambda p: (p.get('file_size') or 0, p.get('width', 0) * p.get('height', 0)))
            return [Photo(self._tg_file(ph), name='photo.jpg')]
        obj = msg[kind]
        if kind == 'voice':
            return [Voice(self._tg_file(obj), name='voice.ogg', duration=int(obj.get('duration') or 1) * 1000)]
        default = {'document': 'file', 'video': 'video.mp4', 'animation': 'animation.mp4',
                   'audio': 'audio.mp3', 'video_note': 'video.mp4'}[kind]
        return [File(self._tg_file(obj), name=obj.get('file_name') or default)]

    def _tg_file(self, obj):
        if (obj.get('file_size') or 0) > DOWNLOAD_LIMIT:
            raise Unsupported('Файл больше 20 МБ — бот Telegram не может его скачать')
        f = self.tg.get_file(obj['file_id'])
        return self.tg.download(f['file_path'])


def _what(e):
    if isinstance(e, MaxError):
        return f'[{e.code}] {e.message}' if e.message else str(e.code)
    if isinstance(e, MaxNetError):
        return f'нет связи с MAX ({e})'
    if isinstance(e, TooBig):
        return 'файл слишком большой'
    return str(e) or type(e).__name__
