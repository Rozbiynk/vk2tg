"""Запуск моста: рабочие потоки (ВК → Telegram, Telegram → ВК и MAX, MAX → Telegram) под присмотром супервизора.

python -m app.main            — работа (systemd)
python -m app.main --check    — проверка доступа к Telegram и ВК
python -m app.main --setup    — первичная настройка (токены, поиск группы), пишет /etc/vk2tg.env
python -m app.main --set-token vk|tg — заменить один токен
python -m app.main --max-login — вход в MAX по SMS (сессия в MAX_DIR)
"""
import argparse
import getpass
import hashlib
import logging
import os
import queue
import subprocess
import re
import secrets
import signal
import sys
import threading
import time

import requests
from vk_api.exceptions import ApiError

from . import cal, config, onboard, rasp, schedule
from .avatars import Avatars
from .bridge_max import MaxIn, MaxOut
from .bridge_in import BridgeIn
from .bridge_out import BridgeOut
from .catchup import catchup
from .db import DB
from .health import Alerts, Health
from . import max_client
from .max_client import MaxAuthInvalid, MaxConn, MaxError, MaxNetError
from .tg_client import TG, TgError, TgNetError
from .vk_client import VK, LoginNeeds, TokenInvalid, VkError, VkNetError, edited_message_ids, new_message_ids, password_login, \
    browser_auth_urls, extract_vk_token, reaction_events

log = logging.getLogger('main')

BACKOFF_START = 5
BACKOFF_MAX = 300
HEALTHY_RUN = 600   # поток проработал 10 минут — счётчик сбоев сбрасывается
TOKEN_ALERT = '⚠️ Токен ВК отозван, мост остановлен, нужен новый токен.\nНа сервере: vk2tg vk-token'
TOKEN_ALERT_SELF = '⚠️ Токен ВК отозван, мост остановлен.\nНапиши боту в личку /start — пришлю ссылку для нового входа.'
MAX_AUTH_ALERT = '⚠️ MAX: сессия недействительна, приём из MAX остановлен.\nНа сервере: vk2tg max-login'
MAX_RECONNECT_MAX = 120
NET_ALERT_AFTER = 300   # короткий сетевой сбой — оповещать, только если не прошёл за 5 минут
NET_ERRORS = (TgNetError, VkNetError, MaxNetError)
RETRY_MAX_ATTEMPTS = 5    # повторов сбойного апдейта Telegram (сетевые ошибки попыток не тратят)
RETRY_QUEUE_MAX = 1000    # апдейтов в очереди повтора
RETRY_BACKOFF_MAX = 60    # с


def _update_label(u):
    """Тип апдейта, чат и тема — для алертов и логов (текст сообщения не включаем)."""
    kind = next((k for k in u if k != 'update_id'), '?')
    m = u.get(kind) or {}
    chat = m.get('chat') or {}
    label = f'{kind}, чат {chat.get("id")}'
    thread = m.get('message_thread_id')
    if thread:
        label += f', тема {thread}'
    return label


class TgRetry:
    """Повтор сбойных апдейтов Telegram в фоновом потоке: ответ владельца не должен теряться
    из-за разового сбоя (баг в обработчике, временная ошибка API). Сетевые ошибки повторяются
    без расхода попыток; после RETRY_MAX_ATTEMPTS — алерт с update_id, апдейт выбрасывается."""

    def __init__(self, make_bridge, alerts, stop, sleep=None):
        self._make_bridge, self._alerts, self._stop = make_bridge, alerts, stop
        self._sleep = sleep or stop.wait   # в тестах — мгновенный
        self._q = queue.Queue(RETRY_QUEUE_MAX)

    def start(self):
        threading.Thread(target=self._run, name='tg-retry', daemon=True).start()

    def push(self, u):
        self._requeue(u, 0)

    def _requeue(self, u, fails):
        try:
            self._q.put_nowait((u, fails))
        except queue.Full:
            log.error('update %s: retry queue full, update lost', u.get('update_id'))

    def _run(self):
        bridge = None   # своя копия BridgeOut: у DB своё соединение на поток
        while not self._stop.is_set():
            try:
                u, fails = self._q.get(timeout=1)
            except queue.Empty:
                continue
            if bridge is None:
                try:
                    bridge = self._make_bridge()
                except Exception:
                    log.exception('tg-retry: bridge init failed, waiting 30 s')
                    self._requeue(u, fails)
                    self._sleep(30)
                    continue
            self._sleep(min(2 ** (fails + 1), RETRY_BACKOFF_MAX))
            if self._stop.is_set():
                return
            try:
                bridge.handle_update(u)
            except NET_ERRORS:
                log.warning('update %s: retry — сеть недоступна, вернул в очередь', u.get('update_id'))
                self._requeue(u, fails)
            except Exception:
                log.exception('update %s: retry %d failed', u.get('update_id'), fails + 1)
                if fails + 1 >= RETRY_MAX_ATTEMPTS:
                    self._alerts.send(
                        f'⚠️ Сообщение из Telegram не обработано за {RETRY_MAX_ATTEMPTS} попыток '
                        f'(update_id {u.get("update_id")}, {_update_label(u)}), подробности в журнале',
                        key=f'tg-update-lost-{u.get("update_id")}')
                else:
                    self._requeue(u, fails + 1)
            else:
                log.info('update %s: retry %d ok', u.get('update_id'), fails + 1)
                self._alerts.send(f'✅ Сообщение из Telegram обработано с попытки {fails + 2} '
                                  f'(update_id {u.get("update_id")})',
                                  key=f'tg-update-ok-{u.get("update_id")}')


