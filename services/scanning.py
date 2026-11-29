import os
import re
import socket
import struct
from contextlib import closing
from hashlib import file_digest
from shutil import disk_usage
from time import monotonic, time

from database.db import get_connection
from services.attachments import open_blob, storage_root


def scan_attachments():
    root = storage_root()
    now = int(time())
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""UPDATE attachments SET scan_after=? WHERE id=(SELECT id FROM attachments
            WHERE status='pending_scan' AND scan_after<=? AND (draft_until IS NULL OR draft_until>?)
            ORDER BY scan_after,id LIMIT 1) RETURNING id,storage_key,sha256,scan_failures""", (now + 90, now, now)).fetchone()
    if row is None:
        return False
    status = "pending_scan"
    try:
        with open_blob(root, row["storage_key"]) as blob:
            if file_digest(blob, "sha256").hexdigest() != row["sha256"]:
                status = "rejected"
            else:
                blob.seek(0)
                status = scan_blob(blob)
    except (OSError, ValueError):
        pass
    backoff = min(3600, 30 * 2**min(row["scan_failures"], 7))
    with closing(get_connection()) as conn, conn:
        conn.execute("""UPDATE attachments SET status=?,scan_after=?,scan_failures=scan_failures+?
            WHERE id=? AND status='pending_scan' AND scan_after=?""",
            (status, int(time()) + backoff, int(status == "pending_scan"), row["id"], now + 90))
    return True


def scan_blob(blob):
    path = os.environ.get("CLAMD_SOCKET")
    if not path:
        return "pending_scan"
    deadline = monotonic() + 45
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as scanner:
        scanner.settimeout(5)
        scanner.connect(path)
        scanner.sendall(b"zINSTREAM\0")
        for chunk in iter(lambda: blob.read(64 * 1024), b""):
            scanner.settimeout(max(0.001, deadline - monotonic()))
            scanner.sendall(struct.pack("!I", len(chunk)) + chunk)
        scanner.sendall(b"\0\0\0\0")
        response = b""
        while b"\0" not in response and len(response) < 4096:
            scanner.settimeout(max(0.001, deadline - monotonic()))
            chunk = scanner.recv(1024)
            if not chunk:
                break
            response += chunk
    if response == b"stream: OK\0":
        return "ready"
    if response.startswith(b"stream: ") and response.endswith(b" FOUND\0"):
        return "rejected"
    return "pending_scan"


def attachment_status():
    with closing(get_connection()) as conn:
        return {"free_bytes": disk_usage(storage_root()).free, "attachments": [dict(row) for row in conn.execute(
            "SELECT status,COUNT(*) AS count,SUM(CASE WHEN scan_failures>0 THEN 1 ELSE 0 END) AS scan_errors FROM attachments GROUP BY status")]}


def reconcile_attachments():
    root = storage_root()
    now = int(time())
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        expired = conn.execute("""DELETE FROM attachments WHERE draft_until<=? RETURNING storage_key""", (now,)).fetchall()
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        keys = {row[0] for row in conn.execute("SELECT storage_key FROM attachments WHERE storage_key IS NOT NULL")}
        removed = 0
        for path in root.iterdir():
            if (re.fullmatch(r"[0-9a-f]{32}", path.name) and path.name not in keys
                    or re.fullmatch(r"\.upload-[0-9a-z_]+", path.name) and path.lstat().st_mtime < now - 86400):
                path.unlink()
                removed += 1
    return {"expired_drafts": len(expired), "removed_objects": removed}
