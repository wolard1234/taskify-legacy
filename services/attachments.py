import json
import os
import re
import stat
from contextlib import ExitStack, closing, contextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

from database.db import TaskConflict, get_connection
from services.events import record_task_event
from services.file_validation import validate_file
from services.notifications import TASK_SCOPE
from services.permissions import BOARD_EDIT, TASK_COLLAB


MAX_BYTES = 20 * 1024**2
MAX_ITEMS = 10
SECURE_OPEN = os.O_NOFOLLOW | os.O_NONBLOCK
ATTACHMENT_ROWS = """SELECT a.id,a.comment_id,a.kind,a.original_filename,a.mime,a.size_bytes,a.status,a.created_at,a.url,
    COALESCE(NULLIF(u.full_name,''),NULLIF(u.username,''),'#' || u.id) AS author,
    a.uploaded_by_id=? AS own FROM attachments a JOIN users u ON u.id=a.uploaded_by_id"""


def storage_root():
    path = Path(os.environ.get("ATTACHMENTS_PATH", "/data/attachments"))
    if (not path.is_absolute() or path.resolve() != path or not path.is_dir() or path.stat().st_mode & 0o077
            or path.is_relative_to(Path(__file__).resolve().parents[1] / "web")):
        raise OSError("Private attachments directory required")
    return path


def open_blob(root, key):
    if not re.fullmatch(r"[0-9a-f]{32}", key):
        raise ValueError("Invalid storage key")
    fd = os.open(root / key, os.O_RDONLY | SECURE_OPEN)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("Storage object is not a regular file")
    return os.fdopen(fd, "rb")


def attachment_event(conn, task_id, actor_id, kind, rows):
    version = conn.execute("UPDATE tasks SET version=version+1, updated_at=datetime('now') WHERE id=? RETURNING version", (task_id,)).fetchone()[0]
    added = kind == "attachment.added"
    metadata = [{key: row[key] for key in ("id", "kind")} for row in rows]
    record_task_event(conn, task_id, actor_id, "web", kind, version, {
        "attachments": {"old": None if added else metadata, "new": metadata if added else None},
    }, context={"attachment_ids": [row["id"] for row in rows]} if added else None)


@contextmanager
def upload_slot():
    root = storage_root()
    slots = int(os.getenv("ATTACHMENT_UPLOAD_SLOTS", "2"))
    if not 1 <= slots <= 16:
        raise OSError("Invalid upload concurrency")
    for slot in range(slots):
        fd = os.open(root / f".upload-lock-{slot}", os.O_CREAT | os.O_RDWR | SECURE_OPEN, 0o600)
        try:
            try:
                flock(fd, LOCK_EX | LOCK_NB)
            except BlockingIOError:
                continue
            yield root
            return
        finally:
            os.close(fd)
    raise BlockingIOError("Upload slots are busy")


