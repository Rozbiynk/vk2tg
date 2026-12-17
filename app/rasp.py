"""Опциональный разбор текстового расписания целиком → JSON по дням (`RASP_DIR/rasp.json`).

В отличие от schedule.py (строки одного человека → .ics) здесь берутся все смены и события.
Секция «АФИША» отбрасывается до следующего дня.

Расписание может приходить частями, поэтому дни хранятся по отдельности (таблица rasp_days):
новое сообщение заменяет только свои дни, и только если оно не старше сохранённого.
Наружу — один JSON (`write_json`), который можно отдавать любым веб-сервером.
"""
import json
import logging
import os
import re
import tempfile
from datetime import date, datetime, timedelta, timezone

from .schedule import DAY_RE, MSK, RANGE_RE, TIME_RE, WEEKDAYS, _day

log = logging.getLogger(__name__)

AFISHA_RE = re.compile(r'^[\W_]*афиша', re.I)
ICON_RE = re.compile(r'^([^\w\s\d]+)')            # эмодзи в начале строки
LEAD_EMOJI = re.compile(r'^[^\w\s\d\-–—]+')       # то же, но тире не трогает («12:00 - Олег, Иван»)
EDGE_RE = re.compile(r'^[\W_]+|[^\w)?!»"]+$')
DASH_SPLIT = re.compile(r'\s+[-–—]\s+')
PEOPLE_SPLIT = re.compile(r'\s*,\s*|\s+[иИ]\s+|\s*\+\s*')
KEEP_DAYS_BACK = 7   # прошедшие дни в JSON (листать назад)


def _clean(s):
    s = EDGE_RE.sub('', (s or '').strip())
    return re.sub(r'\s+', ' ', s).strip(' :;,.-–—')


def _icon(line):
    m = ICON_RE.match(line.strip())
    if not m:
        return ''
    icon = m[1].replace('▫️', '').replace('▫', '').strip(' -–—:;,.')
    return icon


def _norm(name):
    return name.lower().replace('ё', 'е')


def _stem_re(name):
    stem = name[:-1] if len(name) > 4 and name[-1] in 'йяаь' else name
    return re.compile(r'(?<!\w)' + re.escape(stem) + r'\w*', re.I)


def _hm(h, m):
    return f'{int(h):02d}:{m}'


def _times(line):
    """Все промежутки строки: [(с, до)], одиночное время — (с, None)."""
    ranges = RANGE_RE.findall(line)
    if ranges:
        return [(_hm(a, b), _hm(c, d)) for a, b, c, d in ranges]
    return [(_hm(a, b), None) for a, b in TIME_RE.findall(line)]


def _strip_times(line):
    s = RANGE_RE.sub(' ', line)
    s = TIME_RE.sub(' ', s)
    return re.sub(r'[()]', ' ', s)


def _people(s):
    """«Олег И Иван, Анна» → имена; «???» (ещё не назначили) → «?»."""
    out = []
    for x in PEOPLE_SPLIT.split(s):
        p = '?' if re.fullmatch(r'\W*\?+\W*', x.strip()) else _clean(x)
        if p:
            out.append(p)
    return out


def _known_names(text):
    """Имена из строк смен (▫️) — по ним строка «13:00-15:00 Анна, Олег и Иван» без тире
    понимается как список людей, а «11:00-13:00 Ведущий» — как название."""
    names = set()
    for raw in (text or '').splitlines():
        line = raw.strip()
        if line.startswith('▫'):
            names.update(_norm(p) for p in _people(_strip_times(line)))
        elif TIME_RE.search(line):
            parts = DASH_SPLIT.split(_strip_times(line).strip())
            if len(parts) >= 2:
                names.update(_norm(p) for p in _people(parts[-1]))
    return names


def _item(line, known):
    """«17:30-20:30 Ведущий - Олег» → {from, to, title, who}."""
    rest = _strip_times(line)
    rest = LEAD_EMOJI.sub('', rest.strip()).strip()
    people_only = bool(re.match(r'^[-–—]', rest))
    rest = rest.lstrip('-–— ').strip()
    parts = DASH_SPLIT.split(rest)
    if len(parts) >= 2:
        title, who = _clean(' - '.join(parts[:-1])), _people(parts[-1])
    elif people_only:
        title, who = '', _people(rest)
    else:
        ppl = _people(rest)
        names = len(ppl) >= 2 and all(re.fullmatch(r'[А-ЯЁ][а-яё]+', p) for p in ppl)
        if ppl and (names or all(_norm(p) in known for p in ppl)):
            title, who = '', ppl
        else:
            title, who = _clean(rest), []
    return title, who


