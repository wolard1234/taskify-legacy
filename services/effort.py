import json
import re
from contextlib import closing
from datetime import date
from hashlib import sha256

from services.deadlines import work_now
from services.events import record_task_event

WORK_KINDS = {"task": "Задача", "meeting": "Встреча", "recurring": "Регулярная работа", "operations": "Операционная работа"}
EFFORT_FIELDS = ("planned_minutes", "fact_minutes", "rollup_planned_minutes", "rollup_fact_minutes", "estimate_state")


def minutes_label(value, *, english=False):
    if value is None:
        return "Not set" if english else "Не задано"
    hours, minutes = divmod(abs(value), 60)
    hour_unit, minute_unit = ("h", "min") if english else ("ч", "мин")
    return ("−" if value < 0 else "") + " ".join(part for part in (f"{hours} {hour_unit}" if hours else "", f"{minutes} {minute_unit}" if minutes or not hours else "") if part)


def work_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Укажите дату в формате ГГГГ-ММ-ДД.")
    return date.fromisoformat(value)


def estimate_plan(conn, task_id):
    task = conn.execute("SELECT general_plan_minutes,pending_plan_minutes,retained_plan_minutes FROM tasks WHERE id=?", (task_id,)).fetchone()
    people = {r[0]: r[1] for r in conn.execute("SELECT user_id,planned_minutes FROM task_estimates WHERE task_id=? ORDER BY user_id", (task_id,))}
    return {"general_minutes": task[0], "pending_minutes": task[1], "retained_minutes": task[2],
            "people": [{"user_id": user, "planned_minutes": value} for user, value in people.items()]}


def save_estimates(conn, task_id, actor_id, data):
    if (not isinstance(data, dict) or data.keys() - {"general_minutes", "people", "transfer_minutes"}
            or not isinstance(data.get("people", []), list) or len(data.get("people", [])) > 101):
        raise ValueError("Проверьте формат оценок.")
    general, transfer = data.get("general_minutes"), data.get("transfer_minutes", 0)
    if (general is not None and (type(general) is not int or not 0 <= general <= 525600)
            or type(transfer) is not int or not 0 <= transfer <= 525600 * 101):
        raise ValueError("Укажите целое число минут плана.")
    before = estimate_plan(conn, task_id)
    old = {entry["user_id"]: entry["planned_minutes"] for entry in before["people"]}
    assignees = {r[0]: r[1] == "active" for r in conn.execute("""SELECT a.user_id,u.admission_status FROM task_assignees a
        JOIN users u ON u.id=a.user_id WHERE a.task_id=?""", (task_id,))}
    new = {user: value for user, value in old.items() if not assignees[user]}
    seen = set()
    for entry in data.get("people", []):
        if not isinstance(entry, dict) or entry.keys() != {"user_id", "planned_minutes"}:
            raise ValueError("Проверьте формат оценок.")
        user, value = entry["user_id"], entry["planned_minutes"]
        if (type(user) is not int or user in seen or not assignees.get(user)
                or value is not None and (type(value) is not int or not 0 <= value <= 525600)):
            raise ValueError("Оценки задаются в целых минутах для действующих исполнителей.")
        seen.add(user)
        if value is not None:
            new[user] = value
    if assignees and general is not None:
        raise ValueError("Для назначенной задачи задавайте персональные оценки.")
    for user, scheduled in conn.execute("SELECT user_id,SUM(planned_minutes) FROM capacity_allocations WHERE task_id=? GROUP BY user_id", (task_id,)):
        if user in assignees and user in old and (user not in new or new[user] < scheduled) and old.get(user) != new.get(user):
            raise ValueError("Сначала сократите распределение по датам.")
    pending = before["pending_minutes"]
    increases = sum(max(0, value - old.get(user, 0)) for user, value in new.items())
    if transfer > min(pending or 0, increases):
        raise ValueError("Перенос из пула не может превышать добавленные персональные минуты.")
    if transfer:
        pending = (pending - transfer) or None
    if before["general_minutes"] != general or before["pending_minutes"] != pending:
        conn.execute("UPDATE tasks SET general_plan_minutes=?,pending_plan_minutes=? WHERE id=?", (general, pending, task_id))
    conn.executemany("DELETE FROM task_estimates WHERE task_id=? AND user_id=?", ((task_id, user) for user in old.keys() - new.keys()))
    conn.executemany("""INSERT INTO task_estimates(task_id,user_id,planned_minutes,updated_by_id) VALUES (?,?,?,?)
        ON CONFLICT(task_id,user_id) DO UPDATE SET planned_minutes=excluded.planned_minutes,
        updated_by_id=excluded.updated_by_id,updated_at=datetime('now')""",
        ((task_id, user, value, actor_id) for user, value in new.items() if old.get(user) != value))
    return {"old": before, "new": estimate_plan(conn, task_id)}


