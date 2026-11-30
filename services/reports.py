import json
from collections import defaultdict
from contextlib import closing, nullcontext
from datetime import datetime, time, timedelta, timezone

from database.db import get_connection
from services.capacity import available_days, report_departments
from services.deadlines import deadline_status, work_now
from services.permissions import TASK_READ


def week_bounds(day):
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def load_values(capacity, planned, fact):
    return {"capacity_minutes": capacity, "planned_minutes": planned, "fact_minutes": fact,
            "free_minutes": capacity - planned, "overload_minutes": max(0, planned - capacity),
            "load_pct": round(planned * 100 / capacity, 1) if capacity else None, "deviation_minutes": fact - planned}


def workload(actor_id, *, start, end, scope=None, department_id=None, project_id=None, user_id=None,
             cursor=None, limit=30, now=None, connection=None, details=True):
    now = work_now() if now is None else now
    with (closing(get_connection()) if connection is None else nullcontext(connection)) as conn, (conn if connection is None else nullcontext()):
        if connection is None:
            conn.execute("BEGIN")
        role, departments = report_departments(conn, actor_id)
        manages = role in ("director", "admin") or bool(departments)
        personal = scope == "mine" or not manages
        if (scope == "team" and not manages or department_id is not None and department_id not in departments
                or personal and user_id not in (None, actor_id)):
            raise PermissionError
        dept_ids = [department_id] if department_id is not None else list(departments)
        memberships = defaultdict(set)
        for row in conn.execute("""SELECT user_id,department_id FROM department_members UNION SELECT lead_id,id FROM departments WHERE lead_id IS NOT NULL"""):
            memberships[row[0]].add(row[1])
        people = {r[0]: r[1] for r in conn.execute("""SELECT u.id,COALESCE(NULLIF(u.full_name,''),NULLIF(u.username,''),'#' || u.id)
            FROM users u JOIN organization_members m ON m.org_id=1 AND m.user_id=u.id WHERE u.admission_status='active'
            ORDER BY 2 COLLATE NOCASE, u.id""") if r[0] == actor_id and personal or not personal and memberships[r[0]].intersection(dept_ids)}
        employee_options = people
        if user_id is not None and user_id not in people:
            raise PermissionError
        if user_id is not None:
            people = {user_id: people[user_id]}
        project_options = {r[0]: r[1] for r in conn.execute(f"""SELECT DISTINCT p.id,p.name FROM projects p JOIN boards scoped_board ON scoped_board.project_id=p.id
            JOIN tasks t ON t.board_id=scoped_board.id JOIN users actor ON actor.id=? WHERE t.archived_at IS NULL AND {TASK_READ}
             AND ((? AND ? IS NULL) OR t.department_id IN (SELECT value FROM json_each(?))) ORDER BY p.name,p.id""",
                                                    (actor_id, personal, department_id, json.dumps(dept_ids)))}
        if project_id is not None and project_id not in project_options:
            raise PermissionError
        start_key, end_key = start.isoformat(), end.isoformat()
        utc_start, utc_end = (datetime.combine(day, time(), now.tzinfo).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                              for day in (start, end + timedelta(days=1)))
        subject = actor_id if personal else user_id
        rows = conn.execute(f"""WITH scoped AS (
            SELECT t.id,t.title,t.parent_task_id IS NOT NULL AS is_subtask,t.department_id,scoped_board.project_id,t.deadline,t.work_kind,
                COALESCE(c.is_done,0) AS done,c.key AS status_key,{TASK_READ} AS readable,e.estimate_state,e.planned_minutes AS estimate,
                EXISTS(SELECT 1 FROM task_assignees a WHERE a.task_id=t.id) AS assigned,
                EXISTS(SELECT 1 FROM task_assignees a WHERE a.task_id=t.id AND a.user_id=:subject) AS subject_assigned,
                EXISTS(SELECT 1 FROM task_events evt WHERE evt.task_id=t.id AND evt.created_at>=:utc_start AND evt.created_at<:utc_end
                    AND json_extract(evt.payload_json,'$.changes.completed_at.new') IS NOT NULL) AS completed,
                COALESCE(t.general_plan_minutes,0)+COALESCE(t.pending_plan_minutes,0) AS pool
            FROM tasks t JOIN task_effort e ON e.task_id=t.id LEFT JOIN columns c ON c.id=t.column_id
            LEFT JOIN boards scoped_board ON scoped_board.id=t.board_id JOIN users actor ON actor.id=:actor
            WHERE t.archived_at IS NULL AND scoped_board.archived_at IS NULL AND (:project IS NULL OR scoped_board.project_id=:project)
              AND ((:personal AND :department IS NULL) OR t.department_id IN (SELECT value FROM json_each(:departments)))
        ) SELECT * FROM scoped s WHERE :subject IS NULL OR (s.subject_assigned AND (s.readable OR NOT :personal)) OR EXISTS (
            SELECT 1 FROM time_entries e WHERE e.task_id=s.id AND e.user_id=:subject AND e.deleted_at IS NULL AND e.work_date BETWEEN :start AND :end
        ) OR EXISTS (SELECT 1 FROM capacity_allocations a WHERE a.task_id=s.id AND a.user_id=:subject AND a.work_date BETWEEN :start AND :end)
        ORDER BY s.id DESC""", {"actor": actor_id, "subject": subject, "personal": personal, "project": project_id,
                                 "department": department_id, "departments": json.dumps(dept_ids), "start": start_key, "end": end_key, "utc_start": utc_start, "utc_end": utc_end})
        tasks = {row["id"]: dict(row) for row in rows}
        capacity = available_days(conn, list(people), start, end)
        employee_days = defaultdict(lambda: defaultdict(lambda: [0, 0]))
        effort = defaultdict(lambda: [0, 0])
        task_ids = json.dumps(list(tasks))
        for index, sql in enumerate(("""SELECT task_id,user_id,work_date,planned_minutes FROM capacity_allocations
            WHERE work_date BETWEEN ? AND ? AND task_id IN (SELECT value FROM json_each(?))""",
            """SELECT task_id,user_id,work_date,duration_minutes FROM time_entries WHERE deleted_at IS NULL
            AND work_date BETWEEN ? AND ? AND task_id IN (SELECT value FROM json_each(?))""")):
            for task, person, day, minutes in conn.execute(sql, (start_key, end_key, task_ids)):
                if subject is None or subject == person:
                    effort[task][index] += minutes
                    employee_days[person][day][index] += minutes
        distribution = defaultdict(lambda: [0, 0])
        for task, estimated, allocated in conn.execute("""SELECT e.task_id,e.planned_minutes,COALESCE((SELECT SUM(a.planned_minutes)
            FROM capacity_allocations a WHERE (a.task_id,a.user_id)=(e.task_id,e.user_id)),0) FROM task_estimates e
            WHERE e.task_id IN (SELECT value FROM json_each(?)) AND (? IS NULL OR e.user_id=?)""", (task_ids, subject, subject)):
            distribution[task][0] += estimated
            distribution[task][1] += min(allocated, estimated)
        counters = dict.fromkeys(("active", "overdue", "review", "completed", "unassigned", "no_deadline", "estimate_total", "complete", "partial", "missing",
                                  "assignable_plan_minutes", "allocated_total_minutes"), 0)
        totals = defaultdict(lambda: {**counters, "planned_minutes": 0, "fact_minutes": 0})
        detail = []
        for task_id, task in tasks.items():
            due = deadline_status(task["deadline"], task["done"], now)
            active = not task["done"] and (subject is None or task["subject_assigned"])
            estimated, allocated = distribution[task_id]
            if subject is None or task["subject_assigned"] and task["readable"]:
                estimated += task["pool"]
            planned, fact = effort[task_id]
            for key in (("all", None), ("department", task["department_id"] if task["department_id"] in departments else None),
                        ("project", task["project_id"] if task["project_id"] in project_options else None)):
                group = totals[key]
                group["completed"] += task["completed"]
                group["planned_minutes"] += planned
                group["fact_minutes"] += fact
                if active:
                    group["active"] += 1
                    group["overdue"] += due == "overdue"
                    group["review"] += task["status_key"] == "review"
                    group["unassigned"] += not task["assigned"]
                    group["no_deadline"] += due == "none"
                    if task["readable"]:
                        group["estimate_total"] += 1
                        group[task["estimate_state"]] += 1
                    group["assignable_plan_minutes"] += estimated
                    group["allocated_total_minutes"] += allocated
            if details and task["readable"] and (active or planned or fact or task["completed"]) and (cursor is None or task_id < cursor) and len(detail) <= limit:
                detail.append({"id": task_id, "title": task["title"], "is_subtask": bool(task["is_subtask"]), "work_kind": task["work_kind"],
                               "active": active, "deadline_status": due, "estimate_state": task["estimate_state"], "estimate_minutes": task["estimate"],
                               "unallocated_minutes": estimated - allocated, "planned_minutes": planned, "fact_minutes": fact,
                               "deviation_minutes": fact - planned})
        employees = []
        team_weeks = defaultdict(lambda: [0, 0, 0])
        for dates in employee_days.values():
            for day, values in dates.items():
                week = week_bounds(datetime.fromisoformat(day).date())[0].isoformat()
                team_weeks[week][1] += values[0]
                team_weeks[week][2] += values[1]
        for person, name in people.items():
            weeks = defaultdict(lambda: [0, 0, 0])
            for day, minutes in capacity[person].items():
                week = week_bounds(datetime.fromisoformat(day).date())[0].isoformat()
                weeks[week][0] += minutes
                team_weeks[week][0] += minutes
                for i, value in enumerate(employee_days[person][day], 1):
                    weeks[week][i] += value
            employees.append({"id": person, "name": name, **load_values(*(sum(w[i] for w in weeks.values()) for i in range(3))),
                              "weeks": [{"start": week, **load_values(*metrics)} for week, metrics in weeks.items()]})
        def summary(values):
            shares = {state: round(100 * values[state] / values["estimate_total"], 1) if values["estimate_total"] else None
                      for state in ("complete", "partial", "missing")}
            return {**values, "estimate_coverage_pct": shares["complete"], "estimate_shares_pct": shares,
                    "allocated_pct": round(100 * values["allocated_total_minutes"] / values["assignable_plan_minutes"], 1) if values["assignable_plan_minutes"] else None,
                    "unallocated_minutes": values["assignable_plan_minutes"] - values["allocated_total_minutes"]}

        total = totals[("all", None)]
        if not personal:
            for department in dept_ids:
                totals[("department", department)]
        capacity_total = sum(e["capacity_minutes"] for e in employees)
        without_active = [values for user, dates in employee_days.items() if user not in people for values in dates.values()]
        applied_at = conn.execute("SELECT applied_at FROM schema_migrations WHERE version=13").fetchone()[0]
        since = datetime.fromisoformat(applied_at).replace(tzinfo=timezone.utc).astimezone(now.tzinfo).date()
        return {"scope": "mine" if personal else "team", "can_manage": manages, "from": start_key, "to": end_key,
                "options": {"departments": departments, "projects": project_options, "employees": employee_options},
                "summary": {**summary(total), **load_values(capacity_total, total["planned_minutes"], total["fact_minutes"]),
                            "overloaded_people": sum(e["overload_minutes"] > 0 or any(w["overload_minutes"] for w in e["weeks"]) for e in employees),
                             "other_fact_minutes": sum(v[1] for v in without_active), "since": since.isoformat()},
                "groups": {kind: [{"id": key, "name": labels.get(key, "Без группы / закрытые"), **summary(values),
                                   **(load_values(sum(e["capacity_minutes"] for e in employees if key in memberships[e["id"]]),
                                                  values["planned_minutes"], values["fact_minutes"]) if kind == "department" else {})}
                                  for (group, key), values in totals.items() if group == kind]
                           for kind, labels in (("department", departments), ("project", project_options))},
                "weeks": [{"start": w, **load_values(*values), "has_effort_data": bool(values[1] or values[2]) or
                           min(end, datetime.fromisoformat(w).date() + timedelta(days=6)) >= since}
                          for w, values in sorted(team_weeks.items())], "employees": employees,
                "tasks": detail[:limit], "next_cursor": detail[limit-1]["id"] if len(detail) > limit else None}
