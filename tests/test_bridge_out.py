import dataclasses

import pytest

from app.bridge_out import NOT_BOUND, BridgeOut, parse_command, random_id_for
from app.health import Health
from app.vk_client import CaptchaNeeded, TokenInvalid, VkError
from conftest import CHAT, OWNER, tgmsg


@pytest.fixture
def bridge(cfg, db, vk, tg):
    db.save_chat(2, 11, 'Анна Иванова', 'user')
    db.save_chat(2000000001, 12, 'Беседа друзей', 'chat')
    return BridgeOut(cfg, db, vk, tg, Health())


def upd(msg, edited=False):
    return {'update_id': 1, 'edited_message' if edited else 'message': msg}


def replies(tg):
    return [c['text'] for c in tg.sent('send_message')]


def test_plain_reply_goes_to_vk(bridge, vk, tg, db):
    bridge.handle_update(upd(tgmsg(500, 'привет из телеги', thread=11, reply_to_message={'message_id': 11})))
    s = vk.sent[0]
    assert (s['peer_id'], s['text'], s['forward'], s['reply_to']) == (2, 'привет из телеги', None, None)
    assert s['random_id'] == random_id_for(CHAT, 500)
    assert tg.sent('react') == [dict(message_id=500, emoji='✍')]
    assert vk.read == [2]
    row = db.msg_by_tg(500)
    assert (row['direction'], row['vk_message_id']) == ('out', s['id'])
    assert replies(tg) == []


def test_row_written_before_send(bridge, vk, db):
    seen = {}
    vk.on_send = lambda peer, rid: seen.update(row=db.find_out_by_random(peer, rid))
    bridge.handle_update(upd(tgmsg(500, 'x', thread=11)))
    assert seen['row'] is not None and seen['row']['tg_message_id'] == 500


def test_foreign_user_ignored(bridge, vk, tg):
    bridge.handle_update(upd(tgmsg(500, 'я не владелец', thread=11, from_id=777)))
    assert vk.sent == [] and tg.calls == []


def test_bot_and_other_chat_ignored(bridge, vk, tg):
    m = tgmsg(500, 'бот', thread=11)
    m['from']['is_bot'] = True
    bridge.handle_update(upd(m))
    other = tgmsg(501, 'другой чат', thread=11)
    other['chat'] = {'id': -100999, 'type': 'supergroup'}
    bridge.handle_update(upd(other))
    assert vk.sent == [] and tg.calls == []


def test_unbound_topic_and_general(bridge, vk, tg):
    bridge.handle_update(upd(tgmsg(500, 'куда это', thread=99)))
    bridge.handle_update(upd(tgmsg(501, 'в general')))
    assert replies(tg) == [NOT_BOUND, NOT_BOUND]
    assert tg.sent('send_message')[1]['thread_id'] is None
    assert vk.sent == []


def test_reply_finds_right_cmid(bridge, vk, db):
    db.add_msg(2, 'in', vk_message_id=4001, vk_cmid=17, tg_ids=[300, 301])
    db.add_msg(2, 'in', vk_message_id=4002, vk_cmid=18, tg_ids=[302])
    bridge.handle_update(upd(tgmsg(500, 'да', thread=11, reply_to_message={'message_id': 301})))
    assert vk.sent[0]['forward'] == {'peer_id': 2, 'conversation_message_ids': [17], 'is_reply': True}


def test_reply_to_own_bridged_message(bridge, vk, db):
    # своё сообщение, ушедшее через мост: cmid появился, когда пришло эхо
    rid = db.add_msg(2, 'out', vk_random_id=5, tg_ids=[400])
    db.attach_vk(rid, 4005, 21)
    bridge.handle_update(upd(tgmsg(500, 'и ещё', thread=11, reply_to_message={'message_id': 400})))
    assert vk.sent[0]['forward']['conversation_message_ids'] == [21]


def test_forward_rejected_falls_back_to_reply_to(bridge, vk, db):
    db.add_msg(2, 'in', vk_message_id=4001, vk_cmid=17, tg_ids=[300])
    vk.send_errors = [VkError(100, 'One of the parameters specified was missing or invalid')]
    bridge.handle_update(upd(tgmsg(500, 'да', thread=11, reply_to_message={'message_id': 300})))
    assert (vk.sent[0]['forward'], vk.sent[0]['reply_to']) == (None, 4001)


def test_vk_error_reported_and_no_reaction(bridge, vk, tg, db):
    vk.send_errors = [VkError(901, "Can't send messages for users without permission")]
    bridge.handle_update(upd(tgmsg(500, 'x', thread=11)))
    assert replies(tg) == ["⚠️ Не отправлено в ВК: [901] Can't send messages for users without permission"]
    assert tg.sent('send_message')[0]['reply_to'] == 500
    assert tg.sent('react') == []
    assert db.msg_by_tg(500) is None


def test_token_invalid_reported(bridge, vk, tg):
    vk.send_errors = [TokenInvalid(5, 'User authorization failed')]
    bridge.handle_update(upd(tgmsg(500, 'x', thread=11)))
    assert replies(tg)[0].startswith('⚠️ Не отправлено в ВК: [5]')


