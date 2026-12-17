"""Тексты для Telegram (parse_mode=HTML): экранирование, заголовки, цитаты, нарезка длинных сообщений."""
import html
import re
import time

TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024
TOPIC_LIMIT = 128
CHAT_PEER_BASE = 2_000_000_000

MONTHS = ['янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек']


def esc(s):
    return html.escape(s or '', quote=False)


def esc_attr(s):
    return html.escape(s or '', quote=True)


def tg_len(s):
    """Длина так, как её считает Telegram (UTF-16): эмодзи — 2. С запасом, т.к. теги тоже считаем."""
    return len(s.encode('utf-16-le')) // 2


def peer_kind(peer_id):
    if peer_id > CHAT_PEER_BASE:
        return 'chat'
    return 'user' if peer_id > 0 else 'group'


def peer_link(peer_id):
    if peer_id > CHAT_PEER_BASE:
        return f'https://vk.com/im?sel=c{peer_id - CHAT_PEER_BASE}'
    return f'https://vk.com/im?sel={peer_id}'


def cut(s, n):
    """Фрагмент в одну строку, не длиннее n символов."""
    s = ' '.join((s or '').split())
    return s if len(s) <= n else s[:n - 1].rstrip() + '…'


def topic_name(title):
    return cut(title, TOPIC_LIMIT) or 'Без названия'


def header(name):
    return f'<b>{esc(name)}</b>'


def quote_line(fragment):
    return f'↪ <i>{esc(cut(fragment, 100))}</i>'


def fwd_line(count, first_name=None, first_text=None):
    line = f'📎 Пересланные сообщения ({count})'
    if first_text:
        who = f'{esc(first_name)}: ' if first_name else ''
        line += f'\n<i>{who}{esc(cut(first_text, 100))}</i>'
    return line


def when(ts, now=None):
    """«12:30», для другого дня — «3 окт 12:30»."""
    t, n = time.localtime(ts), time.localtime(now if now is not None else time.time())
    w = time.strftime('%H:%M', t)
    if (t.tm_year, t.tm_yday) != (n.tm_year, n.tm_yday):
        w = f'{t.tm_mday} {MONTHS[t.tm_mon - 1]} {w}'
    return w




def service_line(text):
    return f'ℹ️ <i>{esc(text)}</i>'


def compose(prefix_lines, body):
    """Готовый HTML: строки-заголовки (уже HTML) + экранированный текст."""
    head = '\n'.join(x for x in prefix_lines if x)
    body = esc(plain_mentions(body))
    return f'{head}\n{body}' if head and body else (head or body)


def _fit(text, budget):
    """Наибольшая длина префикса text, чей экранированный вид укладывается в budget."""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if tg_len(esc(text[:mid])) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return lo


def split_message(prefix_lines, body, limit=TEXT_LIMIT):
    """Нарезает на сообщения ≤ limit. Заголовки — только в первом. Режем по переводу строки или пробелу,
    теги и HTML-сущности никогда не разрываются (режем исходный текст, экранируем каждую часть)."""
    head = '\n'.join(x for x in prefix_lines if x)
    body = plain_mentions(body)
    budget = limit - (tg_len(head) + 1 if head else 0)
    parts = []
    while tg_len(esc(body)) > budget:
        n = _fit(body, budget)
        if n == 0:   # заголовок сам по себе почти на весь лимит — тогда он отдельным сообщением
            parts.append(None)
            budget = limit
            continue
        window = body[:n]
        lo = int(n * 0.7)
        br = window.rfind('\n', lo)
        if br <= 0:
            br = window.rfind(' ', lo)
        if br <= 0:
            br = n
        parts.append(body[:br])
        body = body[br:].lstrip('\n ') if br < n else body[br:]
        budget = limit
    parts.append(body)
    out = []
    for i, p in enumerate(parts):
        if i == 0:
            out.append(compose([head], p or ''))
        elif p:
            out.append(esc(p))
    return [x for x in out if x]


# --- rich messages (sendRichMessage, rich HTML) ---
# Текст вне тегов — абзацы <p>, перевод строки — <br>. Ссылки Telegram находит в тексте сам.

AVATAR_ALT = '👤'
QUOTE_LIMIT = 300
FWD_ITEM_LIMIT = 1000
FWD_TOTAL_LIMIT = 8000
COLLAGE_MAX = 10


# упоминание в тексте ВК: [id123|Анна], [club123|Сообщество] — ВК показывает только имя ссылкой
MENTION_RE = re.compile(r'\[(id|club|public|event)(\d+)\|([^\]\n]+)\]')


def plain_mentions(s):
    """[id123|Анна] → Анна (для обычного текста без ссылок)."""
    return MENTION_RE.sub(lambda m: m[3], s or '')


