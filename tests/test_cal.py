"""Календарь-подписка и CalDAV: события по дням, замена исправленным расписанием, синхронизация."""
import re
from dataclasses import replace
from datetime import datetime, timezone

from app import cal
from app.db import DB
from test_schedule import SCHED_KW, WEEKEND

SENT = datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc).timestamp()


class FakeDav:
    def __init__(self):
        self.files, self.made, self.puts = None, 0, 0

    def list(self):
        return None if self.files is None else set(self.files)

    def make(self, title):
        self.files, self.made = {}, self.made + 1

    def put(self, name, data):
        self.files[name] = data
        self.puts += 1

    def delete(self, name):
        self.files.pop(name, None)


def test_store_replaces_days_and_feed(tmp_path):
    db = DB(str(tmp_path / 'x.db'))
    assert cal.store(db, WEEKEND, SENT, 1, 'Иван')
    first = cal.events(db)
    assert first and all(e.start.date().isoformat() in ('2026-10-10', '2026-10-11') for e in first)
    assert not cal.store(db, WEEKEND, SENT, 1, 'Иван')          # то же самое — без изменений
    moved = WEEKEND.replace('▫️16:00-22:00 Иван', '▫️16:00-22:00 Ольга')
    assert cal.store(db, moved, SENT, 1, 'Иван')                # правка: смену отдали Ольге
    assert len(cal.events(db)) == len(first) - 1
    assert not cal.store(db, WEEKEND, SENT - 3600, 0, 'Иван')   # старое сообщение новое не затирает
    assert cal.write_feed(db, str(tmp_path), 'Иван', prefix='Смены')
    data = (tmp_path / (cal.token(db) + '.ics')).read_bytes().decode()
    assert 'X-WR-CALNAME:Смены — Иван' in data and data.count('BEGIN:VEVENT') == len(first) - 1
    assert cal.sub_link(db, 'https://cal.example.com/cal/').startswith('https://cal.example.com/cal/s/')
    assert cal.sub_link(db) == '' and cal.token(db) == cal.token(db)
    assert not cal.write_feed(db, str(tmp_path / 'нет'), 'Иван')


def test_day_without_me_is_emptied(tmp_path):
    db = DB(str(tmp_path / 'x.db'))
    cal.store(db, WEEKEND, SENT, 1, 'Иван')
    gone = re.sub(r'Иван[а]?', 'Ольга', WEEKEND)
    assert cal.store(db, gone, SENT + 60, 2, 'Иван')
    assert cal.events(db) == []


def test_dav_sync_puts_changes_and_deletes(tmp_path):
    db = DB(str(tmp_path / 'x.db'))
    dav = FakeDav()
    cal.store(db, WEEKEND, SENT, 1, 'Иван')
    n = len(cal.events(db))
    assert cal.dav_sync(db, dav) == (n, 0) and dav.made == 1 and len(dav.files) == n
    assert all(f.endswith('.ics') and '@' not in f for f in dav.files)
    assert cal.dav_sync(db, dav) == (0, 0)                         # ничего не поменялось — ничего не шлём
    cal.store(db, WEEKEND.replace('▫️16:00-22:00 Иван', '▫️16:00-22:00 Ольга'), SENT, 1, 'Иван')
    assert cal.dav_sync(db, dav) == (0, 1) and len(dav.files) == n - 1
    dav.files['чужое.ics'] = b'x'
    assert cal.dav_sync(db, dav) == (0, 1) and 'чужое.ics' not in dav.files


def test_dav_client_parses_propfind():
    class Resp:
        def __init__(self, status, body):
            self.status, self.body = status, body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.body

    class Opener:
        def __init__(self):
            self.reqs = []

        def open(self, req, timeout=None):
            self.reqs.append(req)
            body = (b'<?xml version="1.0"?><multistatus xmlns="DAV:">'
                    b'<response><href>/user/cal/</href></response>'
                    b'<response><href>/user/cal/a1-vk2tg.ics</href></response>'
                    b'<response><href>/user/cal/%D0%B1.ics</href></response></multistatus>')
            return Resp(207, body)

    op = Opener()
    d = cal.Dav('http://127.0.0.1:5232/user/cal', 'user', 'pw', opener=op)
    assert d.list() == {'a1-vk2tg.ics', 'б.ics'}
    req = op.reqs[0]
    assert req.get_method() == 'PROPFIND' and req.get_header('Depth') == '1'
    assert req.get_header('Authorization').startswith('Basic ')