class Ctx:
    def __init__(self, cfg, health, alerts, max_conn=None):
        self.cfg, self.health, self.alerts = cfg, health, alerts
        self.max = max_conn


# --- рабочие потоки ---

def vk_worker(ctx, stop):
    cfg = ctx.cfg
    db = DB(cfg.db_path)
    vk, tg = VK(cfg.vk_token), TG(cfg.tg_token, proxy=cfg.tg_proxy)
    bridge = BridgeIn(cfg, db, vk, tg, ctx.health, Avatars(cfg, db, vk, tg))
    vk.me()   # недействительный токен — сразу TokenInvalid
    seen_types = set()
    while not stop.is_set():
        try:
            lp = vk.longpoll()           # сервер и ts берём ДО догона: что придёт во время догона, придёт и в long poll
            catchup(db, vk, bridge)
            ctx.health.vk_state = 'ok'
            while not stop.is_set():
                try:
                    events = lp.check()
                except ApiError as e:    # long poll сам переподключается и может получить ошибку API
                    if e.code == 5:
                        raise TokenInvalid(5, (e.error or {}).get('error_msg', '')) from None
                    raise VkError(e.code, (e.error or {}).get('error_msg', '')) from None
                ctx.health.vk_last_poll = time.time()
                for e in events:   # какие события long poll вообще приходят (только номер типа)
                    code = e.type if isinstance(e.type, int) else None
                    if code is not None and code not in seen_types:
                        seen_types.add(code)
                        log.info('vk long poll: event type %s seen', code)
                for mid in new_message_ids(events):
                    try:
                        bridge.handle_id(mid)
                    except TokenInvalid:
                        raise
                    except VkError as e:   # ошибка ВК по одному сообщению — пропускаем только его
                        log.warning('message %s: vk error %s, skipped', mid, e.code)
                for mid in edited_message_ids(events):
                    try:
                        bridge.handle_edit_id(mid)
                    except TokenInvalid:
                        raise
                    except (VkError, TgError) as e:   # правка не дошла — пропускаем только её
                        log.warning('message %s: edit skipped (%s)', mid, e)
                for peer, cmid in reaction_events(events):
                    try:
                        bridge.handle_reaction(peer, cmid)
                    except TokenInvalid:
                        raise
                    except (VkError, TgError) as e:
                        log.warning('peer %s cmid %s: reaction skipped (%s)', peer, cmid, e)
        except TokenInvalid:
            raise
        except (requests.RequestException, ValueError, VkNetError, VkError) as e:
            ctx.health.vk_state = 'restarting'
            log.warning('vk long poll: %s, reconnect in 5 s', type(e).__name__ if not isinstance(e, VkError) else e)
            stop.wait(5)


def tg_worker(ctx, stop):
    cfg = ctx.cfg
    db = DB(cfg.db_path)
    vk, tg = VK(cfg.vk_token), TG(cfg.tg_token, proxy=cfg.tg_proxy)
    max_out = MaxOut(cfg, db, ctx.max, tg) if ctx.max else None
    bridge = BridgeOut(cfg, db, vk, tg, ctx.health, max_out)

    def make_bridge():   # у ретраера — свои клиенты и соединение с БД (DB не thread-safe)
        rdb = DB(cfg.db_path)
        rvk, rtg = VK(cfg.vk_token), TG(cfg.tg_token, proxy=cfg.tg_proxy)
        rmax_out = MaxOut(cfg, rdb, ctx.max, rtg) if ctx.max else None
        return BridgeOut(cfg, rdb, rvk, rtg, ctx.health, rmax_out)

    retry = TgRetry(make_bridge, ctx.alerts, stop)
    retry.start()
    offset = db.get_state('tg_update_offset')
    offset = int(offset) if offset else None
    while not stop.is_set():
        updates = tg.get_updates(offset, timeout=50, allowed=('message', 'edited_message', 'message_reaction'))
        ctx.health.tg_last_poll = time.time()
        for u in updates:
            if cfg.self_service and _owner_private(u, cfg):   # копия коллеги: новый токен ВК — в личке с ботом
                offset = u['update_id'] + 1
                db.set_state('tg_update_offset', offset)
                try:
                    if onboard.replace_token(cfg, tg, u['message'], hint=cal_text(db, cfg)):
                        os.kill(os.getpid(), signal.SIGTERM)   # служба перезапустится с новым токеном
                except Exception:
                    log.exception('private message failed')
                continue
            try:
                bridge.handle_update(u)
            except TgNetError:
                raise   # Telegram недоступен — апдейт обработаем после перезапуска (ВК не отправит дубль)
            except Exception:
                log.exception('update %s failed', u.get('update_id'))
                ctx.alerts.send(f'⚠️ Ошибка при обработке сообщения из Telegram '
                                f'(update_id {u.get("update_id")}, {_update_label(u)}), повторю автоматически',
                                key=f'tg-update-error-{u.get("update_id")}')
                retry.push(u)
            offset = u['update_id'] + 1
            db.set_state('tg_update_offset', offset)


