import sqlite3
import uuid
import os
import json
import re
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, digest
from pathlib import Path

from services.events import record_audit, record_task_event
from services.deadlines import deadline_status, work_now
from services.effort import EFFORT_FIELDS, WORK_KINDS, estimate_plan, reassign_plan, save_estimates
from services.permissions import BOARD_EDIT, BOARD_READ, COMMENT_COUNT, TASK_ASSIGNED, TASK_ASSIGNED_BY, TASK_COLLAB, TASK_READ, TASK_TRANSITION, UNREAD_COMMENTS, organization_role
from services.notifications import TASK_FROM, TASK_SCOPE, enqueue

DB_PATH = os.getenv("TASKIFY_DB_PATH") or os.path.join(os.path.dirname(__file__), "taskify.db")

DEFAULT_COLUMNS = [
    {"key": "todo", "name_ru": "К выполнению", "name_en": "To Do"},
    {"key": "in_progress", "name_ru": "В процессе", "name_en": "In Progress"},
    {"key": "done", "name_ru": "Готово", "name_en": "Done"},
]
AGILE_COLUMNS = [
    {"key": "todo", "name_ru": "Бэклог", "name_en": "Backlog"},
    {"key": "in_progress", "name_ru": "В работе", "name_en": "In Progress"},
    {"key": "review", "name_ru": "На проверке", "name_en": "In Review"},
    DEFAULT_COLUMNS[-1],
]
STATUS_KEYS = {
    col[f"name_{lang}"].casefold(): col["key"]
    for col in DEFAULT_COLUMNS + AGILE_COLUMNS for lang in ("ru", "en")
}


def get_connection(*, mode="rw"):
    conn = sqlite3.connect(f"{Path(DB_PATH).absolute().as_uri()}?mode={mode}", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def record_telegram_message(chat_id: int, message_id: int):
    with closing(get_connection()) as conn, conn:
        conn.execute(
            """INSERT INTO telegram_chats (chat_id, last_message_id) VALUES (?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET last_message_id = excluded.last_message_id
               WHERE excluded.last_message_id > telegram_chats.last_message_id""",
            (chat_id, message_id),
        )


def is_latest_telegram_message(chat_id: int, message_id: int) -> bool:
    with closing(get_connection()) as conn:
        return conn.execute(
            "SELECT 1 FROM telegram_chats WHERE chat_id = ? AND last_message_id = ?",
            (chat_id, message_id),
        ).fetchone() is not None


# ── Users ─────────────────────────────────────────────────────────────────────

def get_or_create_user(telegram_id: int, username: str = "") -> dict:
    with closing(get_connection()) as conn, conn:
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO users (telegram_id, username) VALUES (?, ?) ON CONFLICT(telegram_id) DO NOTHING",
                         (telegram_id, username))
        elif username != row["username"]:
            conn.execute("UPDATE users SET username = ? WHERE telegram_id = ?", (username, telegram_id))
        else:
            return dict(row)
        return dict(conn.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone())


def get_user_by_id(user_id: int) -> dict | None:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT * FROM users WHERE id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def register_user(user_id: int, department_id: int, full_name: str, *, legacy=True) -> bool:
    with closing(get_connection()) as conn, conn:
        field, source = ("department_id", "boards WHERE id = ? AND department_lead_id IS NOT NULL AND NOT EXISTS "
                         "(SELECT 1 FROM departments WHERE routing_board_id = boards.id)") if legacy else (
                             "requested_department_id", "departments WHERE id = ? AND org_id = 1")
        return conn.execute(f"""UPDATE users SET {field} = ?, full_name = ?
            WHERE id = ? AND admission_status = 'pending'
                AND (full_name = '' OR (department_id IS NULL AND requested_department_id IS NULL))
                AND EXISTS (SELECT 1 FROM {source})""", (department_id, full_name, user_id, department_id)).rowcount == 1


# ── Boards ────────────────────────────────────────────────────────────────────

def get_boards(user_id: int, *, archived=False) -> list[dict]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM boards WHERE user_id = ? AND (archived_at IS NOT NULL)=? ORDER BY position ASC, id ASC",
        (user_id, archived),
    )
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_board(board_id: int, user_id: int) -> dict | None:
    with closing(get_connection()) as conn:
        row = conn.execute(f"""SELECT scoped_board.* FROM boards scoped_board JOIN users actor ON actor.id = ?
            WHERE scoped_board.id = ? AND actor.admission_status = 'active' AND {BOARD_READ}""", (user_id, board_id)).fetchone()
        return dict(row) if row else None


def add_board(user_id: int, name: str, color: str = "#5b6af0", *, columns: list[str] | None = None) -> dict:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        pos = conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM boards WHERE user_id = ?", (user_id,)).fetchone()[0]
        board_id = conn.execute(
            "INSERT INTO boards (user_id, name, color, position) VALUES (?, ?, ?, ?)",
            (user_id, name, color, pos),
        ).lastrowid
        _apply_column_names(conn, board_id, columns if columns is not None else [col["name_ru"] for col in DEFAULT_COLUMNS])
        return dict(conn.execute("SELECT * FROM boards WHERE id = ?", (board_id,)).fetchone())


def update_board(board_id: int, user_id: int, **fields) -> bool:
    allowed = {"name", "color", "position"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return False
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [board_id, user_id]
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(f"UPDATE boards SET {set_clause} WHERE id = ? AND user_id = ? AND archived_at IS NULL", values)
    changed = cur.rowcount > 0
    conn.commit()
    conn.close()
    return changed


def archive_board(board_id: int, user_id: int, *, restore=False) -> bool:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("""SELECT 1 FROM boards b JOIN users u ON u.id = b.user_id
            WHERE b.id = ? AND b.user_id = ? AND u.admission_status = 'active' AND (b.archived_at IS NOT NULL)=?""",
                (board_id, user_id, restore)).fetchone():
            return False
        if not restore and conn.execute("""SELECT 1 WHERE EXISTS (SELECT 1 FROM tasks WHERE board_id = ? OR origin_board_id = ?)
            OR EXISTS (SELECT 1 FROM departments WHERE routing_board_id = ?)
            OR EXISTS (SELECT 1 FROM users WHERE department_id = ?)
            OR EXISTS (SELECT 1 FROM boards WHERE id = ? AND department_lead_id IS NOT NULL)
            OR EXISTS (SELECT 1 FROM board_members WHERE board_id = ? AND department_staff = 1)
             OR (SELECT COUNT(*) FROM boards WHERE user_id = ? AND archived_at IS NULL) <= 1""", (board_id,) * 6 + (user_id,)).fetchone():
            raise TaskConflict("Нельзя архивировать доску с задачами, маршрутом или последнюю активную доску.")
        conn.execute("UPDATE boards SET archived_at=CASE WHEN NOT ? THEN datetime('now') END,archived_by_id=? WHERE id=?",
                     (restore, None if restore else user_id, board_id))
        record_audit(conn, user_id, "board.restored" if restore else "board.archived", "board", board_id,
                     old={"archived": restore}, new={"archived": not restore})
        return True


def get_or_create_default_board(user_id: int) -> dict:
    boards = get_boards(user_id)
    if boards:
        return boards[0]
    return add_board(user_id, "Мои задачи")


# ── Board Members ─────────────────────────────────────────────────────────────

def get_board_members(board_id: int) -> list[dict]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """SELECT bm.*, u.username
           FROM board_members bm
           JOIN users u ON bm.user_id = u.id
           WHERE bm.board_id = ?
           ORDER BY bm.added_at ASC""",
        (board_id,),
    )
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def add_board_member(board_id: int, username: str = "", *, user_id=None, role="editor", actor_id=None) -> dict | None:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        board = conn.execute("SELECT user_id FROM boards WHERE id = ?", (board_id,)).fetchone()
        if board is None or (actor_id is not None and (board["user_id"] != actor_id or not _board_has_editor(conn, board_id, actor_id))):
            return None
        key, value = ("id", user_id) if user_id is not None else ("username", username.lstrip("@").strip())
        rows = conn.execute(f"SELECT id, username, telegram_id FROM users WHERE {key} = ? COLLATE NOCASE AND admission_status = 'active' LIMIT 2", (value,)).fetchall()
        if len(rows) != 1 or rows[0]["id"] == board["user_id"]:
            return None
        target = rows[0]
        member = conn.execute("""INSERT INTO board_members (board_id, user_id, role) VALUES (?, ?, ?)
            ON CONFLICT (board_id, user_id) DO NOTHING RETURNING *""", (board_id, target["id"], role)).fetchone()
        if member is None:
            return None
        audit_id = record_audit(conn, actor_id, "board.membership", "board", board_id,
                      new={"user_id": target["id"], "role": role}, source="system" if actor_id is None else "web")
        if actor_id is not None:
            enqueue(conn, "invited", {"board_id": board_id}, {target["id"]: {"invited"}}, key=f"audit:{audit_id}")
        return {**member, "username": target["username"], "telegram_id": target["telegram_id"]}


