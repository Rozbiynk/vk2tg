"""MAX: пользовательский аккаунт через PyMax (неофициальный протокол мобильного приложения MAX).

Клиент PyMax асинхронный и живёт в своём потоке со своим циклом asyncio (поток `max`). Остальные потоки
(обработка входящих, ответы из Telegram) вызывают его через call(): корутина выполняется в цикле MAX,
поток ждёт результат. Входящие события цикл только кладёт в очередь — вся работа с Telegram идёт
в потоке `maxin`, чтобы долгие загрузки не мешали пингам MAX.

Сессия (токен входа) — SQLite PyMax в каталоге MAX_DIR (данные службы, права 700). Вход по SMS делается
один раз командой `vk2tg max-login`; служба сама код никогда не запрашивает.
"""
import asyncio
import logging
import os
import queue
import threading
import time

import requests

from .tg_client import fetch

log = logging.getLogger('max')

SESSION_NAME = 'max-session.db'
CALL_TIMEOUT = 60
UPLOAD_TIMEOUT = 300


class MaxError(Exception):
    """MAX ответил ошибкой. Текст — код и описание MAX, без содержимого сообщений."""

    def __init__(self, code, message=''):
        super().__init__(f'{code}: {message}' if message else str(code))
        self.code = code
        self.message = message or ''


class MaxAuthInvalid(MaxError):
    """Сессии нет или MAX её отозвал — нужен `vk2tg max-login`."""


class MaxNetError(Exception):
    """MAX недоступен или соединение ещё не установлено. Временная ошибка."""


class NoInteractiveLogin:
    """Провайдер SMS-кода для службы: вход только через `vk2tg max-login`."""

    async def get_code(self, phone):
        raise MaxAuthInvalid('login', 'нет сохранённой сессии MAX')

    async def get_password(self, hint=None):
        raise MaxAuthInvalid('login', 'нужен пароль 2FA')


def _patch_markdown():
    """PyMax разбирает текст как markdown (`_`, `*`, `[..](..)`) — подчёркивания в ссылках и словах
    пропадали бы. Отправляем текст как есть."""
    from pymax.api.messages import service
    service.Formatter = type('PlainFormatter', (), {'format_markdown': staticmethod(lambda text: (text, []))})


def _quiet_pymax(level='WARNING'):
    # INFO у PyMax — строка на каждый запрос; содержимое сообщений он пишет только на DEBUG
    logging.getLogger('pymax').setLevel(level)


def _api_error(e):
    from pymax.exceptions import ApiError
    if isinstance(e, ApiError):
        code = getattr(e, 'error', None) or 'error'
        msg = getattr(e, 'localized_message', None) or getattr(e, 'message', None) or ''
        if code in ('FAIL_LOGIN_TOKEN', 'FAIL_LOGOUT_ALL', 'login.token'):
            return MaxAuthInvalid(code, msg)
        return MaxError(code, msg)
    return None


def make_client(phone, work_dir, code_provider=None, password_provider=None, session_name=SESSION_NAME):
    from pymax import Client, ExtraConfig
    _patch_markdown()
    os.makedirs(work_dir, mode=0o700, exist_ok=True)
    provider = code_provider or NoInteractiveLogin()
    client = Client(
        phone=phone,
        session_name=session_name,
        work_dir=work_dir,
        # переподключение и повторный вход — наши (поток max): PyMax при отзыве токена полез бы за SMS
        extra_config=ExtraConfig(reconnect=False, relogin=False, log_level='WARNING',
                                 password_max_attempts=3),
        sms_code_provider=provider,
        password_provider=password_provider or (provider if code_provider is None else None),
    )
    _quiet_pymax()
    return client


def has_session(work_dir):
    return os.path.exists(os.path.join(work_dir, SESSION_NAME))


def user_name(user):
    """Отображаемое имя из User PyMax (или dict)."""
    if user is None:
        return None
    names = user.get('names') if isinstance(user, dict) else getattr(user, 'names', None)
    for n in names or []:
        get = (lambda k: n.get(k) or n.get(_camel(k))) if isinstance(n, dict) else (lambda k: getattr(n, k, None))
        full = get('name') or ' '.join(x for x in (get('first_name'), get('last_name')) if x)
        if full:
            return full
    return None


