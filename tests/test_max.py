"""MAX ⇄ Telegram: модели PyMax настоящие, соединение — фейковое (без сети)."""
import asyncio
import threading

import pytest
from pymax.types.domain import Chat, Message, User

from app.bridge_max import MaxIn, MaxOut, TOPIC_SUFFIX, audio_kind, control_text
from app.bridge_out import BridgeOut
from app.config import _phone, load
from app.max_client import MaxError, MaxNetError, user_name
from conftest import CHAT, OWNER, tgmsg

ME = 100
ANNA = 200
DIALOG = ME ^ ANNA
GROUP = -555


def mmsg(mid, chat_id, text='', sender=ANNA, time_=1_790_000_000_000 + 1, **kw):
    d = {'id': mid, 'chatId': chat_id, 'sender': sender, 'text': text, 'time': time_ + mid, 'type': 'USER'}
    d.update(kw)
    return Message.model_validate(d)


def user(uid, name):
    return User.model_validate({'id': uid, 'names': [{'name': name, 'type': 'NAME'}]})


class FakeClient:
    def __init__(self, conn):
        self.conn = conn

    async def get_users(self, ids):
        return [self.conn.people[i] for i in ids if i in self.conn.people]

    async def get_chat(self, cid):
        return self.conn.chat_models[cid]

    async def send_message(self, chat_id, text=None, reply_to=None, attachments=None):
        if self.conn.send_error:
            raise self.conn.send_error
        self.conn.next_id += 1
        self.conn.sent.append(dict(chat_id=chat_id, text=text, reply_to=reply_to, attachments=attachments,
                                   id=self.conn.next_id))
        if self.conn.on_send:
            self.conn.on_send(self.conn.next_id)
        return mmsg(self.conn.next_id, chat_id, text or '', sender=ME)

    async def read_message(self, mid, cid):
        self.conn.read.append((cid, mid))

    async def fetch_history(self, cid, backward=30):
        return self.conn.histories.get(cid, [])

    async def get_file_by_id(self, cid, mid, fid):
        return type('R', (), {'url': f'https://max.test/file{fid}'})()


class FakeConn:
    """Как MaxConn, но call() выполняет корутину сразу."""

    def __init__(self):
        from app.max_client import MaxConn
        self._real = MaxConn('+70000000000', '/nonexistent')
        self.me_id = ME
        self.people = {ME: user(ME, 'Я Сам'), ANNA: user(ANNA, 'Анна Иванова'), 300: user(300, 'Пётр')}
        self.chat_models = {
            DIALOG: Chat.model_validate({'id': DIALOG, 'type': 'DIALOG', 'status': 'ACTIVE', 'owner': ME,
                                         'participants': {str(ME): 0, str(ANNA): 0}}),
            GROUP: Chat.model_validate({'id': GROUP, 'type': 'CHAT', 'status': 'ACTIVE', 'owner': ANNA,
                                        'title': 'Семья', 'participants': {str(ME): 0, str(ANNA): 0}}),
        }
        self.sent, self.read, self.histories, self.downloads = [], [], {}, []
        self.next_id = 9000
        self.send_error = None
        self.on_send = None
        self.client = FakeClient(self)
        self.state = 'ok'
        self.last_event = None
        self._users, self._chats = {}, {}
        self._sending, self._sending_cv = {}, threading.Condition()

    def call(self, fn, timeout=None):
        try:
            return asyncio.run(fn(self.client))
        except (MaxError, MaxNetError):
            raise

    users = lambda self, ids: type(self._real).users(self, ids)
    name = lambda self, uid: type(self._real).name(self, uid)
    chat = lambda self, cid, refresh=False: type(self._real).chat(self, cid, refresh)
    remember_chat = lambda self, c: type(self._real).remember_chat(self, c)
    avatar = lambda self, uid: None
    begin_send = lambda self, cid: type(self._real).begin_send(self, cid)
    end_send = lambda self, cid: type(self._real).end_send(self, cid)
    wait_sends = lambda self, cid, timeout=1: type(self._real).wait_sends(self, cid, timeout)

    def download(self, url, limit):
        self.downloads.append(url)
        return b'OggS....' if 'voice' in url else b'data'


@pytest.fixture
def conn():
    return FakeConn()


@pytest.fixture
def mx(cfg, db, conn, tg):
    return MaxIn(cfg, db, conn, tg)


