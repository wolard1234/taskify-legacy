ALTER TABLE tasks ADD COLUMN planned_start TEXT;
ALTER TABLE tasks ADD COLUMN setter_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE tasks ADD COLUMN deadline_revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE boards ADD COLUMN archived_at TEXT;
ALTER TABLE boards ADD COLUMN archived_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
CREATE INDEX tasks_setter ON tasks(setter_id, archived_at, id) WHERE setter_id IS NOT NULL;
