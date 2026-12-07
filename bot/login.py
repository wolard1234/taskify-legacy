import asyncio
import logging
from contextlib import closing
from html import escape
from io import BytesIO
from sqlite3 import Error as DatabaseError

from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message

from bot.navigation import back_to_menu_kb, respond
from database.access import issue_challenge
from database.db import get_connection
from services.avatars import MAX_PHOTO_BYTES, store_photo, thumbnail
from settings import web_origin


async def send_login(target: Message | CallbackQuery, user_id: int, next_path: str = "/"):
    challenge = issue_challenge(user_id, next_path)
    if challenge is None:
        await respond(target, "Вход недоступен. Если доступ подтверждён, повтори через минуту.", reply_markup=back_to_menu_kb())
    else:
        link = escape(f"{web_origin()}/login#challenge={challenge}", quote=True)
        await respond(target, f'<a href="{link}">Войти в веб-панель</a>\n\n'
                      "Подтверди вход на странице. Одноразовая ссылка действует 5 минут. Не пересылай её.",
                      parse_mode="HTML", disable_web_page_preview=True, reply_markup=back_to_menu_kb())
    if isinstance(target, CallbackQuery):
        await target.answer()
    if challenge is not None:
        try:
            await asyncio.wait_for(sync_telegram_photo(target.bot, user_id, target.from_user.id), timeout=4)
        except (TelegramAPIError, TimeoutError, DatabaseError, ValueError, OverflowError, OSError):
            logging.getLogger(__name__).warning("profile_photo status=failed source=telegram")


async def sync_telegram_photo(bot, user_id, telegram_id):
    photos = (await bot.get_user_profile_photos(telegram_id, limit=1)).photos
    with closing(get_connection()) as conn:
        existing = conn.execute("SELECT remote_id FROM profile_photos WHERE user_id=? AND source='telegram'", (user_id,)).fetchone()
    if not photos:
        if existing:
            store_photo(user_id, "telegram", None)
        return
    candidates = [photo for photo in photos[0] if photo.file_size is None or photo.file_size <= MAX_PHOTO_BYTES]
    if not candidates:
        return
    selected = min(candidates, key=lambda photo: (min(photo.width, photo.height) < 256, abs(min(photo.width, photo.height) - 256)))
    if existing and existing[0] == selected.file_unique_id:
        return
    data = BytesIO()
    await bot.download(selected, destination=data, timeout=3)
    content = await asyncio.to_thread(thumbnail, data)
    store_photo(user_id, "telegram", content, selected.file_unique_id)
