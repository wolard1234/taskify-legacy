import json
import re
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from services.permissions import TASK_READ
from services.deadlines import WORK_TZ


CATEGORIES = {
    "mention": "Упоминания", "assignment": "Назначения", "comment": "Комментарии и ответы",
    "attachment": "Вложения", "status": "Статусы и архив", "deadline": "Сроки", "digest": "Дайджест",
    "overrun": "Превышение плана", "overload": "Перегрузка сотрудников",
    "team_digest": "Ежедневная сводка руководителю", "weekly_digest": "Еженедельная сводка руководителю",
}
REASONS = {
    "mention": ("mention", "Вас упомянули"),
    "primary": ("assignment", "Вам назначили задачу"),
    "co": ("assignment", "Вас назначили соисполнителем"),
    "removed": ("assignment", "Назначение изменено"),
    "admitted": ("assignment", "Доступ подтверждён"),
    "invited": ("assignment", "Вас добавили в доску"),
    "reply": ("comment", "Ответ на ваш комментарий"),
    "comment": ("comment", "Новый комментарий"),
    "attachment": ("attachment", "Новое вложение"),
    "due_changed": ("deadline", "Срок изменён"),
    "reminder": ("deadline", "До срока менее суток"),
    "overdue": ("deadline", "Срок истёк"),
    "priority": ("status", "Приоритет изменён"),
    "done": ("status", "Задача завершена"),
    "moved_board": ("status", "Задача перенесена на другую доску"),
    "status": ("status", "Статус изменён"),
    "archived": ("status", "Задача в архиве"),
    "restored": ("status", "Задача восстановлена"),
    "checklist": ("status", "Изменился чек-лист"),
    "digest": ("digest", "Ваши задачи"),
    "team_digest": ("team_digest", "Сводка по отделам"),
    "weekly_digest": ("weekly_digest", "Еженедельная сводка по отделам"),
    "overrun": ("overrun", "Превышен план времени"),
    "overload": ("overload", "Перегрузка недели"),
}
TASK_FROM = """FROM tasks t LEFT JOIN boards scoped_board ON scoped_board.id = t.board_id
    LEFT JOIN columns c ON c.id = t.column_id
    JOIN users actor ON actor.id = ? AND actor.admission_status = 'active'"""
TASK_SCOPE = f"{TASK_FROM} WHERE {TASK_READ}"


def preferences(conn, user_id, patch=None):
    row = conn.execute("SELECT * FROM notification_preferences WHERE user_id = ?", (user_id,)).fetchone()
    current = {"enabled": dict.fromkeys(CATEGORIES, True), "timezone": WORK_TZ,
                "quiet_start": "22:00", "quiet_end": "08:00"}
    current["enabled"]["weekly_digest"] = False
    if row:
        current.update(timezone=row["timezone"], quiet_start=row["quiet_start"], quiet_end=row["quiet_end"])
        enabled = json.loads(row["enabled"])
        if "team_digest" not in enabled and "digest" in enabled:
            current["enabled"]["team_digest"] = enabled["digest"]
        current["enabled"].update(enabled)
    if patch is None:
        return current
    if not isinstance(patch, dict) or not patch or patch.keys() - current.keys():
        raise ValueError("Invalid preferences")
    enabled = patch.get("enabled", {})
    if not isinstance(enabled, dict) or enabled.keys() - CATEGORIES.keys() or any(type(value) is not bool for value in enabled.values()):
        raise ValueError("Invalid notification categories")
    current["enabled"].update(enabled)
    current.update((key, value) for key, value in patch.items() if key != "enabled")
    try:
        zone = current["timezone"]
        if not isinstance(zone, str) or len(zone) > 100:
            raise ValueError
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Choose a valid IANA timezone") from None
    start, end = current["quiet_start"], current["quiet_end"]
    if (start is None) != (end is None) or (start is not None and (start == end or any(
            not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) for value in (start, end)))):
        raise ValueError("Set both quiet hours (HH:MM), or clear both")
    conn.execute("""INSERT INTO notification_preferences VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET
        enabled=excluded.enabled, timezone=excluded.timezone, quiet_start=excluded.quiet_start, quiet_end=excluded.quiet_end""",
        (user_id, json.dumps(current["enabled"]), zone, start, end))
    return current


