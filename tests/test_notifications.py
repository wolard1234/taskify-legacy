import os
from contextlib import closing
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from werkzeug.datastructures import FileStorage

from bot.scheduler import deliver_notification, schedule_notifications
from database import db
from database.access import set_admission
from database.migrations import migrate
from services.attachments import add_attachments
from services.comments import write_comment
from services.notifications import WORK_TZ, preferences


class NotificationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(db, "DB_PATH", Path(self.enterContext(TemporaryDirectory())) / "notifications.db"))
        migrate()
        self.owner = db.get_or_create_user(99100, "owner")["id"]
        self.worker = db.get_or_create_user(99101, "worker")["id"]
        self.co = db.get_or_create_user(99102, "")["id"]
        with patch("database.access.enqueue"):
            for tg in range(99100, 99103):
                set_admission(tg, "active")
        self.board = db.add_board(self.owner, "Доступ")['id']
        for person in (self.worker, self.co):
            db.add_board_member(self.board, user_id=person, role="viewer")
            with closing(db.get_connection()) as conn, conn:
                preferences(conn, person, {"quiet_start": None, "quiet_end": None})
        self.bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=77)))

    def deliveries(self, kind="task.created"):
        with closing(db.get_connection()) as conn:
            return [dict(row) for row in conn.execute("""SELECT d.* FROM notification_deliveries d
                JOIN notification_jobs j ON j.id=d.job_id WHERE j.kind=? ORDER BY d.id""", (kind,))]

    async def test_retries_after_restart_and_rechecks_admission(self):
        task = db.add_task(self.owner, self.board, None, "<Тест>", assignee_id=self.worker, co_assignee_ids=[self.co])
        self.bot.send_message.side_effect = OSError("do not log")
        self.assertTrue(await deliver_notification(self.bot))
        first = self.deliveries()[0]
        self.assertEqual((first["status"], first["attempts"], first["last_error"]), ("pending", 1, "OSError"))
        self.assertEqual(self.bot.send_message.call_args.args[0], 99101)
        self.assertIn("&lt;Тест&gt;", self.bot.send_message.call_args.args[1])
        set_admission(99102, "disabled")
        self.assertTrue(await deliver_notification(self.bot))
        self.assertEqual(self.deliveries()[1]["status"], "suppressed")
        resumed = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=78)))
        with patch("bot.scheduler.time", return_value=first["next_attempt_at"]):
            self.assertTrue(await deliver_notification(resumed))
            self.assertFalse(await deliver_notification(resumed))
        self.assertEqual(resumed.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, f"task:view:{task['id']}")
        self.assertEqual((self.deliveries()[0]["status"], self.deliveries()[0]["telegram_message_id"]), ("sent", 78))

    async def test_ready_mentions_precede_older_assignments(self):
        task = db.add_task(self.owner, self.board, None, "Приоритет очереди", assignee_id=self.worker)
        write_comment(self.owner, task_id=task['id'], body="Проверка", mentions=[self.co])
        self.assertTrue(await deliver_notification(self.bot))
        self.assertEqual(self.bot.send_message.call_args.args[0], 99102)
        self.assertEqual(self.deliveries()[0]['status'], 'pending')
        self.assertTrue(await deliver_notification(self.bot))
        self.assertEqual(self.bot.send_message.call_args.args[0], 99101)

    async def test_lease_expiry_429_and_blocked_recipient(self):
        db.add_task(self.owner, self.board, None, "Поручение", assignee_id=self.worker)
        first = self.deliveries()[0]
        now = first["next_attempt_at"]
        method = SendMessage(chat_id=99101, text="synthetic")
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE notification_deliveries SET status='processing', lease_until=? WHERE id=?", (now + 5, first["id"]))
        with patch("bot.scheduler.time", return_value=now):
            self.assertFalse(await deliver_notification(self.bot))
        self.bot.send_message.side_effect = TelegramRetryAfter(method=method, message="retry", retry_after=60)
        with patch("bot.scheduler.time", return_value=now + 5):
            self.assertTrue(await deliver_notification(self.bot))
            self.assertFalse(await deliver_notification(self.bot))
        self.assertEqual(self.deliveries()[0]["next_attempt_at"], now + 65)
        self.bot.send_message.side_effect = TelegramForbiddenError(method=method, message="blocked")
        with patch("bot.scheduler.time", return_value=now + 65):
            self.assertTrue(await deliver_notification(self.bot))
            self.assertFalse(await deliver_notification(self.bot))
        self.assertEqual(self.deliveries()[0]["status"], "undeliverable")

    async def test_quiet_hours_and_changed_preferences(self):
        db.add_task(self.owner, self.board, None, "Поручение", assignee_id=self.worker)
        with closing(db.get_connection()) as conn, conn:
            preferences(conn, self.worker, {"timezone": "UTC", "quiet_start": "22:00", "quiet_end": "08:00"})
        now = self.deliveries()[0]["next_attempt_at"] + 86400
        silent = int(datetime.fromtimestamp(now, ZoneInfo("UTC")).replace(hour=23, minute=0).timestamp())
        with patch("bot.scheduler.time", return_value=silent):
            self.assertTrue(await deliver_notification(self.bot))
        self.bot.send_message.assert_not_called()
        updated = self.deliveries()[0]
        self.assertEqual((updated["attempts"], datetime.fromtimestamp(updated["next_attempt_at"], ZoneInfo("UTC")).hour), (0, 8))
        with closing(db.get_connection()) as conn, conn:
            preferences(conn, self.worker, {"enabled": {"assignment": False}})
        with patch("bot.scheduler.time", return_value=updated["next_attempt_at"]):
            self.assertTrue(await deliver_notification(self.bot))
        self.assertEqual(self.deliveries()[0]["status"], "suppressed")

    def test_scheduled_deadline_and_digest_keys(self):
        now = datetime(2031, 3, 4, 10, tzinfo=ZoneInfo(WORK_TZ))
        task = db.add_task(self.owner, self.board, None, "Поручение", assignee_id=self.worker, co_assignee_ids=[self.co], deadline="2031-03-05 08:00")
        schedule_notifications(int(now.timestamp()))
        schedule_notifications(int(now.timestamp()))
        self.assertEqual(len(self.deliveries("reminder")), 2)
        self.assertEqual(len(self.deliveries("digest")), 2)
        db.update_task(task["id"], self.owner, {"deadline": "2031-03-05 09:00"}, version=1)
        schedule_notifications(int(now.timestamp()))
        self.assertEqual(len(self.deliveries("reminder")), 4)

    async def test_deadline_reuse_suppresses_old_jobs_and_keeps_original_setter(self):
        editor = db.get_or_create_user(99103, "editor")["id"]
        with patch("database.access.enqueue"):
            set_admission(99103, "active")
        db.add_board_member(self.board, user_id=editor, role="editor")
        with closing(db.get_connection()) as conn, conn:
            preferences(conn, self.owner, {"quiet_start": None, "quiet_end": None})
        local = datetime(2031, 3, 4, 12, tzinfo=ZoneInfo(WORK_TZ))
        task = db.add_task(self.owner, self.board, None, "Сверка ОПИ", assignee_id=self.worker, co_assignee_ids=[self.co], deadline="2031-03-04")
        task_id = task["id"]
        db.update_task(task_id, editor, {"assignee_id": self.co, "co_assignee_ids": [self.worker]}, version=1)
        schedule_notifications(int(local.timestamp()))
        db.update_task(task_id, editor, {"deadline": "2031-03-05 07:00"}, version=2)
        schedule_notifications(int(local.timestamp()))
        db.update_task(task_id, editor, {"deadline": "2031-03-04"}, version=3)
        schedule_notifications(int(local.timestamp()))
        with patch("bot.scheduler.time", return_value=int(local.timestamp())), patch("bot.scheduler.work_now", return_value=local):
            while await deliver_notification(self.bot):
                pass
        self.assertEqual([row["status"] for row in self.deliveries("reminder")], ["suppressed"] * 4 + ["sent"] * 2)
        reminders = [call for call in self.bot.send_message.call_args_list if "До срока менее суток" in call.args[1]]
        self.assertEqual({call.args[0] for call in reminders}, {99101, 99102})
        self.assertTrue(all("2031-03-04 23:59" in call.args[1] for call in reminders))
        if os.getenv("STAGE3_MOCK_OUTPUT") == "1":
            print(reminders[0].args[1])
        self.assertEqual({row["recipient_id"] for row in self.deliveries("task.updated") if "due_changed" in row["reasons"]},
                         {self.owner, self.worker, self.co})
        next_day = local.replace(day=5, hour=0)
        schedule_notifications(int(next_day.timestamp()))
        schedule_notifications(int(next_day.timestamp()))
        self.assertEqual({row["recipient_id"] for row in self.deliveries("overdue")}, {self.owner, self.worker, self.co})
        self.assertEqual(len(self.deliveries("overdue")), 3)

    async def test_attachment_comment_and_two_mentions_share_one_delivery_per_person(self):
        task = db.add_task(self.owner, self.board, None, "Обсуждение", assignee_id=self.worker, co_assignee_ids=[self.co])
        for _ in range(2):
            self.assertTrue(await deliver_notification(self.bot))
        self.bot.send_message.reset_mock()
        with patch.dict(os.environ, ATTACHMENT_LINK_HOSTS="docs.example.test"):
            ids = add_attachments(task["id"], self.owner, links=["https://docs.example.test/file"], draft=True, request_key="synthetic-link")
        comment = write_comment(self.owner, task_id=task["id"], body="Секретный текст", mentions=[self.worker, self.co], attachment_ids=ids)
        self.assertEqual(len(self.deliveries("comment.created")), 2)
        with patch("bot.scheduler.web_origin", return_value="https://web.example.test"):
            for _ in range(2):
                self.assertTrue(await deliver_notification(self.bot))
        self.assertFalse(await deliver_notification(self.bot))

        self.assertEqual({call.args[0] for call in self.bot.send_message.call_args_list}, {99101, 99102})
        for call in self.bot.send_message.call_args_list:
            self.assertIn("Вас упомянули", call.args[1])
            self.assertIn("Готовых вложений: 1", call.args[1])
            self.assertNotIn("Секретный текст", call.args[1])
            self.assertNotIn("docs.example.test", call.args[1])
            actions = next(row for row in call.kwargs["reply_markup"].inline_keyboard if row[0].text == "Ответить")
            self.assertEqual(actions[1].url, f"https://web.example.test/tasks/{task['id']}?section=comments")
        write_comment(self.owner, comment_id=comment["id"], body="Правка", mentions=[self.worker, self.co], version=1)
        self.assertFalse(await deliver_notification(self.bot))

    async def test_subtask_assignment_uses_subtask_label(self):
        parent = db.add_task(self.owner, self.board, None, "Родитель")
        child = db.add_task(self.owner, self.board, None, "Проверить поля", assignee_id=self.worker,
                            parent_task_id=parent["id"], parent_version=1)
        self.assertTrue(await deliver_notification(self.bot))
        self.assertFalse(await deliver_notification(self.bot))
        self.assertIn(f"Вам назначили подзадачу</b>\nCKKO-{child['id']} Проверить поля", self.bot.send_message.call_args.args[1])

    async def test_quarantined_file_does_not_delay_direct_mention_without_attachment_subscription(self):
        task = db.add_task(self.owner, self.board, None, "Обсуждение", assignee_id=self.worker)
        self.assertTrue(await deliver_notification(self.bot))
        self.bot.send_message.reset_mock()
        root = Path(self.enterContext(TemporaryDirectory()))
        with closing(FileStorage(stream=BytesIO(b"sample"), filename="sample.txt", content_type="text/plain")) as file:
            ids = add_attachments(task["id"], self.owner, files=[file], draft=True, request_key="pending", root=root)
        write_comment(self.owner, task_id=task["id"], body="Сверка", mentions=[self.co], attachment_ids=ids)
        now = self.deliveries("comment.created")[0]["next_attempt_at"]
        with patch("bot.scheduler.time", return_value=now):
            self.assertTrue(await deliver_notification(self.bot))
            self.assertFalse(await deliver_notification(self.bot))
        self.assertEqual(self.bot.send_message.call_args.args[0], 99102)
        self.assertIn("Вас упомянули", self.bot.send_message.call_args.args[1])
        with patch("bot.scheduler.time", return_value=now + 90):
            self.assertTrue(await deliver_notification(self.bot))
        self.assertEqual(self.bot.send_message.call_args.args[0], 99101)
        self.assertNotIn("Готовых вложений", self.bot.send_message.call_args.args[1])
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE attachments SET status='ready' WHERE id=?", ids)
        self.assertFalse(await deliver_notification(self.bot))
