"""Обёртка над vk_api: вызовы методов, имена/заголовки диалогов, отправка, загрузка вложений, long poll.

Ошибки ВК: 5 — токен недействителен (TokenInvalid), 6 — слишком часто (пауза 1 с, повтор),
14 — капча (CaptchaNeeded). Сеть — до 3 повторов. Повтор messages.send безопасен: ВК не отправляет
второй раз сообщение с тем же random_id.
"""
import json
import logging
import threading
import time
from urllib.parse import urlsplit

import re

import requests
import vk_api
from vk_api.exceptions import ApiError, ApiHttpError, Captcha
from vk_api.longpoll import VkEventType, VkLongPoll

from .formatting import CHAT_PEER_BASE, peer_kind
from .tg_client import fetch

log = logging.getLogger('vk')

API_VERSION = '5.199'
NAMES_TTL = 24 * 3600


class VkError(Exception):
    def __init__(self, code, message):
        super().__init__(f'[{code}] {message}')
        self.code = code
        self.message = message


class TokenInvalid(VkError):
    pass


class CaptchaNeeded(VkError):
    def __init__(self, sid, img, redirect_uri=None):
        super().__init__(14, 'нужна капча')
        self.sid, self.img, self.redirect_uri = sid, img, redirect_uri


class VkNetError(Exception):
    """ВК недоступен (после повторов). Временная ошибка."""


class _TimeoutSession(requests.Session):
    """vk_api не ставит таймаут на запросы к API — без него зависшее соединение повесит поток навсегда."""

    def request(self, *a, **kw):
        kw.setdefault('timeout', 40)
        return super().request(*a, **kw)