def add_attachments(task_id, actor_id, *, files=(), links=(), draft, request_key, root=None):
    if not 1 <= len(files) + len(links) <= MAX_ITEMS:
        raise ValueError("Attach between 1 and 10 items")
    with closing(get_connection()) as conn:
        if not conn.execute("SELECT 1 " + TASK_SCOPE + f" AND t.id=? AND {TASK_COLLAB}", (actor_id, task_id)).fetchone():
            return None
    metadata = []
    allowed_hosts = {host.strip().lower() for host in os.getenv("ATTACHMENT_LINK_HOSTS", "").split(",") if host.strip()}
    for url in links:
        if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in url):
            raise ValueError("Invalid link")
        host = urlsplit(url)
        if (host.scheme != "https" or not host.hostname or host.hostname not in allowed_hosts or
                host.username is not None or host.password is not None or host.port not in (None, 443)):
            raise ValueError("Use an allowed corporate HTTPS link")
        metadata.append(("link", host.hostname, None, None, None, url))
    with ExitStack() as cleanup:
        staged = []
        if files:
            for file in files:
                filename = file.filename
                if (not filename or filename.startswith(".") or len(filename.encode()) > 240
                        or re.search(r"[\x00-\x1f\x7f/\\:\u202a-\u202e\u2066-\u2069]", filename)):
                    raise ValueError("Invalid filename")
                with NamedTemporaryFile(dir=root, prefix=".upload-", delete=False) as output:
                    path = Path(output.name)
                    cleanup.callback(path.unlink, missing_ok=True)
                    digest, size = sha256(), 0
                    for chunk in iter(lambda: file.stream.read(64 * 1024), b""):
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise ValueError("File exceeds 20 MiB")
                        digest.update(chunk)
                        output.write(chunk)
                    if not size:
                        raise ValueError("Empty file")
                    output.flush()
                    os.fsync(output.fileno())
                mime = validate_file(path, filename, file.mimetype or "application/octet-stream")
                metadata.append(("file", filename, mime, size, digest.hexdigest(), None))
                staged.append(path)
        payload = sha256(json.dumps((task_id, draft, metadata)).encode()).hexdigest()
        moved = []
        try:
            with closing(get_connection()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute("SELECT 1 " + TASK_SCOPE + f" AND t.id=? AND {TASK_COLLAB}", (actor_id, task_id)).fetchone():
                    return None
                receipt = conn.execute("""SELECT payload_hash,response_json FROM operation_requests
                    WHERE actor_id=? AND operation='attachment.add' AND request_key=?""", (actor_id, request_key)).fetchone()
                if receipt:
                    if receipt["payload_hash"] != payload:
                        raise TaskConflict("Idempotency key already used with different data")
                    ids = json.loads(receipt["response_json"])
                    if draft and conn.execute("""SELECT COUNT(*) FROM attachments WHERE id IN (SELECT value FROM json_each(?))
                            AND status!='deleted' AND (draft_until IS NULL OR draft_until>unixepoch())""", (receipt["response_json"],)).fetchone()[0] != len(ids):
                        raise TaskConflict("Attachment draft expired")
                    return ids
                if files:
                    used = conn.execute("SELECT COALESCE(SUM(size_bytes),0) FROM attachments WHERE storage_key IS NOT NULL").fetchone()[0]
                    if used + sum(item[3] for item in metadata if item[0] == "file") > int(os.getenv("ATTACHMENT_QUOTA_BYTES", str(10 * 1024**3))):
                        raise ValueError("Attachment storage quota reached")
                expiry = int(time()) + 86400 if draft else None
                rows = []
                for kind, name, mime, size, digest, url in metadata:
                    key = uuid4().hex if kind == "file" else None
                    if key:
                        target = root / key
                        os.link(staged.pop(0), target, follow_symlinks=False)
                        moved.append(target)
                    row = conn.execute("""INSERT INTO attachments(task_id,uploaded_by_id,kind,storage_key,url,original_filename,mime,
                        size_bytes,sha256,status,draft_until) VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id,kind""",
                        (task_id, actor_id, kind, key, url, name, mime, size, digest, "pending_scan" if key else "ready", expiry)).fetchone()
                    rows.append(dict(row))
                if moved:
                    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                if not draft:
                    attachment_event(conn, task_id, actor_id, "attachment.added", rows)
                ids = [row["id"] for row in rows]
                conn.execute("INSERT INTO operation_requests(actor_id,operation,request_key,payload_hash,resource_id,response_json) VALUES (?,?,?,?,?,?)",
                             (actor_id, "attachment.add", request_key, payload, task_id, json.dumps(ids)))
            return ids
        except Exception:
            for path in moved:
                path.unlink(missing_ok=True)
            raise


def list_attachments(task_id, actor_id, *, comment_id=None):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        scope = conn.execute(f"SELECT {BOARD_EDIT} AS editor, t.archived_at " + TASK_SCOPE + " AND t.id=?", (actor_id, task_id)).fetchone()
        if scope is None:
            return None
        rows = conn.execute(ATTACHMENT_ROWS + """ WHERE a.task_id=? AND a.comment_id IS ? AND a.draft_until IS NULL
            AND a.status!='deleted' AND (a.comment_id IS NULL OR EXISTS (SELECT 1 FROM comments WHERE id=a.comment_id AND deleted_at IS NULL))
            ORDER BY a.id DESC""", (actor_id, task_id, comment_id)).fetchall()
        return [{**row, "can_remove": not scope["archived_at"] and bool(row["own"] or scope["editor"])} for row in rows]


def access_attachment(attachment_id, actor_id, *, preview=False, delete=False, draft_only=False):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE" if delete else "BEGIN")
        row = conn.execute("SELECT * FROM attachments WHERE id=? AND status!='deleted'", (attachment_id,)).fetchone()
        if row is None or draft_only and row["draft_until"] is None:
            return None
        scope = conn.execute(f"SELECT {BOARD_EDIT} AS editor,t.archived_at " + TASK_SCOPE + " AND t.id=?", (actor_id, row["task_id"])).fetchone()
        if scope is None or (row["comment_id"] is not None and not conn.execute(
                "SELECT 1 FROM comments WHERE id=? AND deleted_at IS NULL", (row["comment_id"],)).fetchone()):
            return None
        owned = row["uploaded_by_id"] == actor_id
        if delete:
            if scope["archived_at"] or not (owned or row["draft_until"] is None and scope["editor"]):
                return None
            conn.execute("UPDATE attachments SET status='deleted',deleted_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?", (attachment_id,))
            if row["draft_until"] is None:
                attachment_event(conn, row["task_id"], actor_id, "attachment.removed", [row])
            return True
        if (row["draft_until"] is not None or row["status"] != "ready" or row["kind"] != "file"
                or preview and row["mime"] not in ("image/png", "image/jpeg", "image/webp")):
            return None
        blob = open_blob(storage_root(), row["storage_key"])
        if os.fstat(blob.fileno()).st_size != row["size_bytes"]:
            blob.close()
            raise OSError("Attachment size differs from metadata")
        return row, blob
