"""Опциональный обновляемый календарь событий из расписаний → подписка .ics и CalDAV.

Каждое расписание (новое или исправленное) заменяет события только своих дней (таблица cal_days):
старое сообщение новое не затирает. По всем сохранённым дням:

  * подписка (webcal) — один файл CAL_DIR/<токен>.ics, который можно отдавать веб-сервером
    (публичный URL задаётся через CAL_BASE_URL). Токен — в state (cal_token), случайный.
  * CalDAV (DAV_URL) — совместимый сервер (например Radicale), по файлу на событие: изменилось —
    PUT, исчезло из расписания — DELETE.

UID событий те же, что в .ics-файлах (schedule.uids): одно и то же событие везде одно.
"""
import base64
import hashlib
import json
import logging
import os
import secrets
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from xml.etree import ElementTree

from . import rasp, schedule

log = logging.getLogger(__name__)

REFRESH = 'PT1H'        # как часто подписке перечитывать файл (подсказка клиенту)
DAV_TIMEOUT = 20


# --- хранение ---

def _ev_dict(e):
    return {'start': e.start.isoformat(), 'end': e.end.isoformat(), 'title': e.title, 'note': e.note,
            'shift': e.shift, 'group': e.group}


def _ev(d):
    return schedule.Event(datetime.fromisoformat(d['start']), datetime.fromisoformat(d['end']), d['title'],
                          d.get('note', ''), d.get('shift', False), d.get('group', ''))


def enabled(cfg):
    """Календарь подключён (подписка или CalDAV) — тогда .ics-файлы ответом на расписание не нужны."""
    return bool(cfg.schedule_trigger and cfg.schedule_name
                and ((cfg.cal_dir and os.path.isdir(cfg.cal_dir)) or cfg.dav_url))


def _day_events(db, days):
    out = []
    for day in days:
        r = db.cal_get(day)
        out += [_ev(d) for d in json.loads(r['events'])] if r else []
    return out


def store_diff(db, text, sent_ts, msg_id, name, fallback='Событие'):
    """Мои события из расписания → по дням. Дни из расписания без меня становятся пустыми (меня сняли).
    Возвращает (было, стало) — события этих дней до и после записи."""
    if not name:
        return [], []
    sent = datetime.fromtimestamp(sent_ts, timezone.utc)
    by_day = {}
    for e in schedule.parse(text, name, sent, fallback=fallback):
        by_day.setdefault(e.start.date().isoformat(), []).append(e)
    days = sorted({d['date'] for d in rasp.parse_days(text, sent)} | set(by_day))
    before = _day_events(db, days)
    for day in days:
        data = json.dumps([_ev_dict(e) for e in by_day.get(day, [])], ensure_ascii=False)
        db.cal_put(day, data, int(sent_ts), msg_id)
    return before, _day_events(db, days)


def store(db, text, sent_ts, msg_id, name, fallback='Событие'):
    """То же, True — что-то изменилось."""
    before, after = store_diff(db, text, sent_ts, msg_id, name, fallback=fallback)
    return before != after


# --- тексты в Telegram (вместо .ics-файлов, когда календарь подключён) ---

def _when(e):
    return f'{e.start:%d.%m} {schedule.WEEKDAYS[e.start.weekday()]}'


def _span(e):
    return f'{e.start:%H:%M}–{e.end:%H:%M}'


def summary(evs, name):
    """Ответ на новое расписание: мои события строками."""
    if not evs:
        return f'📅 {name}: в расписании тебя нет'
    rows = [f'{_when(e)} {_span(e)} {e.title}' for e in evs]
    return f'📅 {name} — в календаре ({len(evs)}):\n' + '\n'.join(rows)


