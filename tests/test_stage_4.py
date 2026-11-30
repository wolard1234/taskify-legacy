from contextlib import closing
from datetime import datetime, timedelta
from os import getenv
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from bot.scheduler import deliver_notification, schedule_notifications
from database import db
from database.access import set_admission
from database.migrations import migrate
from services.deadlines import work_now
from services.capacity import calendar
from services.effort import change_plan, task_effort, write_time
from services.notifications import preferences
from services.reports import week_bounds
from tests.stage4_fixture import seed
from tests.support import sign_in
from web.app import app


class StageFourTests(IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(db, "DB_PATH", root / "stage4.db"))
        self.enterContext(patch.dict(app.config, SECRET_KEY="stage4-synthetic-only-" * 2, TESTING=True))
        migrate()
        self.fixture = seed()
        self.admin, self.lead, self.worker, self.task = (self.fixture[k] for k in ("admin", "lead", "employee", "task"))
        self.board = self.fixture["boards"]["ОПИ"]
        self.dept = self.fixture["departments"]["ОПИ"]
        self.start, self.end = self.fixture["start"], self.fixture["end"]
        self.window = {"from": self.start, "to": self.end}
        self.client = app.test_client()
        sign_in(self.client, self.admin)

    def test_manual_week_benchmark_coverage_and_scoped_views(self):
        scope = dict(self.window, department_id=self.dept)
        for route in ("summary", "departments", "workload", "plan-fact"):
            result = self.client.get(f"/api/reports/{route}", query_string=scope)
            self.assertEqual(result.status_code, 200, result.get_data(as_text=True))
            data = result.json
            s = data["summary"]
            self.assertEqual([s[k] for k in ("planned_minutes", "capacity_minutes", "fact_minutes", "load_pct", "free_minutes", "unallocated_minutes", "allocated_pct")],
                             [3360, 4320, 420, 77.8, 960, 360, 90.3])
            self.assertEqual([s[k] for k in ("active", "complete", "estimate_total", "missing", "partial", "overdue", "completed", "overloaded_people")],
                             [3, 2, 3, 1, 0, 1, 0, 1])
            self.assertEqual(s["estimate_shares_pct"], {"complete": 66.7, "partial": 0.0, "missing": 33.3})
            self.assertEqual([(e["id"], e["planned_minutes"], e["capacity_minutes"], e["load_pct"], e["free_minutes"]) for e in data["employees"]],
                             [(self.lead, 2160, 1920, 112.5, -240), (self.worker, 1200, 2400, 50.0, 1200)])
        org = self.client.get("/api/reports/summary", query_string=self.window).json
        self.assertEqual(len(org["employees"]), 30)
        self.assertEqual(org["summary"]["capacity_minutes"], 30 * 2400 - 480 - 1440 - 2400 - 480)
        self.assertEqual(org["summary"]["completed"], 3)
        for path in ("/analytics", "/workload", f"/work-calendars/{self.lead}", f"/tasks/{self.task}", "/tasks", "/"):
            self.assertEqual(self.client.get(path, query_string=self.window).status_code, 200, path)
        sign_in(self.client, self.lead)
        scoped = self.client.get("/api/reports/summary", query_string=scope).json
        self.assertEqual(scoped["summary"]["active"], 3)
        self.assertEqual(scoped["summary"]["estimate_total"], 2)
        self.assertNotIn(self.fixture["hidden"], [item["id"] for item in scoped["tasks"]])
        self.assertNotIn("ЗАКРЫТЫЙ МАРКЕР", self.client.get("/analytics", query_string=scope).get_data(as_text=True))
        self.assertEqual(self.client.get("/api/reports/workload", query_string=dict(self.window, department_id=self.fixture["departments"]["ОМ"])).status_code, 404)
        sign_in(self.client, self.worker)
        personal = self.client.get("/api/reports/workload", query_string=self.window).json
        self.assertEqual((personal["summary"]["planned_minutes"], personal["summary"]["fact_minutes"]), (1200, 240))
        self.assertEqual(self.client.get("/api/reports/workload?scope=team").status_code, 404)
        self.assertEqual(self.client.get(f"/api/work-calendars/{self.lead}").status_code, 404)

    def test_report_project_employee_and_pagination(self):
        project = self.fixture["projects"]["ОПИ"]
        base = dict(self.window, project_id=project, department_id=self.dept, user_id=self.worker)
        report = self.client.get("/api/reports/workload", query_string=base).json
        self.assertEqual([e["id"] for e in report["employees"]], [self.worker])
        self.assertEqual((report["summary"]["planned_minutes"], report["summary"]["fact_minutes"], report["summary"]["estimate_total"]), (1200, 240, 2))
        self.assertEqual([t["id"] for t in report["tasks"]], [self.fixture["child"], self.task])
        for n in range(30):
            db.add_task(self.admin, self.board, None, f"Страница отчёта {n}", assignee_id=self.worker)
        path = "/api/reports/workload"
        first = self.client.get(path, query_string=base).json
        second = self.client.get(path, query_string=dict(base, cursor=first["next_cursor"])).json
        self.assertEqual(first["summary"], second["summary"])
        self.assertEqual(len(first["tasks"]), 30)
        self.assertEqual([t["id"] for t in second["tasks"]], [self.fixture["child"], self.task])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(self.client.get(path, query_string=dict(base, project_id="invalid")).status_code, 400)
        sign_in(self.client, self.lead)
        self.assertEqual(self.client.get(path, query_string=dict(self.window, project_id=self.fixture["projects"]["ОМ"])).status_code, 404)

    def test_work_date_boundary_without_double_counting_child(self):
        monday = datetime.fromisoformat(self.start).replace(tzinfo=ZoneInfo("Europe/Moscow"))
        sunday = (monday - timedelta(days=1)).date().isoformat()
        sign_in(self.client, self.worker)
        child = self.fixture["child"]
        path = f"/api/tasks/{child}/time-entries"
        body = {"version": db.get_task(child, self.worker)["version"], "work_date": self.start, "duration_minutes": 30}
        with patch("services.effort.work_now", return_value=monday - timedelta(seconds=1)):
            self.assertEqual(self.client.post(path, json=body, headers={"Idempotency-Key": "monday"}).status_code, 400)
            result = self.client.post(path, json=dict(body, work_date=sunday, duration_minutes=20), headers={"Idempotency-Key": "sunday"})
            self.assertEqual(result.status_code, 201)
        with patch("services.effort.work_now", return_value=monday):
            result = self.client.post(path, json=dict(body, version=result.json["version"]), headers={"Idempotency-Key": "monday"})
            self.assertEqual(result.status_code, 201)
        self.assertEqual(db.get_task(self.task, self.worker)["rollup_fact_minutes"], 470)
        report = self.client.get("/api/reports/workload", query_string=self.window).json
        self.assertEqual(report["summary"]["fact_minutes"], 270)
        self.assertEqual({row["id"]: row["fact_minutes"] for row in report["tasks"]}, {self.task: 240, child: 30})
        self.assertEqual(self.client.get("/api/reports/workload", query_string={"from": sunday, "to": sunday}).json["summary"]["fact_minutes"], 20)

    def test_create_plan_correct_fact_idempotency_and_archive(self):
        created = self.client.post("/api/tasks", json={"board_id": self.board, "title": "Трудозатраты 10 часов", "assignee_id": self.lead,
            "co_assignee_ids": [self.worker], "estimates": {"people": [{"user_id": self.lead, "planned_minutes": 360},
                                                                         {"user_id": self.worker, "planned_minutes": 240}]}})
        self.assertEqual(created.status_code, 201, created.get_data(as_text=True))
        task = created.json["id"]
        path = f"/api/tasks/{task}"
        for version, actor, minutes in ((1, self.lead, 180), (2, self.worker, 240)):
            sign_in(self.client, actor)
            body = {"version": version, "work_date": self.start, "duration_minutes": minutes}
            headers = {"Idempotency-Key": "same-key-per-actor"}
            result = self.client.post(path + "/time-entries", json=body, headers=headers)
            self.assertEqual(result.status_code, 201, result.get_data(as_text=True))
            self.assertEqual(self.client.post(path + "/time-entries", json=body, headers=headers).json, result.json)
            self.assertEqual(self.client.post(path + "/time-entries", json=dict(body, duration_minutes=11), headers=headers).status_code, 409)
        effort = self.client.get(path + "/effort").json
        self.assertEqual([effort[key] for key in ("planned_minutes", "fact_minutes", "remaining_minutes", "deviation_minutes", "deviation_pct", "estimate_state")],
                         [600, 420, 180, -180, -30.0, "complete"])
        entry = f"/api/time-entries/{result.json['entry']['id']}"
        self.assertEqual(self.client.patch(entry, json={"version": 9, "work_date": self.start, "duration_minutes": 250}).status_code, 409)
        changed = self.client.patch(entry, json={"version": 1, "work_date": self.start, "duration_minutes": 250, "note": "Исправлено"})
        self.assertEqual(changed.json["entry"]["version"], 2)
        self.assertEqual(self.client.delete(entry, json={"version": 2}).status_code, 200)
        sign_in(self.client, self.admin)
        snapshot = self.client.get(path + "/effort").json
        self.assertEqual(self.client.post(path + "/archive", json={"version": snapshot["version"]}).status_code, 200)
        archived = self.client.get(path + "/effort").json
        self.assertEqual((archived["fact_minutes"], archived["can_plan"], archived["can_log"]), (180, False, False))
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND event_type='time.changed'", (task,)).fetchone()[0], 4)

    def test_transfer_dates_zero_and_acl_rollup(self):
        task = db.add_task(self.admin, self.board, None, "Передача", estimates={"general_minutes": 360})["id"]
        db.update_task(task, self.admin, {"assignee_id": self.lead}, version=1)
        self.assertEqual((task_effort(task, self.admin)["estimate_state"], task_effort(task, self.admin)["pending_minutes"]), ("missing", 360))
        change_plan(task, self.admin, "estimates", {"people": [{"user_id": self.lead, "planned_minutes": 360}], "transfer_minutes": 360}, 2)
        write_time(self.lead, task_id=task, version=3, request_key="transfer", data={"work_date": self.start, "duration_minutes": 120})
        db.update_task(task, self.admin, {"assignee_id": self.worker}, version=4)
        effort = task_effort(task, self.admin)
        self.assertEqual((effort["retained_minutes"], effort["pending_minutes"], effort["fact_minutes"], effort["entries"][0]["user_id"]), (120, 240, 120, self.lead))
        version = change_plan(task, self.admin, "estimates", {"people": [{"user_id": self.worker, "planned_minutes": 240}], "transfer_minutes": 240}, 5)["version"]
        next_monday = (work_now().date() + timedelta(days=7 - work_now().date().weekday())).isoformat()
        version = change_plan(task, self.admin, "allocations", {"user_id": self.worker, "work_date": next_monday, "planned_minutes": 240}, version)["version"]
        period = self.client.get("/api/reports/workload", query_string=dict(self.window, department_id=self.dept)).json
        self.assertEqual(period["summary"]["planned_minutes"], 3360)
        self.assertEqual(period["summary"]["fact_minutes"], 540)
        next_week = self.client.get("/api/reports/workload", query_string={"from": next_monday, "to": next_monday, "department_id": self.dept}).json
        self.assertEqual((next_week["summary"]["planned_minutes"], next_week["summary"]["fact_minutes"]), (240, 0))
        child = db.add_task(self.admin, self.board, None, "Доступная только по доске", parent_task_id=task, parent_version=version,
                            estimates={"general_minutes": 30})["id"]
        db.remove_board_member(self.board, self.worker, self.admin)
        self.assertEqual(db.get_task(task, self.admin)["rollup_planned_minutes"], 390)
        self.assertEqual(db.get_task(task, self.worker)["rollup_planned_minutes"], 360)
        self.assertIsNone(db.get_task(child, self.worker))
        self.assertEqual(task_effort(self.fixture["child"], self.admin)["planned_minutes"], 0)
        self.assertIsNone(task_effort(self.fixture["hidden"], self.admin)["planned_minutes"])
        db.update_task(task, self.admin, {"assignee_id": self.lead}, version=db.get_task(task, self.admin)["version"])
        effort = task_effort(task, self.admin)
        self.assertEqual((effort["pending_minutes"], effort["fact_minutes"], effort["allocations"]), (240, 120, []))
        path = f"/api/tasks/{task}/duplicate"
        body = {"board_id": self.board, "column_id": db.get_task(task, self.admin)["column_id"], "expected_version": effort["version"],
                "options": {"plan": True, "assignees": True}}
        headers = {"Idempotency-Key": "copy-plan-pool"}
        preview = self.client.post(path, json=body, headers=headers).json
        self.assertEqual(preview["entries"][0]["pending_plan_minutes"], 240)
        doubled = self.client.post(path, json=dict(body, confirmation=preview["confirmation"]), headers=headers)
        self.assertEqual(doubled.status_code, 201, doubled.get_data(as_text=True))
        clone = task_effort(doubled.json["id"], self.admin)
        self.assertEqual((clone["planned_minutes"], clone["pending_minutes"], clone["retained_minutes"], clone["fact_minutes"], clone["allocations"]),
                         (240, 240, None, 0, []))
        set_admission(98703, "disabled")
        self.assertEqual(task_effort(task, self.admin)["estimate_state"], "missing")
        self.assertEqual(self.client.get("/api/reports/workload", query_string=dict(self.window, department_id=self.dept)).json["summary"]["capacity_minutes"], 1920)

    def test_no_capacity_with_allocations_and_copy_without_actuals(self):
        start, end = week_bounds(work_now().date())
        calendar(self.admin, self.lead, start=start, end=end, change={"version": 2, "operation": "pattern", "effective_from": self.start, "minutes": [0] * 7})
        data = self.client.get("/api/reports/workload", query_string=dict(self.window, department_id=self.dept, user_id=self.lead)).json["summary"]
        self.assertEqual((data["capacity_minutes"], data["planned_minutes"], data["load_pct"], data["free_minutes"], data["overload_minutes"]),
                         (0, 2160, None, -2160, 2160))
        self.assertIn("Нет доступного ресурса", self.client.get("/workload", query_string=dict(self.window, department_id=self.dept, user_id=self.lead)).get_data(as_text=True))
        path = f"/api/tasks/{self.task}/duplicate"
        task = db.get_task(self.task, self.admin)
        body = {"board_id": self.board, "column_id": task["column_id"], "expected_version": task["version"],
                "options": {"plan": True, "assignees": True, "subtasks": True}}
        headers = {"Idempotency-Key": "copy-plan-only"}
        preview = self.client.post(path, json=body, headers=headers).json
        self.assertEqual(preview["problems"], [])
        self.assertEqual(sum(row["planned_minutes"] for row in preview["entries"][0]["estimates"]["people"]), 3720)
        result = self.client.post(path, json={**body, "confirmation": preview["confirmation"]}, headers=headers)
        self.assertEqual(result.status_code, 201, result.get_data(as_text=True))
        self.assertNotEqual(result.json["id"], self.task)
        copy = task_effort(result.json["id"], self.admin)
        self.assertEqual((copy["planned_minutes"], copy["fact_minutes"], copy["entries"], copy["allocations"]), (3720, 0, [], []))

    async def test_overrun_and_overload_delivery_privacy(self):
        task = db.add_task(self.admin, self.board, None, "ЗАКРЫТАЯ ЗАДАЧА ДЛЯ ЛИДА", assignee_id=self.worker,
                           estimates={"people": [{"user_id": self.worker, "planned_minutes": 15}]})["id"]
        db.remove_board_member(self.board, self.lead, self.admin)
        self.assertIsNone(db.get_task(task, self.lead))
        for version, duration in ((1, 30), (2, 10)):
            write_time(self.worker, task_id=task, version=version, request_key=f"facts-{version}", data={"work_date": self.start, "duration_minutes": duration})
        monday = work_now().replace(hour=12) - timedelta(days=work_now().weekday())
        with closing(db.get_connection()) as conn, conn:
            preferences(conn, self.lead, {"enabled": {"weekly_digest": True}})
        with patch.dict("os.environ", DIGEST_HOUR="9"):
            for _ in range(2):
                schedule_notifications(int(monday.timestamp()))
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=101)))
        for i in range(100):
            if not await deliver_notification(bot):
                break
        else:
            self.fail("Queue did not drain")
        sent = [(call.args[0], call.args[1]) for call in bot.send_message.await_args_list]
        lead = [text for chat, text in sent if chat == 98702]
        private = [text for text in lead if "Превышен план времени" in text]
        self.assertEqual(len(private), 1)
        self.assertNotIn(f"CKKO-{task}", private[0])
        self.assertNotIn("ЗАКРЫТАЯ ЗАДАЧА", private[0])
        self.assertTrue(any("Перегрузка недели" in text and "перегрузка: 1 чел." in text for text in lead))
        self.assertTrue(any(chat == 98703 and f"CKKO-{task}" in text and "Превышен план времени" in text for chat, text in sent))
        self.assertEqual(sum("Еженедельная сводка" in text for text in lead), 1)
        if getenv("STAGE4_MOCK_OUTPUT"):
            for text in lead:
                if any(label in text for label in ("Превышен план", "Перегрузка", "Сводка по отделам", "Еженедельная сводка")):
                    print(text.replace("<b>", "").replace("</b>", ""))
