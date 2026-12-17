"""Подключение отдельного пользователя через его собственного бота (копия моста vk2tg@<имя>, только ВК).

`vk2tg add <имя>` кладёт в env-файл копии токен бота, код привязки (PAIR_CODE) и ONBOARD=bot. Пока чего-то
не хватает, служба вместо моста ведёт подключение в личке с ботом, по шагам:

  1. pair  — пользователь открывает ссылку t.me/<бот>?start=<код>, его Telegram id становится OWNER_TG_ID;
  2. vk    — вход в ВК по ссылке, пользователь присылает адрес страницы с токеном (сообщение сразу удаляется);
  3. name  — (только если задан SCHEDULE_TRIGGER) имя в расписании для календаря смен или «-»;
  4. group — группа с темами, бот администратор с правом «Управление темами», /start в группе.

Каждый шаг сразу пишется в env-файл: после перезапуска подключение продолжается с того же места.
Токен ВК проходит только через бота и сервер — мимо администратора сервера.
"""
import hmac
import logging
import re
import time

from . import config
from .tg_client import TgError, TgNetError
from .vk_client import VK, TokenInvalid, VkError, VkNetError, browser_auth_urls, extract_vk_token

log = logging.getLogger('onboard')

NAME_RE = re.compile(r'[А-ЯЁа-яёA-Za-z][А-ЯЁа-яёA-Za-z -]{0,29}')
SKIP_WORDS = ('-', 'нет', 'не надо', 'не нужно', 'пропустить')

VK_HELP = ('Шаг 1 из {total} — ВКонтакте.\n\n'
           'Открой ссылку в браузере (не в приложении ВК), войди как обычно и нажми «Разрешить». '
           'Откроется пустая страница с предупреждением «не копируйте данные из адресной строки» — '
           'скопируй адрес этой страницы целиком и пришли сюда. Сообщение я сразу удалю.\n\n'
           '{link}\n\n'
           'Если ВК пишет «Сервис заблокирован» или ошибку — запасная ссылка:\n{spare}\n\n'
           'Адрес даёт доступ к твоим сообщениям ВК — никому, кроме этого бота, его не пересылай.')
NAME_HELP = ('Шаг 2 из 3 — расписание.\n\n'
             'Когда в беседу приходит расписание, я могу отвечать на него календарём (.ics) с твоими сменами. '
             'Как тебя пишут в расписании? Например: Анна. Не нужно — пришли «-».')
GROUP_HELP = ('Шаг {step} из {total} — группа для сообщений.\n\n'
              '1. Создай в Telegram группу (название любое, например «ВК»).\n'
              '2. В настройках группы включи «Темы».\n'
              '3. Добавь меня (@{bot}) в группу администратором с правом «Управление темами».\n'
              '4. Напиши в группе /start\n\n'
              'Каждый диалог ВК будет отдельной темой, отвечать — прямо в теме.')
STRANGER = 'Это личный бот. Если тебе его настроили — открой ссылку, которую прислали.'


def _has_schedule(env):
    return bool((env.get('SCHEDULE_TRIGGER') or '').strip())


def step(env):
    """Какой шаг подключения следующий; None — всё есть, можно запускать мост."""
    if not env.get('OWNER_TG_ID'):
        return 'pair'
    if not env.get('VK_TOKEN'):
        return 'vk'
    if _has_schedule(env) and not env.get('SCHEDULE_NAME'):
        return 'name'
    if not env.get('TG_CHAT_ID'):
        return 'group'
    return None


def needed(env):
    return (env.get('ONBOARD') or '').strip() == 'bot' and step(env) is not None


def check_vk(token, vk_factory=VK):
    """(имя, None) — токен рабочий; (None, текст ошибки) — нет."""
    vk = vk_factory(token)
    try:
        name = vk.me()['name']
        vk.call('messages.getConversations', count=1)
        return name, None
    except TokenInvalid:
        return None, 'ВК не принял этот адрес. Открой ссылку ещё раз и пришли новый адрес.'
    except (VkError, VkNetError) as e:
        code = getattr(e, 'code', None)
        if code == 15 or code == 7:
            return None, 'Нет доступа к сообщениям — при входе нужно разрешить доступ к сообщениям.'
        return None, f'ВК ответил ошибкой ({e}). Подожди минуту и пришли адрес ещё раз.'


