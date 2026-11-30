import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from database import db
from database.access import CHALLENGE_SECONDS, SESSION_SECONDS, issue_challenge, redeem_challenge, resolve_session, set_admission
from database.migrations import migrate
from web.app import app


class AccessTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "access.sqlite"))
        self.enterContext(patch.dict(app.config, SECRET_KEY="synthetic-tests-only-" * 2, TESTING=True,
                                     SESSION_COOKIE_NAME="__Host-panel", SESSION_COOKIE_SECURE=True,
                                     PREFERRED_URL_SCHEME="https"))
        migrate()
        self.user = db.get_or_create_user(181, "employee")["id"]
        self.client = app.test_client()

    def login_form(self, path="/login"):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        return re.search(rb'name="csrf" value="([^"]+)"', response.data)[1].decode()

    def redeem(self, token, csrf):
        return self.client.post("/auth/redeem", data={"challenge": token, "csrf": csrf})

    def test_closed_admission_and_legacy_paths(self):
        csrf = self.login_form("/login?token=181&next=//outside.example")
        self.assertIsNone(issue_challenge(self.user))
        self.assertEqual(self.redeem("181", csrf).location, "/login?invalid=1")
        self.assertEqual(self.client.get("/api/boards").status_code, 401)
        for path in ("/dev-login", "/shared/synthetic", "/api/boards/1/share"):
            self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.get("/admin?token=admin").location, "/login")
        self.assertEqual(self.client.get("/set-lang/en?next=//outside.example").location, "/")
        self.assertEqual(self.client.get("/?board_id=42").location, "/login?next=/?board_id%3D42")
        self.assertTrue(set_admission(181, "active"))
        self.login_form("/login?token=181")
        self.assertEqual(self.client.get("/api/boards").status_code, 401)

    def test_get_does_not_consume_csrf_is_required_and_logout_revokes(self):
        set_admission(181, "active")
        board = db.add_board(self.user, "Synthetic board")["id"]
        challenge = issue_challenge(self.user, f"/?board_id={board}")
        csrf = self.login_form()
        self.assertEqual(self.redeem(challenge, "").status_code, 403)
        with closing(db.get_connection()) as conn:
            self.assertEqual(tuple(conn.execute("SELECT token_hash, consumed_at FROM login_challenges").fetchone()),
                             (sha256(challenge.encode()).hexdigest(), None))
        response = self.redeem(challenge, csrf)
        self.assertEqual((response.status_code, response.location), (303, f"/?board_id={board}"))
        cookie = response.headers["Set-Cookie"]
        for flag in ("__Host-panel=", "Secure", "HttpOnly", "SameSite=Lax", "Path=/"):
            self.assertIn(flag, cookie)
        self.assertNotIn(challenge, cookie)
        csrf = self.login_form()
        self.assertEqual(self.redeem(challenge, csrf).location, "/login?invalid=1")
        self.assertEqual(self.client.get(f"/?board_id={board}").status_code, 200)
        self.assertEqual(self.client.get("/?board_id=9999").status_code, 404)
        self.assertEqual(self.client.post("/api/boards", json={"name": "Denied"}).status_code, 403)
        self.assertEqual(self.client.get("/logout").status_code, 405)
        prior = self.client.get_cookie("__Host-panel").value
        self.assertEqual(self.client.post("/logout", data={"csrf": csrf}).status_code, 303)
        self.client.set_cookie("__Host-panel", prior)
        self.assertEqual(self.client.get("/api/boards").status_code, 401)

    def test_expiry_disable_and_critical_change_revoke(self):
        set_admission(181, "active")
        lead = db.get_or_create_user(182, "lead")["id"]
        set_admission(182, "active")
        board = db.add_board(lead, "Synthetic department")["id"]
        db.update_department(board, lead, lead, set())
        with patch("database.access.time", return_value=0):
            expired = issue_challenge(self.user)
        with patch("database.access.time", return_value=CHALLENGE_SECONDS):
            self.assertIsNone(redeem_challenge(expired, "synthetic-peer"))
            session, _ = redeem_challenge(issue_challenge(self.user), "synthetic-peer")
            self.assertEqual(resolve_session(session)["id"], self.user)
        with patch("database.access.time", return_value=CHALLENGE_SECONDS + SESSION_SECONDS):
            self.assertIsNone(resolve_session(session))
            session, _ = redeem_challenge(issue_challenge(self.user), "synthetic-peer")
            set_admission(181, "active", department_id=board)
            self.assertIsNone(resolve_session(session))
            session, _ = redeem_challenge(issue_challenge(self.user), "synthetic-peer")
            pending = issue_challenge(self.user)
            set_admission(181, "disabled")
            self.assertIsNone(resolve_session(session))
            self.assertIsNone(issue_challenge(self.user))
            set_admission(181, "active", department_id=board)
            self.assertIsNone(redeem_challenge(pending, "synthetic-peer"))
            self.assertIsNone(resolve_session(session))

    def test_atomic_redeem_and_rate_limits(self):
        set_admission(181, "active")
        with patch("database.access.time", return_value=1000):
            token = issue_challenge(self.user)
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(redeem_challenge, [token] * 8, ["synthetic-peer"] * 8))
            self.assertEqual(sum(result is not None for result in results), 1)
            for _ in range(4):
                self.assertIsNotNone(issue_challenge(self.user))
            self.assertIsNone(issue_challenge(self.user))
            csrf = self.login_form()
            for _ in range(30):
                self.assertEqual(self.redeem("wrong", csrf).status_code, 303)
            self.assertEqual(self.redeem("wrong", csrf).status_code, 429)

    def test_bootstrap_and_unsafe_stored_redirect(self):
        self.assertTrue(set_admission(181, "active", admin=True))
        self.assertTrue(set_admission(181, "active", admin=True))
        with self.assertRaisesRegex(ValueError, "already exists"):
            set_admission(182, "active", admin=True)
        self.assertEqual(self.redeem(issue_challenge(self.user, "//outside.example"), self.login_form()).location, "/")
        target = "/analytics?scope=team&from=2026-11-23&to=2026-11-29"
        with patch("web.app.BOT_USERNAME", "synthetic_bot"):
            login = app.test_client().get(target, follow_redirects=True)
            self.assertIn(b"https://t.me/synthetic_bot?start=web_report_2026-11-23_2026-11-29", login.data)
        self.assertEqual(self.redeem(issue_challenge(self.user, target), self.login_form()).location, target)
