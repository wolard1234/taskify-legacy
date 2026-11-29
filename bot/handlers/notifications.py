from contextlib import closing
from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.navigation import back_to_menu_kb, respond
from database.db import get_connection
from services.notifications import CATEGORIES, preferences


router = Router()


class NotificationSettings(StatesGroup):
    quiet = State()


def settings_panel(settings):
    rows = [[InlineKeyboardButton(text=f"{'✓' if settings['enabled'][key] else '✗'} {label}",
        callback_data=f"notify:{key}")] for key, label in CATEGORIES.items()]
    rows += [[InlineKeyboardButton(text="Тихие часы и часовой пояс", callback_data="notify:quiet")], *back_to_menu_kb().inline_keyboard]
    hours = f"{settings['quiet_start']}–{settings['quiet_end']}" if settings["quiet_start"] is not None else "выключены"
    return f"<b>Уведомления</b>\nТихие часы: {hours} · {escape(settings['timezone'])}", InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.in_({"menu:notifications", *[f"notify:{key}" for key in CATEGORIES]}))
async def notification_settings(call: CallbackQuery, user: dict, state: FSMContext):
    await state.clear()
    with closing(get_connection()) as conn, conn:
        key = call.data.split(":")[1]
        if key in CATEGORIES:
            conn.execute("BEGIN IMMEDIATE")
        settings = preferences(conn, user["id"])
        if key in CATEGORIES:
            settings = preferences(conn, user["id"], {"enabled": {key: not settings["enabled"][key]}})
    text, keyboard = settings_panel(settings)
    await call.answer()
    await respond(call, text, reply_markup=keyboard)


@router.callback_query(F.data == "notify:quiet")
async def edit_quiet_hours(call: CallbackQuery, state: FSMContext):
    await state.set_state(NotificationSettings.quiet)
    await call.answer()
    await respond(call, "Введите часовой пояс и тихие часы: <code>Europe/Moscow 22:00 08:00</code>\n"
                  "Чтобы отключить тихие часы: <code>Europe/Moscow off</code>.", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Отмена", callback_data="menu:notifications")]]))


@router.message(NotificationSettings.quiet, F.text, ~F.text.startswith("/"))
async def save_quiet_hours(message: Message, user: dict, state: FSMContext):
    parts = message.text.split()
    if len(parts) == 3 or (len(parts) == 2 and parts[1] == "off"):
        zone, start, end = parts if len(parts) == 3 else (parts[0], None, None)
        try:
            with closing(get_connection()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                settings = preferences(conn, user["id"], {"timezone": zone, "quiet_start": start, "quiet_end": end})
        except ValueError:
            pass
        else:
            await state.clear()
            text, keyboard = settings_panel(settings)
            await respond(message, text, reply_markup=keyboard)
            return
    await message.answer("Проверьте формат: Europe/Moscow 22:00 08:00.")