def remove_board_member(board_id: int, member_user_id: int, actor_id: int) -> bool:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        removed = conn.execute("""DELETE FROM board_members WHERE board_id = ? AND user_id = ? AND EXISTS (
            SELECT 1 FROM boards b JOIN users u ON u.id = b.user_id
            WHERE b.id = board_members.board_id AND u.id = ? AND u.admission_status = 'active') RETURNING role, department_staff""",
            (board_id, member_user_id, actor_id)).fetchone()
        if removed is None:
            return False
        lead_removed = conn.execute("UPDATE boards SET department_lead_id = NULL WHERE id = ? AND department_lead_id = ?",
                                    (board_id, member_user_id)).rowcount == 1
        record_audit(conn, actor_id, "board.membership", "board", board_id,
                     old={"user_id": member_user_id, **removed, "department_lead": lead_removed})
        return True


def get_boards_shared_with_user(user_id: int) -> list[dict]:
    """Get boards where user is a member (not owner)."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        f"""SELECT scoped_board.*, u.username AS owner_name,
            CASE WHEN {BOARD_EDIT} THEN 'editor' ELSE 'viewer' END AS role FROM boards scoped_board
            JOIN users u ON u.id = scoped_board.user_id JOIN users actor ON actor.id = ?
            WHERE actor.admission_status = 'active' AND scoped_board.user_id != actor.id AND {BOARD_READ}
            ORDER BY scoped_board.name, scoped_board.id""",
        (user_id,),
    )
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def user_can_edit_board(board_id: int, user_id: int) -> bool:
    with closing(get_connection()) as conn:
        return _board_has_editor(conn, board_id, user_id)


def _board_has_editor(conn, board_id, user_id):
    return conn.execute(
        f"""SELECT 1 FROM boards scoped_board JOIN users actor ON actor.id = ?
            WHERE scoped_board.id = ? AND actor.admission_status = 'active' AND {BOARD_EDIT}""",
        (user_id, board_id),
    ).fetchone() is not None


BOARD_RECIPIENTS = """
    SELECT id AS board_id, user_id, 0 AS manual_staff, 0 AS registered_staff FROM boards
    UNION ALL SELECT board_id, user_id, department_staff, 0 FROM board_members
    UNION ALL SELECT u.department_id, u.id, 0, 1 FROM users u WHERE u.department_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM departments d WHERE d.routing_board_id = u.department_id)
    UNION ALL SELECT b.id, dm.user_id, 0, 1 FROM department_members dm
        JOIN departments d ON d.id = dm.department_id JOIN boards b ON (b.department_id = d.id OR b.id = d.routing_board_id)
    UNION ALL SELECT routing_board_id, lead_id, 1, 0 FROM departments WHERE routing_board_id IS NOT NULL AND lead_id IS NOT NULL
    UNION ALL SELECT b.id, pm.user_id, 0, 0 FROM boards b JOIN projects p ON p.id = b.project_id
        JOIN project_members pm ON pm.project_id = p.id WHERE b.visibility = 'project' AND p.archived_at IS NULL
    UNION ALL SELECT b.id, p.owner_id, 0, 0 FROM boards b JOIN projects p ON p.id = b.project_id
        WHERE b.visibility = 'project' AND p.archived_at IS NULL
