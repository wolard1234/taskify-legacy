import re
from contextlib import closing
from hashlib import sha256
from secrets import token_urlsafe
from services.events import record_audit
from services.notifications import enqueue
from time import time

from database.db import get_connection

SESSION_SECONDS = 12 * 3600
CHALLENGE_SECONDS = 5 * 60
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def issue_challenge(user_id: int, next_path: str = "/") -> str | None:
    now = int(time())
    token = token_urlsafe(32)
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM login_challenges WHERE expires_at <= ?", (now,))
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
        result = conn.execute("""INSERT INTO login_challenges (token_hash, user_id, created_at, expires_at, next_path)
            SELECT ?, id, ?, ?, ? FROM users WHERE id = ? AND admission_status = 'active'
            AND (SELECT COUNT(*) FROM login_challenges WHERE user_id = users.id AND created_at > ?) < 5""",
            (_digest(token), now, now + CHALLENGE_SECONDS, next_path, user_id, now - 60))
        return token if result.rowcount == 1 else None


def redeem_challenge(token: str, client_hash: str) -> tuple[str, str] | None:
    now = int(time())
    bucket = now // 300
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM login_attempts WHERE bucket < ?", (bucket - 1,))
        count = conn.execute("""INSERT INTO login_attempts (bucket, client_hash, attempts) VALUES (?, ?, 1)
            ON CONFLICT(bucket, client_hash) DO UPDATE SET attempts = MIN(attempts + 1, 31) RETURNING attempts""",
            (bucket, client_hash)).fetchone()[0]
        if count <= 30 and TOKEN.fullmatch(token):
            challenge = conn.execute("""UPDATE login_challenges SET consumed_at = ?
                WHERE token_hash = ? AND expires_at > ? AND consumed_at IS NULL
                AND EXISTS (SELECT 1 FROM users WHERE id = login_challenges.user_id AND admission_status = 'active')
                RETURNING user_id, next_path""", (now, _digest(token), now)).fetchone()
            if challenge:
                session_token = token_urlsafe(32)
                conn.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                             (_digest(session_token), challenge["user_id"], now + SESSION_SECONDS))
                return session_token, challenge["next_path"]
    if count > 30:
        raise OverflowError("Login rate limit")
    return None


def resolve_session(token: str) -> dict | None:
    if not TOKEN.fullmatch(token):
        return None
    with closing(get_connection()) as conn:
        row = conn.execute("""SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ? AND s.revoked_at IS NULL AND s.expires_at > ? AND u.admission_status = 'active'""",
            (_digest(token), int(time()))).fetchone()
        return dict(row) if row else None


def revoke_session(token: str):
    with closing(get_connection()) as conn, conn:
        conn.execute("UPDATE sessions SET revoked_at = unixepoch() WHERE token_hash = ? AND revoked_at IS NULL", (_digest(token),))


def set_admission(telegram_id: int, status: str, *, admin: bool = False, department_id: int | None = None) -> bool:
    if type(telegram_id) is not int or not 0 < telegram_id <= 2**63 - 1 or status not in ("active", "disabled"):
        raise ValueError("Invalid admission change")
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if admin and status == "active":
            if conn.execute("SELECT 1 FROM users WHERE admission_status = 'active' AND is_admin = 1 AND telegram_id != ?",
                            (telegram_id,)).fetchone():
                raise ValueError("An active administrator already exists")
            conn.execute("INSERT INTO users (telegram_id) VALUES (?) ON CONFLICT(telegram_id) DO NOTHING", (telegram_id,))
        user = conn.execute("SELECT id, admission_status, is_admin, department_id FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
        if user is None:
            return False
        if department_id is None:
            department_id = user["department_id"]
        elif type(department_id) is not int or not 0 < department_id <= 2**63 - 1 or not conn.execute(
            "SELECT 1 FROM boards WHERE id = ? AND department_lead_id IS NOT NULL", (department_id,),
        ).fetchone():
            raise ValueError("Choose an existing department")
        role = int(admin or (status == "active" and user["is_admin"] == 1 and user["admission_status"] == "active"))
        if (user["admission_status"], user["is_admin"], user["department_id"]) != (status, role, department_id):
            conn.execute("UPDATE users SET admission_status = ?, is_admin = ?, department_id = ? WHERE id = ?",
                         (status, role, department_id, user["id"]))
            revoke_user_access(conn, user["id"])
            conn.execute("""INSERT INTO admission_events (user_id, previous_status, status, is_admin, department_id)
                            VALUES (?, ?, ?, ?, ?)""", (user["id"], user["admission_status"], status, role, department_id))
            audit_id = record_audit(conn, None, "employee.access", "user", user["id"], source="system",
                         old={"status": user["admission_status"], "is_admin": user["is_admin"], "legacy_department_id": user["department_id"]},
                         new={"status": status, "is_admin": role, "legacy_department_id": department_id})
            if status == "active" and user["admission_status"] != status:
                enqueue(conn, "admitted", {}, {user["id"]: {"admitted"}}, key=f"audit:{audit_id}")
        if status == "active":
            conn.execute("""INSERT INTO organization_members (org_id, user_id, role) VALUES (1, ?, ?)
                ON CONFLICT (org_id, user_id) DO UPDATE SET role = excluded.role
                    WHERE excluded.role = 'admin' OR ? != 'active'""",
                (user["id"], "admin" if role else "employee", user["admission_status"]))
        else:
            conn.execute("DELETE FROM organization_members WHERE org_id = 1 AND user_id = ?", (user["id"],))
        return True


def revoke_user_access(conn, user_id):
    conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (user_id,))
    conn.execute("UPDATE sessions SET revoked_at = unixepoch() WHERE user_id = ? AND revoked_at IS NULL", (user_id,))


def _digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()
