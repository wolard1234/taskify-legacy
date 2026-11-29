import os
from pathlib import Path
from urllib.parse import urlsplit

HEARTBEAT = Path(os.getenv("BOT_HEARTBEAT_PATH", "/tmp/bot-poll.heartbeat"))


def web_origin() -> str:
    url = os.environ.get("WEB_URL", "http://localhost:5000")
    parts = urlsplit(url)
    local = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    if (not parts.hostname or parts.username is not None or parts.password is not None
            or parts.path not in ("", "/") or parts.query or parts.fragment or (parts.scheme != "https" and not local)):
        raise RuntimeError("WEB_URL must be an HTTPS origin or a local loopback HTTP origin")
    return url.rstrip("/")
