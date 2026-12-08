from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
from werkzeug.test import EnvironBuilder

from database import db
from database.access import set_admission
from database.migrations import migrate
from services.avatars import MAX_PHOTO_BYTES, store_photo, thumbnail
from tests.support import sign_in
from web.app import app


class ProfilePhotoTests(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(db, "DB_PATH", directory / "photos.db"))
        self.enterContext(patch.dict(app.config, SECRET_KEY="synthetic-tests-only-" * 2))
        migrate()
        self.owner, self.worker, self.outsider = [db.get_or_create_user(tg, "test")["id"] for tg in (501, 502, 503)]
        for tg in (501, 502, 503):
            set_admission(tg, "active")
        self.client = app.test_client()
        self.path = f"/api/avatars/{self.worker}"
        sign_in(self.client, self.worker)
        self.csrf = self.client.environ_base.pop("HTTP_X_CSRF_TOKEN")

    @staticmethod
    def image(color):
        file = BytesIO()
        img = Image.new("RGB", (400, 300), color)
        exif = img.getexif()
        exif[0x010F] = "Synthetic metadata"
        img.save(file, "JPEG", exif=exif)
        file.seek(0)
        return file

    def upload(self, file, csrf=None):
        data = {"csrf": self.csrf if csrf is None else csrf, "action": "upload", "photo": (file, "test.jpg")}
        with closing(EnvironBuilder(path="/profile", method="POST", data=data)) as builder:
            environ = builder.get_environ()
            with closing(environ["wsgi.input"]):
                return self.client.open(environ)

    def test_priority_reset_and_sanitized_thumbnail(self):
        telegram = thumbnail(self.image("blue"))
        store_photo(self.worker, "telegram", telegram, "photo-v1")
        self.assertEqual(self.client.get(self.path).data, telegram)
        self.assertIn("Фото из Telegram", self.client.get("/profile").get_data(as_text=True))
        self.assertEqual(self.upload(self.image("red")).status_code, 303)
        response = self.client.get(self.path)
        self.assertNotEqual(response.data, telegram)
        self.assertEqual(response.content_type, "image/jpeg")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        with Image.open(BytesIO(response.data)) as image:
            self.assertEqual(image.size, (256, 256))
            self.assertFalse(image.getexif())
        self.assertIn("Фото профиля обновлено", self.client.get("/profile").get_data(as_text=True))
        self.assertEqual(self.client.post("/profile", data={"csrf": self.csrf, "action": "reset"}).status_code, 303)
        self.assertEqual(self.client.get(self.path).data, telegram)

    def test_invalid_uploads_keep_existing_photo_and_require_csrf(self):
        self.assertEqual(self.upload(self.image("blue")).status_code, 303)
        original = self.client.get(self.path).data
        self.assertEqual(self.upload(self.image("red"), csrf="bad").status_code, 403)
        self.assertEqual(self.upload(BytesIO(b"<svg></svg>")).status_code, 400)
        self.assertEqual(self.upload(BytesIO(b"x" * (MAX_PHOTO_BYTES + 1))).status_code, 413)
        self.assertEqual(self.upload(BytesIO(b"x" * (MAX_PHOTO_BYTES + 128 * 1024))).status_code, 413)
        self.assertEqual(self.client.get(self.path).data, original)

    def test_photo_requires_self_or_visible_assignment(self):
        store_photo(self.worker, "telegram", thumbnail(self.image("blue")), "v1")
        self.assertEqual(app.test_client().get(self.path).status_code, 401)
        board = db.add_board(self.owner, "Private board")["id"]
        db.add_board_member(board, user_id=self.worker, role="viewer")
        task = db.add_task(self.owner, board, None, "Photo access", assignee_id=self.worker)
        sign_in(self.client, self.outsider)
        self.assertEqual(self.client.get(self.path).status_code, 404)
        sign_in(self.client, self.owner)
        self.assertEqual(self.client.get(self.path).status_code, 200)
        self.assertEqual(self.client.get(f"/api/tasks/{task['id']}").json["assignees"][0]["avatar"]["url"], self.path)
        self.assertIn(f'src="{self.path}"', self.client.get(f"/?board_id={board}").get_data(as_text=True))
        set_admission(502, "disabled")
        self.assertEqual(self.client.get(self.path).status_code, 404)

    def test_sender_photo_requires_a_readable_task(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE users SET full_name='Анна Соколова', username=NULL WHERE id=?", (self.owner,))
        board = db.add_board(self.owner, "Private board")["id"]
        db.add_board_member(board, user_id=self.worker, role="viewer")
        task = db.add_task(self.owner, board, None, "No assignee")
        task_path = f"/api/tasks/{task['id']}"
        avatar_path = f"/api/avatars/{self.owner}"
        dto = self.client.get(task_path).json
        self.assertEqual(dto["sender_name"], "Анна Соколова")
        self.assertEqual(dto["sender_avatar"]["initials"], "АС")
        self.assertIsNone(dto["sender_avatar"]["url"])
        photo = thumbnail(self.image("blue"))
        store_photo(self.owner, "telegram", photo, "v1")
        dto = self.client.get(task_path).json
        self.assertEqual(dto["sender_avatar"]["url"], avatar_path)
        self.assertEqual(self.client.get(avatar_path).data, photo)
        self.assertIn(f'src="{avatar_path}"', self.client.get(f"/?board_id={board}").get_data(as_text=True))
        sign_in(self.client, self.outsider)
        self.assertEqual(self.client.get(task_path).status_code, 404)
        self.assertEqual(self.client.get(avatar_path).status_code, 404)
