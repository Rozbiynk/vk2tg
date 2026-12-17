import json
from dataclasses import replace
from datetime import date, datetime, timezone

from app import rasp
from app.bridge_in import BridgeIn
from conftest import CHAT_PEER, vkmsg

WEEKDAYS = """@all
📆 Расписание смен на будни:

👉 23.11 понедельник

▫️10:00-16:00 Олег
▫️16:00-22:00 Елена

🎉 Банкет, зал 1
17:30-20:30 Ведущий - Олег
20:00-20:30 Квиз - Олег И Денис

АФИША:
🎨14:00 МК Рисование
🎨15:00 МК Лепка

👉 25.11 среда

▫️10:00-16:00 Мария
▫️16:00-22:00 Иван

🎄Репетиция программы
12:00 - Денис, Олег, Анна

АФИША:
🎨14:00 МК Открытка

 👉 27.11 пятница

▫️10:00-13:30(15:00-16:00) ???
🎯 12:00 Встреча - Ивана
🎭 Репетиция: Сценарий
13:00-15:00 Ольга, Олег и Денис
Подготовка Денис
"""
SENT = datetime(2026, 11, 21, 8, 0, tzinfo=timezone.utc)


def test_parse_days_whole_schedule_without_afisha():
    days = rasp.parse_days(WEEKDAYS, SENT)
    assert [d['date'] for d in days] == ['2026-11-23', '2026-11-25', '2026-11-27']
    mon = days[0]
    assert mon['label'] == 'понедельник'
    assert [(s['spans'], s['who']) for s in mon['shifts']] == [
        ([['10:00', '16:00']], ['Олег']), ([['16:00', '22:00']], ['Елена'])]
    [banquet] = mon['blocks']                      # афиша отброшена
    assert (banquet['icon'], banquet['title'], banquet['kind']) == ('🎉', 'Банкет, зал 1', 'banquet')
    assert [(i['from'], i['to'], i['title'], i['who']) for i in banquet['items']] == [
        ('17:30', '20:30', 'Ведущий', ['Олег']), ('20:00', '20:30', 'Квиз', ['Олег', 'Денис'])]
    assert 'Рисование' not in json.dumps(days, ensure_ascii=False)


def test_parse_people_only_single_and_unknown():
    days = rasp.parse_days(WEEKDAYS, SENT)
    rep = days[1]['blocks'][0]
    assert rep['kind'] == 'rehearsal' and rep['items'][0]['title'] == ''
    assert rep['items'][0]['who'] == ['Денис', 'Олег', 'Анна'] and rep['items'][0]['to'] is None
    fri = days[2]
    assert fri['shifts'][0]['spans'] == [['10:00', '13:30'], ['15:00', '16:00']] and fri['shifts'][0]['who'] == ['?']
    meeting, stage, note = fri['blocks']
    assert meeting['single'] and meeting['icon'] == '🎯' and meeting['items'][0]['who'] == ['Ивана']
    assert stage['items'][0]['who'] == ['Ольга', 'Олег', 'Денис']   # без тире, но это люди
    assert note['title'] == 'Подготовка Денис' and note['items'] == []


def test_mark_me_by_stem():
    days = rasp.mark_me(rasp.parse_days(WEEKDAYS, SENT), 'Иван')
    assert [s['me'] for s in days[1]['shifts']] == [False, True]
    assert days[2]['blocks'][0]['me'] and not days[0]['blocks'][0]['me']


def test_store_newer_wins_and_payload(db, tmp_path):
    t = SENT.timestamp()
    assert rasp.store(db, WEEKDAYS, t, 1) == 3
    fixed = WEEKDAYS.replace('▫️16:00-22:00 Елена', '▫️16:00-22:00 Иван')
    assert rasp.store(db, fixed, t + 60, 2) == 3
    assert rasp.store(db, WEEKDAYS, t - 60, 0) == 0          # старое сообщение (пересланное) не затирает
    p = rasp.payload(db, 'Иван', today=date(2026, 11, 24))
    mon = p['days'][0]
    assert mon['weekday'] == 'пн' and mon['shifts'][1]['who'] == ['Иван'] and mon['shifts'][1]['me']
    assert 'line' not in mon['shifts'][0] and p['me'] == 'Иван' and p['updated'].startswith('2026-11-21T11:01')
    assert rasp.payload(db, 'Иван', today=date(2026, 12, 10))['days'] == []   # старше недели — не отдаём
    assert not rasp.write_json(db, str(tmp_path / 'нет'), 'Иван')
    assert rasp.write_json(db, str(tmp_path), 'Иван')
    assert json.loads((tmp_path / 'rasp.json').read_text())['me'] == 'Иван'


def test_bridge_saves_rasp_on_new_and_edited(cfg, db, vk, tg, tmp_path, monkeypatch):
    monkeypatch.setattr(rasp, 'KEEP_DAYS_BACK', 100_000)   # тест не зависит от сегодняшней даты
    out = tmp_path / 'rasp'
    out.mkdir()
    b = BridgeIn(replace(cfg, schedule_trigger='Расписание смен', schedule_name='Иван', rasp_dir=str(out)),
                 db, vk, tg)
    m = vkmsg(5001, CHAT_PEER, WEEKDAYS, from_id=3, date=int(SENT.timestamp()))
    b.handle(m)
    data = json.loads((out / 'rasp.json').read_text())
    assert [d['date'] for d in data['days']] == ['2026-11-23', '2026-11-25', '2026-11-27']
    edited = dict(m, text=WEEKDAYS.replace('Ведущий', 'Модератор'), update_time=int(SENT.timestamp()) + 300)
    b.handle_edit(edited)
    assert 'Модератор' in (out / 'rasp.json').read_text()