def vk_help(total=2):
    urls = browser_auth_urls()
    return VK_HELP.format(total=total, link=urls[0], spare=urls[1])


class Onboard:
    def __init__(self, env, tg, path=None, save=config.write_env_file, vk_factory=VK):
        self.env, self.tg, self.path, self._save, self.vk_factory = dict(env), tg, path, save, vk_factory

    # --- общее ---
    @property
    def owner(self):
        v = self.env.get('OWNER_TG_ID')
        return int(v) if v else None

    def save(self, **kw):
        self.env.update({k: str(v) for k, v in kw.items()})
        self._save(self.env, self.path)

    def say(self, chat_id, text):
        try:
            self.tg.send_message(chat_id, text, html=False, preview=False)
        except (TgError, TgNetError) as e:
            log.warning('send to %s failed: %s', chat_id, e)

    def prompt(self):
        """Подсказка текущего шага владельцу в личку."""
        s = step(self.env)
        total = 3 if _has_schedule(self.env) else 2
        if s == 'vk':
            self.say(self.owner, vk_help(total))
        elif s == 'name':
            self.say(self.owner, NAME_HELP)
        elif s == 'group':
            self.say(self.owner, GROUP_HELP.format(step=total, total=total, bot=self.tg.get_me().get('username', '')))

    # --- разбор апдейтов ---
    def handle(self, u):
        """Обработать апдейт; True — подключение закончено."""
        m = u.get('message') or {}
        chat, frm = m.get('chat') or {}, m.get('from') or {}
        if not chat or frm.get('is_bot'):
            return False
        if chat.get('type') == 'private':
            self._private(m, chat['id'], frm.get('id'), (m.get('text') or '').strip())
        elif chat.get('type') in ('group', 'supergroup'):
            self._group(m, chat)
        return step(self.env) is None

    def _private(self, m, chat_id, uid, text):
        s = step(self.env)
        if s == 'pair':
            code = text[len('/start'):].strip() if text.startswith('/start') else ''
            want = self.env.get('PAIR_CODE') or ''
            if want and code and hmac.compare_digest(code, want):
                self.env.pop('PAIR_CODE', None)
                self.save(OWNER_TG_ID=uid)
                log.info('paired with owner')
                steps = 'три шага' if _has_schedule(self.env) else 'два шага'
                self.say(uid, f'Привет! Я буду пересылать сюда твои сообщения из ВКонтакте, '
                              f'а твои ответы — обратно в ВК. Подключение — {steps}.')
                self.prompt()
            else:
                self.say(chat_id, STRANGER)
            return
        if uid != self.owner:
            self.say(chat_id, STRANGER)
            return
        if text.startswith('/start') or not text:
            self.prompt()
        elif s == 'vk':
            self._vk(m, text)
        elif s == 'name':
            self._name(text)
        else:
            self.prompt()

    def _vk(self, m, text):
        if 'access_token=' not in text and not re.fullmatch(r'vk1\.[\w.-]{20,}', text):
            self.say(self.owner, 'Это не похоже на адрес со страницы после «Разрешить». ' + 'Пришли /start — повторю инструкцию.')
            return
        delete_message(self.tg, self.owner, m.get('message_id'))
        token = extract_vk_token(text)
        name, err = check_vk(token, self.vk_factory)
        if err:
            self.say(self.owner, err)
            return
        self.save(VK_TOKEN=token)
        log.info('vk token saved')
        self.say(self.owner, f'✅ ВКонтакте: {name}')
        self.prompt()

    def _name(self, text):
        low = text.lower().strip(' .!')
        if low in SKIP_WORDS:
            self.save(SCHEDULE_NAME='-')
            self.say(self.owner, 'Хорошо, без календаря.')
        elif NAME_RE.fullmatch(text):
            self.save(SCHEDULE_NAME=text.strip())
            self.say(self.owner, f'✅ Календарь по сменам «{text.strip()}»')
        else:
            self.say(self.owner, 'Пришли просто имя, как в расписании (например: Анна), или «-».')
            return
        self.prompt()

    def _group(self, m, chat):
        if step(self.env) != 'group' or (m.get('from') or {}).get('id') != self.owner:
            if m.get('sender_chat') and step(self.env) == 'group':
                self.say(self.owner, 'Сообщение в группе отправлено анонимно — отключи анонимность '
                                     'администратора и напиши /start ещё раз.')
            return
        title = chat.get('title') or ''
        if chat.get('type') == 'group':
            self.say(self.owner, f'«{title}» пока обычная группа — включи в её настройках «Темы» '
                                 'и снова напиши в группе /start.')
            return
        problems = []
        try:
            full = self.tg.get_chat(chat['id'])
            if not full.get('is_forum'):
                problems.append('в настройках группы не включены «Темы»')
            me = self.tg.get_me()
            mem = self.tg.get_chat_member(chat['id'], me['id'])
            if mem.get('status') != 'administrator':
                problems.append('я не администратор')
            elif not mem.get('can_manage_topics'):
                problems.append('у меня нет права «Управление темами»')
        except (TgError, TgNetError) as e:
            problems.append(f'не получилось проверить группу ({e})')
        if problems:
            self.say(self.owner, f'Группа «{title}»: ' + '; '.join(problems) +
                     '. Исправь и снова напиши в группе /start.')
            return
        self.save(TG_CHAT_ID=chat['id'])
        log.info('group set')
        self.say(self.owner, f'✅ Готово! Сообщения из ВК будут приходить в «{title}», каждый диалог — своей темой. '
                             'Отвечать — прямо в теме. Если когда нибудь мост напишет, что токен ВК отозван, — '
                             'пришли мне сюда новый адрес по той же ссылке: ' + browser_auth_urls()[0])

    # --- цикл ---
    def run(self, stop=None):
        """Ждать апдейты, пока подключение не закончится. Возвращает env с готовыми настройками."""
        log.info('onboarding: step %s', step(self.env))
        offset = None
        while step(self.env) is not None:
            if stop is not None and stop.is_set():
                return None
            try:
                updates = self.tg.get_updates(offset, timeout=50, allowed=('message',))
            except TgNetError as e:
                log.warning('getUpdates: %s', e)
                if stop is not None:
                    stop.wait(10)
                else:
                    time.sleep(10)   # без паузы при обрыве связи с Telegram — горячий цикл и журнал забит
                continue
            for u in updates:
                offset = u['update_id'] + 1
                try:
                    if self.handle(u):
                        break
                except Exception:
                    log.exception('onboarding update failed')
        if offset is not None:
            self.tg.get_updates(offset, timeout=0, allowed=('message',))   # подтвердить: мост их не получит
        log.info('onboarding finished')
        return self.env