def reassign_plan(conn, task_id, old_roles, new_roles):
    before = estimate_plan(conn, task_id)
    general, pending, retained = (before[key] for key in ("general_minutes", "pending_minutes", "retained_minutes"))
    if new_roles and general is not None:
        pending, general = (pending or 0) + general, None
    released = []
    today = work_now().date().isoformat()
    for user in sorted(old_roles.keys() - new_roles.keys()):
        estimate = next((row["planned_minutes"] for row in before["people"] if row["user_id"] == user), None)
        if estimate is not None:
            actual = conn.execute("SELECT COALESCE(SUM(duration_minutes),0) FROM time_entries WHERE task_id=? AND user_id=? AND deleted_at IS NULL",
                                  (task_id, user)).fetchone()[0]
            consumed = min(estimate, actual)
            pending = (pending or 0) + estimate - consumed
            retained = (retained or 0) + consumed
            conn.execute("DELETE FROM task_estimates WHERE task_id=? AND user_id=?", (task_id, user))
        released.extend(dict(row) for row in conn.execute("""DELETE FROM capacity_allocations
            WHERE task_id=? AND user_id=? AND work_date>=? RETURNING user_id,work_date,planned_minutes""",
            (task_id, user, today)))
    if not new_roles and pending is not None:
        general, pending = (general or 0) + pending, None
    conn.execute("UPDATE tasks SET general_plan_minutes=?,pending_plan_minutes=?,retained_plan_minutes=? WHERE id=?",
                 (general, pending, retained, task_id))
    after = estimate_plan(conn, task_id)
    return {**({"estimates": {"old": before, "new": after}} if before != after else {}),
            **({"allocations": {"old": released, "new": []}} if released else {})}


def task_effort(task_id, actor_id, *, cursor=None):
    from database.db import SCOPED_TASKS, get_connection

    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        task = conn.execute(SCOPED_TASKS + " AND t.id=?", (actor_id, task_id)).fetchone()
        if task is None:
            raise PermissionError
        estimate = estimate_plan(conn, task_id)
        people = [dict(row) for row in conn.execute("""SELECT u.id AS user_id,u.admission_status='active' AS active,
            COALESCE(NULLIF(u.full_name,''),NULLIF(u.username,''),'#' || u.id) AS name, e.planned_minutes,
            (SELECT COALESCE(SUM(l.duration_minutes),0) FROM time_entries l WHERE l.task_id=a.task_id AND l.user_id=u.id AND l.deleted_at IS NULL) AS fact_minutes
            FROM task_assignees a JOIN users u ON u.id=a.user_id LEFT JOIN task_estimates e ON (e.task_id,e.user_id)=(a.task_id,a.user_id)
            WHERE a.task_id=? ORDER BY (a.role='co'),u.id""", (task_id,))]
        allocations = [dict(row) for row in conn.execute("SELECT user_id,work_date,planned_minutes FROM capacity_allocations WHERE task_id=? ORDER BY work_date,user_id", (task_id,))]
        rows = conn.execute("""SELECT e.id,e.user_id,e.work_date,e.duration_minutes,e.note,e.version,
            COALESCE(NULLIF(u.full_name,''),NULLIF(u.username,''),'#' || u.id) AS name FROM time_entries e JOIN users u ON u.id=e.user_id
            WHERE e.task_id=? AND e.deleted_at IS NULL AND (? IS NULL OR e.id<?) ORDER BY e.id DESC LIMIT 51""", (task_id, cursor, cursor)).fetchall()
        plan, fact = task["planned_minutes"], task["fact_minutes"]
        return {**{key: task[key] for key in (*EFFORT_FIELDS, "version", "work_kind")},
                "remaining_minutes": None if plan is None else max(plan - fact, 0),
                "deviation_minutes": None if plan is None else fact - plan,
                "deviation_pct": round((fact - plan) / plan * 100, 1) if plan else None,
                "can_plan": bool(task["can_plan"]), "can_log": not task["archived_at"] and any(p["active"] and p["user_id"] == actor_id for p in people),
                "people": people, "allocations": allocations, **{k: v for k, v in estimate.items() if k != "people"},
                "entries": [{**row, "can_edit": not task["archived_at"] and row["user_id"] == actor_id} for row in rows[:50]],
                "next_cursor": rows[49]["id"] if len(rows) > 50 else None}


