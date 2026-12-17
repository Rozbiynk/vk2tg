"""SQLite (WAL). У каждого потока своё соединение: DB(path) в потоке.

Схема — как в ТЗ (chats, msg_map, state) плюс msg_parts: одно сообщение ВК в Telegram может стать
несколькими (текст, фото, файлы, длинный текст частями) — ответ свайпом на любую часть находит исходное.
MAX (v2) — те же три сущности в таблицах max_chats, max_msgs, max_parts.
rasp_days (v3) — опциональное расписание по дням (app/rasp.py); cal_days (v4) — события календаря по дням (app/cal.py).
Версия схемы — PRAGMA user_version, миграции применяются при старте.
"""
import sqlite3
import time

MIGRATIONS = [
    # 1
    """
    CREATE TABLE chats (
      peer_id     INTEGER PRIMARY KEY,
      thread_id   INTEGER UNIQUE,
      title       TEXT NOT NULL,
      kind        TEXT NOT NULL,
      status      TEXT NOT NULL DEFAULT 'active',
      created_at  TEXT NOT NULL
    );
    CREATE TABLE msg_map (
      id             INTEGER PRIMARY KEY AUTOINCREMENT,
      peer_id        INTEGER NOT NULL,
      vk_message_id  INTEGER,
      vk_cmid        INTEGER,
      vk_random_id   INTEGER,
      tg_message_id  INTEGER,
      direction      TEXT NOT NULL,
      created_at     TEXT NOT NULL
    );
    CREATE UNIQUE INDEX ux_msg_vk ON msg_map(vk_message_id) WHERE vk_message_id IS NOT NULL;
    CREATE INDEX ix_msg_tg ON msg_map(tg_message_id);
    CREATE INDEX ix_msg_random ON msg_map(vk_random_id);
    CREATE TABLE state (
      key   TEXT PRIMARY KEY,
      value TEXT NOT NULL
    );
    CREATE TABLE msg_parts (
      tg_message_id  INTEGER PRIMARY KEY,
      map_id         INTEGER NOT NULL REFERENCES msg_map(id) ON DELETE CASCADE
    );
    """,
    # 2 — MAX: свои диалоги и сообщения (id MAX и ВК пересекаются, поэтому отдельные таблицы)
    """
    CREATE TABLE max_chats (
      chat_id     INTEGER PRIMARY KEY,
      thread_id   INTEGER UNIQUE,
      title       TEXT NOT NULL,
      kind        TEXT NOT NULL,
      status      TEXT NOT NULL DEFAULT 'active',
      created_at  TEXT NOT NULL
    );
    CREATE TABLE max_msgs (
      id             INTEGER PRIMARY KEY AUTOINCREMENT,
      chat_id        INTEGER NOT NULL,
      max_id         INTEGER,
      tg_message_id  INTEGER,
      direction      TEXT NOT NULL,
      created_at     TEXT NOT NULL
    );
    CREATE UNIQUE INDEX ux_max_msg ON max_msgs(chat_id, max_id) WHERE max_id IS NOT NULL;
    CREATE INDEX ix_max_tg ON max_msgs(tg_message_id);
    CREATE TABLE max_parts (
      tg_message_id  INTEGER PRIMARY KEY,
      map_id         INTEGER NOT NULL REFERENCES max_msgs(id) ON DELETE CASCADE
    );
    """,
    # 3 — опциональное расписание по дням (app/rasp.py); src_date — время отправки исходного сообщения
    """
    CREATE TABLE rasp_days (
      day       TEXT PRIMARY KEY,
      data      TEXT NOT NULL,
      src_date  INTEGER NOT NULL,
      msg_id    INTEGER,
      updated   TEXT NOT NULL
    );
    """,
    # 4 — мои события по дням для календаря-подписки и CalDAV (app/cal.py); events — JSON-список
    """
    CREATE TABLE cal_days (
      day       TEXT PRIMARY KEY,
      events    TEXT NOT NULL,
      src_date  INTEGER NOT NULL,
      msg_id    INTEGER,
      updated   TEXT NOT NULL
    );
    """,
]


def now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


