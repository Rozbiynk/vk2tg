"""Общий скелет входящего моста (источник → темы Telegram).

BridgeIn (ВК) и MaxIn (MAX) различаются источником событий, форматом сообщений и методами БД;
общее — тема на диалог с пересозданием, fallback rich → обычный HTML, дедуп правок,
попытка «фото по URL, не принял Telegram — загрузить и отправить файлами».
"""
import logging
import time

from . import formatting as F
from .tg_client import TgError, ThreadNotFound

log = logging.getLogger('bridge')

MEDIA_MAX = 50          # медиа в одном rich-сообщении
EDITS_TTL = 48 * 3600   # с: записи о перенесённых правках старше двух суток забываем
EDITS_MAX = 5000        # жёсткий потолок записей — словарь не растёт бесконечно


class RichRejected(Exception):
    """Telegram отверг само rich-сообщение (ещё ничего не отправлено) — можно повторить обычным HTML."""

    def __init__(self, error):
        super().__init__(str(error))
        self.error = error


class IncomingBridge:
    """Скелет входящего моста. Специфика источника — в хуках:
    _chat_row/_save_chat/_clear_thread (БД), _resolve (вид и название диалога),
    _topic_title/_topic_kind (оформление темы), _key_label/_msg_label (метки в логах),
    _send_rich/_send_plain (отправка)."""

    def __init__(self, cfg, db, tg, health=None, avatars=None):
        self.cfg, self.db, self.tg, self.health = cfg, db, tg, health
        self.avatars = avatars
        self.chat_id = cfg.tg_chat_id
        self._edits = {}   # ключ сообщения → (сигнатура правки, ts): дедуп повторных событий, с обрезкой

    # --- дедуп правок ---
    def _edit_seen(self, key, sig):
        """True — такую правку уже переносили (источник может прислать событие повторно).
        Иначе запоминает её; словарь ограничен EDITS_MAX записей и EDITS_TTL по возрасту."""
        entry = self._edits.get(key)
        if entry and entry[0] == sig:
            return True
        self._edits[key] = (sig, time.time())
        if len(self._edits) > EDITS_MAX:
            self._prune_edits()
        return False

    def _prune_edits(self):
        cutoff = time.time() - EDITS_TTL
        self._edits = {k: v for k, v in self._edits.items() if v[1] >= cutoff}
        if len(self._edits) > EDITS_MAX:   # всё свежее, но слишком много — оставить новейшую половину
            newest = sorted(self._edits.items(), key=lambda kv: kv[1][1])[-EDITS_MAX // 2:]
            self._edits = dict(newest)

    # --- темы ---
    def topic_for(self, key):
        """Запись чата с темой; темы ещё нет — создать. Вид и название диалога — из _resolve."""
        row = self._chat_row(key)
        if row and row['thread_id']:
            return row
        kind, title = self._resolve(key, row)
        thread = self.tg.create_topic(self.chat_id, F.topic_name(self._topic_title(title)), self._topic_kind(kind))
        self._save_chat(key, thread, title, kind)
        log.info('%s: topic %s created (%s)', self._key_label(key), thread, kind)
        return self._chat_row(key)

    def _in_topic(self, key, send):
        """send(thread_id) в теме диалога; тему удалили в Telegram — создаём заново и повторяем один раз."""
        for attempt in (0, 1):
            row = self.topic_for(key)
            try:
                return send(row['thread_id'])
            except ThreadNotFound:
                if attempt:
                    raise
                log.warning('%s: topic %s gone, recreating', self._key_label(key), row['thread_id'])
                self._clear_thread(key)

    # --- отправка ---
    def _send_all(self, thread, msg, *args):
        """Rich-сообщением; Telegram его отверг — то же самое обычным HTML."""
        if self.cfg.rich_messages:
            try:
                return self._send_rich(thread, msg, *args)
            except RichRejected as e:
                log.warning('%s: rich message rejected (%s), sending plain', self._msg_label(msg), e.error)
        return self._send_plain(thread, msg, *args)

    def _rich_attempt(self, send, has_pics, ctx):
        """send(by_url) → [id]: сначала фото по URL, не принял Telegram — загружаем и отправляем файлами.
        Любой другой отказ Telegram — RichRejected (ещё ничего не отправлено)."""
        try:
            try:
                return [send(by_url=True)]
            except ThreadNotFound:
                raise
            except TgError as e:
                if not has_pics:
                    raise
                log.info('%s: rich photos by URL rejected (%s), uploading', ctx, e.code)
            return [send(by_url=False)]
        except ThreadNotFound:
            raise
        except TgError as e:
            raise RichRejected(e) from None

    def _relay_edit(self, chat, tg_id, single_part, rich_edit, parts, preview, label):
        """Правка в Telegram: rich-копию правим на месте (Telegram сам пометит «изменено»),
        иначе — ответом на копию с новым текстом. Возвращает 'rich' | 'plain' | 'same'."""
        if self.cfg.rich_messages and single_part:
            try:
                rich_edit()
                return 'rich'
            except RichRejected as e:
                if 'not modified' in e.error.description.lower():
                    return 'same'
                log.warning('%s: rich edit rejected (%s), replying', label, e.error)
        for part in parts:
            self.tg.send_message(self.chat_id, part, chat['thread_id'], reply_to=tg_id, silent=True,
                                 preview=preview)
        return 'plain'

    # --- хуки ---
    def _chat_row(self, key):
        raise NotImplementedError

    def _save_chat(self, key, thread, title, kind):
        raise NotImplementedError

    def _clear_thread(self, key):
        raise NotImplementedError

    def _resolve(self, key, row):
        """(kind, title) диалога; row — запись БД или None."""
        raise NotImplementedError

    def _topic_title(self, title):
        return title

    def _topic_kind(self, kind):
        return kind

    def _key_label(self, key):
        return str(key)

    def _msg_label(self, msg):
        raise NotImplementedError
