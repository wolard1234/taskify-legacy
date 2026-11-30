import sys, os
from datetime import datetime, timedelta
from html import escape
from itertools import groupby
from uuid import uuid4
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from aiogram import Router, F
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton,
)
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from bot.formatting import attachment_summary
from bot.login import send_login
from bot.navigation import back_to_menu_kb, respond
from settings import web_origin
from database.db import (
    get_or_create_user, get_or_create_default_board,
    list_tasks,
    add_task, get_columns, move_task, update_task, TaskConflict, OpenSubtasks, get_stats, get_task,
    get_boards, get_tags,
)
from services.attachments import list_attachments
from services.deadlines import DUE_LABELS, deadline_end, work_now
from services.effort import minutes_label

router = Router()

PRIO_LABELS = {"low": "🟢 Низкий", "medium": "🟡 Средний", "high": "🔴 Высокий"}
PRIO_ORDER  = ["low", "medium", "high"]
TAG_PROMPT = "🏷 Выбери теги (можно несколько):"


def _parse_deadline(text: str | None) -> str | None:
    """Accept DD-MM-YYYY or DD-MM-YYYY HH:MM, return ISO 'YYYY-MM-DD HH:MM' or None."""
    if not text:
        return None
    import re
    m = re.match(r"^(\d{2})-(\d{2})-(\d{4})(?:\s+(\d{2}:\d{2}))?$", text.strip())
    if not m:
        return None
    day, month, year, time = m.group(1), m.group(2), m.group(3), m.group(4)
    value = f"{year}-{month}-{day} {time}" if time else f"{year}-{month}-{day}"
    fmt = "%Y-%m-%d %H:%M" if time else "%Y-%m-%d"
    try:
        return value if datetime.strptime(value, fmt).strftime(fmt) == value else None
    except ValueError:
        return None


def _fmt_dl_display(iso: str | None) -> str:
    """'YYYY-MM-DD HH:MM' → 'DD.MM.YYYY HH:MM'"""
    if not iso:
        return ""
    import re
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:\s+(\d{2}:\d{2}))?", deadline_end(iso))
    if not m:
        return iso
    y, mo, d, t = m.group(1), m.group(2), m.group(3), m.group(4)
    return f"{d}.{mo}.{y} {t}" if t else f"{d}.{mo}.{y}"


# ── FSM states ────────────────────────────────────────────────────────────────
class AddTask(StatesGroup):
    waiting_board    = State()
    waiting_title    = State()
    waiting_priority = State()
    waiting_deadline = State()
    waiting_tags     = State()


# ── Keyboards ─────────────────────────────────────────────────────────────────
def prio_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🟢 Низкий",   callback_data="prio:low"),
            InlineKeyboardButton(text="🟡 Средний",  callback_data="prio:medium"),
            InlineKeyboardButton(text="🔴 Высокий",  callback_data="prio:high"),
        ],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="prio:cancel")],
    ])


def deadline_kb() -> InlineKeyboardMarkup:
    today = work_now().date()
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{label} · {day:%d.%m} 23:59", callback_data=f"dl:{day.isoformat()}")]
        for label, delta in (("Сегодня", 0), ("Завтра", 1), ("Через неделю", 7))
        for day in [today + timedelta(days=delta)]
    ] + [
        [InlineKeyboardButton(text="⏭ Пропустить (без дедлайна)", callback_data="dl:skip")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="dl:cancel")],
    ])


