ALTER TABLE tasks ADD COLUMN parent_task_id INTEGER REFERENCES tasks(id) ON DELETE RESTRICT;
CREATE INDEX tasks_parent ON tasks(parent_task_id, id) WHERE parent_task_id IS NOT NULL;

CREATE TRIGGER tasks_parent_insert BEFORE INSERT ON tasks WHEN NEW.parent_task_id IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM tasks p WHERE p.id=NEW.parent_task_id AND p.id IS NOT NEW.id
        AND p.parent_task_id IS NULL AND p.board_id=NEW.board_id AND p.archived_at IS NULL)
    BEGIN SELECT RAISE(ABORT, 'Invalid parent task'); END;
CREATE TRIGGER tasks_parent_immutable BEFORE UPDATE OF parent_task_id ON tasks WHEN NEW.parent_task_id IS NOT OLD.parent_task_id
    BEGIN SELECT RAISE(ABORT, 'Parent task is immutable'); END;
CREATE TRIGGER tasks_parent_scope BEFORE UPDATE OF board_id ON tasks WHEN NEW.board_id IS NOT OLD.board_id
    AND (NEW.parent_task_id IS NOT NULL OR EXISTS (SELECT 1 FROM tasks WHERE parent_task_id=OLD.id))
    BEGIN SELECT RAISE(ABORT, 'Move task families together'); END;

CREATE TABLE checklists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    position INTEGER NOT NULL CHECK (position >= 0)
);
CREATE INDEX checklists_task ON checklists(task_id, position, id);
CREATE TABLE checklist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    checklist_id INTEGER NOT NULL REFERENCES checklists(id) ON DELETE CASCADE,
    body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 500),
    position INTEGER NOT NULL CHECK (position >= 0),
    completed_at TEXT,
    completed_by_id INTEGER REFERENCES users(id),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    CHECK ((completed_at IS NULL) = (completed_by_id IS NULL))
);
CREATE INDEX checklist_items_list ON checklist_items(checklist_id, position, id);