def test_dialog_creates_topic_once(mx, tg, db):
    mx.handle(mmsg(1, DIALOG, 'привет'))
    mx.handle(mmsg(2, DIALOG, 'как дела'))
    topics = tg.sent('create_topic')
    assert len(topics) == 1
    assert topics[0]['name'] == 'Анна Иванова' + TOPIC_SUFFIX and topics[0]['kind'] == 'max'
    texts = [c['text'] for c in tg.sent('send_message')]
    assert texts == ['привет', 'как дела']   # в личке без шапки
    assert db.max_msg_exists(DIALOG, 1) and db.max_msg_exists(DIALOG, 2)


def test_duplicate_ignored(mx, tg):
    m = mmsg(1, DIALOG, 'x')
    mx.handle(m)
    mx.handle(m)
    assert len(tg.sent('send_message')) == 1


def test_group_has_sender_header(mx, tg):
    mx.handle(mmsg(5, GROUP, 'всем привет'))
    assert tg.sent('create_topic')[0]['name'] == 'Семья' + TOPIC_SUFFIX
    assert tg.sent('send_message')[0]['text'] == '<b>Анна Иванова</b>\nвсем привет'


def test_same_ids_as_vk_do_not_collide(mx, tg, db):
    db.save_chat(DIALOG, 77, 'ВК-диалог', 'user')   # тот же номер у диалога ВК
    mx.handle(mmsg(1, DIALOG, 'max'))
    assert len(tg.sent('create_topic')) == 1
    assert db.get_chat(DIALOG)['thread_id'] == 77


def test_reply_maps_to_telegram_message(mx, tg):
    mx.handle(mmsg(1, DIALOG, 'вопрос'))
    first = tg.sent('send_message')[0]['id']
    orig = mmsg(1, DIALOG, 'вопрос').model_dump(by_alias=True)
    mx.handle(mmsg(2, DIALOG, 'ответ', link={'type': 'REPLY', 'chatId': DIALOG, 'message': orig}))
    assert tg.sent('send_message')[1]['reply_to'] == first


def test_unknown_reply_is_quoted(mx, tg):
    orig = {'id': 77, 'time': 1, 'type': 'USER', 'sender': ME, 'text': 'старое сообщение'}
    mx.handle(mmsg(2, DIALOG, 'ответ', link={'type': 'REPLY', 'chatId': DIALOG, 'message': orig}))
    assert '↪ <i>старое сообщение</i>' in tg.sent('send_message')[0]['text']


def test_photo_and_file(mx, tg, conn):
    atts = [{'_type': 'PHOTO', 'baseUrl': 'https://max.test/p.jpg', 'width': 1, 'height': 1, 'photoId': 1,
             'photoToken': 't'},
            {'_type': 'FILE', 'fileId': 9, 'name': 'отчёт.pdf', 'size': 10, 'token': 't'}]
    mx.handle(mmsg(1, DIALOG, 'смотри', attaches=atts))
    media = tg.sent('send_media')
    assert media[0]['kind'] == 'photo' and media[0]['media'] == 'https://max.test/p.jpg'
    assert media[1]['kind'] == 'document' and media[1]['media'] == ('отчёт.pdf', b'data')
    assert 'https://max.test/file9' in conn.downloads


def test_voice_ogg_goes_as_voice(mx, tg):
    atts = [{'_type': 'AUDIO', 'url': 'https://max.test/voice.ogg', 'duration': 3}]
    mx.handle(mmsg(1, DIALOG, attaches=atts))
    assert tg.sent('send_media')[0]['kind'] == 'voice'


def test_rich_message(cfg, db, conn, tg):
    from dataclasses import replace
    mx = MaxIn(replace(cfg, rich_messages=True), db, conn, tg)
    atts = [{'_type': 'PHOTO', 'baseUrl': 'https://max.test/p.jpg', 'width': 1, 'height': 1, 'photoId': 1,
             'photoToken': 't'}, {'_type': 'STICKER', 'url': 'u', 'stickerId': 1, 'width': 1, 'time': 1,
                                  'stickerType': 'STATIC', 'audio': False, 'height': 1}]
    mx.handle(mmsg(5, GROUP, 'текст', attaches=atts))
    r = tg.sent('send_rich')[0]
    assert r['html'].startswith('<p><a name="from"></a><b><a href="#from">Анна Иванова</a></b></p>')
    assert '<img src="https://max.test/p.jpg"/>' in r['html']
    assert '[стикер]' in r['html']


