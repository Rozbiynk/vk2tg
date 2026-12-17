"""Конфиг, маскирование токенов, клиенты (на поддельном HTTP), супервизор."""
import io
import logging
import threading

import pytest
import requests

from app import config
from app.config import ConfigError, RedactingFormatter
from app.health import Alerts, Health
from app.main import TOKEN_ALERT, Worker, backoff, extract_vk_token, supervise
from app.tg_client import TG, TgError, TgNetError, ThreadNotFound
from app.vk_client import VK, CaptchaNeeded, TokenInvalid, VkError

TG_TOKEN = '123456:' + 'A' * 35
ENV = {'VK_TOKEN': 'vk1.a.secret', 'TG_TOKEN': TG_TOKEN, 'TG_CHAT_ID': '-1001234', 'OWNER_TG_ID': '42'}


# --- config ---

def test_config_defaults_and_bools():
    c = config.load({**ENV, 'MIRROR_OWN': 'false'})
    assert (c.tg_chat_id, c.owner_tg_id, c.mirror_own, c.mark_read_on_reply) == (-1001234, 42, False, True)
    assert c.db_path == '/opt/vk2tg/data/vk2tg.db'
    assert (c.tg_proxy, c.schedule_trigger, c.schedule_name, c.rasp_dir, c.cal_dir) == ('', '', '', '', '')


def test_config_proxy_and_redaction():
    c = config.load({**ENV, 'TG_PROXY': 'socks5h://user:supersecret@127.0.0.1:1080'})
    assert c.tg_proxy == 'socks5h://user:supersecret@127.0.0.1:1080'
    assert 'supersecret' in c.secrets()
    tg = TG(TG_TOKEN, proxy=c.tg_proxy)
    assert tg.http.proxies == {'http': c.tg_proxy, 'https': c.tg_proxy}
    with pytest.raises(ConfigError, match='TG_PROXY'):
        config.load({**ENV, 'TG_PROXY': 'ftp://127.0.0.1:21'})
    fmt = RedactingFormatter('%(message)s', c.secrets())
    rec = logging.LogRecord('t', logging.INFO, '', 0, 'proxy socks5h://user:supersecret@127.0.0.1:1080', (), None)
    out = fmt.format(rec)
    assert 'supersecret' not in out and 'socks5h://user:***@127.0.0.1:1080' in out


def test_config_load_overlays_env_overrides(tmp_path, monkeypatch):
    env_file = tmp_path / 'vk2tg.env'
    config.write_env_file({**ENV, 'TG_PROXY': 'http://127.0.0.1:8080'}, env_file)
    monkeypatch.setattr(config, 'ENV_FILE', str(env_file))
    for k in ('VK_TOKEN', 'TG_TOKEN', 'TG_CHAT_ID', 'OWNER_TG_ID', 'TG_PROXY', 'DB_PATH', 'MAX_DIR', 'LOG_LEVEL'):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv('DB_PATH', '/data/vk2tg.db')
    monkeypatch.setenv('MAX_DIR', '/data/max')
    c = config.load()
    assert c.db_path == '/data/vk2tg.db' and c.max_dir == '/data/max' and c.tg_proxy == 'http://127.0.0.1:8080'


@pytest.mark.parametrize('patch,err', [
    ({'VK_TOKEN': ''}, 'VK_TOKEN'),
    ({'TG_TOKEN': 'nope'}, 'TG_TOKEN'),
    ({'TG_CHAT_ID': '-55'}, '-100'),
    ({'OWNER_TG_ID': ''}, 'OWNER_TG_ID'),
    ({'MIRROR_OWN': 'maybe'}, 'MIRROR_OWN'),
])
def test_config_validation(patch, err):
    with pytest.raises(ConfigError, match=err):
        config.load({**ENV, **patch})


def test_env_file_roundtrip(tmp_path):
    p = tmp_path / 'vk2tg.env'
    config.write_env_file({**ENV, 'MIRROR_OWN': 'true'}, p)
    assert oct(p.stat().st_mode & 0o777) == '0o600'
    assert config.read_env_file(p) == {**ENV, 'MIRROR_OWN': 'true'}


def test_redaction_masks_tokens_in_messages_and_tracebacks():
    stream = io.StringIO()
    h = logging.StreamHandler(stream)
    h.setFormatter(RedactingFormatter('%(message)s', ['vk1.a.secret-token-value', TG_TOKEN]))
    lg = logging.getLogger('redact-test')
    lg.addHandler(h)
    lg.propagate = False
    try:
        raise ValueError(f'https://api.telegram.org/bot{TG_TOKEN}/getUpdates failed')
    except ValueError:
        lg.exception('token vk1.a.secret-token-value access_token=abc123&v=5')
    out = stream.getvalue()
    assert TG_TOKEN not in out and 'secret-token-value' not in out and 'abc123' not in out
    assert 'bot***' in out or '1234…***' in out


