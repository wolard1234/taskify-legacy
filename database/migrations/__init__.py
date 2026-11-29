import sqlite3
from contextlib import closing
from pathlib import Path

from database.db import get_connection

LATEST_VERSION = 10
LEGACY_COLUMNS = {
    "users": {"full_name": "TEXT NOT NULL DEFAULT ''", "department_id": "INTEGER REFERENCES boards(id) ON DELETE SET NULL"},
    "boards": {"share_token": "TEXT DEFAULT NULL", "department_lead_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL"},
    "tasks": {
        "board_id": "INTEGER REFERENCES boards(id) ON DELETE CASCADE",
        "column_id": "INTEGER REFERENCES columns(id) ON DELETE SET NULL",
        "tag_id": "INTEGER REFERENCES tags(id) ON DELETE SET NULL",
        "assignee_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
        "assigned_by_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
    },
    "board_members": {"department_staff": "INTEGER NOT NULL DEFAULT 0"},
}


def migrate(*, dry_run=False):
    with closing(get_connection(mode="ro" if dry_run else "rwc")) as source:
        if source.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            raise RuntimeError("WAL is not enabled. Verify and convert the database offline before migration.")
        if dry_run:
            with closing(sqlite3.connect(":memory:")) as copy:
                copy.row_factory = sqlite3.Row
                copy.execute("PRAGMA foreign_keys = ON")
                source.backup(copy)
                return _apply(copy)
        return _apply(source)


def require_schema():
    with closing(get_connection()) as conn:
        if conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            raise RuntimeError("WAL is not enabled")
        if conn.execute("PRAGMA user_version").fetchone()[0] != LATEST_VERSION:
            raise RuntimeError("Incompatible database schema. Run python manage.py migrate before startup.")
        if not conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (LATEST_VERSION,)).fetchone():
            raise RuntimeError("Missing schema migration record")


def _apply(conn):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > LATEST_VERSION:
            raise RuntimeError("Database schema is newer than this application")
        conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now')))""")
        versions = [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
        if versions != list(range(1, version + 1)):
            raise RuntimeError("Inconsistent schema migration journal")
        for step in range(version + 1, LATEST_VERSION + 1):
            if step == 1:
                had_tag_links = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_tags'").fetchone() is not None
            sql = Path(__file__).with_name(f"{step:03}.sql").read_text(encoding="utf-8")
            # executescript implicitly commits an open transaction.
            statement = ""
            for line in sql.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    conn.execute(statement)
                    statement = ""
            if statement.strip():
                raise RuntimeError(f"Incomplete SQL migration {step}")
            if step == 1:
                for table, columns in LEGACY_COLUMNS.items():
                    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                    for name, definition in columns.items():
                        if name not in existing:
                            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                if not had_tag_links:
                    conn.execute("""INSERT INTO task_tags (task_id, tag_id)
                        SELECT t.id, t.tag_id FROM tasks t JOIN tags g ON g.id = t.tag_id""")
            conn.execute("INSERT INTO schema_migrations (version) VALUES (?)", (step,))
            conn.execute(f"PRAGMA user_version = {step}")
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Database has inconsistent foreign keys; migration not committed")
        return {
            "version": LATEST_VERSION,
            "legacy_tags_to_review": conn.execute("""SELECT COUNT(*) FROM tasks t WHERE t.tag_id IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM task_tags tt WHERE tt.task_id=t.id AND tt.tag_id=t.tag_id)""").fetchone()[0],
            "tasks_without_board_or_column": conn.execute("SELECT COUNT(*) FROM tasks WHERE board_id IS NULL OR column_id IS NULL").fetchone()[0],
            "unmapped_legacy_departments": conn.execute("""SELECT COUNT(*) FROM boards b
                WHERE (b.department_lead_id IS NOT NULL OR EXISTS (SELECT 1 FROM users WHERE department_id = b.id)
                    OR EXISTS (SELECT 1 FROM board_members WHERE board_id = b.id AND department_staff = 1))
                AND NOT EXISTS (SELECT 1 FROM departments WHERE routing_board_id = b.id)""").fetchone()[0],
            "legacy_department_leads_without_board_access": conn.execute("""SELECT COUNT(*) FROM boards b
                WHERE b.department_lead_id IS NOT NULL AND b.department_lead_id != b.user_id
                AND NOT EXISTS (SELECT 1 FROM board_members WHERE board_id = b.id AND user_id = b.department_lead_id)""").fetchone()[0],
            "legacy_department_duplicate_names": conn.execute("""SELECT COUNT(*) FROM (SELECT name FROM boards
                WHERE department_lead_id IS NOT NULL GROUP BY name COLLATE NOCASE HAVING COUNT(*) > 1)""").fetchone()[0],
        }
