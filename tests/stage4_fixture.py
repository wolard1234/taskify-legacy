"""Synthetic pilot; run only against an empty dedicated database."""
import json
import sys
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from database import db
from database.access import issue_challenge, set_admission
from database.migrations import migrate
from services.avatars import thumbnail
from services.capacity import calendar
from services.deadlines import work_now
from services.effort import change_plan, write_time
from services.notifications import preferences
from services.organization import save_structure, set_board_scope, update_employee
from services.reports import week_bounds


def seed():
    with closing(db.get_connection()) as conn:
        if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            raise RuntimeError("Synthetic fixture requires an empty database")
    names = ["Анна Соколова", "Денис Орлов", "Ирина Мельникова", "Олег Власов", "Мария Сидорова", "Евгений Попов"]
    names += [f"Сотрудник {n:02d}" for n in range(7, 31)]
    tg = list(range(98700, 98730))
    users = [db.get_or_create_user(chat, "")["id"] for chat in tg]
    admin, director, lead, employee = users[:4]
    with patch("database.access.enqueue"):
        for i, chat in enumerate(tg):
            set_admission(chat, "active", admin=i == 0)
    with closing(db.get_connection()) as conn, conn:
        conn.executemany("UPDATE users SET full_name=? WHERE id=?", zip(names, users))
        for user in users[:6]:
            preferences(conn, user, {"quiet_start": None, "quiet_end": None})
    groups = [users[2:4], users[4:14], users[14:23], users[23:] + users[:2]]
    depts, boards, projects = {}, {}, {}
    for code, group in zip(("ОПИ", "ОИКО", "ОМ", "ОА"), groups):
        board = db.add_board(admin, f"Рабочая доска · {code}")["id"]
        dept = save_structure(admin, "departments", None, {"name": code, "lead_id": group[0], "routing_board_id": board})
        project = save_structure(admin, "projects", None, {"name": f"Пилот · {code}", "owner_id": admin})
        set_board_scope(admin, board, {"department_id": dept, "project_id": project, "visibility": "private"})
        depts[code], boards[code], projects[code] = dept, board, project
        for user in group:
            update_employee(admin, user, status="active", role="admin" if user == admin else "director" if user == director else "employee",
                            primary=dept, additional=[])
            if user != admin:
                db.add_board_member(board, user_id=user, role="viewer")
    update_employee(admin, users[6], status="active", role="employee", primary=depts["ОИКО"], additional=[depts["ОМ"]])
    db.add_board_member(boards["ОПИ"], user_id=director, role="viewer")
    today = work_now().date()
    start, end = week_bounds(today)
    date_from = start.isoformat()
    period = {"start": start, "end": end}
    calendar(admin, lead, **period, change={"version": 1, "operation": "exception", "kind": "vacation", "minutes": 0,
                                          "work_date": (start + timedelta(days=4)).isoformat()})
    calendar(admin, users[4], **period, change={"version": 1, "operation": "pattern", "effective_from": date_from,
                                              "minutes": [240] * 4 + [0] * 3})
    calendar(admin, users[5], **period, change={"version": 1, "operation": "pattern", "effective_from": date_from, "minutes": [0] * 7})
    calendar(admin, users[7], **period, change={"version": 1, "operation": "exception", "kind": "absence", "minutes": 0, "work_date": date_from})
    parent = db.add_task(admin, boards["ОПИ"], None, "Сверка показателей четырёх отделов",
                         "**Синтетический пилот.** Сопоставить метрики по неделям.", assignee_id=lead, co_assignee_ids=[employee],
                         planned_start=date_from, deadline=(start - timedelta(days=1)).isoformat(), priority="high",
                         estimates={"people": [{"user_id": lead, "planned_minutes": 2520}, {"user_id": employee, "planned_minutes": 1200}]})
    task_id = parent["id"]
    version = 1
    for offset in range(4):
        for user, minutes in ((lead, 540), (employee, 300)):
            version = change_plan(task_id, admin, "allocations", {"user_id": user, "planned_minutes": minutes,
                                  "work_date": (start + timedelta(days=offset)).isoformat()}, version)["version"]
    child = db.add_task(admin, boards["ОПИ"], None, "Проверить исходные таблицы", assignee_id=employee,
                        parent_task_id=task_id, parent_version=version,
                        estimates={"people": [{"user_id": employee, "planned_minutes": 0}]})
    for user, minutes in ((lead, 180), (employee, 240)):
        version = write_time(user, task_id=task_id, version=db.get_task(task_id, user)["version"], request_key=f"fixture-{user}",
                             data={"work_date": date_from, "duration_minutes": minutes, "note": "Синтетический факт"})["version"]
    for i, (code, group) in enumerate(zip(("ОИКО", "ОМ", "ОА"), groups[1:])):
        board = boards[code]
        for j, (kind, label) in enumerate((("meeting", "Встреча"), ("recurring", "Регулярная сверка"), ("operations", "Операционная работа"))):
            task = db.add_task(admin, board, None, f"{label} · {code}", work_kind=kind, assignee_id=group[0],
                               estimates={"people": [{"user_id": group[0], "planned_minutes": 60 + 120 * j}]})
            change_plan(task["id"], admin, "allocations", {"user_id": group[0], "planned_minutes": 60,
                        "work_date": (start + timedelta(days=1)).isoformat()}, 1)
        db.add_task(admin, board, None, f"Без оценки · {code}", assignee_id=group[1])
        db.add_task(admin, board, None, f"Частичная оценка · {code}", assignee_id=group[0], co_assignee_ids=[group[2]],
                    estimates={"people": [{"user_id": group[0], "planned_minutes": 0}]})
        db.add_task(admin, board, db.get_columns(board)[-1]["id"], f"Завершённый запрос · {code}")
    private = db.add_board(admin, "Закрытая доска ОПИ")
    set_board_scope(admin, private["id"], {"department_id": depts["ОПИ"], "visibility": "private"})
    hidden = db.add_task(admin, private["id"], None, "ЗАКРЫТЫЙ МАРКЕР · ОПИ")
    return {"admin": admin, "director": director, "lead": lead, "employee": employee, "users": users, "departments": depts, "boards": boards,
            "projects": projects, "task": task_id, "child": child["id"], "hidden": hidden["id"], "start": date_from, "end": end.isoformat(), "today": today.isoformat()}


