from contextlib import closing

from database.access import revoke_user_access
from database.db import get_connection
from services.events import record_audit
from services.notifications import enqueue
from services.permissions import organization_role

ROLES = ("employee", "director", "admin")
STATUSES = ("pending", "active", "disabled")


def employee_scope(user_id):
    with closing(get_connection()) as conn:
        role = organization_role(conn, user_id)
        if role is None:
            return {"role": None, "departments": [], "leads": False}
        departments = [dict(row) for row in conn.execute("""SELECT d.id, d.name, m.is_primary
            FROM department_members m JOIN departments d ON d.id = m.department_id WHERE m.user_id = ?
            ORDER BY m.is_primary DESC, d.name, d.id""", (user_id,))]
        leads = conn.execute("SELECT 1 FROM departments WHERE lead_id = ? UNION ALL SELECT 1 FROM boards WHERE department_lead_id = ? LIMIT 1",
                             (user_id, user_id)).fetchone() is not None
        return {"role": role, "departments": departments, "leads": leads}


def department_reports(actor_id):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        role = organization_role(conn, actor_id)
        if role is None:
            raise PermissionError
        return [dict(row) for row in conn.execute("""WITH scope AS (
            SELECT id, name, lead_id, routing_board_id, 0 AS legacy FROM departments WHERE org_id = 1
            UNION ALL SELECT id, name, department_lead_id, id, 1 FROM boards b WHERE department_lead_id IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM departments WHERE routing_board_id = b.id)
        ) SELECT s.name, COUNT(t.id) AS total, COUNT(CASE WHEN c.is_done THEN 1 END) AS done,
          COUNT(t.parent_task_id) AS subtasks, COUNT(CASE WHEN c.is_done THEN t.parent_task_id END) AS subtasks_done
          FROM scope s LEFT JOIN tasks t ON t.archived_at IS NULL AND ((s.legacy = 0 AND t.department_id = s.id)
              OR (t.department_id IS NULL AND t.board_id = s.routing_board_id))
          LEFT JOIN columns c ON c.id = t.column_id
          WHERE ? IN ('admin', 'director') OR s.lead_id = ?
          GROUP BY s.legacy, s.id ORDER BY s.name, s.id""", (role, actor_id))]


def admin_directory(actor_id):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        if organization_role(conn, actor_id) != "admin":
            raise PermissionError
        employees = {row["id"]: {**row, "department_ids": [], "primary_department_id": None} for row in conn.execute("""
            SELECT u.id, u.full_name, u.username, u.telegram_id, u.admission_status, u.requested_department_id,
                u.department_id AS legacy_department_id, COALESCE(m.role, 'employee') AS role
            FROM users u LEFT JOIN organization_members m ON m.user_id = u.id AND m.org_id = 1
            WHERE u.telegram_id > 0 ORDER BY u.full_name, u.id""")}
        for row in conn.execute("SELECT department_id, user_id, is_primary FROM department_members ORDER BY department_id"):
            employee = employees.get(row["user_id"])
            if employee is not None:
                employee["department_ids"].append(row["department_id"])
                if row["is_primary"]:
                    employee["primary_department_id"] = row["department_id"]
        return {
            "employees": list(employees.values()),
            "departments": [dict(row) for row in conn.execute(
                "SELECT id, name, lead_id, routing_board_id FROM departments WHERE org_id = 1 ORDER BY name, id")],
            "projects": [dict(row) for row in conn.execute(
                "SELECT id, name, owner_id FROM projects WHERE org_id = 1 ORDER BY name, id")],
            "routing_boards": [dict(row) for row in conn.execute("""SELECT id, name, visibility, project_id, department_id
                FROM boards WHERE user_id = ? ORDER BY name, id""", (actor_id,))],
            "project_members": [dict(row) for row in conn.execute("SELECT project_id, user_id, role FROM project_members ORDER BY user_id")],
        }


def legacy_mapping(actor_id):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        if organization_role(conn, actor_id) != "admin":
            raise PermissionError
        routes = [dict(row) for row in conn.execute("""SELECT b.id, b.name, b.user_id AS owner_id,
            b.department_lead_id AS legacy_lead_id, d.id AS department_id, d.lead_id,
            (SELECT COUNT(*) FROM boards other WHERE other.name = b.name COLLATE NOCASE) > 1 AS duplicate_name,
            EXISTS (SELECT 1 FROM users u WHERE u.id = b.department_lead_id AND u.admission_status = 'active') AS lead_active
            FROM boards b LEFT JOIN departments d ON d.routing_board_id = b.id
            WHERE d.id IS NOT NULL OR b.department_lead_id IS NOT NULL
                OR EXISTS (SELECT 1 FROM users WHERE department_id = b.id)
                OR EXISTS (SELECT 1 FROM board_members WHERE board_id = b.id AND department_staff = 1)
            ORDER BY b.id""")]
        for route in routes:
            route["registered_ids"] = [r[0] for r in conn.execute("SELECT id FROM users WHERE department_id = ? ORDER BY id", (route["id"],))]
            route["manual_ids"] = [r[0] for r in conn.execute("SELECT user_id FROM board_members WHERE board_id = ? AND department_staff = 1 ORDER BY user_id", (route["id"],))]
            route["approved_members"] = [dict(r) for r in conn.execute("""SELECT user_id, is_primary FROM department_members
                WHERE department_id = ? ORDER BY user_id""", (route["department_id"],))]
        return routes