def change_plan(task_id, actor_id, operation, data, version):
    from database.db import SCOPED_TASKS, TaskConflict, get_connection
    from services.capacity import available_days

    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        task = conn.execute(SCOPED_TASKS + " AND t.id=?", (actor_id, task_id)).fetchone()
        if task is None or not task["can_plan"]:
            raise PermissionError
        if task["version"] != version:
            raise TaskConflict("Задача изменилась. Сверьте актуальные данные.")
        if operation == "estimates":
            changes = {"estimates": save_estimates(conn, task_id, actor_id, data)}
        else:
            if data.keys() != {"user_id", "work_date", "planned_minutes"}:
                raise ValueError("Укажите исполнителя, дату и минуты.")
            user, day, value = data["user_id"], work_date(data["work_date"]), data["planned_minutes"]
            if type(user) is not int or not 0 < user < 2**63 or type(value) is not int or not 0 <= value <= 1440:
                raise ValueError("Распределение на день: от 0 до 1440 целых минут.")
            identity = (task_id, user, day.isoformat())
            old = conn.execute("SELECT planned_minutes FROM capacity_allocations WHERE (task_id,user_id,work_date)=(?,?,?)", identity).fetchone()
            previous = old[0] if old else 0
            if value == previous:
                return {"version": version}
            if value:
                estimate = conn.execute("""SELECT e.planned_minutes, (SELECT COALESCE(SUM(a.planned_minutes),0) FROM capacity_allocations a
                    WHERE (a.task_id,a.user_id)=(e.task_id,e.user_id)) AS allocated FROM task_estimates e JOIN users u ON u.id=e.user_id
                    WHERE e.task_id=? AND e.user_id=? AND u.admission_status='active'""", (task_id, user)).fetchone()
                if estimate is None or estimate["allocated"] - previous + value > estimate["planned_minutes"]:
                    raise ValueError("Распределение превышает персональную оценку или оценка не задана.")
                if value > previous and not available_days(conn, [user], day, day)[user][day.isoformat()]:
                    raise ValueError("У исполнителя нет рабочих часов на эту дату.")
                conn.execute("INSERT INTO capacity_allocations VALUES (?,?,?,?) ON CONFLICT DO UPDATE SET planned_minutes=excluded.planned_minutes", (*identity, value))
            else:
                conn.execute("DELETE FROM capacity_allocations WHERE (task_id,user_id,work_date)=(?,?,?)", identity)
            changes = {"allocations": {side: {**data, "planned_minutes": minutes} if minutes else None
                                       for side, minutes in (("old", previous), ("new", value))}}
        if any(change["old"] != change["new"] for change in changes.values()):
            version += 1
            conn.execute("UPDATE tasks SET version=?,updated_at=datetime('now') WHERE id=?", (version, task_id))
            record_task_event(conn, task_id, actor_id, "web", f"task.{operation}", version, changes)
        return {"version": version}