def tags_kb(user_id: int, selected_ids: list[int] = None) -> InlineKeyboardMarkup:
    """Build inline keyboard for tag selection. Selected tags shown with checkmark."""
    selected_ids = selected_ids or []
    all_tags = get_tags(user_id)
    rows = []
    for t in all_tags:
        prefix = "✅ " if t["id"] in selected_ids else ""
        rows.append([InlineKeyboardButton(
            text=f"{prefix}🏷 {t['name']}",
            callback_data=f"tag:toggle:{t['id']}"
        )])
    rows.append([InlineKeyboardButton(text="✅ Готово — сохранить", callback_data="tag:done")])
    rows.append([InlineKeyboardButton(text="⏭ Пропустить (без тегов)", callback_data="tag:skip")])
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="tag:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def task_actions_kb(task: dict, next_column: dict | None, source: str) -> InlineKeyboardMarkup:
    kb = []
    if next_column is not None:
        move = f"task:m:{task['id']:x}:{next_column['id']:x}:{task['version']:x}"
        if source and len(move) + len(source) < 64:
            move += f":{source}"
        kb.append([InlineKeyboardButton(
            text=next_column["name"], callback_data=move,
        )])
    unread = f" ({task['unread_comments']} новых)" if task["unread_comments"] else ""
    kb.append([InlineKeyboardButton(text=f"Комментарии{unread}", callback_data=f"comments:l:{task['id']:x}")])
    if task["can_log"]:
        kb.append([InlineKeyboardButton(text="Внести время", callback_data=f"effort:new:{task['id']:x}:{task['version']:x}")])
    if task["has_checklists"]:
        kb.append([InlineKeyboardButton(text="Чек-листы", callback_data=f"cl:v:{task['id']:x}")])
    footer = []
    if task["can_archive"]:
        action, label = ("r", "Восстановить") if task["archived_at"] else ("a", "В архив")
        footer.append(InlineKeyboardButton(text=label, callback_data=f"task:{action}:{task['id']:x}:{task['version']:x}"))
    origin = web_origin()
    if origin.startswith("https://"):
        kb.append([InlineKeyboardButton(text="Открыть в вебе", url=f"{origin}/tasks/{task['id']}")])
    footer.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"menu:{source or 'list'}"))
    kb.append(footer)
    kb.extend(back_to_menu_kb().inline_keyboard)
    return InlineKeyboardMarkup(inline_keyboard=kb)


# ── Helpers ───────────────────────────────────────────────────────────────────
def _fmt_short(t: dict) -> str:
    prio = PRIO_LABELS.get(t.get("priority", "medium"), "")
    dl   = f" 📅 {_fmt_dl_display(t['deadline'])} · {DUE_LABELS[t['deadline_status']]}" if t.get("deadline") else ""
    title = t["title"]
    if len(title) > 120:
        title = title[:119] + "…"
    unread = f" · {t['unread_comments']} нов." if t["unread_comments"] else ""
    child = "↳ " if t["parent_task_id"] is not None else ""
    assigned = t["assignees"]
    people = f" · {escape(assigned[0]['name'][:45])}" if assigned else " · Без исполнителя"
    if len(assigned) > 1:
        people += f" +{len(assigned) - 1}"
    return f"{child}<code>CKKO-{t['id']}</code> <b>{escape(title)}</b> {prio}{dl}{unread}{people}"