def diff_text(before, after):
    """Ответ на правку: что поменялось в моих событиях. None — для меня ничего (только описание и т. п.)."""
    key = lambda e: (e.start, e.end, e.title)   # noqa: E731
    b, a = {key(e) for e in before}, {key(e) for e in after}
    gone = [e for e in before if key(e) not in a]
    new = [e for e in after if key(e) not in b]
    rows = []
    for e in list(gone):   # то же событие в тот же день, другое время — «перенесли»
        twin = next((x for x in new if x.start.date() == e.start.date() and x.title == e.title), None)
        if twin:
            rows.append(f'🔄 {_when(e)} {e.title}: {_span(e)} → {_span(twin)}')
            gone.remove(e)
            new.remove(twin)
    rows += [f'➕ {_when(e)} {_span(e)} {e.title}' for e in new]
    rows += [f'➖ {_when(e)} {_span(e)} {e.title}' for e in gone]
    if not rows:
        return None
    return '✏️ Расписание исправили — календарь обновлён:\n' + '\n'.join(rows)


def events(db):
    out = []
    for r in db.cal_days():
        out += [_ev(d) for d in json.loads(r['events'])]
    return out


def token(db):
    t = db.get_state('cal_token')
    if not t:
        t = secrets.token_urlsafe(18)
        db.set_state('cal_token', t)
    return t


def sub_link(db, base_url=''):
    base = (base_url or '').rstrip('/')
    return f'{base}/s/{token(db)}' if base else ''


# --- подписка ---

def feed(evs, name, prefix=''):
    cal_name = f'{prefix} — {name}' if prefix else name
    head = [f'X-WR-CALNAME:{schedule._esc(cal_name)}', f'X-WR-TIMEZONE:{schedule.TZID}',
            f'REFRESH-INTERVAL;VALUE=DURATION:{REFRESH}', f'X-PUBLISHED-TTL:{REFRESH}']
    return schedule.to_ics(evs, prefix=prefix, head=head)


def write_feed(db, out_dir, name, prefix=''):
    """Атомарно записать out_dir/<токен>.ics. Нет каталога — тихо пропустить."""
    if not out_dir or not name or not os.path.isdir(out_dir):
        return False
    data = feed(events(db), name, prefix=prefix)
    path = os.path.join(out_dir, token(db) + '.ics')
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix='.cal-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


# --- CalDAV ---

class DavError(Exception):
    pass


class Dav:
    """Минимальный клиент WebDAV для одной коллекции CalDAV (мимо системного прокси)."""

    def __init__(self, url, user, password, opener=None):
        self.url = url.rstrip('/') + '/'
        self.auth = 'Basic ' + base64.b64encode(f'{user}:{password}'.encode()).decode()
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _req(self, method, url, data=None, headers=None):
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={'Authorization': self.auth, **(headers or {})})
        try:
            with self.opener.open(req, timeout=DAV_TIMEOUT) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except OSError as e:
            raise DavError(f'{method}: {e}') from e

    def list(self):
        """Имена файлов в коллекции; None — коллекции нет."""
        body = b'<?xml version="1.0"?><propfind xmlns="DAV:"><prop><getetag/></prop></propfind>'
        code, out = self._req('PROPFIND', self.url, body, {'Depth': '1', 'Content-Type': 'application/xml'})
        if code == 404:
            return None
        if code != 207:
            raise DavError(f'PROPFIND {code}')
        base = urllib.parse.urlparse(self.url).path
        names = set()
        for href in ElementTree.fromstring(out).iter('{DAV:}href'):
            path = urllib.parse.unquote(href.text or '')
            if path.rstrip('/') != base.rstrip('/') and path.startswith(base):
                names.add(path[len(base):])
        return names

    def make(self, title):
        body = ('<?xml version="1.0"?><C:mkcalendar xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
                f'<D:set><D:prop><D:displayname>{title}</D:displayname>'
                '<C:supported-calendar-component-set><C:comp name="VEVENT"/></C:supported-calendar-component-set>'
                '</D:prop></D:set></C:mkcalendar>').encode()
        code, _ = self._req('MKCALENDAR', self.url, body, {'Content-Type': 'application/xml'})
        if code not in (200, 201):
            raise DavError(f'MKCALENDAR {code}')

    def put(self, name, data):
        code, _ = self._req('PUT', self.url + urllib.parse.quote(name), data, {'Content-Type': 'text/calendar'})
        if code not in (200, 201, 204):
            raise DavError(f'PUT {code}')

    def delete(self, name):
        code, _ = self._req('DELETE', self.url + urllib.parse.quote(name))
        if code not in (200, 204, 404):
            raise DavError(f'DELETE {code}')


