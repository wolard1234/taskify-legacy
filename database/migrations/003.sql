CREATE TABLE organizations (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    name TEXT NOT NULL
);

INSERT INTO organizations (id, name) VALUES (1, 'ЦККО');

CREATE TABLE organization_members (
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    role TEXT NOT NULL CHECK (role IN ('admin', 'director', 'employee')),
    PRIMARY KEY (org_id, user_id)
);

INSERT INTO organization_members (org_id, user_id, role)
SELECT 1, id, CASE WHEN is_admin = 1 THEN 'admin' ELSE 'employee' END
FROM users WHERE admission_status = 'active';

CREATE TABLE departments (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    name TEXT NOT NULL COLLATE NOCASE,
    routing_board_id INTEGER UNIQUE REFERENCES boards(id) ON DELETE SET NULL,
    lead_id INTEGER REFERENCES users(id),
    UNIQUE (org_id, name)
);

CREATE TABLE department_members (
    department_id INTEGER NOT NULL REFERENCES departments(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    is_primary INTEGER NOT NULL CHECK (is_primary IN (0, 1)),
    PRIMARY KEY (department_id, user_id)
);

CREATE UNIQUE INDEX department_primary ON department_members(user_id) WHERE is_primary = 1;

CREATE TABLE projects (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    name TEXT NOT NULL COLLATE NOCASE,
    owner_id INTEGER NOT NULL REFERENCES users(id),
    archived_at TEXT,
    UNIQUE (org_id, name)
);

CREATE TABLE project_members (
    project_id INTEGER NOT NULL REFERENCES projects(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    role TEXT NOT NULL CHECK (role IN ('viewer', 'editor')),
    PRIMARY KEY (project_id, user_id)
);

ALTER TABLE boards ADD COLUMN project_id INTEGER REFERENCES projects(id);
ALTER TABLE boards ADD COLUMN department_id INTEGER REFERENCES departments(id);
ALTER TABLE boards ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'project'));
ALTER TABLE users ADD COLUMN requested_department_id INTEGER REFERENCES departments(id);
ALTER TABLE tasks ADD COLUMN department_id INTEGER REFERENCES departments(id);
ALTER TABLE tasks ADD COLUMN origin_board_id INTEGER REFERENCES boards(id) ON DELETE SET NULL;
ALTER TABLE tasks ADD COLUMN origin_project_id INTEGER REFERENCES projects(id);

CREATE INDEX boards_project ON boards(project_id);
CREATE INDEX tasks_department ON tasks(department_id);
