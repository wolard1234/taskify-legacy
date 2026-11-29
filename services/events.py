import json
from uuid import uuid4


def record_task_event(conn, task_id, actor_id, source, kind, version, changes):
    event_id = conn.execute("""INSERT INTO task_events (task_id, actor_id, source, event_type,
        payload_json, task_version, correlation_id) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (task_id, actor_id, source, kind, json.dumps({"changes": changes}, ensure_ascii=False), version, uuid4().hex)).lastrowid
    conn.execute("INSERT INTO outbox_events (event_id, type, payload_json) VALUES (?, ?, ?)",
                 (event_id, kind, json.dumps({"task_id": task_id, "version": version})))


def record_audit(conn, actor_id, kind, resource_type, resource_id, *, old=None, new=None, source="web"):
    if old == new:
        return
    conn.execute("""INSERT INTO audit_events (actor_id, source, event_type, resource_type, resource_id,
        payload_json, correlation_id) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (actor_id, source, kind, resource_type, resource_id, json.dumps({"old": old, "new": new}, ensure_ascii=False), uuid4().hex))
