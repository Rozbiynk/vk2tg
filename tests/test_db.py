import sqlite3

from app.db import DB, MIGRATIONS


def test_migrations_idempotent(cfg):
    a = DB(cfg.db_path)
    assert a.version() == len(MIGRATIONS)
    a.close()
    b = DB(cfg.db_path)
    assert b.version() == len(MIGRATIONS)
    assert b.conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
    b.close()


def test_dedup_by_vk_message_id(db):
    assert db.add_msg(5, 'in', vk_message_id=100, tg_ids=[1]) is not None
    assert db.add_msg(5, 'in', vk_message_id=100, tg_ids=[2]) is None
    assert db.msg_exists(100)
    assert db.msg_by_tg(2) is None   # откат: часть второй записи не осталась


def test_parts_map_to_message(db):
    rid = db.add_msg(5, 'in', vk_message_id=100, vk_cmid=7, tg_ids=[11, 12, 13])
    assert db.msg_by_tg(13)['id'] == rid
    assert db.msg_by_tg(11)['vk_cmid'] == 7
    assert db.tg_for_vk(5, vk_message_id=100) == 11
    assert db.tg_for_vk(5, vk_cmid=7) == 11


def test_out_row_and_echo(db):
    rid = db.add_msg(5, 'out', vk_random_id=777, tg_ids=[50])
    assert db.find_out_by_random(5, 777)['id'] == rid
    assert db.find_out_by_random(6, 777) is None      # другой диалог
    db.attach_vk(rid, 900, 33)
    row = db.msg_by_tg(50)
    assert (row['vk_message_id'], row['vk_cmid']) == (900, 33)
    db.attach_vk(rid, 900, None)                      # повторно — не ломается, cmid не теряется
    assert db.msg_by_tg(50)['vk_cmid'] == 33


def test_chats_and_state(db):
    db.save_chat(5, 10, 'Анна', 'user')
    db.set_status(5, 'muted')
    db.save_chat(5, 11, 'Анна И.', 'user')            # новая тема — статус сохраняется
    c = db.get_chat(5)
    assert (c['thread_id'], c['title'], c['status']) == (11, 'Анна И.', 'muted')
    assert db.chat_by_thread(11)['peer_id'] == 5
    db.clear_thread(5)
    assert db.chat_by_thread(11) is None
    assert db.chat_counts() == {'muted': 1}
    db.set_state('x', 5)
    assert db.get_state('x') == '5'
    db.bump_last_vk_id(10)
    db.bump_last_vk_id(3)
    assert db.get_state('last_vk_message_id') == '10'


def test_thread_unique(db):
    db.save_chat(5, 10, 'A', 'user')
    try:
        db.save_chat(6, 10, 'B', 'user')
        assert False, 'thread_id must be unique'
    except sqlite3.IntegrityError:
        pass