def quiet_until(settings, now):
    start, end = settings["quiet_start"], settings["quiet_end"]
    if start is None:
        return None
    local = datetime.fromtimestamp(now, ZoneInfo(settings["timezone"]))
    clock = local.strftime("%H:%M")
    overnight = start > end
    if not (start <= clock < end if not overnight else clock >= start or clock < end):
        return None
    day = local + timedelta(days=int(overnight and clock >= start))
    return max(now + 60, int(day.replace(hour=int(end[:2]), minute=int(end[3:]), second=0, microsecond=0, fold=1).timestamp()))


def enqueue(conn, kind, context, recipients, *, outbox_id=None, key=None):
    if not recipients:
        return
    if key is not None and conn.execute("SELECT 1 FROM notification_jobs WHERE dedupe_key = ?", (key,)).fetchone():
        return
    job = conn.execute("INSERT INTO notification_jobs (outbox_id,dedupe_key,kind,context) VALUES (?, ?, ?, ?)",
                       (outbox_id, key, kind, json.dumps(context))).lastrowid
    conn.executemany("INSERT INTO notification_deliveries (job_id,recipient_id,reasons) VALUES (?, ?, ?)",
        ((job, user, json.dumps([reason for reason in REASONS if reason in reasons])) for user, reasons in recipients.items()))


def overrun_managers(conn, task_id):
    return {row[0] for row in conn.execute("""SELECT u.id FROM tasks t JOIN departments d ON d.id=t.department_id
        JOIN organization_members m ON m.org_id=d.org_id JOIN users u ON u.id=m.user_id
        WHERE t.id=? AND (u.id=d.lead_id OR m.role='director') AND u.admission_status='active' AND u.telegram_id>0""", (task_id,))}


def task_recipients(conn, task_id, actor_id, kind, changes, context):
    if kind == "time.changed" and context.get("overruns"):
        return {user: {"overrun"} for user in overrun_managers(conn, task_id) | {context["worker_id"]}
                if conn.execute("SELECT 1 FROM users WHERE id=? AND admission_status='active' AND telegram_id>0", (user,)).fetchone()}
    roles = {r["user_id"]: r["role"] for r in conn.execute("SELECT user_id, role FROM task_assignees WHERE task_id = ?", (task_id,))}
    task = conn.execute("SELECT user_id, assigned_by_id, setter_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    setters = {task["setter_id"]} if task["setter_id"] is not None else {task["user_id"], task["assigned_by_id"]} - {None}
    watchers = {r[0] for r in conn.execute("SELECT user_id FROM task_subscribers WHERE task_id = ?", (task_id,))}
    participants = setters | roles.keys() | watchers
    recipients = defaultdict(set)
    old_roles = {r["user_id"]: r["role"] for r in changes.get("assignees", {}).get("old", [])}
    if "assignees" in changes:
        for user, role in roles.items():
            if old_roles.get(user) != role:
                recipients[user].add(role)
        for user in old_roles.keys() - roles.keys():
            recipients[user].add("removed")
    groups = {}
    if kind in ("task.archived", "task.restored"):
        groups[kind.split(".")[1]] = participants
    if kind in ("task.updated", "task.moved"):
        if "board_id" in changes:
            groups["moved_board"] = participants
        if "deadline" in changes:
            groups["due_changed"] = setters | roles.keys()
        if "priority" in changes:
            groups["priority"] = roles.keys()
        if "column" in changes and changes["column"]["new"] != changes["column"]["old"]:
            if changes.get("completed_at", {}).get("new") is not None:
                groups["done"] = setters | watchers
                groups["status"] = roles.keys() - (setters | watchers)
            else:
                groups["status"] = participants
    if kind == "comment.created":
        groups["comment"] = participants
        groups["reply"] = context.get("reply_to", [])
    if kind in ("comment.created", "comment.updated"):
        groups["mention"] = context.get("mentioned", [])
    if context.get("attachment_ids"):
        groups["attachment"] = participants
    if kind == "checklist.changed":
        groups["checklist"] = participants
    for reason, people in groups.items():
        for user in people:
            recipients[user].add(reason)
    return {user: reasons for user, reasons in recipients.items() if user != actor_id and conn.execute(
        "SELECT 1 " + TASK_SCOPE + " AND t.id = ? AND actor.telegram_id > 0", (user, task_id)).fetchone()}
