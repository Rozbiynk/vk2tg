"""Настройки из окружения (systemd EnvironmentFile=/etc/vk2tg.env).

При ручном запуске (`vk2tg check`) переменных в окружении нет — тогда читаем тот же файл сами.
"""
import logging
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

DEFAULT_ENV = '/etc/vk2tg.env'
ENV_FILE = os.environ.get('VK2TG_ENV', DEFAULT_ENV)
DEFAULT_DB = '/opt/vk2tg/data/vk2tg.db'
ENV_ORDER = ['VK_TOKEN', 'TG_TOKEN', 'TG_CHAT_ID', 'OWNER_TG_ID', 'TG_PROXY', 'DB_PATH', 'MIRROR_OWN',
             'MARK_READ_ON_REPLY', 'FORWARD_COMMUNITIES', 'LOG_LEVEL',
             'RICH_MESSAGES', 'AVATARS', 'MAX_PHONE', 'MAX_DIR', 'MAX_CHANNELS']
DEFAULT_MAX_DIR = '/opt/vk2tg/data/max'
PROXY_SCHEMES = ('http', 'https', 'socks4', 'socks4a', 'socks5', 'socks5h')


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    vk_token: str
    tg_token: str
    tg_chat_id: int | None
    owner_tg_id: int | None
    db_path: str = DEFAULT_DB
    tg_proxy: str = ''           # HTTP/SOCKS5-прокси только для Telegram (ВК и MAX идут напрямую)
    mirror_own: bool = True
    mark_read_on_reply: bool = True
    forward_communities: bool = True
    log_level: str = 'INFO'
    rich_messages: bool = True   # sendRichMessage (Bot API 10.1+); не вышло — обычный HTML
    avatars: bool = True         # аватарки отправителей кастомными эмодзи в шапке rich-сообщений
    max_phone: str | None = None  # аккаунт MAX; не задан — мост только для ВК
    max_dir: str = DEFAULT_MAX_DIR   # сессия PyMax (токен входа MAX)
    max_channels: bool = False   # пересылать посты каналов MAX, на которые подписан аккаунт
    schedule_trigger: str = ''   # опциональный разбор расписания смен: фраза-триггер (пусто — выкл)
    schedule_name: str = ''      # чьи строки брать в .ics / календарь (пусто — выкл)
    schedule_prefix: str = ''    # префикс событий, имени файла .ics и календаря
    rasp_dir: str = ''           # каталог для rasp.json (пусто — не писать)
    cal_dir: str = ''            # каталог календаря-подписки (<токен>.ics; пусто — не писать)
    cal_base_url: str = ''       # публичный URL подписки (например https://example.com/cal/)
    dav_url: str = ''            # коллекция CalDAV для событий (пусто — без CalDAV)
    dav_public_url: str = ''     # публичный URL CalDAV для инструкции пользователю
    dav_user: str = ''
    dav_pass: str = ''
    self_service: bool = False   # отдельная копия (ONBOARD=bot): подключение и новый токен ВК — в личке с ботом

    def secrets(self):
        out = [s for s in (self.vk_token, self.tg_token, self.dav_pass) if s]
        if self.tg_proxy:
            pw = urlsplit(self.tg_proxy).password
            if pw:
                out.append(pw)
        return out


