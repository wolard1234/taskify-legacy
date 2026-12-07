CREATE TABLE profile_photos (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source TEXT NOT NULL CHECK (source IN ('telegram', 'upload')),
    remote_id TEXT NOT NULL DEFAULT '',
    content BLOB NOT NULL CHECK (length(content) BETWEEN 1 AND 262144),
    PRIMARY KEY (user_id, source)
) WITHOUT ROWID;
