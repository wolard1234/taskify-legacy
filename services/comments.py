import json
import re
from contextlib import closing
from hashlib import sha256

from database.db import TaskConflict, get_connection
from services.attachments import ATTACHMENT_ROWS, MAX_ITEMS
from services.events import record_task_event
from services.notifications import TASK_SCOPE
from services.permissions import BOARD_EDIT, COMMENT_COUNT, TASK_COLLAB, UNREAD_COMMENTS


COMMENT_ROWS = """SELECT cm.id, cm.task_id, cm.author_id, cm.parent_id, cm.created_at, cm.edited_at, cm.deleted_at, cm.version,
        CASE WHEN cm.deleted_at IS NULL THEN cm.body END AS body,
        COALESCE(NULLIF(u.full_name,''), NULLIF(u.username,''), '#' || u.id) AS author,
        COALESCE(NULLIF(p.full_name,''), NULLIF(p.username,''), '#' || p.id) AS parent_author,
        CASE WHEN parent.deleted_at IS NULL THEN substr(parent.body, 1, 120) END AS parent_excerpt,
        cm.deleted_at IS NULL AND cm.author_id!=? AND r.comment_id IS NULL AS unread,
        (SELECT json_group_array(json_object('id', m.id, 'name', COALESCE(NULLIF(m.full_name,''), NULLIF(m.username,''), '#' || m.id)))
            FROM comment_mentions x JOIN users m ON m.id=x.user_id WHERE x.comment_id=cm.id) AS mentions_json
        FROM comments cm JOIN users u ON u.id=cm.author_id LEFT JOIN comments parent ON parent.id=cm.parent_id
        LEFT JOIN users p ON p.id=parent.author_id LEFT JOIN task_comment_reads r ON r.comment_id=cm.id AND r.user_id=?"""


