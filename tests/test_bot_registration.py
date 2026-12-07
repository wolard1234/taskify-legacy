import os
import re
from contextlib import closing
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, main
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import EditMessageText, GetUserProfilePhotos, SendMessage
from aiogram.types import Chat, Message, PhotoSize, Update, UserProfilePhotos
from PIL import Image

from bot.navigation import track_sent_messages
from database import db
from database.access import redeem_challenge, set_admission
from database.migrations import migrate
from services.organization import save_structure, update_employee
from run_bot import create_dispatcher
from services.avatars import store_photo, thumbnail
from services.checklists import list_checklists, write_checklist
from services.comments import write_comment


class RegistrationMigrationTests(TestCase):
    def test_legacy_user_keeps_tasks_and_completes_profile(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "legacy.sqlite"))
        with closing(db.get_connection(mode="rwc")) as conn, conn:
            conn.executescript("""
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY, telegram_id INTEGER UNIQUE, username TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                INSERT INTO users (id, telegram_id, username) VALUES (9, 109, 'legacy');
            """)
        migrate()
        user = db.get_or_create_user(109, "legacy")
        self.assertEqual((user["id"], user["full_name"], user["department_id"]), (9, "", None))
        personal = db.add_board(user["id"], "Personal")["id"]
        with closing(db.get_connection()) as conn, conn:
            task_id = conn.execute("INSERT INTO tasks (user_id, board_id, title) VALUES (?, ?, 'Keep this task')",
                                   (user["id"], personal)).lastrowid
        owner = db.get_or_create_user(110, "owner")["id"]
        set_admission(110, "active")
        department = db.add_board(owner, "CX")["id"]
        self.assertFalse(db.register_user(user["id"], department, "Иванов Иван"))
        db.update_department(department, owner, owner, set())
        self.assertTrue(db.register_user(user["id"], department, "Иванов Иван"))
        self.assertFalse(db.register_user(user["id"], department, "Другая Фамилия"))
        self.assertEqual(db.get_user_by_id(user["id"])["full_name"], "Иванов Иван")
        self.assertIsNone(db.get_task(task_id, user["id"]))
        self.assertTrue(set_admission(109, "active"))
        self.assertEqual(db.get_task(task_id, user["id"])["title"], "Keep this task")
        self.assertFalse(db.user_can_edit_board(department, user["id"]))