def test_topic_closed_and_reopened(bridge, db, tg):
    bridge.handle_update(upd(tgmsg(600, thread=11, forum_topic_closed={})))
    assert db.get_chat(2)['status'] == 'muted'
    bridge.handle_update(upd(tgmsg(601, thread=11, forum_topic_reopened={})))
    assert db.get_chat(2)['status'] == 'active'
    assert tg.calls == []


def test_closing_archived_topic_keeps_archived(bridge, db):
    db.set_status(2, 'archived')
    bridge.handle_update(upd(tgmsg(600, thread=11, forum_topic_closed={}, **{'from': {'id': 999, 'is_bot': True}})))
    assert db.get_chat(2)['status'] == 'archived'


def test_mute_unmute_commands(bridge, db, tg):
    bridge.handle_update(upd(tgmsg(500, '/mute', thread=11)))
    assert db.get_chat(2)['status'] == 'muted'
    assert tg.sent('close_topic') == [dict(thread_id=11)]
    bridge.handle_update(upd(tgmsg(501, '/unmute@vk2tg_test_bot', thread=11)))
    assert db.get_chat(2)['status'] == 'active'
    assert tg.sent('reopen_topic') == [dict(thread_id=11)]


def test_status_command(bridge, tg, db):
    db.set_status(2000000001, 'muted')
    bridge.handle_update(upd(tgmsg(500, '/status')))
    t = replies(tg)[0]
    assert '✅ Токен ВК работает (Я Сам)' in t
    assert 'Чаты ВК: 1 активных, 1 заглушено, 0 в архиве' in t


def test_edit_not_transferred(bridge, tg, vk):
    bridge.handle_update(upd(tgmsg(500, 'исправил', thread=11), edited=True))
    assert replies(tg) == ['Редактирование не переносится в ВК']
    assert vk.sent == []


def test_command_for_other_bot_is_text(bridge, vk):
    bridge.handle_update(upd(tgmsg(500, '/status@other_bot', thread=11)))
    assert vk.sent[0]['text'] == '/status@other_bot'


def test_photo_with_caption_uploaded(bridge, vk, tg):
    m = tgmsg(500, thread=11, caption='смотри', photo=[{'file_id': 'small', 'file_size': 10, 'width': 90, 'height': 90},
                                                        {'file_id': 'big', 'file_size': 900, 'width': 1280, 'height': 960}])
    bridge.handle_update(upd(m))
    assert vk.uploads == [('photo', 2, 'photo.jpg', b'tgfile:files/big')]
    assert (vk.sent[0]['text'], vk.sent[0]['attachment']) == ('смотри', ['photo1_77_key'])


def test_voice_and_document(bridge, vk):
    bridge.handle_update(upd(tgmsg(500, thread=11, voice={'file_id': 'v1', 'file_size': 1000})))
    bridge.handle_update(upd(tgmsg(501, thread=11, document={'file_id': 'd1', 'file_name': 'отчёт.pdf'})))
    assert vk.uploads[0] == ('audio_message', 2, 'voice.ogg', b'tgfile:files/v1')
    assert vk.uploads[1] == ('doc', 2, 'отчёт.pdf', b'tgfile:files/d1')
    assert [s['attachment'] for s in vk.sent] == [['doc1_88'], ['doc1_88']]


def test_sticker_and_big_file(bridge, vk, tg):
    bridge.handle_update(upd(tgmsg(500, thread=11, sticker={'file_id': 's'})))
    bridge.handle_update(upd(tgmsg(501, thread=11, document={'file_id': 'd', 'file_size': 30 * 1024 * 1024})))
    assert replies(tg) == ['Стикеры не переносятся в ВК', 'Файл больше 20 МБ — бот Telegram не может его скачать']
    assert vk.sent == []


def test_captcha_flow(bridge, vk, tg):
    vk.send_errors = [CaptchaNeeded('sid1', 'https://api.vk.ru/captcha.php?sid=sid1')]
    bridge.handle_update(upd(tgmsg(500, 'важное', thread=11)))
    pic = tg.sent('send_media')[0]
    assert pic['kind'] == 'photo' and '/captcha КОД' in pic['caption'] and pic['reply_to'] == 500
    assert vk.sent == []
    bridge.handle_update(upd(tgmsg(501, '/captcha abc12', thread=11)))
    s = vk.sent[0]
    assert (s['text'], s['captcha_sid'], s['captcha_key']) == ('важное', 'sid1', 'abc12')
    assert tg.sent('react') == [dict(message_id=500, emoji='✍')]


def test_parse_command():
    assert parse_command('/status') == ('status', '')
    assert parse_command('/captcha  x1 ') == ('captcha', 'x1')
    assert parse_command('/mute@bot', 'bot') == ('mute', '')
    assert parse_command('/mute@other', 'bot') == (None, None)
    assert parse_command('не команда') == (None, None)


def test_random_id_deterministic_int32():
    a = random_id_for(CHAT, 500)
    assert a == random_id_for(CHAT, 500)
    assert a != random_id_for(CHAT, 501)
    assert 0 < a < 2 ** 31


def test_mark_read_off(cfg, db, vk, tg):
    db.save_chat(2, 11, 'Анна', 'user')
    b = BridgeOut(dataclasses.replace(cfg, mark_read_on_reply=False), db, vk, tg)
    b.handle_update(upd(tgmsg(500, 'x', thread=11)))
    assert vk.read == [] and len(vk.sent) == 1


def test_owner_constant_matches_cfg(cfg):
    assert cfg.owner_tg_id == OWNER
