from collections import defaultdict
from contextlib import closing
from datetime import timedelta

from database.db import TaskConflict, get_connection
from services.effort import work_date
from services.events import record_audit
from services.permissions import organization_role

DEFAULT_PATTERN = (480, 480, 480, 480, 480, 0, 0)
EXCEPTIONS = {"holiday": "Выходной", "vacation": "Отпуск", "absence": "Отсутствие", "adjustment": "Изменённый график"}


def available_days(conn, users, start, end):
    if not users:
        return {}
    placeholders = ','.join('?' for _ in users)
    patterns = defaultdict(dict)
    for user, effective, weekday, minutes in conn.execute(f"""SELECT user_id,effective_from,weekday,available_minutes
        FROM work_patterns p WHERE user_id IN ({placeholders}) AND effective_from<=? AND (effective_from>=? OR effective_from=(
            SELECT MAX(effective_from) FROM work_patterns q WHERE q.user_id=p.user_id AND q.effective_from<?))
        ORDER BY user_id,effective_from,weekday""", (*users, end.isoformat(), start.isoformat(), start.isoformat())):
        patterns[user].setdefault(effective, list(DEFAULT_PATTERN))[weekday] = minutes
    exceptions = {(user, day): minutes for user, day, minutes in conn.execute(f"""SELECT user_id,work_date,available_minutes
        FROM calendar_exceptions WHERE user_id IN ({placeholders}) AND work_date BETWEEN ? AND ?""", (*users, start.isoformat(), end.isoformat()))}
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    result = {}
    for user in users:
        current, schedules = DEFAULT_PATTERN, iter(patterns[user].items())
        next_pattern = next(schedules, None)
        result[user] = {}
        for day in days:
            key = day.isoformat()
            while next_pattern and key >= next_pattern[0]:
                current = next_pattern[1]
                next_pattern = next(schedules, None)
            result[user][key] = exceptions.get((user, key), current[day.weekday()])
    return result


def report_departments(conn, actor_id):
    role = organization_role(conn, actor_id)
    if role is None:
        raise PermissionError
    rows = conn.execute("SELECT id,name FROM departments WHERE org_id=1 AND (? IN ('director','admin') OR lead_id=?) ORDER BY name,id",
                        (role, actor_id))
    return role, {r[0]: r[1] for r in rows}


def calendar(actor_id, user_id, *, start, end, change=None):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN" if change is None else "BEGIN IMMEDIATE")
        role, departments = report_departments(conn, actor_id)
        user = conn.execute("""SELECT u.id,COALESCE(NULLIF(u.full_name,''),NULLIF(u.username,''),'#' || u.id) AS name
            FROM users u JOIN organization_members m ON m.user_id=u.id AND m.org_id=1 WHERE u.id=? AND u.admission_status='active'""",
                            (user_id,)).fetchone()
        manages = role in ("director", "admin") or any(row[0] in departments for row in conn.execute("""SELECT department_id
            FROM department_members WHERE user_id=? UNION SELECT id FROM departments WHERE lead_id=?""", (user_id, user_id)))
        if user is None or not manages and (user_id != actor_id or change is not None):
            raise PermissionError
        revision = conn.execute("SELECT version FROM calendar_revisions WHERE user_id=?", (user_id,)).fetchone()
        version = revision[0] if revision else 1
        if change is not None:
            if type(change.get("version")) is not int or change["version"] != version:
                raise TaskConflict("Календарь изменился. Сверьте актуальные данные.")
            operation = change.get("operation")
            if operation in ("pattern", "delete_pattern") and change.keys() == ({"version", "operation", "effective_from", "minutes"} if operation == "pattern" else {"version", "operation", "effective_from"}):
                effective = work_date(change["effective_from"]).isoformat()
                old = [r[0] for r in conn.execute("SELECT available_minutes FROM work_patterns WHERE user_id=? AND effective_from=? ORDER BY weekday", (user_id, effective))] or None
                new = change.get("minutes")
                if operation == "pattern" and (not isinstance(new, list) or len(new) != 7 or any(type(m) is not int or not 0 <= m <= 1440 for m in new)):
                    raise ValueError("Укажите 7 значений от 0 до 1440 минут, с понедельника.")
                if old != new:
                    conn.execute("DELETE FROM work_patterns WHERE user_id=? AND effective_from=?", (user_id, effective))
                    if new is not None:
                        conn.executemany("INSERT INTO work_patterns VALUES (?,?,?,?)", ((user_id, effective, i, m) for i, m in enumerate(new)))
                day = effective
            elif operation in ("exception", "delete_exception") and change.keys() == ({"version", "operation", "work_date", "kind", "minutes"} if operation == "exception" else {"version", "operation", "work_date"}):
                day = work_date(change["work_date"]).isoformat()
                row = conn.execute("SELECT kind,available_minutes AS minutes FROM calendar_exceptions WHERE user_id=? AND work_date=?", (user_id, day)).fetchone()
                old = dict(row) if row else None
                new = None
                if operation == "exception":
                    kind, minutes = change["kind"], change["minutes"]
                    if not isinstance(kind, str) or kind not in EXCEPTIONS or type(minutes) is not int or not 0 <= minutes <= 1440 or kind != "adjustment" and minutes != 0:
                        raise ValueError("Отпуск, выходной и отсутствие дают 0 рабочих минут.")
                    new = {"kind": kind, "minutes": minutes}
                if new is not None:
                    conn.execute("""INSERT INTO calendar_exceptions VALUES (?,?,?,?) ON CONFLICT DO UPDATE SET
                        available_minutes=excluded.available_minutes,kind=excluded.kind""", (user_id, day, new["minutes"], new["kind"]))
                elif old is not None:
                    conn.execute("DELETE FROM calendar_exceptions WHERE user_id=? AND work_date=?", (user_id, day))
            else:
                raise ValueError("Неизвестная операция календаря.")
            if old != new:
                version += 1
                conn.execute("INSERT INTO calendar_revisions VALUES (?,?) ON CONFLICT DO UPDATE SET version=excluded.version", (user_id, version))
                record_audit(conn, actor_id, f"calendar.{operation}", "user", user_id, old={"date": day, "value": old}, new={"date": day, "value": new})
        patterns = defaultdict(list)
        for row in conn.execute("SELECT effective_from,available_minutes FROM work_patterns WHERE user_id=? ORDER BY effective_from,weekday", (user_id,)):
            patterns[row[0]].append(row[1])
        return {"user": dict(user), "can_manage": manages, "version": version, "default_pattern": DEFAULT_PATTERN,
                "patterns": dict(patterns), "days": available_days(conn, [user_id], start, end)[user_id],
                "exceptions": [dict(row) for row in conn.execute("""SELECT work_date,kind,available_minutes AS minutes FROM calendar_exceptions
                    WHERE user_id=? AND work_date BETWEEN ? AND ? ORDER BY work_date""", (user_id, start.isoformat(), end.isoformat()))]}