def _fmt_full(t: dict) -> str:
    prio = PRIO_LABELS.get(t.get("priority", "medium"), "")
    tags = t.get("tags", [])
    tag_str = ""
    if tags:
        tag_str = "\n🏷 " + ", ".join(escape(tg["name"][:35]) for tg in tags[:6])
        if len(tags) > 6:
            tag_str += f" +{len(tags) - 6}"
    dl   = f"\n📅 {_fmt_dl_display(t['deadline'])} · {DUE_LABELS[t['deadline_status']]}" if t.get("deadline") else "\nБез срока"
    board = f"\n📋 Доска: <b>{escape(t['board_name'][:75])}</b>" if t["board_name"] else ""
    col  = f"\n📂 {escape(t['col_name'][:75])}" if t.get("col_name") else ""
    assignees = t["assignees"]
    people = f"\nОсновной: {escape(assignees[0]['name'][:40])}" if assignees else "\nБез исполнителя"
    if len(assignees) > 1:
        people += "\nСоисполнители: " + ", ".join(escape(a["name"][:40]) for a in assignees[1:6])
        if len(assignees) > 6:
            people += f" +{len(assignees) - 6}"
    progress = "".join(f"\n{label}: {t[key + '_done']}/{t[key + '_total']}" for label, key in
                       (("Чек-листы", "checklist"), ("Подзадачи", "subtask")) if t[key + "_total"])
    title = t["title"] if len(t["title"]) <= 240 else t["title"][:239] + "…"
    desc = "\n\n" + escape(t["description"][:560]) + ("…" if len(t["description"]) > 560 else "") if t["description"] else ""
    archived = " · В архиве" if t["archived_at"] else ""
    discussion = f"\nКомментарии: {t['comment_count']} · новых: {t['unread_comments']}" if t["comment_count"] else ""
    effort = f"\nПлан: {minutes_label(t['planned_minutes'])} · факт: {minutes_label(t['fact_minutes'])}"
    if t["estimate_state"] == "partial":
        effort += " · оценка частичная"
    if t["subtask_total"]:
        effort += f"\nС подзадачами: {minutes_label(t['rollup_planned_minutes'])} / {minutes_label(t['rollup_fact_minutes'])}"
    return f"<code>CKKO-{t['id']}</code>{archived} <b>{escape(title)}</b>\n{prio}{tag_str}{dl}{board}{col}{people}{progress}{discussion}{effort}{desc}"


def _parse_add(text: str):
    parts = [p.strip() for p in text.split("|")]
    title    = parts[0] if parts else ""
    priority = parts[1].lower() if len(parts) > 1 else "medium"
    deadline_raw = parts[2] if len(parts) > 2 else None
    if priority not in ("low", "medium", "high"):
        priority = "medium"
    deadline_iso = _parse_deadline(deadline_raw) if deadline_raw else None
    return title, priority, deadline_iso


# ── /add command (legacy shortcut with pipe syntax) ───────────────────────────
@router.message(Command("add"))
async def cmd_add(message: Message, state: FSMContext):
    raw = message.text.split(maxsplit=1)
    if len(raw) >= 2 and raw[1].strip():
        # direct add with pipe format
        user  = get_or_create_user(message.from_user.id, message.from_user.username or "")
        board = get_or_create_default_board(user["id"])
        title, priority, deadline = _parse_add(raw[1])
        if not title:
            await message.answer("Название задачи не может быть пустым.")
            return
        if len(raw[1].split("|")) >= 3 and raw[1].split("|")[2].strip() and deadline is None:
            await message.answer("Проверьте дедлайн: ДД-ММ-ГГГГ или ДД-ММ-ГГГГ ЧЧ:ММ.")
            return
        try:
            task = add_task(user["id"], board["id"], None, title, priority=priority, deadline=deadline,
                            source_kind="telegram", request_key=f"telegram_message_{message.message_id}")
        except (ValueError, PermissionError):
            await message.answer("Не удалось добавить задачу. Проверьте длину названия, срок и доступ к доске.")
            return
        dl_text = f"\n📅 {_fmt_dl_display(deadline)}" if deadline else ""
        await message.answer(
            f"✅ Задача добавлена! <code>CKKO-{task['id']}</code>\n"
            f"<b>{escape(title)}</b>\n"
            f"Приоритет: {PRIO_LABELS.get(priority, '')}{dl_text}\n"
            f"📋 Доска: <b>{escape(board['name'])}</b>",
            parse_mode="HTML",
            reply_markup=back_to_menu_kb(),
        )
    else:
        # start FSM flow — show board selection first
        await state.set_data({"request_key": "telegram_wizard_" + uuid4().hex})
        user   = get_or_create_user(message.from_user.id, message.from_user.username or "")
        boards = get_boards(user["id"])
        if not boards:
            board = get_or_create_default_board(user["id"])
            boards = [board]
        if len(boards) == 1:
            await state.update_data(board_id=boards[0]["id"], board_name=boards[0]["name"])
            await state.set_state(AddTask.waiting_title)
            await message.answer(
                f"📋 Доска: <b>{escape(boards[0]['name'])}</b>\n\n✏️ Введи название задачи:",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel")]
                ]),
            )
        else:
            await state.set_state(AddTask.waiting_board)
            kb_rows = [[InlineKeyboardButton(
                text=f"📋 {b['name']}",
                callback_data=f"addboard:{b['id']}"
            )] for b in boards]
            kb_rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel")])
            await message.answer(
                "✏️ <b>Новая задача</b>\n\nВыбери доску:",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
            )


