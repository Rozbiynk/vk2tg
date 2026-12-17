"""Реакции: ВК/MAX → реакция бота на копию в Telegram; реакция владельца в Telegram → ВК/MAX."""
from pymax.types.domain.message import ReactionInfo

from app import reactions as R
from app.bridge_in import BridgeIn
from app.bridge_max import MaxIn, MaxOut
from app.bridge_out import BridgeOut
from conftest import CHAT, OWNER, CHAT_PEER, tgmsg, vkmsg
from test_max import DIALOG, FakeConn, mmsg


def upd(mid, old=(), new=(), user=OWNER):
    em = lambda xs: [{'type': 'emoji', 'emoji': e} for e in xs]
    return {'update_id': 1, 'message_reaction': {'chat': {'id': CHAT}, 'message_id': mid, 'user': {'id': user},
                                                 'date': 1, 'old_reaction': em(old), 'new_reaction': em(new)}}


def test_mapping():
    assert R.vk_to_tg(1) == '❤' and R.vk_to_tg(3) == '🤣' and R.vk_to_tg(28) == '👌'
    assert R.tg_to_vk('❤️') == 1 and R.tg_to_vk('🤣') == 3 and R.tg_to_vk('🍌') is None
    assert R.to_tg('❤️') == '❤' and R.to_tg('🦖') is None
    assert all(R.vk_to_tg(i) in R.TG_ALLOWED for i in R.VK_EMOJI)
    assert R.bot_reaction({}, 'out') == '✍' and R.bot_reaction({}, 'in') is None
    assert R.bot_reaction({'❤': 1, '🔥': 2}, 'out') == '🔥'
    assert R.chosen([{'type': 'emoji', 'emoji': '👍'}], [{'type': 'emoji', 'emoji': '👍'},
                                                         {'type': 'emoji', 'emoji': '🔥'}]) == ('🔥', True)
    assert R.chosen([{'type': 'emoji', 'emoji': '👍'}], []) == (None, True)


class VKR:
    """Добавки к FakeVK для реакций."""

    @staticmethod
    def patch(vk):
        vk.by_cmid, vk.reactions_sent = {}, []
        vk.message_by_cmid = lambda peer, cmid: vk.by_cmid.get((peer, cmid))
        vk.send_reaction = lambda peer, cmid, rid: vk.reactions_sent.append((peer, cmid, rid))
        vk.delete_reaction = lambda peer, cmid: vk.reactions_sent.append((peer, cmid, None))
        return vk


def test_vk_reaction_on_forwarded_message(cfg, db, vk, tg):
    VKR.patch(vk)
    b = BridgeIn(cfg, db, vk, tg)
    b.handle(vkmsg(4001, CHAT_PEER, 'привет', from_id=2))
    tg_id = tg.sent('send_message')[0]['id']
    vk.by_cmid[(CHAT_PEER, 1)] = {'reaction_id': 1, 'reactions': [{'reaction_id': 1, 'count': 2},
                                                                  {'reaction_id': 2, 'count': 1}]}
    b.handle_reaction(CHAT_PEER, 1)   # моя ❤ не считается: ❤ 1, 🔥 1 → первая
    assert tg.sent('react')[-1] == {'message_id': tg_id, 'emoji': '❤'}
    vk.by_cmid[(CHAT_PEER, 1)] = {'reactions': []}
    b.handle_reaction(CHAT_PEER, 1)
    assert tg.sent('react')[-1] == {'message_id': tg_id, 'emoji': None}


def test_vk_reaction_on_my_reply_restores_sent_mark(cfg, db, vk, tg):
    VKR.patch(vk)
    db.save_chat(2, 50, 'Анна', 'user')
    db.add_msg(2, 'out', vk_message_id=7000, vk_cmid=33, tg_ids=[900])
    vk.by_cmid[(2, 33)] = {'reactions': [{'reaction_id': 3, 'count': 1}]}
    b = BridgeIn(cfg, db, vk, tg)
    b.handle_reaction(2, 33)
    assert tg.sent('react')[-1] == {'message_id': 900, 'emoji': '🤣'}
    vk.by_cmid[(2, 33)] = {'reactions': []}
    b.handle_reaction(2, 33)
    assert tg.sent('react')[-1] == {'message_id': 900, 'emoji': '✍'}


def test_unknown_vk_message_ignored(cfg, db, vk, tg):
    VKR.patch(vk)
    BridgeIn(cfg, db, vk, tg).handle_reaction(2, 999)
    assert not tg.sent('react')


def test_owner_reaction_goes_to_vk(cfg, db, vk, tg):
    VKR.patch(vk)
    db.save_chat(2, 50, 'Анна', 'user')
    db.add_msg(2, 'in', vk_message_id=7000, vk_cmid=33, tg_ids=[901])
    out = BridgeOut(cfg, db, vk, tg)
    out.handle_update(upd(901, new=['🔥']))
    out.handle_update(upd(901, old=['🔥']))
    assert vk.reactions_sent == [(2, 33, 2), (2, 33, None)]
    out.handle_update(upd(901, new=['🍌']))
    assert tg.sent('send_message')[-1]['text'] == 'В ВК нет реакции 🍌'
    assert tg.sent('send_message')[-1]['thread_id'] == 50
    out.handle_update(upd(901, new=['🔥'], user=777))   # не владелец
    assert len(vk.reactions_sent) == 2


def test_max_reactions_both_ways(cfg, db, tg):
    conn = FakeConn()
    conn.reactions = {}
    conn.client.get_reactions = lambda cid, ids: _coro({str(ids[0]): conn.reactions.get(ids[0])})
    calls = []
    conn.client.add_reaction = lambda cid, mid, r: _coro(calls.append((cid, mid, r)))
    conn.client.remove_reaction = lambda cid, mid: _coro(calls.append((cid, mid, None)))
    mx = MaxIn(cfg, db, conn, tg)
    mx.handle(mmsg(1, DIALOG, 'привет'))
    tg_id = tg.sent('send_message')[0]['id']
    conn.reactions[1] = ReactionInfo.model_validate(
        {'totalCount': 2, 'counters': [{'count': 1, 'reaction': '❤️'}, {'count': 1, 'reaction': '😂'}],
         'yourReaction': '❤️'})
    mx.handle_event('reaction', type('E', (), {'chat_id': DIALOG, 'message_id': '1'})())
    assert tg.sent('react')[-1] == {'message_id': tg_id, 'emoji': '🤣'}
    out = BridgeOut(cfg, db, None, tg, None, MaxOut(cfg, db, conn, tg))
    out.handle_update(upd(tg_id, new=['❤']))
    out.handle_update(upd(tg_id, old=['❤']))
    assert calls == [(DIALOG, 1, '❤️'), (DIALOG, 1, None)]


async def _c(v):
    return v


def _coro(v):
    return _c(v)
