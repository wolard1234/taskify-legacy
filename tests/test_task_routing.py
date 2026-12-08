from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from database import db
from database.access import set_admission
from database.migrations import migrate
from tests.support import sign_in
from web.app import app


class TaskRoutingTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "routing.sqlite"))
        migrate()
        self.enterContext(patch.dict(app.config, SECRET_KEY="synthetic-tests-only-" * 2))
        self.users = {name: db.get_or_create_user(tg, name)["id"] for tg, name in enumerate(
            ("owner", "sender", "guest", "lead", "worker", "observer", "outsider"), start=100
        )}
        for tg in range(100, 107):
            set_admission(tg, "active")
        self.source = db.add_board(self.users["owner"], "Analytics")["id"]
        self.target = db.add_board(self.users["owner"], "CX")["id"]
        for board, members in ((self.source, ("sender", "guest")), (self.target, ("lead", "worker", "observer"))):
            for member in members:
                db.add_board_member(board, member)
        db.update_department(self.source, self.users["owner"], self.users["owner"], {self.users["sender"]})
        db.update_department(self.target, self.users["owner"], self.users["lead"], {self.users["worker"]})
        self.client = app.test_client()
        self.sign_in("sender")

    def queued_assignments(self):
        with closing(db.get_connection()) as conn:
            return [tuple(row) for row in conn.execute("""SELECT e.actor_id, d.recipient_id
                FROM task_events e JOIN outbox_events o ON o.event_id=e.id JOIN notification_jobs j ON j.outbox_id=o.id
                JOIN notification_deliveries d ON d.job_id=j.id WHERE d.reasons LIKE '%"primary"%' ORDER BY d.id""")]

    def sign_in(self, name):
        sign_in(self.client, self.users[name])

    def test_task_fields_are_limited_to_editable_boards(self):
        owner, worker = self.users["outsider"], self.users["worker"]
        other = db.add_board(owner, "Shared editor board")["id"]
        db.add_board_member(other, user_id=self.users["sender"], role="editor")
        db.add_board_member(other, user_id=worker, role="viewer")
        tag = db.add_tag(owner, "Other board owner tag")
        db.add_tag(self.users["owner"], "Source tag")
        self.client.get(f"/?board_id={self.source}")
        path = f"/api/boards/{other}/task-fields"
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["columns"], db.get_columns(other))
        self.assertEqual(response.json["tags"], [tag])
        self.assertEqual(set(response.json["assignees"]), {str(self.users[name]) for name in ("outsider", "sender", "worker")})
        with self.client.session_transaction() as state:
            self.assertEqual(state["active_board_id"], self.source)
        self.sign_in("worker")
        self.assertEqual(self.client.get(path).status_code, 404)
        self.sign_in("guest")
        self.assertEqual(self.client.get(path).status_code, 404)

    def test_disabled_member_keeps_existing_assignment_without_new_assignments_or_deliveries(self):
        owner, worker = self.users["owner"], self.users["worker"]
        deadline = (datetime.now() + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")
        task = db.add_task(owner, self.target, None, "Existing assignment", assignee_id=worker, deadline=deadline)
        self.assertEqual([t["id"] for t in db.get_upcoming_deadlines()], [task["id"]])
        self.assertEqual([t["id"] for t in db.get_all_active_tasks_for_digest()], [task["id"]])
        self.assertTrue(set_admission(104, "disabled"))
        self.assertNotIn(worker, db.get_board_assignees(self.target))
        self.assertNotIn(worker, db.get_departments(owner, owner)[self.target]["staff"])
        self.assertEqual(db.get_upcoming_deadlines(), [])
        self.assertEqual(db.get_all_active_tasks_for_digest(), [])
        with self.assertRaises(db.InvalidAssignee):
            db.add_task(owner, self.target, None, "New assignment", assignee_id=worker)
        self.sign_in("owner")
        self.assertEqual(self.client.patch(f"/api/tasks/{task['id']}", json={"description": "Updated", "version": 1}).json["assignee_id"], worker)
        self.assertEqual(self.queued_assignments(), [(owner, worker)])

    def test_department_goes_to_lead_and_lead_can_delegate(self):
        response = self.client.post("/api/tasks", json={
            "title": "Delegate this", "board_id": self.source, "department_id": self.target,
        })
        self.assertEqual(response.status_code, 201)
        task = response.json
        self.assertEqual((task["board_id"], task["column_id"], task["assignee_id"]), (
            self.target, db.get_columns(self.target)[0]["id"], self.users["lead"],
        ))
        self.assertFalse(task["can_open_board"])
        self.assertEqual(self.client.get(f"/api/boards/{self.target}/columns").status_code, 404)
        self.assertEqual(self.queued_assignments(), [(self.users["sender"], self.users["lead"])])

        self.sign_in("lead")
        response = self.client.patch(f"/api/tasks/{task['id']}", json={"assignee_id": self.users["worker"], "version": 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.queued_assignments()[-1], (self.users["lead"], self.users["worker"]))
        self.assertEqual([t["id"] for t in db.get_all_tasks_for_user(self.users["worker"])], [task["id"]])
        self.assertEqual(db.get_all_tasks_for_user(self.users["lead"]), [])

    def test_direct_and_self_assignments_start_in_todo(self):
        target_column_ids = [col["id"] for col in db.get_columns(self.target)]
        db.reorder_columns(self.target, self.users["owner"], target_column_ids, target_column_ids[::-1])
        direct = self.client.post("/api/tasks", json={
            "title": "Direct", "board_id": self.source, "department_id": self.target, "assignee_id": self.users["worker"],
        })
        self.assertEqual(direct.status_code, 201)
        self.assertEqual(direct.json["assignee_id"], self.users["worker"])
        self.assertEqual(direct.json["column_id"], target_column_ids[0])

        own = self.client.post("/api/tasks", json={"title": "Mine", "board_id": self.source, "assignee_id": self.users["sender"]})
        self.assertEqual(own.status_code, 201)
        self.assertEqual(own.json["assignee_id"], self.users["sender"])
        self.assertEqual(own.json["column_id"], db.get_columns(self.source)[0]["id"])
        self.assertTrue(own.json["self_assigned"])
        self.assertFalse(direct.json["self_assigned"])
        page = self.client.get(f"/?board_id={self.source}").get_data(as_text=True)
        self.assertIsNone(own.json["sender_avatar"])
        self.assertNotIn('class="card-person card-sender"', page)
        self.assertIn('title="Исполнитель: @sender"', page)
        self.assertIn('aria-hidden="true" data-initials="S"></span><span class="card-person-name"><span class="sr-only">Исполнитель: </span>@sender', page)
        self.assertEqual(self.queued_assignments(), [(self.users["sender"], self.users["worker"])])

    def test_department_permissions(self):
        foreign = db.add_board(self.users["outsider"], "Other org")["id"]
        db.update_department(foreign, self.users["outsider"], self.users["outsider"], set())
        for department, recipient in ((self.target, self.users["observer"]), (foreign, None)):
            response = self.client.post("/api/tasks", json={
                "title": "Rejected", "board_id": self.source, "department_id": department, "assignee_id": recipient,
            })
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.put(f"/api/boards/{self.source}/department", json={
            "lead_id": self.users["sender"], "staff_ids": [],
        }).status_code, 403)

        for user, expected in (("sender", True), ("guest", False)):
            self.sign_in(user)
            page = self.client.get(f"/?board_id={self.source}").get_data(as_text=True)
            departments = page.split('id="f-department"', 1)[1].split("</select>", 1)[0]
            self.assertEqual(f'value="{self.target}"' in departments, expected)
        self.assertEqual(self.client.post("/api/tasks", json={
            "title": "Guest route", "board_id": self.source, "department_id": self.target,
        }).status_code, 400)
        self.assertEqual(self.queued_assignments(), [])

    def test_registered_employees_are_assignable_without_board_access(self):
        employee = self.users["newemployee"] = db.get_or_create_user(204, "newemployee")["id"]
        no_username = db.get_or_create_user(205)["id"]
        owner = self.users["owner"]
        sender = self.users["sender"]
        self.assertNotIn(employee, db.get_departments(owner, sender)[self.target]["staff"])
        self.assertTrue(db.register_user(employee, self.target, "Иванов Иван"))
        self.assertTrue(db.register_user(no_username, self.target, "Петров Пётр"))
        self.assertNotIn(employee, db.get_departments(owner, sender)[self.target]["staff"])
        set_admission(204, "active")
        set_admission(205, "active")

        departments = db.get_departments(owner, sender)
        self.assertEqual(departments[self.target]["staff"][employee], "@newemployee")
        self.assertEqual(departments[self.target]["staff"][no_username], "Петров Пётр")
        self.assertNotIn(employee, departments[self.source]["staff"])

        response = self.client.post("/api/tasks", json={
            "title": "For the new employee", "board_id": self.source,
            "department_id": self.target, "assignee_id": employee,
        })
        self.assertEqual(response.status_code, 201)
        task = response.json
        self.assertEqual(task["assignee_id"], employee)
        self.assertEqual(db.get_task(task["id"], employee)["id"], task["id"])
        next_column = db.get_columns(self.target)[1]["id"]
        self.assertTrue(db.move_task(task["id"], employee, next_column, version=task["version"]))

        self.sign_in("newemployee")
        self.assertEqual(self.client.get(f"/api/boards/{self.target}/columns").status_code, 404)
        self.assertEqual(self.client.patch(f"/api/tasks/{task['id']}", json={"title": "No web access", "version": 1}).status_code, 404)
        self.assertEqual(db.get_departments(owner, employee), {})

        self.sign_in("lead")
        response = self.client.patch(f"/api/tasks/{task['id']}", json={"assignee_id": no_username, "version": 2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["assignee_id"], no_username)
        page = self.client.get(f"/?board_id={self.target}").get_data(as_text=True)
        self.assertIn('title="Исполнитель: Петров Пётр"', page)
        self.assertIn('class="card-person card-sender" title="От: @lead"', page)

    def test_removing_lead_disables_route(self):
        self.sign_in("owner")
        self.assertEqual(self.client.delete(f"/api/boards/{self.target}/members/{self.users['lead']}").status_code, 200)
        self.assertEqual(self.client.post("/api/tasks", json={
            "title": "Missing lead", "board_id": self.source, "department_id": self.target,
        }).status_code, 400)
        self.assertEqual(self.queued_assignments(), [])


if __name__ == "__main__":
    main()