# ── Menu callbacks ─────────────────────────────────────────────────────────────
@router.callback_query(F.data == "menu:add")
async def cb_menu_add(call: CallbackQuery, state: FSMContext):
    await state.set_data({"request_key": "telegram_wizard_" + uuid4().hex})
    user   = get_or_create_user(call.from_user.id, call.from_user.username or "")
    boards = get_boards(user["id"])
    if not boards:
        # auto-create default board and skip selection
        board = get_or_create_default_board(user["id"])
        await state.update_data(board_id=board["id"], board_name=board["name"])
        await state.set_state(AddTask.waiting_title)
        await respond(
            call,
            f"📋 Доска: <b>{escape(board['name'])}</b>\n\n✏️ Введи название задачи:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel")]
            ]),
        )
    elif len(boards) == 1:
        # single board — skip selection
        await state.update_data(board_id=boards[0]["id"], board_name=boards[0]["name"])
        await state.set_state(AddTask.waiting_title)
        await respond(
            call,
            f"📋 Доска: <b>{escape(boards[0]['name'])}</b>\n\n✏️ Введи название задачи:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel")]
            ]),
        )
    else:
        await state.set_state(AddTask.waiting_board)
        kb_rows = [[InlineKeyboardButton(
            text=f"📋 {b['name']}",
            callback_data=f"addboard:{b['id']}"
        )] for b in boards]
        kb_rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel")])
        await respond(
            call,
            "✏️ <b>Новая задача</b>\n\nВыбери доску:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
        )
    await call.answer()


TASK_LIST_MENU = r"(?:list|all|set|arc)"
TASK_LIST_PAGE = r"[0-9]{1,9}(?::[aod][almh][mpc]?)?"


@router.callback_query(F.data.regexp(rf"^menu:{TASK_LIST_MENU}(?::{TASK_LIST_PAGE})?$"))
async def cb_menu_tasks(call: CallbackQuery, user: dict):
    _, kind, *parts = call.data.split(":")
    await show_task_list(call, user["id"], kind, int(parts[0]) if parts else 0, parts[1] if len(parts) == 2 else None)
    await call.answer()