def test_rich_dialog_has_green_name(cfg, db, conn, tg):
    from dataclasses import replace
    mx = MaxIn(replace(cfg, rich_messages=True), db, conn, tg)
    mx.handle(mmsg(1, DIALOG, 'привет'))
    assert tg.sent('send_rich')[0]['html'] == ('<p><a name="from"></a><b><a href="#from">Анна Иванова</a></b></p>'
                                              '<p>привет</p>')


def test_own_echo_waits_and_is_skipped(cfg, db, conn, tg):
    """Эхо ответа из Telegram приходит событием, пока MaxOut ещё пишет id в БД."""
    mx = MaxIn(cfg, db, conn, tg)
    mx.handle(mmsg(1, DIALOG, 'привет'))
    thread = tg.sent('create_topic')[0]['thread_id']
    out = BridgeOut(cfg, db, None, tg, None, MaxOut(cfg, db, conn, tg))
    echoes = []
    conn.on_send = lambda mid: echoes.append(mmsg(mid, DIALOG, 'ответ', sender=ME, time_=1_790_000_000_100))
    out.handle_update({'update_id': 1, 'message': tgmsg(50, 'ответ', thread=thread)})
    assert conn.sent[0]['chat_id'] == DIALOG and conn.sent[0]['text'] == 'ответ'
    n = len(tg.sent('send_message'))
    mx.handle(echoes[0])
    assert len(tg.sent('send_message')) == n   # эхо не переслано
    assert tg.sent('react')[0]['message_id'] == 50
    assert conn.read == [(DIALOG, 1)]


def test_own_from_phone_mirrored(mx, tg):
    mx.handle(mmsg(3, DIALOG, 'с телефона', sender=ME))
    m = tg.sent('send_message')[0]
    assert m['text'] == '<b>Я</b>\nс телефона' and m['silent']


def test_reply_from_telegram_uses_max_id(cfg, db, conn, tg, mx):
    mx.handle(mmsg(1, DIALOG, 'вопрос'))
    tg_id = tg.sent('send_message')[0]['id']
    thread = tg.sent('create_topic')[0]['thread_id']
    out = BridgeOut(cfg, db, None, tg, None, MaxOut(cfg, db, conn, tg))
    out.handle_update({'update_id': 1, 'message': tgmsg(51, 'да', thread=thread,
                                                        reply_to_message={'message_id': tg_id})})
    assert conn.sent[0]['reply_to'] == 1


def test_send_error_reported(cfg, db, conn, tg, mx):
    mx.handle(mmsg(1, DIALOG, 'вопрос'))
    thread = tg.sent('create_topic')[0]['thread_id']
    conn.send_error = MaxError('chat.denied', 'Нельзя писать')
    out = BridgeOut(cfg, db, None, tg, None, MaxOut(cfg, db, conn, tg))
    out.handle_update({'update_id': 1, 'message': tgmsg(52, 'да', thread=thread)})
    assert 'Не отправлено в MAX: [chat.denied] Нельзя писать' in tg.sent('send_message')[-1]['text']
    assert not tg.sent('react')
    assert db.max_msg_by_tg(52) is None


def test_topic_close_mutes_max_chat(cfg, db, conn, tg, mx):
    mx.handle(mmsg(1, DIALOG, 'a'))
    thread = tg.sent('create_topic')[0]['thread_id']
    out = BridgeOut(cfg, db, None, tg, None, MaxOut(cfg, db, conn, tg))
    out.handle_update({'update_id': 1, 'message': tgmsg(60, thread=thread, forum_topic_closed={})})
    assert db.max_chat(DIALOG)['status'] == 'muted'
    mx.handle(mmsg(2, DIALOG, 'b'))
    assert len(tg.sent('send_message')) == 1
    out.handle_update({'update_id': 2, 'message': tgmsg(61, thread=thread, forum_topic_reopened={})})
    assert db.max_chat(DIALOG)['status'] == 'active'