def _kind(title):
    t = title.lower()
    if 'банкет' in t:
        return 'banquet'
    if 'репетиц' in t:
        return 'rehearsal'
    return 'event'


def parse_days(text, sent=None):
    """Текст расписания → [{date, label, shifts, blocks}] (без афиши)."""
    sent = (sent or datetime.now(MSK)).astimezone(MSK).date()
    known = _known_names(text)
    days, day, block, skip = [], None, None, False
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line:
            block = None
            continue
        m = DAY_RE.match(line)
        if m and not TIME_RE.search(line):
            d = _day(m, sent)
            if d is None:
                continue
            label = _clean(line[m.end():])
            day = {'date': d.isoformat(), 'label': label, 'shifts': [], 'blocks': []}
            days.append(day)
            block, skip = None, False
            continue
        if day is None or skip:
            continue
        if AFISHA_RE.match(line):
            skip, block = True, None
            continue
        spans = _times(line)
        if line.startswith('▫'):
            who = _people(_strip_times(line).replace('▫️', ' ').replace('▫', ' '))
            if spans:
                day['shifts'].append({'spans': [list(s) for s in spans], 'who': who, 'line': line})
                continue
        if not spans:   # заголовок группы: «🎉 Банкет», «🎄Репетиция», заметка
            title = _clean(line)
            if not title:
                continue
            block = {'icon': _icon(line), 'title': title, 'kind': _kind(title), 'items': []}
            day['blocks'].append(block)
            continue
        title, who = _item(line, known)
        for a, b in spans:
            it = {'from': a, 'to': b, 'title': title, 'who': who, 'line': line}
            if block is not None:
                block['items'].append(it)
            else:   # мероприятие одной строкой: «🎯 12:00 Встреча - Иван»
                day['blocks'].append({'icon': _icon(line), 'title': title, 'kind': _kind(title),
                                      'items': [it], 'single': True})
    return days


def mark_me(days, name):
    """Флаг me у смен и строк, где упомянут name (по основе: «Иван», «Ивана»)."""
    if not name:
        return days
    rx = _stem_re(name)
    for d in days:
        for s in d['shifts']:
            s['me'] = any(rx.fullmatch(p) for p in s['who']) or bool(rx.search(s['line']))
        for b in d['blocks']:
            for it in b['items']:
                it['me'] = bool(rx.search(it['line']))
            b['me'] = any(it['me'] for it in b['items'])
    return days


# --- хранение и выдача ---

def store(db, text, sent_ts, msg_id):
    """Разобрать и сохранить дни; вернуть число сохранённых (старое сообщение новое не затирает)."""
    sent = datetime.fromtimestamp(sent_ts, timezone.utc)
    n = 0
    for d in parse_days(text, sent):
        if not d['shifts'] and not d['blocks']:
            continue
        if db.rasp_put(d['date'], json.dumps(d, ensure_ascii=False), int(sent_ts), msg_id):
            n += 1
    return n


def payload(db, name, today=None):
    today = today or datetime.now(MSK).date()
    since = (today - timedelta(days=KEEP_DAYS_BACK)).isoformat()
    rows = db.rasp_days(since)
    days = mark_me([json.loads(r['data']) for r in rows], name)
    for d in days:
        d['weekday'] = WEEKDAYS[date.fromisoformat(d['date']).weekday()]
        for s in d['shifts']:
            s.pop('line', None)
        for b in d['blocks']:
            for it in b['items']:
                it.pop('line', None)
    sent = max((r['src_date'] for r in rows), default=0)
    return {'me': name or '', 'days': days,
            'updated': datetime.fromtimestamp(sent, MSK).isoformat() if sent else None,
            'generated': datetime.now(MSK).isoformat(timespec='seconds')}


def write_json(db, out_dir, name):
    """Атомарно записать out_dir/rasp.json. Нет каталога — тихо пропустить (страница не настроена)."""
    if not out_dir or not os.path.isdir(out_dir):
        return False
    data = json.dumps(payload(db, name), ensure_ascii=False, separators=(',', ':')).encode()
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix='.rasp-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        os.chmod(tmp, 0o640)
        os.replace(tmp, os.path.join(out_dir, 'rasp.json'))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True
