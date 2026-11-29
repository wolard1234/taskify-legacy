import json
import shutil
import sqlite3
from contextlib import closing
from hashlib import file_digest
from pathlib import Path

from database.db import DB_PATH


def backup(destination: Path, attachments: Path):
    source = Path(DB_PATH).resolve()
    destination = destination.resolve()
    if not attachments.is_dir() or attachments.is_symlink() or destination.is_relative_to(attachments.resolve()):
        raise ValueError("Use an existing private attachment directory and a separate backup directory")
    _inventory(attachments)
    destination.mkdir(mode=0o700)
    db = destination / "taskify.db"
    db.touch(mode=0o600)
    with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as origin, closing(sqlite3.connect(db)) as copy:
        origin.backup(copy)
    shutil.copytree(attachments, destination / "attachments")
    manifest = _inventory(destination)
    with closing(sqlite3.connect(db)) as copy:
        _verify_db(copy, manifest)
    (destination / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")


def restore(source: Path, destination: Path):
    source = source.resolve()
    destination = destination.resolve()
    if destination.is_relative_to(source):
        raise ValueError("Restore into a new directory outside the backup")
    inventory = _inventory(source)
    manifest = source / "manifest.json"
    if "manifest.json" not in inventory or "taskify.db" not in inventory or not (source / "attachments").is_dir():
        raise ValueError("Incomplete backup")
    inventory.pop("manifest.json")
    if inventory != json.loads(manifest.read_text(encoding="utf-8")):
        raise ValueError("Backup verification failed")
    destination.mkdir(mode=0o700)
    db_path = destination / "taskify.db"
    shutil.copy2(source / "taskify.db", db_path)
    shutil.copytree(source / "attachments", destination / "attachments")
    if _inventory(destination) != inventory:
        raise ValueError("Restore verification failed")
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = ON")
        _verify_db(conn, inventory)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone():
            conn.execute("UPDATE sessions SET revoked_at = unixepoch() WHERE revoked_at IS NULL")
            conn.execute("DELETE FROM login_challenges")
            conn.execute("DELETE FROM login_attempts")


def _verify_db(conn, inventory):
    if [row[0] for row in conn.execute("PRAGMA integrity_check")] != ["ok"] or conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Backup database failed integrity checks")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attachments'").fetchone():
        for key, size, digest in conn.execute("SELECT storage_key,size_bytes,sha256 FROM attachments WHERE storage_key IS NOT NULL"):
            if inventory.get(f"attachments/{key}") != [size, digest]:
                raise ValueError("Attachment bytes do not match database metadata")


def _inventory(root: Path):
    inventory = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("Backup contains a link or unsupported filesystem entry")
        if path.is_file():
            with path.open("rb") as data:
                inventory[path.relative_to(root).as_posix()] = [path.stat().st_size, file_digest(data, "sha256").hexdigest()]
    return inventory
