CREATE TABLE notification_jobs (
    id INTEGER PRIMARY KEY,
    outbox_id INTEGER UNIQUE REFERENCES outbox_events(id),
    dedupe_key TEXT UNIQUE,
    kind TEXT NOT NULL,
    context TEXT NOT NULL CHECK (json_valid(context)),
    CHECK (outbox_id IS NOT NULL OR dedupe_key IS NOT NULL)
);
CREATE TABLE notification_deliveries (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES notification_jobs(id),
    recipient_id INTEGER NOT NULL REFERENCES users(id),
    channel TEXT NOT NULL DEFAULT 'telegram' CHECK (channel = 'telegram'),
    reasons TEXT NOT NULL CHECK (json_valid(reasons)),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','processing','sent','undeliverable','suppressed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL DEFAULT (unixepoch()),
    lease_until INTEGER,
    sent_at INTEGER,
    telegram_message_id INTEGER,
    last_error TEXT,
    UNIQUE (job_id, recipient_id, channel)
);
CREATE INDEX notification_deliveries_ready ON notification_deliveries(status, next_attempt_at, lease_until, id);
CREATE TABLE notification_preferences (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    enabled TEXT NOT NULL CHECK (json_valid(enabled)),
    timezone TEXT NOT NULL,
    quiet_start TEXT,
    quiet_end TEXT,
    CHECK ((quiet_start IS NULL) = (quiet_end IS NULL))
);
CREATE TABLE task_subscribers (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, user_id)
);
