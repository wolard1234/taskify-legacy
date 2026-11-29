from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from database import db
from database.access import set_admission
from database.migrations import migrate
from tests.support import sign_in
from web.app import app


class TaskCommandsTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "tasks.sqlite"))
        self.enterContext(patch.dict(app.config, SECRET_KEY="synthetic-only" * 4))
        self.notify = self.enterContext(patch("web.app.notify_telegram"))
        migrate()
        self.owner = db.get_or_create_user(92001, "owner")["id"]
        self.worker = db.get_or_create_user(92002, "worker")["id"]
        self.other = db.get_or_create_user(92003, "other")["id"]
        for telegram_id in (92001, 92002, 92003):
            set_admission(telegram_id, "active")
        self.board = db.add_board(self.owner, "Рабочая доска")["id"]
        self.todo, self.doing, self.done = [column["id"] for column in db.get_columns(self.board)]
        self.client = app.test_client()
        sign_in(self.client, self.owner)

    def test_versions_validation_and_telegram_sync(self):
        task = db.add_task(self.owner, self.board, self.todo, "Начало")
        url = f"/api/tasks/{task['id']}"
        sync = f"/api/boards/{self.board}/sync"
        initial = self.client.get(sync).json["signature"]
        self.assertEqual(self.client.patch(url, json={"title": "First", "version": 1}).json["version"], 2)
        self.assertEqual(self.client.patch(url, json={"title": "Second", "version": 1}).json["current"]["title"], "First")
        self.assertEqual(self.client.patch(url, json={"title": "Missing version"}).status_code, 400)
        self.assertEqual(self.client.patch(url, json={"deadline": "2026-02-30", "version": 2}).status_code, 400)
        foreign_tag = db.add_tag(self.other, "Чужая метка")["id"]
        self.assertEqual(self.client.patch(url, json={"tag_ids": [foreign_tag], "version": 2}).status_code, 400)
        self.assertFalse(db.move_task(task["id"], self.owner, self.doing, version=1))
        self.assertTrue(db.move_task(task["id"], self.owner, self.doing, version=2))
        self.assertTrue(db.move_task(task["id"], self.owner, self.done, version=3))
        current = self.client.get(url).json
        self.assertEqual((current["version"], current["column_id"], current["is_done"]), (4, self.done, 1))
        self.assertTrue(current["completed_at"])
        self.assertNotEqual(self.client.get(sync).json["signature"], initial)
        sign_in(self.client, self.other)
        self.assertEqual(self.client.get(sync).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_persistent_order_archive_and_protected_delete(self):
        first = db.add_task(self.owner, self.board, self.todo, "Первая")
        second = db.add_task(self.owner, self.board, self.todo, "Вторая")
        url = f"/api/tasks/{first['id']}"
        self.assertEqual(self.client.post(url + "/move", json={"column_id": self.todo, "before_id": second["id"], "version": 1}).status_code, 200)
        self.assertEqual([t["id"] for t in db.get_tasks_by_column(self.board, self.todo, self.owner)], [first["id"], second["id"]])
        archived = self.client.post(url + "/archive", json={"version": 2})
        self.assertEqual(archived.status_code, 200)
        self.assertTrue(archived.json["archived_at"])
        self.assertEqual(self.client.post(url + "/archive", json={"version": 2}).status_code, 409)
        self.assertEqual([task["id"] for task in self.client.get("/api/tasks?scope=all&archived=1").json["tasks"]], [first["id"]])
        self.assertIn("Первая", self.client.get("/archive").get_data(as_text=True))
        self.assertEqual(self.client.delete(f"/api/boards/{self.board}/columns/{self.todo}").status_code, 409)
        self.assertEqual(self.client.delete(f"/api/boards/{self.board}").status_code, 409)
        self.assertEqual(self.client.post(url + "/restore", json={"version": 3}).json["archived_at"], None)

    def test_scoped_pagination_only_matches_explicit_assignee(self):
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        db.add_task(self.owner, self.board, self.todo, "Не назначена")
        ids = [db.add_task(self.owner, self.board, self.todo, f"Поручение {i}", assignee_id=self.worker)["id"] for i in range(2)]
        sign_in(self.client, self.worker)
        response = self.client.get("/api/tasks?scope=mine&limit=1").json
        self.assertEqual(response["tasks"][0]["id"], ids[1])
        self.assertEqual(self.client.get(f"/api/tasks?scope=mine&cursor={response['next_cursor']}").json["tasks"][0]["id"], ids[0])
        self.assertEqual(self.client.post(f"/api/tasks/{ids[0]}/archive", json={"version": 1}).status_code, 404)