def test_diff_text_moved_added_removed(tmp_path):
    db = DB(str(tmp_path / 'x.db'))
    before, after = cal.store_diff(db, WEEKEND, SENT, 1, 'Иван')
    assert before == [] and after
    moved = WEEKEND.replace('▫️16:00-22:00 Иван', '▫️17:00-22:00 Иван')
    b, a = cal.store_diff(db, moved, SENT, 1, 'Иван')
    text = cal.diff_text(b, a)
    assert text.startswith('✏️ Расписание исправили') and '🔄 10.10 сб' in text and '16:00–22:00 → 17:00–22:00' in text
    assert cal.diff_text(a, a) is None
    gone = re.sub(r'Иван[а]?', 'Ольга', moved)
    b, a = cal.store_diff(db, gone, SENT, 1, 'Иван')
    assert a == [] and cal.diff_text(b, a).count('➖') == len(b)
    assert cal.summary([], 'Иван') == '📅 Иван: в расписании тебя нет'


def test_bridge_with_calendar_replies_text_not_file(cfg, db, vk, tg, tmp_path):
    from app.bridge_in import BridgeIn
    from conftest import CHAT_PEER, vkmsg
    c = replace(cfg, cal_dir=str(tmp_path), **SCHED_KW)
    b = BridgeIn(c, db, vk, tg)
    b.handle(vkmsg(4001, CHAT_PEER, WEEKEND, from_id=3))
    fwd = tg.sent('send_message')[0]
    reply = tg.sent('send_message')[-1]
    assert not tg.sent('send_media')                                  # .ics-файлов больше нет
    assert reply['reply_to'] == fwd['id'] and reply['text'].startswith('📅 Иван — в календаре (6)')
    assert (tmp_path / (cal.token(db) + '.ics')).read_bytes().count(b'BEGIN:VEVENT') == 6
    n = len(tg.sent('send_message'))
    b.handle_edit(vkmsg(4001, CHAT_PEER, WEEKEND + '\nвсем удачи', from_id=3, update_time=1_791_600_000))
    assert not [x for x in tg.sent('send_message')[n:] if 'календар' in x['text']]   # правка не про меня — молчим
    moved = WEEKEND.replace('▫️16:00-22:00 Иван', '▫️17:00-22:00 Иван')
    b.handle_edit(vkmsg(4001, CHAT_PEER, moved, from_id=3, update_time=1_791_600_100))
    diff = [x for x in tg.sent('send_message') if x['text'].startswith('✏️ Расписание исправили')]
    assert len(diff) == 1 and diff[0]['reply_to'] == fwd['id'] and '→ 17:00–22:00' in diff[0]['text']
    assert b'T170000' in (tmp_path / (cal.token(db) + '.ics')).read_bytes()


def test_publish_failure_marks_retry(tmp_path):
    from app.config import Config
    db = DB(str(tmp_path / 'x.db'))
    cal.store(db, WEEKEND, SENT, 1, 'Иван')

    class Down(FakeDav):
        def list(self):
            raise cal.DavError('PROPFIND: connection refused')

    cfg = Config(vk_token='v', tg_token='t', tg_chat_id=1, owner_tg_id=1, cal_dir=str(tmp_path),
                 schedule_trigger='Расписание смен', schedule_name='Иван',
                 dav_url='http://127.0.0.1:1/x/', dav_user='u', dav_pass='p')
    assert not cal.publish(db, cfg, dav=Down()) and db.get_state('cal_dirty') == '1'
    dav = FakeDav()
    assert cal.publish(db, cfg, dav=dav) and db.get_state('cal_dirty') == '0' and dav.files
    assert not cal.retry_if_needed(db, cfg)                           # всё обновлено — повторять нечего
