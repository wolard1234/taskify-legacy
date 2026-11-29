from html import escape

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from bot.navigation import respond
from database.db import TaskConflict
from services.checklists import list_checklists, write_checklist


router = Router()


@router.callback_query(F.data.regexp(r"^cl:v:[0-9a-f]{1,16}(?::[0-9a-f]{1,16}:[0-9]{1,3})?$"))
async def view_checklists(call: CallbackQuery, user: dict):
    _, _, task, *target = call.data.split(":")
    await render_checklist(call, int(task, 16), user["id"], int(target[0], 16) if target else None, int(target[1]) if target else 0)


@router.callback_query(F.data.regexp(r"^cl:t:[0-9a-f]{1,16}:[0-9a-f]{1,16}:[0-9a-f]{1,16}:[01]$"))
async def toggle_checklist_item(call: CallbackQuery, user: dict):
    _, _, *parts = call.data.split(":")
    task, item, version, completed = (int(value, 16) for value in parts)
    if not all(0 < value < 2**63 for value in (task, item, version)):
        await call.answer("Пункт недоступен.", show_alert=True)
        return
    try:
        result = write_checklist(user["id"], "item.toggle", {"version": version, "completed": bool(completed)},
                                 task_id=task, item_id=item, source="telegram")
    except TaskConflict:
        await render_checklist(call, task, user["id"], feedback="Данные изменились. Показана текущая версия.")
        return
    await render_checklist(call, task, user["id"], result["checklist_id"] if result else None,
                           feedback="Сохранено." if result else "Пункт недоступен.", item_id=item if result else None)


async def render_checklist(call, task_id, user_id, selected=None, offset=0, *, feedback=None, item_id=None):
    data = list_checklists(task_id, user_id) if 0 < task_id < 2**63 else None
    if data is None:
        await call.answer("Задача недоступна.", show_alert=True)
        return
    rows = []
    chosen = next((row for row in data["checklists"] if row["id"] == selected), None)
    if chosen is None:
        progress = data["progress"]
        text = f"<b>Чек-листы · #{task_id}</b>\nВыполнено: {progress['done']}/{progress['total']}"
        for row in data["checklists"]:
            rows.append([InlineKeyboardButton(text=f"{row['title'][:45]} · {row['done']}/{row['total']}", callback_data=f"cl:v:{task_id:x}:{row['id']:x}:0")])
    else:
        text = f"<b>{escape(chosen['title'][:160])}</b> · {chosen['done']}/{chosen['total']}"
        size = 6
        if item_id is not None:
            offset = next((i // size * size for i, item in enumerate(chosen["items"]) if item["id"] == item_id), offset)
        offset = min(offset, max(0, (chosen["total"] - 1) // size * size))
        for item in chosen["items"][offset:offset + size]:
            done = item["completed_at"] is not None
            icon = "✓" if done else "○"
            text += f"\n{icon} {escape(item['body'][:230])}"
            if data["can_check"]:
                rows.append([InlineKeyboardButton(text=f"{icon} {item['body'][:44]}",
                    callback_data=f"cl:t:{task_id:x}:{item['id']:x}:{data['version']:x}:{int(not done)}")])
        if not chosen["items"]:
            text += "\nПунктов пока нет."
        paging = []
        if offset > 0:
            paging.append(InlineKeyboardButton(text="Назад", callback_data=f"cl:v:{task_id:x}:{selected:x}:{offset - size}"))
        if offset + size < chosen["total"]:
            paging.append(InlineKeyboardButton(text="Далее", callback_data=f"cl:v:{task_id:x}:{selected:x}:{offset + size}"))
        if paging:
            rows.append(paging)
        rows.append([InlineKeyboardButton(text="Все чек-листы", callback_data=f"cl:v:{task_id:x}")])
    rows.append([InlineKeyboardButton(text="К задаче", callback_data=f"task:view:{task_id}")])
    await call.answer(feedback)
    await respond(call, text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
