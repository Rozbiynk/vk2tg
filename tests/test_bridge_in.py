import dataclasses

import pytest

from app.bridge_in import BridgeIn, best_photo
from app.tg_client import TgError
from conftest import CHAT_PEER, ME, vkmsg


@pytest.fixture
def bridge(cfg, db, vk, tg):
    return BridgeIn(cfg, db, vk, tg)


def texts(tg):
    return [c['text'] for c in tg.sent('send_message')]


def test_personal_message_creates_topic_named_after_person(bridge, tg, db):
    bridge.handle(vkmsg(4001, 2, 'привет'))
    assert tg.sent('create_topic') == [dict(name='Анна Иванова', kind='user', thread_id=11)]
    m = tg.sent('send_message')[0]
    assert (m['thread_id'], m['text'], m['silent']) == (11, 'привет', False)   # в личке без заголовка
    assert db.get_chat(2)['thread_id'] == 11
    assert db.msg_by_tg(m['id'])['vk_message_id'] == 4001


def test_second_message_same_topic(bridge, tg, vk):
    bridge.handle(vkmsg(4001, 2, 'раз'))
    bridge.handle(vkmsg(4002, 2, 'два'))
    assert len(tg.sent('create_topic')) == 1
    assert vk.peer_info_calls == 1
    assert [c['thread_id'] for c in tg.sent('send_message')] == [11, 11]


def test_routing_by_peer_kind(bridge, tg):
    bridge.handle(vkmsg(4001, 2, 'личка'))
    bridge.handle(vkmsg(4002, CHAT_PEER, 'беседа', from_id=3))
    bridge.handle(vkmsg(4003, -5, 'сообщество'))
    topics = tg.sent('create_topic')
    assert [(t['name'], t['kind']) for t in topics] == [('Анна Иванова', 'user'), ('Беседа друзей', 'chat'),
                                                        ('Клуб любителей', 'group')]
    assert texts(tg) == ['личка', '<b>Пётр Петров</b>\nбеседа', 'сообщество']
    assert [c['thread_id'] for c in tg.sent('send_message')] == [11, 12, 13]


def test_duplicate_is_skipped(bridge, tg):
    bridge.handle(vkmsg(4001, 2, 'раз'))
    bridge.handle(vkmsg(4001, 2, 'раз'))
    assert len(tg.sent('send_message')) == 1


def test_thread_not_found_recreates_topic_once(bridge, tg, db):
    bridge.handle(vkmsg(4001, 2, 'раз'))
    tg.gone_threads.add(11)
    bridge.handle(vkmsg(4002, 2, 'два'))
    assert [t['thread_id'] for t in tg.sent('create_topic')] == [11, 12]
    assert db.get_chat(2)['thread_id'] == 12
    assert tg.sent('send_message')[-1]['thread_id'] == 12


def test_muted_chat_not_forwarded_but_recorded(bridge, tg, db):
    bridge.handle(vkmsg(4001, 2, 'раз'))
    db.set_status(2, 'muted')
    bridge.handle(vkmsg(4002, 2, 'тихо'))
    assert len(tg.sent('send_message')) == 1
    assert db.msg_exists(4002)          # догон не перешлёт его снова
    db.set_status(2, 'active')
    bridge.handle(vkmsg(4003, 2, 'снова'))
    assert texts(tg)[-1] == 'снова'


def test_chat_title_update_renames_topic(bridge, tg, db):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'привет', from_id=2))
    bridge.handle(vkmsg(4002, CHAT_PEER, '', from_id=2, action={'type': 'chat_title_update', 'text': 'Новое имя'}))
    assert tg.sent('edit_topic') == [dict(thread_id=11, name='Новое имя')]
    assert db.get_chat(CHAT_PEER)['title'] == 'Новое имя'
    assert len(tg.sent('send_message')) == 1   # Telegram сам покажет «тема переименована»


def test_service_message_line(bridge, tg):
    bridge.handle(vkmsg(4001, CHAT_PEER, '', from_id=2, action={'type': 'chat_invite_user', 'member_id': 3}))
    m = tg.sent('send_message')[0]
    assert m['text'] == 'ℹ️ <i>Анна Иванова добавила Петра Петрова</i>'
    assert m['silent'] is True