"""


def _assignee_label(row):
    return f"@{row['username']}" if row["username"] else row["full_name"] or f"#{row['user_id']}"


def get_board_assignees(board_id: int) -> dict[int, str]:
    with closing(get_connection()) as conn:
        return _board_assignees(conn, board_id)


def _board_assignees(conn, board_id):
    return {row["user_id"]: _assignee_label(row) for row in conn.execute(
        f"""SELECT DISTINCT r.user_id, u.username, u.full_name FROM ({BOARD_RECIPIENTS}) r JOIN users u ON u.id=r.user_id
            WHERE r.board_id=? AND u.admission_status='active'""", (board_id,))}


def get_departments(owner_id: int, viewer_id: int) -> dict:
    with closing(get_connection()) as conn:
        return _departments(conn, owner_id, viewer_id)


def get_registration_departments() -> list[dict]:
    with closing(get_connection()) as conn:
        return [dict(row) for row in conn.execute(
            """SELECT id, name, lead_id AS department_lead_id, 0 AS legacy FROM departments WHERE org_id = 1
               UNION ALL SELECT id, name, department_lead_id, 1 FROM boards b WHERE department_lead_id IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM departments WHERE routing_board_id = b.id)
               ORDER BY name COLLATE NOCASE, id"""
        )]


def _departments(conn, owner_id, viewer_id):
    departments = {}
    team_member = viewer_id == owner_id
    for row in conn.execute(
        f"""SELECT b.id AS board_id, b.name, b.department_lead_id AS lead_id,
                   r.user_id, u.username, u.full_name,
                   (r.user_id = b.department_lead_id OR r.manual_staff) AS configured_staff
            FROM boards b JOIN ({BOARD_RECIPIENTS}) r ON r.board_id = b.id
            JOIN users u ON u.id = r.user_id
             WHERE b.user_id = ? AND b.department_lead_id IS NOT NULL AND u.admission_status = 'active'
               AND NOT EXISTS (SELECT 1 FROM departments WHERE routing_board_id = b.id)
              AND (r.user_id = b.department_lead_id OR r.manual_staff OR r.registered_staff)
            ORDER BY b.position, b.id, u.username, u.id""", (owner_id,),
    ):
        department = departments.setdefault(row["board_id"], {"name": row["name"], "lead_id": row["lead_id"], "staff": {}})
        department["staff"][row["user_id"]] = _assignee_label(row)
        team_member = team_member or (row["user_id"] == viewer_id and row["configured_staff"])
    if not team_member:
        departments.clear()
    if organization_role(conn, viewer_id) in ("admin", "director") or conn.execute("""SELECT 1 FROM users u
        WHERE u.id = ? AND u.admission_status = 'active' AND (EXISTS (SELECT 1 FROM department_members WHERE user_id = u.id)
        OR EXISTS (SELECT 1 FROM departments WHERE lead_id = u.id))""", (viewer_id,)).fetchone():
        for row in conn.execute("""SELECT d.id, d.routing_board_id, d.name, d.lead_id, u.id AS user_id, u.username, u.full_name
            FROM departments d JOIN users u ON u.admission_status = 'active' AND (u.id = d.lead_id OR EXISTS (
                SELECT 1 FROM department_members dm WHERE dm.department_id = d.id AND dm.user_id = u.id))
            WHERE d.org_id = 1 AND d.routing_board_id IS NOT NULL ORDER BY d.name, d.id, u.id"""):
            department = departments.setdefault(row["routing_board_id"], {
                "name": row["name"], "lead_id": row["lead_id"], "staff": {}, "department_id": row["id"],
            })
            department["staff"][row["user_id"]] = _assignee_label(row)
    return departments


def update_department(board_id: int, owner_id: int, lead_id: int | None, staff_ids: set[int]) -> bool:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        board = conn.execute("""SELECT b.department_lead_id FROM boards b JOIN users u ON u.id = b.user_id
                WHERE b.id = ? AND u.id = ? AND u.admission_status = 'active' AND b.archived_at IS NULL""", (board_id, owner_id)).fetchone()
        if board is None:
            return False
        members = dict(conn.execute("SELECT user_id, department_staff FROM board_members WHERE board_id = ?", (board_id,)))
        if not staff_ids <= members.keys() or (lead_id is not None and lead_id != owner_id and lead_id not in members):
            raise InvalidDepartment("Choose users who are members of the board")
        conn.execute("UPDATE boards SET department_lead_id = ? WHERE id = ?", (lead_id, board_id))
        conn.executemany("UPDATE board_members SET department_staff = ? WHERE board_id = ? AND user_id = ?",
                         ((int(user_id in staff_ids), board_id, user_id) for user_id in members))
        record_audit(conn, owner_id, "board.legacy_routing", "board", board_id,
                     old={"lead_id": board["department_lead_id"], "staff_ids": sorted(user_id for user_id, staff in members.items() if staff)},
                     new={"lead_id": lead_id, "staff_ids": sorted(staff_ids)})
        return True


# ── Columns ───────────────────────────────────────────────────────────────────

def get_column_templates(user_id: int, lang: str) -> dict:
    label = "name_en" if lang == "en" else "name_ru"
    templates = {"agile": {"name": "Agile", "columns": [col[label] for col in AGILE_COLUMNS]}}
    with closing(get_connection()) as conn:
        for row in conn.execute("SELECT id, name, columns_json FROM column_templates WHERE user_id = ? ORDER BY id", (user_id,)):
            templates[str(row["id"])] = {"name": row["name"], "columns": json.loads(row["columns_json"])}
    return templates


def save_column_template(user_id: int, name: str, names: list[str]) -> int | None:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if any(row["name"].casefold() == name.casefold() for row in conn.execute(
            "SELECT name FROM column_templates WHERE user_id = ?", (user_id,)
        )):
            return None
        return conn.execute(
            "INSERT INTO column_templates (user_id, name, columns_json) VALUES (?, ?, ?)",
            (user_id, name, json.dumps(names, ensure_ascii=False)),
        ).lastrowid


def apply_column_template(board_id: int, user_id: int, names: list[str]) -> bool:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM boards WHERE id = ? AND user_id = ?", (board_id, user_id)).fetchone():
            return False
        _apply_column_names(conn, board_id, names)
        return True


def _apply_column_names(conn, board_id: int, names: list[str]):
    remaining = {row["id"]: row for row in conn.execute(
        """SELECT c.id, c.name, c.key, EXISTS(SELECT 1 FROM tasks t WHERE t.column_id = c.id) AS has_tasks
           FROM columns c WHERE c.board_id = ? ORDER BY c.position, c.id""", (board_id,)
    )}
    matches = {}
    # Match names before status keys so a rename cannot take a later exact match.
    for name in names:
        match = next((col for col in remaining.values() if col["name"].casefold() == name.casefold()), None)
        if match:
            matches[name] = remaining.pop(match["id"])

    statuses = {name: STATUS_KEYS.get(name.casefold()) for name in names}
    for name, key in statuses.items():
        if name in matches or key is None:
            continue
        match = next((col for col in remaining.values() if col["key"] == key), None)
        if match:
            matches[name] = remaining.pop(match["id"])

    kept = [col for col in remaining.values() if col["has_tasks"]]
    reserved = {col["key"] for col in [*matches.values(), *kept]}
    for position, (name, key) in enumerate(statuses.items()):
        col = matches.get(name)
        if key is None or key in reserved or (col and not col["key"].startswith("col_")):
            key = col["key"] if col else f"col_{uuid.uuid4().hex}"
        reserved.add(key)
        if col:
            conn.execute("UPDATE columns SET name = ?, key = ?, position = ? WHERE id = ?", (name, key, position, col["id"]))
        else:
            conn.execute(
                "INSERT INTO columns (board_id, key, name, position, is_done) VALUES (?, ?, ?, ?, ?)",
                (board_id, key, name, position, int(key == "done"))
            )

    conn.executemany("UPDATE columns SET position = ? WHERE id = ?",
                     ((position, col["id"]) for position, col in enumerate(kept, start=len(names))))
    conn.executemany("DELETE FROM columns WHERE id = ?", ((col["id"],) for col in remaining.values() if not col["has_tasks"]))


def get_columns(board_id: int) -> list[dict]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM columns WHERE board_id = ? ORDER BY position ASC, id ASC",
        (board_id,),
    )
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def reorder_columns(board_id: int, user_id: int, previous_ids: list[int], column_ids: list[int]) -> bool:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _board_has_editor(conn, board_id, user_id):
            raise PermissionError("Board access required")
        current_ids = [
            row["id"] for row in conn.execute(
                "SELECT id FROM columns WHERE board_id = ? ORDER BY position, id", (board_id,)
            )
        ]
        if current_ids == column_ids:
            return True
        if current_ids != previous_ids:
            return False
        conn.executemany(
            "UPDATE columns SET position = ? WHERE id = ? AND board_id = ?",
            ((position, column_id, board_id) for position, column_id in enumerate(column_ids)),
        )
        return True


def add_column(board_id: int, name: str) -> dict:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("BEGIN IMMEDIATE")
    cur.execute("SELECT COALESCE(MAX(position),0)+1 FROM columns WHERE board_id = ?", (board_id,))
    pos = cur.fetchone()[0]
    key = f"col_{int(datetime.now().timestamp())}"
    cur.execute(
        "INSERT INTO columns (board_id, key, name, position) VALUES (?, ?, ?, ?)",
        (board_id, key, name, pos),
    )
    conn.commit()
    col_id = cur.lastrowid
    cur.execute("SELECT * FROM columns WHERE id = ?", (col_id,))
    row = cur.fetchone()
    conn.close()
    return dict(row)


def update_column(col_id: int, board_id: int, user_id: int, **fields) -> bool:
    allowed = {"name", "position"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return False
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [col_id, board_id]
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        return _board_has_editor(conn, board_id, user_id) and conn.execute(
            f"UPDATE columns SET {set_clause} WHERE id = ? AND board_id = ?", values).rowcount == 1


def delete_column(col_id: int, board_id: int, user_id: int) -> bool:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _board_has_editor(conn, board_id, user_id) or not conn.execute(
                "SELECT 1 FROM columns WHERE id = ? AND board_id = ?", (col_id, board_id)).fetchone():
            return False
        if conn.execute("""SELECT 1 WHERE EXISTS (SELECT 1 FROM tasks WHERE column_id = ?)
            OR (SELECT COUNT(*) FROM columns WHERE board_id = ?) <= 1""", (col_id, board_id)).fetchone():
            raise TaskConflict("Column contains tasks or is the last column")
        return conn.execute("DELETE FROM columns WHERE id = ?", (col_id,)).rowcount == 1


# ── Tags ──────────────────────────────────────────────────────────────────────

def get_tags(user_id: int) -> list[dict]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT * FROM tags WHERE user_id = ? ORDER BY name", (user_id,))
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def add_tag(user_id: int, name: str, color: str = "#5b6af0") -> dict:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO tags (user_id, name, color) VALUES (?, ?, ?)",
        (user_id, name, color),
    )
    conn.commit()
    tag_id = cur.lastrowid
    cur.execute("SELECT * FROM tags WHERE id = ?", (tag_id,))
    row = cur.fetchone()
    conn.close()
    return dict(row)


def delete_tag(tag_id: int, user_id: int) -> bool:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("""SELECT 1 FROM tags g JOIN users u ON u.id = g.user_id
            WHERE g.id = ? AND u.id = ? AND u.admission_status = 'active'""", (tag_id, user_id)).fetchone():
            return False
        affected = {row[0]: _task_tag_labels(conn, row[0]) for row in conn.execute("SELECT task_id FROM task_tags WHERE tag_id = ?", (tag_id,))}
        conn.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
        for task_id, old_tags in affected.items():
            version = conn.execute("UPDATE tasks SET version = version + 1, updated_at = datetime('now') WHERE id = ? RETURNING version", (task_id,)).fetchone()[0]
            record_task_event(conn, task_id, user_id, "web", "task.updated", version,
                              {"tags": {"old": old_tags, "new": [tag for tag in old_tags if tag["id"] != tag_id]}})
        record_audit(conn, user_id, "tag.deleted", "tag", tag_id, old={"exists": True})
        return True


# ── Task-Tags (many-to-many) ──────────────────────────────────────────────────

def _set_task_tags(conn, task_id, tag_ids):
    cur = conn.cursor()
    cur.execute("DELETE FROM task_tags WHERE task_id = ?", (task_id,))
    for tid in tag_ids:
        cur.execute(
            "INSERT OR IGNORE INTO task_tags (task_id, tag_id) VALUES (?, ?)",
            (task_id, tid),
        )


def get_task_tags(task_id: int) -> list[dict]:
    """Return list of tags for a task."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """SELECT tg.id, tg.name, tg.color
           FROM task_tags tt JOIN tags tg ON tt.tag_id = tg.id
           WHERE tt.task_id = ?
           ORDER BY tg.name""",
        (task_id,),
    )
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _attach_tags_to_tasks(tasks: list[dict], *, connection=None) -> list[dict]:
    """Given a list of task dicts, attach 'tags' list to each."""
    if not tasks:
        return tasks
    conn = connection if connection is not None else get_connection()
    cur = conn.cursor()
    task_ids = [t["id"] for t in tasks]
    placeholders = ",".join("?" * len(task_ids))
    cur.execute(
        f"""SELECT tt.task_id, tg.id, tg.name, tg.color
            FROM task_tags tt JOIN tags tg ON tt.tag_id = tg.id
            WHERE tt.task_id IN ({placeholders})
            ORDER BY tg.name""",
        task_ids,
    )
    tag_map: dict[int, list[dict]] = {}
    for row in cur.fetchall():
        tag_map.setdefault(row["task_id"], []).append(
            {"id": row["id"], "name": row["name"], "color": row["color"]}
        )
    if connection is None:
        conn.close()
    now = work_now()
    for t in tasks:
        t["tags"] = tag_map.get(t["id"], [])
        t["assignees"] = json.loads(t.pop("assignees_json"))
        t["deadline_status"] = deadline_status(t["deadline"], t["is_done"], now)
    return tasks


# ── Tasks ─────────────────────────────────────────────────────────────────────

def get_tasks_by_column(board_id: int, column_id: int, user_id: int) -> list[dict]:
    return list_tasks(user_id, scope="board", board_id=board_id, column_id=column_id, sort="position", limit=None)[0]


def get_all_tasks_for_user(user_id: int) -> list[dict]:
    """Used by bot for /list, /all, stats."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
         f"""SELECT t.*, {UNREAD_COMMENTS} AS unread_comments,
                  c.name as col_name, c.key as col_key, c.is_done, b.name as board_name
           FROM tasks_with_assignees t
           LEFT JOIN columns c ON t.column_id = c.id
           LEFT JOIN boards b ON t.board_id = b.id
           JOIN users actor ON actor.id = ? AND actor.admission_status = 'active'
             WHERE ({TASK_ASSIGNED} OR t.user_id = actor.id) AND t.archived_at IS NULL
           ORDER BY t.board_id, c.position, c.id, t.position, t.created_at DESC, t.id""",
        (user_id,),
    )
    rows = cur.fetchall()
    conn.close()
    tasks = [dict(r) for r in rows]
    return _attach_tags_to_tasks(tasks)


class InvalidAssignee(ValueError):
    pass


class InvalidDepartment(ValueError):
    pass


class TaskConflict(ValueError):
    pass


class OpenSubtasks(TaskConflict):
    pass


