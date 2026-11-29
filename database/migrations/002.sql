ALTER TABLE users ADD COLUMN admission_status TEXT NOT NULL DEFAULT 'pending'
    CHECK (admission_status IN ('pending', 'active', 'disabled'));
ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1));
UPDATE boards SET share_token = NULL WHERE share_token IS NOT NULL;

CREATE TABLE login_challenges (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER,
    next_path TEXT NOT NULL
);
CREATE INDEX challenge_user_created ON login_challenges(user_id, created_at);
CREATE INDEX challenge_expiry ON login_challenges(expires_at);

CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL,
    revoked_at INTEGER
);
CREATE INDEX session_user ON sessions(user_id);
CREATE INDEX session_expiry ON sessions(expires_at);

CREATE TABLE login_attempts (
    bucket INTEGER NOT NULL,
    client_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    PRIMARY KEY (bucket, client_hash)
);

CREATE TABLE admission_events (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    previous_status TEXT NOT NULL,
    status TEXT NOT NULL,
    is_admin INTEGER NOT NULL,
    department_id INTEGER REFERENCES boards(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