def read_env_file(path=None):
    """KEY=VALUE построчно, # — комментарий, кавычки вокруг значения снимаются."""
    out = {}
    with open(path or ENV_FILE, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, v = line.split('=', 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in '"\'':
                v = v[1:-1]
            out[k.strip()] = v
    return out


def write_env_file(values, path=None):
    """Переписывает файл на месте (каталог /etc нам не принадлежит — через rename нельзя), права 600."""
    keys = ENV_ORDER + sorted(k for k in values if k not in ENV_ORDER)
    lines = ['# vk2tg — секреты и настройки. Права 600, владелец vk2tg. Не публиковать.']
    lines += [f'{k}={values[k]}' for k in keys if values.get(k) not in (None, '')]
    path = path or ENV_FILE
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')
    os.chmod(path, 0o600)


def _bool(env, key, default):
    v = (env.get(key) or '').strip().lower()
    if not v:
        return default
    if v in ('1', 'true', 'yes', 'on'):
        return True
    if v in ('0', 'false', 'no', 'off'):
        return False
    raise ConfigError(f'{key}: ожидается true или false')


def _int(env, key, required):
    v = (env.get(key) or '').strip()
    if not v:
        if required:
            raise ConfigError(f'{key} не задан')
        return None
    if not re.fullmatch(r'-?\d+', v):
        raise ConfigError(f'{key}: ожидается число')
    return int(v)


def load(env=None, require_chat=True):
    if env is None:
        env = dict(os.environ)
        if not env.get('VK_TOKEN') and os.access(ENV_FILE, os.R_OK):
            file_env = read_env_file()
            for k in ('DB_PATH', 'MAX_DIR', 'LOG_LEVEL', 'TG_PROXY'):
                if env.get(k):
                    file_env[k] = env[k]
            env = file_env
    vk = (env.get('VK_TOKEN') or '').strip()
    tg = (env.get('TG_TOKEN') or '').strip()
    if not vk:
        raise ConfigError('VK_TOKEN не задан')
    if not re.fullmatch(r'\d+:[\w-]{30,}', tg):
        raise ConfigError('TG_TOKEN не задан или не похож на токен бота')
    chat = _int(env, 'TG_CHAT_ID', require_chat)
    if chat is not None and not str(chat).startswith('-100'):
        raise ConfigError('TG_CHAT_ID: id супергруппы начинается с -100')
    level = (env.get('LOG_LEVEL') or 'INFO').strip().upper()
    if level not in ('DEBUG', 'INFO', 'WARNING', 'ERROR'):
        raise ConfigError('LOG_LEVEL: DEBUG, INFO, WARNING или ERROR')
    proxy = validate_proxy(env.get('TG_PROXY'))
    return Config(
        vk_token=vk,
        tg_token=tg,
        tg_chat_id=chat,
        owner_tg_id=_int(env, 'OWNER_TG_ID', require_chat),
        db_path=(env.get('DB_PATH') or DEFAULT_DB).strip(),
        tg_proxy=proxy,
        mirror_own=_bool(env, 'MIRROR_OWN', True),
        mark_read_on_reply=_bool(env, 'MARK_READ_ON_REPLY', True),
        forward_communities=_bool(env, 'FORWARD_COMMUNITIES', True),
        log_level=level,
        rich_messages=_bool(env, 'RICH_MESSAGES', True),
        avatars=_bool(env, 'AVATARS', True),
        max_phone=_phone(env.get('MAX_PHONE')),
        max_dir=(env.get('MAX_DIR') or DEFAULT_MAX_DIR).strip(),
        max_channels=_bool(env, 'MAX_CHANNELS', False),
        schedule_trigger=_opt(env, 'SCHEDULE_TRIGGER', ''),
        schedule_name=_opt(env, 'SCHEDULE_NAME', ''),
        schedule_prefix=_opt(env, 'SCHEDULE_PREFIX', ''),
        rasp_dir=_opt(env, 'RASP_DIR', ''),
        cal_dir=_opt(env, 'CAL_DIR', ''),
        cal_base_url=_opt(env, 'CAL_BASE_URL', ''),
        dav_url=(env.get('DAV_URL') or '').strip(),
        dav_public_url=(env.get('DAV_PUBLIC_URL') or '').strip(),
        dav_user=(env.get('DAV_USER') or '').strip(),
        dav_pass=(env.get('DAV_PASS') or '').strip(),
        self_service=(env.get('ONBOARD') or '').strip() == 'bot',
    )


def validate_proxy(v):
    v = (v or '').strip()
    if not v:
        return ''
    u = urlsplit(v)
    if u.scheme.lower() not in PROXY_SCHEMES or not u.hostname:
        raise ConfigError('TG_PROXY: ожидается URL вида http://host:port или socks5h://host:port')
    return v


def get_tg_proxy(env=None):
    return validate_proxy((env or {}).get('TG_PROXY') or os.environ.get('TG_PROXY'))


def _opt(env, key, default):
    """Строка с умолчанием; «-» — явно выключено (пустые значения write_env_file не сохраняет)."""
    v = (env.get(key, default) or '').strip()
    return '' if v == '-' else v


def _phone(v):
    v = re.sub(r'[\s()-]', '', v or '')
    if not v:
        return None
    if v.startswith('8') and len(v) == 11:
        v = '+7' + v[1:]
    if not re.fullmatch(r'\+\d{10,15}', v):
        raise ConfigError('MAX_PHONE: номер в виде +79991234567')
    return v


def mask(secret):
    return (secret[:4] + '…***') if secret else ''


class RedactingFormatter(logging.Formatter):
    """Маскирует токены во всём, что уходит в журнал, включая трейсбеки (в URL Bot API токен стоит в пути)."""

    def __init__(self, fmt, secrets=()):
        super().__init__(fmt)
        self.secrets = [s for s in secrets if s and len(s) >= 8]

    def format(self, record):
        s = super().format(record)
        for secret in self.secrets:
            s = s.replace(secret, mask(secret))
        s = re.sub(r'bot\d+:[\w-]{30,}', 'bot***', s)
        s = re.sub(r'(access_token=)[^&\s"\']+', r'\1***', s)
        s = re.sub(r'(://[^/\s:@]+:)[^/\s@]+(@)', r'\1***\2', s)
        return s


def setup_logging(level='INFO', secrets=()):
    h = logging.StreamHandler()
    h.setFormatter(RedactingFormatter('%(levelname)s [%(threadName)s] %(name)s: %(message)s', secrets))
    root = logging.getLogger()
    root.handlers[:] = [h]
    root.setLevel(level)
    # urllib3 на DEBUG пишет каждый URL — с токеном бота в пути; форматтер его замаскирует, но шум не нужен
    logging.getLogger('urllib3').setLevel(logging.WARNING)
