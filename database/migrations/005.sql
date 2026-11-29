CREATE TABLE task_events (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    actor_id INTEGER REFERENCES users(id),
    source TEXT NOT NULL CHECK (source IN ('web', 'telegram', 'system')),
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    task_version INTEGER NOT NULL,
    correlation_id TEXT NOT NULL
);

INSERT INTO task_events (task_id, source, event_type, payload_json, task_version, correlation_id)
SELECT id, 'system', 'task.imported', json_object('changes', json_object()), version, 'import:' || id FROM tasks;

CREATE INDEX task_events_timeline ON task_events(task_id, id DESC);

CREATE TABLE audit_events (
    id INTEGER PRIMARY KEY,
    actor_id INTEGER REFERENCES users(id),
    source TEXT NOT NULL CHECK (source IN ('web', 'telegram', 'system')),
    event_type TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id INTEGER NOT NULL,
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    correlation_id TEXT NOT NULL
);

CREATE TABLE outbox_events (
    id INTEGER PRIMARY KEY,
    event_id INTEGER NOT NULL UNIQUE REFERENCES task_events(id) ON DELETE RESTRICT,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    status TEXT NOT NULL DEFAULT 'held',
    available_at INTEGER NOT NULL DEFAULT (unixepoch()),
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_until INTEGER,
    last_error TEXT
);

CREATE INDEX outbox_available ON outbox_events(status, available_at, id);

CREATE TRIGGER task_events_no_update BEFORE UPDATE ON task_events BEGIN
    SELECT RAISE(ABORT, 'Task history is append-only');
END;
CREATE TRIGGER task_events_no_delete BEFORE DELETE ON task_events BEGIN
    SELECT RAISE(ABORT, 'Task history is append-only');
END;
CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events BEGIN
    SELECT RAISE(ABORT, 'Audit is append-only');
END;
CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events BEGIN
    SELECT RAISE(ABORT, 'Audit is append-only');
END;
