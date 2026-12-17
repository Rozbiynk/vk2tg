"""Подключение отдельной копии через бота: шаги, привязка, токен ВК, группа."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, onboard  # noqa: E402
from app.vk_client import TokenInvalid  # noqa: E402

OWNER, STRANGER, BOT = 7, 8, 99
GROUP = -1005555


class TG:
    def __init__(self, forum=True, status='administrator', topics=True):
        self.out, self.deleted = [], []
        self.forum, self.status, self.topics = forum, status, topics

    def send_message(self, chat_id, text, thread_id=None, reply_to=None, silent=False, preview=True, html=True):
        self.out.append((chat_id, text))

    def call(self, method, params=None):
        if method == 'deleteMessage':
            self.deleted.append(params['message_id'])

    def get_me(self):
        return {'id': BOT, 'username': 'vk_alice_bot'}

    def get_chat(self, chat_id):
        return {'id': chat_id, 'is_forum': self.forum}

    def get_chat_member(self, chat_id, user_id):
        return {'status': self.status, 'can_manage_topics': self.topics}


class VK:
    good = 'vk1.a.GOOD'

    def __init__(self, token):
        self.token = token

    def me(self):
        if self.token != self.good:
            raise TokenInvalid(5, 'invalid')
        return {'name': 'Анна Иванова'}

    def call(self, method, **kw):
        return {}


def msg(text, uid=OWNER, chat=None, mid=1, ctype='private'):
    chat = chat or uid
    return {'update_id': mid, 'message': {'message_id': mid, 'text': text, 'from': {'id': uid},
                                           'chat': {'id': chat, 'type': ctype, 'title': 'ВК'}}}


def make(env=None, tg=None):
    saved = []
    env = env or {'TG_TOKEN': '1:' + 'a' * 35, 'ONBOARD': 'bot', 'PAIR_CODE': 'CODE123', 'DB_PATH': '/x/vk2tg.db'}
    ob = onboard.Onboard(env, tg or TG(), save=lambda e, p: saved.append(dict(e)), vk_factory=VK)
    return ob, saved


def test_steps_and_needed():
    assert onboard.step({}) == 'pair'
    assert onboard.step({'OWNER_TG_ID': '1'}) == 'vk'
    # без SCHEDULE_TRIGGER шаг с именем в расписании пропускается (2 шага: vk -> group)
    assert onboard.step({'OWNER_TG_ID': '1', 'VK_TOKEN': 'x'}) == 'group'
    # с SCHEDULE_TRIGGER — 3 шага: vk -> name -> group
    assert onboard.step({'OWNER_TG_ID': '1', 'VK_TOKEN': 'x', 'SCHEDULE_TRIGGER': 'Расписание'}) == 'name'
    assert onboard.step({'OWNER_TG_ID': '1', 'VK_TOKEN': 'x', 'SCHEDULE_TRIGGER': 'Расписание',
                         'SCHEDULE_NAME': '-'}) == 'group'
    full = {'OWNER_TG_ID': '1', 'VK_TOKEN': 'x', 'TG_CHAT_ID': '-100', 'ONBOARD': 'bot'}
    assert onboard.step(full) is None and not onboard.needed(full)
    assert not onboard.needed({'TG_TOKEN': 't'})   # основной мост без ONBOARD — никогда не подключение
    assert onboard.needed({'TG_TOKEN': 't', 'ONBOARD': 'bot'})


def test_pair_only_with_code():
    ob, saved = make()
    ob.handle(msg('/start', uid=STRANGER))
    ob.handle(msg('/start WRONG', uid=STRANGER))
    assert not saved and all(t == onboard.STRANGER for _, t in ob.tg.out)
    ob.handle(msg('/start CODE123'))
    assert saved[-1]['OWNER_TG_ID'] == str(OWNER) and 'PAIR_CODE' not in saved[-1]
    assert onboard.step(ob.env) == 'vk'
    ob.tg.out.clear()
    ob.handle(msg('/start CODE123', uid=STRANGER))   # код одноразовый: второй человек не перехватит бота
    assert ob.env['OWNER_TG_ID'] == str(OWNER) and ob.tg.out == [(STRANGER, onboard.STRANGER)]


def test_full_flow_two_steps_without_schedule():
    ob, saved = make()
    ob.handle(msg('/start CODE123'))
    assert any('Шаг 1 из 2' in t for _, t in ob.tg.out)
    ob.handle(msg('привет', mid=2))
    assert onboard.step(ob.env) == 'vk'
    ob.handle(msg('https://oauth.vk.com/blank.html#access_token=vk1.a.BAD&expires_in=0', mid=3))
    assert 'VK_TOKEN' not in ob.env and 3 in ob.tg.deleted
    ob.handle(msg('https://oauth.vk.com/blank.html#access_token=vk1.a.GOOD&expires_in=0&user_id=5', mid=4))
    assert ob.env['VK_TOKEN'] == 'vk1.a.GOOD' and 4 in ob.tg.deleted
    assert all('vk1.a.GOOD' not in t for _, t in ob.tg.out)   # токен в ответах не повторяется
    assert onboard.step(ob.env) == 'group'
    assert not ob.handle(msg('/start', uid=STRANGER, chat=GROUP, ctype='supergroup', mid=6))   # чужой в группе
    assert ob.handle(msg('/start', chat=GROUP, ctype='supergroup', mid=7))
    assert saved[-1]['TG_CHAT_ID'] == str(GROUP)
    cfg = config.load(ob.env)
    assert cfg.self_service and cfg.schedule_name == '' and cfg.db_path == '/x/vk2tg.db'
    assert cfg.tg_chat_id == GROUP and cfg.owner_tg_id == OWNER and cfg.max_phone is None


def test_full_flow_three_steps_with_schedule():
    env = {'TG_TOKEN': '1:' + 'a' * 35, 'ONBOARD': 'bot', 'PAIR_CODE': 'CODE123', 'DB_PATH': '/x/vk2tg.db',
           'SCHEDULE_TRIGGER': 'Расписание смен'}
    ob, saved = make(env)
    ob.handle(msg('/start CODE123'))
    assert any('Шаг 1 из 3' in t for _, t in ob.tg.out)
    ob.handle(msg('https://oauth.vk.com/blank.html#access_token=vk1.a.GOOD&expires_in=0&user_id=5', mid=4))
    assert onboard.step(ob.env) == 'name'
    ob.handle(msg('Анна', mid=5))
    assert ob.env['SCHEDULE_NAME'] == 'Анна'
    assert ob.handle(msg('/start', chat=GROUP, ctype='supergroup', mid=7))
    cfg = config.load(ob.env)
    assert cfg.self_service and cfg.schedule_name == 'Анна'


def test_skip_schedule_and_rasp_off():
    ob, _ = make({'TG_TOKEN': '1:' + 'a' * 35, 'ONBOARD': 'bot', 'OWNER_TG_ID': str(OWNER), 'VK_TOKEN': 'x',
                  'SCHEDULE_TRIGGER': 'Расписание смен', 'RASP_DIR': '-'})
    ob.handle(msg('-'))
    assert ob.env['SCHEDULE_NAME'] == '-'
    ob.env['TG_CHAT_ID'] = str(GROUP)
    cfg = config.load(ob.env)
    assert cfg.schedule_name == '' and cfg.rasp_dir == ''


def test_group_problems_reported():
    tg = TG(forum=False, topics=False)
    ob, saved = make({'TG_TOKEN': 't', 'ONBOARD': 'bot', 'OWNER_TG_ID': str(OWNER), 'VK_TOKEN': 'x'}, tg)
    assert not ob.handle(msg('/start', chat=GROUP, ctype='supergroup'))
    assert 'TG_CHAT_ID' not in ob.env
    assert 'Темы' in tg.out[-1][1] and 'Управление темами' in tg.out[-1][1]
    assert not ob.handle(msg('/start', chat=-5, ctype='group'))
    assert 'обычная группа' in tg.out[-1][1]


def test_replace_token_from_private():
    tg = TG()
    cfg = config.load({'TG_TOKEN': '1:' + 'a' * 35, 'VK_TOKEN': 'old', 'TG_CHAT_ID': str(GROUP),
                       'OWNER_TG_ID': str(OWNER), 'ONBOARD': 'bot'})
    store = {'VK_TOKEN': 'old', 'X': '1'}
    kw = dict(save=lambda e: store.update(e), read=lambda: dict(store), vk_factory=VK)
    assert not onboard.replace_token(cfg, tg, msg('/start')['message'], **kw)
    assert 'oauth.vk.com' in tg.out[-1][1]
    assert not onboard.replace_token(cfg, tg, msg('x#access_token=vk1.a.BAD&')['message'], **kw)
    assert store['VK_TOKEN'] == 'old'
    assert onboard.replace_token(cfg, tg, msg('x#access_token=vk1.a.GOOD&', mid=9)['message'], **kw)
    assert store == {'VK_TOKEN': 'vk1.a.GOOD', 'X': '1'} and 9 in tg.deleted
