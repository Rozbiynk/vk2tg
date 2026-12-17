"""Реакции: соответствие ВК / MAX ⇄ Telegram.

ВК отдаёт реакции только номерами (картинки — messages.getReactionsAssets); таблица составлена по картинкам
2026-10-05. Бот в Telegram ставит только стандартные реакции из TG_ALLOWED — остальное сводим к похожим.
"""

# id реакции ВК → эмодзи (как он выглядит в ВК)
VK_EMOJI = {
    1: '❤', 2: '🔥', 3: '😂', 4: '👍', 5: '💩', 6: '❓', 7: '😭', 8: '😡',
    9: '👎', 10: '👌', 11: '😁', 12: '🤔', 13: '🙏', 14: '😘', 15: '😍', 16: '🎉',
    17: '🤡', 18: '🤝', 19: '😮', 20: '😐', 21: '🗿', 22: '🙄', 23: '💔', 24: '😎',
    26: '👏', 27: '😢', 28: '✅', 29: '🏆', 30: '😱', 31: '🤬', 32: '👀', 34: '🌚',
    35: '💯', 36: '💅', 37: '🤯', 38: '😴', 39: '😈', 40: '🫡', 42: '🤮', 64: '⚡',
}

# стандартные реакции, которые Bot API разрешает ставить
TG_ALLOWED = set(
    '👍 👎 ❤ 🔥 🥰 👏 😁 🤔 🤯 😱 🤬 😢 🎉 🤩 🤮 💩 🙏 👌 🕊 🤡 🥱 🥴 😍 🐳 ❤‍🔥 🌚 🌭 💯 🤣 ⚡ 🍌 🏆 💔 🤨 😐 '
    '🍓 🍾 💋 🖕 😈 😴 😭 🤓 👻 👨‍💻 👀 🎃 🙈 😇 😨 🤝 ✍ 🤗 🫡 🎅 🎄 ☃ 💅 🤪 🗿 🆒 💘 🙉 🦄 😘 💊 🙊 😎 👾 '
    '🤷‍♂ 🤷 🤷‍♀ 😡'.split())

# чего нет среди реакций Telegram — на что похоже
TG_SIMILAR = {'😂': '🤣', '❓': '🤨', '😮': '😨', '🙄': '🤨', '✅': '👌', '😆': '😁', '😀': '😁', '😄': '😁',
              '😃': '😁', '🥲': '😢', '😥': '😢', '😞': '😢', '💖': '❤', '💕': '❤', '😻': '😍'}

# реакции Telegram, которых нет в ВК, — на что похоже в ВК
VK_SIMILAR = {'🤣': 3, '🥰': 15, '🤩': 15, '❤‍🔥': 1, '💘': 1, '💋': 14, '😨': 19, '🤨': 6, '🥱': 38,
              '😇': 11, '🤗': 11, '🆒': 24, '✍': 4, '🤓': 24, '🙈': 22}

SENT = '✍'   # пометка «отправлено» на сообщениях, ушедших из Telegram


def norm(emoji):
    """Без селекторов вариантов (U+FE0F), как в Bot API: '❤️' → '❤'."""
    return (emoji or '').replace('️', '')


def to_tg(emoji):
    """Эмодзи из ВК/MAX → реакция, которую бот может поставить, или None."""
    e = norm(emoji)
    if e in TG_ALLOWED:
        return e
    e = TG_SIMILAR.get(e)
    return e if e in TG_ALLOWED else None


def vk_to_tg(reaction_id):
    return to_tg(VK_EMOJI.get(reaction_id))


_VK_BY_EMOJI = {e: i for i, e in VK_EMOJI.items()}


def tg_to_vk(emoji):
    """Реакция из Telegram → id реакции ВК или None."""
    e = norm(emoji)
    return _VK_BY_EMOJI.get(e) or VK_SIMILAR.get(e)


def tg_to_max(emoji):
    """Реакция из Telegram → строка для MAX (эмодзи; сердце — с селектором, как в приложениях)."""
    e = norm(emoji)
    return {'❤': '❤️', '☃': '☃️', '✍': '✍️'}.get(e, e)


def top(counts):
    """{эмодзи Telegram: число} → самая частая (при равенстве — первая встреченная) или None."""
    best = None
    for e, n in counts.items():
        if n > 0 and (best is None or n > counts[best]):
            best = e
    return best


def bot_reaction(counts, direction):
    """Что поставить боту на копию сообщения: самая частая чужая реакция; на отправленном из Telegram без
    чужих реакций — пометка «отправлено»."""
    e = top(counts)
    if e:
        return e
    return SENT if direction == 'out' else None


def chosen(old, new):
    """Реакция владельца из message_reaction: (новая эмодзи или None, были ли реакции до этого).
    Берём только обычные эмодзи; из нескольких — ту, что добавилась последней."""
    emo = lambda lst: [norm(r.get('emoji')) for r in lst or [] if r.get('type') == 'emoji']
    o, n = emo(old), emo(new)
    added = [e for e in n if e not in o]
    return (added[-1] if added else (n[-1] if n else None)), bool(o)
