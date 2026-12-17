"""Аватарки отправителей ВК — кастомные эмодзи для шапки rich-сообщений.

Каждая аватарка — круглая картинка 100×100 в наборе кастомных эмодзи бота `vk2tg_avatars_by_<бот>`
(владелец набора — OWNER_TG_ID). Связка «id ВК → эмодзи» хранится в state (`avatar:<id>`),
смену фото в ВК проверяем раз в сутки. Старые эмодзи не удаляем — иначе в уже пересланных
сообщениях вместо аватарки станет 👤. Любая ошибка — просто шапка без аватарки.
"""
import io
import json
import logging
import time

from .tg_client import TgError

log = logging.getLogger('avatars')

CHECK_TTL = 24 * 3600     # как часто сверять фото с ВК
RETRY_AFTER = 600         # после сбоя не пробуем столько секунд
SET_LIMIT = 200           # больше эмодзи в наборе Telegram не даёт
SIZE = 100                # кастомный эмодзи — ровно 100×100
PHOTO_LIMIT = 5 * 1024 * 1024


def circle_webp(data):
    """Квадратная середина картинки → круг 100×100 с прозрачными углами, WEBP без потерь."""
    from PIL import Image, ImageDraw   # Pillow нужен только здесь
    im = Image.open(io.BytesIO(data)).convert('RGBA')
    side = min(im.size)
    left, top = (im.width - side) // 2, (im.height - side) // 2
    im = im.crop((left, top, left + side, top + side)).resize((SIZE, SIZE), Image.LANCZOS)
    mask = Image.new('L', (SIZE * 4, SIZE * 4), 0)   # рисуем крупно и уменьшаем — сглаженный край
    ImageDraw.Draw(mask).ellipse((0, 0, SIZE * 4 - 1, SIZE * 4 - 1), fill=255)
    im.putalpha(mask.resize((SIZE, SIZE), Image.LANCZOS))
    buf = io.BytesIO()
    im.save(buf, 'WEBP', lossless=True)
    return buf.getvalue()


class Avatars:
    def __init__(self, cfg, db, vk, tg, make_image=circle_webp, clock=time.time, prefix='avatar:'):
        """vk — источник фото: avatar(id) → (ключ, URL) и download(url, limit); ВК или MaxConn.
        prefix — ключ в state (у MAX свои id: 'max-avatar:')."""
        self.cfg, self.db, self.vk, self.tg = cfg, db, vk, tg
        self.prefix = prefix
        self.make_image, self.clock = make_image, clock
        self.enabled = bool(cfg.avatars and cfg.owner_tg_id)
        self._checked = {}
        self._pause_until = 0

    def set_name(self):
        return f'vk2tg_avatars_by_{self.tg.get_me()["username"]}'

    def emoji(self, vk_id):
        """custom_emoji_id аватарки или None."""
        if not self.enabled or not vk_id:
            return None
        saved = self._load(vk_id)
        now = self.clock()
        if (saved and now - self._checked.get(vk_id, 0) < CHECK_TTL) or now < self._pause_until:
            return saved and saved['emoji']
        try:
            got = self._refresh(vk_id, saved)
        except ImportError:
            log.warning('Pillow не установлен — аватарки выключены')
            self.enabled = False
            return None
        except Exception as e:
            log.warning('avatar %s: %s', vk_id, e if isinstance(e, TgError) else type(e).__name__)
            self._pause_until = now + RETRY_AFTER
            return saved and saved['emoji']
        self._checked[vk_id] = now
        return got

    def _load(self, vk_id):
        raw = self.db.get_state(f'{self.prefix}{vk_id}')
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def _refresh(self, vk_id, saved):
        info = self.vk.avatar(vk_id)
        if not info:
            if saved:   # фото убрали
                self.db.set_state(f'{self.prefix}{vk_id}', '')
            return None
        key, url = info
        if saved and saved.get('key') == key:
            return saved['emoji']
        image = self.make_image(self.vk.download(url, PHOTO_LIMIT))
        emoji, file_id = self._add(image)
        self.db.set_state(f'{self.prefix}{vk_id}', json.dumps({'key': key, 'emoji': emoji, 'file': file_id}))
        log.info('avatar %s: %s', vk_id, 'updated' if saved else 'added')
        return emoji

    def _add(self, image):
        name = self.set_name()
        try:
            count = len(self.tg.get_sticker_set(name)['stickers'])
        except TgError as e:
            if 'STICKERSET_INVALID' not in e.description:
                raise
            count = None
        if count is None:
            self.tg.create_emoji_set(self.cfg.owner_tg_id, name, 'Аватарки (vk2tg)', image)
        elif count >= SET_LIMIT:
            raise RuntimeError('набор эмодзи заполнен')
        else:
            self.tg.add_emoji(self.cfg.owner_tg_id, name, image)
        last = self.tg.get_sticker_set(name)['stickers'][-1]
        return last['custom_emoji_id'], last['file_id']