def write_time(actor_id, *, task_id=None, entry_id=None, version, data, request_key=None, source="web", delete=False):
    from database.db import SCOPED_TASKS, TaskConflict, get_connection

    new = entry_id is None
    if not delete:
        if data.keys() - {"work_date", "duration_minutes", "note"}:
            raise ValueError("Проверьте поля записи времени.")
        day, value, note = work_date(data.get("work_date")), data.get("duration_minutes"), data.get("note", "")
        if day > work_now().date() or type(value) is not int or not 0 < value <= 1440 or not isinstance(note, str) or len(note) > 500:
            raise ValueError("Укажите прошедшую или текущую дату, 1–1440 целых минут и примечание до 500 символов.")
    if new and (not isinstance(request_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_key)):
        raise ValueError("Для записи времени нужен ключ операции.")
    fields = ("id", "user_id", "work_date", "duration_minutes", "note", "version")
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = None
        if not new:
            previous = conn.execute("SELECT * FROM time_entries WHERE id=? AND user_id=? AND deleted_at IS NULL", (entry_id, actor_id)).fetchone()
            if previous is None:
                raise PermissionError
            task_id = previous["task_id"]
        task = conn.execute(SCOPED_TASKS + " AND t.id=?", (actor_id, task_id)).fetchone()
        if task is None:
            raise PermissionError
        if new:
            identity = (actor_id, f"{source}:time.create", request_key)
            payload = sha256(json.dumps((task_id, day.isoformat(), value, note), ensure_ascii=False).encode()).hexdigest()
            replay = conn.execute("SELECT payload_hash,response_json FROM operation_requests WHERE (actor_id,operation,request_key)=(?,?,?)", identity).fetchone()
            if replay:
                if replay["payload_hash"] != payload:
                    raise TaskConflict("Ключ операции уже использован с другими данными.")
                return json.loads(replay["response_json"])
            if not conn.execute("SELECT 1 FROM task_assignees WHERE task_id=? AND user_id=?", (task_id, actor_id)).fetchone():
                raise PermissionError
        if task["archived_at"] or (task if new else previous)["version"] != version:
            raise TaskConflict("Версия изменилась или задача в архиве. Сверьте актуальные данные.")
        old = {key: previous[key] for key in fields} if previous else None
        if delete:
            conn.execute("UPDATE time_entries SET deleted_at=datetime('now'),updated_at=datetime('now'),version=version+1 WHERE id=?", (entry_id,))
            entry = None
        else:
            if new:
                entry_id = conn.execute("INSERT INTO time_entries(task_id,user_id,work_date,duration_minutes,note) VALUES (?,?,?,?,?)",
                                        (task_id, actor_id, day.isoformat(), value, note)).lastrowid
            else:
                if (old["work_date"], old["duration_minutes"], old["note"]) == (day.isoformat(), value, note):
                    return {"version": task["version"], "entry": old}
                conn.execute("UPDATE time_entries SET work_date=?,duration_minutes=?,note=?,version=version+1,updated_at=datetime('now') WHERE id=?",
                             (day.isoformat(), value, note, entry_id))
            row = conn.execute("SELECT * FROM time_entries WHERE id=?", (entry_id,)).fetchone()
            entry = {key: row[key] for key in fields}
        version = task["version"] + 1
        conn.execute("UPDATE tasks SET version=?,updated_at=datetime('now') WHERE id=?", (version, task_id))
        delta = (entry["duration_minutes"] if entry else 0) - (old["duration_minutes"] if old else 0)
        personal = conn.execute("""SELECT e.planned_minutes,(SELECT COALESCE(SUM(duration_minutes),0) FROM time_entries
            WHERE task_id=e.task_id AND user_id=e.user_id AND deleted_at IS NULL) AS fact FROM task_estimates e
            WHERE task_id=? AND user_id=?""", (task_id, actor_id)).fetchone()
        thresholds = []
        for target, plan, fact in ((0, task["planned_minutes"] if task["estimate_state"] == "complete" else None, task["fact_minutes"] + delta),
                                   (actor_id, personal["planned_minutes"] if personal else None, personal["fact"] if personal else 0)):
            if plan is not None and fact - delta <= plan < fact and conn.execute("INSERT OR IGNORE INTO effort_overruns VALUES (?,?,?)",
                                                                                 (task_id, target, plan)).rowcount:
                thresholds.append({"user_id": target, "plan": plan})
        record_task_event(conn, task_id, actor_id, source, "time.changed", version, {"time": {"old": old, "new": entry}},
                          context={"overruns": thresholds, "worker_id": actor_id} if thresholds else None)
        result = {"version": version, "entry": entry}
        if new:
            conn.execute("INSERT INTO operation_requests (actor_id,operation,request_key,payload_hash,resource_id,response_json) VALUES (?,?,?,?,?,?)",
                         (*identity, payload, task_id, json.dumps(result, ensure_ascii=False)))
        return result
