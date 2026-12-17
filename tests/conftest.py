"""Фейковые ВК и Telegram — тесты без сети."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Config  # noqa: E402
from app.db import DB  # noqa: E402
from app.formatting import peer_kind  # noqa: E402
from app.tg_client import TgError, ThreadNotFound  # noqa: E402

CHAT = -1001234567890
OWNER = 42
ME = 1
CHAT_PEER = 2000000001


class FakeTG:
    def __init__(self):
        self.calls = []
        self.next_msg = 100
        self.next_thread = 10
        self.gone_threads = set()
        self.reject_urls = False
        self.reject_text = None   # TgError для sendMessage
        self.reject_rich = None   # TgError для sendRichMessage
        self.sticker_sets = {}

    def _msg(self, thread):
        if thread in self.gone_threads:
            raise ThreadNotFound(400, 'Bad Request: message thread not found')
        self.next_msg += 1
        return {'message_id': self.next_msg}

    def sent(self, method=None):
        return [kw for m, kw in self.calls if method is None or m == method]

    def send_message(self, chat_id, text, thread_id=None, reply_to=None, silent=False, preview=True, html=True):
        if self.reject_text and 'не удалось' not in text:
            raise self.reject_text
        r = self._msg(thread_id)
        self.calls.append(('send_message', dict(chat_id=chat_id, text=text, thread_id=thread_id, reply_to=reply_to,
                                                silent=silent, preview=preview, id=r['message_id'])))
        return r

    def send_rich(self, chat_id, html, thread_id=None, reply_to=None, silent=False, preview=True, uploads=None):
        if self.reject_rich:
            raise self.reject_rich
        if self.reject_urls and not uploads and '<img src="http' in html:
            raise TgError(400, 'Bad Request: failed to get HTTP URL content')
        r = self._msg(thread_id)
        self.calls.append(('send_rich', dict(html=html, thread_id=thread_id, reply_to=reply_to, silent=silent,
                                             preview=preview, uploads=uploads, id=r['message_id'])))
        return r

    def edit_rich(self, chat_id, message_id, html, preview=True, uploads=None):
        if self.reject_rich:
            raise self.reject_rich
        self.calls.append(('edit_rich', dict(message_id=message_id, html=html, preview=preview, uploads=uploads)))
        return {'message_id': message_id}

    def send_media(self, kind, chat_id, media, thread_id=None, caption=None, reply_to=None, silent=False, extra=None):
        if isinstance(media, str) and self.reject_urls:
            raise TgError(400, 'Bad Request: failed to get HTTP URL content')
        r = self._msg(thread_id)
        self.calls.append(('send_media', dict(kind=kind, media=media, thread_id=thread_id, caption=caption,
                                              reply_to=reply_to, silent=silent, extra=extra, id=r['message_id'])))
        return r

    def send_media_group(self, chat_id, photos, thread_id=None, caption=None, reply_to=None, silent=False):
        if self.reject_urls:
            raise TgError(400, 'Bad Request: failed to get HTTP URL content')
        msgs = [self._msg(thread_id) for _ in photos]
        self.calls.append(('send_media_group', dict(photos=photos, thread_id=thread_id, caption=caption,
                                                    reply_to=reply_to, ids=[m['message_id'] for m in msgs])))
        return msgs

    def create_topic(self, chat_id, name, kind=None):
        self.next_thread += 1
        self.calls.append(('create_topic', dict(name=name, kind=kind, thread_id=self.next_thread)))
        return self.next_thread

    def edit_topic(self, chat_id, thread_id, name):
        if thread_id in self.gone_threads:
            raise ThreadNotFound(400, 'Bad Request: message thread not found')
        self.calls.append(('edit_topic', dict(thread_id=thread_id, name=name)))
        return True

    def close_topic(self, chat_id, thread_id):
        self.calls.append(('close_topic', dict(thread_id=thread_id)))
        return True

    def reopen_topic(self, chat_id, thread_id):
        self.calls.append(('reopen_topic', dict(thread_id=thread_id)))
        return True

    def react(self, chat_id, message_id, emoji):
        self.calls.append(('react', dict(message_id=message_id, emoji=emoji)))
        return True

    def get_me(self):
        return {'id': 999, 'username': 'vk2tg_test_bot'}

    def get_sticker_set(self, name):
        if name not in self.sticker_sets:
            raise TgError(400, 'Bad Request: STICKERSET_INVALID')
        return {'name': name, 'stickers': self.sticker_sets[name]}

    def _emoji(self, name, image):
        n = sum(len(v) for v in self.sticker_sets.values()) + 1
        self.sticker_sets.setdefault(name, []).append({'custom_emoji_id': f'e{n}', 'file_id': f'f{n}'})

    def create_emoji_set(self, user_id, name, title, image):
        self.calls.append(('create_emoji_set', dict(user_id=user_id, name=name, image=image)))
        self._emoji(name, image)
        return True

    def add_emoji(self, user_id, name, image):
        self.calls.append(('add_emoji', dict(user_id=user_id, name=name, image=image)))
        self._emoji(name, image)
        return True

    def get_file(self, file_id):
        self.calls.append(('get_file', dict(file_id=file_id)))
        return {'file_path': f'files/{file_id}'}

    def download(self, file_path, limit=None):
        return b'tgfile:' + file_path.encode()


class FakeVK:
    def __init__(self):
        self.messages = {}
        self.sent = []
        self.read = []
        self.downloads = []
        self.uploads = []
        self.people = {1: ('Я Сам', 2), 2: ('Анна Иванова', 1), 3: ('Пётр Петров', 2)}
        self.acc = {3: 'Петра Петрова', 2: 'Анну Иванову'}
        self.chats = {CHAT_PEER: 'Беседа друзей'}
        self.groups = {-5: 'Клуб любителей'}
        self.next_id = 5000
        self.send_errors = []      # исключения по очереди для send
        self.on_send = None
        self.unread = []
        self.histories = {}
        self.last_id = 0
        self.peer_info_calls = 0
        self.download_error = None
        self.avatars = {2: ('ph2', 'https://vk.test/a2.jpg'), 3: ('ph3', 'https://vk.test/a3.jpg')}
        self.avatar_calls = 0

    def me(self):
        return {'id': ME, 'name': 'Я Сам', 'sex': 2}

    def check_token(self):
        return self.me()

    def get_message(self, mid):
        return self.messages.get(mid)

    def users(self, ids, case='nom'):
        out = {}
        for i in ids:
            if i in self.people:
                name, sex = self.people[i]
                out[i] = {'id': i, 'name': self.acc.get(i, name) if case == 'acc' else name, 'sex': sex}
            elif i in self.groups:
                out[i] = {'id': i, 'name': self.groups[i], 'sex': None}
        return out

    def avatar(self, i):
        self.avatar_calls += 1
        return self.avatars.get(i)

    def name(self, i):
        return (self.users([i]).get(i) or {}).get('name') or str(i)

    def peer_info(self, peer):
        self.peer_info_calls += 1
        kind = peer_kind(peer)
        if kind == 'chat':
            return kind, self.chats.get(peer, 'Беседа')
        return kind, self.name(peer)

    def send(self, peer_id, text, random_id, forward=None, reply_to=None, attachment=None,
             captcha_sid=None, captcha_key=None):
        if self.on_send:
            self.on_send(peer_id, random_id)
        if self.send_errors:
            raise self.send_errors.pop(0)
        self.next_id += 1
        self.sent.append(dict(peer_id=peer_id, text=text, random_id=random_id, forward=forward, reply_to=reply_to,
                              attachment=attachment, captcha_sid=captcha_sid, captcha_key=captcha_key,
                              id=self.next_id))
        return self.next_id

    def mark_read(self, peer):
        self.read.append(peer)

    def unread_conversations(self):
        return self.unread

    def history(self, peer, count):
        return self.histories.get(peer, [])[:count]

    def last_message_id(self):
        return self.last_id

    def download(self, url, limit):
        if self.download_error:
            raise self.download_error
        self.downloads.append(url)
        return b'vkfile'

    def upload_photo(self, peer_id, filename, data):
        self.uploads.append(('photo', peer_id, filename, data))
        return 'photo1_77_key'

    def upload_doc(self, peer_id, filename, data, kind='doc'):
        self.uploads.append((kind, peer_id, filename, data))
        return 'doc1_88'


def vkmsg(mid, peer, text='', from_id=None, out=0, **kw):
    m = {'id': mid, 'peer_id': peer, 'text': text, 'out': out, 'date': 1_790_000_000,
         'from_id': from_id if from_id is not None else (ME if out else peer),
         'conversation_message_id': mid - 4000, 'attachments': []}
    m.update(kw)
    return m


def tgmsg(mid, text='', thread=None, from_id=OWNER, **kw):
    m = {'message_id': mid, 'chat': {'id': CHAT, 'type': 'supergroup'}, 'from': {'id': from_id, 'is_bot': False},
         'date': 1_790_000_000}
    if text:
        m['text'] = text
    if thread is not None:
        m['message_thread_id'] = thread
        m['is_topic_message'] = True
    m.update(kw)
    return m


@pytest.fixture
def cfg(tmp_path):
    return Config(vk_token='vk1.a.test-token-value', tg_token='123456:' + 'A' * 35, tg_chat_id=CHAT,
                  owner_tg_id=OWNER, db_path=str(tmp_path / 'vk2tg.db'), rich_messages=False, avatars=False)


@pytest.fixture
def db(cfg):
    d = DB(cfg.db_path)
    yield d
    d.close()


@pytest.fixture
def tg():
    return FakeTG()


@pytest.fixture
def vk():
    return FakeVK()