def test_extract_vk_token():
    url = 'https://oauth.vk.com/blank.html#access_token=vk1.a.XYZ&expires_in=0&user_id=1'
    assert extract_vk_token(url) == 'vk1.a.XYZ'
    assert extract_vk_token('  vk1.a.XYZ ') == 'vk1.a.XYZ'


# --- Telegram client на поддельной сессии ---

class Resp:
    def __init__(self, j=None, status=200):
        self._j, self.status_code = j, status

    def json(self):
        if self._j is None:
            raise ValueError('not json')
        return self._j


class Sess:
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def post(self, url, **kw):
        self.urls.append(url)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def test_tg_429_waits_and_retries():
    slept = []
    s = Sess([Resp({'ok': False, 'error_code': 429, 'parameters': {'retry_after': 3}}), Resp({'ok': True, 'result': 1})])
    assert TG(TG_TOKEN, s, sleep=slept.append).call('sendMessage') == 1
    assert slept == [3.5]


def test_tg_network_retries_then_fails_without_token_in_text():
    s = Sess([requests.ConnectionError(f'https://api.telegram.org/bot{TG_TOKEN}/x')] * 4)
    with pytest.raises(TgNetError) as e:
        TG(TG_TOKEN, s, sleep=lambda x: None).call('getUpdates')
    assert TG_TOKEN not in str(e.value) and len(s.urls) == 4


def test_tg_thread_not_found_and_errors():
    s = Sess([Resp({'ok': False, 'error_code': 400, 'description': 'Bad Request: message thread not found'}),
              Resp({'ok': False, 'error_code': 403, 'description': 'Forbidden: bot was kicked'}),
              Resp(None, 502), Resp({'ok': True, 'result': 'x'})])
    tg = TG(TG_TOKEN, s, sleep=lambda x: None)
    with pytest.raises(ThreadNotFound):
        tg.call('sendMessage')
    with pytest.raises(TgError) as e:
        tg.call('sendMessage')
    assert e.value.code == 403
    assert tg.call('sendMessage') == 'x'          # 502 — повтор


# --- VK client на поддельном vk_api ---

class FakeApi:
    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    def method(self, method, values):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return {'ok': method}


def api_error(code, **extra):
    from vk_api.exceptions import ApiError
    return ApiError(None, 'm', {}, False, {'error_code': code, 'error_msg': f'err {code}', **extra})


def test_vk_error_mapping():
    sleeps = []
    api = FakeApi([api_error(6), api_error(6)])
    assert VK('t', api=api, sleep=sleeps.append).call('users.get') == {'ok': 'users.get'}
    assert sleeps == [1, 1]
    with pytest.raises(TokenInvalid):
        VK('t', api=FakeApi([api_error(5)])).call('users.get')
    with pytest.raises(CaptchaNeeded) as c:
        VK('t', api=FakeApi([api_error(14, captcha_sid='s', captcha_img='https://img')])).call('messages.send')
    assert (c.value.sid, c.value.img) == ('s', 'https://img')
    with pytest.raises(VkError) as e:
        VK('t', api=FakeApi([api_error(901)])).call('messages.send')
    assert e.value.code == 901


def test_vk_network_retry():
    api = FakeApi([requests.ConnectionError('x'), requests.ReadTimeout('y')])
    assert VK('t', api=api, sleep=lambda s: None).call('users.get') == {'ok': 'users.get'}
    assert api.calls == 3


# --- супервизор ---

def test_backoff_sequence():
    assert [backoff(i) for i in range(8)] == [5, 10, 20, 40, 80, 160, 300, 300]


class ListTG:
    def __init__(self):
        self.texts = []

    def send_message(self, chat_id, text, **kw):
        self.texts.append(text)


class Ctx:
    def __init__(self):
        self.health = Health()
        self.tg = ListTG()
        self.alerts = Alerts(self.tg, -100)


