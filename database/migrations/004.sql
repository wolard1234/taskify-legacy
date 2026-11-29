ALTER TABLE columns ADD COLUMN is_done INTEGER NOT NULL DEFAULT 0 CHECK (is_done IN (0, 1));
UPDATE columns SET is_done = (key = 'done');

ALTER TABLE tasks ADD COLUMN version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0);
ALTER TABLE tasks ADD COLUMN updated_at TEXT;
ALTER TABLE tasks ADD COLUMN completed_at TEXT;
ALTER TABLE tasks ADD COLUMN archived_at TEXT;
ALTER TABLE tasks ADD COLUMN archived_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
CREATE INDEX tasks_board_archive_order ON tasks(board_id, archived_at, column_id, position, id);
CREATE INDEX tasks_assignee_archive ON tasks(assignee_id, archived_at, id);