def cal_worker(ctx, stop):
    """Календарь не обновился (CalDAV или файл подписки недоступны) — повторять раз в 10 минут."""
    db = DB(ctx.cfg.db_path)
    try:
        while not stop.wait(cal.RETRY):
            cal.retry_if_needed(db, ctx.cfg)
    finally:
        db.close()


def _owner_private(u, cfg):
    m = u.get('message') or {}
    return (m.get('chat') or {}).get('type') == 'private' and (m.get('from') or {}).get('id') == cfg.owner_tg_id


def max_worker(ctx, stop):
    """Соединение с MAX. Обрыв — переподключаемся сами (без алерта); отозванная сессия — поток умирает."""
    conn = ctx.max
    delay = BACKOFF_START
    while not stop.is_set():
        started = time.time()
        try:
            conn.run(stop)
        except MaxAuthInvalid:
            conn.state = 'auth'
            raise
        except (MaxNetError, MaxError, OSError, TimeoutError) as e:
            conn.state = 'restarting'
            if time.time() - started >= HEALTHY_RUN:
                delay = BACKOFF_START
            log.warning('max: %s, reconnect in %d s', e, delay)
            if delay >= MAX_RECONNECT_MAX:   # давно не можем подключиться — сообщить один раз в 10 минут
                ctx.alerts.send(f'⚠️ MAX: нет соединения ({e}), пробую снова', key='max-down')
            stop.wait(delay)
            delay = min(delay * 2, MAX_RECONNECT_MAX)


def maxin_worker(ctx, stop):
    """События MAX из очереди → темы Telegram. Telegram или MAX недоступны — событие ждёт и повторяется."""
    cfg, conn = ctx.cfg, ctx.max
    db = DB(cfg.db_path)
    tg = TG(cfg.tg_token, proxy=cfg.tg_proxy)
    bridge = MaxIn(cfg, db, conn, tg, ctx.health, Avatars(cfg, db, conn, tg, prefix='max-avatar:'))
    while not stop.is_set():
        item, conn.retry = conn.retry, None
        if item is None:
            try:
                item = conn.events.get(timeout=1)
            except queue.Empty:
                continue
        try:
            bridge.handle_event(*item)
        except TgNetError:
            conn.retry = item
            raise
        except MaxNetError as e:
            conn.retry = item
            log.warning('max event: %s, retry in 5 s', e)
            stop.wait(5)
        except Exception:
            log.exception('max event %s failed', item[0])
            ctx.alerts.send('⚠️ Ошибка при обработке сообщения из MAX, подробности в журнале', key='max-event-error')


class Worker:
    def __init__(self, name, title, fn):
        self.name, self.title, self.fn = name, title, fn
        self.thread = None
        self.exc = None
        self.started = 0
        self.failures = 0
        self.down_since = None   # начало серии сбоев
        self.next_start = None
        self.dead = False

    def start(self, ctx, stop):
        self.exc = None
        self.started = time.time()
        self.next_start = None
        self.thread = threading.Thread(target=self._run, args=(ctx, stop), name=self.name, daemon=True)
        self.thread.start()

    def _run(self, ctx, stop):
        try:
            self.fn(ctx, stop)
        except BaseException as e:
            self.exc = e
            if isinstance(e, TokenInvalid):
                log.error('%s: vk token is invalid', self.name)
            elif isinstance(e, MaxAuthInvalid):
                log.error('%s: max session is invalid (%s)', self.name, e)
            elif isinstance(e, (TgError, TgNetError, VkError, VkNetError, MaxError, MaxNetError)):   # понятная ошибка API — без трейсбека
                log.error('%s crashed: %s: %s', self.name, type(e).__name__, e)
            else:
                log.exception('%s crashed', self.name)


def backoff(failures):
    return min(BACKOFF_START * 2 ** failures, BACKOFF_MAX)