def _validate_task_fields(fields, tag_ids):
    for key, value in fields.items():
        if key in ("title", "description"):
            if not isinstance(value, str) or len(value) > (500 if key == "title" else 20000) or (key == "title" and not value.strip()):
                raise ValueError(f"Invalid {key}")
        elif key == "priority" and value not in ("low", "medium", "high"):
            raise ValueError("Invalid priority")
        elif key == "column_id" and (type(value) is not int or not 0 < value < 2**63):
            raise ValueError("Invalid column")
        elif key in ("deadline", "planned_start") and value is not None:
            if not isinstance(value, str) or len(value) not in ((10, 16) if key == "deadline" else (10,)):
                raise ValueError(f"Invalid {key}")
            fmt = "%Y-%m-%d %H:%M" if len(value) == 16 else "%Y-%m-%d"
            if datetime.strptime(value, fmt).strftime(fmt) != value:
                raise ValueError(f"Invalid {key}")
    if tag_ids is not None and (not isinstance(tag_ids, list) or len(tag_ids) > 100 or
            any(type(tag_id) is not int or not 0 < tag_id < 2**63 for tag_id in tag_ids)):
        raise ValueError("Invalid tags")


def _check_tags(conn, tag_ids, *owner_ids):
    if tag_ids and any(not conn.execute("SELECT 1 FROM tags WHERE id = ? AND user_id IN (" +
            ",".join("?" for _ in owner_ids) + ")", (tag_id, *owner_ids)).fetchone() for tag_id in set(tag_ids)):
        raise ValueError("Choose tags from this board")


def _assignment_roles(primary, coworkers):
    if not isinstance(coworkers, list) or len(coworkers) > 100 or (primary is None and coworkers):
        raise InvalidAssignee("Choose one primary assignee and up to 100 co-assignees")
    users = coworkers if primary is None else [primary, *coworkers]
    if any(type(user) is not int or not 0 < user < 2**63 for user in users) or len(users) != len(set(users)):
        raise InvalidAssignee("Choose distinct assignees")
    return {user: "primary" if user == primary else "co" for user in users}


def _department_assignees(conn, department_id):
    return {row["user_id"]: _assignee_label(row) for row in conn.execute("""SELECT u.id AS user_id,u.username,u.full_name
        FROM departments d JOIN users u ON u.admission_status='active' WHERE d.id=? AND (u.id=d.lead_id OR EXISTS (
        SELECT 1 FROM department_members m WHERE m.department_id=d.id AND m.user_id=u.id))""", (department_id,))}


def _save_assignments(conn, task_id, actor, old, new, eligible):
    for user, role in new.items():
        if old.get(user) != role and user not in eligible:
            raise InvalidAssignee("Choose an eligible assignee")
    conn.executemany("DELETE FROM task_assignees WHERE task_id = ? AND user_id = ?",
                     ((task_id, user) for user, role in old.items() if new.get(user) != role))
    conn.executemany("""INSERT INTO task_assignees (task_id, user_id, role, assigned_by_id, assigned_at)
        VALUES (?, ?, ?, ?, datetime('now'))""",
        ((task_id, user, role, actor) for user, role in new.items() if old.get(user) != role))


def add_task(
    user_id: int,
    board_id: int,
    column_id: int | None,
    title: str,
    description: str = "",
    tag_id: int = None,
    tag_ids: list[int] = None,
    deadline: str = None,
    priority: str = "medium",
    assignee_id: int | None = None,
    *,
    co_assignee_ids=None,
    department_id: int | None = None,
    target_department_id: int | None = None,
    source_kind="system",
    request_key=None,
    parent_task_id=None,
    parent_version=None,
    planned_start=None,
    estimates=None,
    pending_plan_minutes=None,
    work_kind="task",
    connection=None,
    composition=None,
    _initial_routing=None,
) -> dict:
    _validate_task_fields({"title": title, "description": description, "priority": priority, "deadline": deadline,
                           "planned_start": planned_start}, tag_ids)
    if co_assignee_ids is None:
        co_assignee_ids = []
    if not isinstance(co_assignee_ids, list):
        raise InvalidAssignee("Invalid co-assignees")
    if not isinstance(work_kind, str) or work_kind not in WORK_KINDS:
        raise ValueError("Неизвестный вид работы.")
    with (closing(get_connection()) if connection is None else nullcontext(connection)) as conn, (conn if connection is None else nullcontext()):
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        if request_key is not None:
            identity = (user_id, f"{source_kind}:{'subtask' if parent_task_id is not None else 'task'}.create", request_key)
            payload = (board_id, column_id, title, description, tag_id, tag_ids, deadline, priority,
                       assignee_id, department_id, target_department_id)
            if co_assignee_ids:
                payload += (co_assignee_ids,)
            if parent_task_id is not None:
                payload += (parent_task_id,)
            if planned_start is not None:
                payload += ({"planned_start": planned_start},)
            if estimates is not None or work_kind != "task":
                payload += ({"estimates": estimates, "work_kind": work_kind},)
            if pending_plan_minutes is not None:
                payload += ({"pending_plan_minutes": pending_plan_minutes},)
            if composition:
                payload += (composition,)
            payload_hash = sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
            previous = conn.execute("""SELECT payload_hash, resource_id, response_json FROM operation_requests
                WHERE actor_id = ? AND operation = ? AND request_key = ?""", identity).fetchone()
            if previous is not None:
                task = conn.execute(SCOPED_TASKS + " AND t.id = ?", (user_id, previous["resource_id"])).fetchone()
                if task is None:
                    raise PermissionError("Task access required")
                if previous["payload_hash"] != payload_hash:
                    raise TaskConflict("Idempotency key already used with different data")
                return {**json.loads(previous["response_json"]), "_replayed": True,
                         "deadline_status": deadline_status(task["deadline"], task["is_done"]),
                         **{key: task[key] for key in TASK_PROGRESS_FIELDS + EFFORT_FIELDS + ("work_kind", "planned_start", "created_at")},
                        "assignees": json.loads(task["assignees_json"]), "assignee_id": task["assignee_id"],
                         **{key: task[key] for key in ("can_open_board", "can_edit", "can_transition", "can_archive",
                            "unread_comments", "visible_parent_id", "is_subtask", "sender_id", "sender_name", "self_assigned")}}
        routed_child = False
        if parent_task_id is not None:
            parent = conn.execute(SCOPED_TASKS + " AND t.id=?", (user_id, parent_task_id)).fetchone()
            routed_child = (_initial_routing is not None and parent is not None and parent["user_id"] == user_id
                            and parent["origin_board_id"] is not None)
            if parent is None or parent["board_id"] != board_id or not (parent["can_edit"] or routed_child):
                raise PermissionError("Task editing required")
            if parent["version"] != parent_version:
                raise TaskConflict("Родительская задача изменилась. Обновите список.")
            if parent["is_subtask"] or parent["archived_at"] or parent["is_done"] or department_id is not None or target_department_id is not None:
                raise ValueError("Подзадачу можно добавить только к открытой задаче на той же доске")
        if not routed_child and not _board_has_editor(conn, board_id, user_id):
            raise PermissionError("Board access required")
        source = conn.execute("""SELECT b.user_id, b.project_id, COALESCE(d.id, b.department_id) AS department_id
            FROM boards b LEFT JOIN departments d ON d.routing_board_id = b.id WHERE b.id = ?""", (board_id,)).fetchone()
        origin_board_id = origin_project_id = None
        responsible_department_id = source["department_id"]
        if parent_task_id is not None:
            responsible_department_id = parent["department_id"]
        routed_staff = None
        if routed_child:
            origin_board_id, origin_project_id = parent["origin_board_id"], parent["origin_project_id"]
            routed_staff = _initial_routing
        elif target_department_id is not None or department_id is not None:
            departments = _departments(conn, source["user_id"], user_id)
            if target_department_id is not None:
                department_id = next((key for key, entry in departments.items() if entry.get("department_id") == target_department_id), None)
            department = departments.get(department_id)
            if department is None:
                raise InvalidDepartment("Department or assignee unavailable")
            assignee_id = department["lead_id"] if assignee_id is None else assignee_id
            if type(assignee_id) is not int or assignee_id not in department["staff"]:
                raise InvalidDepartment("Department or assignee unavailable")
            origin_board_id, origin_project_id = board_id, source["project_id"]
            board_id = department_id
            responsible_department_id = department.get("department_id")
            routed_staff = department["staff"]
            column_id = None
        roles = _assignment_roles(assignee_id, co_assignee_ids)
        column = conn.execute("""SELECT id, is_done FROM columns WHERE board_id = ? AND (? IS NULL OR id = ?)
            ORDER BY (key = 'todo') DESC, is_done, position, id LIMIT 1""", (board_id, column_id, column_id)).fetchone()
        if column is None:
            raise ValueError("Choose a column on this board")
        column_id = column["id"]
        resolved_tags = tag_ids or ([tag_id] if tag_id else [])
        _check_tags(conn, resolved_tags, source["user_id"])
        cur = conn.execute(
            """INSERT INTO tasks
               (user_id, board_id, column_id, title, description, tag_id, deadline, priority, assigned_by_id,
                    department_id, origin_board_id, origin_project_id, parent_task_id, setter_id, planned_start, work_kind, updated_at, completed_at, position)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'),
                   CASE WHEN ? THEN datetime('now') END,
                   (SELECT COALESCE(MIN(position), 1) - 1 FROM tasks WHERE column_id = ? AND archived_at IS NULL))""",
            (
                user_id, board_id, column_id, title, description, tag_id, deadline, priority,
                 user_id if roles else None,
                  responsible_department_id, origin_board_id, origin_project_id, parent_task_id,
                   user_id if any(user != user_id for user in roles) else None, planned_start, work_kind, column["is_done"], column_id,
            ),
        )
        task_id = cur.lastrowid
        if roles:
            _save_assignments(conn, task_id, user_id, {}, roles, routed_staff if routed_staff is not None else _board_assignees(conn, board_id))
        plan = None if estimates is None else save_estimates(conn, task_id, user_id, estimates)
        if pending_plan_minutes is not None:
            conn.execute("UPDATE tasks SET pending_plan_minutes=? WHERE id=?", (pending_plan_minutes, task_id))
            plan["new"]["pending_minutes"] = pending_plan_minutes
        if resolved_tags:
            _set_task_tags(conn, task_id, resolved_tags)
        row = dict(conn.execute(SCOPED_TASKS + " AND t.id = ?", (user_id, task_id)).fetchone())
        row["assignees"] = json.loads(row.pop("assignees_json"))
        record_task_event(conn, task_id, user_id, source_kind, "task.created", row["version"], {
            **{key: {"old": None, "new": row[key]} for key in ("title", "description", "board_id", "department_id",
                 "priority", "deadline", "planned_start", "work_kind", "assignee_id", "assigned_by_id", "setter_id", "completed_at", "origin_board_id", "origin_project_id")},
            **({"estimates": plan} if plan and plan["old"] != plan["new"] else {}),
            "assignees": {"old": [], "new": row["assignees"]},
            "column": {"old": None, "new": {"id": row["column_id"], "name": row["col_name"]}},
            "tags": {"old": [], "new": _task_tag_labels(conn, task_id)},
        }, context={"is_subtask": bool(parent_task_id)})
        if parent_task_id is not None:
            conn.execute("UPDATE tasks SET version=version+1,updated_at=datetime('now') WHERE id=?", (parent_task_id,))
            record_task_event(conn, parent_task_id, user_id, source_kind, "subtask.created", parent["version"] + 1,
                              {"subtasks": {"old": None, "new": "Добавлена подзадача"}})
        if composition:
            for index, child in enumerate(composition["subtasks"]):
                add_task(user_id, board_id, child.get("column_id"), child.get("title"),
                         **{key: value for key, value in child.items() if key not in ("column_id", "title")},
                         source_kind=source_kind, parent_task_id=task_id, parent_version=row["version"] + index,
                         connection=conn, _initial_routing=routed_staff)
        task = {**row, "tags": _task_tag_labels(conn, task_id, with_color=True),
                "deadline_status": deadline_status(row["deadline"], row["is_done"])}
        if request_key is not None:
            conn.execute("""INSERT INTO operation_requests (actor_id, operation, request_key, payload_hash, resource_id, response_json)
                VALUES (?, ?, ?, ?, ?, ?)""", (*identity, payload_hash, task_id, json.dumps(task, ensure_ascii=False)))
    return task