def rich_text(s):
    """Текст → rich HTML: экранирование, переводы строк, упоминания ВК — имя ссылкой на страницу."""
    out, pos = [], 0
    s = s or ''
    for m in MENTION_RE.finditer(s):
        out.append(esc(s[pos:m.start()]))
        vk_id = int(m[2]) if m[1] == 'id' else -int(m[2])
        out.append(f'<a href="{profile_link(vk_id)}">{esc(m[3])}</a>')
        pos = m.end()
    out.append(esc(s[pos:]))
    return ''.join(out).replace('\n', '<br>')


PHOTO_SRC = 'vk2tg-photo:'   # временный src фото: потом подставляем URL или tg://photo?id=…


def profile_link(vk_id):
    return f'https://vk.com/id{vk_id}' if vk_id > 0 else f'https://vk.com/club{-vk_id}'


def rich_avatar(emoji_id):
    return f'<tg-emoji emoji-id="{esc(str(emoji_id))}">{AVATAR_ALT}</tg-emoji> ' if emoji_id else ''


SELF_ANCHOR = 'from'


def rich_name(name, vk_id=None, anchor=False):
    """Имя ссылкой на страницу ВК; anchor — ссылкой на якорь в самом сообщении (у MAX нет веб-профилей):
    Telegram красит любую ссылку цветом ссылок, нажатие ничего не открывает."""
    if vk_id:
        return f'<a href="{profile_link(vk_id)}">{esc(name)}</a>'
    if anchor:
        return f'<a href="#{SELF_ANCHOR}">{esc(name)}</a>'
    return esc(name)


def rich_header(name, emoji_id=None, vk_id=None, anchor=False):
    """Шапка отправителя: аватарка + жирное имя ссылкой (цветом ссылок). Заголовки h1–h6 Telegram рисует
    засечным шрифтом, а эмодзи в них не растёт — поэтому обычный абзац (выбор пользователя 2026-10-03)."""
    target = f'<a name="{SELF_ANCHOR}"></a>' if anchor and not vk_id else ''
    return f'<p>{target}{rich_avatar(emoji_id)}<b>{rich_name(name, vk_id, anchor)}</b></p>'


def _clip(s, n):
    s = (s or '').strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + '…'


def rich_quote(text, name=None):
    cite = f'<cite>{esc(name)}</cite>' if name else ''
    return f'<blockquote>{rich_text(_clip(text, QUOTE_LIMIT))}{cite}</blockquote>'


def rich_fwd(items):
    """items: [(имя или None, текст)] — свёрнутая цитата со всеми пересланными сообщениями."""
    parts, total = [], 0
    for i, (name, text) in enumerate(items):
        body = rich_text(_clip(text, FWD_ITEM_LIMIT)) or '…'
        part = f'<b>{esc(name)}</b><br>{body}' if name else body
        if parts and total + len(part) > FWD_TOTAL_LIMIT:
            parts.append(f'<i>…и ещё {len(items) - i}</i>')
            break
        parts.append(part)
        total += len(part)
    return (f'<blockquote expandable>{"<br><br>".join(parts)}'
            f'<cite>📎 Пересланные сообщения ({len(items)})</cite></blockquote>')


def rich_photos(srcs):
    """Одно фото — блоком, несколько — коллажами по COLLAGE_MAX. srcs — URL или PHOTO_SRC+ключ."""
    imgs = [f'<img src="{esc_attr(s)}"/>' for s in srcs]
    if len(imgs) == 1:
        return imgs[0]
    return ''.join(f'<tg-collage>{"".join(imgs[i:i + COLLAGE_MAX])}</tg-collage>'
                   for i in range(0, len(imgs), COLLAGE_MAX))


def rich_paragraph(text):
    return f'<p>{rich_text(text)}</p>' if text else ''


def rich_document(key, caption=None):
    cap = f'<figcaption>{esc(caption)}</figcaption>' if caption else ''
    return f'<figure><tg-document src="tg://document?id={key}"></tg-document>{cap}</figure>'


def rich_audio(key):
    return f'<audio src="tg://audio?id={key}"></audio>'


POST_TEXT_LIMIT = 3000


def rich_post(author, emoji_id, author_id, text, photos_html, stubs, link, date, repost=None):
    """Запись со стены — цитатой: автор, текст, фото, вложения; подпись — ссылка на запись.
    repost — (имя, текст, фото_html) исходной записи, если это репост."""
    inner = [f'<p>{rich_avatar(emoji_id)}<b>{rich_name(author, author_id)}</b></p>']
    if text:
        inner.append(rich_paragraph(_clip(text, POST_TEXT_LIMIT)))
    inner.append(photos_html or '')
    if repost:
        r_name, r_id, r_text, r_photos = repost
        inner.append(f'<p>↪ <b>{rich_name(r_name, r_id)}</b></p>')
        if r_text:
            inner.append(rich_paragraph(_clip(r_text, POST_TEXT_LIMIT)))
        inner.append(r_photos or '')
    inner += [rich_paragraph(x) for x in stubs]
    label = f'Запись · {when(date)}' if date else 'Запись'
    cite = f'<cite><a href="{link}">{esc(label)}</a></cite>' if link else f'<cite>{esc(label)}</cite>'
    return f'<blockquote>{"".join(inner)}{cite}</blockquote>'