def supervise(workers, ctx, stop, clock=time.time, tick=1.0):
    for w in workers:
        w.start(ctx, stop)
    while not stop.wait(tick):
        now = clock()
        for w in workers:
            if w.dead or w.thread.is_alive():
                continue
            if w.next_start is None:   # только что упал
                if isinstance(w.exc, TokenInvalid):
                    w.dead = True
                    ctx.health.vk_state = 'token'
                    ctx.alerts.send(TOKEN_ALERT_SELF if getattr(getattr(ctx, 'cfg', None), 'self_service', False) else TOKEN_ALERT, key='vk-token')
                    continue
                if isinstance(w.exc, MaxAuthInvalid):
                    w.dead = True
                    ctx.alerts.send(MAX_AUTH_ALERT, key='max-auth')
                    continue
                if now - w.started >= HEALTHY_RUN:
                    w.failures = 0
                if w.failures == 0:
                    w.down_since = now
                delay = backoff(w.failures)
                w.failures += 1
                w.next_start = now + delay
                if w.name == 'vk':
                    ctx.health.vk_state = 'restarting'
                log.warning('%s: restart in %d s', w.name, delay)
                if isinstance(w.exc, NET_ERRORS) and now - w.down_since < NET_ALERT_AFTER:
                    continue   # короткий обрыв связи — только журнал
                ctx.alerts.send(f'⚠️ {w.title}: сбой ({type(w.exc).__name__}), перезапуск через {delay} с',
                                key=f'crash:{w.name}:{type(w.exc).__name__}')
            elif now >= w.next_start:
                w.start(ctx, stop)


def _feed_on(cfg):
    return bool(cfg.schedule_trigger and cfg.schedule_name and cfg.cal_dir and os.path.isdir(cfg.cal_dir))


def cal_text(db, cfg):
    """Как подключить календарь: ссылка-подписка и CalDAV."""
    parts = []
    if _feed_on(cfg):
        link = cal.sub_link(db, cfg.cal_base_url)
        if link:
            parts.append(cal.LINK_TEXT.format(link=link))
        else:
            parts.append(f'📅 Подписка .ics: {os.path.join(cfg.cal_dir, cal.token(db) + ".ics")}')
    if cfg.dav_url and cfg.schedule_name:
        parts.append('📅 CalDAV (Android, «Добавить учётную запись → CalDAV»):\n'
                     f'сервер: {cfg.dav_public_url or cfg.dav_url}\nлогин: {cfg.dav_user}\nпароль: {cfg.dav_pass}')
    return '\n\n'.join(parts)


def calendar_start(db, cfg, tg):
    """Календарь при запуске: первый раз — расписания из ВК, затем подписка и CalDAV; ссылку — владельцу в личку."""
    if not cfg.schedule_trigger or not cfg.schedule_name or not (_feed_on(cfg) or cfg.dav_url):
        return
    try:
        n = cal.backfill(db, cfg, VK(cfg.vk_token))
        if n:
            log.info('calendar: %d schedules loaded from vk', n)
    except (VkError, VkNetError, TokenInvalid) as e:
        log.warning('calendar backfill failed: %s', type(e).__name__)
    cal.publish(db, cfg)
    text = cal_text(db, cfg)
    sig = hashlib.sha1(text.encode()).hexdigest()
    if not text or not cfg.owner_tg_id or db.get_state('cal_link_sent') == sig:
        return
    try:
        tg.send_message(cfg.owner_tg_id, text, html=False, preview=False)
        db.set_state('cal_link_sent', sig)
    except (TgError, TgNetError) as e:
        log.warning('calendar link not sent: %s', e)


def show_cal():
    cfg = config.load()
    db = DB(cfg.db_path)
    try:
        print(cal_text(db, cfg) or 'Календарь выключен (нет SCHEDULE_TRIGGER/SCHEDULE_NAME или каталога подписки)')
    finally:
        db.close()
    return 0


def run(cfg):
    config.setup_logging(cfg.log_level, cfg.secrets())
    db_parent = os.path.dirname(cfg.db_path)
    if db_parent and not os.path.isdir(db_parent):
        os.makedirs(db_parent, exist_ok=True)
    db = DB(cfg.db_path)   # миграции до запуска потоков
    if cfg.rasp_dir:
        try:
            rasp.write_json(db, cfg.rasp_dir, cfg.schedule_name)
        except OSError as e:
            log.warning('rasp.json not written: %s', e)
    tg = TG(cfg.tg_token, proxy=cfg.tg_proxy)
    calendar_start(db, cfg, tg)
    db.close()
    health = Health()
    alerts = Alerts(tg, cfg.tg_chat_id)
    max_conn = MaxConn(cfg.max_phone, cfg.max_dir) if cfg.max_phone else None
    ctx = Ctx(cfg, health, alerts, max_conn)
    stop = threading.Event()

    def on_signal(signum, _frame):
        log.info('signal %s, stopping', signum)
        stop.set()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    log.info('starting (mirror_own=%s, mark_read=%s, communities=%s)',
             cfg.mirror_own, cfg.mark_read_on_reply, cfg.forward_communities)
    try:
        tg.send_message(cfg.tg_chat_id, '🟢 мост запущен', silent=True, html=False)
    except (TgError, TgNetError) as e:
        log.warning('startup message failed: %s', e)
    workers = [Worker('vk', 'Приём из ВК', vk_worker), Worker('tg', 'Приём из Telegram', tg_worker)]
    if cal.enabled(cfg):
        workers.append(Worker('cal', 'Календарь', cal_worker))
    if max_conn:
        workers += [Worker('max', 'Соединение с MAX', max_worker), Worker('maxin', 'Приём из MAX', maxin_worker)]
    supervise(workers, ctx, stop)
    log.info('stopped')
    return 0


