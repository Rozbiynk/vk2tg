"""Rich messages (sendRichMessage) и аватарки-эмодзи."""
import dataclasses

import pytest

from app import formatting as F
from app.avatars import Avatars
from app.bridge_in import BridgeIn
from app.tg_client import TgError
from conftest import CHAT_PEER, OWNER, vkmsg


@pytest.fixture
def rcfg(cfg):
    return dataclasses.replace(cfg, rich_messages=True, avatars=True)


@pytest.fixture
def clock():
    return [1_000_000.0]


@pytest.fixture
def avatars(rcfg, db, vk, tg, clock):
    return Avatars(rcfg, db, vk, tg, make_image=lambda data: b'webp:' + data, clock=lambda: clock[0])


@pytest.fixture
def bridge(rcfg, db, vk, tg, avatars):
    return BridgeIn(rcfg, db, vk, tg, avatars=avatars)


def rich(tg):
    return [c['html'] for c in tg.sent('send_rich')]


def test_chat_message_has_header_with_avatar(bridge, tg):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'привет\nвторая <строка>', from_id=3))
    assert rich(tg) == ['<p><tg-emoji emoji-id="e1">👤</tg-emoji> <b><a href="https://vk.com/id3">Пётр Петров</a></b></p>'
                        '<p>привет<br>вторая &lt;строка&gt;</p>']
    assert tg.sent('send_message') == []
    assert [c['user_id'] for c in tg.sent('create_emoji_set')] == [OWNER]
    assert tg.sent('create_emoji_set')[0]['name'] == 'vk2tg_avatars_by_vk2tg_test_bot'


def test_personal_message_has_header_with_avatar(bridge, tg):
    bridge.handle(vkmsg(4001, 2, 'привет'))
    assert rich(tg) == ['<p><tg-emoji emoji-id="e1">👤</tg-emoji> <b><a href="https://vk.com/id2">Анна Иванова</a></b></p>'
                        '<p>привет</p>']


def test_avatar_reused_and_rechecked_daily(bridge, tg, vk, clock):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'раз', from_id=3))
    bridge.handle(vkmsg(4002, CHAT_PEER, 'два', from_id=3))
    assert vk.avatar_calls == 1
    assert len(tg.sent('create_emoji_set')) + len(tg.sent('add_emoji')) == 1
    clock[0] += 2 * 24 * 3600
    vk.avatars[3] = ('ph3-new', 'https://vk.test/a3new.jpg')
    bridge.handle(vkmsg(4003, CHAT_PEER, 'три', from_id=3))
    assert vk.avatar_calls == 2
    assert len(tg.sent('add_emoji')) == 1
    assert 'emoji-id="e2"' in rich(tg)[-1]


def test_no_avatar_when_vk_has_no_photo(bridge, tg, vk):
    vk.avatars.pop(3)
    bridge.handle(vkmsg(4001, CHAT_PEER, 'раз', from_id=3))
    assert rich(tg) == ['<p><b><a href="https://vk.com/id3">Пётр Петров</a></b></p><p>раз</p>']


def test_avatar_failure_does_not_break_message(bridge, tg, vk):
    vk.download_error = IOError('vk file: HTTP 404')
    bridge.handle(vkmsg(4001, CHAT_PEER, 'раз', from_id=3))
    assert rich(tg) == ['<p><b><a href="https://vk.com/id3">Пётр Петров</a></b></p><p>раз</p>']


def test_own_message_header_silent(bridge, tg):
    bridge.handle(vkmsg(4001, 2, 'моё', out=1))
    m = tg.sent('send_rich')[0]
    assert m['html'] == '<p><b><a href="https://vk.com/id1">Я</a></b></p><p>моё</p>' and m['silent']   # у «Я» нет аватарки


def test_photos_in_same_message_as_collage(bridge, tg):
    atts = [{'type': 'photo', 'photo': {'orig_photo': {'url': f'https://vk.test/p{i}.jpg'}}} for i in (1, 2)]
    bridge.handle(vkmsg(4001, CHAT_PEER, 'смотри', from_id=3, attachments=atts))
    html = rich(tg)[0]
    assert '<tg-collage><img src="https://vk.test/p1.jpg"/><img src="https://vk.test/p2.jpg"/></tg-collage>' in html
    assert html.index('Пётр Петров</a></b></p>') < html.index('<tg-collage>') < html.index('смотри')
    assert len(tg.sent()) == len(tg.sent('send_rich')) + len(tg.sent('create_topic')) + 1   # + эмодзи