class VK:
    def __init__(self, token, api=None, sleep=time.sleep):
        if api is None:
            s = _TimeoutSession()
            s.headers['User-Agent'] = 'vk2tg/1.0'
            api = vk_api.VkApi(token=token, api_version=API_VERSION, session=s)
            api.error_handlers[6] = lambda e: None   # пусть поднимется: повторим сами с паузой 1 с
        self.api = api
        self.http = getattr(api, 'http', None) or requests.Session()
        self.sleep = sleep
        self._me = None
        self._names = {}
        self._lock = threading.Lock()

    def call(self, method, **params):
        net_fail = 0
        rps = 0
        while True:
            try:
                return self.api.method(method, params)
            except Captcha as c:
                raise CaptchaNeeded(c.sid, c.url or c.get_url(), getattr(c, 'redirect_uri', None)) from None
            except ApiHttpError as e:
                err = f'HTTP {getattr(e.response, "status_code", "?")}'
            except ApiError as e:
                msg = (e.error or {}).get('error_msg', '')
                if e.code == 6 and rps < 10:
                    rps += 1
                    self.sleep(1)
                    continue
                if e.code == 5:
                    raise TokenInvalid(5, msg) from None
                if e.code == 14:   # если обработчик капчи не сработал
                    err_d = e.error or {}
                    raise CaptchaNeeded(err_d.get('captcha_sid'), err_d.get('captcha_img'), err_d.get('redirect_uri')) from None
                raise VkError(e.code, msg) from None
            except (requests.RequestException, ValueError) as e:
                err = type(e).__name__
            net_fail += 1
            if net_fail > 3:
                raise VkNetError(f'{method}: {err}')
            log.warning('%s: %s, повтор %d/3', method, err, net_fail)
            self.sleep(2 * net_fail)

    # --- кто я ---
    def me(self):
        if self._me is None:
            u = self.call('users.get', fields='sex')[0]
            self._me = {'id': u['id'], 'name': f'{u.get("first_name", "")} {u.get("last_name", "")}'.strip(),
                        'sex': u.get('sex')}
        return self._me

    def check_token(self):
        """Живая проверка токена (без кэша) — для /status."""
        self._me = None
        return self.me()

    # --- сообщения ---
    def get_message(self, message_id):
        items = self.call('messages.getById', message_ids=message_id).get('items') or []
        return items[0] if items else None

    def send(self, peer_id, text, random_id, forward=None, reply_to=None, attachment=None,
             captcha_sid=None, captcha_key=None):
        p = {'peer_id': peer_id, 'random_id': random_id}
        if text:
            p['message'] = text
        if attachment:
            p['attachment'] = ','.join(attachment)
        if forward:
            p['forward'] = json.dumps(forward)
        if reply_to:
            p['reply_to'] = reply_to
        if captcha_sid and captcha_key:
            p['captcha_sid'], p['captcha_key'] = captcha_sid, captcha_key
        r = self.call('messages.send', **p)
        if isinstance(r, dict):   # на случай другого формата ответа
            r = r.get('message_id') or r.get('id')
        return r

    def message_by_cmid(self, peer_id, cmid):
        items = self.call('messages.getByConversationMessageId', peer_id=peer_id,
                          conversation_message_ids=cmid).get('items') or []
        return items[0] if items else None

    def send_reaction(self, peer_id, cmid, reaction_id):
        return self.call('messages.sendReaction', peer_id=peer_id, cmid=cmid, reaction_id=reaction_id)

    def delete_reaction(self, peer_id, cmid):
        return self.call('messages.deleteReaction', peer_id=peer_id, cmid=cmid)

    def mark_read(self, peer_id):
        return self.call('messages.markAsRead', peer_id=peer_id)

    def unread_conversations(self):
        return self.call('messages.getConversations', filter='unread', count=200).get('items') or []

    def history(self, peer_id, count):
        return self.call('messages.getHistory', peer_id=peer_id, count=count).get('items') or []

    def last_message_id(self):
        items = self.call('messages.getConversations', count=1).get('items') or []
        if not items:
            return 0
        it = items[0]
        return (it.get('last_message') or {}).get('id') or (it.get('conversation') or {}).get('last_message_id') or 0

    # --- имена ---
    def users(self, ids, case='nom'):
        """{id: {'id','name','sex'}} для людей; кэш на сутки."""
        out, need = {}, []
        now = time.time()
        with self._lock:
            for i in ids:
                c = self._names.get((i, case))
                if c and now - c[0] < NAMES_TTL:
                    out[i] = c[1]
                else:
                    need.append(i)
        if need:
            users = [i for i in need if i > 0]
            groups = [-i for i in need if i < 0]
            got = {}
            if users:
                for u in self.call('users.get', user_ids=','.join(map(str, users)), fields='sex', name_case=case):
                    got[u['id']] = {'id': u['id'], 'name': f'{u.get("first_name", "")} {u.get("last_name", "")}'.strip(),
                                    'sex': u.get('sex')}
            if groups:
                for g in self._groups(groups):
                    got[-g['id']] = {'id': -g['id'], 'name': g.get('name', ''), 'sex': None}
            with self._lock:
                for i, v in got.items():
                    self._names[(i, case)] = (now, v)
            out.update(got)
        return out

    def name(self, peer_or_user_id):
        return (self.users([peer_or_user_id]).get(peer_or_user_id) or {}).get('name') or str(peer_or_user_id)

    def avatar(self, owner_id):
        """(ключ, URL) аватарки человека (>0) или сообщества (<0); None — аватарки нет.
        Ключ меняется вместе с фото (у людей — photo_id, у сообществ — путь картинки)."""
        if owner_id > 0:
            u = (self.call('users.get', user_ids=owner_id, fields='photo_id,photo_200,has_photo') or [{}])[0]
            if not u.get('has_photo') or not u.get('photo_200'):
                return None
            return u.get('photo_id') or urlsplit(u['photo_200']).path, u['photo_200']
        g = (self._groups([-owner_id]) or [{}])[0]
        url = g.get('photo_200')
        if not url or 'camera_' in url or '/images/community' in url:
            return None
        return urlsplit(url).path, url

    def _groups(self, ids):
        r = self.call('groups.getById', group_ids=','.join(map(str, ids)))
        return r.get('groups', []) if isinstance(r, dict) else r   # с 5.194 — объект {groups, profiles}

    def peer_info(self, peer_id):
        """(kind, title) для новой темы."""
        kind = peer_kind(peer_id)
        if kind == 'chat':
            items = self.call('messages.getConversationsById', peer_ids=peer_id).get('items') or []
            title = ((items[0].get('chat_settings') or {}).get('title') if items else None)
            return kind, title or f'Беседа {peer_id - CHAT_PEER_BASE}'
        return kind, self.name(peer_id)

    # --- загрузка вложений в ВК (Telegram → ВК) ---
    def _upload(self, url, field, filename, data):
        try:
            r = self.http.post(url, files={field: (filename, data)}, timeout=180)
            j = r.json()
        except (requests.RequestException, ValueError) as e:
            raise VkNetError(f'upload: {type(e).__name__}') from None
        if 'error' in j:
            raise VkError(0, f'загрузка: {j.get("error")}')
        return j

    def upload_photo(self, peer_id, filename, data):
        srv = self.call('photos.getMessagesUploadServer', peer_id=peer_id)
        up = self._upload(srv['upload_url'], 'photo', filename, data)
        if not up.get('photo') or up.get('photo') == '[]':
            raise VkError(0, 'ВК не принял фото')
        saved = self.call('photos.saveMessagesPhoto', photo=up['photo'], server=up['server'], hash=up['hash'])[0]
        att = f'photo{saved["owner_id"]}_{saved["id"]}'
        return att + (f'_{saved["access_key"]}' if saved.get('access_key') else '')

    def upload_doc(self, peer_id, filename, data, kind='doc'):
        srv = self.call('docs.getMessagesUploadServer', type=kind, peer_id=peer_id)
        up = self._upload(srv['upload_url'], 'file', filename, data)
        if not up.get('file'):
            raise VkError(0, 'ВК не принял файл')
        saved = self.call('docs.save', file=up['file'], title=filename)
        d = saved.get(saved.get('type')) or saved.get('doc') or {}
        att = f'doc{d["owner_id"]}_{d["id"]}'
        return att + (f'_{d["access_key"]}' if d.get('access_key') else '')

    def download(self, url, limit):
        return fetch(self.http, url, limit, what='vk file')

    # --- long poll ---
    def longpoll(self, wait=25):
        try:
            return VkLongPoll(self.api, wait=wait)
        except ApiError as e:
            if e.code == 5:
                raise TokenInvalid(5, (e.error or {}).get('error_msg', '')) from None
            raise VkError(e.code, (e.error or {}).get('error_msg', '')) from None


