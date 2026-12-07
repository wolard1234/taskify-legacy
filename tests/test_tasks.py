from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from sqlite3 import IntegrityError
from tempfile import TemporaryDirectory
from time import sleep
from unittest import TestCase
from unittest.mock import patch

from database import db
from database.access import issue_challenge, set_admission
from database.migrations import migrate
from tests.support import sign_in
from web.app import app


class TaskCommandsTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "tasks.sqlite"))
        self.enterContext(patch.dict(app.config, SECRET_KEY="synthetic-only" * 4))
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

    def test_column_timer_tracks_entry_not_other_edits(self):
        task = db.add_task(self.owner, self.board, self.todo, "Таймер статуса")
        url = f"/api/tasks/{task['id']}"
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE tasks SET created_at='2025-01-01 10:00:00' WHERE id=?", (task["id"],))
        initial = self.client.get(url).json["column_entered_at"]
        moved = self.client.post(url + "/move", json={"version": 1, "column_id": self.doing}).json
        self.assertGreater(moved["column_entered_at"], initial)
        self.assertEqual(self.client.get(url).json["column_entered_at"], moved["column_entered_at"])
        entered = moved["column_entered_at"]
        sleep(1)
        edited = self.client.patch(url, json={"version": 2, "title": "Без сброса"}).json
        self.assertEqual(edited["column_entered_at"], entered)
        reordered = self.client.post(url + "/move", json={"version": 3, "column_id": self.doing}).json
        self.assertEqual(reordered["column_entered_at"], entered)
        returned = self.client.post(url + "/move", json={"version": 4, "column_id": self.todo}).json
        self.assertGreater(returned["column_entered_at"], entered)
        self.assertEqual(self.client.get(url).json["column_entered_at"], returned["column_entered_at"])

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

    def test_shared_assignments_update_reads_and_stats_without_board_access(self):
        for employee in (self.worker, self.other):
            db.add_board_member(self.board, user_id=employee, role="viewer")
        body = {"board_id": self.board, "title": "Командное поручение", "assignee_id": self.worker,
                "co_assignee_ids": [self.other], "deadline": "2099-01-01"}
        created = self.client.post("/api/tasks", json=body)
        self.assertEqual(created.status_code, 201, created.json)
        task_id = created.json["id"]
        url = f"/api/tasks/{task_id}/assignees"
        self.assertTrue(db.remove_board_member(self.board, self.other, self.owner))
        sign_in(self.client, self.other)
        roles = [{"user_id": a["user_id"], "role": a["role"]} for a in self.client.get(url).json["assignees"]]
        self.assertEqual(roles, [{"user_id": self.worker, "role": "primary"}, {"user_id": self.other, "role": "co"}])
        self.assertEqual(self.client.put(url, json={"assignees": [], "version": 1}).status_code, 404)
        self.assertFalse(db.get_task(task_id, self.other)["can_open_board"])
        self.assertFalse(db.move_task(task_id, self.other, self.doing, version=1))
        self.assertEqual([t["id"] for t in self.client.get("/api/tasks?scope=mine").json["tasks"]], [task_id])
        self.assertEqual(db.get_stats(self.other)["total"], 1)
        self.assertEqual(db.get_board_stats(self.board)["total"], 1)
        self.assertEqual({t["telegram_id"] for t in db.get_all_active_tasks_for_digest()}, {92002, 92003})
        sign_in(self.client, self.owner)
        self.assertEqual(self.client.put(url, json={"assignees": roles + roles, "version": 1}).status_code, 400)
        self.assertEqual(self.client.patch(f"/api/tasks/{task_id}", json={"assignee_id": self.other, "version": 1}).status_code, 400)
        db.add_board_member(self.board, user_id=self.other, role="viewer")
        swapped = [dict(roles[1], role="primary"), dict(roles[0], role="co")]
        self.assertEqual(self.client.put(url, json={"assignees": swapped, "version": 1}).json["version"], 2)
        self.assertEqual(self.client.put(url, json={"assignees": [], "version": 1}).status_code, 409)
        self.assertEqual(self.client.get(f"/api/tasks/{task_id}").json["assignee_id"], self.other)
        self.assertEqual(self.client.put(url, json={"assignees": [], "version": 2}).json["assignees"], [])
        self.assertEqual(db.get_stats(self.other)["total"], 0)

    def test_history_acl_immutability_and_atomicity(self):
        task = self.client.post("/api/tasks", json={"board_id": self.board, "title": "Исходное название"}).json
        task_id = task["id"]
        url = f"/api/tasks/{task_id}"
        self.assertEqual(self.client.patch(url, json={"version": 1, "title": "Новое название"}).status_code, 200)
        with patch("database.db.record_task_event", side_effect=RuntimeError("fail before commit")):
            with self.assertRaises(RuntimeError):
                db.update_task(task_id, self.owner, {"title": "Не записано"}, version=2)
        self.assertEqual(db.get_task(task_id, self.owner)["title"], "Новое название")
        self.assertTrue(db.move_task(task_id, self.owner, self.doing, version=2, source_kind="telegram"))
        self.assertEqual(self.client.post(url + "/move", json={"version": 3, "column_id": self.done}).status_code, 200)
        events = self.client.get(url + "/events").json["events"]
        self.assertEqual([(event["event_type"], event["source"], event["task_version"]) for event in events], [
            ("task.moved", "web", 4), ("task.moved", "telegram", 3), ("task.updated", "web", 2), ("task.created", "web", 1),
        ])
        self.assertEqual(events[2]["changes"]["title"], {"old": "Исходное название", "new": "Новое название"})
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM outbox_events WHERE status = 'ignored'").fetchone()[0], 4)
            with self.assertRaises(IntegrityError):
                conn.execute("DELETE FROM task_events WHERE task_id = ?", (task_id,))
        self.assertEqual(self.client.post(url + "/archive", json={"version": 4}).status_code, 200)
        self.assertEqual(self.client.get(url + "/events").json["events"][0]["event_type"], "task.archived")
        sign_in(self.client, self.other)
        self.assertEqual(self.client.get(url + "/events").status_code, 404)

    def test_comments_mentions_replies_versions_and_read_state(self):
        db.get_or_create_user(92002, "")
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE users SET full_name='Тестовый Сотрудник' WHERE id=?", (self.worker,))
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        task = db.add_task(self.owner, self.board, self.todo, "Обсуждение", assignee_id=self.worker)
        path = f"/api/tasks/{task['id']}"
        self.assertEqual(self.client.get(path + "/mention-candidates?q=сотрудник").json["people"], [
            {"id": self.worker, "name": "Тестовый Сотрудник", "username": ""}])
        self.assertEqual(self.client.post(path + "/comments", json={"body": "Чужому", "mentions": [self.other]}).status_code, 400)
        body, headers = {"body": "<script>\nЗдравствуйте", "mentions": [self.worker]}, {"Idempotency-Key": "comment-once"}
        first = self.client.post(path + "/comments", json=body, headers=headers)
        self.assertEqual(first.status_code, 201, first.json)
        self.assertEqual(self.client.post(path + "/comments", json=body, headers=headers).json, first.json)
        comment_id = first.json["id"]
        reader = app.test_client()
        sign_in(reader, self.worker)
        discussion = reader.get(path + "/comments").json
        self.assertEqual(discussion["comments"][0]["body"], body["body"])
        self.assertEqual(discussion["comment_count"], 1)
        second = self.client.post(path + "/comments", json={"body": "Новый после открытия"})
        self.assertEqual(reader.post(path + "/comments/read", json={"ids": [comment_id]}).json["unread"], 1)
        self.assertEqual(reader.get(path).json["unread_comments"], 1)
        reply = reader.post(path + "/comments", json={"body": "Ответ", "parent_id": comment_id})
        self.assertEqual(reply.status_code, 201)
        self.assertEqual(reader.post(path + "/comments", json={"body": "Второй уровень", "parent_id": reply.json["id"]}).status_code, 400)
        comment_url = f"/api/comments/{comment_id}"
        self.assertEqual(reader.delete(comment_url, json={"version": 1}).status_code, 404)
        self.assertEqual(self.client.patch(comment_url, json={"version": 1, **body, "body": "Правка"}).json["version"], 2)
        self.assertEqual(self.client.delete(comment_url, json={"version": 1}).status_code, 409)
        self.assertEqual(self.client.delete(comment_url, json={"version": 2}).status_code, 200)
        discussion = reader.get(path + "/comments").json
        self.assertEqual(discussion["comment_count"], 2)
        comments = {c["id"]: c for c in discussion["comments"]}
        self.assertIsNone(comments[comment_id]["body"])
        self.assertEqual(comments[reply.json["id"]]["parent_id"], comment_id)
        self.assertTrue(comments[second.json["id"]]["unread"])
        sign_in(reader, self.other)
        self.assertEqual(reader.get(path + "/comments").status_code, 404)

    def test_direct_link_opens_only_the_assigned_task_after_login(self):
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        task = db.add_task(self.owner, self.board, self.todo, "Личное поручение", assignee_id=self.worker)
        self.assertTrue(db.remove_board_member(self.board, self.worker, self.owner))
        db.add_task(self.owner, self.board, self.todo, "Соседняя карточка")
        path = f"/tasks/{task['id']}"
        guest = app.test_client()
        self.assertEqual(guest.get(path).location, f"/login?next={path}")
        with patch("web.app.BOT_USERNAME", "synthetic_test_bot"):
            self.assertIn(f"?start=web_task_{task['id']}", guest.get(f"/login?next={path}").get_data(as_text=True))
        with guest.session_transaction() as state:
            csrf = state["csrf"]
        challenge = issue_challenge(self.worker, path)
        response = guest.post("/auth/redeem", data={"challenge": challenge, "csrf": csrf}, follow_redirects=True)
        self.assertEqual(response.request.path, path)
        self.assertIn("Личное поручение", response.get_data(as_text=True))
        self.assertNotIn("Соседняя карточка", response.get_data(as_text=True))
        self.assertNotIn("Открыть на доске", response.get_data(as_text=True))
        self.assertEqual(guest.get(f"/?board_id={self.board}").status_code, 404)
        self.assertEqual(guest.get("/api/session").json["id"], self.worker)
        self.assertNotEqual(guest.get("/api/session").json["csrf"], csrf)
        sign_in(guest, self.other)
        self.assertEqual(guest.get(path).status_code, 404)

    def test_idempotent_create_concurrent_replay_and_scope(self):
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        body = {"board_id": self.board, "title": "Одно поручение", "assignee_id": self.worker}
        headers = {"Idempotency-Key": "web-synthetic-request"}
        second = app.test_client()
        sign_in(second, self.owner)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda client: client.post("/api/tasks", json=body, headers=headers), (self.client, second)))
        self.assertEqual([res.status_code for res in responses], [201, 201])
        self.assertEqual(responses[0].json, responses[1].json)
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM notification_jobs WHERE kind='task.created'").fetchone()[0], 1)
        self.assertEqual(self.client.post("/api/tasks", json={**body, "title": "Другое"}, headers=headers).status_code, 409)
        self.assertEqual(len(self.client.get("/api/tasks?scope=all").json["tasks"]), 1)
        sign_in(second, self.other)
        other_board = db.add_board(self.other, "Вторая доска")["id"]
        third = second.post("/api/tasks", json={"board_id": other_board, "title": "Другой актор"}, headers=headers)
        self.assertEqual(third.status_code, 201)
        self.assertNotEqual(third.json["id"], responses[0].json["id"])
