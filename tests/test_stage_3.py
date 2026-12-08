from asyncio import run
from contextlib import closing
from datetime import datetime
from io import BytesIO
from os import getenv
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from werkzeug.datastructures import FileStorage

from bot.handlers.effort import TimeEntry, time_date, time_today
from bot.handlers.tasks import _parse_deadline, cb_task_archive, cb_task_view, show_task_list
from bot.scheduler import deliver_notification
from database import db
from database.access import set_admission
from database.migrations import migrate
from services.attachments import add_attachments
from services.comments import write_comment
from services.deadlines import deadline_status
from services.notifications import preferences
from services.organization import save_structure, set_board_scope
from tests.support import sign_in
from web.app import app


class StageThreeTests(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(db, "DB_PATH", directory / "stage3.db"))
        self.enterContext(patch.dict(app.config, SECRET_KEY="synthetic-tests-only-" * 2))
        migrate()
        self.owner, self.worker, self.other = [db.get_or_create_user(tg, name)["id"] for tg, name in
                                              ((94100, "owner"), (94101, "worker"), (94102, "other"))]
        for tg in (94100, 94101, 94102):
            set_admission(tg, "active")
        self.board = db.add_board(self.owner, "Рабочая доска")["id"]
        self.target = db.add_board(self.owner, "Целевая доска")["id"]
        self.todo, self.doing, self.done = [c["id"] for c in db.get_columns(self.board)]
        self.destination = db.get_columns(self.target)[0]["id"]
        self.client, self.reader = app.test_client(), app.test_client()
        sign_in(self.client, self.owner)
        sign_in(self.reader, self.worker)

    def test_combined_search_acl_pagination_and_board_sync(self):
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        tag = db.add_tag(self.owner, "Аудит")["id"]
        ids = [db.add_task(self.owner, self.board, self.doing, f"Запись {i}", description="Сверка 100%_ОПИ",
                           deadline="2034-01-01", priority="high", assignee_id=self.worker, tag_ids=[tag])["id"] for i in range(34)]
        hidden = db.add_task(self.owner, self.target, None, "Закрытая запись", description="Сверка 100%_ОПИ", priority="high")["id"]
        comment = write_comment(self.owner, task_id=hidden, body="Закрытый маркер")
        self.assertIsNotNone(comment)
        query = f"scope=all&q=100%25_опи&column_id={self.doing}&priority=high&status=open&sort=deadline&tag_id={tag}&assignee_id={self.worker}&limit=8"
        first = self.reader.get(f"/api/tasks?{query}").json
        self.assertEqual(first["total"], 34)
        self.assertEqual([r["id"] for r in first["tasks"]], ids[::-1][:8])
        second = self.reader.get(f"/api/tasks?{query}&offset={first['next_offset']}").json
        self.assertEqual([r["id"] for r in second["tasks"]], ids[::-1][8:16])
        self.assertEqual(second["total"], 34)
        for q in (str(hidden), f"CKKO-{hidden}", "Закрытый маркер"):
            self.assertEqual(self.reader.get("/api/tasks", query_string={"scope": "all", "q": q}).json["total"], 0)
        for q in (str(ids[0]), f"ckko-{ids[0]}"):
            self.assertEqual(self.reader.get(f"/api/tasks?scope=all&q={q}").json["tasks"][0]["number"], f"CKKO-{ids[0]}")
        self.assertIn("Найдено: 34", self.reader.get("/my-tasks").get_data(as_text=True))
        sync = f"/api/boards/{self.board}/sync?priority=high"
        signature = self.client.get(sync).json["signature"]
        self.client.patch(f"/api/tasks/{ids[0]}", json={"priority": "low", "version": 1})
        filtered = self.client.get(f"/?board_id={self.board}&priority=high").get_data(as_text=True)
        self.assertNotEqual(self.client.get(sync).json["signature"], signature)
        self.assertNotIn(f'data-id="{ids[0]}" data-version=', filtered)
        self.assertIn('<span class="column-count badge">33</span>', filtered)
        self.assertEqual(self.reader.get("/api/tasks?scope=all&sort=not-allowed").status_code, 400)

    def test_board_window_counts_filters_and_next_position_include_unrendered_tasks(self):
        tag = db.add_tag(self.owner, "Сверка")['id']
        ids = [db.add_task(self.owner, self.board, self.todo, f"Синтетическая задача {i}",
                           tag_ids=[tag] if i == 0 else [])['id'] for i in range(42)]
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        url = f"/?board_id={self.board}"
        page = self.reader.get(url).get_data(as_text=True)
        self.assertEqual(page.count('class="card"'), 40)
        self.assertIn('<span class="column-count badge">42</span>', page)
        self.assertIn(f'data-next-task="{ids[1]}"', page)
        self.assertNotIn(f'data-id="{ids[0]}" data-version=', page)
        self.assertIn(f'/tasks?board_id={self.board}&amp;column_id={self.todo}', unquote(page))
        filtered = self.reader.get(f"{url}&tag_id={tag}").get_data(as_text=True)
        self.assertIn(f'data-id="{ids[0]}" data-version=', filtered)
        self.assertIn('<span class="column-count badge">1</span>', filtered)
        self.assertNotIn('data-next-task', filtered)

    def test_board_quick_assignees_preserve_other_filters_and_board_scope(self):
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        db.add_board_member(self.target, user_id=self.other, role="viewer")
        db.add_task(self.owner, self.target, self.destination, "Закрытая задача", assignee_id=self.other)
        assigned = db.add_task(self.owner, self.board, self.todo, "Совместная задача", priority="high",
                               assignee_id=self.owner, co_assignee_ids=[self.worker])["id"]
        unassigned = db.add_task(self.owner, self.board, self.todo, "Без исполнителя", priority="high")["id"]
        low_priority = db.add_task(self.owner, self.board, self.todo, "Низкий приоритет", priority="low",
                                   assignee_id=self.worker)["id"]
        url = f"/?board_id={self.board}&priority=high"
        page = self.reader.get(f"{url}&unassigned=1").get_data(as_text=True)
        people = page.split('<nav class="board-people"', 1)[1].split('</nav>', 1)[0]
        self.assertIn(f'href="/?board_id={self.board}&amp;priority=high&amp;assignee_id={self.worker}">worker</a>', people)
        self.assertNotIn(f'assignee_id={self.other}', people)
        self.assertNotIn('unassigned=1', people)
        selected = self.reader.get(f"{url}&assignee_id={self.worker}").get_data(as_text=True)
        self.assertIn('aria-current="true">worker</a>', selected)
        self.assertIn(f'data-id="{assigned}" data-version=', selected)
        self.assertNotIn(f'data-id="{unassigned}" data-version=', selected)
        self.assertNotIn(f'data-id="{low_priority}" data-version=', selected)
        self.assertIn(f'href="/?board_id={self.board}&amp;priority=high">Все</a>', selected)

    def test_workspace_first_visit_does_not_create_board(self):
        for _ in range(2):
            page = self.reader.get("/")
            self.assertIn("data-first-board", page.get_data(as_text=True))
            self.assertEqual(db.get_boards(self.worker), [])
        result = self.reader.post("/api/boards", json={"name": "Первая доска"})
        self.assertEqual(result.status_code, 201)
        self.assertEqual([board["name"] for board in db.get_boards(self.worker)], ["Первая доска"])

    def test_workspace_search_and_personal_deadline_groups(self):
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        task = db.add_task(self.owner, self.board, self.todo, "Доступная", assignee_id=self.worker, deadline="2001-01-01")["id"]
        db.add_task(self.owner, self.board, self.todo, "Без даты", assignee_id=self.worker)
        hidden = db.add_task(self.owner, self.target, self.destination, "Закрытая", assignee_id=self.owner)["id"]
        tasks = "/api/workspace/search"
        self.assertEqual(self.reader.get(tasks, query_string={"q": f"ckko-{task}"}).json["tasks"][0]["url"], f"/tasks/{task}")
        self.assertEqual(self.reader.get(tasks, query_string={"q": f"ckko-{hidden}"}).json["tasks"], [])
        self.assertEqual(self.reader.get(tasks, query_string={"q": "Целевая"}).json["boards"], [])
        self.assertEqual(self.reader.get(tasks, query_string={"q": "owner", "board_id": self.target}).json["people"], [])
        self.assertEqual(self.reader.get(tasks, query_string={"q": "WORKER"}).json["people"][0]["url"], f"/tasks?assignee_id={self.worker}")
        page = self.reader.get("/my-tasks").get_data(as_text=True)
        self.assertRegex(page, r'<th[^>]+scope="rowgroup">Просрочено <small>1</small>')
        self.assertRegex(page, r'<th[^>]+scope="rowgroup">Без срока <small>1</small>')
        self.assertNotIn(f"/tasks/{hidden}", page)

    def test_stable_setter_dates_markdown_and_protected_link(self):
        for recipient in (self.worker, self.other):
            db.add_board_member(self.board, user_id=recipient, role="viewer")
        body = "**Жирный** *курсив*\n\n- [ссылка](https://example.test/)\n- <b>сырой текст</b>\n\n1. [не ссылка](javascript:placeholder)"
        created = self.client.post("/api/tasks", headers={"Idempotency-Key": "quick"}, json={"board_id": self.board,
            "column_id": self.doing, "title": "Д" * 500, "description": body, "planned_start": "2034-01-01", "deadline": "2034-01-03",
            "assignee_id": self.owner}).json
        task_id = created["id"]
        path = f"/api/tasks/{task_id}"
        html = self.client.get(f"/tasks/{task_id}").get_data(as_text=True)
        for marker in ("<strong>Жирный</strong>", "<em>курсив</em>", "<ul><li><a", "<ol><li>", "&lt;b&gt;сырой текст&lt;/b&gt;", "03.01.2034 23:59"):
            self.assertIn(marker, html)
        self.assertNotIn('href="javascript:', html)
        self.assertEqual((created["column_id"], created["planned_start"], created["description"]), (self.doing, "2034-01-01", body))
        self.assertIsNotNone(created["updated_at"])
        self.assertIsNone(created["completed_at"])
        self.assertIsNotNone(self.client.patch(path, json={"version": 1, "column_id": self.done}).json["completed_at"])
        self.assertIsNone(self.client.patch(path, json={"version": 2, "column_id": self.doing}).json["completed_at"])
        self.assertEqual(self.client.patch(path, json={"version": 3, "assignee_id": self.worker, "co_assignee_ids": [self.other]}).status_code, 200)
        db.add_board_member(self.target, user_id=self.worker)
        db.remove_board_member(self.board, self.worker, self.owner)
        self.assertEqual(self.reader.get(path).json["can_open_board"], 0)
        self.assertEqual(self.reader.get("/api/tasks?scope=mine").json["total"], 1)
        self.assertEqual(self.client.get("/api/tasks?scope=assigned_by").json["tasks"][0]["id"], task_id)
        self.assertEqual(self.client.get(path + "/events").json["events"][1]["changes"]["completed_at"]["new"], None)
        self.assertIn(f"/tasks/{task_id}", app.test_client().get(f"/tasks/{task_id}").location)
        self.assertEqual(self.client.patch(path, json={"version": 4, "assignee_id": None, "co_assignee_ids": []}).status_code, 200)
        self.assertEqual(self.reader.get(f"/tasks/{task_id}").status_code, 404)
        self.assertEqual(self.client.get("/api/tasks?scope=assigned_by").json["total"], 0)
        self.assertEqual(self.client.get("/api/tasks?scope=all&created_by_me=1&unassigned=1").json["total"], 1)

    def test_stage_three_pages_follow_web_language(self):
        task = db.add_task(self.owner, self.board, None, "Synthetic task")["id"]
        with self.client.session_transaction() as session:
            session["lang"] = "en"
        for path, markers in (("/assigned-by-me", ["Assigned by me", "More filters and sorting", "No tasks in this section yet"]),
                              (f"/?board_id={self.board}", ["Search board", "Task actions", "In a week", "Planned start", 'href="/notifications" title="Notifications"']),
                              (f"/tasks/{task}", ["No deadline", "Duplicate", "Copy link", "Destination board"])):
            html = self.client.get(path).get_data(as_text=True)
            for marker in ['<html lang="en">', *markers]:
                self.assertIn(marker, html)

    def test_embedded_card_uses_existing_status_rights_and_conflict_rules(self):
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        task = db.add_task(self.owner, self.board, self.todo, "Доступная задача", assignee_id=self.worker)
        task_id = task["id"]
        private_id = db.add_task(self.owner, self.target, self.destination, "Закрытая задача")["id"]
        path = f"/tasks/{task_id}"
        page = self.reader.get(path + "?panel=1")
        self.assertEqual(page.headers["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        html = page.get_data(as_text=True)
        self.assertIn('data-inline="status" data-method="advance"', html)
        self.assertNotIn('data-inline="priority"', html)
        self.assertNotIn('class="task-navigation"', html.split('class="task-page"')[0])
        self.assertEqual(self.reader.get(f"/tasks/{private_id}?panel=1").status_code, 404)
        base = f"/api/tasks/{task_id}"
        self.assertEqual(self.reader.post(base + "/move", json={"column_id": self.done, "version": 1}).status_code, 404)
        self.assertEqual(self.reader.patch(base, json={"priority": "high", "version": 1}).status_code, 404)
        skip = self.reader.post(base + "/advance", json={"column_id": self.done, "version": 1})
        self.assertEqual(skip.status_code, 409)
        self.assertEqual(skip.json["current"]["next_columns"][0]["id"], self.doing)
        move = self.reader.post(base + "/advance", json={"column_id": self.doing, "version": 1})
        self.assertEqual(move.status_code, 200)
        self.assertEqual((move.json["column_id"], move.json["version"]), (self.doing, 2))
        child = self.client.post(base + "/subtasks", json={"title": "Открытая подзадача", "version": 2}, headers={"Idempotency-Key": "open-child"})
        self.assertEqual(child.status_code, 201)
        stale = self.reader.post(base + "/advance", json={"column_id": self.done, "version": 2})
        self.assertEqual((stale.status_code, stale.json["current"]["version"]), (409, 3))
        blocked = self.reader.post(base + "/advance", json={"column_id": self.done, "version": 3})
        self.assertEqual((blocked.status_code, blocked.json["code"]), (409, "open_subtasks"))

    def test_duplicate_preview_copies_selected_data_once(self):
        db.add_board_member(self.board, user_id=self.worker)
        tag = db.add_tag(self.owner, "Допустима")["id"]
        source = db.add_task(self.owner, self.board, None, "Источник", description="Описание", deadline="2034-03-21",
                             planned_start="2034-03-01", priority="high", tag_ids=[tag], assignee_id=self.worker)
        base = f"/api/tasks/{source['id']}"
        child = self.client.post(base + "/subtasks", json={"title": "Дочерняя", "version": 1}, headers={"Idempotency-Key": "child"}).json
        checklist = self.client.post(base + "/checklists", json={"title": "Список", "version": 2}).json
        item = self.client.post(f"/api/checklists/{checklist['id']}/items", json={"body": "Шаг", "version": 3}).json
        self.client.put(f"/api/checklist-items/{item['id']}/completion", json={"completed": True, "version": 4})
        write_comment(self.owner, task_id=source["id"], body="Не копировать")
        endpoint = base + "/duplicate"
        before = self.client.get(base).json
        request = {"board_id": self.target, "column_id": self.destination, "expected_version": before["version"],
                   "options": {"assignees": True, "dates": True, "subtasks": True}}
        self.assertTrue(self.client.post(endpoint, json=request).json["problems"])
        db.add_board_member(self.target, user_id=self.worker, role="viewer")
        preview = self.client.post(endpoint, json=request).json
        self.assertEqual(preview["problems"], [])
        self.assertEqual([entry["id"] for entry in preview["entries"]], [source["id"], child["id"]])
        headers = {"Idempotency-Key": "copy"}
        payload = {**request, "confirmation": preview["confirmation"]}
        self.assertEqual(self.client.post(endpoint, json={**payload, "confirmation": "0" * 64}, headers=headers).status_code, 409)
        copy = self.client.post(endpoint, json=payload, headers=headers)
        self.assertEqual(copy.status_code, 201, copy.json)
        record = copy.json
        self.assertEqual(self.client.post(endpoint, json=payload, headers=headers).json, record)
        self.assertEqual(self.client.post(endpoint, json={**payload, "options": {}}, headers=headers).status_code, 409)
        self.assertNotEqual(record["number"], before["number"])
        self.assertEqual((record["priority"], record["deadline"], record["planned_start"], record["comment_count"],
                          record["checklist_done"], record["checklist_total"], record["subtask_total"]),
                         ("high", "2034-03-21", "2034-03-01", 0, 0, 1, 1))
        self.assertEqual(record["tags"], before["tags"])
        self.assertEqual(record["assignees"], before["assignees"])
        self.assertEqual(self.client.get(f"/api/tasks?scope=all&board_id={self.target}").json["total"], 2)
        events = self.client.get(f"/api/tasks/{record['id']}/events").json["events"]
        self.assertEqual([event["event_type"] for event in events], ["subtask.created", "task.created"])
        mv = self.client.post(base + "/move-board", json={k: v for k, v in request.items() if k != "options"}).json
        self.assertTrue(any("родитель" in problem for problem in mv["problems"]))

    def test_move_requires_both_boards_and_keeps_task_data(self):
        source_viewer = db.get_or_create_user(94103, "reader")['id']
        set_admission(94103, "active")
        db.add_board_member(self.board, user_id=source_viewer, role="viewer")
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        target = db.add_board(self.other, "Другая область")["id"]
        column = db.get_columns(target)[0]["id"]
        tag = db.add_tag(self.owner, "Несовместимая метка")["id"]
        task = db.add_task(self.owner, self.board, None, "Сводка", description="Область ОПИ", assignee_id=self.worker, tag_ids=[tag])
        task_id = task["id"]
        base = f"/api/tasks/{task_id}"
        path = base + "/move-board"
        comment = write_comment(self.worker, task_id=task_id, body="Не потерять обсуждение")
        content = b"stage-3 attachment"
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict("os.environ", ATTACHMENTS_PATH=str(root)))
        with closing(FileStorage(stream=BytesIO(content), filename="sample.txt", content_type="text/plain")) as file:
            attach, = add_attachments(task_id, self.owner, files=[file], draft=False, request_key="attach", root=root)
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE attachments SET status='ready' WHERE id=?", (attach,))
            conn.execute("INSERT INTO task_subscribers(task_id,user_id) VALUES(?,?)", (task_id, source_viewer))
            for recipient in (self.worker, source_viewer):
                preferences(conn, recipient, {"quiet_start": None, "quiet_end": None})
        queued = write_comment(self.owner, task_id=task_id, body="Поставить в очередь до переноса")
        source_client, target_client = app.test_client(), app.test_client()
        sign_in(source_client, source_viewer)
        sign_in(target_client, self.other)
        self.assertEqual(source_client.get(base + "/events").status_code, 200)
        self.assertEqual(target_client.get(base).status_code, 404)
        payload = {"board_id": target, "column_id": column, "expected_version": self.client.get(base).json["version"]}
        self.assertEqual(self.client.post(path, json=payload).status_code, 404)
        db.add_board_member(target, user_id=self.owner, role="editor")
        preview = self.client.post(path, json=payload).json
        self.assertEqual(len(preview["problems"]), 2)
        self.assertEqual(self.client.post(path, json={**payload, "confirmation": preview["confirmation"]}).status_code, 409)
        self.assertEqual(self.client.get(base).json["board_id"], self.board)
        db.add_board_member(target, user_id=self.worker, role="viewer")
        before = self.client.patch(base, json={"tag_ids": [], "version": payload["expected_version"]}).json
        stale = self.client.post(path, json=payload)
        self.assertEqual((stale.status_code, stale.json["current"]["version"]), (409, before["version"]))
        payload["expected_version"] = before["version"]
        preview = self.client.post(path, json=payload).json
        self.assertFalse(preview["problems"])
        new_viewer = db.get_or_create_user(94104, "target-reader")["id"]
        set_admission(94104, "active")
        db.add_board_member(target, user_id=new_viewer, role="viewer")
        self.assertEqual(self.client.post(path, json={**payload, "confirmation": preview["confirmation"]}).status_code, 409)
        preview = self.client.post(path, json=payload).json
        db.remove_board_member(target, self.owner, self.other)
        self.assertEqual(self.client.post(path, json={**payload, "confirmation": preview["confirmation"]}).status_code, 404)
        db.add_board_member(target, user_id=self.owner, role="editor")
        old_events = self.client.get(base + "/events").json["events"]
        preview = self.client.post(path, json=payload).json
        moved = self.client.post(path, json={**payload, "confirmation": preview["confirmation"]})
        self.assertEqual(moved.status_code, 200, moved.json)
        self.assertEqual((moved.json["id"], moved.json["board_id"], moved.json["assignees"]),
                         (task_id, target, before["assignees"]))
        self.assertEqual(db.get_task(task_id, self.owner)["setter_id"], self.owner)
        events = target_client.get(base + "/events").json["events"]
        self.assertEqual(events[1:], old_events)
        self.assertEqual(events[0]["changes"]["board_id"], {"old": self.board, "new": target})
        self.assertEqual({row["id"] for row in target_client.get(base + "/comments").json["comments"]}, {comment["id"], queued["id"]})
        with target_client.get(f"/api/attachments/{attach}/download") as response:
            self.assertEqual(response.data, content)
        self.assertEqual(source_client.get(f"/api/attachments/{attach}/download").status_code, 404)
        self.assertEqual(source_client.get(base + "/events").status_code, 404)
        self.assertEqual(self.client.post(path, json={**payload, "confirmation": preview["confirmation"]}).status_code, 409)
        with closing(db.get_connection()) as conn:
            recipients = conn.execute("""SELECT recipient_id FROM notification_deliveries WHERE EXISTS (
                SELECT 1 FROM json_each(reasons) WHERE value='moved_board')""").fetchall()
            self.assertEqual([row[0] for row in recipients], [self.worker])
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=98)))
        for _ in range(40):
            if not run(deliver_notification(bot)):
                break
        delivered = bot.send_message.call_args_list
        self.assertNotIn(94103, {call.args[0] for call in delivered if f"CKKO-{task_id} " in call.args[1]})
        with closing(db.get_connection()) as conn:
            old_delivery = conn.execute("""SELECT d.status FROM notification_deliveries d JOIN notification_jobs j ON j.id=d.job_id
                WHERE j.kind='comment.created' AND d.recipient_id=?""", (source_viewer,)).fetchone()
            self.assertEqual(old_delivery["status"], "suppressed")
        moved_messages = [call.args for call in delivered if "Задача перенесена на другую доску" in call.args[1]]
        self.assertEqual([recipient for recipient, _ in moved_messages], [94101])
        if getenv("STAGE3_MOCK_OUTPUT") == "1":
            print(moved_messages[0][1], end="\n\n")

    def test_move_keeps_origin_project_of_routed_task(self):
        set_admission(94100, "active", admin=True)
        sign_in(self.client, self.owner)
        project = save_structure(self.owner, "projects", None, {"name": "Синтетический проект", "owner_id": self.owner})
        dept = save_structure(self.owner, "departments", None, {"name": "ОИКО", "routing_board_id": self.target, "lead_id": self.worker})
        set_board_scope(self.owner, self.board, {"visibility": "private", "project_id": project})
        destination = db.add_board(self.owner, "Другая рабочая доска")["id"]
        db.add_board_member(destination, user_id=self.worker, role="viewer")
        column = db.get_columns(destination)[0]["id"]
        tag = db.add_tag(self.owner, "Исходный проект")["id"]
        task = db.add_task(self.owner, self.board, None, "Маршрутизированная задача", target_department_id=dept,
                           assignee_id=self.worker, tag_ids=[tag])["id"]
        path = f"/api/tasks/{task}/move-board"
        data = {"board_id": destination, "column_id": column, "expected_version": 1}
        preview = self.client.post(path, json=data).json
        self.assertEqual(preview["problems"], [])
        self.assertEqual(self.client.post(path, json={**data, "confirmation": preview["confirmation"]}).status_code, 200)
        moved = db.get_task(task, self.worker)
        self.assertEqual((moved["board_id"], moved["origin_board_id"], moved["origin_project_id"], moved["setter_id"]),
                         (destination, self.board, project, self.owner))
        self.assertIn("Маршрутизированная задача", self.client.get("/assigned-by-me").get_data(as_text=True))

    def test_archived_board_and_legacy_missing_column(self):
        self.assertEqual(self.client.delete(f"/api/boards/{self.target}").status_code, 200)
        self.assertEqual(self.client.get(f"/?board_id={self.target}").status_code, 404)
        self.assertEqual(self.client.post("/api/tasks", json={"title": "No", "board_id": self.target}).status_code, 403)
        self.assertIn("Целевая доска", self.client.get("/archive").get_data(as_text=True))
        with self.client.session_transaction() as session:
            csrf = session["csrf"]
        self.assertEqual(self.client.post(f"/archive/boards/{self.target}/restore", data={"csrf": csrf}).status_code, 303)
        self.assertEqual(self.client.get(f"/?board_id={self.target}").status_code, 200)
        task = db.add_task(self.owner, self.board, None, "Архив без столбца")
        path = f"/api/tasks/{task['id']}"
        self.client.post(path + "/archive", json={"version": 1})
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE tasks SET column_id=NULL WHERE id=?", (task["id"],))
        self.assertIn("Столбец для восстановления", self.client.get(f"/tasks/{task['id']}").get_data(as_text=True))
        self.assertEqual(self.client.post(path + "/restore", json={"version": 2}).status_code, 409)
        self.assertEqual(self.client.post(path + "/restore", json={"version": 2, "column_id": self.destination}).status_code, 400)
        self.assertEqual(self.client.post(path + "/restore", json={"version": 2, "column_id": self.doing}).json["column_id"], self.doing)

    def test_deadline_boundaries_and_independent_filters(self):
        when = datetime(2034, 1, 8, 23, 59, tzinfo=ZoneInfo("Europe/Moscow"))  # Sunday
        deadlines = ("2034-01-01", "2034-01-08 23:58", "2034-01-08", "2034-01-09", None, "2034-01-08 23:50")
        ids = [db.add_task(self.owner, self.board, self.done if i == 5 else self.todo, f"Срок {i}", deadline=value)["id"]
               for i, value in enumerate(deadlines)]
        self.assertEqual([deadline_status(value, i == 5, when) for i, value in enumerate(deadlines)],
                         ["overdue", "overdue", "soon", "soon", "none", "done"])
        for mode, expected in (("none", ids[4:5]), ("overdue", ids[:2]), ("today", ids[1:3]), ("week", ids[1:3])):
            tasks, _ = db.list_tasks(self.owner, scope="all", due=mode, unassigned=True, now=when)
            self.assertEqual({t["id"] for t in tasks}, set(expected))
        monday = when.replace(day=9, hour=0, minute=0)
        tasks, _ = db.list_tasks(self.owner, scope="all", due="week", now=monday)
        self.assertEqual([t["id"] for t in tasks], ids[3:4])
        self.assertEqual(deadline_status("2034-01-08", False, monday), "overdue")

    def test_only_live_comments_searchable_and_stable_order(self):
        old = db.add_task(self.owner, self.board, None, "Первая", "запрос из описания", deadline="2034-01-01", priority="low")
        recent = db.add_task(self.owner, self.board, None, "Вторая", deadline="2034-01-01 03:00", priority="high")
        no_date = db.add_task(self.owner, self.board, None, "Третья")
        view = self.client.get("/api/tasks?scope=all&sort=deadline").json
        self.assertEqual([t["id"] for t in view["tasks"]], [recent["id"], old["id"], no_date["id"]])
        first = self.client.get("/api/tasks?scope=all&limit=1").json
        next_page = self.client.get(f"/api/tasks?scope=all&limit=1&cursor={first['next_cursor']}").json
        self.assertEqual((next_page["total"], next_page["tasks"][0]["id"]), (3, recent["id"]))
        comment = write_comment(self.owner, task_id=recent["id"], body="Запрос из комментария")
        self.assertEqual(self.client.get("/api/tasks", query_string={"scope": "all", "q": "запрос"}).json["total"], 2)
        write_comment(self.owner, comment_id=comment["id"], delete=True, version=1)
        self.assertEqual(self.client.get("/api/tasks", query_string={"scope": "all", "q": "запрос"}).json["total"], 1)
        self.assertNotIn("Несовместимая метка", self.reader.get("/tasks").get_data(as_text=True))


