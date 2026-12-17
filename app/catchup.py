"""Догон пропущенного: при каждом (пере)запуске VK-потока — непрочитанные входящие, которых ещё нет в msg_map.

Первый запуск (last_vk_message_id ещё нет) — ничего не догоняем, только запоминаем текущий максимальный id,
чтобы не вывалить в Telegram всю историю. Long poll и getHistory сообщения прочитанными не отмечают.
"""
import logging

log = logging.getLogger('catchup')

HISTORY_MAX = 50


def catchup(db, vk, bridge):
    last = db.get_state('last_vk_message_id')
    if last is None:
        mid = vk.last_message_id()
        db.set_state('last_vk_message_id', mid)
        log.info('first run: starting after message %s, history is not forwarded', mid)
        return 0
    last = int(last)
    found = []
    for item in vk.unread_conversations():
        conv = item.get('conversation') or {}
        peer = (conv.get('peer') or {}).get('id')
        unread = conv.get('unread_count') or 0
        if not peer or unread <= 0:
            continue
        newest = (item.get('last_message') or {}).get('id') or conv.get('last_message_id') or 0
        if newest and newest <= last:
            continue   # в этом диалоге нового с прошлого раза нет
        for m in vk.history(peer, min(unread, HISTORY_MAX)):
            if not m.get('out') and m.get('id', 0) > last and not db.msg_exists(m['id']):
                found.append(m)
    found.sort(key=lambda m: m['id'])
    for m in found:
        bridge.handle(m, missed=True)
    if found:
        log.info('caught up %d missed message(s)', len(found))
    return len(found)