# --- расписание: подтянуть уже присланные ---

def rasp_sync(cfg, count=20):
    """Найти в ВК последние сообщения с фразой расписания и разложить по дням (старые — первыми)."""
    if not cfg.schedule_trigger:
        print('SCHEDULE_TRIGGER не задан — разбор расписания выключен')
        return 1
    db = DB(cfg.db_path)
    vk = VK(cfg.vk_token)
    items = vk.call('messages.search', q=cfg.schedule_trigger, count=count).get('items') or []
    saved = 0
    for m in sorted(items, key=lambda x: x['date']):
        if schedule.is_schedule(m.get('text'), cfg.schedule_trigger):
            saved += rasp.store(db, m['text'], m['date'], m['id'])
    ok = rasp.write_json(db, cfg.rasp_dir, cfg.schedule_name)
    print(f'сообщений: {len(items)}, дней сохранено: {saved}, rasp.json: {"записан" if ok else "нет каталога " + cfg.rasp_dir}')
    db.close()
    return 0


# --- проверка доступа ---

def check(cfg):
    ok = True

    def line(good, text):
        nonlocal ok
        ok &= bool(good)
        print(('✅ ' if good else '❌ ') + text, flush=True)

    tg = TG(cfg.tg_token, proxy=cfg.tg_proxy)
    me = None
    try:
        me = tg.get_me()
        line(True, f'Telegram: бот @{me.get("username")}')
    except (TgError, TgNetError) as e:
        line(False, f'Telegram getMe: {e}')
    if me:
        try:
            chat = tg.get_chat(cfg.tg_chat_id)
            line(chat.get('is_forum'), f'Группа «{chat.get("title")}»: темы '
                                       f'{"включены" if chat.get("is_forum") else "ВЫКЛЮЧЕНЫ — включите «Темы»"}')
        except (TgError, TgNetError) as e:
            line(False, f'Группа {cfg.tg_chat_id}: {e}')
        try:
            m = tg.get_chat_member(cfg.tg_chat_id, me['id'])
            admin = m.get('status') == 'administrator'
            topics = bool(m.get('can_manage_topics'))
            line(admin and topics, 'Бот — администратор с правом «Управление темами»' if admin and topics else
                 f'Бот: статус {m.get("status")}, управление темами: {"да" if topics else "НЕТ"}')
        except (TgError, TgNetError) as e:
            line(False, f'Права бота: {e}')
    vk = VK(cfg.vk_token)
    try:
        line(True, f'ВК: {vk.me()["name"]}')
        try:
            vk.call('messages.getConversations', count=1)
            line(True, 'ВК: доступ к сообщениям есть')
        except (VkError, VkNetError) as e:
            line(False, f'ВК messages.getConversations: {e}')
    except (VkError, VkNetError) as e:
        line(False, f'ВК users.get: {e}')
    if cfg.max_phone:
        _check_max(cfg, line)
    try:
        db = DB(cfg.db_path)
        line(True, f'БД {cfg.db_path}: схема v{db.version()}')
        db.close()
    except Exception as e:
        line(False, f'БД {cfg.db_path}: {e}')
    print('Всё в порядке' if ok else 'Есть проблемы', flush=True)
    return 0 if ok else 1


