import json
from uuid import uuid4

from services.notifications import enqueue, task_recipients


def record_task_event(conn, task_id, actor_id, source, kind, version, changes, *, context=None):
    event_id = conn.execute("""INSERT INTO task_events (task_id, actor_id, source, event_type,
        payload_json, task_version, correlation_id) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (task_id, actor_id, source, kind, json.dumps({"changes": changes}, ensure_ascii=False), version, uuid4().hex)).lastrowid
    context = {} if context is None else context
    recipients = task_recipients(conn, task_id, actor_id, kind, changes, context)
    outbox_id = conn.execute("INSERT INTO outbox_events (event_id,type,payload_json,status) VALUES (?, ?, ?, ?)",
        (event_id, kind, json.dumps({"task_id": task_id, "version": version}), "queued" if recipients else "ignored")).lastrowid
    enqueue(conn, kind, {"task_id": task_id, **context}, recipients, outbox_id=outbox_id)
    return event_id


def record_audit(conn, actor_id, kind, resource_type, resource_id, *, old=None, new=None, source="web"):
    if old == new:
        return
    return conn.execute("""INSERT INTO audit_events (actor_id, source, event_type, resource_type, resource_id,
        payload_json, correlation_id) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (actor_id, source, kind, resource_type, resource_id, json.dumps({"old": old, "new": new}, ensure_ascii=False), uuid4().hex)).lastrowid