# --- получение токена через браузер (implicit flow, вход через VK ID) ---
# Приложения, у которых oauth.vk.com/authorize ещё ведёт на id.vk.com со scope messages+offline
# (проверено 2026-10-03; 2274003, VK Me, VK Admin и др. отвечают «unavailable / blocked»).
# Вход на id.vk.com — как на сайте (SMS-код, пуш), поэтому не упирается в блокировку входа по паролю.
BROWSER_APPS = ('6463690', '2685278', '51453752', '4083558', '4580399')   # 6463690 сработал 2026-10-03


def extract_vk_token(raw):
    """Токен или вся ссылка из адресной строки (…#access_token=…&expires_in=0&user_id=…)."""
    raw = (raw or '').strip()
    m = re.search(r'access_token=([^&\s]+)', raw)
    return m.group(1) if m else raw


def browser_auth_urls(apps=BROWSER_APPS):
    return [f'https://oauth.vk.com/authorize?client_id={a}&display=page&redirect_uri=https://oauth.vk.com/blank.html'
            f'&scope=messages,offline&response_type=token&v={API_VERSION}' for a in apps]


# --- получение токена по логину и паролю ---
# Прямой вход официального приложения ВК для Android (grant_type=password). Пароль не сохраняется.
# ВК легко блокирует его на часы («слишком много попыток входа по паролю»), особенно у аккаунтов,
# где на сайте сначала просят SMS-код, — поэтому это запасной способ.
DIRECT_APP = ('2274003', 'hHbZxrka2uZ6jB1inYsH')
DIRECT_UA = 'VKAndroidApp/8.52-14102 (Android 14; SDK 34; arm64-v8a; ru)'