if __name__ == "__main__":
    command, metadata, *args = sys.argv[1:]
    path = Path(metadata)
    if command == "seed":
        migrate()
        path.write_text(json.dumps(seed(), ensure_ascii=False), encoding="utf-8")
    elif command == "login":
        ids = json.loads(path.read_text(encoding="utf-8"))
        print(json.dumps({**ids, "login": {name: issue_challenge(ids[name], f"/tasks/{ids['task']}")
                                            for name in ("admin", "director", "lead", "employee")}}, ensure_ascii=False))
    elif command == "avatars":
        portraits, = map(Path, args)
        users = json.loads(path.read_text(encoding="utf-8"))["users"]
        with closing(db.get_connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            actual = sorted((row[0], row[1]) for row in conn.execute("SELECT id, telegram_id FROM users"))
            if actual != list(zip(users, range(98700, 98730), strict=True)):
                raise RuntimeError("Not the isolated synthetic fixture")
            photos = []
            for index, user in enumerate(users, 1):
                with (portraits / f"{index:02}.jpg").open("rb") as file:
                    photos.append((user, thumbnail(file)))
            conn.executemany("INSERT OR IGNORE INTO profile_photos (user_id, source, remote_id, content) VALUES (?, 'telegram', 'synthetic', ?)", photos)
        print(f"Synthetic portraits: {len(photos)}")
    else:
        raise SystemExit("Use seed, login or avatars with a path to synthetic fixture metadata")