async def show_task_list(target: Message | CallbackQuery, user_id: int, kind: str, page: int, selection=None):
    default = "oa" if kind == "list" else "aa"
    status, priority, *estimate = selection or default
    estimate = estimate[0] if estimate else ""
    page_size = 8
    visible, total, offset, _ = list_tasks(user_id, scope={"list": "mine", "set": "assigned_by", "all": "all", "arc": "all"}[kind],
        archived=kind == "arc", status={"a": None, "o": 0, "d": 1}[status], priority={"a": None, "l": "low", "m": "medium", "h": "high"}[priority],
        estimate_state={"": None, "m": "missing", "p": "partial", "c": "complete"}[estimate],
        sort="position", limit=page_size, offset=page * page_size, counted=True)
    last_page = (total - 1) // page_size
    page = offset // page_size
    suffix = f":{selection}" if selection and selection != default else ""
    lines = ["<b>" + {"list": "Мои задачи", "set": "Поставленные мной", "all": "Все доступные задачи", "arc": "Архив"}[kind] + "</b>"]
    if not visible:
        lines.append("Тебе не назначено активных задач." if not selection and kind == "list" else "Задач по этим условиям нет.")
    for (_, board_name), board_tasks in groupby(visible, key=lambda t: (t["board_id"], t["board_name"])):
        lines.append(f"<b>📋 {escape((board_name or 'Без доски')[:60])}:</b>")
        for (_, column_name), column_tasks in groupby(board_tasks, key=lambda t: (t["column_id"], t["col_name"])):
            lines.append(f"📂 {escape((column_name or 'Без столбца')[:60])}")
            lines.extend(_fmt_short(task) for task in column_tasks)
        lines.append("")

    rows = [[InlineKeyboardButton(
        text=f"CKKO-{task['id']} {task['title'][:32]}",
        callback_data=f"task:view:{task['id']}:{kind}:{page}{suffix}",
    )] for task in visible]
    rows.extend([
        [InlineKeyboardButton(text=("✓ " if status == value else "") + label, callback_data=f"menu:{kind}:0:{value}{priority}{estimate}")
         for value, label in (("a", "Все"), ("o", "Активные"), ("d", "Готовые"))],
        [InlineKeyboardButton(text=("✓ " if priority == value else "") + label, callback_data=f"menu:{kind}:0:{status}{value}{estimate}")
         for value, label in (("a", "Любой"), ("h", "Высокий"), ("m", "Средний"), ("l", "Низкий"))],
        [InlineKeyboardButton(text=("✓ " if estimate == value else "") + label, callback_data=f"menu:{kind}:0:{status}{priority}{value}")
         for value, label in (("", "Все оценки"), ("m", "Без оценки"), ("p", "Частичные"))],
    ])
    if last_page > 0:
        lines.append(f"Страница {page + 1} из {last_page + 1}")
        rows.append([
            InlineKeyboardButton(text=label, callback_data=f"menu:{kind}:{destination}{suffix}")
            for label, destination in (("⬅️ Предыдущая", page - 1), ("Следующая ➡️", page + 1))
            if 0 <= destination <= last_page
        ])
    rows.extend(back_to_menu_kb().inline_keyboard)
    await respond(
        target,
        "\n".join(lines).strip(),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data == "menu:stats")
async def cb_menu_stats(call: CallbackQuery):
    user = get_or_create_user(call.from_user.id, call.from_user.username or "")
    s = get_stats(user["id"])
    await respond(
        call,
        "<b>📊 Статистика:</b>\n\n"
        f"К выполнению:  <b>{s['todo']}</b>\n"
        f"В процессе:    <b>{s['in_progress']}</b>\n"
        f"Готово:        <b>{s['done']}</b>\n"
        f"Всего:         <b>{s['total']}</b>",
        parse_mode="HTML",
        reply_markup=back_to_menu_kb(),
    )
    await call.answer()


@router.callback_query(F.data == "menu:web")
async def cb_menu_web(call: CallbackQuery, user: dict):
    await send_login(call, user["id"])