class RegistrationBotTests(IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.dispatcher = create_dispatcher()

    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "bot.sqlite"))
        migrate()
        self.bot = Bot(token="12345:test")
        self.bot.session.middleware(track_sent_messages)
        self.addAsyncCleanup(self.bot.session.close)
        self.update_id = 1
        self.message_id = 0
        self.profile_photos = UserProfilePhotos(total_count=0, photos=[])

        async def request(bot, method, timeout=None):
            if isinstance(method, SendMessage):
                self.message_id += 1
                return Message(
                    message_id=self.message_id, date=datetime.now(timezone.utc),
                    chat=Chat(id=method.chat_id, type="private"), text=method.text,
                )
            if isinstance(method, GetUserProfilePhotos):
                return self.profile_photos
            return True

        self.request = self.enterContext(patch.object(self.bot.session, "make_request", AsyncMock(side_effect=request)))

    async def feed(self, telegram_id, *, text=None, callback=None, chat_type="private", message_id=None):
        user = {"id": telegram_id, "is_bot": False, "first_name": "Тест", "username": f"tester{telegram_id}"}
        if message_id is None:
            self.message_id += 1
            message_id = self.message_id
        message = {
            "message_id": message_id, "date": 1795432800, "from": user,
            "chat": {"id": telegram_id if chat_type == "private" else -100, "type": chat_type},
            "text": text if callback is None else "Меню",
        }
        payload = {"message": message} if callback is None else {"callback_query": {
            "id": str(self.update_id), "from": user, "chat_instance": "test", "data": callback, "message": message,
        }}
        before = self.request.await_count
        await self.dispatcher.feed_update(self.bot, Update.model_validate({"update_id": self.update_id, **payload}))
        self.update_id += 1
        return [call.args[1] for call in self.request.await_args_list[before:]]

    async def test_time_entry_confirmation_and_personal_week(self):
        owner = db.get_or_create_user(503, "tester503")["id"]
        worker = db.get_or_create_user(504, "tester504")["id"]
        for telegram in (503, 504):
            set_admission(telegram, "active")
        board = db.add_board(owner, "Synthetic time")['id']
        db.add_board_member(board, user_id=worker, role="viewer")
        task = db.add_task(owner, board, None, "Учёт времени", assignee_id=worker,
                           estimates={"people": [{"user_id": worker, "planned_minutes": 0}]})['id']
        card, _ = await self.feed(504, callback=f"task:view:{task}")
        self.assertIn("План: 0 мин · факт: 0 мин", card.text)
        button = next(row[0].callback_data for row in card.reply_markup.inline_keyboard if row[0].text == "Внести время")
        self.assertTrue((await self.feed(504, callback=button, chat_type="group"))[0].show_alert)
        await self.feed(504, callback=button)
        self.assertIn("не будущую", (await self.feed(504, text="2099-01-01"))[0].text)
        await self.feed(504, text="сегодня")
        self.assertIn("от 1 минуты", (await self.feed(504, text="0"))[0].text)
        confirm, = await self.feed(504, text="1:30")
        self.assertIn("1 ч 30 мин", confirm.text)
        submit = confirm.reply_markup.inline_keyboard[0][0].callback_data
        await self.feed(504, callback=submit)
        self.assertTrue((await self.feed(504, callback=submit))[0].show_alert)
        self.assertTrue((await self.feed(504, callback=button))[0].show_alert)
        self.assertEqual(db.get_task(task, worker)["fact_minutes"], 90)
        self.assertIn("факт 1 ч 30 мин", (await self.feed(504, text="/time"))[0].text)
        self.assertTrue((await self.feed(504, callback="menu:department-time"))[0].show_alert)
        current = db.get_task(task, worker)["version"]
        button = f"effort:new:{task:x}:{current:x}"
        for reason in ("cancel", "stale", "revoked"):
            if reason == "revoked":
                button = f"effort:new:{task:x}:{db.get_task(task, worker)['version']:x}"
            await self.feed(504, callback=button)
            await self.feed(504, text="сегодня")
            confirmation, = await self.feed(504, text="15")
            save, cancel = (row[0].callback_data for row in confirmation.reply_markup.inline_keyboard)
            if reason == "cancel":
                await self.feed(504, callback=cancel)
            elif reason == "stale":
                db.update_task(task, owner, {"title": "Новая версия"}, version=current)
            else:
                set_admission(504, "disabled")
            self.assertTrue((await self.feed(504, callback=save))[0].show_alert)
            self.assertEqual(db.get_task(task, owner)["fact_minutes"], 90)

    async def test_web_login_and_deep_link_require_private_active_user(self):
        owner = db.get_or_create_user(501, "tester501")["id"]
        outsider = db.get_or_create_user(502, "tester502")["id"]
        board = db.add_board(owner, "Private fixture")["id"]
        set_admission(501, "active", admin=True)
        set_admission(502, "active")
        task = db.add_task(owner, board, None, "Synthetic private task")
        task_id = task["id"]
        self.assertEqual(await self.feed(501, text="/web", chat_type="group"), [])
        self.assertTrue((await self.feed(501, callback="menu:web", chat_type="group"))[0].show_alert)
        self.assertIn("Доска недоступна", (await self.feed(502, text=f"/start web_board_{board}"))[0].text)
        self.assertIn("Задача недоступна", (await self.feed(502, text=f"/start web_task_{task_id}"))[0].text)
        report_command = "/start web_report_2026-11-23_2026-11-29"
        self.assertIn("Отчёт недоступен", (await self.feed(502, text=report_command))[0].text)
        self.assertEqual(await self.feed(501, text=f"/start web_task_{task_id}", chat_type="group"), [])
        for update, next_path in (({"text": "/web"}, "/"), ({"callback": "menu:web"}, "/"),
                                  ({"text": f"/start web_board_{board}"}, f"/?board_id={board}"),
                                  ({"text": f"/start web_task_{task_id}"}, f"/tasks/{task_id}"),
                                  ({"text": f"/start web_task_{task_id}_attachments"}, f"/tasks/{task_id}?section=attachments")):
            response = (await self.feed(501, **update))[0]
            challenge = re.search(r'/login#challenge=([\w-]{43})"', response.text)[1]
            self.assertTrue(response.disable_web_page_preview)
            self.assertEqual(redeem_challenge(challenge, "synthetic-bot-peer")[1], next_path)
        with patch("database.access.time", return_value=datetime.now(timezone.utc).timestamp() + 61):
            response = (await self.feed(501, text=report_command))[0]
            challenge = re.search(r'/login#challenge=([\w-]{43})"', response.text)[1]
            self.assertEqual(redeem_challenge(challenge, "synthetic-bot-peer")[1], "/analytics?scope=team&from=2026-11-23&to=2026-11-29")
        set_admission(501, "disabled")
        self.assertIn("Доступ отключён", (await self.feed(501, text="/web"))[0].text)
        self.assertTrue((await self.feed(501, callback="menu:list"))[0].show_alert)
        self.assertEqual(db.get_user_by_id(outsider)["admission_status"], "active")

    async def test_login_imports_and_refreshes_only_the_telegram_photo(self):
        uid = db.get_or_create_user(501, "tester501")["id"]
        set_admission(501, "active")
        self.profile_photos = UserProfilePhotos(total_count=1, photos=[[
            PhotoSize(file_id="remote-file", file_unique_id="v1", width=320, height=320, file_size=4096),
        ]])
        image = BytesIO()
        Image.new("RGB", (320, 320), "blue").save(image, "JPEG")
        image.seek(0)
        store_photo(uid, "upload", thumbnail(image))

        async def download(file, *, destination, timeout):
            destination.write(image.getvalue())
            destination.seek(0)

        with patch.object(self.bot, "download", side_effect=download) as fetch:
            self.assertIn("Войти в веб-панель", (await self.feed(501, text="/web"))[0].text)
            await self.feed(501, callback="menu:web")
            fetch.assert_awaited_once()
        with closing(db.get_connection()) as conn:
            self.assertEqual(list(map(tuple, conn.execute("SELECT source, remote_id FROM profile_photos ORDER BY source"))),
                             [("telegram", "v1"), ("upload", "")])

        with patch.object(self.bot, "get_user_profile_photos", side_effect=TelegramNetworkError(GetUserProfilePhotos(user_id=501), "test")):
            self.assertIn("Войти в веб-панель", (await self.feed(501, text="/web"))[0].text)
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM profile_photos").fetchone()[0], 2)
        self.profile_photos = UserProfilePhotos(total_count=0, photos=[])
        await self.feed(501, text="/web")
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT source FROM profile_photos").fetchone()[0], "upload")

    async def test_comment_read_reply_and_revocation_in_telegram(self):
        owner = db.get_or_create_user(511, "tester511")["id"]
        worker = db.get_or_create_user(512, "tester512")["id"]
        set_admission(511, "active")
        set_admission(512, "active")
        board = db.add_board(owner, "Synthetic")['id']
        db.add_board_member(board, user_id=worker, role="viewer")
        task = db.add_task(owner, board, None, "Согласование", assignee_id=worker)
        comment = write_comment(owner, task_id=task["id"], body="<проверка>")
        self.assertEqual(db.get_task(task["id"], worker)["unread_comments"], 1)
        prefix = f"comments:l:{task['id']:x}"
        methods = await self.feed(512, callback=prefix)
        self.assertIn("&lt;проверка&gt;", methods[0].text)
        self.assertEqual(db.get_task(task["id"], worker)["unread_comments"], 0)
        await self.feed(512, callback=f"comments:r:{task['id']:x}:{comment['id']:x}")
        self.assertIn("сохранён", (await self.feed(512, text="Подтверждаю"))[0].text)
        self.assertEqual(db.get_task(task["id"], owner)["unread_comments"], 1)
        await self.feed(512, callback=f"comments:r:{task['id']:x}:{comment['id']:x}")
        db.remove_board_member(board, worker, owner)
        db.update_task(task["id"], owner, {"assignee_id": None}, version=3)
        self.assertIn("недоступно", (await self.feed(512, text="Не сохранять"))[0].text)
        self.assertTrue((await self.feed(512, callback=prefix))[0].show_alert)

    async def test_checklist_buttons_reject_stale_versions_and_current_revocation(self):
        owner = db.get_or_create_user(513, "tester513")["id"]
        worker = db.get_or_create_user(514, "tester514")["id"]
        for tg in (513, 514):
            set_admission(tg, "active")
        board = db.add_board(owner, "Чек-лист")['id']
        db.add_board_member(board, user_id=worker, role="viewer")
        task = db.add_task(owner, board, None, "Контроль", assignee_id=worker)["id"]
        checklist = write_checklist(owner, "list.create", {"title": "Сверка", "version": 1}, task_id=task)["id"]
        item = write_checklist(owner, "item.create", {"body": "Проверить", "version": 2}, checklist_id=checklist)["id"]
        card, _ = await self.feed(514, callback=f"task:view:{task}")
        button = next(row[0] for row in card.reply_markup.inline_keyboard if row[0].text == "Чек-листы")
        _, panel = await self.feed(514, callback=button.callback_data)
        self.assertIn("0/1", panel.text)
        _, panel = await self.feed(514, callback=panel.reply_markup.inline_keyboard[0][0].callback_data)
        toggle = panel.reply_markup.inline_keyboard[0][0].callback_data
        self.assertEqual(toggle, f"cl:t:{task:x}:{item:x}:3:1")
        ack, panel = await self.feed(514, callback=toggle)
        self.assertIn("Сохранено", ack.text)
        self.assertIn("1/1", panel.text)
        stale, _ = await self.feed(514, callback=toggle)
        self.assertIn("изменились", stale.text)
        self.assertEqual(list_checklists(task, owner)["progress"], {"total": 1, "done": 1})
        reverse = panel.reply_markup.inline_keyboard[0][0].callback_data
        db.remove_board_member(board, worker, owner)
        db.update_task(task, owner, {"assignee_id": None}, version=4)
        self.assertTrue((await self.feed(514, callback=reverse))[0].show_alert)

    async def test_archive_confirmation_and_replayed_add_message(self):
        user = db.get_or_create_user(504, "tester504")["id"]
        set_admission(504, "active")
        board = db.get_or_create_default_board(user)["id"]
        await self.feed(504, text="/add Проверка", message_id=101)
        await self.feed(504, text="/add Проверка", message_id=101)
        tasks = db.get_tasks_by_column(board, db.get_columns(board)[0]["id"], user)
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        with patch.dict(os.environ, WEB_URL="https://stage.example"):
            card, _ = await self.feed(504, callback=f"task:view:{task['id']}")
        self.assertIn(f"https://stage.example/tasks/{task['id']}", [button.url for row in card.reply_markup.inline_keyboard for button in row])
        prompt, _ = await self.feed(504, callback=f"task:a:{task['id']:x}:1")
        self.assertIn("может быть восстановлена", prompt.text)
        self.assertIsNone(db.get_task(task["id"], user)["archived_at"])
        await self.feed(504, callback=prompt.reply_markup.inline_keyboard[0][0].callback_data)
        self.assertIsNotNone(db.get_task(task["id"], user)["archived_at"])

    async def test_registration_gates_commands_callbacks_and_role_scopes(self):
        owner = db.get_or_create_user(100, "owner")["id"]
        employee = db.get_or_create_user(101, "tester101")["id"]
        lead = db.get_or_create_user(102, "tester102")["id"]
        admin = db.get_or_create_user(103, "tester103")["id"]
        cx = db.add_board(owner, "CX")["id"]
        method = db.add_board(owner, "Методология")["id"]
        hidden = db.add_board(owner, "Не отдел")["id"]
        set_admission(100, "active")
        set_admission(102, "active")
        db.add_board_member(cx, "tester102")
        db.update_department(cx, owner, lead, set())
        db.update_department(method, owner, owner, set())
        self.assertTrue(db.register_user(admin, method, "Сидоров Сидор"))
        set_admission(103, "active", admin=True)

        self.assertEqual(await self.feed(101, text="/start", chat_type="group"), [])
        for text in ("/start", "/add Нельзя создать задачу"):
            response, = await self.feed(101, text=text)
            self.assertEqual([row[0].callback_data for row in response.reply_markup.inline_keyboard], [
                f"reg:department:{cx}", f"reg:department:{method}",
            ])
        self.assertEqual(db.get_all_tasks_for_user(employee), [])
        responses = await self.feed(101, callback=f"reg:department:{hidden}")
        self.assertIn("выбери доступный отдел", responses[0].text)
        responses = await self.feed(101, callback=f"reg:department:{cx}")
        self.assertIn("отчество", responses[-1].text)
        response, = await self.feed(101, callback="menu:web")
        self.assertTrue(response.show_alert)
        response, = await self.feed(101, text="123")
        self.assertIn("фамилию и имя", response.text)
        self.assertIsNone(db.get_user_by_id(employee)["department_id"])
        response, = await self.feed(101, text="  Иванов  Иван Иванович ")
        self.assertIn("Дождись подтверждения", response.text)
        response, = await self.feed(101, callback="menu:web")
        self.assertTrue(response.show_alert)
        set_admission(101, "active")
        response, = await self.feed(101, text="/start")
        self.assertIn("Иванов Иван Иванович", response.text)
        keys = [button.callback_data for row in response.reply_markup.inline_keyboard for button in row]
        self.assertIn("menu:profile", keys)
        self.assertIn("menu:add", keys)
        self.assertNotIn("menu:departments", keys)
        self.assertEqual(db.get_user_by_id(employee)["department_id"], cx)
        self.assertFalse(db.user_can_edit_board(cx, employee))

        responses = await self.feed(101, callback="menu:profile")
        self.assertIn("Роль: Сотрудник", responses[0].text)
        response, = await self.feed(101, callback="menu:departments")
        self.assertTrue(response.show_alert)
        response, = await self.feed(101, text="/add Первая задача")
        self.assertIn("Задача добавлена", response.text)

        response, = await self.feed(101, text="/list")
        self.assertIn("Тебе не назначено активных задач", response.text)
        db.add_board_member(cx, "tester101")
        todo, _, done = db.get_columns(cx)
        db.add_task(owner, cx, todo["id"], "Назначена мне", assignee_id=employee)
        db.add_task(owner, cx, done["id"], "Выполнена мной", assignee_id=employee)
        db.add_task(employee, cx, todo["id"], "Назначил другому", assignee_id=lead)
        for response in ((await self.feed(101, callback="menu:list"))[0], (await self.feed(101, text="/list"))[0]):
            self.assertIn("Назначена мне", response.text)
            for excluded in ("Первая задача", "Выполнена мной", "Назначил другому"):
                self.assertNotIn(excluded, response.text)
        responses = await self.feed(101, callback="menu:all")
        self.assertIn("Первая задача", responses[0].text)

        responses = await self.feed(102, callback="menu:departments")
        self.assertIn("CX", responses[0].text)
        self.assertNotIn("Методология", responses[0].text)
        responses = await self.feed(103, callback="menu:departments")
        self.assertIn("CX", responses[0].text)
        self.assertIn("Методология", responses[0].text)
        db.update_department(cx, owner, owner, set())
        response, = await self.feed(102, callback="menu:departments")
        self.assertTrue(response.show_alert)

    async def test_organization_registration_and_routed_task_callback(self):
        set_admission(601, "active", admin=True)
        owner = db.get_or_create_user(601, "tester601")["id"]
        lead = db.get_or_create_user(602, "tester602")["id"]
        applicant = db.get_or_create_user(603, "tester603")["id"]
        set_admission(602, "active")
        personal = db.add_board(owner, "Источник")["id"]
        route = db.add_board(owner, "Доска ОПИ")["id"]
        department = save_structure(owner, "departments", None, {"name": "ОПИ", "lead_id": lead, "routing_board_id": route})
        response, = await self.feed(603, text="/start")
        self.assertEqual(response.reply_markup.inline_keyboard[0][0].callback_data, f"reg:organization:{department}")
        await self.feed(603, callback=f"reg:organization:{department}")
        response, = await self.feed(603, text="Синтетический Сотрудник")
        self.assertIn("Дождись подтверждения", response.text)
        update_employee(owner, applicant, status="active", role="employee", primary=department, additional=[])
        task = db.add_task(owner, personal, None, "Синтетическое поручение", target_department_id=department, assignee_id=applicant)
        other = db.add_task(owner, route, None, "Закрытое поручение")
        responses = await self.feed(603, callback=f"task:view:{task['id']}")
        self.assertIn("Синтетическое поручение", responses[0].text)
        denied, = await self.feed(603, callback=f"task:view:{other['id']}")
        self.assertTrue(denied.show_alert)
        self.assertIn("Доска недоступна", (await self.feed(603, text=f"/start web_board_{route}"))[0].text)
        set_admission(603, "disabled")
        denied, = await self.feed(603, callback=f"task:view:{task['id']}")
        self.assertIn("Доступ отключён", denied.text)

    async def test_navigation_edits_current_message_and_sends_for_older_buttons(self):
        telegram_id = 201
        user = db.get_or_create_user(telegram_id, "tester201")["id"]
        set_admission(telegram_id, "active")
        board = db.add_board(user, "CX")["id"]
        db.update_department(board, user, user, set())
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE users SET full_name = ?, department_id = ? WHERE id = ?", ("Иванов Иван", board, user))
        todo = db.get_columns(board)[0]
        task = db.add_task(user, board, todo["id"], "Задача", assignee_id=user)

        await self.feed(telegram_id, text="/start")
        menu_id = self.message_id
        card, _ = await self.feed(telegram_id, callback=f"task:view:{task['id']}", message_id=menu_id)
        self.assertIsInstance(card, EditMessageText)
        self.assertEqual(card.message_id, menu_id)
        self.assertEqual(card.reply_markup.inline_keyboard[-1][0].callback_data, "menu:main")

        menu, _ = await self.feed(telegram_id, callback="menu:main", message_id=menu_id)
        self.assertIsInstance(menu, EditMessageText)
        self.assertEqual(menu.message_id, menu_id)

        await self.feed(telegram_id, text="Обычное сообщение")
        menu, _ = await self.feed(telegram_id, callback="menu:main", message_id=menu_id)
        self.assertIsInstance(menu, SendMessage)
        new_menu_id = self.message_id

        profile, _ = await self.feed(telegram_id, callback="menu:profile", message_id=new_menu_id)
        self.assertIsInstance(profile, EditMessageText)
        self.assertEqual(profile.message_id, new_menu_id)

        self.message_id += 1
        notification_id = self.message_id
        self.assertTrue(db.is_latest_telegram_message(telegram_id, new_menu_id))
        card, _ = await self.feed(telegram_id, callback=f"task:view:{task['id']}", message_id=notification_id)
        self.assertIsInstance(card, SendMessage)
        profile, _ = await self.feed(telegram_id, callback="menu:profile", message_id=new_menu_id)
        self.assertIsInstance(profile, SendMessage)

        prompt, _ = await self.feed(telegram_id, callback="menu:add", message_id=self.message_id)
        self.assertIsInstance(prompt, EditMessageText)
        await self.feed(telegram_id, text="Новая задача")
        wizard_id = self.message_id
        deadline, _ = await self.feed(telegram_id, callback="prio:medium", message_id=wizard_id)
        self.assertIsInstance(deadline, EditMessageText)
        confirmation, _ = await self.feed(telegram_id, callback="dl:skip", message_id=wizard_id)
        self.assertIsInstance(confirmation, EditMessageText)
        self.assertIn("Новая задача", confirmation.text)

    async def test_task_buttons_follow_the_current_order_of_its_board(self):
        telegram_id = 301
        owner = db.get_or_create_user(300, "owner")["id"]
        employee = db.get_or_create_user(telegram_id, "tester301")["id"]
        set_admission(300, "active")
        profile_board = db.add_board(owner, "CX")["id"]
        task_board = db.add_board(owner, "Аналитики", columns=["Бэклог", "В работе", "На проверке", "Готово"])["id"]
        db.update_department(profile_board, owner, owner, set())
        db.register_user(employee, profile_board, "Иванов Иван")
        set_admission(telegram_id, "active")
        db.add_board_member(task_board, "tester301")
        backlog, working, review, done = [column["id"] for column in db.get_columns(task_board)]
        task_id = db.add_task(owner, task_board, working, "Анализ", assignee_id=employee)["id"]
        db.add_task(owner, task_board, review, "Отчёт", assignee_id=employee)
        db.add_task(owner, task_board, done, "Сводка", assignee_id=employee)
        profile_column = db.get_columns(profile_board)[0]["id"]
        for number in range(8):
            db.add_task(owner, profile_board, profile_column, f"Запрос {number}", assignee_id=employee)

        first_page, _ = await self.feed(telegram_id, callback="menu:all")
        self.assertIn("Страница 1 из 2", first_page.text)
        next_page = first_page.reply_markup.inline_keyboard[-2][0].callback_data
        second_page, _ = await self.feed(telegram_id, callback=next_page)
        self.assertIn("Страница 2 из 2", second_page.text)
        self.assertLess(second_page.text.index("На проверке"), second_page.text.index("Готово"))
        view_button = second_page.reply_markup.inline_keyboard[0][0].callback_data
        self.assertEqual(view_button, f"task:view:{task_id}:all:1")

        card, _ = await self.feed(telegram_id, callback=view_button)
        self.assertIn("Доска: <b>Аналитики</b>", card.text)
        buttons = card.reply_markup.inline_keyboard
        self.assertEqual([row[0].text for row in buttons], ["На проверке", "Комментарии", "Внести время", "◀️ Назад", "◀️ Главное меню"])
        self.assertEqual(buttons[-2][0].callback_data, "menu:all:1")
        review_button = buttons[0][0].callback_data

        foreign = db.get_columns(profile_board)[-1]["id"]
        for callback in (f"task:move:{task_id}:{foreign}", f"task:move:{task_id}:{done}", f"task:done:{task_id}"):
            card, _ = await self.feed(telegram_id, callback=callback)
            self.assertIn("📂 В работе", card.text)

        db.update_column(review, task_board, owner, name="Согласование")
        self.assertTrue(db.reorder_columns(task_board, owner, [backlog, working, review, done], [backlog, review, working, done]))
        refreshed, _ = await self.feed(telegram_id, callback="menu:all:1")
        self.assertLess(refreshed.text.index("Согласование"), refreshed.text.index("В работе"))
        self.assertNotIn("На проверке", refreshed.text)
        card, _ = await self.feed(telegram_id, callback=review_button)
        self.assertEqual(db.get_task(task_id, employee)["column_id"], working)
        self.assertEqual([row[0].text for row in card.reply_markup.inline_keyboard], ["Готово", "Комментарии", "Внести время", "◀️ Назад", "◀️ Главное меню"])

        mine, _ = await self.feed(telegram_id, callback="menu:list:1")
        self.assertLess(mine.text.index("Согласование"), mine.text.index("В работе"))
        self.assertNotIn("Сводка", mine.text)
        mine_button = mine.reply_markup.inline_keyboard[1][0].callback_data
        self.assertEqual(mine_button, f"task:view:{task_id}:list:1")
        card, _ = await self.feed(telegram_id, callback=mine_button)
        self.assertEqual([row[0].text for row in card.reply_markup.inline_keyboard], ["Готово", "Комментарии", "Внести время", "◀️ Назад", "◀️ Главное меню"])
        self.assertEqual(card.reply_markup.inline_keyboard[-2][0].callback_data, "menu:list:1")

        self.assertTrue(db.reorder_columns(task_board, owner, [backlog, review, working, done], [backlog, working, done, review]))
        card, _ = await self.feed(telegram_id, callback=view_button)
        done_button = card.reply_markup.inline_keyboard[0][0].callback_data
        card, answer = await self.feed(telegram_id, callback=done_button)
        self.assertIn("📂 Готово", card.text)
        self.assertIn("Задача перемещена", answer.text)
        next_button = card.reply_markup.inline_keyboard[0][0]
        self.assertEqual(next_button.text, "Согласование")
        card, _ = await self.feed(telegram_id, callback=next_button.callback_data)
        self.assertEqual(db.get_task(task_id, employee)["column_id"], review)
        version = db.get_task(task_id, employee)["version"]
        self.assertEqual([row[0].callback_data for row in card.reply_markup.inline_keyboard], [f"comments:l:{task_id:x}", f"effort:new:{task_id:x}:{version:x}", "menu:all:1", "menu:main"])


if __name__ == "__main__":
    main()