def update_employee(actor_id, user_id, *, status, role, primary, additional):
    if (status not in STATUSES or role not in ROLES or (status == "active" and role == "employee" and primary is None)
            or not isinstance(additional, list) or any(type(value) is not int or not 0 < value < 2**63 for value in additional)
            or (primary is not None and (type(primary) is not int or not 0 < primary < 2**63)) or primary in additional):
        raise ValueError("Укажите роль, статус и отделы сотрудника")
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if organization_role(conn, actor_id) != "admin":
            raise PermissionError
        user = conn.execute("""SELECT u.admission_status, u.department_id, COALESCE(m.role, 'employee') AS role
            FROM users u LEFT JOIN organization_members m ON m.org_id = 1 AND m.user_id = u.id
            WHERE u.id = ? AND u.telegram_id > 0""", (user_id,)).fetchone()
        if user is None:
            return False
        if actor_id == user_id and (status != "active" or role != "admin"):
            raise ValueError("Нельзя снять собственные права администратора")
        department_ids = set(additional)
        if primary is not None:
            department_ids.add(primary)
        if not department_ids <= {row[0] for row in conn.execute("SELECT id FROM departments WHERE org_id = 1")}:
            raise ValueError("Выберите существующие отделы")
        current_departments = dict(conn.execute("SELECT department_id, is_primary FROM department_members WHERE user_id = ?", (user_id,)).fetchall())
        membership = {department_id: int(department_id == primary) for department_id in department_ids}
        if (user["admission_status"], user["role"], current_departments) == (status, role, membership):
            return True
        conn.execute("UPDATE users SET admission_status = ?, is_admin = ? WHERE id = ?", (status, int(role == "admin"), user_id))
        conn.execute("""INSERT INTO organization_members (org_id, user_id, role) VALUES (1, ?, ?)
            ON CONFLICT (org_id, user_id) DO UPDATE SET role = excluded.role""", (user_id, role))
        conn.execute("DELETE FROM department_members WHERE user_id = ?", (user_id,))
        conn.executemany("INSERT INTO department_members VALUES (?, ?, ?)",
                         ((department_id, user_id, is_primary) for department_id, is_primary in membership.items()))
        revoke_user_access(conn, user_id)
        conn.execute("""INSERT INTO admission_events (user_id, previous_status, status, is_admin, department_id)
             VALUES (?, ?, ?, ?, ?)""", (user_id, user["admission_status"], status, int(role == "admin"), user["department_id"]))
        audit_id = record_audit(conn, actor_id, "employee.access", "user", user_id,
                     old={"status": user["admission_status"], "role": user["role"], "departments": current_departments},
                     new={"status": status, "role": role, "departments": membership})
        if status == "active" and user["admission_status"] != status:
            enqueue(conn, "admitted", {}, {user_id: {"admitted"}}, key=f"audit:{audit_id}")
        return True


def save_structure(actor_id, kind, resource_id, data):
    name = data.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        raise ValueError("Название: от 1 до 100 символов")
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if organization_role(conn, actor_id) != "admin":
            raise PermissionError
        if kind == "departments":
            lead_id, board_id = data.get("lead_id"), data.get("routing_board_id")
            if lead_id is not None and (type(lead_id) is not int or not 0 < lead_id < 2**63 or organization_role(conn, lead_id) is None):
                raise ValueError("Выберите активного лида")
            if board_id is not None and (type(board_id) is not int or not 0 < board_id < 2**63 or not conn.execute(
                "SELECT 1 FROM boards WHERE id = ? AND user_id = ? AND visibility = 'private'", (board_id, actor_id)
            ).fetchone()):
                raise ValueError("Для маршрутизации выберите собственную закрытую доску")
            if resource_id is None:
                resource_id = conn.execute("INSERT INTO departments (org_id, name, lead_id, routing_board_id) VALUES (1, ?, ?, ?)",
                                     (name.strip(), lead_id, board_id)).lastrowid
                old = None
            else:
                old = conn.execute("SELECT name, lead_id, routing_board_id FROM departments WHERE org_id = 1 AND id = ?", (resource_id,)).fetchone()
                if old is None:
                    return None
                conn.execute("UPDATE departments SET name = ?, lead_id = ?, routing_board_id = ? WHERE org_id = 1 AND id = ?",
                                  (name.strip(), lead_id, board_id, resource_id))
            new = {"name": name.strip(), "lead_id": lead_id, "routing_board_id": board_id}
        else:
            owner_id = data.get("owner_id")
            if type(owner_id) is not int or not 0 < owner_id < 2**63 or organization_role(conn, owner_id) is None:
                raise ValueError("Выберите активного владельца")
            if resource_id is None:
                resource_id = conn.execute("INSERT INTO projects (org_id, name, owner_id) VALUES (1, ?, ?)", (name.strip(), owner_id)).lastrowid
                old = None
            else:
                old = conn.execute("SELECT name, owner_id FROM projects WHERE org_id = 1 AND id = ?", (resource_id,)).fetchone()
                if old is None:
                    return None
                conn.execute("UPDATE projects SET name = ?, owner_id = ? WHERE org_id = 1 AND id = ?",
                                  (name.strip(), owner_id, resource_id))
            new = {"name": name.strip(), "owner_id": owner_id}
        resource = "department" if kind == "departments" else "project"
        record_audit(conn, actor_id, resource + ".saved", resource, resource_id, old=dict(old) if old else None, new=new)
        return resource_id