def list_comments(task_id, actor_id, *, cursor=None, limit=20):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        scope = conn.execute(f"SELECT {TASK_COLLAB} AS can_comment, {COMMENT_COUNT} AS comment_count, {UNREAD_COMMENTS} AS unread, "
                             f"{BOARD_EDIT} AS editor,t.archived_at " + TASK_SCOPE + " AND t.id=?", (actor_id, task_id)).fetchone()
        if scope is None:
            return None
        rows = conn.execute(COMMENT_ROWS + " WHERE cm.task_id=? AND (? IS NULL OR cm.id<?) ORDER BY cm.id DESC LIMIT ?",
                            (actor_id, actor_id, task_id, cursor, cursor, limit + 1)).fetchall()
        attachments = {}
        for row in conn.execute(ATTACHMENT_ROWS + " WHERE a.comment_id IN (SELECT value FROM json_each(?)) AND a.status!='deleted' ORDER BY a.id",
                                (actor_id, json.dumps([r["id"] for r in rows[:limit] if not r["deleted_at"]]))):
            attachments.setdefault(row["comment_id"], []).append({**row, "can_remove": not scope["archived_at"] and bool(row["own"] or scope["editor"])})
        return {"can_comment": scope["can_comment"], "comment_count": scope["comment_count"], "unread": scope["unread"], "comments": [
                    {**{key: row[key] for key in row.keys() if key != "mentions_json"}, "attachments": attachments.get(row["id"], []),
                     "mentions": json.loads(row["mentions_json"]) if not row["deleted_at"] else []} for row in rows[:limit]],
                "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None}


def mark_comments_read(task_id, actor_id, ids):
    if not isinstance(ids, list) or len(ids) > 100 or any(type(value) is not int or not 0 < value < 2**63 for value in ids):
        raise ValueError("Invalid comment IDs")
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 " + TASK_SCOPE + " AND t.id=?", (actor_id, task_id)).fetchone():
            return None
        conn.executemany("""INSERT OR IGNORE INTO task_comment_reads SELECT ?, id FROM comments
            WHERE task_id=? AND id=? AND author_id!=? AND deleted_at IS NULL""", ((actor_id, task_id, value, actor_id) for value in set(ids)))
        return conn.execute(f"SELECT {UNREAD_COMMENTS} " + TASK_SCOPE + " AND t.id=?", (actor_id, task_id)).fetchone()[0]


def mention_candidates(task_id, actor_id, query):
    if not isinstance(query, str) or len(query) > 120:
        raise ValueError("Invalid search")
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 " + TASK_SCOPE + f" AND t.id=? AND {TASK_COLLAB}", (actor_id, task_id)).fetchone():
            return None
        conn.create_function("casefold", 1, str.casefold, deterministic=True)
        candidate_scope = TASK_SCOPE.replace("actor.id = ?", "actor.id = u.id")
        rows = conn.execute(f"""SELECT u.id, COALESCE(NULLIF(u.full_name,''), NULLIF(u.username,''),'#' || u.id) AS name, u.username
            FROM users u WHERE u.admission_status='active' AND (instr(casefold(u.full_name),?) > 0 OR instr(casefold(COALESCE(u.username,'')),?) > 0)
            AND EXISTS (SELECT 1 FROM organization_members m WHERE m.user_id=u.id AND m.org_id=1)
            AND EXISTS (SELECT 1 {candidate_scope} AND t.id=?) ORDER BY name, u.id LIMIT 12""",
            (query.casefold(), query.casefold(), task_id)).fetchall()
        return [dict(row) for row in rows]


def write_comment(actor_id, *, task_id=None, comment_id=None, parent_id=None, body="", mentions=None,
                  version=None, delete=False, source="web", request_key=None, attachment_ids=()):
    if not isinstance(body, str) or len(body) > 4000:
        raise ValueError("Comment must contain at most 4000 characters")
    if (not isinstance(attachment_ids, (list, tuple)) or len(attachment_ids) > MAX_ITEMS
            or any(type(value) is not int or not 0 < value < 2**63 for value in attachment_ids)):
        raise ValueError("Invalid attachments")
    attachment_ids = sorted(set(attachment_ids))
    if mentions is None:
        mentions = []
    if not isinstance(mentions, list) or len(mentions) > 30 or any(type(user) is not int or not 0 < user < 2**63 for user in mentions):
        raise ValueError("Invalid mentions")
    if parent_id is not None and (type(parent_id) is not int or not 0 < parent_id < 2**63):
        raise ValueError("Invalid parent comment")
    body = body.strip()
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if comment_id is not None:
            existing = conn.execute("SELECT * FROM comments WHERE id=?", (comment_id,)).fetchone()
            if not existing or existing["author_id"] != actor_id:
                return None
            task_id = existing["task_id"]
        scope = conn.execute("SELECT 1 " + TASK_SCOPE + f" AND t.id=? AND {TASK_COLLAB}", (actor_id, task_id)).fetchone()
        if not scope:
            return None
        if comment_id is None and request_key is not None:
            operation = f"{source}:comment.create"
            payload_data = (task_id, parent_id, body, sorted(set(mentions)))
            payload = sha256(json.dumps((*payload_data, attachment_ids) if attachment_ids else payload_data).encode()).hexdigest()
            receipt = conn.execute("SELECT payload_hash,response_json FROM operation_requests WHERE actor_id=? AND operation=? AND request_key=?",
                                   (actor_id, operation, request_key)).fetchone()
            if receipt:
                if receipt["payload_hash"] != payload:
                    raise TaskConflict("Idempotency key already used with different data")
                return json.loads(receipt["response_json"])
        drafts = conn.execute("""SELECT id,kind FROM attachments WHERE id IN (SELECT value FROM json_each(?))
            AND task_id=? AND uploaded_by_id=? AND draft_until>unixepoch() AND status IN ('pending_scan','ready')""",
            (json.dumps(attachment_ids), task_id, actor_id)).fetchall() if attachment_ids else []
        if len(drafts) != len(attachment_ids):
            raise ValueError("Attachment draft unavailable")
        if not body and not delete and not drafts and not conn.execute("SELECT 1 FROM attachments WHERE comment_id=? AND status IN ('pending_scan','ready')", (comment_id,)).fetchone():
            raise ValueError("Enter comment text or add an attachment")
        reply_to = []
        if parent_id is not None:
            parent = conn.execute("SELECT author_id FROM comments WHERE id=? AND task_id=? AND parent_id IS NULL AND deleted_at IS NULL",
                                  (parent_id, task_id)).fetchone()
            if parent is None:
                raise ValueError("Parent comment unavailable")
            reply_to = [parent["author_id"]]
        if source == "telegram" and not delete:
            conn.create_function("casefold", 1, str.casefold, deterministic=True)
            for token in re.finditer(r"(?<![\w@])@(?:\{([^{}\n]{1,120})\}|([\w]{1,64}))", body):
                name = token.group(1) or token.group(2)
                matches = conn.execute("""SELECT u.id FROM users u WHERE u.admission_status='active'
                    AND (casefold(u.full_name)=? OR casefold(COALESCE(u.username,''))=?) AND EXISTS (SELECT 1 """ +
                    TASK_SCOPE.replace("actor.id = ?", "actor.id = u.id") + " AND t.id=?) LIMIT 2", (name.casefold(), name.casefold(), task_id)).fetchall()
                if len(matches) != 1:
                    raise ValueError("Mention unavailable or ambiguous. Use @{Full name} or choose the person on the web.")
                mentions.append(matches[0][0])
        requested = set(mentions) if not delete else set()
        if len(requested) > 30:
            raise ValueError("Too many mentions")
        old_mentions = {r[0] for r in conn.execute("SELECT user_id FROM comment_mentions WHERE comment_id=?", (comment_id,))} if comment_id else set()
        for recipient in requested - old_mentions:
            if not conn.execute("SELECT 1 " + TASK_SCOPE + " AND t.id=? AND EXISTS (SELECT 1 FROM organization_members WHERE user_id=actor.id AND org_id=1)",
                                (recipient, task_id)).fetchone():
                raise ValueError("Mention unavailable")
        new = comment_id is None
        if new:
            comment_id = conn.execute("INSERT INTO comments(task_id,author_id,parent_id,body) VALUES (?,?,?,?)",
                                      (task_id, actor_id, parent_id, body)).lastrowid
            result = {"id": comment_id, "version": 1}
        else:
            if existing["version"] != version or existing["deleted_at"]:
                raise TaskConflict("Comment changed. Reload it before saving.")
            if not delete and existing["body"] == body and requested == old_mentions and not drafts:
                return {"id": comment_id, "version": version}
            stamp = "deleted_at" if delete else "edited_at"
            conn.execute(f"UPDATE comments SET body=?, {stamp}=strftime('%Y-%m-%dT%H:%M:%fZ','now'), version=version+1 WHERE id=?",
                         ("" if delete else body, comment_id))
            result = {"id": comment_id, "version": version + 1}
        conn.execute("DELETE FROM comment_mentions WHERE comment_id=?", (comment_id,))
        conn.executemany("INSERT INTO comment_mentions VALUES (?,?)", ((comment_id, recipient) for recipient in sorted(requested)))
        removed = []
        if delete:
            removed = [dict(row) for row in conn.execute("""UPDATE attachments SET status='deleted',deleted_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE comment_id=? AND status!='deleted' RETURNING id,kind""", (comment_id,))]
        elif drafts:
            conn.executemany("UPDATE attachments SET comment_id=?,draft_until=NULL WHERE id=?", ((comment_id, row["id"]) for row in drafts))
        task_version = conn.execute("UPDATE tasks SET version=version+1, updated_at=datetime('now') WHERE id=? RETURNING version", (task_id,)).fetchone()[0]
        kind = "created" if new else "deleted" if delete else "updated"
        changes = {
            "comment": {"old": None if new else {"id": comment_id, "version": version}, "new": None if delete else result},
            "mentions": {"old": sorted(old_mentions), "new": sorted(requested)},
        }
        if drafts or removed:
            changes["attachments"] = {"old": removed, "new": [dict(row) for row in drafts]}
        record_task_event(conn, task_id, actor_id, source, f"comment.{kind}", task_version, changes,
                          context={"comment_id": comment_id, "mentioned": sorted(requested - old_mentions),
                                   "reply_to": reply_to, "attachment_ids": attachment_ids})
        if new and request_key is not None:
            conn.execute("INSERT INTO operation_requests(actor_id,operation,request_key,payload_hash,resource_id,response_json) VALUES (?,?,?,?,?,?)",
                         (actor_id, operation, request_key, payload, comment_id, json.dumps(result)))
        return result