PARENT_READ = TASK_READ.replace("t.", "p.").replace("scoped_board.", "parent_board.")
TASK_PROGRESS_FIELDS = ("comment_count", "attachment_count", "checklist_total", "checklist_done", "subtask_total", "subtask_done")
CHILD_READ = TASK_READ.replace("t.", "child.")
CHILD_EFFORT = f"child.parent_task_id=t.id AND child.archived_at IS NULL AND {CHILD_READ}"
SCOPED_TASKS = f"""SELECT t.*, {UNREAD_COMMENTS} AS unread_comments, {TASK_COLLAB} AS can_comment, c.name AS col_name, c.is_done, scoped_board.name AS board_name,
                   c.key AS col_key, project.name AS project_name, department.name AS department_name,
                    unixepoch(COALESCE((SELECT event.created_at FROM task_events event
                        WHERE event.task_id=t.id AND event.event_type IN ('task.moved', 'task.restored')
                          AND json_extract(event.payload_json, '$.changes.column.new.id')=t.column_id
                        ORDER BY event.id DESC LIMIT 1), t.created_at)) AS column_entered_at,
                    effort.planned_minutes, effort.estimate_state,
                    (SELECT COALESCE(SUM(e.duration_minutes),0) FROM time_entries e WHERE e.task_id=t.id AND e.deleted_at IS NULL) AS fact_minutes,
                    (SELECT SUM(minutes) FROM (SELECT effort.planned_minutes AS minutes UNION ALL SELECT ce.planned_minutes
                        FROM tasks child JOIN task_effort ce ON ce.task_id=child.id WHERE {CHILD_EFFORT})) AS rollup_planned_minutes,
                    (SELECT COALESCE(SUM(e.duration_minutes),0) FROM time_entries e WHERE e.deleted_at IS NULL AND e.task_id IN (
                        SELECT t.id UNION ALL SELECT child.id FROM tasks child WHERE {CHILD_EFFORT})) AS rollup_fact_minutes,
                    (t.archived_at IS NULL AND {TASK_ASSIGNED}) AS can_log,
                    (t.archived_at IS NULL AND scoped_board.archived_at IS NULL AND ({BOARD_EDIT} OR actor.id IN (t.user_id,t.setter_id)
                        OR department.lead_id=actor.id OR EXISTS (SELECT 1 FROM organization_members m
                          WHERE m.org_id=1 AND m.user_id=actor.id AND m.role='director' AND t.department_id IS NOT NULL))) AS can_plan,
                     {COMMENT_COUNT} AS comment_count,
                    (SELECT COUNT(*) FROM attachments a WHERE a.task_id=t.id AND a.comment_id IS NULL AND a.draft_until IS NULL AND a.status='ready') AS attachment_count,
                   (SELECT COUNT(*) FROM checklists l JOIN checklist_items i ON i.checklist_id=l.id WHERE l.task_id=t.id) AS checklist_total,
                   (SELECT COUNT(*) FROM checklists l JOIN checklist_items i ON i.checklist_id=l.id WHERE l.task_id=t.id AND i.completed_at IS NOT NULL) AS checklist_done,
                   (SELECT COUNT(*) FROM tasks child WHERE child.parent_task_id=t.id AND child.archived_at IS NULL AND {CHILD_READ}) AS subtask_total,
                   (SELECT COUNT(*) FROM tasks child JOIN columns cc ON cc.id=child.column_id
                      WHERE child.parent_task_id=t.id AND child.archived_at IS NULL AND cc.is_done AND {CHILD_READ}) AS subtask_done,
                   t.parent_task_id IS NOT NULL AS is_subtask,
                   EXISTS (SELECT 1 FROM checklists l WHERE l.task_id=t.id) AS has_checklists,
                   CASE WHEN EXISTS (SELECT 1 FROM tasks p LEFT JOIN boards parent_board ON parent_board.id=p.board_id
                       WHERE p.id=t.parent_task_id AND {PARENT_READ}) THEN t.parent_task_id END AS visible_parent_id,
                  COALESCE(sender.id = t.assignee_id, 0) AS self_assigned,
                  sender.id AS sender_id,
                  COALESCE(NULLIF(TRIM(sender.full_name), ''), '@' || NULLIF(sender.username, ''), '#' || sender.id) AS sender_name,
                   scoped_board.project_id, {BOARD_READ} AS can_open_board, {BOARD_EDIT} AS can_edit,
                   (t.origin_board_id IS NOT NULL AND EXISTS (SELECT 1 FROM departments route
                       WHERE route.id=t.department_id AND route.routing_board_id=t.board_id)) AS routed_assignments,
                  (t.archived_at IS NULL AND {TASK_TRANSITION}) AS can_transition,
                  (actor.id = t.user_id OR actor.id = scoped_board.user_id) AS can_archive
             FROM tasks_with_assignees t JOIN task_effort effort ON effort.task_id=t.id
            JOIN users sender ON sender.id = COALESCE(t.assigned_by_id, t.user_id)
           LEFT JOIN columns c ON c.id = t.column_id
           LEFT JOIN boards scoped_board ON t.board_id = scoped_board.id
           LEFT JOIN projects project ON project.id = scoped_board.project_id
           LEFT JOIN departments department ON department.id = t.department_id
           JOIN users actor ON actor.id = ? AND actor.admission_status = 'active'
            WHERE {TASK_READ}"""


def get_task(task_id: int, user_id: int, *, connection=None) -> dict | None:
    with (closing(get_connection()) if connection is None else nullcontext(connection)) as conn:
        if connection is None:
            conn.execute("BEGIN")
        row = conn.execute(SCOPED_TASKS + " AND t.id = ?", (user_id, task_id)).fetchone()
        return _attach_tags_to_tasks([dict(row)], connection=conn)[0] if row else None


def task_assignment_options(task_id, user_id):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        task = conn.execute(SCOPED_TASKS + " AND t.id=?", (user_id, task_id)).fetchone()
        if not task or not task["can_edit"] or task["archived_at"]:
            return None
        return (_department_assignees(conn, task["department_id"]) if task["routed_assignments"]
                else _board_assignees(conn, task["board_id"]))


