"""Состояние моста (для /status) и алерты в General (одинаковый — не чаще раза в 10 минут)."""
import logging
import threading
import time

log = logging.getLogger('alerts')

ALERT_INTERVAL = 600


class Health:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.started = clock()
        self.vk_state = 'starting'      # starting | ok | restarting | token
        self.vk_last_poll = None        # последний ответ long poll
        self.vk_last_event = None       # последнее пересланное сообщение из ВК
        self.tg_last_poll = None


class Alerts:
    def __init__(self, tg, chat_id, interval=ALERT_INTERVAL, clock=time.time):
        self.tg, self.chat_id, self.interval, self.clock = tg, chat_id, interval, clock
        self.sent = {}
        self.lock = threading.Lock()

    def send(self, text, key=None):
        key = key or text
        now = self.clock()
        with self.lock:
            last = self.sent.get(key)
            if last is not None and now - last < self.interval:
                return False
            self.sent[key] = now
        log.warning('alert: %s', key)
        try:
            self.tg.send_message(self.chat_id, text, html=False)
            return True
        except Exception as e:   # Telegram может быть недоступен — тогда остаётся только журнал
            log.warning('alert not delivered: %s', type(e).__name__)
            return False


def ago(seconds):
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f'{seconds} с'
    if seconds < 3600:
        return f'{seconds // 60} мин'
    if seconds < 86400:
        return f'{seconds // 3600} ч {seconds % 3600 // 60} мин'
    return f'{seconds // 86400} д {seconds % 86400 // 3600} ч'
