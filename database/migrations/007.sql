CREATE TABLE task_assignees (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('primary', 'co')),
    assigned_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    assigned_at TEXT,
    PRIMARY KEY (task_id, user_id)
);
CREATE UNIQUE INDEX task_assignees_primary ON task_assignees(task_id) WHERE role = 'primary';
CREATE INDEX task_assignees_user ON task_assignees(user_id, task_id);

INSERT INTO task_assignees (task_id, user_id, role, assigned_by_id)
SELECT id, assignee_id, 'primary', assigned_by_id FROM tasks WHERE assignee_id IS NOT NULL;

DROP INDEX tasks_assignee_archive;
ALTER TABLE tasks DROP COLUMN assignee_id;

CREATE VIEW tasks_with_assignees AS
SELECT t.*, main.user_id AS assignee_id,
       (SELECT json_group_array(json_object('user_id', user_id, 'role', role, 'name', name)) FROM (
           SELECT a.user_id, a.role, COALESCE(NULLIF(u.full_name, ''), NULLIF(u.username, ''), '#' || u.id) AS name
           FROM task_assignees a JOIN users u ON u.id = a.user_id
           WHERE a.task_id = t.id ORDER BY a.role DESC, a.user_id
       )) AS assignees_json
FROM tasks t LEFT JOIN task_assignees main ON main.task_id = t.id AND main.role = 'primary';
