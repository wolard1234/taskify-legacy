from html import escape

from aiogram.types import CallbackQuery, Message

from bot.navigation import back_to_menu_kb, respond
from database.access import issue_challenge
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
