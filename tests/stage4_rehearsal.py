"""Offline 012→013 rehearsal on a disposable volume; passed via stdin to both images."""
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
from services.comments import list_comments, write_comment
from services.scanning import scan_attachments
from web.app import app

mode = sys.argv[1]
base = Path("/data")
path = Path(db.DB_PATH)
body = b"Stage 4 synthetic attachment before migration\n"
assert path in {base / "taskify.db", base / "rollback" / "taskify.db"}
if mode == "baseline":
    assert not path.exists() and migrate()["version"] == 12
    owner, worker, outsider = [db.get_or_create_user(tg, "")["id"] for tg in range(98930, 98933)]
    for tg in range(98930, 98933):
        set_admission(tg, "active", admin=tg == 98930)
    board = db.add_board(owner, "Синтетическая закрытая доска")["id"]
    db.add_board_member(board, user_id=worker, role="viewer")
    task = db.add_task(owner, board, None, "До миграции 013", assignee_id=worker)["id"]
    comment = write_comment(worker, task_id=task, body="До миграции")['id']
    attachments = base / "attachments"
    with closing(FileStorage(stream=BytesIO(body), filename="before.txt", content_type="text/plain")) as file:
        attachment, = add_attachments(task, owner, files=[file], request_key="before", draft=False, root=attachments)
    with patch("services.scanning.scan_blob", return_value="ready"):
        assert scan_attachments()
    session, _ = redeem_challenge(issue_challenge(worker), "synthetic-rehearsal")
    (base / "fixture.json").write_text(json.dumps(dict(task=task, owner=owner, worker=worker, outsider=outsider,
                                                      comment=comment, attachment=attachment, session=session)))
    backup(base / "before", attachments)
    print("012: previous image, closed task, assignments, comment, file and session; pair saved.")
else:
    fixture = json.loads((base / "fixture.json").read_text())
    task, owner, worker, outsider = (fixture[key] for key in ("task", "owner", "worker", "outsider"))
    if mode == "upgrade":
        from services.deadlines import work_now
        from services.effort import task_effort, write_time

        before = sha256(path.read_bytes()).hexdigest()
        assert migrate(dry_run=True)["version"] == 13 and sha256(path.read_bytes()).hexdigest() == before
        assert migrate()["version"] == 13
        after = sha256(path.read_bytes()).hexdigest()
        assert migrate()["version"] == 13 and sha256(path.read_bytes()).hexdigest() == after
        assert task_effort(task, owner)["planned_minutes"] is None and resolve_session(fixture['session'])
        version = db.get_task(task, worker)["version"]
        write_time(worker, task_id=task, version=version, request_key="after", data={"work_date": work_now().date().isoformat(), "duration_minutes": 35})
        backup(base / "after", base / "attachments")
        restore(base / "after", base / "forward")
        restore(base / "before", base / "rollback")
        db.DB_PATH = base / "forward" / "taskify.db"
        attachments = base / "forward" / "attachments"
        assert task_effort(task, owner)["fact_minutes"] == 35
        print("013: dry-run and repeat unchanged; legacy plan NULL; forward restore preserves new fact.")
    else:
        assert mode == "rollback" and path == base / "rollback" / "taskify.db"
        attachments = base / "rollback" / "attachments"
    require_schema()
    with closing(db.get_connection()) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert app.test_client().get("/health/ready").json == {"status": "ready"}
    assert db.get_task(task, worker)["assignee_id"] == worker and db.get_task(task, outsider) is None
    assert list_comments(task, worker)['comments'][0]['id'] == fixture['comment']
    assert resolve_session(fixture['session']) is None
    with patch.dict("os.environ", ATTACHMENTS_PATH=str(attachments)):
        row, blob = access_attachment(fixture['attachment'], worker)
        with blob:
            assert row['sha256'] == sha256(body).hexdigest() and blob.read() == body
    print(f"{mode}: readiness, ACL, unchanged IDs, comments, revoked session, DELETE journal, file bytes and SHA-256.")
