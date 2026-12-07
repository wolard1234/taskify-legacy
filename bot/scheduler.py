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
from bot.handlers.effort import report_line
from database.db import get_connection
from services.notifications import REASONS, TASK_SCOPE, WORK_TZ, enqueue, overrun_managers, preferences, quiet_until
from services.permissions import TASK_ASSIGNED
from services.deadlines import deadline_end, deadline_status, work_now
from services.reports import week_bounds, workload
from settings import web_origin


def schedule_notifications(now):
    local = datetime.fromtimestamp(now, ZoneInfo(WORK_TZ))
    day, clock = local.strftime("%Y-%m-%d %H:%M").split()
    horizon = (local + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
    digest_hour = int(os.getenv("DIGEST_HOUR", "9"))
    with closing(get_connection()) as conn, conn:
        last = 0
        while True:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                tasks = conn.execute("""WITH batch AS MATERIALIZED (
                        SELECT t.id,t.deadline,t.deadline_revision,t.user_id,t.assigned_by_id,t.setter_id FROM tasks t
                        LEFT JOIN columns c ON c.id=t.column_id WHERE t.id>? AND t.archived_at IS NULL
                        AND NOT COALESCE(c.is_done,0) AND t.deadline <= substr(?,1,10) || ' 23:59' ORDER BY t.id LIMIT 100)
                    SELECT batch.*,a.user_id AS assignee FROM batch LEFT JOIN task_assignees a ON a.task_id=batch.id
                    ORDER BY batch.id""", (last, horizon)).fetchall()
                if not tasks:
                    break
                last = tasks[-1]["id"]
                for task in tasks:
                    deadline = deadline_end(task["deadline"])
                    if deadline > horizon:
                        continue
                    overdue = deadline < f"{day} {clock}"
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
        for person in conn.execute("""SELECT u.id, COALESCE(p.timezone, ?) AS zone,
            (EXISTS (SELECT 1 FROM departments d WHERE d.lead_id=u.id) OR
             EXISTS (SELECT 1 FROM organization_members m WHERE m.user_id=u.id AND m.role IN ('director','admin'))) AS manages FROM users u
            LEFT JOIN notification_preferences p ON u.id = p.user_id WHERE u.admission_status = 'active' AND u.telegram_id > 0
            AND (EXISTS (SELECT 1 FROM task_assignees a WHERE a.user_id=u.id) OR
                EXISTS (SELECT 1 FROM departments d WHERE d.lead_id=u.id) OR
                EXISTS (SELECT 1 FROM organization_members m WHERE m.user_id=u.id AND m.role IN ('director','admin')))""", (WORK_TZ,)):
            at = datetime.fromtimestamp(now, ZoneInfo(person["zone"]))
            user_id = person["id"]
            enabled = preferences(conn, user_id)["enabled"]
            if at.hour >= digest_hour:
                for reason in (("digest", "team_digest") if person["manages"] else ("digest",)):
                    if enabled[reason]:
                        enqueue(conn, reason, {}, {user_id: {reason}}, key=f"{reason}:{user_id}:{at.date().isoformat()}")
                if person["manages"] and at.weekday() == 0 and enabled["weekly_digest"]:
                    end = at.date() - timedelta(days=1)
                    enqueue(conn, "weekly_digest", {"end": end.isoformat()}, {user_id: {"weekly_digest"}}, key=f"weekly_digest:{user_id}:{end}")
            if person["manages"] and enabled["overload"]:
                start, end = week_bounds(local.date())
                key = f"overload:{user_id}:{start}"
                if conn.execute("SELECT 1 FROM notification_jobs WHERE dedupe_key=?", (key,)).fetchone() or not conn.execute(
                        "SELECT 1 FROM capacity_allocations WHERE work_date BETWEEN ? AND ? LIMIT 1", (start.isoformat(), end.isoformat())).fetchone():
                    continue
                try:
                    report = workload(user_id, start=start, end=end, scope="team", now=local, connection=conn, details=False)
                except PermissionError:
                    continue
                if report["summary"]["overloaded_people"] or report["summary"]["overload_minutes"]:
                    enqueue(conn, "overload", {"week": start.isoformat()}, {user_id: {"overload"}}, key=key)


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
    if row["kind"] in ("team_digest", "weekly_digest", "overload"):
        today = work_now().date()
        if row["kind"] == "weekly_digest":
            end = datetime.fromisoformat(context["end"]).date()
            if not 0 < (today - end).days <= 7:
                return None
            start = end - timedelta(days=6)
        else:
            start, end = week_bounds(today)
        if row["kind"] == "overload" and context["week"] != start.isoformat():
            return None
        try:
            data = workload(user_id, start=start, end=end, scope="team", connection=conn, details=False)
        except PermissionError:
            return None
        summary = data["summary"]
        if not data["options"]["departments"] or row["kind"] == "overload" and not (summary["overloaded_people"] or summary["overload_minutes"]):
            return None
        origin = web_origin()
        buttons = [[InlineKeyboardButton(text="Открыть аналитику", url=f"{origin}/analytics?scope=team&from={start}&to={end}")]] if origin.startswith("https://") else []
        lines = [f"{escape(d['name'][:50])}: {report_line(d)}" for d in data["groups"]["department"][:8]] if row["kind"] != "overload" else []
        return "\n".join([f"<b>{REASONS[row['kind']][1]}</b> · {start:%d.%m}–{end:%d.%m}", report_line(summary), *lines]), buttons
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
    if "overrun" in reasons:
        worker = context["worker_id"]
        assigned = conn.execute("SELECT 1 FROM task_assignees WHERE task_id=? AND user_id=?", (context["task_id"], worker)).fetchone()
        manager = user_id in overrun_managers(conn, context["task_id"])
        if not manager and (user_id != worker or task is None or not assigned):
            return None
        reportable = conn.execute("SELECT 1 FROM tasks WHERE id=? AND archived_at IS NULL", (context["task_id"],)).fetchone()
        if not reportable:
            return None
        for item in context["overruns"]:
            target = item["user_id"]
            plan = conn.execute("SELECT planned_minutes FROM task_estimates WHERE task_id=? AND user_id=?", (context["task_id"], target)).fetchone() if target else conn.execute(
                "SELECT planned_minutes FROM task_effort WHERE task_id=? AND estimate_state='complete'", (context["task_id"],)).fetchone()
            fact = conn.execute("SELECT COALESCE(SUM(duration_minutes),0) FROM time_entries WHERE task_id=? AND deleted_at IS NULL AND (?=0 OR user_id=?)",
                                (context["task_id"], target, target)).fetchone()[0]
            if plan and plan[0] == item["plan"] and fact > plan[0]:
                if task is None:
                    return "<b>Превышен план времени</b>\nВ задаче вашей области факт превысил оценку. Закрытые данные не показываются.", []
                break
        else:
            return None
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
    origin = web_origin()
    if comment_id is not None:
        buttons.append([InlineKeyboardButton(text="Комментарии", callback_data=f"comments:l:{task['id']:x}")])
        parent = comment["parent_id"] or comment_id
        buttons.append([InlineKeyboardButton(text="Ответить", callback_data=f"comments:r:{task['id']:x}:{parent:x}")])
        if origin.startswith("https://"):
            buttons[-1].append(InlineKeyboardButton(text="Обсуждение в вебе", url=f"{origin}/tasks/{task['id']}?section=comments"))
    elif ready_files and origin.startswith("https://"):
        buttons.append([InlineKeyboardButton(text="Вложения в вебе", url=f"{origin}/tasks/{task['id']}?section=attachments")])
    return text, buttons


def claim_notification(now):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute("""UPDATE notification_deliveries SET status='processing', lease_until=? WHERE id=(
            SELECT d.id FROM notification_deliveries d JOIN notification_jobs j ON j.id=d.job_id
            LEFT JOIN outbox_events o ON o.id=j.outbox_id WHERE ((d.status='pending' AND d.next_attempt_at<=?) OR
            (d.status='processing' AND d.lease_until<=?)) AND (
                NOT EXISTS (SELECT 1 FROM json_each(d.reasons) WHERE value='attachment') OR
                (json_array_length(d.reasons)>1 AND unixepoch(o.created_at)+90<=?) OR NOT EXISTS (
                    SELECT 1 FROM json_each(j.context,'$.attachment_ids') ids JOIN attachments a ON a.id=ids.value WHERE a.status='pending_scan'))
            ORDER BY CASE WHEN EXISTS (SELECT 1 FROM json_each(d.reasons) WHERE value='mention') THEN 0 ELSE 1 END,
                     d.next_attempt_at, d.id LIMIT 1) RETURNING *""", (now + 60, now, now, now)).fetchone()
        if claimed is None:
            return None
        row = conn.execute("""SELECT j.*, u.telegram_id, u.admission_status, e.payload_json AS change_payload,
            COALESCE(NULLIF(a.full_name, ''), NULLIF(a.username, '')) AS actor_name
            FROM notification_jobs j JOIN users u ON u.id = ? LEFT JOIN outbox_events o ON o.id = j.outbox_id
            LEFT JOIN task_events e ON e.id = o.event_id LEFT JOIN users a ON a.id=e.actor_id WHERE j.id=?""",
            (claimed["recipient_id"], claimed["job_id"])).fetchone()
        row = {**row, "recipient_id": claimed["recipient_id"]}
        settings = preferences(conn, claimed["recipient_id"])
        reasons = [r for r in json.loads(claimed["reasons"]) if settings["enabled"][REASONS[r][0]]]
        message = notification_message(conn, row, reasons) if reasons and row["admission_status"] == "active" and row["telegram_id"] > 0 else None
        status, error, next_at = "suppressed", "ineligible", now
        if message:
            quiet = quiet_until(settings, now)
            if quiet is not None:
                status, error, next_at = "pending", None, quiet
            else:
                conn.execute("UPDATE notification_deliveries SET attempts=attempts+1 WHERE id=?", (claimed["id"],))
    return claimed, row, message, status, error, next_at


def finish_notification(claimed, row, status, error, next_at, message_id, now):
    with closing(get_connection()) as conn, conn:
        conn.execute("""UPDATE notification_deliveries SET status=?, last_error=?, next_attempt_at=?,
            lease_until=NULL, sent_at=?, telegram_message_id=? WHERE id=? AND lease_until=?""",
            (status, error, next_at, now if status == "sent" else None, message_id, claimed["id"], claimed["lease_until"]))
        if row["outbox_id"] is not None and status not in ("pending", "processing"):
            conn.execute("""UPDATE outbox_events SET status='processed' WHERE id=? AND NOT EXISTS (
                SELECT 1 FROM notification_deliveries WHERE job_id=? AND status IN ('pending','processing'))""", (row["outbox_id"], row["id"]))


async def deliver_notification(bot):
    now = int(time())
    delivery = await asyncio.to_thread(claim_notification, now)
    if delivery is None:
        return False
    claimed, row, message, status, error, next_at = delivery
    message_id = None
    if message and status != "pending":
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
    await asyncio.to_thread(finish_notification, claimed, row, status, error, next_at, message_id, int(time()))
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
            logging.warning("notification_worker status=failed error_type=%s storage_code=%s",
                            type(exc).__name__, getattr(exc, "sqlite_errorname", "none"))
        await asyncio.sleep(2)