# ── Task view / actions ────────────────────────────────────────────────────────
@router.callback_query(F.data.regexp(rf"^task:(?:(?:view|doing|done|delete):[0-9]{{1,19}}|move:[0-9]{{1,19}}:[0-9]{{1,19}}|m:[0-9a-f]{{1,16}}:[0-9a-f]{{1,16}}:[0-9a-f]{{1,16}})(?::{TASK_LIST_MENU}:{TASK_LIST_PAGE})?$"))
async def cb_task_view(call: CallbackQuery, user: dict):
    _, action, *ids = call.data.split(":")
    id_count = {"m": 3, "move": 2}.get(action, 1)
    task_id, *target = (int(value, 16 if action == "m" else 10) for value in ids[:id_count])
    source = ":".join(ids[id_count:])
    if task_id > 2**63 - 1 or any(column_id > 2**63 - 1 for column_id in target):
        await call.answer("Задача недоступна.", show_alert=True)
        return
    feedback = None
    try:
        moved = action == "m" and move_task(task_id, user["id"], target[0], version=target[1], source_kind="telegram")
    except OpenSubtasks as exc:
        feedback, moved = str(exc), False
    task = get_task(task_id, user["id"])
    if not task:
        await call.answer("Задача не найдена.", show_alert=True)
        return
    columns = get_columns(task["board_id"]) if task["can_transition"] else []
    next_index = next((i + 1 for i, column in enumerate(columns) if column["id"] == task["column_id"]), 0)
    next_column = columns[next_index] if next_index < len(columns) else None
    if moved and task["col_name"]:
        feedback = f"Задача перемещена в «{task['col_name']}»"
    elif action != "view" and feedback is None:
        feedback = "Следующий этап изменился." if next_column else "Следующего этапа нет."
    attachments = list_attachments(task_id, user["id"])
    if attachments is None:
        await call.answer("Задача не найдена.", show_alert=True)
        return
    await respond(
        call,
        _fmt_full(task) + attachment_summary(task_id, attachments, "attachments"),
        parse_mode="HTML",
        reply_markup=task_actions_kb(task, next_column, source),
    )
    await call.answer(feedback)


@router.callback_query(F.data.regexp(r"^task:[arx]:[0-9a-f]{1,16}:[0-9a-f]{1,16}$"))
async def cb_task_archive(call: CallbackQuery, user: dict):
    _, action, task_id, version = call.data.split(":")
    task_id, version = int(task_id, 16), int(version, 16)
    if not (0 < task_id < 2**63 and 0 < version < 2**63):
        await call.answer("Задача недоступна.", show_alert=True)
        return
    if action == "a":
        task = get_task(task_id, user["id"])
        if not task or not task["can_archive"] or task["archived_at"] or task["version"] != version:
            await call.answer("Задача недоступна или изменилась. Откройте её заново.", show_alert=True)
            return
        await respond(call, "Перенести задачу в архив? Она исчезнет с доски, но останется в истории и может быть восстановлена.",
                      reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                          [InlineKeyboardButton(text="Да, в архив", callback_data=f"task:x:{task_id:x}:{version:x}")],
                          [InlineKeyboardButton(text="Отмена", callback_data=f"task:view:{task_id}")],
                      ]))
        await call.answer()
        return
    try:
        task, _ = update_task(task_id, user["id"], {}, version=version, action="archive" if action == "x" else "restore", source_kind="telegram")
    except TaskConflict as exc:
        text = "Столбец недоступен. Откройте задачу в вебе и выберите столбец." if action == "r" and "столбец" in str(exc) else "Задача изменилась. Откройте её заново."
        await call.answer(text, show_alert=True)
        return
    if not task:
        await call.answer("Задача не найдена.", show_alert=True)
        return
    await respond(call, _fmt_full(task), parse_mode="HTML", reply_markup=task_actions_kb(task, None, ""))
    await call.answer("Задача в архиве." if action == "x" else "Задача восстановлена.")


# ── FSM: add task flow ─────────────────────────────────────────────────────────
@router.callback_query(F.data == "add:cancel")
async def cb_add_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await respond(call, "Добавление отменено.", reply_markup=back_to_menu_kb())
    await call.answer()


@router.callback_query(AddTask.waiting_board, F.data.startswith("addboard:"))
async def fsm_got_board(call: CallbackQuery, state: FSMContext):
    board_id = int(call.data.split(":")[1])
    user     = get_or_create_user(call.from_user.id, call.from_user.username or "")
    boards   = get_boards(user["id"])
    board    = next((b for b in boards if b["id"] == board_id), None)
    if not board:
        await call.answer("Доска не найдена.", show_alert=True)
        return
    await state.update_data(board_id=board["id"], board_name=board["name"])
    await state.set_state(AddTask.waiting_title)
    await respond(
        call,
        f"📋 Доска: <b>{escape(board['name'])}</b>\n\n✏️ Введи название задачи:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel")]
        ]),
    )
    await call.answer()