def test_supervisor_restarts_crashed_worker_with_backoff():
    ctx, stop = Ctx(), threading.Event()
    runs = []
    clock = {'t': 1000.0}

    def flaky(ctx_, stop_):
        runs.append(clock['t'])
        if len(runs) < 3:
            raise RuntimeError('boom')
        stop_.set()

    w = Worker('tg', 'Приём из Telegram', flaky)
    orig_wait = stop.wait

    def fake_wait(timeout):
        clock['t'] += 1
        w.thread.join(1)
        return orig_wait(0)
    stop.wait = fake_wait
    supervise([w], ctx, stop, clock=lambda: clock['t'])
    assert len(runs) == 3
    assert runs[1] - runs[0] >= 5 and runs[2] - runs[1] >= 10
    assert any('перезапуск через 5 с' in t for t in ctx.tg.texts)


def test_supervisor_quiet_on_short_network_outage():
    ctx = Ctx()
    clock = {'t': 1000.0}

    def go(fails):
        stop, runs = threading.Event(), []

        def net(ctx_, stop_):
            runs.append(clock['t'])
            if len(runs) <= fails:
                raise TgNetError('getUpdates: ReadTimeout')
            stop_.set()

        w = Worker('tg', 'Приём из Telegram', net)
        orig_wait = stop.wait

        def fake_wait(timeout):
            clock['t'] += 1
            w.thread.join(1)
            return orig_wait(0)
        stop.wait = fake_wait
        supervise([w], ctx, stop, clock=lambda: clock['t'])

    go(1)                     # один короткий обрыв сети — без оповещения
    assert ctx.tg.texts == []
    go(9)                     # обрыв дольше 5 минут — оповещение
    assert len(ctx.tg.texts) == 1 and 'TgNetError' in ctx.tg.texts[0]


def test_supervisor_stops_vk_on_invalid_token():
    ctx, stop = Ctx(), threading.Event()

    def bad_token(ctx_, stop_):
        raise TokenInvalid(5, 'User authorization failed')

    w = Worker('vk', 'Приём из ВК', bad_token)
    ticks = {'n': 0}
    orig_wait = stop.wait

    def fake_wait(timeout):
        ticks['n'] += 1
        w.thread.join(1)
        if ticks['n'] > 5:
            stop.set()
        return orig_wait(0)
    stop.wait = fake_wait
    supervise([w], ctx, stop)
    assert w.dead and ctx.health.vk_state == 'token'
    assert ctx.tg.texts == [TOKEN_ALERT]          # один раз, без перезапусков


def test_alerts_rate_limited():
    tg, t = ListTG(), {'now': 0}
    a = Alerts(tg, -100, clock=lambda: t['now'])
    assert a.send('x') and not a.send('x')
    t['now'] = 601
    assert a.send('x')
    assert tg.texts == ['x', 'x']


# --- вход логином и паролем ---

class LoginSess:
    def __init__(self, answers):
        self.answers, self.posts = list(answers), []

    def post(self, url, data=None, **kw):
        self.posts.append((url, dict(data or {})))
        return Resp(self.answers.pop(0) if 'oauth' in url else {'response': 1})


def test_password_login_flows():
    from app.vk_client import LoginNeeds, password_login
    s = LoginSess([{'access_token': 'vk1.a.T', 'expires_in': 0, 'user_id': 1}])
    assert password_login('a', 'b', http=s)['access_token'] == 'vk1.a.T'
    assert s.posts[0][1]['client_id'] == '2274003' and s.posts[0][1]['2fa_supported'] == 1
    cases = [
        ({'error': 'need_validation', 'validation_type': '2fa_sms', 'validation_sid': 'x', 'phone_mask': '+7***12'}, '2fa'),
        ({'error': 'need_validation', 'validation_type': '2fa_app', 'validation_sid': 'x'}, '2fa'),
        ({'error': 'need_captcha', 'captcha_sid': 's', 'captcha_img': 'https://img'}, 'captcha'),
        ({'error': 'invalid_client', 'error_type': 'username_or_password_is_incorrect'}, 'wrong'),
        ({'error': 'need_validation', 'redirect_uri': 'https://vk.ru/check'}, 'check'),
    ]
    for answer, kind in cases:
        s = LoginSess([answer])
        with pytest.raises(LoginNeeds) as e:
            password_login('a', 'b', http=s)
        assert e.value.kind == kind
    s = LoginSess([cases[0][0]])
    with pytest.raises(LoginNeeds):
        password_login('a', 'b', http=s)
    assert any('validatePhone' in u for u, _ in s.posts)      # SMS запрошена


def test_browser_auth_urls():
    from app.vk_client import browser_auth_urls
    urls = browser_auth_urls(('2685278',))
    assert urls[0].startswith('https://oauth.vk.com/authorize?client_id=2685278&')
    assert 'scope=messages,offline' in urls[0] and 'response_type=token' in urls[0]
