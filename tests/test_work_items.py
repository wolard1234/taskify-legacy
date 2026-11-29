from contextlib import closing
from pathlib import Path
from sqlite3 import IntegrityError
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from database import db
from database.access import set_admission
from database.migrations import migrate
from services.comments import write_comment
from tests.support import sign_in
from web.app import app


class WorkItemsTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(db, "DB_PATH", Path(self.enterContext(TemporaryDirectory())) / "work.sqlite"))
        self.enterContext(patch.dict(app.config, SECRET_KEY="synthetic-tests-only-" * 2))
        migrate()
        self.owner, self.worker, self.reader = [db.get_or_create_user(tg, "")["id"] for tg in (93100, 93101, 93102)]
        for tg in (93100, 93101, 93102):
            set_admission(tg, "active")
        self.board = db.add_board(self.owner, "Отчёты")['id']
        for user in (self.worker, self.reader):
            db.add_board_member(self.board, user_id=user, role="viewer")
        self.todo, _, self.done = [c["id"] for c in db.get_columns(self.board)]
        self.task = db.add_task(self.owner, self.board, self.todo, "Сводка", assignee_id=self.worker)["id"]
        self.path = f"/api/tasks/{self.task}"
        self.client, self.other = app.test_client(), app.test_client()
        sign_in(self.client, self.owner)
        sign_in(self.other, self.worker)

    def test_subtasks_close_protection_private_parent_and_non_cascading_archive(self):
        path = self.path + "/subtasks"
        payload = {"title": "Проверка строк", "version": 1, "assignee_id": self.worker, "deadline": "2030-11-17 09:00"}
        headers = {"Idempotency-Key": "subtask-one"}
        self.assertEqual(self.other.post(path, json=payload, headers=headers).status_code, 404)
        child = self.client.post(path, json=payload, headers=headers).json
        self.assertEqual(self.client.post(path, json={**payload, "version": 2}, headers=headers).json, child)
        self.assertEqual(self.client.post(path, json=payload, headers={"Idempotency-Key": "stale"}).status_code, 409)
        self.assertEqual(child["parent_task_id"], self.task)
        self.assertEqual(child["deadline"], payload["deadline"])
        self.assertEqual(child["column_id"], self.todo)
        self.assertEqual(self.client.get(path).json["progress"], {"total": 1, "done": 0})
        child_path = f"/api/tasks/{child['id']}"
        self.assertEqual(self.client.post(child_path + "/subtasks", json=payload, headers={"Idempotency-Key": "nested"}).status_code, 400)
        blocked = self.client.patch(self.path, json={"version": 2, "column_id": self.done})
        self.assertEqual((blocked.status_code, blocked.json["code"]), (409, "open_subtasks"))
        self.assertEqual(self.client.patch(child_path, json={"version": 1, "column_id": self.done}).status_code, 200)
        self.assertEqual(self.client.get(path).json["progress"], {"total": 1, "done": 1})
        self.assertFalse(self.client.get(self.path).json["is_done"])
        self.assertEqual(self.client.post(self.path + "/archive", json={"version": 2}).status_code, 200)
        self.assertIsNone(self.client.get(child_path).json["archived_at"])
        child_key = f'class="card" data-id="{child["id"]}"'
        self.assertIn(child_key, self.client.get(f"/?board_id={self.board}").get_data(as_text=True))
        self.assertNotIn(child_key, self.client.get(f"/?board_id={self.board}&subtasks=0").get_data(as_text=True))
        db.remove_board_member(self.board, self.worker, self.owner)
        self.assertEqual(self.client.put(self.path + "/assignees", json={"assignees": [], "version": 3}).status_code, 409)
        self.assertEqual(self.client.post(self.path + "/restore", json={"version": 3}).status_code, 200)
        self.assertEqual(self.client.put(self.path + "/assignees", json={"assignees": [], "version": 4}).status_code, 200)
        self.assertEqual(self.other.get(path).status_code, 404)
        mine = self.other.get("/api/tasks?scope=mine").json["tasks"]
        self.assertEqual([(row["id"], row["is_subtask"], row["parent_task_id"], row["can_open_board"]) for row in mine],
                         [(child["id"], 1, None, 0)])
        with closing(db.get_connection()) as conn, conn:
            with self.assertRaises(IntegrityError):
                conn.execute("UPDATE tasks SET parent_task_id=? WHERE id=?", (child["id"], self.task))

    def test_checklist_crud_completion_reorder_and_shared_versions(self):
        path = self.path + "/checklists"
        first = self.client.post(path, json={"title": "Перед запуском", "version": 1}).json
        second = self.client.post(path, json={"title": "После запуска", "version": 2}).json
        self.assertEqual(self.client.get(path).json["progress"], {"done": 0, "total": 0})
        endpoint = f"/api/checklists/{first['id']}"
        a = self.client.post(endpoint + "/items", json={"body": "Проверить данные", "version": 3}).json
        b = self.client.post(endpoint + "/items", json={"body": "Сверить отчёт", "version": 4}).json
        item = f"/api/checklist-items/{a['id']}"
        self.assertEqual(self.other.put(item + "/completion", json={"version": 5, "completed": True}).status_code, 200)
        self.assertEqual(self.client.put(endpoint + "/items/order", json={"version": 5, "ids": [b["id"], a["id"]]}).status_code, 409)
        self.assertEqual(self.client.put(endpoint + "/items/order", json={"version": 6, "ids": [b["id"], a["id"]]}).status_code, 200)
        self.assertEqual(self.other.patch(item, json={"version": 7, "body": "Не разрешено"}).status_code, 404)
        progress = self.client.get(path).json
        self.assertEqual(progress["progress"], {"done": 1, "total": 2})
        self.assertEqual([i["id"] for i in progress["checklists"][0]["items"]], [b["id"], a["id"]])
        self.assertEqual(self.client.patch(item, json={"version": 7, "body": "Описание обновлено"}).status_code, 200)
        self.assertEqual(self.client.patch(endpoint, json={"version": 8, "title": "Уточнение"}).status_code, 200)
        self.assertEqual(self.client.put(path + "/order", json={"version": 9, "ids": [second["id"], first["id"]]}).status_code, 200)
        self.assertEqual(self.client.delete(item, json={"version": 10}).status_code, 200)
        self.assertEqual(self.client.get(path).json["progress"], {"done": 0, "total": 1})
        self.assertEqual(self.client.delete(endpoint, json={"version": 11}).status_code, 200)
        self.assertEqual(self.client.get(path).json["progress"], {"done": 0, "total": 0})
        self.assertEqual(self.client.get(self.path + "/events").json["events"][0]["event_type"], "checklist.changed")
        sign_in(self.other, self.reader)
        third = self.client.post(f"/api/checklists/{second['id']}/items", json={"version": 12, "body": "Пункт"}).json
        self.assertEqual(self.other.put(f"/api/checklist-items/{third['id']}/completion", json={"version": 13, "completed": True}).status_code, 404)
        db.remove_board_member(self.board, self.reader, self.owner)
        self.assertEqual(self.other.get(path).status_code, 404)

    def test_comment_search_is_scoped_and_ignores_deleted_entries(self):
        comment = write_comment(self.owner, task_id=self.task, body="Служебная пометка")
        self.assertEqual(self.other.get("/api/tasks?scope=all&q=ПОМЕТКА").json["tasks"][0]["id"], self.task)
        sign_in(self.other, self.reader)
        db.remove_board_member(self.board, self.reader, self.owner)
        self.assertEqual(self.other.get("/api/tasks?scope=all&q=пометка").json["tasks"], [])
        write_comment(self.owner, comment_id=comment["id"], delete=True, version=1)
        self.assertEqual(self.client.get("/api/tasks?scope=all&q=пометка").json["tasks"], [])
