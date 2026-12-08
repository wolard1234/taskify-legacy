import re
from html import escape
from secrets import token_hex

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.formatting import DATE_FORMAT
from bot.navigation import back_to_menu_kb, respond
from database.db import TaskConflict, get_task
from services.deadlines import work_now
from services.effort import minutes_label, work_date, write_time
from services.reports import week_bounds, workload
from settings import web_origin

router = Router()


class TimeEntry(StatesGroup):
    date = State()
    minutes = State()
    confirm = State()


@router.callback_query(F.data.regexp(r"^effort:new:[0-9a-f]{1,16}:[0-9a-f]{1,16}$"))
async def start_time(call: CallbackQuery, user: dict, state: FSMContext):
    task_id, version = (int(value, 16) for value in call.data.split(":")[2:])
    task = get_task(task_id, user["id"]) if 0 < task_id < 2**63 else None
    if not task or not task["can_log"] or task["version"] != version:
        await call.answer("Задача или версия недоступна. Откройте актуальную карточку.", show_alert=True)
        return
    key = token_hex(8)
    await state.set_data({"task_id": task_id, "version": version, "key": key})
    await state.set_state(TimeEntry.date)
    await call.answer()
    await respond(call, f"CKKO-{task_id}. Введите дату работы: <code>{DATE_FORMAT}</code> или выберите «Сегодня».",
                  parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                      [InlineKeyboardButton(text="Сегодня", callback_data=f"effort:today:{key}")],
                      *back_to_menu_kb().inline_keyboard,
                  ]))


@router.callback_query(TimeEntry.date, F.data.regexp(r"^effort:today:[0-9a-f]{16}$"))
async def time_today(call: CallbackQuery, state: FSMContext):
    if call.data.rsplit(":", 1)[-1] != (await state.get_data()).get("key"):
        await call.answer("Эта кнопка относится к другой записи. Вернитесь к текущему вводу.", show_alert=True)
        return
    await call.answer()
    await set_time_date(call, state, work_now().date().isoformat())


@router.message(TimeEntry.date, F.text, ~F.text.startswith("/"))
async def time_date(message: Message, state: FSMContext):
    today = work_now().date()
    text = message.text.strip().casefold()
    try:
        day = today if text == "сегодня" else work_date(text)
        if day > today:
            raise ValueError
    except ValueError:
        await message.answer(f"Введите не будущую дату: {DATE_FORMAT} или «сегодня».")
        return
    await set_time_date(message, state, day.isoformat())


async def set_time_date(target: Message | CallbackQuery, state: FSMContext, day: str):
    await state.update_data(work_date=day)
    await state.set_state(TimeEntry.minutes)
    await respond(target, "Введите время в формате Ч:ММ (например 1:30) или целые минуты (90).", reply_markup=back_to_menu_kb())


@router.message(TimeEntry.minutes, F.text, ~F.text.startswith("/"))
async def time_minutes(message: Message, state: FSMContext):
    text = message.text.strip()
    clock = re.fullmatch(r"([0-9]{1,2}):([0-5][0-9])", text)
    duration = int(clock[1]) * 60 + int(clock[2]) if clock else int(text) if re.fullmatch(r"[0-9]{1,4}", text) else 0
    if not 0 < duration <= 1440:
        await message.answer("Укажите от 1 минуты до 24 часов.")
        return
    draft = await state.update_data(duration_minutes=duration)
    await state.set_state(TimeEntry.confirm)
    await respond(message, f"<b>Подтвердите запись</b>\nCKKO-{draft['task_id']} · {draft['work_date']} · {minutes_label(duration)}",
                  parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                      [InlineKeyboardButton(text="Подтвердить", callback_data=f"effort:save:{draft['key']}")],
                      [InlineKeyboardButton(text="Отмена", callback_data=f"effort:cancel:{draft['key']}")],
                  ]))


@router.callback_query(F.data.regexp(r"^effort:(save|cancel):[0-9a-f]{16}$"))
async def confirm_time(call: CallbackQuery, user: dict, state: FSMContext):
    draft = await state.get_data()
    if await state.get_state() != TimeEntry.confirm.state or call.data.split(":")[2] != draft.get("key"):
        await call.answer("Подтверждение устарело или уже использовано.", show_alert=True)
        return
    task_id = draft["task_id"]
    if call.data.startswith("effort:cancel:"):
        await state.clear()
        await call.answer("Запись отменена.")
        await respond(call, "Ничего не записано.", reply_markup=back_to_menu_kb())
        return
    try:
        result = write_time(user["id"], task_id=task_id, version=draft["version"], request_key=draft["key"], source="telegram",
                            data={key: draft[key] for key in ("work_date", "duration_minutes")})
    except (PermissionError, TaskConflict, ValueError):
        await state.clear()
        await call.answer("Не записано. Откройте актуальную задачу и повторите.", show_alert=True)
        return
    await state.clear()
    await call.answer("Время записано")
    await respond(call, f"Записано: {minutes_label(result['entry']['duration_minutes'])} · {result['entry']['work_date']}.",
                  reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="К задаче", callback_data=f"task:view:{task_id}")],
                                                                     *back_to_menu_kb().inline_keyboard]))


@router.callback_query(F.data.in_({"menu:time", "menu:department-time"}))
@router.message(Command("time"))
async def time_summary(target: Message | CallbackQuery, user: dict, state: FSMContext):
    await state.clear()
    team = isinstance(target, CallbackQuery) and target.data == "menu:department-time"
    start, end = week_bounds(work_now().date())
    try:
        report = workload(user["id"], start=start, end=end, scope="team" if team else "mine", details=not team, limit=8)
    except PermissionError:
        if isinstance(target, CallbackQuery):
            await target.answer("Сводка недоступна.", show_alert=True)
        return
    title = "Статистика отдела" if team else "Мой учёт времени"
    text = f"<b>{title}</b> · {start:%d.%m}–{end:%d.%m}\n{report_line(report['summary'])}"
    rows = []
    if team:
        text += "\n" + "\n".join(f"{escape(group['name'][:50])}: {report_line(group)}" for group in report["groups"]["department"][:8])
    else:
        for task in (task for task in report["tasks"] if task["fact_minutes"] or task["planned_minutes"]):
            text += f"\nCKKO-{task['id']} · {minutes_label(task['planned_minutes'])} / {minutes_label(task['fact_minutes'])}"
            rows.append([InlineKeyboardButton(text=f"CKKO-{task['id']}", callback_data=f"task:view:{task['id']}")])
    origin = web_origin()
    if origin.startswith("https://"):
        rows.append([InlineKeyboardButton(text="Полный отчёт", url=f"{origin}/{'analytics?scope=team' if team else 'workload?scope=mine'}")])
    await respond(target, text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[*rows, *back_to_menu_kb().inline_keyboard]))
    if isinstance(target, CallbackQuery):
        await target.answer()


def report_line(summary):
    load = f"{summary['load_pct']}%" if summary["load_pct"] is not None else "нет доступного ресурса" if summary["planned_minutes"] else "нет рабочих часов"
    return (f"План {minutes_label(summary['planned_minutes'])} · факт {minutes_label(summary['fact_minutes'])} · "
            f"ёмкость {minutes_label(summary['capacity_minutes'])} · загрузка {load} · "
            f"просрочено сейчас {summary['overdue']} · завершено {summary['completed']} · оценены {summary['complete']}/{summary['estimate_total']}"
            + (f" · перегрузка: {summary['overloaded_people']} чел." if summary.get("overloaded_people") else ""))
