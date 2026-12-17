import time

from app import formatting as F


def test_escape_html():
    assert F.esc('<b>a & b</b>') == '&lt;b&gt;a &amp; b&lt;/b&gt;'
    assert F.compose([F.header('Ann <x>')], 'a<b') == '<b>Ann &lt;x&gt;</b>\na&lt;b'


def test_compose_without_header_or_body():
    assert F.compose([], 'text') == 'text'
    assert F.compose([F.header('A')], '') == '<b>A</b>'
    assert F.compose([None, ''], 'x') == 'x'


def test_split_short_is_single():
    assert F.split_message([F.header('A')], 'привет') == ['<b>A</b>\nпривет']


def test_split_long_text_respects_limit_and_keeps_text():
    words = ' '.join(f'слово{i}' for i in range(2000))     # ~16 000 символов
    parts = F.split_message([F.header('Анна')], words)
    assert len(parts) >= 4
    assert all(F.tg_len(p) <= F.TEXT_LIMIT for p in parts)
    assert parts[0].startswith('<b>Анна</b>\n')
    assert not any(p.startswith('<b>') for p in parts[1:])   # заголовок только в первом
    restored = ' '.join(p.replace('<b>Анна</b>\n', '') for p in parts)
    assert restored.split() == words.split()


def test_split_never_breaks_entities():
    text = '&<>' * 3000          # каждый символ экранируется в 4–5 символов
    parts = F.split_message([], text)
    assert all(F.tg_len(p) <= F.TEXT_LIMIT for p in parts)
    for p in parts:              # каждая часть — целые сущности
        assert p.replace('&amp;', '').replace('&lt;', '').replace('&gt;', '') == ''
    assert ''.join(parts).count('&amp;') == 3000


def test_split_counts_emoji_as_two():
    parts = F.split_message([], '😀' * 3000)   # 6000 в UTF-16
    assert len(parts) == 2
    assert all(F.tg_len(p) <= F.TEXT_LIMIT for p in parts)


def test_split_prefers_newlines():
    text = ('a' * 3000) + '\n' + ('b' * 3000)
    parts = F.split_message([], text)
    assert parts == ['a' * 3000, 'b' * 3000]


def test_quote_line_is_cut_and_escaped():
    q = F.quote_line('<' + 'x' * 300)
    assert q.startswith('↪ <i>&lt;x')
    assert q.endswith('…</i>')
    assert len(q) < 130


def test_fwd_line():
    assert F.fwd_line(3) == '📎 Пересланные сообщения (3)'
    assert F.fwd_line(1, 'Анна', 'привет') == '📎 Пересланные сообщения (1)\n<i>Анна: привет</i>'


def test_topic_name_limit():
    assert len(F.topic_name('x' * 300)) == 128
    assert F.topic_name('  ') == 'Без названия'
    assert F.topic_name('a\nb') == 'a b'


def test_peer_kind_and_link():
    assert F.peer_kind(2000000005) == 'chat'
    assert F.peer_kind(7) == 'user'
    assert F.peer_kind(-7) == 'group'
    assert F.peer_link(2000000005) == 'https://vk.com/im?sel=c5'
    assert F.peer_link(-7) == 'https://vk.com/im?sel=-7'


def test_when_today_and_other_day():
    now = time.mktime((2026, 10, 2, 15, 0, 0, 0, 0, -1))
    assert F.when(now - 3600, now) == '14:00'
    assert F.when(now - 86400 * 2, now) == '30 сен 15:00'


def test_action_texts():
    anna = {'id': 2, 'name': 'Анна', 'sex': 1}
    petr = {'id': 3, 'name': 'Пётр', 'acc': 'Петра', 'sex': 2}
    assert F.action_text({'type': 'chat_invite_user'}, anna, petr) == 'Анна добавила Петра'
    assert F.action_text({'type': 'chat_kick_user'}, petr, petr) == 'Пётр вышел из беседы'
    assert F.action_text({'type': 'chat_invite_user'}, anna, {'id': 1}, me=True) == 'Анна добавила вас'
    assert F.action_text({'type': 'chat_pin_message'}, anna) == 'Анна закрепила сообщение'
    assert F.action_text({'type': 'weird_new_type'}, anna) == 'Анна: weird_new_type'


def test_attachment_stubs():
    assert F.attachment_stub({'type': 'sticker', 'sticker': {}}, 5) == '[стикер]'
    v = F.attachment_stub({'type': 'video', 'video': {'id': 9, 'owner_id': -1, 'title': 'Кот'}}, 5)
    assert v == '[видео] Кот — https://vk.com/video-1_9'
    assert F.attachment_stub({'type': 'link', 'link': {'url': 'https://x.ru', 'title': ''}}, 5) == '[ссылка] https://x.ru'
    assert F.attachment_stub({'type': 'poll', 'poll': {'question': 'Куда?'}}, 5) == '[опрос] Куда?'


def test_vk_mentions():
    from app import formatting as F
    t = '[id12|Анна], глянь <это> и [club34|Клуб] [id5|]'
    assert F.rich_text(t) == ('<a href="https://vk.com/id12">Анна</a>, глянь &lt;это&gt; и '
                              '<a href="https://vk.com/club34">Клуб</a> [id5|]')
    assert F.plain_mentions(t) == 'Анна, глянь <это> и Клуб [id5|]'
    assert F.split_message([], '[id12|Анна] привет') == ['Анна привет']
