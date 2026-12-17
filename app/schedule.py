"""Опциональный разбор текстового расписания смен → события одного человека → .ics.

Формат сообщения в беседе ВК:

    📆 Расписание смен на выходные:
    👉 10.10 Суббота
    ▫️16:00-22:00 Иван                  ← смена
    🎉 Мероприятие, зал 1               ← заголовок группы строк (до пустой строки)
    11:00-13:00 Программа - Иван        ← событие
    🎯12:00 Встреча - Иван              ← одно время — событие на час

Строки без нужного имени пропускаются. Время — московское.
"""
import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

TZID = 'Europe/Moscow'
MSK = timezone(timedelta(hours=3))
DEFAULT_LEN = timedelta(hours=1)
WEEKDAYS = ('пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс')

DAY_RE = re.compile(r'^\W*(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?(?!\d)')
RANGE_RE = re.compile(r'(?<![\d:])(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})(?![\d:])')
TIME_RE = re.compile(r'(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])')
EDGE_RE = re.compile(r'^[\W_]+|[^\w)?!]+$')   # эмодзи, ▫️, ❗️ и знаки по краям
DASH_RE = re.compile(r'\s+[-–—]\s+|\s+[-–—]$|^[-–—]\s+')


@dataclass(frozen=True)
class Event:
    start: datetime
    end: datetime
    title: str
    note: str = ''        # заголовок группы и исходная строка
    shift: bool = False
    group: str = ''       # заголовок группы строк


def is_schedule(text, trigger):
    return bool(text and trigger and trigger.lower() in text.lower())


