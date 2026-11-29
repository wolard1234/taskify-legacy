CREATE TABLE attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    comment_id INTEGER REFERENCES comments(id),
    uploaded_by_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK (kind IN ('file','link')),
    storage_key TEXT UNIQUE,
    url TEXT,
    original_filename TEXT NOT NULL,
    mime TEXT,
    size_bytes INTEGER,
    sha256 TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending_scan','ready','rejected','deleted')),
    draft_until INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    deleted_at TEXT,
    scan_after INTEGER NOT NULL DEFAULT 0,
    scan_failures INTEGER NOT NULL DEFAULT 0,
    CHECK ((kind='file' AND storage_key IS NOT NULL AND url IS NULL AND size_bytes>0 AND sha256 IS NOT NULL AND mime IS NOT NULL)
        OR (kind='link' AND url IS NOT NULL AND storage_key IS NULL AND size_bytes IS NULL AND sha256 IS NULL AND mime IS NULL)),
    CHECK (draft_until IS NULL OR comment_id IS NULL)
);
CREATE INDEX attachments_task ON attachments(task_id, comment_id, id);
CREATE INDEX attachments_scan ON attachments(scan_after, id) WHERE status='pending_scan';
CREATE TRIGGER attachments_comment_insert BEFORE INSERT ON attachments WHEN NEW.comment_id IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM comments WHERE id=NEW.comment_id AND task_id=NEW.task_id)
    BEGIN SELECT RAISE(ABORT, 'Attachment comment must belong to its task'); END;
CREATE TRIGGER attachments_comment_update BEFORE UPDATE OF comment_id, task_id ON attachments WHEN NEW.comment_id IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM comments WHERE id=NEW.comment_id AND task_id=NEW.task_id)
    BEGIN SELECT RAISE(ABORT, 'Attachment comment must belong to its task'); END;