def delete_message(tg, chat_id, message_id):
    if not message_id:
        return
    try:
        tg.call('deleteMessage', {'chat_id': chat_id, 'message_id': message_id})
    except (TgError, TgNetError) as e:
        log.warning('delete token message failed: %s', e)


def replace_token(cfg, tg, msg, save=config.write_env_file, read=config.read_env_file, vk_factory=VK, hint=''):
    """Новый токен ВК из лички с ботом (отдельная копия). True — сохранён, нужен перезапуск.
    hint — что добавить к ответу на обычное сообщение (ссылка на календарь)."""
    text = (msg.get('text') or '').strip()
    owner = cfg.owner_tg_id
    if 'access_token=' not in text:
        tg.send_message(owner, 'Мост работает. Если ВК отозвал токен — пришли сюда адрес страницы после входа '
                               'по ссылке:\n' + browser_auth_urls()[0] + (f'\n\n{hint}' if hint else ''),
                        html=False, preview=False)
        return False
    delete_message(tg, owner, msg.get('message_id'))
    token = extract_vk_token(text)
    name, err = check_vk(token, vk_factory)
    if err:
        tg.send_message(owner, err, html=False)
        return False
    env = read()
    env['VK_TOKEN'] = token
    save(env)
    log.info('vk token replaced from private chat')
    tg.send_message(owner, f'✅ ВКонтакте: {name}. Токен заменён, перезапускаюсь.', html=False)
    return True