class LoginNeeds(Exception):
    """Нужен ещё шаг: kind = '2fa' | 'captcha' | 'check' | 'wrong' | 'error'."""

    def __init__(self, kind, text='', **data):
        super().__init__(text)
        self.kind, self.text, self.data = kind, text, data


def password_login(login, password, code=None, captcha_sid=None, captcha_key=None, http=None):
    http = http or requests.Session()
    p = {'grant_type': 'password', 'client_id': DIRECT_APP[0], 'client_secret': DIRECT_APP[1],
         'username': login, 'password': password, 'scope': 'all', 'v': API_VERSION, '2fa_supported': 1}
    if code:
        p['code'] = code
    if captcha_sid and captcha_key:
        p['captcha_sid'], p['captcha_key'] = captcha_sid, captcha_key
    try:
        j = http.post('https://oauth.vk.ru/token', data=p, headers={'User-Agent': DIRECT_UA}, timeout=30).json()
    except (requests.RequestException, ValueError) as e:
        raise LoginNeeds('error', f'нет связи с ВК ({type(e).__name__})') from None
    if j.get('access_token'):
        return j
    err, desc = j.get('error', ''), j.get('error_description', '')
    if err == 'need_captcha':
        raise LoginNeeds('captcha', 'ВК просит капчу', sid=j.get('captcha_sid'), img=j.get('captcha_img'))
    if err == 'need_validation' and j.get('validation_type', '').startswith('2fa'):
        sid = j.get('validation_sid')
        if j.get('validation_type') == '2fa_sms' and sid:
            try:   # попросить ВК прислать SMS (без этого код иногда не приходит)
                http.post('https://api.vk.ru/method/auth.validatePhone',
                          data={'sid': sid, 'v': API_VERSION}, headers={'User-Agent': DIRECT_UA}, timeout=30)
            except requests.RequestException:
                pass
        where = 'в SMS' + (f' на {j["phone_mask"]}' if j.get('phone_mask') else '') \
            if j.get('validation_type') == '2fa_sms' else 'в приложении-генераторе или в уведомлении ВК'
        raise LoginNeeds('2fa', f'Код подтверждения придёт {where}')
    if err == 'need_validation':
        raise LoginNeeds('check', desc or 'ВК просит подтвердить вход в браузере', url=j.get('redirect_uri'))
    if j.get('error_type') == 'username_or_password_is_incorrect':
        raise LoginNeeds('wrong', 'Неправильный логин или пароль')
    if j.get('error_type') == 'wrong_otp' or 'code' in desc.lower() and code:
        raise LoginNeeds('2fa', 'Неверный код, попробуйте ещё раз')
    raise LoginNeeds('error', desc or err or 'неизвестная ошибка')


def new_message_ids(events):
    return [e.message_id for e in events if e.type == VkEventType.MESSAGE_NEW and getattr(e, 'message_id', None)]


def edited_message_ids(events):
    """id сообщений, изменённых (событие 5), без повторов."""
    out = []
    for e in events:
        mid = getattr(e, 'message_id', None)
        if e.type == VkEventType.MESSAGE_EDIT and mid and mid not in out:
            out.append(mid)
    return out


REACTION_EVENT = 601   # [601, тип действия, peer_id, cmid, …] — vk_api его не знает и отдаёт сырым


def reaction_events(events):
    """[(peer_id, cmid)] из событий 601 (реакции изменились), без повторов."""
    out = []
    for e in events:
        raw = getattr(e, 'raw', None) or []
        if e.type == REACTION_EVENT and len(raw) >= 4 and (raw[2], raw[3]) not in out:
            out.append((raw[2], raw[3]))
    return out
