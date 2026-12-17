from app.bridge_in import BridgeIn
from app.catchup import catchup
from conftest import CHAT_PEER, vkmsg


def conv(peer, unread, last_id):
    return {'conversation': {'peer': {'id': peer}, 'unread_count': unread}, 'last_message': {'id': last_id}}


def test_first_run_only_remembers_position(cfg, db, vk, tg):
    vk.last_id = 9000
    vk.unread = [conv(2, 3, 9000)]
    vk.histories = {2: [vkmsg(9000, 2, 'старое')]}
    assert catchup(db, vk, BridgeIn(cfg, db, vk, tg)) == 0
    assert db.get_state('last_vk_message_id') == '9000'
    assert tg.calls == []


def test_missed_messages_forwarded_in_order_without_duplicates(cfg, db, vk, tg):
    db.set_state('last_vk_message_id', 100)
    b = BridgeIn(cfg, db, vk, tg)
    b.handle(vkmsg(101, 2, 'уже было'))           # пришло до остановки
    vk.unread = [conv(CHAT_PEER, 2, 104), conv(2, 3, 103), conv(3, 1, 90)]
    vk.histories = {
        2: [vkmsg(103, 2, 'второе'), vkmsg(102, 2, 'моё', out=1), vkmsg(101, 2, 'уже было')],
        CHAT_PEER: [vkmsg(104, CHAT_PEER, 'третье', from_id=3), vkmsg(99, CHAT_PEER, 'до запуска', from_id=3)],
        3: [vkmsg(90, 3, 'старое')],
    }
    assert catchup(db, vk, b) == 2
    texts = [c['text'] for c in tg.sent('send_message')]
    assert texts[0] == 'уже было'
    assert texts[1] == 'второе'
    assert texts[2] == '<b>Пётр Петров</b>\nтретье'
    assert len(texts) == 3
    assert db.get_state('last_vk_message_id') == '104'
    assert catchup(db, vk, b) == 0                 # повторный запуск — без дублей
