ALTER TABLE tasks ADD COLUMN general_plan_minutes INTEGER CHECK (general_plan_minutes >= 0);
ALTER TABLE tasks ADD COLUMN pending_plan_minutes INTEGER CHECK (pending_plan_minutes >= 0);
ALTER TABLE tasks ADD COLUMN retained_plan_minutes INTEGER CHECK (retained_plan_minutes >= 0);
ALTER TABLE tasks ADD COLUMN work_kind TEXT NOT NULL DEFAULT 'task' CHECK (work_kind IN ('task','meeting','recurring','operations'));

CREATE TABLE task_estimates (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    planned_minutes INTEGER NOT NULL CHECK (planned_minutes BETWEEN 0 AND 525600),
    updated_by_id INTEGER NOT NULL REFERENCES users(id),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (task_id, user_id)
) STRICT;

CREATE TABLE capacity_allocations (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    work_date TEXT NOT NULL CHECK (date(work_date,'+0 days') IS work_date),
    planned_minutes INTEGER NOT NULL CHECK (planned_minutes BETWEEN 1 AND 1440),
    PRIMARY KEY (task_id, user_id, work_date)
) STRICT;
CREATE INDEX capacity_allocations_period ON capacity_allocations(work_date, user_id, task_id);

CREATE TABLE time_entries (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    work_date TEXT NOT NULL CHECK (date(work_date,'+0 days') IS work_date),
    duration_minutes INTEGER NOT NULL CHECK (duration_minutes BETWEEN 1 AND 1440),
    note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    deleted_at TEXT,
    version INTEGER NOT NULL DEFAULT 1
) STRICT;
CREATE INDEX time_entries_task ON time_entries(task_id, user_id, id) WHERE deleted_at IS NULL;
CREATE INDEX time_entries_period ON time_entries(work_date, user_id, task_id) WHERE deleted_at IS NULL;

CREATE TABLE effort_overruns (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    subject_id INTEGER NOT NULL,
    threshold_minutes INTEGER NOT NULL,
    PRIMARY KEY (task_id,subject_id,threshold_minutes)
) STRICT;

CREATE TABLE work_patterns (
    user_id INTEGER NOT NULL REFERENCES users(id),
    effective_from TEXT NOT NULL CHECK (date(effective_from,'+0 days') IS effective_from),
    weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    available_minutes INTEGER NOT NULL CHECK (available_minutes BETWEEN 0 AND 1440),
    PRIMARY KEY (user_id,effective_from,weekday)
) STRICT;

CREATE TABLE calendar_exceptions (
    user_id INTEGER NOT NULL REFERENCES users(id),
    work_date TEXT NOT NULL CHECK (date(work_date,'+0 days') IS work_date),
    available_minutes INTEGER NOT NULL CHECK (available_minutes BETWEEN 0 AND 1440),
    kind TEXT NOT NULL CHECK (kind IN ('holiday','vacation','absence','adjustment')),
    CHECK (kind = 'adjustment' OR available_minutes = 0),
    PRIMARY KEY (user_id,work_date)
) STRICT;

CREATE TABLE calendar_revisions (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    version INTEGER NOT NULL
) STRICT;

CREATE VIEW task_effort AS
WITH estimates AS (
    SELECT task_id, COUNT(*) AS estimated, SUM(planned_minutes) AS minutes FROM task_estimates GROUP BY task_id
), assignments AS (
    SELECT a.task_id, COUNT(*) AS assigned, SUM(u.admission_status='active') AS active,
        SUM(u.admission_status='active' AND e.user_id IS NOT NULL) AS covered
    FROM task_assignees a JOIN users u ON u.id=a.user_id
    LEFT JOIN task_estimates e ON (e.task_id,e.user_id)=(a.task_id,a.user_id) GROUP BY a.task_id
)
SELECT t.id AS task_id,
    CASE WHEN COALESCE(e.estimated,0)>0 OR COALESCE(t.general_plan_minutes,t.pending_plan_minutes,t.retained_plan_minutes) IS NOT NULL
        THEN COALESCE(e.minutes,0)+COALESCE(t.general_plan_minutes,0)+COALESCE(t.pending_plan_minutes,0)+COALESCE(t.retained_plan_minutes,0)
    END AS planned_minutes,
    CASE WHEN a.assigned IS NULL THEN CASE WHEN t.general_plan_minutes IS NULL THEN 'missing' ELSE 'complete' END
        WHEN a.active>0 AND a.covered=a.active THEN 'complete' WHEN a.covered>0 THEN 'partial' ELSE 'missing' END AS estimate_state
FROM tasks t LEFT JOIN assignments a ON a.task_id=t.id LEFT JOIN estimates e ON e.task_id=t.id;