def project_members(actor_id, project_id, *, user_id=None, role=None):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE" if user_id is not None else "BEGIN")
        project = conn.execute("SELECT owner_id FROM projects WHERE id = ? AND org_id = 1 AND archived_at IS NULL", (project_id,)).fetchone()
        actor_role = organization_role(conn, actor_id)
        if project is None or actor_role is None or (actor_role != "admin" and project["owner_id"] != actor_id):
            raise PermissionError
        if user_id is not None:
            if (type(user_id) is not int or not 0 < user_id < 2**63 or project["owner_id"] == user_id
                    or role not in ("viewer", "editor", None) or (role is not None and organization_role(conn, user_id) is None)):
                raise ValueError("Выберите участника и допустимую роль")
            previous = conn.execute("SELECT role FROM project_members WHERE project_id = ? AND user_id = ?", (project_id, user_id)).fetchone()
            if role is None:
                conn.execute("DELETE FROM project_members WHERE project_id = ? AND user_id = ?", (project_id, user_id))
            else:
                conn.execute("""INSERT INTO project_members (project_id, user_id, role) VALUES (?, ?, ?)
                    ON CONFLICT (project_id, user_id) DO UPDATE SET role = excluded.role""", (project_id, user_id, role))
            record_audit(conn, actor_id, "project.membership", "project", project_id,
                         old={"user_id": user_id, "role": previous["role"] if previous else None}, new={"user_id": user_id, "role": role})
        return [dict(row) for row in conn.execute("SELECT user_id, role FROM project_members WHERE project_id = ? ORDER BY user_id", (project_id,))]


def set_board_scope(actor_id, board_id, data):
    project_id, department_id, visibility = data.get("project_id"), data.get("department_id"), data.get("visibility")
    if (any(value is not None and (type(value) is not int or not 0 < value < 2**63) for value in (project_id, department_id))
            or visibility not in ("private", "project") or (visibility == "project" and project_id is None)):
        raise ValueError("Выберите допустимую область доступа")
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute("SELECT project_id, department_id, visibility FROM boards WHERE id = ? AND user_id = ? AND archived_at IS NULL",
                                (board_id, actor_id)).fetchone()
        if organization_role(conn, actor_id) != "admin" or not previous:
            raise PermissionError
        if project_id is not None and not conn.execute("SELECT 1 FROM projects WHERE id = ? AND org_id = 1 AND archived_at IS NULL", (project_id,)).fetchone():
            raise ValueError("Выберите действующий проект")
        if department_id is not None and not conn.execute("SELECT 1 FROM departments WHERE id = ? AND org_id = 1", (department_id,)).fetchone():
            raise ValueError("Выберите существующий отдел")
        if visibility == "project" and conn.execute("SELECT 1 FROM departments WHERE routing_board_id = ?", (board_id,)).fetchone():
            raise ValueError("Маршрутная доска должна оставаться закрытой")
        conn.execute("UPDATE boards SET project_id = ?, department_id = ?, visibility = ? WHERE id = ?",
                     (project_id, department_id, visibility, board_id))
        record_audit(conn, actor_id, "board.scope", "board", board_id, old=dict(previous),
                     new={"project_id": project_id, "department_id": department_id, "visibility": visibility})


def audit_events(actor_id, cursor, limit):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        if organization_role(conn, actor_id) != "admin":
            raise PermissionError
        return [dict(row) for row in conn.execute("""SELECT id, actor_id, source, event_type, resource_type, resource_id,
            payload_json, created_at FROM audit_events WHERE (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?""",
            (cursor, cursor, limit))]