def test_photos_uploaded_when_url_rejected(bridge, tg, vk):
    tg.reject_urls = True
    atts = [{'type': 'photo', 'photo': {'orig_photo': {'url': 'https://vk.test/p1.jpg'}}}]
    bridge.handle(vkmsg(4001, 2, '', attachments=atts))
    m = tg.sent('send_rich')[0]
    assert m['html'].endswith('</p><img src="tg://photo?id=p0"/>')
    assert m['uploads'] == {'p0': ('photo', 'p0.jpg', b'vkfile')}


def test_quote_and_forwarded(bridge, tg):
    reply = {'id': 3999, 'from_id': 2, 'text': 'исходное'}
    fwd = [{'from_id': 2, 'text': 'первое'}, {'from_id': 3, 'text': 'второе'}]
    bridge.handle(vkmsg(4001, CHAT_PEER, 'ответ', from_id=3, reply_message=reply, fwd_messages=fwd))
    html = rich(tg)[0]
    assert '<blockquote>исходное<cite>Анна Иванова</cite></blockquote>' in html
    assert ('<blockquote expandable><b>Анна Иванова</b><br>первое<br><br><b>Пётр Петров</b><br>второе'
            '<cite>📎 Пересланные сообщения (2)</cite></blockquote>') in html


def test_reply_to_known_message_is_real_reply(bridge, tg):
    bridge.handle(vkmsg(4001, 2, 'раз'))
    first = tg.sent('send_rich')[0]['id']
    bridge.handle(vkmsg(4002, 2, 'ответ', reply_message={'id': 4001, 'from_id': 2, 'text': 'раз'}))
    m = tg.sent('send_rich')[1]
    assert m['reply_to'] == first and '<blockquote>' not in m['html']


def test_missed_has_no_marker(bridge, tg):
    bridge.handle(vkmsg(4001, 2, 'старое'), missed=True)
    assert rich(tg)[0].endswith('<p>старое</p>') and 'пропущено' not in rich(tg)[0]


def test_rejected_rich_falls_back_to_plain(bridge, tg):
    tg.reject_rich = TgError(400, 'Bad Request: RICH_MESSAGE_INVALID')
    bridge.handle(vkmsg(4001, CHAT_PEER, 'привет', from_id=3))
    assert [c['text'] for c in tg.sent('send_message')] == ['<b>Пётр Петров</b>\nпривет']


def test_document_and_voice_inside(bridge, tg):
    atts = [{'type': 'doc', 'doc': {'url': 'https://vk.test/d', 'title': 'отчёт', 'ext': 'pdf'}},
            {'type': 'audio_message', 'audio_message': {'link_ogg': 'https://vk.test/v.ogg', 'duration': 3}}]
    bridge.handle(vkmsg(4001, CHAT_PEER, 'файл', from_id=3, attachments=atts))
    m = tg.sent('send_rich')[0]
    assert m['html'].endswith('<p>файл</p><figure><tg-document src="tg://document?id=d0"></tg-document></figure>'
                              '<audio src="tg://audio?id=v0"></audio>')
    assert m['uploads'] == {'d0': ('document', 'отчёт.pdf', b'vkfile'), 'v0': ('voice', 'voice.ogg', b'vkfile')}
    assert tg.sent('send_media') == []


def test_document_download_failure_becomes_line(bridge, tg, vk):
    vk.download_error = IOError('vk file: HTTP 404')
    doc = {'type': 'doc', 'doc': {'url': 'https://vk.test/d', 'title': 'отчёт', 'ext': 'pdf'}}
    bridge.handle(vkmsg(4001, 2, '', attachments=[doc]))
    assert rich(tg)[0].endswith('<p>📄 отчёт.pdf — не удалось переслать, открыть в ВК: https://vk.com/im?sel=2</p>')


