"""Telegram Bot API напрямую через requests.

429 — ждём retry_after и повторяем; сетевые ошибки и 5xx — до 3 повторов с паузой.
Текст исключений никогда не содержит URL (в нём токен бота).
"""
import json
import logging
import time

import requests

log = logging.getLogger('tg')

API = 'https://api.telegram.org'
NET_RETRIES = 3
NET_PAUSE = 3
MAX_429 = 10
UPLOAD_LIMIT = 50 * 1024 * 1024      # больше бот загрузить не может
DOWNLOAD_LIMIT = 20 * 1024 * 1024    # getFile отдаёт файлы до 20 МБ

RICH_MEDIA = {'photo': 'photo', 'document': 'document', 'voice': 'voice_note', 'audio': 'audio'}

# цвета значков тем, которые разрешает Bot API
TOPIC_COLORS = {'user': 0x6FB9F0, 'chat': 0x8EEE98, 'group': 0xFFD67E, 'max': 0xCB86DB}   # max — все темы MAX


class TgError(Exception):
    def __init__(self, code, description):
        super().__init__(f'{code}: {description}')
        self.code = code
        self.description = description or ''


class ThreadNotFound(TgError):
    pass


class TgNetError(Exception):
    """Telegram недоступен (после повторов). Временная ошибка."""


def _is_thread_gone(desc):
    d = desc.lower()
    return 'message thread not found' in d or 'topic_deleted' in d or 'topic not found' in d