def _service_active():
    try:
        return subprocess.run(['systemctl', 'is-active', '--quiet', 'vk2tg'], timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _check_max(cfg, line):
    if not max_client.has_session(cfg.max_dir):
        line(False, 'MAX: нет сессии — выполните vk2tg max-login')
        return
    if _service_active():   # второе соединение той же сессией не открываем — служба уже на связи
        line(True, 'MAX: сессия есть (служба работает — состояние соединения в /status)')
        return
    try:
        name, n = max_client.check(cfg.max_phone, cfg.max_dir)
        line(True, f'MAX: {name}, чатов: {n}')
    except MaxAuthInvalid:
        line(False, 'MAX: сессия недействительна — выполните vk2tg max-login')
    except (MaxError, MaxNetError) as e:
        line(False, f'MAX: {e}')


def max_login():
    """Вход в MAX по SMS-коду (и паролю 2FA, если он включён). Пароль не сохраняется."""
    try:
        env = config.read_env_file()
    except FileNotFoundError:
        env = {}
    except PermissionError:
        print(f'Нет доступа к {config.ENV_FILE} — запускайте через «vk2tg max-login»')
        return 1
    phone = env.get('MAX_PHONE') or ''
    while True:
        raw = input(f'Номер телефона MAX [{phone}]: ' if phone else 'Номер телефона MAX (+79991234567): ').strip()
        try:
            phone = config._phone(raw or phone)
        except config.ConfigError as e:
            print(f'  ❌ {e}')
            continue
        if phone:
            break
    work_dir = env.get('MAX_DIR') or os.environ.get('MAX_DIR') or config.DEFAULT_MAX_DIR
    print('MAX пришлёт код по SMS или уведомлением в приложении.')
    try:
        name = max_client.login(phone, work_dir)
    except MaxError as e:
        print(f'  ❌ MAX: {e}')
        return 1
    except Exception as e:
        print(f'  ❌ {type(e).__name__}: {e}')
        return 1
    print(f'  ✅ MAX: {name}')
    env['MAX_PHONE'] = phone
    config.write_env_file(env)
    print(f'Номер сохранён в {config.ENV_FILE}, сессия — в {work_dir}')
    return 0


# --- первичная настройка ---

def _vk_login():
    """Токен по логину и паролю (прямой вход официального приложения ВК). Пароль не сохраняется."""
    login = input('Логин ВК (телефон или почта): ').strip()
    password = getpass.getpass('Пароль ВК: ')
    code = captcha = None
    while True:
        try:
            r = password_login(login, password, code=code, **(captcha or {}))
            return r['access_token']
        except LoginNeeds as e:
            captcha = None
            if e.kind == '2fa':
                print(f'  {e.text}')
                code = input('  Код: ').strip()
            elif e.kind == 'captcha':
                print(f'  ВК просит капчу — откройте картинку в браузере:\n  {e.data.get("img")}')
                captcha = {'captcha_sid': e.data.get('sid'), 'captcha_key': input('  Текст с картинки: ').strip()}
            elif e.kind == 'wrong':
                print('  ❌ Неправильный логин или пароль')
                login = input('Логин ВК: ').strip() or login
                password = getpass.getpass('Пароль ВК: ')
                code = None
            elif e.kind == 'check':
                print(f'  ❌ {e.text}' + (f'\n  Пройдите проверку: {e.data["url"]}' if e.data.get('url') else ''))
                return None
            else:
                # «слишком много попыток» и т. п. — повторять бессмысленно и только продлит блокировку;
                # блокировка касается только входа по паролю — вход через браузер (VK ID) работает
                print(f'  ❌ {e.text}\n  Пароль больше не пробуем — войдите через браузер (способ 1).')
                return None


def _vk_browser():
    """Токен через VK ID в браузере: вход как на сайте (SMS-код, пуш), без пароля в консоли."""
    print('\nОткройте ссылку в браузере, где вы уже вошли на vk.com (или войдите — как на сайте), и нажмите\n'
          '«Разрешить». Откроется пустая страница с предупреждением «не копируйте данные из адресной строки» —\n'
          'это и есть токен: скопируйте адрес целиком и вставьте сюда (ввод скрыт).\n'
          'Если ВК ответил «Сервис заблокирован» или ошибкой — попробуйте следующую ссылку.')
    for i, url in enumerate(browser_auth_urls(), 1):
        print(f'\n  {i}) {url}')
    return extract_vk_token(getpass.getpass('\nАдрес страницы после «Разрешить» (пусто — назад): '))


def _ask_vk():
    while True:
        how = input('Токен ВК: 1 — через браузер, VK ID (рекомендуется), 2 — вставить готовый токен,\n'
                    '          3 — логин и пароль (часто блокируется ВК) [1]: ').strip()
        if how in ('', '1'):
            token = _vk_browser()
        elif how == '3':
            token = _vk_login()
        else:
            token = extract_vk_token(getpass.getpass('Токен ВК (или вся ссылка из адресной строки): '))
        if not token:
            continue
        ok = _check_vk_token(token)
        if ok or ok is None and input('  Сохранить этот токен всё равно? [y/N] ').strip().lower() in ('y', 'yes', 'д', 'да'):
            return token


def _check_vk_token(token, tries=3, pause=20):
    """True — токен рабочий; False — недействителен; None — токен живой, но ВК временно отказывает (flood)."""
    vk = VK(token)
    step = 'users.get'
    for attempt in range(1, tries + 1):
        try:
            step = 'users.get'
            name = vk.me()['name']
            print(f'  ✅ ВК: {name}')
            step = 'messages.getConversations'
            vk.call('messages.getConversations', count=1)
            print('  ✅ ВК: доступ к сообщениям есть')
            return True
        except TokenInvalid:
            print('  ❌ Токен недействителен, попробуйте ещё раз')
            return False
        except (VkError, VkNetError) as e:
            print(f'  ❌ ВК, {step}: {e}')
            if getattr(e, 'code', None) == 9 and attempt < tries:   # flood control — подождать и повторить
                print(f'  Жду {pause} с и пробую ещё раз ({attempt + 1}/{tries})…', flush=True)
                time.sleep(pause)
                continue
            # токен уже получен — не выбрасывать: при flood/сетевой ошибке его можно сохранить и проверить позже
            return None if vk._me or getattr(e, 'code', None) == 9 or isinstance(e, VkNetError) else False
    return None


def _ask_proxy(current=''):
    while True:
        hint = f' [{current}]' if current else ''
        raw = input(f'Прокси для Telegram (Enter — {"оставить" if current else "напрямую"}, "-" — убрать;\n'
                    f'  пример socks5h://127.0.0.1:1080){hint}: ').strip()
        if not raw:
            return current
        if raw == '-':
            return ''
        try:
            return config.validate_proxy(raw)
        except config.ConfigError as e:
            print(f'  ❌ {e}')


def _ask_tg(proxy=None):
    while True:
        token = getpass.getpass('Токен бота от @BotFather: ').strip()
        if not re.fullmatch(r'\d+:[\w-]{30,}', token):
            print('  ❌ Не похоже на токен бота (вид 123456:ABC…)')
            continue
        try:
            me = TG(token, proxy=proxy).get_me()
            print(f'  ✅ Бот @{me.get("username")}')
            return token
        except TgError as e:
            if e.code == 401:
                # что вставилось — без самого секрета: id бота (начало токена) и длина
                bot_id, _, rest = token.partition(':')
                print(f'  ❌ Telegram не принял токен (бот {bot_id}, после двоеточия {len(rest)} символов, '
                      'обычно 35). Скопируй его заново в @BotFather: /mybots → бот → API Token. '
                      'Если там нажимали Revoke — старый больше не работает.')
            else:
                print(f'  ❌ Telegram: {e}')
        except TgNetError as e:
            print(f'  ❌ Telegram недоступен: {e}')
            if not proxy:
                print('  Подсказка: если Telegram заблокирован, задайте TG_PROXY (например socks5h://127.0.0.1:1080).')


def _discover(tg, wait=600):
    print('\nТеперь в Telegram: создайте группу, в настройках включите «Темы», добавьте бота администратором\n'
          'с правом «Управление темами» и напишите в группу любое сообщение.\nЖду сообщение (до 10 минут)…',
          flush=True)
    deadline = time.time() + wait
    offset = None
    while time.time() < deadline:
        for u in tg.get_updates(offset, timeout=25, allowed=('message',)):
            offset = u['update_id'] + 1
            m = u.get('message') or {}
            c, f = m.get('chat') or {}, m.get('from') or {}
            if c.get('type') == 'group':
                print(f'  Группа «{c.get("title")}» — обычная группа. Включите «Темы» (станет супергруппой) '
                      'и напишите ещё раз.')
                continue
            if c.get('type') != 'supergroup':
                continue
            if m.get('sender_chat') or f.get('is_bot'):
                print('  Сообщение отправлено анонимно или ботом — отключите анонимность администратора '
                      'и напишите ещё раз.')
                continue
            who = ' '.join(x for x in (f.get('first_name'), f.get('last_name')) if x)
            print(f'\nГруппа «{c.get("title")}», темы: {"да" if c.get("is_forum") else "НЕТ"}\n'
                  f'Написал(а): {who}{" (@" + f["username"] + ")" if f.get("username") else ""}')
            if input('Это ваша группа и ваш аккаунт? [Y/n] ').strip().lower() in ('', 'y', 'yes', 'д', 'да'):
                tg.get_updates(offset, timeout=0)   # подтвердить: мост не получит эти сообщения
                return c['id'], f['id']
    raise SystemExit('За 10 минут сообщение из группы не пришло — запустите настройку ещё раз')


def setup(only=None):
    try:
        env = config.read_env_file()
    except FileNotFoundError:
        env = {}
    except PermissionError:
        print(f'Нет доступа к {config.ENV_FILE} — запускайте через «vk2tg setup»')
        return 1
    print('Настройка vk2tg. Токены при вводе не отображаются.')
    proxy = config.get_tg_proxy(env)
    if only is None:
        proxy = _ask_proxy(proxy)
        if proxy:
            env['TG_PROXY'] = proxy
        else:
            env.pop('TG_PROXY', None)
    if only in (None, 'vk'):
        env['VK_TOKEN'] = _ask_vk()
    if only in (None, 'tg'):
        env['TG_TOKEN'] = _ask_tg(proxy=proxy)
    if only is None or not env.get('TG_CHAT_ID'):
        env['TG_CHAT_ID'], env['OWNER_TG_ID'] = _discover(TG(env['TG_TOKEN'], proxy=proxy))
    for k, v in (('MIRROR_OWN', 'true'), ('MARK_READ_ON_REPLY', 'true'), ('FORWARD_COMMUNITIES', 'true'),
                 ('LOG_LEVEL', 'INFO')):
        env.setdefault(k, v)
    config.write_env_file(env)
    print(f'\nСохранено в {config.ENV_FILE} (права 600)\n')
    merged = {**{k: os.environ[k] for k in ('DB_PATH', 'MAX_DIR', 'TG_PROXY') if os.environ.get(k)}, **env}
    return check(config.load(merged))


# --- копии для других пользователей (vk2tg@<имя>, только ВК) ---

def _shared_env():
    """Общие несекретные настройки основного моста для новых копий (прокси, опциональный календарь)."""
    try:
        main_env = config.read_env_file(config.DEFAULT_ENV)
    except OSError:
        return {}
    keys = ('TG_PROXY', 'SCHEDULE_TRIGGER', 'SCHEDULE_PREFIX', 'CAL_DIR', 'CAL_BASE_URL')
    return {k: main_env[k] for k in keys if main_env.get(k)}


def add_instance():
    """Новая копия: токен её бота → env-файл (VK2TG_ENV) с кодом привязки; остальное пользователь делает в боте."""
    path = config.ENV_FILE
    if os.path.exists(path):
        print(f'{path} уже есть — копия создана раньше (ссылка: vk2tg -u <имя> link)')
        return 1
    shared = _shared_env()
    proxy = config.get_tg_proxy(shared)
    token = _ask_tg(proxy=proxy)
    used = [config.DEFAULT_ENV] + [os.path.join(INSTANCES, d, 'env') for d in _instances()]
    for p in used:
        try:
            if config.read_env_file(p).get('TG_TOKEN') == token:
                print(f'  ❌ Этот бот уже занят ({p}) — для каждой копии нужен свой бот')
                return 1
        except OSError:
            pass
    env = {'TG_TOKEN': token, 'ONBOARD': 'bot', 'PAIR_CODE': secrets.token_urlsafe(16),
           'DB_PATH': os.path.join(os.path.dirname(path), 'vk2tg.db'), 'RASP_DIR': '-',
           'MIRROR_OWN': 'true', 'MARK_READ_ON_REPLY': 'true', 'FORWARD_COMMUNITIES': 'true', 'LOG_LEVEL': 'INFO',
           **shared}
    config.write_env_file(env, path)
    print(f'Сохранено в {path} (права 600)')
    return show_link()


def show_link():
    try:
        env = config.read_env_file()
    except OSError as e:
        print(f'Нет настроек копии: {e}')
        return 1
    if not env.get('PAIR_CODE'):
        print('Пользователь уже привязан к боту' + (', подключение закончено' if not onboard.needed(env) else
                                                    f', сейчас шаг: {onboard.step(env)}'))
        return 0
    bot = TG(env['TG_TOKEN'], proxy=config.get_tg_proxy(env)).get_me().get('username')
    print(f'\nСсылка для подключения (по ней бот узнает владельца, работает один раз):\n  https://t.me/{bot}?start={env["PAIR_CODE"]}')
    return 0


INSTANCES = os.environ.get('VK2TG_INSTANCES', '/opt/vk2tg/data/u')


def _instances():
    try:
        return sorted(d for d in os.listdir(INSTANCES) if os.path.isfile(os.path.join(INSTANCES, d, 'env')))
    except OSError:
        return []


def run_onboarding(env):
    proxy = config.get_tg_proxy(env)
    config.setup_logging(env.get('LOG_LEVEL') or 'INFO', [env.get('TG_TOKEN', '')])
    env = onboard.Onboard(env, TG(env['TG_TOKEN'], proxy=proxy)).run()
    return run(config.load(env))


def main(argv=None):
    ap = argparse.ArgumentParser(prog='vk2tg', description='Мост ВКонтакте и MAX ⇄ Telegram')
    ap.add_argument('--check', action='store_true', help='проверить доступ к Telegram и ВК')
    ap.add_argument('--setup', action='store_true', help='первичная настройка')
    ap.add_argument('--set-token', choices=['vk', 'tg'], help='заменить токен')
    ap.add_argument('--max-login', action='store_true', help='вход в MAX по SMS')
    ap.add_argument('--rasp-sync', action='store_true', help='подтянуть последние расписания из ВК')
    ap.add_argument('--add', action='store_true', help='новая копия для другого пользователя (путь — VK2TG_ENV)')
    ap.add_argument('--link', action='store_true', help='ссылка привязки отдельной копии')
    ap.add_argument('--cal', action='store_true', help='как подключить календарь (подписка, CalDAV)')
    a = ap.parse_args(argv)
    if a.max_login:
        return max_login()
    if a.setup or a.set_token:
        return setup(a.set_token)
    if a.add:
        return add_instance()
    if a.link:
        return show_link()
    if a.cal:
        return show_cal()
    if not a.check and not a.rasp_sync:
        try:
            file_env = config.read_env_file()
        except OSError:
            file_env = {}
        if onboard.needed(file_env):   # копия коллеги ещё не подключена — подключение в личке с ботом
            return run_onboarding(file_env)
    try:
        cfg = config.load()
    except config.ConfigError as e:
        print(f'Ошибка настройки: {e}', file=sys.stderr)
        return 2
    if a.check:
        return check(cfg)
    if a.rasp_sync:
        return rasp_sync(cfg)
    return run(cfg)


if __name__ == '__main__':
    sys.exit(main())
