import re
from html import escape

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.login import send_login
from bot.navigation import back_to_menu_kb, respond
from database.db import (
    get_board, get_task, get_or_create_user, get_registration_departments,
    record_telegram_message, register_user,
)
from services.organization import department_reports, employee_scope

router = Router()
ROLES = {"employee": "Сотрудник", "lead": "Лид отдела", "admin": "Администратор", "director": "Руководитель ЦККО"}


class Registration(StatesGroup):
    full_name = State()


def main_menu_kb(user: dict) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="📋 Мои задачи",   callback_data="menu:list"),
            InlineKeyboardButton(text="➕ Добавить",      callback_data="menu:add"),
        ],
        [
            InlineKeyboardButton(text="Все доступные",   callback_data="menu:all"),
            InlineKeyboardButton(text="📊 Статистика",   callback_data="menu:stats"),
        ],
        [
            InlineKeyboardButton(text="🌐 Веб-панель",   callback_data="menu:web"),
            InlineKeyboardButton(text="Мой профиль", callback_data="menu:profile"),
        ],
        [InlineKeyboardButton(text="Поставленные мной", callback_data="menu:set"),
         InlineKeyboardButton(text="Архив", callback_data="menu:arc")],
        [InlineKeyboardButton(text="Уведомления", callback_data="menu:notifications")],
        [InlineKeyboardButton(text="Мой учёт времени", callback_data="menu:time")],
    ]
    scope = employee_scope(user["id"])
    if scope["role"] in ("admin", "director") or scope["leads"]:
        rows.append([InlineKeyboardButton(
            text="Все отделы" if scope["role"] in ("admin", "director") else "Мои отделы",
            callback_data="menu:departments",
        )])
        rows.append([InlineKeyboardButton(text="Статистика отдела", callback_data="menu:department-time")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_main_menu(message: Message, user: dict):
    await message.answer(
        f"Привет, <b>{escape(user['full_name'] or 'коллега')}</b>! 👋\n\n"
        "<b>ЦККО</b> — твой менеджер задач.\n"
        "Выбери действие:",
        parse_mode="HTML",
        reply_markup=main_menu_kb(user),
    )


async def registration_gate(handler, event: Message | CallbackQuery, data: dict):
    message = event.message if isinstance(event, CallbackQuery) else event
    if message is None or message.chat.type != ChatType.PRIVATE or not event.from_user:
        if isinstance(event, CallbackQuery):
            await event.answer("Открой бота в личном чате.", show_alert=True)
        return

    if isinstance(event, Message):
        record_telegram_message(event.chat.id, event.message_id)

    actor = event.from_user
    user = get_or_create_user(actor.id, actor.username or "")
    if user["admission_status"] == "active":
        data["user"] = user
        return await handler(event, data)

    state: FSMContext = data["state"]
    if user["admission_status"] == "disabled" or (user["full_name"] and (
        user["department_id"] is not None or user["requested_department_id"] is not None
    )):
        await state.clear()
        notice = ("Доступ отключён. Обратись к администратору." if user["admission_status"] == "disabled"
                  else "Заявка отправлена. Дождись подтверждения администратора.")
        if isinstance(event, CallbackQuery):
            await event.answer(notice, show_alert=True)
        else:
            await message.answer(notice)
        return

    if isinstance(event, Message) and await state.get_state() == Registration.full_name.state:
        parts = (event.text or "").split()
        if not (parts and parts[0].partition("@")[0] == "/start"):
            full_name = " ".join(parts)
            if len(parts) < 2 or len(full_name) > 120 or not all(
                re.fullmatch(r"[^\W\d_]+(?:[-’'][^\W\d_]+)*", part) for part in parts
            ):
                await message.answer("Введи фамилию и имя, а также отчество, если есть. Например: Иванов Иван Иванович.")
                return
            selected = await state.get_data()
            if register_user(user["id"], selected["department_id"], full_name, legacy=selected.get("legacy", True)):
                await state.clear()
                await message.answer("Заявка отправлена. Дождись подтверждения администратора.")
                return
            await message.answer("Выбранный отдел больше недоступен. Выбери отдел заново.")

    departments = get_registration_departments()
    if isinstance(event, CallbackQuery):
        department = next((entry for entry in departments if event.data == registration_callback(entry)), None)
        if department:
            await state.set_data({"department_id": department["id"], "legacy": bool(department["legacy"])})
            await state.set_state(Registration.full_name)
            await event.answer()
            await respond(
                event,
                f"Отдел: <b>{escape(department['name'])}</b>\n\n"
                "Введи фамилию, имя и отчество (если есть) одним сообщением.",
                parse_mode="HTML",
            )
            return
        if await state.get_state() == Registration.full_name.state and not (event.data or "").startswith("reg:"):
            await event.answer("Сначала введи ФИО, чтобы закончить регистрацию.", show_alert=True)
            return
        await event.answer("Сначала выбери доступный отдел.")

    await state.clear()
    if not departments:
        await respond(event, "Отделы ещё не настроены. Обратись к администратору и попробуй /start позже.")
        return
    await respond(event, "Чтобы начать работу, выбери свой отдел:", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=entry["name"], callback_data=registration_callback(entry))]
                         for entry in departments],
    ))