class TelegramStageThreeTests(IsolatedAsyncioTestCase):
    async def test_date_prompts_accept_iso_legacy_and_today(self):
        now = datetime(2026, 12, 8, 15, 30)
        with patch("bot.handlers.tasks.work_now", return_value=now):
            for value, expected in (
                ("2028-02-29", "2028-02-29"), ("29-02-2028 09:15", "2028-02-29 09:15"),
                ("2028-02-29 09:15", "2028-02-29 09:15"), ("сегодня", "2026-12-08"),
                ("2026-02-29", None), ("2026-12-08 25:00", None),
            ):
                self.assertEqual(_parse_deadline(value), expected)
        state = AsyncMock()
        state.get_data.return_value = {"key": "ab" * 8}
        stale = SimpleNamespace(data="effort:today:" + "cd" * 8, answer=AsyncMock())
        today = SimpleNamespace(data="effort:today:" + "ab" * 8, answer=AsyncMock())
        invalid = SimpleNamespace(text="2026-12-09", answer=AsyncMock())
        with patch("bot.handlers.effort.work_now", return_value=now), patch("bot.handlers.effort.respond", new_callable=AsyncMock):
            await time_date(invalid, state)
            await time_today(stale, state)
            invalid.answer.assert_awaited_once()
            stale.answer.assert_awaited_once()
            state.set_state.assert_not_awaited()
            await time_today(today, state)
            today.answer.assert_awaited_once()
            state.update_data.assert_awaited_once_with(work_date="2026-12-08")
            state.set_state.assert_awaited_once_with(TimeEntry.minutes)

    async def test_same_version_stats_and_acl_from_old_buttons(self):
        self.enterContext(patch.object(db, "DB_PATH", Path(self.enterContext(TemporaryDirectory())) / "bot.db"))
        migrate()
        owner, primary, co = (db.get_or_create_user(tg, name) for tg, name in ((94700, "owner"), (94701, "primary"), (94702, "co")))
        for tg in range(94700, 94703):
            set_admission(tg, "active")
        board = db.add_board(owner['id'], "<ОПИ>")["id"]
        for user in (primary, co):
            db.add_board_member(board, user_id=user["id"], role="viewer")
        todo, doing, done = [c["id"] for c in db.get_columns(board)]
        task = db.add_task(owner["id"], board, todo, "Сверка <ОИКО> & ОА", assignee_id=primary["id"], co_assignee_ids=[co["id"]], priority="high")
        task_id = task["id"]
        for i in range(16):
            db.add_task(owner["id"], board, todo, f"Запись {i}", assignee_id=primary["id"], priority="high")
        call = SimpleNamespace(data=f"task:done:{task_id}", answer=AsyncMock())
        respond = self.enterContext(patch("bot.handlers.tasks.respond", new_callable=AsyncMock))
        with patch.object(db, "_attach_tags_to_tasks", wraps=db._attach_tags_to_tasks) as decorate:
            await show_task_list(call, owner["id"], "set", 999, "oh")
            self.assertEqual(len(decorate.call_args.args[0]), 1)
        self.assertIn("Страница 3 из 3", respond.call_args.args[1])
        self.assertIn("&lt;ОПИ&gt;", respond.call_args.args[1])
        if getenv("STAGE3_MOCK_OUTPUT") == "1":
            print(respond.call_args.args[1], end="\n\n")
        await cb_task_view(call, primary)
        self.assertEqual(db.get_task(task_id, primary["id"])["column_id"], todo)
        self.assertIn("Основной: primary", respond.call_args.args[1])
        if getenv("STAGE3_MOCK_OUTPUT") == "1":
            print(respond.call_args.args[1], end="\n\n")
        call.data = f"task:m:{task_id:x}:{done:x}:1"
        await cb_task_view(call, primary)
        self.assertEqual(db.get_task(task_id, primary["id"])["column_id"], todo)
        call.data = f"task:m:{task_id:x}:{doing:x}:1"
        await cb_task_view(call, co)
        self.assertEqual(db.get_task(task_id, co["id"])["column_id"], todo)
        await cb_task_view(call, primary)
        await cb_task_view(call, primary)
        self.assertEqual(db.get_task(task_id, primary["id"])["version"], 2)
        call.data = f"task:m:{task_id:x}:{done:x}:2"
        await cb_task_view(call, primary)
        self.assertEqual(db.get_stats(co["id"])["done"], 1)
        self.assertEqual(db.list_tasks(co["id"], scope="mine", status=1)[0][0]["id"], task_id)
        call.data = f"task:a:{task_id:x}:3"
        await cb_task_archive(call, owner)
        self.assertIsNone(db.get_task(task_id, owner["id"])["archived_at"])
        call.data = f"task:x:{task_id:x}:3"
        await cb_task_archive(call, owner)
        await cb_task_archive(call, owner)
        self.assertEqual(db.get_stats(co["id"])["total"], 0)
        await show_task_list(call, co["id"], "arc", 0)
        self.assertIn(f"CKKO-{task_id}", respond.call_args.args[1])
        if getenv("STAGE3_MOCK_OUTPUT") == "1":
            print(respond.call_args.args[1], end="\n\n")
        call.data = f"task:r:{task_id:x}:4"
        await cb_task_archive(call, owner)
        db.remove_board_member(board, co["id"], owner["id"])
        db.update_task(task_id, owner["id"], {"co_assignee_ids": []}, version=5)
        respond.reset_mock()
        call.data = f"task:view:{task_id}"
        await cb_task_view(call, co)
        respond.assert_not_called()
        call.answer.assert_awaited_with("Задача не найдена.", show_alert=True)
