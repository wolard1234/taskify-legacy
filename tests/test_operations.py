import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from database import backup, db
from database.access import issue_challenge, redeem_challenge, resolve_session, set_admission
from database import migrations
from database.migrations import LATEST_VERSION, migrate, require_schema
from web.app import app


class OperationsTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "synthetic.sqlite"
        self.enterContext(patch.object(db, "DB_PATH", self.db))
        self.client = app.test_client()

    def test_upgrade_preserves_records_and_only_unambiguous_tags(self):
        for junction_exists in (False, True):
            with self.subTest(junction_exists=junction_exists), patch.object(db, "DB_PATH", self.root / f"legacy-{junction_exists}.db"):
                with closing(db.get_connection(mode="rwc")) as conn:
                    conn.executescript(Path(migrations.__file__).with_name("001.sql").read_text())
                    if not junction_exists:
                        conn.execute("DROP TABLE task_tags")
                    with conn:
                        conn.executescript("""
                            INSERT INTO users (id, telegram_id, full_name) VALUES (11, 201, 'Synthetic Owner'), (12, 202, 'Synthetic Worker');
                            INSERT INTO boards (id, user_id, department_lead_id, share_token) VALUES (31, 11, 11, 'obsolete');
                            INSERT INTO board_members (board_id, user_id, department_staff) VALUES (31, 12, 1);
                            INSERT INTO columns (id, board_id, key, name) VALUES (41, 31, 'todo', 'Synthetic Pending');
                            INSERT INTO tags (id, user_id, name) VALUES (51, 11, 'Synthetic Tag');
                            INSERT INTO column_templates (id, user_id, name, columns_json) VALUES (61, 11, 'Synthetic Template', '[]');
                            INSERT INTO tasks (id, user_id, assignee_id, assigned_by_id, board_id, column_id, tag_id, title, created_at)
                            VALUES (71, 11, 12, 11, 31, 41, 51, 'Synthetic Task', '2020-01-02 03:04:05');
                        """)
                before = Path(db.DB_PATH).read_bytes()
                self.assertEqual(migrate(dry_run=True)["legacy_tags_to_review"], int(junction_exists))
                self.assertEqual(Path(db.DB_PATH).read_bytes(), before)
                self.assertEqual(migrate()["version"], LATEST_VERSION)
                require_schema()
                with closing(db.get_connection()) as conn:
                    dump = list(conn.iterdump())
                    self.assertEqual(tuple(conn.execute("SELECT id, user_id, assignee_id, assigned_by_id, board_id, column_id, tag_id, created_at FROM tasks_with_assignees").fetchone()),
                                     (71, 11, 12, 11, 31, 41, 51, "2020-01-02 03:04:05"))
                    self.assertEqual(tuple(conn.execute("SELECT task_id, user_id, role, assigned_by_id, assigned_at FROM task_assignees").fetchone()),
                                     (71, 12, "primary", 11, None))
                    self.assertEqual([tuple(row) for row in conn.execute("SELECT * FROM task_tags")], [] if junction_exists else [(71, 51)])
                    self.assertEqual(conn.execute("SELECT admission_status FROM users WHERE id = 12").fetchone()[0], "pending")
                    self.assertEqual(conn.execute("SELECT department_staff FROM board_members").fetchone()[0], 1)
                    self.assertEqual(conn.execute("SELECT id FROM column_templates").fetchone()[0], 61)
                    self.assertIsNone(conn.execute("SELECT share_token FROM boards").fetchone()[0])
                    self.assertEqual(tuple(conn.execute("SELECT task_id, actor_id, source, event_type, payload_json, task_version FROM task_events").fetchone()),
                                     (71, None, "system", "task.imported", '{"changes":{}}', 1))
                    self.assertEqual(tuple(conn.execute("SELECT updated_at, completed_at FROM tasks").fetchone()), (None, None))
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0], 0)
                migrate()
                with closing(db.get_connection()) as conn:
                    self.assertEqual(list(conn.iterdump()), dump)

    def test_stage_zero_upgrade_preserves_completed_task_without_inventing_dates(self):
        with closing(db.get_connection(mode="rwc")) as conn:
            for version in ("001", "002"):
                conn.executescript(Path(migrations.__file__).with_name(version + ".sql").read_text())
            conn.executescript("""
                CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now')));
                INSERT INTO schema_migrations (version) VALUES (1), (2);
                PRAGMA user_version = 2;
                INSERT INTO users (id, telegram_id, admission_status) VALUES (1, 301, 'active'), (2, 302, 'active');
                INSERT INTO boards (id, user_id) VALUES (31, 1);
                INSERT INTO columns (id, board_id, key, name) VALUES (41, 31, 'done', 'Утверждено');
                INSERT INTO tasks (id, user_id, board_id, column_id, assignee_id, assigned_by_id, title)
                VALUES (71, 1, 31, 41, 2, 1, 'Дореформенная задача');
            """)
        before = self.db.read_bytes()
        self.assertEqual(migrate(dry_run=True)["version"], LATEST_VERSION)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(migrate()["version"], LATEST_VERSION)
        task = db.get_task(71, 2)
        self.assertEqual((task["user_id"], task["assignee_id"], task["column_id"], task["is_done"], task["completed_at"]), (1, 2, 41, 1, None))
        self.assertEqual(db.task_events(71, 2, None, 1)["events"][0]["event_type"], "task.imported")

    def test_readiness_never_creates_and_migration_failure_rolls_back(self):
        self.assertEqual(self.client.get("/health/ready").status_code, 503)
        self.assertFalse(self.db.exists())
        with closing(db.get_connection(mode="rwc")) as conn:
            conn.execute("CREATE TABLE sessions (incompatible INTEGER)")
        with self.assertRaises(sqlite3.OperationalError):
            migrate()
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual([row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")], ["sessions"])
            conn.execute("DROP TABLE sessions")
        migrate()
        self.assertEqual(self.client.get("/health/ready").status_code, 200)
        with closing(db.get_connection()) as conn:
            conn.execute(f"PRAGMA user_version = {LATEST_VERSION + 1}")
        self.assertEqual(self.client.get("/health/ready").status_code, 503)
        with self.assertRaisesRegex(RuntimeError, "newer"):
            migrate()

    def test_backup_restore_keeps_data_and_revokes_credentials(self):
        attachments = self.root / "attachments"
        attachments.mkdir(mode=0o700)
        (attachments / "synthetic.txt").write_bytes(b"synthetic attachment")
        migrate()
        user = db.get_or_create_user(301, "owner")["id"]
        set_admission(301, "active")
        board = db.add_board(user, "Synthetic board")["id"]
        task = db.add_task(user, board, None, "Synthetic recovery task", assignee_id=user)["id"]
        auth, _ = redeem_challenge(issue_challenge(user), "synthetic-peer")
        still_pending = issue_challenge(user)
        bundle = self.root / "backup"
        target = self.root / "restore"
        with patch.object(backup, "DB_PATH", self.db):
            backup.backup(bundle, attachments)
        backup.restore(bundle, target)
        self.assertEqual((target / "attachments" / "synthetic.txt").read_bytes(), b"synthetic attachment")
        self.assertIsNotNone(resolve_session(auth))
        with patch.object(db, "DB_PATH", target / "taskify.db"):
            self.assertEqual(self.client.get("/health/ready").status_code, 200)
            self.assertEqual(db.get_task(task, user)["title"], "Synthetic recovery task")
            self.assertIsNone(resolve_session(auth))
            self.assertIsNone(redeem_challenge(still_pending, "synthetic-peer"))
            self.assertIsNotNone(issue_challenge(user))
        with self.assertRaises(FileExistsError):
            backup.restore(bundle, target)
        (bundle / "attachments" / "synthetic.txt").write_bytes(b"corrupted")
        with self.assertRaisesRegex(ValueError, "verification failed"):
            backup.restore(bundle, self.root / "tampered")

    def test_entrypoints_fail_closed_and_heartbeat_expires(self):
        heartbeat = self.root / "heartbeat"
        env = {**os.environ, "TASKIFY_DB_PATH": str(self.db), "FLASK_SECRET": "synthetic-tests-only-" * 2,
               "WEB_URL": "http://localhost:5000", "BOT_HEARTBEAT_PATH": str(heartbeat), "BOT_TOKEN": "12345:test"}
        root = Path(__file__).resolve().parents[1]
        for script in ("run_web.py", "run_bot.py"):
            result = subprocess.run([sys.executable, script], cwd=root, env=env, capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.db.exists())
        migrate()
        command = [sys.executable, "manage.py", "bot-health"]
        self.assertEqual(subprocess.run(command, cwd=root, env=env, capture_output=True, timeout=10).returncode, 1)
        heartbeat.touch()
        self.assertEqual(subprocess.run(command, cwd=root, env=env, capture_output=True, timeout=10).returncode, 0)
        os.utime(heartbeat, (1, 1))
        self.assertEqual(subprocess.run(command, cwd=root, env=env, capture_output=True, timeout=10).returncode, 1)