def test_wall_post_rendered_as_quote(bridge, tg):
    post = {'id': 7, 'owner_id': -5, 'from_id': -5, 'date': 1_790_000_000, 'text': 'Пожелания на неделю',
            'attachments': [{'type': 'photo', 'photo': {'orig_photo': {'url': 'https://vk.test/w.jpg'}}}]}
    bridge.handle(vkmsg(4001, CHAT_PEER, '', from_id=3, attachments=[{'type': 'wall', 'wall': post}]))
    html = rich(tg)[0]
    assert '[запись]' not in html
    assert ('<blockquote><p><b><a href="https://vk.com/club5">Клуб любителей</a></b></p>'
            '<p>Пожелания на неделю</p><img src="https://vk.test/w.jpg"/>'
            '<cite><a href="https://vk.com/wall-5_7">Запись · ') in html


def test_wall_repost_includes_original(bridge, tg):
    orig = {'id': 1, 'owner_id': 2, 'from_id': 2, 'text': 'исходный пост', 'attachments': []}
    post = {'id': 7, 'owner_id': 3, 'from_id': 3, 'text': 'глядите', 'copy_history': [orig]}
    bridge.handle(vkmsg(4001, 2, '', attachments=[{'type': 'wall', 'wall': post}]))
    html = rich(tg)[0]
    assert '<p>↪ <b><a href="https://vk.com/id2">Анна Иванова</a></b></p><p>исходный пост</p>' in html


def test_rich_helpers_escape():
    assert F.rich_header('<A&B>') == '<p><b>&lt;A&amp;B&gt;</b></p>'
    assert F.rich_photos(['https://x/y?a=1&b="2"']) == '<img src="https://x/y?a=1&amp;b=&quot;2&quot;"/>'
    long = [(None, 'x' * 900)] * 20
    out = F.rich_fwd(long)
    assert '…и ещё' in out and len(out) < F.FWD_TOTAL_LIMIT + 2000


def test_circle_webp_makes_100px_round_image():
    pil = pytest.importorskip('PIL.Image')
    import io
    from app.avatars import circle_webp
    src = io.BytesIO()
    pil.new('RGB', (200, 150), (200, 50, 50)).save(src, 'JPEG')
    im = pil.open(io.BytesIO(circle_webp(src.getvalue())))
    assert im.format == 'WEBP' and im.size == (100, 100)
    rgba = im.convert('RGBA')
    assert rgba.getpixel((0, 0))[3] == 0 and rgba.getpixel((50, 50))[3] == 255


# --- редактирование ---

def test_edit_replaces_rich_copy(bridge, tg):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'было', from_id=3))
    copy = tg.sent('send_rich')[0]['id']
    bridge.handle_edit(vkmsg(4001, CHAT_PEER, 'стало', from_id=3, update_time=1_790_000_100))
    e = tg.sent('edit_rich')
    assert len(e) == 1 and e[0]['message_id'] == copy and e[0]['html'].endswith('<p>стало</p>')
    bridge.handle_edit(vkmsg(4001, CHAT_PEER, 'стало', from_id=3, update_time=1_790_000_100))   # повтор события
    assert len(tg.sent('edit_rich')) == 1
    assert len(tg.sent('send_rich')) == 1


def test_edit_ignored_without_update_time_or_copy(bridge, tg):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'было', from_id=3))
    bridge.handle_edit(vkmsg(4001, CHAT_PEER, 'было', from_id=3))                       # не правка
    bridge.handle_edit(vkmsg(4999, CHAT_PEER, 'чужое', from_id=3, update_time=5))       # не пересылали
    assert tg.sent('edit_rich') == [] and tg.sent('send_message') == []


def test_edit_not_modified_is_quiet(bridge, tg):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'было', from_id=3))
    tg.reject_rich = TgError(400, 'Bad Request: message is not modified: specified new message content')
    bridge.handle_edit(vkmsg(4001, CHAT_PEER, 'было', from_id=3, update_time=5))
    assert tg.sent('send_message') == []


def test_edit_rejected_goes_as_reply(bridge, tg):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'было', from_id=3))
    copy = tg.sent('send_rich')[0]['id']
    tg.reject_rich = TgError(400, 'Bad Request: message to edit not found')
    bridge.handle_edit(vkmsg(4001, CHAT_PEER, 'стало <b>', from_id=3, update_time=5))
    m = tg.sent('send_message')[-1]
    assert m['text'] == '<b>✏️ Изменено</b>\nстало &lt;b&gt;' and m['reply_to'] == copy and m['silent']