def task_events(task_id, user_id, cursor, limit):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        if not conn.execute(SCOPED_TASKS + " AND t.id = ?", (user_id, task_id)).fetchone():
            return None
        rows = conn.execute("""SELECT e.id, e.actor_id, e.source, e.event_type, e.payload_json, e.created_at, e.task_version,
                    COALESCE(NULLIF(u.full_name, ''), NULLIF(u.username, '')) AS actor_name
            FROM task_events e LEFT JOIN users u ON u.id = e.actor_id
            WHERE e.task_id = ? AND (? IS NULL OR e.id < ?) ORDER BY e.id DESC LIMIT ?""",
            (task_id, cursor, cursor, limit + 1)).fetchall()
        events = [dict(row) for row in rows[:limit]]
        for event in events:
            event["changes"] = json.loads(event.pop("payload_json"))["changes"]
        return {"events": events, "next_cursor": events[-1]["id"] if len(rows) > limit else None}


def _task_tag_labels(conn, task_id, *, with_color=False):
    fields = "g.id, g.name, g.color" if with_color else "g.id, g.name"
    return [dict(row) for row in conn.execute(f"""SELECT {fields} FROM task_tags tt JOIN tags g ON g.id = tt.tag_id
        WHERE tt.task_id = ? ORDER BY g.name, g.id""", (task_id,))]


DEADLINE_SQL = "(CASE WHEN length(t.deadline)=10 THEN t.deadline || ' 23:59' ELSE t.deadline END)"
TASK_SORTS = {"id": "t.id DESC", "created": "t.created_at IS NULL, t.created_at DESC, t.id DESC",
              "updated": "t.updated_at IS NULL, t.updated_at DESC, t.id DESC",
              "deadline": f"t.deadline IS NULL, {DEADLINE_SQL}, t.id DESC",
              "priority": "CASE t.priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, t.id DESC",
              "position": "t.board_id, c.position, c.id, t.position, t.created_at DESC, t.id DESC"}


