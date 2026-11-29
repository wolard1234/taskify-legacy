import os

from dotenv import load_dotenv

load_dotenv()

if __name__ == "__main__":
    bind = os.getenv("WEB_BIND", "127.0.0.1")
    port = int(os.getenv("PORT", "5000"))
    os.execvp("gunicorn", ["gunicorn", "--preload", "--bind", f"{bind}:{port}", "--threads", "4",
                          "--access-logfile", "-", "--access-logformat", "method=%(m)s status=%(s)s duration=%(L)s",
                          "run_web:app"])

from database.migrations import require_schema
from web.app import app

if not app.secret_key or len(app.secret_key) < 32:
    raise RuntimeError("Set FLASK_SECRET to a random value of at least 32 characters")
require_schema()