def registration_callback(entry):
    return f"reg:{'department' if entry['legacy'] else 'organization'}:{entry['id']}"


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, user: dict, command: CommandObject):
    await state.clear()
    if target := re.fullmatch(r"(web_task_|task_)([1-9][0-9]{0,18})(?:_(attachments|comments|subtasks|checklists))?", command.args or ""):
        task_id = int(target[2])
        task = get_task(task_id, user["id"]) if task_id < 2**63 else None
        if task is None:
            await message.answer("Задача недоступна.", reply_markup=back_to_menu_kb())
        elif target[1] == "web_task_":
            section = f"?section={target[3]}" if target[3] else ""
            await send_login(message, user["id"], f"/tasks/{task_id}{section}")
        else:
            await message.answer(f"Задача #{task_id}", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Открыть задачу", callback_data=f"task:view:{task_id}")],
                *back_to_menu_kb().inline_keyboard,
            ]))
        return
    if target := re.fullmatch(r"web_board_([1-9][0-9]{0,17})", command.args or ""):
        board_id = int(target[1])
        if get_board(board_id, user["id"]):
            await send_login(message, user["id"], f"/?board_id={board_id}")
        else:
            await message.answer("Доска недоступна.", reply_markup=back_to_menu_kb())
        return
    if target := re.fullmatch(r"web_report_([0-9]{4}-[0-9]{2}-[0-9]{2})_([0-9]{4}-[0-9]{2}-[0-9]{2})", command.args or ""):
        scope = employee_scope(user["id"])
        if scope["role"] in ("admin", "director") or scope["leads"]:
            await send_login(message, user["id"], f"/analytics?scope=team&from={target[1]}&to={target[2]}")
        else:
            await message.answer("Отчёт недоступен.", reply_markup=back_to_menu_kb())
        return
    await send_main_menu(message, user)


@router.callback_query(F.data == "menu:main")
async def cb_menu_main(call: CallbackQuery, state: FSMContext, user: dict):
    await state.clear()
    await respond(call, "Выбери действие:", reply_markup=main_menu_kb(user))
    await call.answer()


@router.callback_query(F.data == "menu:profile")
async def cb_menu_profile(call: CallbackQuery, user: dict):
    scope = employee_scope(user["id"])
    departments = scope["departments"]
    if departments:
        department = ", ".join(entry["name"] + (" (основной)" if entry["is_primary"] else "") for entry in departments)
    else:
        department = next((entry["name"] for entry in get_registration_departments()
                           if entry["legacy"] and entry["id"] == user["department_id"]), "Недоступен")
    role = "lead" if scope["role"] == "employee" and scope["leads"] else scope["role"]
    await respond(
        call,
        f"<b>Мой профиль</b>\n\nФИО: {escape(user['full_name'])}\n"
        f"Отделы: {escape(department)}\nРоль: {ROLES.get(role, 'Недоступна')}",
        parse_mode="HTML",
        reply_markup=back_to_menu_kb(),
    )
    await call.answer()


@router.callback_query(F.data == "menu:departments")
async def cb_menu_departments(call: CallbackQuery, user: dict):
    scope = employee_scope(user["id"])
    if not (scope["role"] in ("admin", "director") or scope["leads"]):
        await call.answer("Раздел доступен лидам и администраторам.", show_alert=True)
        return
    lines = []
    for entry in department_reports(user["id"]):
        lines.append(f"<b>{escape(entry['name'])}</b>: активных — {entry['total'] - entry['done']}, готово — {entry['done']}. "
                     f"Из них подзадач: {entry['subtasks']}, готово — {entry['subtasks_done']}.")
    await respond(
        call,
        "\n".join(lines) if lines else "Отделы ещё не настроены.",
        parse_mode="HTML",
        reply_markup=back_to_menu_kb(),
    )
    await call.answer()


@router.callback_query(F.data.startswith("reg:"))
async def cb_registration_finished(call: CallbackQuery):
    await call.answer("Регистрация уже завершена.")