def test_kicked_me_archives_chat(bridge, tg, db):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'привет', from_id=2))
    bridge.handle(vkmsg(4002, CHAT_PEER, '', from_id=ME, out=1, action={'type': 'chat_kick_user', 'member_id': ME}))
    assert texts(tg)[-1] == 'ℹ️ <i>Вы покинули беседу</i>'
    assert tg.sent('close_topic') == [dict(thread_id=11)]
    assert db.get_chat(CHAT_PEER)['status'] == 'archived'
    bridge.handle(vkmsg(4003, CHAT_PEER, 'вы где?', from_id=2))
    assert texts(tg)[-1] == 'ℹ️ <i>Вы покинули беседу</i>'
    # вернули в беседу — тема открывается, пересылка снова идёт
    bridge.handle(vkmsg(4004, CHAT_PEER, '', from_id=2, action={'type': 'chat_invite_user', 'member_id': ME}))
    assert tg.sent('reopen_topic') == [dict(thread_id=11)]
    assert db.get_chat(CHAT_PEER)['status'] == 'active'
    assert texts(tg)[-1] == 'ℹ️ <i>Анна Иванова добавила вас</i>'


def test_echo_of_telegram_reply_is_not_forwarded(bridge, tg, db):
    row = db.add_msg(2, 'out', vk_random_id=555, tg_ids=[70])
    bridge.handle(vkmsg(4001, 2, 'мой ответ', out=1, random_id=555))
    assert tg.sent('send_message') == []
    r = db.msg_by_tg(70)
    assert (r['id'], r['vk_message_id'], r['vk_cmid']) == (row, 4001, 1)


def test_own_message_mirrored_with_header(bridge, tg, db):
    bridge.handle(vkmsg(4001, 2, 'с телефона', out=1, random_id=12345))
    m = tg.sent('send_message')[0]
    assert m['text'] == '<b>Я</b>\nс телефона'
    assert m['silent'] is True
    assert db.msg_by_tg(m['id'])['direction'] == 'own'


def test_own_message_skipped_when_mirror_off(cfg, db, vk, tg):
    b = BridgeIn(dataclasses.replace(cfg, mirror_own=False), db, vk, tg)
    b.handle(vkmsg(4001, 2, 'с телефона', out=1, random_id=12345))
    assert tg.calls == []


def test_communities_skipped_when_off(cfg, db, vk, tg):
    b = BridgeIn(dataclasses.replace(cfg, forward_communities=False), db, vk, tg)
    b.handle(vkmsg(4001, -5, 'реклама'))
    assert tg.calls == []
    assert db.get_state('last_vk_message_id') == '4001'


def test_reply_quote_and_native_reply(bridge, tg):
    bridge.handle(vkmsg(4001, 2, 'вопрос'))
    first = tg.sent('send_message')[0]['id']
    # ответ на сообщение, которое есть в Telegram — ответом в Telegram, без строки-цитаты
    bridge.handle(vkmsg(4002, 2, 'ответ', reply_message={'id': 4001, 'conversation_message_id': 1, 'text': 'вопрос'}))
    m = tg.sent('send_message')[-1]
    assert (m['text'], m['reply_to']) == ('ответ', first)
    # ответ на старое сообщение — строка-цитата
    bridge.handle(vkmsg(4003, 2, 'ещё', reply_message={'id': 10, 'conversation_message_id': 5, 'text': 'старое'}))
    assert texts(tg)[-1] == '↪ <i>старое</i>\nещё'


def test_forwarded_messages_line(bridge, tg):
    bridge.handle(vkmsg(4001, 2, 'смотри', fwd_messages=[{'from_id': 3, 'text': 'новость'}, {'from_id': 2}]))
    assert texts(tg)[0] == '📎 Пересланные сообщения (2)\n<i>Пётр Петров: новость</i>\nсмотри'


def test_long_text_split_and_all_parts_mapped(bridge, tg, db):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'слово ' * 2000, from_id=2))
    parts = tg.sent('send_message')
    assert len(parts) == 3
    assert parts[0]['text'].startswith('<b>Анна Иванова</b>\n')
    assert all(db.msg_by_tg(p['id'])['vk_message_id'] == 4001 for p in parts)


