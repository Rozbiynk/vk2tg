from dataclasses import replace
from datetime import datetime, timezone

from app import schedule as S
from app.bridge_in import BridgeIn
from conftest import CHAT_PEER, vkmsg

WEEKEND = """@all
Возможны изменения

📆 Расписание смен на выходные:

👉 10.10 Суббота

▫️10:00-12:30; 14:00-16:00 Ольга
▫️16:00-22:00 Иван

🎯12:00 Консультация - Мария

🎉 Банкет, зал 1
11:00-13:00 Программа - Иван

👉 11.10 Воскресенье

▫️10:00-13:30(15:00-16:00) Иван
❗️Общее собрание команды❗️
11:00 - Олег, Ольга, Иван, Денис
❗️18:00 - Квиз - Ивана

АФИША:
🎨14:00 Мастер-класс
"""
SENT = datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc)
SCHED_KW = dict(schedule_trigger='Расписание смен', schedule_name='Иван', schedule_prefix='Смены')


def rows(events):
    return [(f'{e.start:%d.%m %H:%M}', f'{e.end:%d.%m %H:%M}', e.title) for e in events]


def test_parse_takes_only_named_lines():
    assert rows(S.parse(WEEKEND, 'Иван', SENT)) == [
        ('10.10 11:00', '10.10 13:00', 'Программа'),
        ('10.10 16:00', '10.10 22:00', 'Смена'),
        ('11.10 10:00', '11.10 13:30', 'Смена'),
        ('11.10 11:00', '11.10 12:00', 'Общее собрание команды'),   # название из заголовка группы
        ('11.10 15:00', '11.10 16:00', 'Смена'),
        ('11.10 18:00', '11.10 19:00', 'Квиз'),                      # «Ивана» тоже считается
    ]


def test_parse_note_and_year():
    ev = S.parse(WEEKEND, 'Иван', SENT)[0]
    assert ev.start.year == 2026 and ev.note == 'Банкет, зал 1\n11:00-13:00 Программа - Иван'
    jan = S.parse('Расписание смен\n👉 02.01 пятница\n▫️18:00-22:00 Иван', 'Иван',
                  datetime(2026, 12, 28, tzinfo=timezone.utc))
    assert jan[0].start.date().isoformat() == '2027-01-02'


def test_parse_overnight_and_nobody():
    ev = S.parse('👉 03.10\n▫️20:00-02:00 Иван', 'Иван', SENT)
    assert rows(ev) == [('03.10 20:00', '04.10 02:00', 'Смена')]
    assert S.parse(WEEKEND, 'Елена', SENT) == []


def test_ics_valid_and_stable_uid():
    ev = S.parse(WEEKEND, 'Иван', SENT)
    a = S.to_ics(ev, prefix='Смены', now=SENT).decode()
    assert a == S.to_ics(ev, prefix='Смены', now=SENT).decode()
    assert a.startswith('BEGIN:VCALENDAR\r\n') and a.endswith('END:VCALENDAR\r\n')
    assert a.count('BEGIN:VEVENT') == 6 and a.count('TRIGGER:-PT2H\r') == 5 and a.count('TRIGGER:-PT2H30M') == 1
    assert 'DTSTART;TZID=Europe/Moscow:20261010T160000' in a
    flat = a.replace('\r\n ', '')
    assert 'SUMMARY:Смены: Программа' in flat and 'Банкет\\, зал 1\\n' in flat
    assert all(len(line.encode()) <= 75 for line in a.split('\r\n'))
    assert len({line for line in a.split('\r\n') if line.startswith('UID:')}) == 6   # две смены 11.10 — разные UID
    assert S.filename(ev, prefix='Смены') == 'Смены_10.10-11.10.ics'
    assert S.filename(ev) == 'schedule_10.10-11.10.ics'
    assert S.caption(ev, 'Иван').splitlines()[1] == '10.10 сб 11:00–13:00 Программа'


def test_bridge_attaches_ics_reply(cfg, db, vk, tg):
    b = BridgeIn(replace(cfg, **SCHED_KW), db, vk, tg)
    b.handle(vkmsg(4001, CHAT_PEER, WEEKEND, from_id=3))
    fwd = tg.sent('send_message')[0]
    doc = tg.sent('send_media')[0]
    assert doc['kind'] == 'document' and doc['reply_to'] == fwd['id'] and doc['thread_id'] == fwd['thread_id']
    name, data = doc['media']
    assert name == 'Смены_10.10-11.10.ics' and data.count(b'BEGIN:VEVENT') == 6
    assert doc['caption'].startswith('📅 Иван')


def test_bridge_disabled_schedule_by_default(cfg, db, vk, tg):
    b = BridgeIn(cfg, db, vk, tg)
    b.handle(vkmsg(4001, CHAT_PEER, WEEKEND, from_id=3))
    assert not tg.sent('send_media')


def test_bridge_forwarded_schedule_and_no_events(cfg, db, vk, tg):
    b = BridgeIn(replace(cfg, **SCHED_KW), db, vk, tg)
    b.handle(vkmsg(4001, 2, 'смотри', fwd_messages=[{'from_id': 3, 'date': 1_791_500_000, 'text': WEEKEND}]))
    assert len(tg.sent('send_media')) == 1
    b.handle(vkmsg(4002, CHAT_PEER, 'Расписание смен\n👉 10.10\n▫️10:00-16:00 Ольга', from_id=3))
    assert tg.sent('send_message')[-1]['text'] == '📅 Иван: в расписании ничего нет'
    b.handle(vkmsg(4003, CHAT_PEER, 'а где расписание?', from_id=3,
                   reply_message={'text': WEEKEND, 'date': 1_791_500_000}))
    assert len(tg.sent('send_media')) == 1   # ответ на расписание — не новое расписание


def test_bridge_schedule_failure_does_not_break_forwarding(cfg, db, vk, tg, monkeypatch):
    def boom(*a, **kw):
        raise ValueError('x')
    monkeypatch.setattr(S, 'parse', boom)
    b = BridgeIn(replace(cfg, **SCHED_KW), db, vk, tg)
    b.handle(vkmsg(4001, CHAT_PEER, WEEKEND, from_id=3))
    assert db.msg_exists(4001) and not tg.sent('send_media')


def test_bridge_edited_schedule_resends_ics_only_on_change(cfg, db, vk, tg):
    b = BridgeIn(replace(cfg, **SCHED_KW), db, vk, tg)
    b.handle(vkmsg(4001, CHAT_PEER, WEEKEND, from_id=3))
    fwd = tg.sent('send_message')[0]
    assert len(tg.sent('send_media')) == 1
    b.handle_edit(vkmsg(4001, CHAT_PEER, WEEKEND + '\nвсем удачи', from_id=3, update_time=1_791_600_000))
    assert len(tg.sent('send_media')) == 1   # мои смены не изменились — файл не нужен
    moved = WEEKEND.replace('▫️16:00-22:00 Иван', '▫️17:00-22:00 Иван')
    b.handle_edit(vkmsg(4001, CHAT_PEER, moved, from_id=3, update_time=1_791_600_100))
    doc = tg.sent('send_media')[-1]
    assert len(tg.sent('send_media')) == 2 and doc['reply_to'] == fwd['id']
    assert doc['caption'].startswith('✏️ Расписание исправили') and b'T170000' in doc['media'][1]
    b.handle_edit(vkmsg(4001, CHAT_PEER, moved, from_id=3, update_time=1_791_600_100))   # повтор события
    assert len(tg.sent('send_media')) == 2