def _camel(k):
    head, *rest = k.split('_')
    return head + ''.join(x.title() for x in rest)


class MaxConn:
    """Соединение с MAX в отдельном потоке. Один объект на процесс, переживает переподключения."""

    def __init__(self, phone, work_dir, clock=time.time):
        self.phone, self.work_dir, self.clock = phone, work_dir, clock
        self.loop = None
        self.client = None
        self.ready = threading.Event()
        self.events = queue.Queue()      # ('message' | 'edit' | 'chat' | 'reaction' | 'catchup', объект)
        self.retry = None                # событие, которое maxin не успел обработать (Telegram недоступен)
        self.me_id = None
        self.state = 'starting'          # starting | ok | restarting | auth
        self.last_event = None
        self.http = requests.Session()
        self._users = {}
        self._chats = {}
        # исходящие из Telegram, ещё не получившие id MAX: эхо таких сообщений ждёт их записи в БД
        self._sending = {}
        self._sending_cv = threading.Condition()

    # --- поток max ---
    def run(self, stop):
        """Подключение и приём событий, пока соединение живо или не попросили остановиться."""
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._session(stop))
        finally:
            self.ready.clear()
            try:
                self.loop.run_until_complete(self._close())
            except Exception:
                pass
            self.loop.close()

    async def _session(self, stop):
        if not has_session(self.work_dir):
            raise MaxAuthInvalid('login', 'нет сохранённой сессии MAX')
        client = make_client(self.phone, self.work_dir)
        self.client = client

        @client.on_message()
        async def _on_message(msg, *_):
            self.events.put(('message', msg))

        @client.on_message_edit()
        async def _on_edit(msg, *_):
            self.events.put(('edit', msg))

        @client.on_chat_update()
        async def _on_chat(chat, *_):
            self.events.put(('chat', chat))

        @client.on_reaction_update()
        async def _on_reaction(ev, *_):
            self.events.put(('reaction', ev))

        try:
            await client.connect()
        except Exception as e:
            err = _api_error(e)
            if err:
                raise err from None
            if isinstance(e, MaxAuthInvalid):
                raise
            raise MaxNetError(f'connect: {type(e).__name__}') from None
        if not client.is_connected or client.me is None:
            raise MaxNetError('connect: соединение закрыто сразу после входа')
        self.me_id = client.me.contact.id
        self._users[self.me_id] = client.me.contact
        for c in client.chats or []:
            self._chats[c.id] = c
        self.events.put(('catchup', list(client.chats or [])))
        self.state = 'ok'
        self.ready.set()
        log.info('connected, %d chats', len(client.chats or []))
        while not stop.is_set() and client.is_connected:
            await asyncio.sleep(1)
        self.ready.clear()
        if not stop.is_set():
            raise MaxNetError('соединение закрыто')

    async def _close(self):
        if self.client is not None:
            await self.client.close()

    # --- вызовы из других потоков ---
    def call(self, fn, timeout=CALL_TIMEOUT):
        """fn(client) → корутина; выполняется в цикле MAX. Ошибки — MaxError / MaxNetError."""
        if not self.ready.is_set() or self.loop is None:
            raise MaxNetError('MAX не подключён')
        fut = asyncio.run_coroutine_threadsafe(fn(self.client), self.loop)
        try:
            return fut.result(timeout)
        except TimeoutError:
            fut.cancel()
            raise MaxNetError('нет ответа от MAX') from None
        except (MaxError, MaxNetError):
            raise
        except (ConnectionError, OSError, EOFError) as e:
            raise MaxNetError(type(e).__name__) from None
        except Exception as e:
            err = _api_error(e)
            if err:
                raise err from None
            raise

    # --- справочники ---
    def users(self, ids):
        """{id: User} — из кэша, недостающие запросом."""
        ids = [i for i in dict.fromkeys(ids) if i]
        missing = [i for i in ids if i not in self._users]
        if missing:
            try:
                for u in self.call(lambda c: c.get_users(missing)) or []:
                    self._users[u.id] = u
            except (MaxError, MaxNetError) as e:
                log.warning('get_users failed: %s', e)
        return {i: self._users[i] for i in ids if i in self._users}

    def name(self, user_id):
        if not user_id:
            return 'Неизвестный'
        return user_name(self.users([user_id]).get(user_id)) or f'id{user_id}'

    def chat(self, chat_id, refresh=False):
        if refresh or chat_id not in self._chats:
            try:
                self._chats[chat_id] = self.call(lambda c: c.get_chat(chat_id))
            except (MaxError, MaxNetError) as e:
                log.warning('chat %s: get_chat failed: %s', chat_id, e)
        return self._chats.get(chat_id)

    def remember_chat(self, chat):
        self._chats[chat.id] = chat

    def avatar(self, user_id):
        """(ключ, URL) аватарки или None — для Avatars."""
        u = self.users([user_id]).get(user_id)
        url = u and (u.base_url or u.base_raw_url)
        if not url:
            return None
        return str(u.photo_id or url), url

    def download(self, url, limit):
        return fetch(self.http, url, limit, what='max file')

    # --- эхо исходящих ---
    def begin_send(self, chat_id):
        with self._sending_cv:
            self._sending[chat_id] = self._sending.get(chat_id, 0) + 1

    def end_send(self, chat_id):
        with self._sending_cv:
            n = self._sending.get(chat_id, 0) - 1
            if n > 0:
                self._sending[chat_id] = n
            else:
                self._sending.pop(chat_id, None)
            self._sending_cv.notify_all()

    def wait_sends(self, chat_id, timeout=UPLOAD_TIMEOUT):
        """Своё сообщение пришло событием, пока в этот чат идёт отправка из Telegram, — ждём её конца."""
        with self._sending_cv:
            self._sending_cv.wait_for(lambda: not self._sending.get(chat_id), timeout)


