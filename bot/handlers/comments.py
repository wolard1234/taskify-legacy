from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.formatting import attachment_summary
from bot.navigation import respond
from database.db import TaskConflict
from services.comments import list_comments, mark_comments_read, write_comment


router = Router()


class CommentReply(StatesGroup):
    body = State()


@router.callback_query(F.data.regexp(r"^comments:l:[0-9a-f]{1,16}(?::[0-9a-f]{1,16})?$"))
async def show_comments(call: CallbackQuery, user: dict, state: FSMContext):
    parts = call.data.split(":")
    task_id = int(parts[2], 16)
    cursor = int(parts[3], 16) if len(parts) == 4 else None
    data = list_comments(task_id, user["id"], cursor=cursor, limit=3) if 0 < task_id < 2**63 and (cursor is None or 0 < cursor < 2**63) else None
    if data is None:
        await call.answer("Задача недоступна.", show_alert=True)
        return
    await state.clear()
    lines = [f"<b>Комментарии к задаче #{task_id}</b>"]
    buttons = []
    for comment in data["comments"]:
        label = f"#{comment['id']} · {escape(comment['author'][:70])} · {comment['created_at'][:10]}"
        if comment["parent_id"] is not None:
            label += f" ↳ #{comment['parent_id']}"
        if comment["edited_at"]:
            label += " · изменён"
        text = comment["body"]
        lines.append(f"{label}\n{escape(text[:440])}{'… (полный текст в вебе)' if len(text) > 440 else ''}" if text is not None else f"{label}\nКомментарий удалён.")
        lines[-1] += attachment_summary(task_id, comment["attachments"], "comments")
        if data["can_comment"] and text is not None and comment["parent_id"] is None:
            buttons.append([InlineKeyboardButton(text=f"Ответить #{comment['id']}", callback_data=f"comments:r:{task_id:x}:{comment['id']:x}")])
    if not data["comments"]:
        lines.append("Комментариев пока нет.")
    if data["can_comment"]:
        buttons.append([InlineKeyboardButton(text="Написать комментарий", callback_data=f"comments:r:{task_id:x}:0")])
    if data["next_cursor"] is not None:
        buttons.append([InlineKeyboardButton(text="Предыдущие комментарии", callback_data=f"comments:l:{task_id:x}:{data['next_cursor']:x}")])
    buttons.append([InlineKeyboardButton(text="К задаче", callback_data=f"task:view:{task_id}")])
    await respond(call, "\n\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    mark_comments_read(task_id, user["id"], [comment["id"] for comment in data["comments"] if comment["unread"]])
    await call.answer()


@router.callback_query(F.data.regexp(r"^comments:r:[0-9a-f]{1,16}:[0-9a-f]{1,16}$"))
async def start_reply(call: CallbackQuery, user: dict, state: FSMContext):
    task_id, parent = (int(value, 16) for value in call.data.split(":")[2:])
    data = list_comments(task_id, user["id"], limit=1) if 0 < task_id < 2**63 and parent < 2**63 else None
    if not data or not data["can_comment"]:
        await call.answer("Комментирование недоступно.", show_alert=True)
        return
    await state.set_state(CommentReply.body)
    await state.set_data({"task_id": task_id, "parent_id": parent or None})
    await call.answer()
    await respond(call, (f"Ответ на комментарий #{parent}." if parent else "Новый комментарий.") +
                  " Введите текст. Для упоминания: @{Фамилия Имя} или @username.",
                  reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                      [InlineKeyboardButton(text="Отмена", callback_data=f"comments:l:{task_id:x}")]]))


@router.message(CommentReply.body, F.text, ~F.text.startswith("/"))
async def save_reply(message: Message, user: dict, state: FSMContext):
    target = await state.get_data()
    try:
        result = write_comment(user["id"], **target, body=message.text, source="telegram", request_key=f"message-{message.message_id}")
    except (TaskConflict, ValueError):
        await message.answer("Не удалось сохранить. Проверьте текст и упоминания, либо вернитесь к комментариям, если исходный комментарий удалён.",
             reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                 [InlineKeyboardButton(text="К комментариям", callback_data=f"comments:l:{target['task_id']:x}")]]))
        return
    await state.clear()
    await message.answer("Комментарий сохранён." if result else "Комментирование недоступно.",
         reply_markup=InlineKeyboardMarkup(inline_keyboard=[
             [InlineKeyboardButton(text="К комментариям", callback_data=f"comments:l:{target['task_id']:x}")]]))
