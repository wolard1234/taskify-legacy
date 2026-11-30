import asyncio
import json
import logging
import os
from contextlib import closing
from datetime import datetime, timedelta
from html import escape
from time import time
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.navigation import back_to_menu_kb
from database.db import get_connection
from services.notifications import REASONS, TASK_SCOPE, WORK_TZ, enqueue, preferences, quiet_until
from services.permissions import TASK_ASSIGNED
from services.deadlines import deadline_end, deadline_status, work_now
from settings import web_origin


def schedule_notifications(now):
    local = datetime.fromtimestamp(now, ZoneInfo(WORK_TZ))
    day, clock = local.strftime("%Y-%m-%d %H:%M").split()
    horizon = (local + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
    digest_hour = int(os.getenv("DIGEST_HOUR", "9"))
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for task in conn.execute("""SELECT t.id, t.deadline,t.deadline_revision,t.user_id,t.assigned_by_id,t.setter_id,a.user_id AS assignee
            FROM tasks t LEFT JOIN columns c ON c.id = t.column_id LEFT JOIN task_assignees a ON a.task_id = t.id
            WHERE t.archived_at IS NULL AND NOT COALESCE(c.is_done,0) AND t.deadline IS NOT NULL AND t.deadline <= substr(?,1,10) || ' 23:59'""", (horizon,)):
            deadline = deadline_end(task["deadline"])
            overdue = deadline < f"{day} {clock}"
            if deadline > horizon:
                continue
            reason = "overdue" if overdue else "reminder"
            users = {task["assignee"]}
            if overdue:
                users.update((task["setter_id"],) if task["setter_id"] is not None else (task["user_id"], task["assigned_by_id"]))
            for user in users - {None}:
                if conn.execute("SELECT 1 " + TASK_SCOPE + " AND t.id = ? AND actor.telegram_id > 0", (user, task["id"])).fetchone():
                    revision = task["deadline_revision"]
                    suffix = f":{revision}" if revision else ""
                    enqueue(conn, reason, {"task_id": task["id"], "deadline": task["deadline"], "deadline_revision": revision},
                            {user: {reason}}, key=f"{reason}:{task['id']}:{task['deadline']}:{user}{suffix}")
        for person in conn.execute("""SELECT u.id, COALESCE(p.timezone, ?) AS zone FROM users u
            LEFT JOIN notification_preferences p ON u.id = p.user_id WHERE u.admission_status = 'active' AND u.telegram_id > 0
            AND (EXISTS (SELECT 1 FROM task_assignees a WHERE a.user_id=u.id) OR
                EXISTS (SELECT 1 FROM departments d WHERE d.lead_id=u.id) OR
                EXISTS (SELECT 1 FROM organization_members m WHERE m.user_id=u.id AND m.role IN ('director','admin')))""", (WORK_TZ,)):
            at = datetime.fromtimestamp(now, ZoneInfo(person["zone"]))
            if at.hour < digest_hour:
                continue
            for reason in ("digest", "team_digest"):
                enqueue(conn, reason, {}, {person["id"]: {reason}}, key=f"{reason}:{person['id']}:{at.date().isoformat()}")


def notification_message(conn, row, reasons):
    context = json.loads(row["context"])
    user_id = row["recipient_id"]
    if row["kind"] == "digest":
        tasks = conn.execute("SELECT t.id, t.title, t.deadline " + TASK_SCOPE + f""" AND {TASK_ASSIGNED} AND t.archived_at IS NULL AND NOT COALESCE(c.is_done,0)
            ORDER BY t.deadline IS NULL, t.deadline, t.id LIMIT 11""", (user_id,)).fetchall()
        if not tasks:
            return None
        now = work_now()
        text = "<b>Ваши задачи</b>\n" + "\n".join(
            f"CKKO-{t['id']} {escape(t['title'][:140])}" + (" · просрочена" if deadline_status(t["deadline"], False, now) == "overdue" else "") for t in tasks[:10])
        if len(tasks) > 10:
            text += "\nОстальные — в списке «Мои задачи»."
        return text, [[InlineKeyboardButton(text="Мои задачи", callback_data="menu:list")]]
    if row["kind"] == "team_digest":
        departments = conn.execute("""SELECT d.id, d.name FROM departments d WHERE d.lead_id = ? OR EXISTS (
            SELECT 1 FROM organization_members m WHERE m.user_id = ? AND m.org_id = d.org_id AND m.role IN ('director','admin'))
            ORDER BY d.name LIMIT 12""", (user_id, user_id)).fetchall()
        if not departments:
            return None
        lines = []
        for d in departments:
            count = conn.execute("""SELECT COUNT(*) FROM tasks t JOIN columns c ON c.id=t.column_id
                WHERE t.department_id=? AND t.archived_at IS NULL AND NOT c.is_done""", (d["id"],)).fetchone()[0]
            lines.append(f"{escape(d['name'][:90])}: {count} активных")
        return "<b>Сводка по отделам</b>\n" + "\n".join(lines), []
    if row["kind"] == "admitted":
        return "<b>Доступ подтверждён</b>\nОткройте меню бота.", []
    if row["kind"] == "invited":
        if not conn.execute("""SELECT 1 FROM board_members bm JOIN boards b ON b.id=bm.board_id
                WHERE b.id=? AND bm.user_id=? AND b.archived_at IS NULL""", (context["board_id"], user_id)).fetchone():
            return None
        origin = web_origin()
        rows = [[InlineKeyboardButton(text="Открыть доску", url=f"{origin}/?board_id={context['board_id']}")]] if origin.startswith("https://") else []
        return "<b>Вас добавили в доску</b>", rows
    task = conn.execute("SELECT t.*, c.is_done " + TASK_SCOPE + " AND t.id = ?", (user_id, context["task_id"])).fetchone()
    if task is None:
        return None
    setters = (task["setter_id"],) if task["setter_id"] is not None else (task["user_id"], task["assigned_by_id"])
    role = conn.execute("SELECT role FROM task_assignees WHERE task_id = ? AND user_id = ?", (task["id"], user_id)).fetchone()
    roles = role[0] if role else None
    if task["archived_at"]:
        reasons = [r for r in reasons if r == "archived"]
    else:
        reasons = [r for r in reasons if r != "archived"]
    reasons = [r for r in reasons if r not in ("primary", "co", "removed") or (roles is None if r == "removed" else r == roles)]
    comment_id = context.get("comment_id")
    if comment_id is not None:
        comment = conn.execute("SELECT parent_id FROM comments WHERE id=? AND task_id=? AND deleted_at IS NULL", (comment_id, task["id"])).fetchone()
        if comment is None:
            return None
        if not conn.execute("SELECT 1 FROM comment_mentions WHERE comment_id=? AND user_id=?", (comment_id, user_id)).fetchone():
            reasons = [reason for reason in reasons if reason != "mention"]
        if roles is None and user_id not in setters and not conn.execute(
                "SELECT 1 FROM task_subscribers WHERE task_id=? AND user_id=?", (task["id"], user_id)).fetchone():
            reasons = [reason for reason in reasons if reason not in ("comment", "attachment")]
    ready_files = 0
    if context.get("attachment_ids") and "attachment" in reasons:
        ready_files = conn.execute("""SELECT COUNT(*) FROM attachments WHERE id IN (SELECT value FROM json_each(?))
            AND task_id=? AND draft_until IS NULL AND status='ready'""", (json.dumps(context["attachment_ids"]), task["id"])).fetchone()[0]
        if not ready_files:
            reasons = [r for r in reasons if r != "attachment"]
    if row["kind"] in ("overdue", "reminder"):
        if (task["is_done"] or task["deadline"] != context["deadline"] or task["deadline_revision"] != context.get("deadline_revision", 0)
                or roles is None and (row["kind"] == "reminder" or user_id not in setters)):
            return None
        if row["kind"] == "reminder" and deadline_status(task["deadline"], False) == "overdue":
            return None
    if not reasons:
        return None
    reason = reasons[0]
    label = "Вам назначили подзадачу" if reason == "primary" and context.get("is_subtask") else REASONS[reason][1]
    text = f"<b>{label}</b>"
    if reason == "removed":
        return text, []
    text += f"\nCKKO-{task['id']} {escape(task['title'][:250])}"
    if row["actor_name"]:
        text += f"\nОт: {escape(row['actor_name'][:100])}"
    if reason == "due_changed":
        change = json.loads(row["change_payload"])["changes"]["deadline"]
        text += "\nСрок: " + " → ".join(escape(deadline_end(change[key]) or "—") for key in ("old", "new"))
    elif reason in ("overdue", "reminder"):
        text += f"\nСрок: {escape(deadline_end(task['deadline']))}"
    if ready_files:
        text += f"\nГотовых вложений: {ready_files}"
    buttons = [[InlineKeyboardButton(text="Открыть задачу", callback_data=f"task:view:{task['id']}")]]
    if comment_id is not None:
        buttons.append([InlineKeyboardButton(text="Комментарии", callback_data=f"comments:l:{task['id']:x}")])
        parent = comment["parent_id"] or comment_id
        buttons.append([InlineKeyboardButton(text="Ответить", callback_data=f"comments:r:{task['id']:x}:{parent:x}")])
    return text, buttons


async def deliver_notification(bot):
    now = int(time())
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute("""UPDATE notification_deliveries SET status='processing', lease_until=? WHERE id=(
            SELECT d.id FROM notification_deliveries d JOIN notification_jobs j ON j.id=d.job_id
            LEFT JOIN outbox_events o ON o.id=j.outbox_id WHERE ((d.status='pending' AND d.next_attempt_at<=?) OR
            (d.status='processing' AND d.lease_until<=?)) AND (
                NOT EXISTS (SELECT 1 FROM json_each(d.reasons) WHERE value='attachment') OR
                (json_array_length(d.reasons)>1 AND unixepoch(o.created_at)+90<=?) OR NOT EXISTS (
                    SELECT 1 FROM json_each(j.context,'$.attachment_ids') ids JOIN attachments a ON a.id=ids.value WHERE a.status='pending_scan'))
            ORDER BY d.next_attempt_at, d.id LIMIT 1) RETURNING *""", (now + 60, now, now, now)).fetchone()
        if claimed is None:
            return False
        row = conn.execute("""SELECT j.*, u.telegram_id, u.admission_status, e.payload_json AS change_payload,
            COALESCE(NULLIF(a.full_name, ''), NULLIF(a.username, '')) AS actor_name
            FROM notification_jobs j JOIN users u ON u.id = ? LEFT JOIN outbox_events o ON o.id = j.outbox_id
            LEFT JOIN task_events e ON e.id = o.event_id LEFT JOIN users a ON a.id=e.actor_id WHERE j.id=?""",
            (claimed["recipient_id"], claimed["job_id"])).fetchone()
        row = {**row, "recipient_id": claimed["recipient_id"]}
        settings = preferences(conn, claimed["recipient_id"])
        reasons = [r for r in json.loads(claimed["reasons"]) if settings["enabled"][REASONS[r][0]]]
        message = notification_message(conn, row, reasons) if reasons and row["admission_status"] == "active" and row["telegram_id"] > 0 else None
        status, error, next_at, message_id = "suppressed", "ineligible", now, None
        if message:
            quiet = quiet_until(settings, now)
            if quiet is not None:
                status, error, next_at = "pending", None, quiet
            else:
                conn.execute("UPDATE notification_deliveries SET attempts=attempts+1 WHERE id=?", (claimed["id"],))
    if message and quiet is None:
        text, buttons = message
        try:
            sent = await bot.send_message(row["telegram_id"], text, request_timeout=20, parse_mode="HTML",
                                          reply_markup=InlineKeyboardMarkup(inline_keyboard=[*buttons, *back_to_menu_kb().inline_keyboard]))
            status, error, message_id = "sent", None, sent.message_id
        except TelegramRetryAfter as exc:
            status, error, next_at = "pending", "rate_limit", now + max(1, exc.retry_after)
        except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound) as exc:
            status, error = "undeliverable", type(exc).__name__
        except Exception as exc:
            status, error = ("undeliverable" if claimed["attempts"] >= 7 else "pending"), type(exc).__name__
            next_at = now + min(3600, 15 * 2**min(claimed["attempts"], 8))
    with closing(get_connection()) as conn, conn:
        conn.execute("""UPDATE notification_deliveries SET status=?, last_error=?, next_attempt_at=?,
            lease_until=NULL, sent_at=?, telegram_message_id=? WHERE id=? AND lease_until=?""",
            (status, error, next_at, now if status == "sent" else None, message_id, claimed["id"], claimed["lease_until"]))
        if row["outbox_id"] is not None and status not in ("pending", "processing"):
            conn.execute("""UPDATE outbox_events SET status='processed' WHERE id=? AND NOT EXISTS (
                SELECT 1 FROM notification_deliveries WHERE job_id=? AND status IN ('pending','processing'))""", (row["outbox_id"], row["id"]))
    return True


async def notification_worker(bot):
    next_schedule = 0
    while True:
        try:
            now = int(time())
            if now >= next_schedule:
                next_schedule = now + 60
                await asyncio.to_thread(schedule_notifications, now)
            if await deliver_notification(bot):
                await asyncio.sleep(0.08)
                continue
        except Exception as exc:
            logging.warning("notification_worker status=failed error_type=%s", type(exc).__name__)
        await asyncio.sleep(2)