# --- вход по SMS (`vk2tg max-login`) ---

class ConsoleCode:
    def __init__(self, ask=input, ask_secret=None):
        import getpass
        self.ask, self.ask_secret = ask, ask_secret or getpass.getpass

    async def get_code(self, phone):
        return (await asyncio.to_thread(self.ask, 'Код из SMS (или из уведомления MAX): ')).strip()

    async def get_password(self, hint=None):
        prompt = 'Пароль двухфакторной защиты MAX' + (f' (подсказка: {hint})' if hint else '') + ': '
        return (await asyncio.to_thread(self.ask_secret, prompt)).strip()


def login(phone, work_dir, ask=input, ask_secret=None):
    """Интерактивный вход в новый файл сессии; удался — он заменяет старый. Возвращает имя аккаунта."""
    path = os.path.join(work_dir, SESSION_NAME)
    tmp_name = SESSION_NAME + '.new'
    tmp = os.path.join(work_dir, tmp_name)

    def clean(p):
        for x in (p, p + '-wal', p + '-shm', p + '-journal'):
            if os.path.exists(x):
                os.remove(x)

    clean(tmp)

    async def go():
        provider = ConsoleCode(ask, ask_secret)
        client = make_client(phone, work_dir, provider, provider, session_name=tmp_name)
        try:
            await client.connect()
            if client.me is None:
                raise MaxError('login', 'вход не завершён')
            return user_name(client.me.contact) or str(client.me.contact.id)
        finally:
            await client.close()

    try:
        name = asyncio.run(go())
    except Exception as e:
        clean(tmp)
        err = _api_error(e)
        if err:
            raise err from None
        raise
    clean(path)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return name


def check(phone, work_dir, timeout=60):
    """Однократное подключение по сохранённой сессии: (имя, число чатов)."""
    if not has_session(work_dir):
        raise MaxAuthInvalid('login', 'нет сохранённой сессии MAX')

    async def go():
        client = make_client(phone, work_dir)
        try:
            await asyncio.wait_for(client.connect(), timeout)
            if client.me is None:
                raise MaxNetError('вход не завершён')
            return user_name(client.me.contact) or str(client.me.contact.id), len(client.chats or [])
        finally:
            await client.close()

    try:
        return asyncio.run(go())
    except (MaxError, MaxNetError):
        raise
    except Exception as e:
        err = _api_error(e)
        if err:
            raise err from None
        raise MaxNetError(f'{type(e).__name__}: {e}') from None