PHOTO = {'type': 'photo', 'photo': {'sizes': [{'type': 's', 'url': 'https://sun/s.jpg', 'width': 75, 'height': 50},
                                              {'type': 'w', 'url': 'https://sun/w.jpg', 'width': 2560, 'height': 1707}]}}


def test_best_photo():
    assert best_photo(PHOTO['photo']) == 'https://sun/w.jpg'
    assert best_photo({'orig_photo': {'url': 'https://o'}, 'sizes': []}) == 'https://o'


def test_photo_with_caption(bridge, tg):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'смотри', from_id=2, attachments=[PHOTO]))
    assert tg.sent('send_message') == []
    p = tg.sent('send_media')[0]
    assert (p['kind'], p['media'], p['caption']) == ('photo', 'https://sun/w.jpg', '<b>Анна Иванова</b>\nсмотри')


def test_album(bridge, tg, db):
    bridge.handle(vkmsg(4001, 2, 'фотки', attachments=[PHOTO, PHOTO, PHOTO]))
    g = tg.sent('send_media_group')[0]
    assert len(g['photos']) == 3 and g['caption'] == 'фотки'
    assert db.msg_by_tg(g['ids'][2])['vk_message_id'] == 4001


def test_photo_url_rejected_falls_back_to_upload(bridge, tg, vk):
    tg.reject_urls = True
    bridge.handle(vkmsg(4001, 2, '', attachments=[PHOTO]))
    p = tg.sent('send_media')[0]
    assert p['media'] == ('photo.jpg', b'vkfile')
    assert vk.downloads == ['https://sun/w.jpg']


def test_photo_upload_fails_too_gives_stub_with_link(bridge, tg, vk):
    tg.reject_urls = True
    vk.download_error = IOError('vk file: HTTP 404')
    bridge.handle(vkmsg(4001, 2, 'текст', attachments=[PHOTO]))
    t = texts(tg)[0]
    assert t.startswith('текст\n[фото] не удалось переслать — https://vk.com/im?sel=2')


def test_long_text_with_photo_sends_text_first(bridge, tg):
    bridge.handle(vkmsg(4001, 2, 'x' * 2000, attachments=[PHOTO]))
    assert [m for m, _ in tg.calls if m.startswith('send')] == ['send_message', 'send_media']
    assert tg.sent('send_media')[0]['caption'] is None


def test_document_uploaded_with_name(bridge, tg, vk):
    doc = {'type': 'doc', 'doc': {'title': 'отчёт', 'ext': 'pdf', 'url': 'https://vk.com/doc1_2', 'size': 1000}}
    bridge.handle(vkmsg(4001, 2, '', attachments=[doc]))
    p = tg.sent('send_media')[0]
    assert (p['kind'], p['media']) == ('document', ('отчёт.pdf', b'vkfile'))


def test_voice_by_url(bridge, tg):
    v = {'type': 'audio_message', 'audio_message': {'link_ogg': 'https://psv/v.ogg', 'duration': 7}}
    bridge.handle(vkmsg(4001, 2, '', attachments=[v]))
    p = tg.sent('send_media')[0]
    assert (p['kind'], p['media'], p['extra']) == ('voice', 'https://psv/v.ogg', {'duration': 7})


def test_sticker_and_unsupported_stubs(bridge, tg):
    atts = [{'type': 'sticker', 'sticker': {}}, {'type': 'gift', 'gift': {}}]
    bridge.handle(vkmsg(4001, 2, '', attachments=atts))
    m = tg.sent('send_message')[0]
    assert m['text'] == '[стикер]\n[подарок]\nОткрыть в ВК: https://vk.com/im?sel=2'
    assert m['preview'] is False


def test_rejected_message_becomes_notice_not_crash(bridge, tg, db):
    tg.reject_text = TgError(400, "Bad Request: can't parse entities")
    bridge.handle(vkmsg(4001, 2, 'что-то'))
    t = texts(tg)[0]
    assert 'не удалось переслать' in t and 'https://vk.com/im?sel=2' in t
    assert db.msg_exists(4001)


def test_missed_has_no_marker(bridge, tg):
    bridge.handle(vkmsg(4001, CHAT_PEER, 'пока вас не было', from_id=2), missed=True)
    assert texts(tg) == ['<b>Анна Иванова</b>\nпока вас не было']
