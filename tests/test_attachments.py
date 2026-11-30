import json
import os
import socket
from contextlib import closing, nullcontext
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image
from werkzeug.test import EnvironBuilder

from database import db
from database.access import set_admission
from database.backup import backup, restore
from database.migrations import migrate
from services.file_validation import MIME, OFFICE
from services.scanning import reconcile_attachments, scan_attachments, scan_blob
from tests.support import sign_in
from web.app import app


EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


class AttachmentTests(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        schema = directory / "taskify.db"
        self.root = directory / "attachments"
        self.root.mkdir(mode=0o700)
        self.enterContext(patch.object(db, "DB_PATH", schema))
        self.enterContext(patch("database.backup.DB_PATH", schema))
        self.enterContext(patch.dict(os.environ, ATTACHMENTS_PATH=str(self.root), ATTACHMENT_LINK_HOSTS="docs.example.test", CLAMD_SOCKET=""))
        self.enterContext(patch.dict(app.config, SECRET_KEY="synthetic-tests-only-" * 2))
        migrate()
        self.owner, self.worker, self.outsider = [db.get_or_create_user(tg, "")["id"] for tg in (92100, 92101, 92102)]
        for tg in (92100, 92101, 92102):
            set_admission(tg, "active")
        self.board = db.add_board(self.owner, "Закрытая")['id']
        db.add_board_member(self.board, user_id=self.worker, role="viewer")
        self.task = db.add_task(self.owner, self.board, None, "Образцы", assignee_id=self.worker)
        self.path = f"/api/tasks/{self.task['id']}"
        self.client = app.test_client()
        self.reader = app.test_client()
        sign_in(self.client, self.owner)
        sign_in(self.reader, self.worker)

    def upload(self, files, key="sample", draft=False):
        with closing(EnvironBuilder(path=self.path + "/attachments", method="POST", headers={"Idempotency-Key": key},
                data={"files": [(BytesIO(content), filename, mime) for filename, mime, content in files], "draft": "1" if draft else "0"})) as builder:
            environ = builder.get_environ()
            with closing(environ["wsgi.input"]):
                return self.client.open(environ)

    def test_all_formats_quarantine_protected_preview_download_and_paired_restore(self):
        fixtures = {"txt": b"Synthetic\n", "csv": b"column,value\nrow,1\n", "pdf": b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"}
        for extension, (document, kind) in OFFICE.items():
            buffer = BytesIO()
            with ZipFile(buffer, "w") as package:
                package.writestr("[Content_Types].xml", f'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                  f'<Override PartName="/{document}" ContentType="application/vnd.openxmlformats-officedocument.{kind}.main+xml"/></Types>')
                package.writestr("_rels/.rels", f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                  f'<Relationship Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="{document}"/></Relationships>')
                package.writestr(document, "<synthetic/>")
            fixtures[extension] = buffer.getvalue()
        for extension, fmt in (("png", "PNG"), ("jpg", "JPEG"), ("jpeg", "JPEG"), ("webp", "WEBP")):
            buffer = BytesIO()
            Image.new("RGB", (3, 3), "blue").save(buffer, format=fmt)
            fixtures[extension] = buffer.getvalue()
        files = [(f"Пример.{ext}", MIME[ext], content) for ext, content in fixtures.items()]
        uploaded = self.upload(files)
        self.assertEqual(uploaded.status_code, 201, uploaded.json)
        ids = uploaded.json["ids"]
        self.assertEqual(self.upload(files).json["ids"], ids)
        self.assertEqual(len(self.reader.get(self.path + "/attachments").json["attachments"]), len(MIME))
        self.assertEqual(self.reader.get(f"/api/attachments/{ids[0]}/download").status_code, 404)
        self.assertTrue(scan_attachments())
        self.assertEqual(self.reader.get(f"/api/attachments/{ids[0]}/download").status_code, 404)
        real_socket = os.getenv("TEST_CLAMD_SOCKET")
        if real_socket:
            rejected, = self.upload([("test.txt", "text/plain", EICAR)], key="eicar").json["ids"]
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE attachments SET scan_after=0")
        with patch.dict(os.environ, CLAMD_SOCKET=real_socket or ""), (
                nullcontext() if real_socket else patch("services.scanning.scan_blob", return_value="ready")):
            for _ in ids:
                self.assertTrue(scan_attachments())
            if real_socket:
                self.assertTrue(scan_attachments())
        if real_socket:
            rows = {row["id"]: row["status"] for row in self.reader.get(self.path + "/attachments").json["attachments"]}
            self.assertEqual(rows, {**dict.fromkeys(ids, "ready"), rejected: "rejected"})
            self.assertEqual(self.reader.get(f"/api/attachments/{rejected}/download").status_code, 404)
        for (name, mime, expected), value in zip(files, ids):
            with self.reader.get(f"/api/attachments/{value}/download") as response:
                self.assertEqual(response.get_data(), expected, name)
                self.assertEqual(response.mimetype, mime)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))
            if mime.startswith("image/"):
                with self.reader.get(f"/api/attachments/{value}/preview") as response:
                    self.assertEqual(response.get_data(), expected, name)
                    self.assertTrue(response.headers["Content-Disposition"].startswith("inline;"))
        self.assertEqual(self.reader.get(f"/api/attachments/{ids[0]}/preview").status_code, 404)
        self.assertEqual(app.test_client().get(f"/api/attachments/{ids[0]}/download").status_code, 401)
        sign_in(self.reader, self.outsider)
        self.assertEqual(self.reader.get(f"/api/attachments/{ids[0]}/download").status_code, 404)
        snapshot, restored = (self.root.parent / name for name in ("backup", "restored"))
        backup(snapshot, self.root)
        restore(snapshot, restored)
        with closing(db.get_connection()) as conn:
            key = conn.execute("SELECT storage_key FROM attachments WHERE id=?", (ids[0],)).fetchone()[0]
        self.assertEqual((restored / "attachments" / key).read_bytes(), fixtures["txt"])
        (self.root / key).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "match database metadata"):
            backup(self.root.parent / "bad-backup", self.root)
        self.assertEqual(self.client.delete(f"/api/attachments/{ids[-1]}").status_code, 204)
        self.assertEqual(self.client.get(f"/api/attachments/{ids[-1]}/download").status_code, 404)

    def test_draft_binding_replies_links_rejection_removal_and_reconciliation(self):
        file = [("report.txt", "text/plain", b"Text")]
        item, = self.upload(file, draft=True).json["ids"]
        self.assertEqual(self.reader.get(self.path + "/attachments").json["attachments"], [])
        self.assertEqual(self.reader.post(self.path + "/comments", json={"attachment_ids": [item]}).status_code, 400)
        self.assertEqual(self.client.post(self.path + "/comments", json={"attachment_ids": [item, item + 1]}).status_code, 400)
        first = self.client.post(self.path + "/comments", json={"attachment_ids": [item]}, headers={"Idempotency-Key": "comment-one"})
        self.assertEqual(first.status_code, 201)
        self.assertEqual(self.client.delete(f"/api/attachments/{item}?draft=1").status_code, 404)
        self.assertEqual(self.client.post(self.path + "/comments", json={"attachment_ids": [item]}, headers={"Idempotency-Key": "comment-one"}).json, first.json)
        comment_id = first.json["id"]
        self.assertEqual(self.reader.get(self.path + "/comments").json["comments"][0]["attachments"][0]["id"], item)
        for url in ("http://docs.example.test/x", "https://docs.example.test.evil.test/x", "https://name@docs.example.test/x"):
            self.assertEqual(self.client.post(self.path + "/attachments", json={"links": [url], "draft": True}, headers={"Idempotency-Key": "link"}).status_code, 400)
        link = self.client.post(self.path + "/attachments", json={"links": ["https://docs.example.test/report"], "draft": True}, headers={"Idempotency-Key": "link"}).json["ids"][0]
        reply = self.client.post(self.path + "/comments", json={"attachment_ids": [link], "parent_id": comment_id})
        self.assertEqual(reply.status_code, 201)
        with patch("services.scanning.scan_blob", return_value="rejected"):
            scan_attachments()
        self.assertEqual(self.reader.get(f"/api/attachments/{item}/download").status_code, 404)
        self.assertEqual(self.reader.delete(f"/api/attachments/{link}").status_code, 404)
        self.assertEqual(self.client.delete(f"/api/comments/{comment_id}", json={"version": 1}).status_code, 200)
        rows = self.reader.get(self.path + "/comments").json["comments"]
        self.assertEqual([row["attachments"] and row["attachments"][0]["id"] for row in rows], [link, []])
        draft = self.upload(file, key="expiry", draft=True).json["ids"][0]
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE attachments SET draft_until=1 WHERE id=?", (draft,))
        orphan = self.root / ("a" * 32)
        orphan.write_bytes(b"orphan")
        self.assertEqual(reconcile_attachments(), {"expired_drafts": 1, "removed_objects": 2})
        self.assertFalse(orphan.exists())
        self.assertEqual(self.upload(file, key="expiry", draft=True).status_code, 409)
        self.assertGreater(self.upload(file, key="new-draft", draft=True).json["ids"][0], draft)

    def test_format_limits_quota_and_write_failure(self):
        for value in (("../sample.txt", "text/plain", b"sample"), ("sample.txt", "image/png", b"sample"),
                      ("sample.png", "image/png", b"<svg />"), ("sample.docx", MIME["docx"], b"ZIP"),
                      ("sample.txt", "text/plain", b"a" * (20 * 1024**2 + 1))):
            self.assertEqual(self.upload([value]).status_code, 400)
        sample = [("report.txt", "text/plain", b"Text")]
        with patch.dict(os.environ, ATTACHMENT_QUOTA_BYTES="1"):
            self.assertEqual(self.upload(sample).status_code, 400)
        with patch("services.attachments.os.fsync", side_effect=OSError("synthetic")):
            self.assertEqual(self.upload(sample).status_code, 503)
        self.assertEqual(self.client.get(self.path + "/attachments").json["attachments"], [])
        self.assertEqual([path.name for path in self.root.iterdir()], [".upload-lock-0"])

    def test_composed_creation_is_atomic_and_idempotent(self):
        draft = {"title": "Составная задача", "board_id": self.board, "assignee_id": self.worker,
                 "estimates": {"people": [{"user_id": self.worker, "planned_minutes": 0}]},
                 "checklists": [{"title": "Готовность", "items": ["Проверить", "Согласовать"]}],
                 "subtasks": [{"title": "Дочерняя задача", "estimates": {"general_minutes": 90}}],
                 "links": ["https://docs.example.test/report"]}

        def submit(content=b"Synthetic note\n"):
            return self.client.post("/api/tasks", headers={"Idempotency-Key": "composed-task"},
                                    data={"task": json.dumps(draft), "files": (BytesIO(content), "note.txt", "text/plain")})

        tables = ("tasks", "checklists", "checklist_items", "attachments", "operation_requests", "task_events", "notification_jobs", "outbox_events")
        with closing(db.get_connection()) as conn:
            before = [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables]
        with patch.dict(os.environ, ATTACHMENT_QUOTA_BYTES="1"):
            self.assertEqual(submit().status_code, 400)
        with patch("services.attachments.os.fsync", side_effect=[None, OSError("synthetic directory sync failure")]):
            self.assertEqual(submit().status_code, 503)
        with closing(db.get_connection()) as conn:
            self.assertEqual([conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables], before)
        self.assertEqual([path.name for path in self.root.iterdir()], [".upload-lock-0"])
        response = submit()
        self.assertEqual(response.status_code, 201, response.json)
        task = response.json
        self.assertEqual(submit().json, task)
        self.assertEqual(submit(b"Other note\n").status_code, 409)
        self.assertEqual((task["subtask_total"], task["checklist_total"], task["planned_minutes"], task["rollup_planned_minutes"]), (1, 2, 0, 90))
        path = f"/api/tasks/{task['id']}"
        self.assertEqual({row["kind"]: row["status"] for row in self.client.get(path + "/attachments").json["attachments"]},
                         {"link": "ready", "file": "pending_scan"})
        self.assertEqual([row["title"] for row in self.client.get(path + "/subtasks").json["tasks"]], ["Дочерняя задача"])
        sign_in(self.reader, self.outsider)
        for suffix in ("", "/subtasks", "/checklists", "/attachments"):
            self.assertEqual(self.reader.get(path + suffix).status_code, 404)

    def test_scanner_protocol_blocks_safe_antivirus_sample(self):
        path = str(self.root.parent / "scanner.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as scanner:
            scanner.bind(path)
            scanner.listen()
            received = bytearray()

            def reply():
                client, _ = scanner.accept()
                with client:
                    while not received.endswith(b"\0\0\0\0"):
                        received.extend(client.recv(1024))
                    client.sendall(b"stream: Eicar-Test-Signature FOUND\0")

            server = Thread(target=reply, daemon=True)
            server.start()
            with patch.dict(os.environ, CLAMD_SOCKET=path):
                self.assertEqual(scan_blob(BytesIO(EICAR)), "rejected")
            server.join(2)
            self.assertEqual(received, b"zINSTREAM\0" + len(EICAR).to_bytes(4, "big") + EICAR + b"\0\0\0\0")
