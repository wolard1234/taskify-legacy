from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from database import db
from database.access import set_admission
from database.migrations import migrate
from tests.support import sign_in
from web.app import app


class OrganizationTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "organization.sqlite"))
        self.enterContext(patch.dict(app.config, SECRET_KEY="synthetic-tests-only-" * 2))
        migrate()
        self.users = {name: db.get_or_create_user(9000 + i, name)["id"] for i, name in enumerate(
            ("admin", "director", "opi_lead", "oiko_lead", "om_lead", "oa_lead", "operator", "analyst", "applicant"), start=1
        )}
        for i in range(1, 9):
            set_admission(9000 + i, "active", admin=i == 1)
        self.client = app.test_client()
        sign_in(self.client, self.users["admin"])
        db.add_board(self.users["admin"], "Личная доска администратора")
        self.departments = {}
        self.routes = {}
        for name, lead in zip(("ОПИ", "ОИКО", "ОМ", "ОА"), ("opi_lead", "oiko_lead", "om_lead", "oa_lead")):
            self.routes[name] = db.add_board(self.users["admin"], f"Работа {name}")["id"]
            response = self.client.post("/api/departments", json={
                "name": name, "lead_id": self.users[lead], "routing_board_id": self.routes[name],
            })
            self.assertEqual(response.status_code, 201, response.json)
            self.departments[name] = response.json["id"]
        for name, primary, additional, role in (
            ("director", None, [], "director"), ("operator", "ОПИ", ["ОМ"], "employee"), ("analyst", "ОИКО", [], "employee"),
        ):
            self.assertEqual(self.save_employee(name, "active", primary, additional, role).status_code, 200)

    def save_employee(self, name, status, primary=None, additional=(), role="employee"):
        return self.client.patch(f"/api/admin/users/{self.users[name]}/status", json={
            "status": status, "role": role, "primary_department_id": self.departments.get(primary),
            "additional_department_ids": [self.departments[name] for name in additional],
        })

    def test_legacy_mapping_and_administration_are_admin_only(self):
        admin, analyst = self.users["admin"], self.users["analyst"]
        legacy = db.add_board(admin, "Прежняя доска")["id"]
        db.add_board(admin, "Прежняя доска")
        db.add_board_member(legacy, user_id=analyst)
        db.update_department(legacy, admin, admin, {analyst})
        result = self.client.get("/api/admin/legacy-mapping").json
        row = next(row for row in result if row["id"] == legacy)
        self.assertIsNone(row["department_id"])
        self.assertEqual((row["owner_id"], row["legacy_lead_id"], row["manual_ids"]), (admin, admin, [analyst]))
        self.assertTrue(row["duplicate_name"])
        self.assertEqual(self.client.get("/api/admin/legacy-mapping").json, result)
        for actor in ("director", "opi_lead", "operator", "analyst"):
            sign_in(self.client, self.users[actor])
            for path in ("/admin", "/api/admin/legacy-mapping", "/api/admin/registrations", "/api/projects", "/api/departments"):
                with self.subTest(actor=actor, path=path):
                    self.assertEqual(self.client.get(path).status_code, 403)
            self.assertEqual(self.client.post("/api/projects", json={"name": "Forbidden", "owner_id": admin}).status_code, 403)
            self.assertEqual(self.client.patch(f"/api/departments/{self.departments['ОПИ']}", json={"name": "Forbidden"}).status_code, 403)
            self.assertEqual(self.save_employee("applicant", "disabled").status_code, 403)

    def test_registration_and_membership_do_not_grant_board_access(self):
        applicant = self.users["applicant"]
        self.assertTrue(db.register_user(applicant, self.departments["ОА"], "Синтетический Сотрудник", legacy=False))
        pending = self.client.get("/api/admin/registrations").json
        self.assertEqual(pending[0]["requested_department_id"], self.departments["ОА"])
        self.assertEqual(self.client.get("/admin").status_code, 200)
        self.assertEqual(self.save_employee("applicant", "active", "ОИКО", ["ОМ"]).status_code, 200)
        approved = app.test_client()
        sign_in(approved, applicant)
        self.assertEqual([row["name"] for row in approved.get("/api/me").json["departments"]], ["ОИКО", "ОМ"])
        self.assertEqual(approved.get(f"/api/boards/{self.routes['ОМ']}/columns").status_code, 404)
        self.assertEqual(approved.get(f"/api/users?scope=board&board_id={self.routes['ОМ']}").status_code, 404)
        self.assertEqual(approved.get("/api/users?scope=organization").status_code, 403)
        self.assertEqual(approved.get("/admin").status_code, 403)
        self.assertEqual(self.save_employee("applicant", "disabled", "ОИКО", ["ОМ"]).status_code, 200)
        self.assertEqual(approved.get("/api/me").status_code, 401)

    def test_department_routing_only_grants_task_access_and_preserves_origin(self):
        operator, lead, analyst = (self.users[name] for name in ("operator", "oiko_lead", "analyst"))
        board = db.add_board(operator, "Источник")
        route = self.routes["ОИКО"]
        other = db.add_task(self.users["admin"], route, None, "Не назначено")
        sign_in(self.client, operator)
        response = self.client.post("/api/tasks", json={
            "title": "Маршрут", "board_id": board["id"], "target_department_id": self.departments["ОИКО"],
        })
        self.assertEqual(response.status_code, 201, response.json)
        task = response.json
        self.assertEqual((task["department_id"], task["origin_board_id"], task["assignee_id"]),
                         (self.departments["ОИКО"], board["id"], lead))
        self.assertFalse(task["can_open_board"])
        self.assertEqual(self.client.get(f"/api/tasks/{task['id']}").status_code, 200)
        self.assertIsNone(db.get_task(other["id"], operator))
        sign_in(self.client, lead)
        self.assertEqual(self.client.get(f"/api/tasks/{task['id']}").status_code, 200)
        self.assertIsNone(db.get_board(route, lead))
        self.assertEqual([row["name"] for row in self.client.get("/api/department-reports").json], ["ОИКО"])
        sign_in(self.client, analyst)
        self.assertEqual(self.client.get(f"/api/tasks/{task['id']}").status_code, 404)
        self.assertEqual(self.client.get("/api/department-reports").status_code, 403)
        self.assertIsNone(db.get_task(task["id"], analyst))
        sign_in(self.client, self.users["director"])
        self.assertEqual(len(self.client.get("/api/department-reports").json), 4)
        self.assertEqual(self.client.get(f"/api/tasks/{task['id']}").status_code, 404)
        sign_in(self.client, lead)
        self.assertEqual(self.client.patch(f"/api/tasks/{other['id']}", json={"assignee_id": analyst, "version": 1}).status_code, 404)
        self.assertEqual(self.client.patch(f"/api/tasks/{task['id']}", json={"assignee_id": operator, "version": 1}).status_code, 400)
        self.assertEqual(self.client.patch(f"/api/tasks/{task['id']}", json={"assignee_id": analyst, "version": 1}).json["assignee_id"], analyst)

    def test_cli_readmission_does_not_restore_revoked_admin_privilege(self):
        self.assertEqual(self.save_employee("applicant", "disabled", role="admin").status_code, 200)
        self.assertTrue(set_admission(9009, "active"))
        sign_in(self.client, self.users["applicant"])
        self.assertEqual(self.client.get("/api/me").json["role"], "employee")
        self.assertEqual(self.client.get("/admin").status_code, 403)

    def test_composed_route_does_not_grant_board_access_or_enable_post_creation_editing(self):
        operator, analyst = (self.users[name] for name in ("operator", "analyst"))
        source = db.add_board(operator, "Источник")["id"]
        route = self.routes["ОИКО"]
        sign_in(self.client, operator)
        draft = {"title": "Поручение", "board_id": source, "target_department_id": self.departments["ОИКО"],
                 "checklists": [{"title": "Порядок", "items": ["Каждый этап"]}],
                 "subtasks": [{"title": "Подготовить расчёт", "assignee_id": analyst}]}
        headers = {"Idempotency-Key": "composed-route"}
        self.assertEqual(self.client.post("/api/tasks", json={**draft, "subtasks": [{"title": "Bad", "assignee_id": operator}]},
                                          headers=headers).status_code, 400)
        parent = self.client.post("/api/tasks", json=draft, headers=headers)
        self.assertEqual(parent.status_code, 201, parent.json)
        path = f"/api/tasks/{parent.json['id']}"
        child, = self.client.get(path + "/subtasks").json["tasks"]
        child = self.client.get(f"/api/tasks/{child['id']}").json
        self.assertEqual(parent.json["board_id"], route)
        self.assertFalse(parent.json["can_open_board"])
        self.assertEqual((child["board_id"], child["origin_board_id"], child["assignee_id"]), (route, source, analyst))
        self.assertEqual(self.client.get(f"/api/boards/{route}/columns").status_code, 404)
        self.assertEqual(self.client.post(path + "/subtasks", json={"title": "Late", "version": parent.json["version"]},
                                          headers={"Idempotency-Key": "late-child"}).status_code, 404)
        sign_in(self.client, analyst)
        self.assertEqual(self.client.get(f"/api/tasks/{child['id']}").status_code, 200)
        self.assertEqual(self.client.get(path).status_code, 404)

    def test_audit_records_admin_actor_and_membership_change(self):
        self.assertEqual(self.save_employee("applicant", "active", "ОА", ["ОМ"]).status_code, 200)
        result = self.client.get("/api/admin/audit").json["events"][0]
        self.assertEqual((result["actor_id"], result["resource_id"], result["event_type"], result["source"]),
                         (self.users["admin"], self.users["applicant"], "employee.access", "web"))
        self.assertEqual(result["old"]["status"], "pending")
        self.assertEqual(result["new"]["departments"], {str(self.departments["ОА"]): 1, str(self.departments["ОМ"]): 0})
        sign_in(self.client, self.users["director"])
        self.assertEqual(self.client.get("/api/admin/audit").status_code, 403)

    def test_project_roles_change_only_opted_in_boards_and_stable_invitations(self):
        admin, analyst = self.users["admin"], self.users["analyst"]
        project = self.client.post("/api/projects", json={"name": "Синтетический проект", "owner_id": admin}).json["id"]
        public = db.add_board(admin, "Доска проекта")["id"]
        private = db.add_board(admin, "Закрытая доска проекта")["id"]
        for board, visibility in ((public, "project"), (private, "private")):
            self.assertEqual(self.client.put(f"/api/boards/{board}/scope", json={
                "project_id": project, "visibility": visibility,
            }).status_code, 200)
        task = db.add_task(admin, public, None, "Чтение")
        response = self.client.put(f"/api/projects/{project}/members", json={"user_id": analyst, "role": "viewer"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(db.get_task(task["id"], analyst))
        self.assertFalse(db.user_can_edit_board(public, analyst))
        self.assertIsNone(db.get_board(private, analyst))
        reader = app.test_client()
        sign_in(reader, analyst)
        self.assertEqual(reader.get(f"/?board_id={public}").status_code, 200)
        self.assertEqual(reader.patch(f"/api/tasks/{task['id']}", json={"title": "Запрещено", "version": 1}).status_code, 404)
        self.assertEqual(reader.post(f"/api/boards/{public}/columns", json={"name": "Запрещено"}).status_code, 404)
        self.assertEqual(self.client.post(f"/api/boards/{private}/members", json={"user_id": analyst, "role": "editor"}).status_code, 201)
        db.get_or_create_user(9008, "renamed")
        self.assertTrue(db.user_can_edit_board(private, analyst))
        self.assertEqual(self.client.delete(f"/api/boards/{private}/members/{analyst}").status_code, 200)
        self.assertIsNone(db.get_board(private, analyst))
