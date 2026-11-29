import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from time import sleep, time

from dotenv import load_dotenv

load_dotenv()

from database.access import set_admission
from database.backup import backup, restore
from database.db import get_connection
from database.migrations import migrate, require_schema
from services.scanning import attachment_status, reconcile_attachments, scan_attachments
from settings import HEARTBEAT


def main():
    parser = argparse.ArgumentParser(description="Database and access operations")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate").add_argument("--dry-run", action="store_true")
    admissions = commands.add_parser("admissions")
    admissions.add_argument("--status", choices=("pending", "active", "disabled"), default="pending")
    for command in ("approve", "disable", "approve-admin"):
        admission = commands.add_parser(command)
        admission.add_argument("telegram_id", type=int)
        if command == "approve":
            admission.add_argument("--department-id", type=int, required=True)
    snapshot = commands.add_parser("backup")
    snapshot.add_argument("destination", type=Path)
    snapshot.add_argument("--attachments", type=Path, required=True)
    snapshot.add_argument("--writers-stopped", action="store_true", required=True)
    recover = commands.add_parser("restore")
    recover.add_argument("source", type=Path)
    recover.add_argument("destination", type=Path)
    commands.add_parser("bot-health")
    commands.add_parser("notifications").add_argument("--failed", action="store_true")
    commands.add_parser("retry-notification").add_argument("delivery_id", type=int)
    commands.add_parser("scan-attachments").add_argument("--watch", action="store_true")
    commands.add_parser("attachments-status")
    commands.add_parser("reconcile-attachments").add_argument("--writers-stopped", action="store_true", required=True)
    args = parser.parse_args()
    try:
        if args.command == "migrate":
            print(json.dumps(migrate(dry_run=args.dry_run)))
        elif args.command == "backup":
            backup(args.destination, args.attachments)
        elif args.command == "restore":
            restore(args.source, args.destination)
        else:
            require_schema()
            if args.command == "bot-health":
                if not HEARTBEAT.exists() or not 0 <= time() - HEARTBEAT.stat().st_mtime < 90:
                    raise RuntimeError("No recent successful Telegram poll")
            elif args.command == "notifications":
                with closing(get_connection()) as conn:
                    query = ("SELECT id, attempts, last_error FROM notification_deliveries WHERE status='undeliverable' ORDER BY id LIMIT 200"
                             if args.failed else "SELECT status, COUNT(*) AS count FROM notification_deliveries GROUP BY status")
                    print(json.dumps([dict(row) for row in conn.execute(query)]))
            elif args.command == "retry-notification":
                with closing(get_connection()) as conn, conn:
                    changed = conn.execute("""UPDATE notification_deliveries SET status='pending', attempts=0, last_error=NULL,
                        next_attempt_at=unixepoch() WHERE id=? AND status='undeliverable' RETURNING job_id""", (args.delivery_id,)).fetchone()
                    if not changed:
                        raise ValueError("Only undeliverable notifications can be retried")
                    conn.execute("UPDATE outbox_events SET status='queued' WHERE id=(SELECT outbox_id FROM notification_jobs WHERE id=?)", changed)
            elif args.command == "attachments-status":
                print(json.dumps(attachment_status()))
            elif args.command == "reconcile-attachments":
                print(json.dumps(reconcile_attachments()))
            elif args.command == "scan-attachments":
                while True:
                    if not scan_attachments():
                        if not args.watch:
                            break
                        sleep(3)
            elif args.command == "admissions":
                with closing(get_connection()) as conn:
                    for row in conn.execute("""SELECT telegram_id, username, full_name, department_id, is_admin
                        FROM users WHERE admission_status = ? AND telegram_id > 0 ORDER BY id""", (args.status,)):
                        print(json.dumps(dict(row), ensure_ascii=False))
            elif not set_admission(args.telegram_id, "disabled" if args.command == "disable" else "active",
                                   admin=args.command == "approve-admin", department_id=getattr(args, "department_id", None)):
                raise ValueError("Employee record not found")
    except (RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    except (OSError, sqlite3.Error) as error:
        parser.exit(1, f"Operation failed: {type(error).__name__}\n")


if __name__ == "__main__":
    main()