@router.message(AddTask.waiting_title)
async def fsm_got_title(message: Message, state: FSMContext):
    title = message.text.strip() if message.text else ""
    if not title:
        await message.answer("Название не может быть пустым. Попробуй снова:")
        return
    await state.update_data(title=title)
    await state.set_state(AddTask.waiting_priority)
    await message.answer(
        f"Задача: <b>{escape(title)}</b>\n\nВыбери приоритет:",
        parse_mode="HTML",
        reply_markup=prio_kb(),
    )


@router.callback_query(AddTask.waiting_priority, F.data.startswith("prio:"))
async def fsm_got_priority(call: CallbackQuery, state: FSMContext):
    prio = call.data.split(":")[1]
    if prio == "cancel":
        await state.clear()
        await respond(call, "Добавление отменено.", reply_markup=back_to_menu_kb())
        await call.answer()
        return
    await state.update_data(priority=prio)
    await state.set_state(AddTask.waiting_deadline)
    await respond(
        call,
        f"Приоритет: {PRIO_LABELS.get(prio, prio)}\n\n"
        "Введи дедлайн в формате <code>ДД-ММ-ГГГГ</code> или <code>ДД-ММ-ГГГГ ЧЧ:ММ</code>\n"
        "или нажми «Пропустить»:",
        parse_mode="HTML",
        reply_markup=deadline_kb(),
    )
    await call.answer()


@router.callback_query(AddTask.waiting_deadline, F.data == "dl:skip")
@router.callback_query(AddTask.waiting_deadline, F.data.regexp(r"^dl:[0-9]{4}-[0-9]{2}-[0-9]{2}$"))
async def fsm_deadline_skip(call: CallbackQuery, state: FSMContext):
    value = call.data.split(":")[1]
    deadline = value if value != "skip" else None
    await state.update_data(deadline=deadline)
    user = get_or_create_user(call.from_user.id, call.from_user.username or "")
    all_tags = get_tags(user["id"])
    if not all_tags:
        # no tags exist, skip tag step entirely
        await _finish_add(call, state, deadline=deadline, tag_ids=[])
    else:
        await state.set_state(AddTask.waiting_tags)
        await state.update_data(selected_tag_ids=[])
        await respond(call, (f"Срок: {_fmt_dl_display(deadline)}\n\n" if deadline else "") + TAG_PROMPT,
                      reply_markup=tags_kb(user["id"], []))
    await call.answer()


@router.callback_query(AddTask.waiting_deadline, F.data == "dl:cancel")
async def fsm_deadline_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await respond(call, "Добавление отменено.", reply_markup=back_to_menu_kb())
    await call.answer()


@router.message(AddTask.waiting_deadline)
async def fsm_got_deadline(message: Message, state: FSMContext):
    deadline_raw = message.text.strip() if message.text else None
    deadline_iso = _parse_deadline(deadline_raw)
    if deadline_raw and deadline_iso is None:
        await message.answer(
            "Неверный формат. Используй <code>ДД-ММ-ГГГГ</code> или <code>ДД-ММ-ГГГГ ЧЧ:ММ</code>:",
            parse_mode="HTML",
            reply_markup=deadline_kb(),
        )
        return
    await state.update_data(deadline=deadline_iso)
    user = get_or_create_user(message.from_user.id, message.from_user.username or "")
    all_tags = get_tags(user["id"])
    if not all_tags:
        await _finish_add(message, state, deadline=deadline_iso, tag_ids=[])
    else:
        await state.set_state(AddTask.waiting_tags)
        await state.update_data(selected_tag_ids=[])
        await message.answer(
            TAG_PROMPT,
            reply_markup=tags_kb(user["id"], []),
        )