def test_catchup_first_run_and_missed(mx, tg, db, conn):
    chats = [conn.chat_models[DIALOG].model_copy(update={'last_message': mmsg(5, DIALOG, 'x')})]
    assert mx.catchup(chats) == 0          # первый запуск: только запомнить
    assert int(db.get_state('max_last_time')) == mmsg(5, DIALOG).time
    conn.histories[DIALOG] = [mmsg(5, DIALOG, 'старое'), mmsg(6, DIALOG, 'новое 1'), mmsg(7, DIALOG, 'новое 2')]
    chats = [conn.chat_models[DIALOG].model_copy(update={'last_message': mmsg(7, DIALOG, 'x')})]
    assert mx.catchup(chats) == 2
    assert [c['text'] for c in tg.sent('send_message')] == ['новое 1', 'новое 2']
    assert mx.catchup(chats) == 0


def test_control_title_renames_topic(mx, tg, db, conn):
    mx.handle(mmsg(1, GROUP, 'a'))
    conn.chat_models[GROUP] = conn.chat_models[GROUP].model_copy(update={'title': 'Родня'})
    mx.handle(mmsg(2, GROUP, attaches=[{'_type': 'CONTROL', 'event': 'title', 'title': 'Родня'}]))
    assert tg.sent('edit_topic')[0]['name'] == 'Родня' + TOPIC_SUFFIX
    assert 'переименовал(а) чат в «Родня»' in tg.sent('send_message')[-1]['text']


def test_kicked_archives_topic(mx, tg, db):
    mx.handle(mmsg(1, GROUP, 'a'))
    mx.handle(mmsg(2, GROUP, attaches=[{'_type': 'CONTROL', 'event': 'remove', 'userIds': [ME]}]))
    assert db.max_chat(GROUP)['status'] == 'archived'
    assert tg.sent('close_topic')


def test_channel_skipped_by_default(mx, tg, conn):
    conn.chat_models[-9] = Chat.model_validate({'id': -9, 'type': 'CHANNEL', 'status': 'ACTIVE', 'owner': 1,
                                                'title': 'Новости'})
    mx.handle(mmsg(1, -9, 'пост'))
    assert not tg.sent()


def test_helpers():
    assert audio_kind(b'OggS1234') == ('voice', 'voice.ogg')
    assert audio_kind(b'\x00\x00\x00\x18ftypM4A ') == ('audio', 'voice.m4a')
    assert user_name(user(1, 'Анна')) == 'Анна'
    assert _phone('8 (999) 123-45-67') == '+79991234567'
    a = type('A', (), {'event': 'add', 'model_extra': {'userIds': [3]}, 'user_ids': None, 'user_id': None,
                       'title': None})()
    assert control_text(a, 'Анна', {3: 'Пётр'}, False) == 'Анна добавил(а) Пётр'


def test_config_max(cfg):
    env = {'VK_TOKEN': 'x', 'TG_TOKEN': '123456:' + 'A' * 35, 'TG_CHAT_ID': str(CHAT), 'OWNER_TG_ID': str(OWNER),
           'MAX_PHONE': '+79991234567'}
    c = load(env)
    assert c.max_phone == '+79991234567' and not c.max_channels
    assert load({**env, 'MAX_PHONE': ''}).max_phone is None


def test_edit_replaces_rich_copy(cfg, db, conn, tg):
    from dataclasses import replace
    mx = MaxIn(replace(cfg, rich_messages=True), db, conn, tg)
    mx.handle(mmsg(5, GROUP, 'было'))
    copy = tg.sent('send_rich')[0]['id']
    mx.handle_event('edit', mmsg(5, GROUP, 'стало', status='EDITED'))
    mx.handle_event('edit', mmsg(5, GROUP, 'стало', status='EDITED'))
    e = tg.sent('edit_rich')
    assert len(e) == 1 and e[0]['message_id'] == copy and e[0]['html'].endswith('<p>стало</p>')


def test_edit_plain_goes_as_reply(mx, tg):
    mx.handle(mmsg(5, GROUP, 'было'))
    copy = tg.sent('send_message')[-1]['id']
    mx.handle_event('edit', mmsg(5, GROUP, 'стало', status='EDITED'))
    m = tg.sent('send_message')[-1]
    assert m['text'] == '<b>✏️ Изменено</b>\nстало' and m['reply_to'] == copy
    mx.handle_event('edit', mmsg(6, GROUP, 'не пересылали', status='EDITED'))
    assert tg.sent('send_message')[-1] is m