def _year(day, month, sent):
    """Год не указан — ближайший к дате отправки (декабрьское расписание на январь)."""
    best = None
    for y in (sent.year - 1, sent.year, sent.year + 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if best is None or abs((d - sent).days) < abs((best - sent).days):
            best = d
    return best


def _clean(s):
    s = EDGE_RE.sub('', s.strip())
    s = re.sub(r'\?{2,}', '', s)
    return re.sub(r'\s+', ' ', s).strip(' :;,.-–—')


def _title(line, name_re):
    """«11:00-13:00 Программа - Иван» → «Программа» (люди после тире отбрасываются)."""
    raw = TIME_RE.sub(' ', RANGE_RE.sub(' ', line))
    s = _clean(raw)
    parts = DASH_RE.split(s, maxsplit=1)
    if len(parts) == 2:
        return _clean(parts[0])
    if re.match(r'^[\W_]*[-–—]', raw):   # «11:00 - Олег, Иван» — одни имена, название из заголовка группы
        return ''
    return s


def _at(day, h, m):
    return datetime(day.year, day.month, day.day, tzinfo=MSK) + timedelta(hours=int(h), minutes=int(m))


def _day(m, sent):
    d, mo, y = int(m[1]), int(m[2]), m[3]
    if not (1 <= d <= 31 and 1 <= mo <= 12):
        return None
    if not y:
        return _year(d, mo, sent)
    try:
        return date(int(y) + (2000 if len(y) == 2 else 0), mo, d)
    except ValueError:
        return None


def parse(text, name, sent=None, fallback='Событие'):
    """Текст расписания → события, где упомянут name (по основе имени: «Иван», «Ивана»)."""
    sent = (sent or datetime.now(MSK)).astimezone(MSK).date()
    stem = name[:-1] if len(name) > 4 and name[-1] in 'йяаь' else name
    name_re = re.compile(r'(?<!\w)' + re.escape(stem) + r'\w*', re.I)
    events, day, header = [], None, None
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line:
            header = None
            continue
        m = DAY_RE.match(line)
        if m and not TIME_RE.search(line):
            day, header = _day(m, sent), None
            continue
        ranges = RANGE_RE.findall(line)
        times = [] if ranges else TIME_RE.findall(line)
        if not ranges and not times:
            header = _clean(line) or None
            continue
        if day is None or not name_re.search(line):
            continue
        shift = line.startswith('▫')
        title = 'Смена' if shift else (_title(line, name_re) or header or fallback or 'Событие')
        note = '\n'.join(x for x in (header if header and header != title else None, line) if x)
        spans = [(_at(day, a, b), _at(day, c, e)) for a, b, c, e in ranges] or \
                [(_at(day, a, b), _at(day, a, b) + DEFAULT_LEN) for a, b in times]
        for start, end in spans:
            if end <= start:   # через полночь
                end += timedelta(days=1)
            ev = Event(start, end, title, note, shift, '' if shift else header or '')
            if ev not in events:
                events.append(ev)
    return sorted(events, key=lambda e: (e.start, e.end))


# --- iCalendar (RFC 5545) ---

def _esc(s):
    return s.replace('\\', '\\\\').replace(';', '\\;').replace(',', '\\,').replace('\n', '\\n')


def _fold(line):
    """Строки длиннее 75 байт переносятся (продолжение с пробела), не разрывая символы UTF-8."""
    out, cur, size = [], '', 0
    for ch in line:
        n = len(ch.encode())
        if size + n > 75:
            out.append(cur)
            cur, size = ' ', 1
        cur += ch
        size += n
    out.append(cur)
    return '\r\n'.join(out)


def _local(dt):
    return dt.astimezone(MSK).strftime('%Y%m%dT%H%M%S')


def uid(ev, n=0):
    """Постоянный UID (дата + название + номер): повторный импорт исправленного расписания обновляет событие."""
    key = f'{ev.start.date().isoformat()}|{ev.title}|{n}'
    return hashlib.sha1(key.encode()).hexdigest()[:20] + '@vk2tg'


ALARM_MIN = 120          # напоминание по умолчанию
SHIFT_ALARM_MIN = 120    # смена
BANQUET_ALARM_MIN = 150  # банкет


def alarm_minutes(ev):
    if ev.shift:
        return SHIFT_ALARM_MIN
    if 'банкет' in ev.group.lower():
        return BANQUET_ALARM_MIN
    return ALARM_MIN


def _trigger(minutes):
    h, m = divmod(minutes, 60)
    return '-PT' + (f'{h}H' if h else '') + (f'{m}M' if m else '')


def uids(events):
    """UID по порядку: одинаковые (дата, название) в одном дне различаются номером."""
    seen, out = {}, []
    for ev in events:
        k = (ev.start.date(), ev.title)
        n = seen[k] = seen.get(k, -1) + 1
        out.append(uid(ev, n))
    return out


def to_ics(events, prefix='', now=None, alarms=True, ids=None, head=()):
    """ids — готовые UID (для календаря по одному событию в файле), head — строки шапки (имя календаря)."""
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//vk2tg//schedule//RU', 'CALSCALE:GREGORIAN',
             'METHOD:PUBLISH', *head,
             'BEGIN:VTIMEZONE', f'TZID:{TZID}', 'BEGIN:STANDARD', 'DTSTART:19700101T000000',
             'TZOFFSETFROM:+0300', 'TZOFFSETTO:+0300', 'TZNAME:MSK', 'END:STANDARD', 'END:VTIMEZONE']
    for ev, ev_uid in zip(events, ids or uids(events)):
        summary = f'{prefix}: {ev.title}' if prefix else ev.title
        lines += ['BEGIN:VEVENT', f'UID:{ev_uid}', f'DTSTAMP:{stamp}',
                  f'DTSTART;TZID={TZID}:{_local(ev.start)}', f'DTEND;TZID={TZID}:{_local(ev.end)}',
                  f'SUMMARY:{_esc(summary)}']
        if ev.note:
            lines.append(f'DESCRIPTION:{_esc(ev.note)}')
        if alarms:
            lines += ['BEGIN:VALARM', 'ACTION:DISPLAY', f'DESCRIPTION:{_esc(summary)}',
                      f'TRIGGER:{_trigger(alarm_minutes(ev))}', 'END:VALARM']
        lines.append('END:VEVENT')
    lines.append('END:VCALENDAR')
    return ('\r\n'.join(_fold(x) for x in lines) + '\r\n').encode()


def filename(events, prefix=''):
    days = sorted({e.start.date() for e in events})
    span = f'{days[0]:%d.%m}' if len(days) == 1 else f'{days[0]:%d.%m}-{days[-1]:%d.%m}'
    return f'{prefix or "schedule"}_{span}.ics'


def caption(events, name):
    """Подпись к файлу: по строке на событие."""
    if not events:
        return f'📅 {name}: в расписании ничего нет'
    rows = [f'{e.start:%d.%m} {WEEKDAYS[e.start.weekday()]} {e.start:%H:%M}–{e.end:%H:%M} {e.title}' for e in events]
    return f'📅 {name} — в календарь ({len(events)}):\n' + '\n'.join(rows)