# ── FSM: tag selection ─────────────────────────────────────────────────────────
@router.callback_query(AddTask.waiting_tags, F.data.startswith("tag:toggle:"))
async def fsm_tag_toggle(call: CallbackQuery, state: FSMContext):
    tag_id = int(call.data.split(":")[2])
    data = await state.get_data()
    selected = data.get("selected_tag_ids", [])
    if tag_id in selected:
        selected.remove(tag_id)
    else:
        selected.append(tag_id)
    await state.update_data(selected_tag_ids=selected)
    user = get_or_create_user(call.from_user.id, call.from_user.username or "")
    await respond(call, TAG_PROMPT, reply_markup=tags_kb(user["id"], selected))
    await call.answer()


@router.callback_query(AddTask.waiting_tags, F.data == "tag:done")
async def fsm_tag_done(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected = data.get("selected_tag_ids", [])
    deadline = data.get("deadline")
    await _finish_add(call, state, deadline=deadline, tag_ids=selected)
    await call.answer()


@router.callback_query(AddTask.waiting_tags, F.data == "tag:skip")
async def fsm_tag_skip(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    deadline = data.get("deadline")
    await _finish_add(call, state, deadline=deadline, tag_ids=[])
    await call.answer()


@router.callback_query(AddTask.waiting_tags, F.data == "tag:cancel")
async def fsm_tag_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await respond(call, "Добавление отменено.", reply_markup=back_to_menu_kb())
    await call.answer()


async def _finish_add(target: Message | CallbackQuery, state: FSMContext, deadline, tag_ids: list[int]):
    data  = await state.get_data()
    title    = data.get("title", "")
    priority = data.get("priority", "medium")
    board_id = data.get("board_id")
    board_name = data.get("board_name", "")
    user = get_or_create_user(state.key.chat_id, target.from_user.username or "")

    # use selected board or fallback to default
    if not board_id:
        board = get_or_create_default_board(user["id"])
        board_id   = board["id"]
        board_name = board["name"]

    try:
        task = add_task(user["id"], board_id, None, title, priority=priority, deadline=deadline, tag_ids=tag_ids,
                        source_kind="telegram", request_key=data["request_key"])
    except (ValueError, PermissionError):
        await respond(target, "Не удалось сохранить задачу. Проверьте доступ к доске или начните заново.", reply_markup=back_to_menu_kb())
        return
    await state.clear()

    dl_txt = f"\n📅 {_fmt_dl_display(deadline)}" if deadline else ""
    tags_txt = ""
    if task.get("tags"):
        tags_txt = "\n🏷 " + ", ".join(escape(tg["name"]) for tg in task["tags"])
    text   = (
        f"✅ Задача добавлена! <code>CKKO-{task['id']}</code>\n"
        f"<b>{escape(title)}</b>\n"
        f"Приоритет: {PRIO_LABELS.get(priority, '')}{dl_txt}{tags_txt}\n"
        f"📋 Доска: <b>{escape(board_name)}</b>"
    )
    await respond(target, text, parse_mode="HTML", reply_markup=back_to_menu_kb())


# ── Legacy text commands (kept as shortcuts) ───────────────────────────────────
@router.message(Command("list"))
async def cmd_list(message: Message, user: dict):
    await show_task_list(message, user["id"], "list", 0)


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    user = get_or_create_user(message.from_user.id, message.from_user.username or "")
    s = get_stats(user["id"])
    await message.answer(
        "<b>📊 Статистика:</b>\n\n"
        f"К выполнению:  <b>{s['todo']}</b>\n"
        f"В процессе:    <b>{s['in_progress']}</b>\n"
        f"Готово:        <b>{s['done']}</b>\n"
        f"Всего:         <b>{s['total']}</b>",
        parse_mode="HTML",
        reply_markup=back_to_menu_kb(),
    )


@router.message(Command("web"))
async def cmd_web(message: Message, user: dict):
    await send_login(message, user["id"])