# --- служебные сообщения ВК (action) ---

def _verb(sex, male, female):
    return female if sex == 1 else male


def action_text(action, actor, member=None, me=False):
    """actor/member: dict(name=..., sex=..., acc=... (винительный падеж)). me — участник это я."""
    t = action.get('type', '')
    a = actor.get('name') or 'Кто-то'
    sx = actor.get('sex')
    m_acc = (member or {}).get('acc') or (member or {}).get('name') or 'участника'
    same = member is not None and member.get('id') == actor.get('id')
    if t == 'chat_create':
        return f'{a} {_verb(sx, "создал", "создала")} беседу «{action.get("text", "")}»'
    if t == 'chat_title_update':
        return f'{a} {_verb(sx, "переименовал", "переименовала")} беседу в «{action.get("text", "")}»'
    if t == 'chat_photo_update':
        return f'{a} {_verb(sx, "обновил", "обновила")} фото беседы'
    if t == 'chat_photo_remove':
        return f'{a} {_verb(sx, "удалил", "удалила")} фото беседы'
    if t == 'chat_invite_user':
        if same:
            return f'{a} {_verb(sx, "вернулся", "вернулась")} в беседу'
        return f'{a} {_verb(sx, "добавил", "добавила")} {"вас" if me else m_acc}'
    if t == 'chat_kick_user':
        if same:
            return f'{a} {_verb(sx, "вышел", "вышла")} из беседы'
        return f'{a} {_verb(sx, "исключил", "исключила")} {"вас" if me else m_acc}'
    if t == 'chat_invite_user_by_link':
        return f'{a} {_verb(sx, "присоединился", "присоединилась")} по ссылке'
    if t == 'chat_invite_user_by_message_request':
        return f'{a} {_verb(sx, "присоединился", "присоединилась")} по заявке'
    if t == 'chat_pin_message':
        return f'{a} {_verb(sx, "закрепил", "закрепила")} сообщение'
    if t == 'chat_unpin_message':
        return f'{a} {_verb(sx, "открепил", "открепила")} сообщение'
    if t == 'chat_screenshot':
        return f'{a} {_verb(sx, "сделал", "сделала")} скриншот беседы'
    if t in ('conversation_style_update', 'chat_style_update'):
        return f'{a} {_verb(sx, "сменил", "сменила")} оформление беседы'
    return f'{a}: {t or "служебное сообщение"}'


# --- вложения, которые не пересылаем файлом ---

def attachment_stub(att, peer_id):
    """Строка-заглушка для вложения, которое не переносим файлом (видео, музыка, опрос…)."""
    t = att.get('type', '')
    a = att.get(t) or {}
    if t == 'sticker':
        return '[стикер]'
    if t == 'link':
        title = cut(a.get('title'), 80)
        return f'[ссылка] {title + " — " if title else ""}{a.get("url", "")}'.rstrip()
    if t == 'video':
        title = cut(a.get('title'), 80)
        url = f'https://vk.com/video{a.get("owner_id")}_{a.get("id")}' if a.get('id') else peer_link(peer_id)
        return f'[видео] {title + " — " if title else ""}{url}'
    if t == 'audio':
        return f'[музыка] {cut(a.get("artist"), 40)} — {cut(a.get("title"), 60)}'
    if t == 'wall':
        oid = a.get('owner_id', a.get('from_id'))
        return f'[запись] https://vk.com/wall{oid}_{a.get("id")}' if a.get('id') else '[запись]'
    if t == 'wall_reply':
        return '[комментарий]'
    if t == 'poll':
        return f'[опрос] {cut(a.get("question"), 100)}'
    if t == 'gift':
        return '[подарок]'
    if t == 'graffiti':
        return '[граффити]'
    if t == 'market':
        return f'[товар] {cut(a.get("title"), 80)}'
    if t == 'call':
        return '[звонок]'
    if t == 'story':
        return '[история]'
    if t == 'article':
        return f'[статья] {a.get("url", "")}'.rstrip()
    names = {'doc': 'документ', 'photo': 'фото', 'audio_message': 'голосовое', 'audio_playlist': 'плейлист',
             'podcast': 'подкаст', 'money_transfer': 'перевод', 'money_request': 'запрос денег'}
    return f'[{names.get(t, t or "вложение")}]'
