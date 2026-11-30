"""Offline rehearsal, fed through stdin to the old/new images on a new synthetic volume."""
import json
import sys
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from werkzeug.datastructures import FileStorage

from database import db
from database.access import issue_challenge, redeem_challenge, resolve_session, set_admission
from database.backup import backup, restore
from database.migrations import migrate, require_schema
from services.attachments import access_attachment, add_attachments
from services.checklists import write_checklist
from services.comments import list_comments, write_comment
from services.organization import save_structure, set_board_scope
from services.scanning import scan_attachments
from web.app import app

mode = sys.argv[1]
base = Path("/data")
attachments = base / "attachments"
db_path = Path(db.DB_PATH)
assert db_path in {base / "taskify.db", base / "rollback" / "taskify.db"}
body = b"Stage 3 synthetic attachment\n"

if mode == "baseline":
    assert not db_path.exists()
    assert migrate()["version"] == 11
    owner, worker, outsider = [db.get_or_create_user(tg, "")["id"] for tg in range(98700, 98703)]
    for tg in range(98700, 98703):
        set_admission(tg, "active", admin=tg == 98700)
    source = db.add_board(owner, "ОПИ · Источник")["id"]
    destination = db.add_board(owner, "ОИКО · Маршрут")["id"]
    project = save_structure(owner, "projects", None, {"name": "Синтетический проект", "owner_id": owner})
    set_board_scope(owner, source, {"visibility": "private", "project_id": project})
    dept = save_structure(owner, "departments", None, {"name": "ОИКО", "routing_board_id": destination, "lead_id": worker})
    label = db.add_tag(owner, "Синтетическая сверка")["id"]
    task = db.add_task(owner, source, None, "Синтетический маршрут", target_department_id=dept, assignee_id=worker,
                       tag_ids=[label], deadline="2034-03-07")["id"]
    child = db.add_task(owner, destination, None, "Строки ОИКО", parent_task_id=task, parent_version=1)["id"]
    checklist = write_checklist(owner, "list.create", {"title": "Сверка", "version": 2}, task_id=task)["id"]
    comment = write_comment(worker, task_id=task, body="Синтетическая пометка")["id"]
    with closing(FileStorage(stream=BytesIO(body), filename="sample.txt", content_type="text/plain")) as blob:
        attachment, = add_attachments(task, owner, files=[blob], request_key="offline", draft=False, root=attachments)
    with patch("services.scanning.scan_blob", return_value="ready"):
        assert scan_attachments()
    token, _ = redeem_challenge(issue_challenge(worker), "synthetic-rehearsal")
    with closing(db.get_connection()) as conn, conn:
        conn.execute("UPDATE task_assignees SET assigned_at=NULL WHERE task_id=?", (task,))
    (base / "fixture.json").write_text(json.dumps(dict(task=task, child=child, checklist=checklist, comment=comment, attachment=attachment,
        owner=owner, worker=worker, outsider=outsider, project=project, dept=dept, source=source, destination=destination, label=label, token=token)))
    backup(base / "before", attachments)
    print("011 baseline: task, private route, tag, child, checklist, comment and verified file.")
else:
    fixture = json.loads((base / "fixture.json").read_text())
    if mode == "upgrade":
        original = sha256(db_path.read_bytes()).hexdigest()
        assert migrate(dry_run=True)["version"] == 12 and sha256(db_path.read_bytes()).hexdigest() == original
        assert migrate()["version"] == 12
        upgraded = sha256(db_path.read_bytes()).hexdigest()
        assert migrate()["version"] == 12 and sha256(db_path.read_bytes()).hexdigest() == upgraded
        with closing(db.get_connection()) as conn:
            assert conn.execute("SELECT setter_id,planned_start,deadline_revision FROM tasks WHERE id=?", (fixture['task'],)).fetchone()[:] == (None, None, 0)
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert resolve_session(fixture['token'])
        db.add_task(fixture['owner'], fixture['source'], None, "После обновления", assignee_id=fixture['owner'], planned_start="2034-03-04")
        backup(base / "after", attachments)
        restore(base / "after", base / "forward")
        restore(base / "before", base / "rollback")
        db.DB_PATH = base / "forward" / "taskify.db"
        attachments = base / "forward" / "attachments"
        print("011 → 012: read-only dry run, unchanged repeat, legacy NULL, DELETE journal, both pairs restored.")
    else:
        assert mode == "rollback"
        attachments = base / "rollback" / "attachments"
    require_schema()
    assert app.test_client().get("/health/ready").json == {"status": "ready"}
    task = db.get_task(fixture['task'], fixture['worker'])
    assert [task[key] for key in ('id', 'user_id', 'assignee_id', 'board_id', 'origin_board_id', 'origin_project_id', 'department_id')] == [
        fixture[key] for key in ('task', 'owner', 'worker', 'destination', 'source', 'project', 'dept')]
    assert not task['can_open_board'] and db.get_task(fixture['task'], fixture['outsider']) is None
    assert task['tags'][0]['id'] == fixture['label'] and task['deadline'] == "2034-03-07"
    with closing(db.get_connection()) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
        assert conn.execute("SELECT assigned_at FROM task_assignees WHERE task_id=?", (task['id'],)).fetchone()[0] is None
        assert conn.execute("SELECT parent_task_id FROM tasks WHERE id=?", (fixture['child'],)).fetchone()[0] == task['id']
        assert conn.execute("SELECT COUNT(*) FROM checklists WHERE id=? AND task_id=?", (fixture['checklist'], task['id'])).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == (3 if mode == "upgrade" else 2)
    assert list_comments(task['id'], fixture['worker'])['comments'][0]['id'] == fixture['comment']
    assert resolve_session(fixture['token']) is None
    with patch.dict("os.environ", ATTACHMENTS_PATH=str(attachments)):
        row, blob = access_attachment(fixture['attachment'], fixture['worker'])
        with blob:
            assert blob.read() == body and row['sha256'] == sha256(body).hexdigest()
    print(f"{mode}: schema opens, IDs, route, history relations, ACL, file SHA-256 and revoked session verified.")