class DB:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.execute('PRAGMA synchronous=NORMAL')
        self.conn.execute('PRAGMA foreign_keys=ON')
        self.migrate()

    def close(self):
        self.conn.close()

    def migrate(self):
        c = self.conn
        c.execute('BEGIN IMMEDIATE')
        try:
            v = c.execute('PRAGMA user_version').fetchone()[0]
            for i, sql in enumerate(MIGRATIONS[v:], start=v + 1):
                for stmt in sql.split(';'):
                    if stmt.strip():
                        c.execute(stmt)
                c.execute(f'PRAGMA user_version={i}')
            c.execute('COMMIT')
        except BaseException:
            c.execute('ROLLBACK')
            raise

    def version(self):
        return self.conn.execute('PRAGMA user_version').fetchone()[0]

    # --- chats ---
    def get_chat(self, peer_id):
        return self.conn.execute('SELECT * FROM chats WHERE peer_id=?', (peer_id,)).fetchone()

    def chat_by_thread(self, thread_id):
        if thread_id is None:
            return None
        return self.conn.execute('SELECT * FROM chats WHERE thread_id=?', (thread_id,)).fetchone()

    def save_chat(self, peer_id, thread_id, title, kind):
        """Новая привязка или новая тема для известного диалога (статус сохраняется)."""
        self.conn.execute(
            'INSERT INTO chats(peer_id, thread_id, title, kind, created_at) VALUES(?,?,?,?,?) '
            'ON CONFLICT(peer_id) DO UPDATE SET thread_id=excluded.thread_id, title=excluded.title, kind=excluded.kind',
            (peer_id, thread_id, title, kind, now_iso()))

    def clear_thread(self, peer_id):
        self.conn.execute('UPDATE chats SET thread_id=NULL WHERE peer_id=?', (peer_id,))

    def set_title(self, peer_id, title):
        self.conn.execute('UPDATE chats SET title=? WHERE peer_id=?', (title, peer_id))

    def set_status(self, peer_id, status):
        assert status in ('active', 'muted', 'archived')
        self.conn.execute('UPDATE chats SET status=? WHERE peer_id=?', (status, peer_id))

    def chat_counts(self):
        rows = self.conn.execute('SELECT status, COUNT(*) FROM chats GROUP BY status').fetchall()
        return {r[0]: r[1] for r in rows}

    # --- msg_map ---
    def msg_exists(self, vk_message_id):
        return self.conn.execute('SELECT 1 FROM msg_map WHERE vk_message_id=?', (vk_message_id,)).fetchone() is not None

    def add_msg(self, peer_id, direction, vk_message_id=None, vk_cmid=None, vk_random_id=None, tg_ids=()):
        """Записывает сообщение и все его части в Telegram. None, если такой vk_message_id уже есть."""
        tg_ids = [t for t in tg_ids if t]
        c = self.conn
        c.execute('BEGIN IMMEDIATE')
        try:
            cur = c.execute(
                'INSERT INTO msg_map(peer_id, vk_message_id, vk_cmid, vk_random_id, tg_message_id, direction, created_at) '
                'VALUES(?,?,?,?,?,?,?)',
                (peer_id, vk_message_id, vk_cmid, vk_random_id, tg_ids[0] if tg_ids else None, direction, now_iso()))
            row_id = cur.lastrowid
            for t in tg_ids:
                c.execute('INSERT OR REPLACE INTO msg_parts(tg_message_id, map_id) VALUES(?,?)', (t, row_id))
            c.execute('COMMIT')
            return row_id
        except sqlite3.IntegrityError:
            c.execute('ROLLBACK')
            return None
        except BaseException:
            c.execute('ROLLBACK')
            raise

    def find_out_by_random(self, peer_id, random_id):
        if not random_id:
            return None
        return self.conn.execute(
            "SELECT * FROM msg_map WHERE vk_random_id=? AND peer_id=? AND direction='out' ORDER BY id DESC LIMIT 1",
            (random_id, peer_id)).fetchone()

    def attach_vk(self, row_id, vk_message_id, vk_cmid=None):
        """Эхо ответа из Telegram пришло из ВК (или messages.send вернул id) — дописываем id."""
        try:
            self.conn.execute(
                'UPDATE msg_map SET vk_message_id=COALESCE(?, vk_message_id), vk_cmid=COALESCE(?, vk_cmid) WHERE id=?',
                (vk_message_id, vk_cmid, row_id))
        except sqlite3.IntegrityError:
            pass   # этот id уже записан другой строкой — оставляем как есть

    def delete_msg(self, row_id):
        self.conn.execute('DELETE FROM msg_map WHERE id=?', (row_id,))

    def vk_row(self, vk_message_id):
        return self.conn.execute('SELECT * FROM msg_map WHERE vk_message_id=?', (vk_message_id,)).fetchone()

    def part_count(self, map_id):
        return self.conn.execute('SELECT COUNT(*) FROM msg_parts WHERE map_id=?', (map_id,)).fetchone()[0]

    def msg_by_tg(self, tg_message_id):
        return self.conn.execute(
            'SELECT m.* FROM msg_parts p JOIN msg_map m ON m.id=p.map_id WHERE p.tg_message_id=? '
            'UNION ALL SELECT * FROM msg_map WHERE tg_message_id=? ORDER BY id DESC LIMIT 1',
            (tg_message_id, tg_message_id)).fetchone()

    def tg_for_vk(self, peer_id, vk_message_id=None, vk_cmid=None):
        """Первое сообщение в Telegram для сообщения ВК (чтобы ответ из ВК показать ответом и в Telegram)."""
        if vk_message_id:
            r = self.conn.execute('SELECT tg_message_id FROM msg_map WHERE vk_message_id=?', (vk_message_id,)).fetchone()
            if r and r[0]:
                return r[0]
        if vk_cmid:
            r = self.conn.execute(
                'SELECT tg_message_id FROM msg_map WHERE peer_id=? AND vk_cmid=? AND tg_message_id IS NOT NULL '
                'ORDER BY id DESC LIMIT 1', (peer_id, vk_cmid)).fetchone()
            if r:
                return r[0]
        return None

    def vk_row_by_cmid(self, peer_id, cmid):
        """Строка msg_map сообщения ВК, у которого есть копия в Telegram (для реакций)."""
        return self.conn.execute(
            'SELECT * FROM msg_map WHERE peer_id=? AND vk_cmid=? AND tg_message_id IS NOT NULL ORDER BY id DESC LIMIT 1',
            (peer_id, cmid)).fetchone()

    # --- state ---
    def get_state(self, key, default=None):
        r = self.conn.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
        return r[0] if r else default

    def set_state(self, key, value):
        self.conn.execute('INSERT INTO state(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                          (key, str(value)))

    def bump_last_vk_id(self, vk_message_id):
        cur = int(self.get_state('last_vk_message_id', 0) or 0)
        if vk_message_id and vk_message_id > cur:
            self.set_state('last_vk_message_id', vk_message_id)

    # --- MAX ---
    def max_chat(self, chat_id):
        return self.conn.execute('SELECT * FROM max_chats WHERE chat_id=?', (chat_id,)).fetchone()

    def max_chat_by_thread(self, thread_id):
        if thread_id is None:
            return None
        return self.conn.execute('SELECT * FROM max_chats WHERE thread_id=?', (thread_id,)).fetchone()

    def max_save_chat(self, chat_id, thread_id, title, kind):
        self.conn.execute(
            'INSERT INTO max_chats(chat_id, thread_id, title, kind, created_at) VALUES(?,?,?,?,?) '
            'ON CONFLICT(chat_id) DO UPDATE SET thread_id=excluded.thread_id, title=excluded.title, kind=excluded.kind',
            (chat_id, thread_id, title, kind, now_iso()))

    def max_clear_thread(self, chat_id):
        self.conn.execute('UPDATE max_chats SET thread_id=NULL WHERE chat_id=?', (chat_id,))

    def max_set_title(self, chat_id, title):
        self.conn.execute('UPDATE max_chats SET title=? WHERE chat_id=?', (title, chat_id))

    def max_set_status(self, chat_id, status):
        assert status in ('active', 'muted', 'archived')
        self.conn.execute('UPDATE max_chats SET status=? WHERE chat_id=?', (status, chat_id))

    def max_chat_counts(self):
        rows = self.conn.execute('SELECT status, COUNT(*) FROM max_chats GROUP BY status').fetchall()
        return {r[0]: r[1] for r in rows}

    def max_msg_exists(self, chat_id, max_id):
        return self.conn.execute('SELECT 1 FROM max_msgs WHERE chat_id=? AND max_id=?',
                                 (chat_id, max_id)).fetchone() is not None

    def max_add_msg(self, chat_id, direction, max_id=None, tg_ids=()):
        """Как add_msg. None, если (chat_id, max_id) уже записан."""
        tg_ids = [t for t in tg_ids if t]
        c = self.conn
        c.execute('BEGIN IMMEDIATE')
        try:
            cur = c.execute(
                'INSERT INTO max_msgs(chat_id, max_id, tg_message_id, direction, created_at) VALUES(?,?,?,?,?)',
                (chat_id, max_id, tg_ids[0] if tg_ids else None, direction, now_iso()))
            row_id = cur.lastrowid
            for t in tg_ids:
                c.execute('INSERT OR REPLACE INTO max_parts(tg_message_id, map_id) VALUES(?,?)', (t, row_id))
            c.execute('COMMIT')
            return row_id
        except sqlite3.IntegrityError:
            c.execute('ROLLBACK')
            return None
        except BaseException:
            c.execute('ROLLBACK')
            raise

    def max_attach(self, row_id, max_id):
        try:
            self.conn.execute('UPDATE max_msgs SET max_id=? WHERE id=?', (max_id, row_id))
        except sqlite3.IntegrityError:
            pass

    def max_delete_msg(self, row_id):
        self.conn.execute('DELETE FROM max_msgs WHERE id=?', (row_id,))

    def max_part_count(self, map_id):
        return self.conn.execute('SELECT COUNT(*) FROM max_parts WHERE map_id=?', (map_id,)).fetchone()[0]

    def max_msg_by_tg(self, tg_message_id):
        return self.conn.execute(
            'SELECT m.* FROM max_parts p JOIN max_msgs m ON m.id=p.map_id WHERE p.tg_message_id=? '
            'UNION ALL SELECT * FROM max_msgs WHERE tg_message_id=? ORDER BY id DESC LIMIT 1',
            (tg_message_id, tg_message_id)).fetchone()

    def max_row(self, chat_id, max_id):
        return self.conn.execute(
            'SELECT * FROM max_msgs WHERE chat_id=? AND max_id=? AND tg_message_id IS NOT NULL', (chat_id, max_id)).fetchone()

    def max_tg_for(self, chat_id, max_id):
        r = self.conn.execute('SELECT tg_message_id FROM max_msgs WHERE chat_id=? AND max_id=?',
                              (chat_id, max_id)).fetchone()
        return r[0] if r else None

    # --- расписание по дням ---
    def rasp_put(self, day, data, src_date, msg_id=None):
        """Сохранить день, если сообщение не старше сохранённого; True — сохранено."""
        cur = self.conn.execute(
            'INSERT INTO rasp_days(day, data, src_date, msg_id, updated) VALUES (?, ?, ?, ?, ?) '
            'ON CONFLICT(day) DO UPDATE SET data=excluded.data, src_date=excluded.src_date, '
            'msg_id=excluded.msg_id, updated=excluded.updated WHERE excluded.src_date >= rasp_days.src_date',
            (day, data, src_date, msg_id, now_iso()))
        return cur.rowcount > 0

    def rasp_days(self, since):
        return self.conn.execute('SELECT * FROM rasp_days WHERE day >= ? ORDER BY day', (since,)).fetchall()

    # --- мои события по дням (календарь) ---
    def cal_put(self, day, events, src_date, msg_id=None):
        """Сохранить события дня, если сообщение не старше сохранённого и что-то поменялось; True — поменялось."""
        cur = self.conn.execute(
            'INSERT INTO cal_days(day, events, src_date, msg_id, updated) VALUES (?, ?, ?, ?, ?) '
            'ON CONFLICT(day) DO UPDATE SET events=excluded.events, src_date=excluded.src_date, '
            'msg_id=excluded.msg_id, updated=excluded.updated '
            'WHERE excluded.src_date >= cal_days.src_date AND excluded.events != cal_days.events',
            (day, events, src_date, msg_id, now_iso()))
        return cur.rowcount > 0

    def cal_get(self, day):
        return self.conn.execute('SELECT * FROM cal_days WHERE day=?', (day,)).fetchone()

    def cal_days(self):
        return self.conn.execute('SELECT * FROM cal_days ORDER BY day').fetchall()