def dav_items(evs, prefix=''):
    """{имя файла: .ics с одним событием}. DTSTAMP — от начала события, чтобы файл не менялся зря."""
    out = {}
    for e, u in zip(evs, schedule.uids(evs)):
        out[u.replace('@', '-') + '.ics'] = schedule.to_ics([e], prefix=prefix, ids=[u], now=e.start)
    return out


def dav_sync(db, dav, title='', prefix=''):
    """Привести коллекцию к сохранённым событиям: (добавлено/изменено, удалено)."""
    want = dav_items(events(db), prefix=prefix)
    have = dav.list()
    if have is None:
        dav.make(title or prefix or 'Schedule')
        have = set()
    sums = json.loads(db.get_state('dav_sums') or '{}')
    put = deleted = 0
    for name in sorted(have - set(want)):
        dav.delete(name)
        sums.pop(name, None)
        deleted += 1
    for name, data in want.items():
        h = hashlib.sha1(data).hexdigest()
        if name in have and sums.get(name) == h:
            continue
        dav.put(name, data)
        sums[name] = h
        put += 1
    db.set_state('dav_sums', json.dumps({k: v for k, v in sums.items() if k in want}))
    return put, deleted


# --- всё вместе ---

RETRY = 600   # не вышло обновить — повтор раз в 10 минут (main.cal_worker), пока не получится


def publish(db, cfg, dav=None):
    """Обновить подписку и CalDAV; сбой одного не мешает другому. False — что-то не вышло (state cal_dirty:
    повторит cal_worker)."""
    ok = True
    try:
        write_feed(db, cfg.cal_dir, cfg.schedule_name, prefix=cfg.schedule_prefix)
    except OSError as e:
        log.warning('cal feed not written: %s', e)
        ok = False
    dav = dav or (Dav(cfg.dav_url, cfg.dav_user, cfg.dav_pass) if cfg.dav_url else None)
    if dav and cfg.schedule_name:
        try:
            put, deleted = dav_sync(db, dav, title=cfg.schedule_prefix or 'Schedule', prefix=cfg.schedule_prefix)
            if put or deleted:
                log.info('caldav: %d put, %d deleted', put, deleted)
        except (DavError, ElementTree.ParseError) as e:
            log.warning('caldav sync failed: %s', e)
            ok = False
    was_dirty = db.get_state('cal_dirty') == '1'
    if ok and was_dirty:
        log.info('calendar: retry succeeded')
    db.set_state('cal_dirty', '0' if ok else '1')
    return ok


def retry_if_needed(db, cfg):
    """Прошлое обновление не вышло — повторить. True — повторяли."""
    if db.get_state('cal_dirty') != '1':
        return False
    publish(db, cfg)
    return True


def backfill(db, cfg, vk, count=20):
    """Пустой календарь (первый запуск) — разложить последние расписания из ВК. Число сохранённых сообщений."""
    if not cfg.schedule_trigger or not cfg.schedule_name or db.cal_days():
        return 0
    items = vk.call('messages.search', q=cfg.schedule_trigger, count=count).get('items') or []
    n = 0
    for m in sorted(items, key=lambda x: x['date']):
        if schedule.is_schedule(m.get('text'), cfg.schedule_trigger):
            store(db, m['text'], m['date'], m['id'], cfg.schedule_name,
                  fallback=cfg.schedule_prefix or 'Событие')
            n += 1
    return n


LINK_TEXT = ('📅 Календарь смен, который обновляется сам: правки в расписании и отмены подтянутся без файлов.\n\n'
             'Айфон: открой ссылку и нажми «Подписаться»:\n{link}\n\n'
             'Если раньше добавлял(а) .ics-файлы — те события можно удалить, иначе будут дубли.')
