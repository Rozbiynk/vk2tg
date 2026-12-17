"""Очередь повтора сбойных апдейтов Telegram (TgRetry) и обрезка записей о правках."""
import threading
import time
from types import SimpleNamespace

from app import bridge_base
from app.bridge_base import IncomingBridge
from app.main import RETRY_MAX_ATTEMPTS, TgRetry, _update_label
from app.tg_client import TgNetError


class FakeAlerts:
    def __init__(self):
        self.sent = []

    def send(self, text, key=None):
        self.sent.append((key, text))


class FakeBridge:
    """handle_update бросает заданные исключения, потом принимает апдейт."""
    def __init__(self, *fails):
        self.fails = list(fails)
        self.calls = []

    def handle_update(self, u):
        self.calls.append(u['update_id'])
        if self.fails:
            raise self.fails.pop(0)


def run_retry(bridge, alerts):
    """TgRetry с мгновенным backoff; возвращает (retry, stop) — stop надо выставить в конце."""
    stop = threading.Event()
    r = TgRetry(lambda: bridge, alerts, stop, sleep=lambda *_: None)
    t = threading.Thread(target=r._run, daemon=True)
    t.start()
    return r, stop


def wait_for(cond, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_update_label():
    u = {'update_id': 7, 'message': {'chat': {'id': -100}, 'message_thread_id': 42, 'text': 'секрет'}}
    label = _update_label(u)
    assert 'message' in label and '-100' in label and '42' in label
    assert 'секрет' not in label   # текст в алерты не попадает
    assert _update_label({'update_id': 1}) == '?, чат None'


def test_retry_delivers_failed_update():
    bridge = FakeBridge(ValueError('boom'))
    alerts = FakeAlerts()
    r, stop = run_retry(bridge, alerts)
    try:
        r.push({'update_id': 7, 'message': {'chat': {'id': -100}}})
        assert wait_for(lambda: bridge.calls == [7, 7])
        assert wait_for(lambda: any(k == 'tg-update-ok-7' for k, _ in alerts.sent))
    finally:
        stop.set()


def test_retry_gives_up_with_alert_after_max_attempts():
    bridge = FakeBridge(*([ValueError('boom')] * 10))
    alerts = FakeAlerts()
    r, stop = run_retry(bridge, alerts)
    try:
        r.push({'update_id': 9, 'message': {'chat': {'id': -100}, 'message_thread_id': 3}})
        assert wait_for(lambda: any(k == 'tg-update-lost-9' for k, _ in alerts.sent))
        assert len(bridge.calls) == RETRY_MAX_ATTEMPTS
        text = dict(alerts.sent)['tg-update-lost-9']
        assert 'update_id 9' in text and 'тема 3' in text
    finally:
        stop.set()


def test_retry_network_errors_do_not_consume_attempts():
    # 2 сетевых сбоя + 4 обычных: если бы сеть тратила попытки, после 5 вызовов апдейт выбросили бы
    bridge = FakeBridge(TgNetError('down'), TgNetError('down'), *([ValueError('boom')] * 4))
    alerts = FakeAlerts()
    r, stop = run_retry(bridge, alerts)
    try:
        r.push({'update_id': 5, 'message': {'chat': {'id': -100}}})
        assert wait_for(lambda: any(k == 'tg-update-ok-5' for k, _ in alerts.sent))
        assert len(bridge.calls) == 7
        assert not any(k == 'tg-update-lost-5' for k, _ in alerts.sent)
    finally:
        stop.set()


# --- обрезка _edits ---

def make_bridge():
    cfg = SimpleNamespace(tg_chat_id=-100)
    return IncomingBridge(cfg, db=None, tg=None)


def test_edits_dedup_and_ttl(monkeypatch):
    b = make_bridge()
    assert not b._edit_seen(1, 'v1')
    assert b._edit_seen(1, 'v1')      # та же правка — повтор события
    assert not b._edit_seen(1, 'v2')  # новая правка того же сообщения

    old = time.time() - bridge_base.EDITS_TTL - 10
    b._edits[2] = ('old', old)        # запись старше TTL
    monkeypatch.setattr(bridge_base, 'EDITS_MAX', 2)
    b._edit_seen(3, 'new')            # превышение потолка → обрезка по TTL
    assert 2 not in b._edits and 1 in b._edits and 3 in b._edits


def test_edits_hard_cap_keeps_newest(monkeypatch):
    b = make_bridge()
    monkeypatch.setattr(bridge_base, 'EDITS_MAX', 4)
    for i in range(5):
        b._edit_seen(i, f'v{i}')      # все свежие — обрезка по возрасту не поможет
    assert len(b._edits) <= 2         # осталась новейшая половина
    assert 4 in b._edits and 0 not in b._edits