def list_tasks(user_id, *, scope, board_id=None, department_id=None, status=None, cursor=None, limit=50,
               archived=False, query="", sort="id", offset=0, column_id=None, project_id=None,
               assignee_id=None, setter_id=None, tag_id=None, priority=None, due=None, due_from=None, due_to=None,
               unassigned=False, subtasks=True, assigned_to_me=False, created_by_me=False, estimate_state=None, now=None, counted=False, open_first=False):
    filters = {"mine": TASK_ASSIGNED, "created": "t.user_id = actor.id",
                "assigned_by": TASK_ASSIGNED_BY,
               "board": BOARD_READ, "all": "1"}
    conditions = [filters[scope], "t.archived_at IS NOT NULL" if archived else "t.archived_at IS NULL"]
    values = [user_id]
    for field, value in (("t.board_id", board_id), ("t.department_id", department_id), ("COALESCE(c.is_done,0)", status),
                         ("t.column_id", column_id), ("scoped_board.project_id", project_id),
                         ("t.setter_id", setter_id), ("t.priority", priority), ("effort.estimate_state", estimate_state)):
        if value is not None:
            conditions.append(f"{field} = ?")
            values.append(value)
    for table, field, value in (("task_assignees", "user_id", assignee_id), ("task_tags", "tag_id", tag_id)):
        if value is not None:
            conditions.append(f"EXISTS (SELECT 1 FROM {table} selection WHERE selection.task_id=t.id AND selection.{field}=?)")
            values.append(value)
    if unassigned:
        conditions.append("NOT EXISTS (SELECT 1 FROM task_assignees a WHERE a.task_id=t.id)")
    if assigned_to_me:
        conditions.append(TASK_ASSIGNED)
    if created_by_me:
        conditions.append("t.user_id=actor.id")
    if not subtasks:
        conditions.append("t.parent_task_id IS NULL")
    if due == "none":
        conditions.append("t.deadline IS NULL")
    elif due:
        now = work_now() if now is None else now
        today = now.date()
        conditions.append("COALESCE(c.is_done,0)=0 AND t.archived_at IS NULL")
        if due == "overdue":
            conditions.append(f"{DEADLINE_SQL} < ?")
            values.append(now.strftime("%Y-%m-%d %H:%M"))
        else:
            start = today if due == "today" else today - timedelta(days=today.weekday())
            end = start + timedelta(days=0 if due == "today" else 6)
            conditions.append("substr(t.deadline,1,10) BETWEEN ? AND ?")
            values.extend((start.isoformat(), end.isoformat()))
    for op, date in ((">=", due_from), ("<=", due_to)):
        if date:
            conditions.append(f"substr(t.deadline,1,10) {op} ?")
            values.append(date)
    number = re.fullmatch(r"(?:CKKO-)?([0-9]{1,19})", query, re.IGNORECASE | re.ASCII)
    if number:
        conditions.append("t.id = ?")
        value = int(number[1])
        values.append(value if value < 2**63 else 0)
    elif query:
        conditions.append("""(instr(casefold(t.title),?)>0 OR instr(casefold(COALESCE(t.description,'')),?)>0 OR EXISTS (
            SELECT 1 FROM comments cm WHERE cm.task_id=t.id AND cm.deleted_at IS NULL AND instr(casefold(cm.body),?)>0))""")
        values.extend([query.casefold()] * 3)
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        if query and not number:
            conn.create_function("casefold", 1, str.casefold, deterministic=True)
        estimate_join = " JOIN task_effort effort ON effort.task_id=t.id" if estimate_state is not None else ""
        sql = f"{TASK_FROM}{estimate_join} WHERE {TASK_READ} AND " + " AND ".join(conditions)
        if counted:
            total = conn.execute("SELECT COUNT(*) " + sql, values).fetchone()[0]
            offset = min(offset, max(0, (total - 1) // limit) * limit)
        if cursor is not None:
            sql += " AND t.id < ?"
            values.append(cursor)
        order = ("COALESCE(c.is_done,0), " if open_first else "") + TASK_SORTS[sort]
        ids = [row[0] for row in conn.execute("SELECT t.id " + sql + f" ORDER BY {order} LIMIT ? OFFSET ?",
                                             (*values, -1 if limit is None else limit + 1, offset))]
        more = limit is not None and len(ids) > limit
        ids = ids[:limit]
        by_id = {row["id"]: dict(row) for row in conn.execute(SCOPED_TASKS + " AND t.id IN (SELECT value FROM json_each(?))",
                                                            (user_id, json.dumps(ids)))} if ids else {}
        tasks = _attach_tags_to_tasks([by_id[task_id] for task_id in ids], connection=conn)
        next_page = (ids[-1] if sort == "id" else offset + limit) if more else None
        if counted:
            return tasks, total, offset, next_page
        return tasks, next_page


def task_subtasks(task_id, actor_id, *, cursor=None, limit=30):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        parent = conn.execute(SCOPED_TASKS + " AND t.id=?", (actor_id, task_id)).fetchone()
        if parent is None:
            return None
        scope = TASK_SCOPE + " AND t.parent_task_id=?"
        stats = conn.execute("SELECT COUNT(*) AS total, COUNT(CASE WHEN c.is_done THEN 1 END) AS done " + scope +
                             " AND t.archived_at IS NULL", (actor_id, task_id)).fetchone()
        rows = conn.execute("SELECT t.id,t.title,t.deadline,t.priority,t.archived_at,c.name AS status,c.is_done " + scope +
                            " AND (? IS NULL OR t.id<?) ORDER BY t.id DESC LIMIT ?", (actor_id, task_id, cursor, cursor, limit + 1)).fetchall()
        can_create = bool(parent["can_edit"] and not parent["is_subtask"] and not parent["archived_at"] and not parent["is_done"])
        return {"version": parent["version"], "board_id": parent["board_id"], "can_create": can_create, "progress": dict(stats),
                "tasks": [dict(row) for row in rows[:limit]], "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None,
                "assignees": _board_assignees(conn, parent["board_id"]) if can_create else {},
                "columns": [dict(row) for row in conn.execute("SELECT id,name FROM columns WHERE board_id=? ORDER BY (key='todo') DESC, is_done,position,id",
                                                             (parent["board_id"],))] if can_create else []}


def update_task(task_id: int, user_id: int, fields: dict, *, version, tag_ids=None,
                action="edit", before_id=None, source_kind="system", target_board=None, connection=None):
    allowed = {"title", "description", "column_id", "priority", "deadline", "planned_start", "assignee_id", "co_assignee_ids", "work_kind"}
    if fields.keys() - allowed:
        raise ValueError("Unknown task fields")
    _validate_task_fields(fields, tag_ids)
    if "work_kind" in fields and (not isinstance(fields["work_kind"], str) or fields["work_kind"] not in WORK_KINDS):
        raise ValueError("Неизвестный вид работы.")
    updates = dict(fields)
    with (closing(get_connection()) if connection is None else nullcontext(connection)) as conn, (conn if connection is None else nullcontext()):
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        original = conn.execute(SCOPED_TASKS + " AND t.id = ?", (user_id, task_id)).fetchone()
        if original is None:
            return None, None
        board_editor = original["can_edit"]
        lead = None
        archived = original["archived_at"] is not None
        if action in ("archive", "restore"):
            if not original["can_archive"]:
                return None, None
        elif action == "advance":
            if not original["can_transition"]:
                return None, None
        elif action in ("move", "move_board"):
            if not board_editor:
                return None, None
        elif not board_editor:
            if (not updates or updates.keys() - {"assignee_id", "co_assignee_ids"} or tag_ids is not None or organization_role(conn, user_id) is None
                    or user_id not in (original["user_id"], original["assignee_id"], original["assigned_by_id"])):
                return None, None
            lead = conn.execute("SELECT id FROM departments WHERE id = ? AND lead_id = ?",
                                (original["department_id"], user_id)).fetchone()
            if lead is None:
                return None, None
        if original["version"] != version:
            raise TaskConflict("Task changed. Reload the current version.")
        if action == "restore" and not archived:
            raise TaskConflict("Задача уже восстановлена.")
        if archived and action not in ("archive", "restore"):
            raise TaskConflict("Task is archived")
        if action in ("archive", "restore") and archived != (action == "archive"):
            if action == "restore" and "column_id" not in updates and not conn.execute(
                    "SELECT 1 FROM columns WHERE id=? AND board_id=?", (original["column_id"], original["board_id"])).fetchone():
                raise TaskConflict("Выберите существующий столбец для восстановления.")
            updates.update(archived_at=datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S") if not archived else None,
                           archived_by_id=user_id if not archived else None)
        if action == "advance":
            next_column = conn.execute("""SELECT target.id FROM columns target
                LEFT JOIN columns source ON source.id = ? AND source.board_id = target.board_id
                WHERE target.board_id = ? AND (source.id IS NULL OR (target.position, target.id) > (source.position, source.id))
                ORDER BY target.position, target.id LIMIT 1""", (original["column_id"], original["board_id"])).fetchone()
            if next_column is None or next_column["id"] != updates.get("column_id"):
                raise TaskConflict("The next column changed")
        old_assignees = json.loads(original["assignees_json"])
        assignments_changed = False
        plan_changes = {}
        if updates.keys() & {"assignee_id", "co_assignee_ids"}:
            assignee_id = updates.pop("assignee_id", original["assignee_id"])
            old_roles = {a["user_id"]: a["role"] for a in old_assignees}
            co_ids = updates.pop("co_assignee_ids", [user for user, role in old_roles.items() if role == "co" and user != assignee_id])
            roles = _assignment_roles(assignee_id, co_ids)
            assignments_changed = old_roles != roles
            if lead is not None and original["assignee_id"] is not None and assignee_id is None:
                raise InvalidAssignee("Choose an eligible assignee")
            if assignments_changed:
                eligible = (_department_assignees(conn, original["department_id"]) if lead is not None or original["routed_assignments"]
                            else _board_assignees(conn, original["board_id"]))
                _save_assignments(conn, task_id, user_id, old_roles, roles, eligible)
                if old_roles.keys() != roles.keys():
                    plan_changes = reassign_plan(conn, task_id, old_roles, roles)
                if (original["setter_id"] is None and old_roles.keys() <= {original["user_id"]}
                        and any(user != user_id for user in roles)):
                    updates["setter_id"] = user_id
            if assignee_id is not None and assignee_id != original["assignee_id"]:
                updates["assigned_by_id"] = user_id
        if action == "move_board":
            updates.update(board_id=target_board["id"], department_id=target_board["task_department_id"])
        if "column_id" in updates:
            column = conn.execute(
                "SELECT is_done FROM columns WHERE id = ? AND board_id = ?",
                (updates["column_id"], updates.get("board_id", original["board_id"])),
            ).fetchone()
            if column is None:
                raise ValueError("Choose a column on this board")
            if bool(original["is_done"]) != bool(column["is_done"]):
                if column["is_done"] and conn.execute("""SELECT 1 FROM tasks child LEFT JOIN columns c ON c.id=child.column_id
                    WHERE child.parent_task_id=? AND child.archived_at IS NULL AND NOT COALESCE(c.is_done,0)""", (task_id,)).fetchone():
                    raise OpenSubtasks("Сначала завершите или архивируйте открытые подзадачи.")
                updates["completed_at"] = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S") if column["is_done"] else None
        if "column_id" in updates and (action == "move" or updates["column_id"] != original["column_id"]):
            cards = [row[0] for row in conn.execute("""SELECT id FROM tasks WHERE board_id = ? AND column_id = ?
                AND archived_at IS NULL AND id != ? ORDER BY position, created_at DESC, id DESC""",
                (updates.get("board_id", original["board_id"]), updates["column_id"], task_id))]
            if before_id is not None and before_id not in cards:
                raise TaskConflict("Card order changed")
            slot = len(cards) if before_id is None else cards.index(before_id)
            cards.insert(slot, task_id)
            conn.executemany("UPDATE tasks SET position = ? WHERE id = ? AND position != ?",
                             ((position, card_id, position) for position, card_id in enumerate(cards) if card_id != task_id))
            updates["position"] = slot
        if tag_ids is not None:
            old_tags = _task_tag_labels(conn, task_id)
            owners = conn.execute("SELECT user_id FROM boards WHERE id IN (?, ?)",
                                  (original["board_id"], original["origin_board_id"])).fetchall()
            _check_tags(conn, tag_ids, *(row[0] for row in owners))
            if set(tag_ids) == {tag["id"] for tag in old_tags}:
                tag_ids = None
        updates = {key: value for key, value in updates.items() if value != original[key]}
        if "deadline" in updates:
            updates["deadline_revision"] = original["version"] + 1
        if action == "move" and not updates:
            # Sibling normalization may change relative order without changing this card's numeric position.
            updates["position"] = slot
        if updates or tag_ids is not None or assignments_changed:
            set_clause = ", ".join([*(f"{key} = ?" for key in updates), "version = version + 1", "updated_at = datetime('now')"])
            conn.execute(f"UPDATE tasks SET {set_clause} WHERE id = ?", (*updates.values(), task_id))
        if tag_ids is not None:
            _set_task_tags(conn, task_id, tag_ids)
        row = dict(conn.execute(SCOPED_TASKS + " AND t.id = ?", (user_id, task_id)).fetchone())
        if updates or tag_ids is not None or assignments_changed:
            changes = {key: {"old": original[key], "new": row[key]} for key in updates if key not in ("column_id", "deadline_revision")}
            changes.update(plan_changes)
            if "column_id" in updates:
                changes["column"] = {"old": {"id": original["column_id"], "name": original["col_name"]},
                                     "new": {"id": row["column_id"], "name": row["col_name"]}}
            if tag_ids is not None:
                changes["tags"] = {"old": old_tags, "new": _task_tag_labels(conn, task_id)}
            if assignments_changed:
                changes["assignees"] = {"old": old_assignees, "new": json.loads(row["assignees_json"])}
                if original["assignee_id"] != row["assignee_id"]:
                    changes["assignee_id"] = {"old": original["assignee_id"], "new": row["assignee_id"]}
            kind = {"archive": "archived", "restore": "restored", "move": "moved", "move_board": "moved", "advance": "moved"}.get(action)
            event_id = record_task_event(conn, task_id, user_id, source_kind, "task." + (kind or ("moved" if "column_id" in updates else "updated")),
                                         row["version"], changes, context={"is_subtask": bool(row["is_subtask"])})
            if "column" in changes:
                row["column_entered_at"] = conn.execute("SELECT unixepoch(created_at) FROM task_events WHERE id=?", (event_id,)).fetchone()[0]
    return _attach_tags_to_tasks([row], connection=connection)[0], original["assignee_id"]


def task_board_operation(task_id, user_id, action, *, board_id, column_id, version, options, signing_key, confirmation=None, request_key=None):
    duplicate = action == "duplicate"
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN" if confirmation is None else "BEGIN IMMEDIATE")
        task = conn.execute(SCOPED_TASKS + " AND t.id=?", (user_id, task_id)).fetchone()
        if task is None or not task["can_edit"] or not _board_has_editor(conn, board_id, user_id):
            raise PermissionError
        payload = (task_id, board_id, column_id, version, options, confirmation)
        payload_hash = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        identity = (user_id, "web:task.duplicate", request_key)
        if duplicate and confirmation is not None:
            previous = conn.execute("SELECT * FROM operation_requests WHERE (actor_id,operation,request_key)=(?,?,?)", identity).fetchone()
            if previous is not None:
                if not conn.execute("SELECT 1 " + TASK_SCOPE + " AND t.id=?", (user_id, previous["resource_id"])).fetchone():
                    raise PermissionError
                if previous["payload_hash"] != payload_hash:
                    raise TaskConflict("Ключ уже использован для другой копии.")
                return json.loads(previous["response_json"])
        if task["version"] != version:
            raise TaskConflict("Задача изменилась. Откройте актуальную карточку.")
        destination = conn.execute("""SELECT b.id,b.name,b.user_id,b.project_id,b.visibility,c.name AS column_name,c.is_done,d.id IS NOT NULL AS routes_department,
            COALESCE(d.id,b.department_id) AS task_department_id FROM boards b JOIN columns c ON c.board_id=b.id
            LEFT JOIN departments d ON d.routing_board_id=b.id WHERE b.id=? AND c.id=?""", (board_id, column_id)).fetchone()
        if destination is None:
            raise ValueError("Выберите столбец выбранной доски.")
        problems = []
        children = conn.execute("SELECT * FROM tasks_with_assignees WHERE parent_task_id=? ORDER BY position DESC,id", (task_id,)).fetchall()
        if not duplicate:
            if task["archived_at"] or task["board_id"] == board_id:
                problems.append("Выберите другую доску для активной задачи.")
            if task["is_subtask"] or children:
                problems.append("Нельзя перенести отдельно задачу со связью родитель–подзадача.")
        elif destination["is_done"]:
            problems.append("Копию можно создать только в открытом столбце.")
        copy_children = [child for child in children if not child["archived_at"]] if duplicate and options["subtasks"] else []
        entries = [task, *copy_children]
        eligible = (_department_assignees(conn, destination["task_department_id"]) if not duplicate and task["origin_board_id"] is not None
                    and destination["routes_department"] else _board_assignees(conn, board_id))
        tag_owners = {destination["user_id"]}
        if not duplicate and task["origin_board_id"] is not None:
            tag_owners.update(row[0] for row in conn.execute("SELECT user_id FROM boards WHERE id=?", (task["origin_board_id"],)))
        snapshots = []
        for entry in entries:
            assignees = json.loads(entry["assignees_json"]) if not duplicate or options["assignees"] else []
            if any(assignee["user_id"] not in eligible for assignee in assignees):
                if "На целевой доске доступны не все исполнители." not in problems:
                    problems.append("На целевой доске доступны не все исполнители.")
            tags = conn.execute("""SELECT g.id,g.name,g.user_id FROM task_tags tt JOIN tags g ON g.id=tt.tag_id
                WHERE tt.task_id=? ORDER BY g.id""", (entry["id"],)).fetchall()
            allowed_tags = [dict(tag) for tag in tags if tag["user_id"] in tag_owners]
            estimates, pending = None, None
            if duplicate and options.get("plan"):
                plan = estimate_plan(conn, entry["id"])
                if assignees:
                    estimates = {"people": plan["people"]}
                    pending = plan["pending_minutes"]
                else:
                    parts = [plan["general_minutes"], plan["pending_minutes"], *(e["planned_minutes"] for e in plan["people"])]
                    values = [part for part in parts if part is not None]
                    estimates = {"general_minutes": sum(values) if values else None}
                    if values and estimates["general_minutes"] > 525600:
                        problems.append("Суммарная оценка копии превышает допустимый общий план. Сохраните исполнителей или отключите копирование оценки.")
            if not duplicate and len(allowed_tags) != len(tags):
                problems.append("Снимите несовместимые метки перед переносом.")
            snapshots.append({"id": entry["id"], "version": entry["version"], "title": entry["title"],
                              "tags": [tag["name"] for tag in allowed_tags], "tag_ids": [tag["id"] for tag in allowed_tags],
                              "skipped_tags": [tag["name"] for tag in tags if tag["user_id"] not in tag_owners], "assignees": assignees,
                              "deadline": entry["deadline"] if not duplicate or options["dates"] else None,
                              "planned_start": entry["planned_start"] if not duplicate or options["dates"] else None,
                               "estimates": estimates, "pending_plan_minutes": pending})
        preview = {"board": destination["name"], "column": destination["column_name"], "problems": problems,
                   "description": task["description"], "priority": task["priority"], "entries": snapshots,
                   "will_complete": bool(destination["is_done"])}
        # Scope changes between preview and submit require a fresh confirmation, even if the card version stayed put.
        acl = [row[0] for row in conn.execute(f"""SELECT actor.id FROM boards scoped_board JOIN users actor
            WHERE scoped_board.id=? AND actor.admission_status='active' AND {BOARD_READ} ORDER BY actor.id""", (board_id,))]
        token = digest(signing_key, json.dumps((user_id, action, payload[:-1], preview, dict(destination), acl), sort_keys=True).encode(), "sha256").hex()
        if confirmation is None:
            return {**preview, "confirmation": token}
        if problems:
            raise TaskConflict(" ".join(problems))
        if not compare_digest(confirmation, token):
            raise TaskConflict("Условия изменились. Повторите предпросмотр.")
        if not duplicate:
            return update_task(task_id, user_id, {"column_id": column_id}, version=version, action="move_board",
                               target_board=destination, connection=conn, source_kind="web")[0]
        result = None
        for entry, snapshot in zip(entries, snapshots):
            roles = snapshot["assignees"]
            copy = add_task(user_id, board_id, column_id, entry["title"], description=entry["description"] or "",
                            tag_ids=snapshot["tag_ids"], deadline=snapshot["deadline"], priority=entry["priority"],
                            assignee_id=roles[0]["user_id"] if roles else None, co_assignee_ids=[a["user_id"] for a in roles[1:]],
                            parent_task_id=result["id"] if result else None, parent_version=result["version"] if result else None,
                            planned_start=snapshot["planned_start"], estimates=snapshot["estimates"],
                            pending_plan_minutes=snapshot["pending_plan_minutes"], work_kind=entry["work_kind"],
                            connection=conn, source_kind="web")
            for checklist in conn.execute("SELECT * FROM checklists WHERE task_id=? ORDER BY position,id", (entry["id"],)).fetchall():
                new_list = conn.execute("INSERT INTO checklists(task_id,title,position) VALUES(?,?,?)",
                                        (copy["id"], checklist["title"], checklist["position"])).lastrowid
                conn.execute("""INSERT INTO checklist_items(checklist_id,body,position)
                    SELECT ?,body,position FROM checklist_items WHERE checklist_id=? ORDER BY position,id""", (new_list, checklist["id"]))
            if result:
                result["version"] += 1
            else:
                result = copy
        result = _attach_tags_to_tasks([dict(conn.execute(SCOPED_TASKS + " AND t.id=?", (user_id, result["id"])).fetchone())], connection=conn)[0]
        conn.execute("INSERT INTO operation_requests (actor_id,operation,request_key,payload_hash,resource_id,response_json) VALUES(?,?,?,?,?,?)",
                     (*identity, payload_hash, result["id"], json.dumps(result, ensure_ascii=False)))
        return result


def move_task(task_id: int, user_id: int, column_id: int, *, version, source_kind="system") -> bool:
    """Advance a task only to the next column on its board."""
    try:
        return update_task(task_id, user_id, {"column_id": column_id}, version=version, action="advance", source_kind=source_kind)[0] is not None
    except OpenSubtasks:
        raise
    except TaskConflict:
        return False


# ── Stats ─────────────────────────────────────────────────────────────────────

def get_stats(user_id: int) -> dict:
    """Returns counts grouped by column.key (for bot compat uses todo/in_progress/done keys)."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT CASE WHEN c.is_done THEN 'done' WHEN c.key='todo' OR c.id IS NULL THEN 'todo' ELSE 'in_progress' END AS key, COUNT(*) AS cnt "
        + TASK_SCOPE + f" AND {TASK_ASSIGNED} AND t.archived_at IS NULL GROUP BY 1",
        (user_id,),
    )
    rows = cur.fetchall()
    conn.close()
    result = {"todo": 0, "in_progress": 0, "done": 0, "total": 0}
    for r in rows:
        key = r["key"]
        cnt = r["cnt"]
        result["total"] += cnt
        if key in result:
            result[key] += cnt
        else:
            result[key] = cnt
    return result


def get_board_stats(board_id: int) -> dict:
    """Returns task counts for a specific board, grouped by column.key."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """SELECT CASE WHEN c.is_done THEN 'done' WHEN c.key = 'todo' THEN 'todo' ELSE 'in_progress' END AS key, COUNT(t.id) as cnt
           FROM tasks t
           JOIN columns c ON t.column_id = c.id
            WHERE t.board_id = ? AND t.archived_at IS NULL
            GROUP BY 1""",
        (board_id,),
    )
    rows = cur.fetchall()
    conn.close()
    result = {"todo": 0, "in_progress": 0, "done": 0, "total": 0}
    for r in rows:
        key = r["key"]
        cnt = r["cnt"]
        result["total"] += cnt
        if key in result:
            result[key] += cnt
        else:
            result[key] = cnt
    return result


def get_upcoming_deadlines(hours: int = 24) -> list[dict]:
    """Returns tasks with deadline within next `hours` hours, across all users.

    Deadlines are stored as local-time strings (no timezone). Comparison is
    done in Python using local time to avoid the SQLite datetime('now') UTC bug.
    """
    from datetime import timedelta
    now     = datetime.now()
    cutoff  = now + timedelta(hours=hours)
    now_str    = now.strftime("%Y-%m-%d %H:%M")
    cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M")

    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """SELECT t.*, u.telegram_id
           FROM tasks t
           JOIN task_assignees a ON a.task_id = t.id
           JOIN users u ON a.user_id = u.id
           LEFT JOIN columns c ON c.id = t.column_id
             WHERE t.deadline IS NOT NULL AND u.admission_status = 'active' AND t.archived_at IS NULL
              AND COALESCE(c.is_done, 0) = 0
             AND t.deadline > ?
             AND t.deadline <= ?
           ORDER BY t.deadline ASC""",
        (now_str, cutoff_str),
    )
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_active_tasks_for_digest() -> list[dict]:
    """Returns all non-done tasks grouped by user, for daily digest."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """SELECT t.*, u.telegram_id, c.key as col_key, c.name as col_name, c.is_done
           FROM tasks_with_assignees t
           JOIN task_assignees a ON a.task_id = t.id
           JOIN users u ON a.user_id = u.id
           JOIN columns c ON t.column_id = c.id
             WHERE c.is_done = 0 AND u.admission_status = 'active' AND t.archived_at IS NULL
           ORDER BY u.telegram_id, t.priority DESC, t.deadline ASC""",
    )
    rows = cur.fetchall()
    conn.close()
    tasks = [dict(r) for r in rows]
    return _attach_tags_to_tasks(tasks)