class TG:
    def __init__(self, token, session=None, sleep=time.sleep, proxy=None):
        self.base = f'{API}/bot{token}/'
        self.file_base = f'{API}/file/bot{token}/'
        self.http = session or requests.Session()
        if proxy and session is None:
            self.http.proxies = {'http': proxy, 'https': proxy}
        self.sleep = sleep
        self._me = None

    # --- транспорт ---
    def call(self, method, params=None, files=None, timeout=35):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        net_fail = 0
        rate_hits = 0
        while True:
            try:
                if files:
                    data = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
                            for k, v in params.items()}
                    r = self.http.post(self.base + method, data=data, files=files, timeout=timeout)
                else:
                    r = self.http.post(self.base + method, json=params, timeout=timeout)
                try:
                    j = r.json()
                except ValueError:
                    raise _Transient(f'HTTP {r.status_code}')
                if j.get('ok'):
                    return j.get('result')
                code = j.get('error_code') or r.status_code
                desc = j.get('description', '')
                if code == 429 and rate_hits < MAX_429:
                    rate_hits += 1
                    wait = (j.get('parameters') or {}).get('retry_after', 5)
                    log.warning('%s: 429, ждём %s с', method, wait)
                    self.sleep(wait + 0.5)
                    continue
                if code >= 500:
                    raise _Transient(f'{code}')
                if code == 400 and _is_thread_gone(desc):
                    raise ThreadNotFound(code, desc)
                raise TgError(code, desc)
            except (_Transient, requests.RequestException) as e:
                if isinstance(e, requests.exceptions.InvalidSchema) and 'SOCKS' in str(e):
                    raise TgNetError(f'{method}: для SOCKS-прокси установите PySocks (pip install "requests[socks]")') from None
                net_fail += 1
                what = str(e) if isinstance(e, _Transient) else type(e).__name__
                if net_fail > NET_RETRIES:
                    raise TgNetError(f'{method}: {what}') from None
                log.warning('%s: %s, повтор %d/%d', method, what, net_fail, NET_RETRIES)
                self.sleep(NET_PAUSE * net_fail)

    # --- общие ---
    def get_me(self):
        if self._me is None:
            self._me = self.call('getMe')
        return self._me

    def get_chat(self, chat_id):
        return self.call('getChat', {'chat_id': chat_id})

    def get_chat_member(self, chat_id, user_id):
        return self.call('getChatMember', {'chat_id': chat_id, 'user_id': user_id})

    def get_updates(self, offset=None, timeout=50, allowed=('message', 'edited_message')):
        return self.call('getUpdates', {'offset': offset, 'timeout': timeout, 'allowed_updates': list(allowed)},
                         timeout=timeout + 15)

    # --- отправка ---
    @staticmethod
    def _common(chat_id, thread_id, reply_to, silent):
        p = {'chat_id': chat_id, 'message_thread_id': thread_id}
        if reply_to:
            p['reply_parameters'] = {'message_id': reply_to, 'allow_sending_without_reply': True}
        if silent:
            p['disable_notification'] = True
        return p

    def send_message(self, chat_id, text, thread_id=None, reply_to=None, silent=False, preview=True, html=True):
        p = self._common(chat_id, thread_id, reply_to, silent)
        p['text'] = text
        if html:
            p['parse_mode'] = 'HTML'
        if not preview:
            p['link_preview_options'] = {'is_disabled': True}
        return self.call('sendMessage', p)

    def send_rich(self, chat_id, html, thread_id=None, reply_to=None, silent=False, preview=True, uploads=None):
        """Rich message (Bot API 10.1+) из rich HTML. uploads: {id: (вид, имя файла, bytes)}, вид — photo,
        document, voice или audio; html ссылается на них как tg://photo?id=…, tg://document?id=…, tg://audio?id=…"""
        p = self._common(chat_id, thread_id, reply_to, silent)
        return self._rich('sendRichMessage', p, html, preview, uploads)

    def edit_rich(self, chat_id, message_id, html, preview=True, uploads=None):
        """Заменить содержимое rich-сообщения бота (editMessageText с rich_message); uploads — как в send_rich."""
        return self._rich('editMessageText', {'chat_id': chat_id, 'message_id': message_id}, html, preview, uploads)

    def _rich(self, method, p, html, preview, uploads):
        rich = {'html': html}
        files = None
        if uploads:
            rich['media'] = [{'id': k, 'media': {'type': RICH_MEDIA[kind], 'media': f'attach://{k}'}}
                             for k, (kind, _, _) in uploads.items()]
            files = {k: (name, data) for k, (_, name, data) in uploads.items()}
        p['rich_message'] = rich
        if not preview:
            p['link_preview_options'] = {'is_disabled': True}
        return self.call(method, p, files=files, timeout=300 if files else 60)

    def send_media(self, kind, chat_id, media, thread_id=None, caption=None, reply_to=None, silent=False, extra=None):
        """kind: photo | document | voice. media — URL (str) или (имя файла, bytes)."""
        method = {'photo': 'sendPhoto', 'document': 'sendDocument', 'voice': 'sendVoice'}[kind]
        p = self._common(chat_id, thread_id, reply_to, silent)
        if caption:
            p['caption'] = caption
            p['parse_mode'] = 'HTML'
        p.update(extra or {})
        if isinstance(media, str):
            p[kind] = media
            return self.call(method, p, timeout=90)
        name, data = media
        return self.call(method, p, files={kind: (name, data)}, timeout=180)

    def send_media_group(self, chat_id, photos, thread_id=None, caption=None, reply_to=None, silent=False):
        """Альбом из фото по URL (2–10 штук). Возвращает список сообщений."""
        items = []
        for i, url in enumerate(photos):
            it = {'type': 'photo', 'media': url}
            if i == 0 and caption:
                it['caption'] = caption
                it['parse_mode'] = 'HTML'
            items.append(it)
        p = self._common(chat_id, thread_id, reply_to, silent)
        p['media'] = items
        return self.call('sendMediaGroup', p, timeout=120)

    def react(self, chat_id, message_id, emoji):
        """Реакция бота на сообщение; emoji=None — убрать."""
        return self.call('setMessageReaction', {'chat_id': chat_id, 'message_id': message_id,
                                                'reaction': [{'type': 'emoji', 'emoji': emoji}] if emoji else []})

    # --- темы ---
    def create_topic(self, chat_id, name, kind=None):
        p = {'chat_id': chat_id, 'name': name}
        if kind in TOPIC_COLORS:
            p['icon_color'] = TOPIC_COLORS[kind]
        return self.call('createForumTopic', p)['message_thread_id']

    def edit_topic(self, chat_id, thread_id, name):
        return self.call('editForumTopic', {'chat_id': chat_id, 'message_thread_id': thread_id, 'name': name})

    def close_topic(self, chat_id, thread_id):
        return self._topic_toggle('closeForumTopic', chat_id, thread_id)

    def reopen_topic(self, chat_id, thread_id):
        return self._topic_toggle('reopenForumTopic', chat_id, thread_id)

    def _topic_toggle(self, method, chat_id, thread_id):
        try:
            return self.call(method, {'chat_id': chat_id, 'message_thread_id': thread_id})
        except TgError as e:
            if 'TOPIC_NOT_MODIFIED' in e.description:   # уже закрыта/открыта
                return True
            raise

    # --- набор кастомных эмодзи (аватарки) ---
    def get_sticker_set(self, name):
        return self.call('getStickerSet', {'name': name})

    def create_emoji_set(self, user_id, name, title, image):
        return self.call('createNewStickerSet', {
            'user_id': user_id, 'name': name, 'title': title, 'sticker_type': 'custom_emoji',
            'stickers': [{'sticker': 'attach://e', 'format': 'static', 'emoji_list': ['👤']}]},
            files={'e': ('e.webp', image, 'image/webp')}, timeout=60)

    def add_emoji(self, user_id, name, image):
        return self.call('addStickerToSet', {
            'user_id': user_id, 'name': name,
            'sticker': {'sticker': 'attach://e', 'format': 'static', 'emoji_list': ['👤']}},
            files={'e': ('e.webp', image, 'image/webp')}, timeout=60)

    # --- файлы ---
    def get_file(self, file_id):
        return self.call('getFile', {'file_id': file_id})

    def download(self, file_path, limit=DOWNLOAD_LIMIT):
        return fetch(self.http, self.file_base + file_path, limit, what='telegram file')


class _Transient(Exception):
    pass


class TooBig(Exception):
    pass


def fetch(http, url, limit, what='file', timeout=60):
    """Скачать в память не больше limit байт. Исключение без URL в тексте."""
    try:
        with http.get(url, stream=True, timeout=timeout) as r:
            if r.status_code != 200:
                raise IOError(f'{what}: HTTP {r.status_code}')
            size = int(r.headers.get('Content-Length') or 0)
            if size > limit:
                raise TooBig(f'{what}: {size} байт')
            buf = bytearray()
            for chunk in r.iter_content(65536):
                buf += chunk
                if len(buf) > limit:
                    raise TooBig(f'{what}: больше {limit} байт')
            return bytes(buf)
    except requests.RequestException as e:
        raise IOError(f'{what}: {type(e).__name__}') from None
