from contextlib import closing

from database.db import TaskConflict, get_connection
from services.events import record_task_event
from services.notifications import TASK_SCOPE
from services.permissions import BOARD_EDIT, TASK_COLLAB


def checklist_text(value, *, item):
    label = value.strip() if isinstance(value, str) else ""
    if not 1 <= len(label) <= (500 if item else 200):
        raise ValueError("Invalid checklist text")
    return label


def add_initial_checklists(conn, task_id, actor_id, checklists):
    for position, entry in enumerate(checklists):
        checklist = dict(conn.execute("INSERT INTO checklists(task_id,title,position) VALUES (?,?,?) RETURNING *",
                                     (task_id, entry["title"], position)).fetchone())
        checklist["items"] = [dict(conn.execute("INSERT INTO checklist_items(checklist_id,body,position) VALUES (?,?,?) RETURNING *",
                                               (checklist["id"], body, index)).fetchone())
                              for index, body in enumerate(entry["items"])]
        version = conn.execute("UPDATE tasks SET version=version+1 WHERE id=? RETURNING version", (task_id,)).fetchone()[0]
        record_task_event(conn, task_id, actor_id, "web", "checklist.changed", version,
                          {"checklist": {"old": None, "new": checklist}})


def list_checklists(task_id, actor_id):
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN")
        task = conn.execute(f"SELECT t.version, {TASK_COLLAB} AS can_check, ({BOARD_EDIT} AND t.archived_at IS NULL) AS can_edit " +
                            TASK_SCOPE + " AND t.id=?", (actor_id, task_id)).fetchone()
        if task is None:
            return None
        checklists = {row["id"]: {**row, "items": [], "done": 0} for row in conn.execute(
            "SELECT id,title,position FROM checklists WHERE task_id=? ORDER BY position,id", (task_id,))}
        for row in conn.execute("""SELECT i.* FROM checklist_items i JOIN checklists l ON l.id=i.checklist_id
            WHERE l.task_id=? ORDER BY i.position,i.id""", (task_id,)):
            entry = checklists[row["checklist_id"]]
            entry["items"].append(dict(row))
            entry["done"] += row["completed_at"] is not None
        for entry in checklists.values():
            entry["total"] = len(entry["items"])
        return {**task, "checklists": list(checklists.values()), "progress": {
            "done": sum(entry["done"] for entry in checklists.values()), "total": sum(entry["total"] for entry in checklists.values())}}


def write_checklist(actor_id, operation, data, *, task_id=None, checklist_id=None, item_id=None, source="web"):
    items = operation in ("item.create", "item.edit", "item.delete", "item.order", "item.toggle")
    order = operation.endswith(".order")
    create = operation.endswith(".create")
    delete = operation.endswith(".delete")
    toggle = operation == "item.toggle"
    fields = set() if delete else {"ids"} if order else {"completed"} if toggle else {"body" if items else "title"}
    if not isinstance(data, dict) or data.keys() != fields | {"version"} or type(data["version"]) is not int or not 0 < data["version"] < 2**63:
        raise ValueError("Invalid checklist command or task version")
    table = "checklist_items" if items else "checklists"
    name = "body" if items else "title"
    bucket = "checklist_id" if items else "task_id"
    maximum = 100 if items else 20
    if order and (not isinstance(data["ids"], list) or len(data["ids"]) > maximum
                  or any(type(value) is not int or not 0 < value < 2**63 for value in data["ids"])):
        raise ValueError("Invalid checklist order")
    if toggle and type(data["completed"]) is not bool:
        raise ValueError("Invalid completion value")
    label = checklist_text(data[name], item=items) if name in fields else None
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if item_id is not None:
            row = conn.execute("SELECT * FROM checklist_items WHERE id=?", (item_id,)).fetchone()
            if row is None:
                return None
            checklist_id = row["checklist_id"]
        elif checklist_id is not None and not items:
            row = conn.execute("SELECT * FROM checklists WHERE id=?", (checklist_id,)).fetchone()
            if row is None:
                return None
        else:
            row = None
        if checklist_id is not None:
            checklist = conn.execute("SELECT task_id FROM checklists WHERE id=?", (checklist_id,)).fetchone()
            if checklist is None or task_id is not None and checklist["task_id"] != task_id:
                return None
            task_id = checklist["task_id"]
        can_write = TASK_COLLAB if toggle else f"({BOARD_EDIT} AND t.archived_at IS NULL)"
        task = conn.execute("SELECT t.version " + TASK_SCOPE + f" AND t.id=? AND {can_write}", (actor_id, task_id)).fetchone()
        if task is None:
            return None
        if task["version"] != data["version"]:
            raise TaskConflict("Чек-лист или задача изменились. Обновите данные.")
        parent = checklist_id if items else task_id
        version_increment = ",version=version+1" if items else ""
        entry_id = item_id if items else checklist_id
        old, new = (dict(row) if row else None), None
        if order:
            old = [r[0] for r in conn.execute(f"SELECT id FROM {table} WHERE {bucket}=? ORDER BY position,id", (parent,))]
            new = data["ids"]
            if len(new) != len(old) or set(new) != set(old):
                raise ValueError("Order must contain every current entry exactly once")
            if old != new:
                conn.executemany(f"UPDATE {table} SET position=?{version_increment} WHERE id=? AND position!=?",
                                 ((index, value, index) for index, value in enumerate(new)))
        elif create:
            count, last = conn.execute(f"SELECT COUNT(*),COALESCE(MAX(position),-1) FROM {table} WHERE {bucket}=?", (parent,)).fetchone()
            if count >= maximum:
                raise ValueError("Checklist limit reached")
            new = dict(conn.execute(f"INSERT INTO {table}({bucket},{name},position) VALUES (?,?,?) RETURNING *", (parent, label, last + 1)).fetchone())
            entry_id = new["id"]
        elif delete:
            if not items:
                old["items"] = [dict(r) for r in conn.execute("SELECT * FROM checklist_items WHERE checklist_id=? ORDER BY position,id", (entry_id,))]
            conn.execute(f"DELETE FROM {table} WHERE id=?", (entry_id,))
        elif toggle:
            if (row["completed_at"] is not None) == data["completed"]:
                new = old
            else:
                new = dict(conn.execute("""UPDATE checklist_items SET completed_at=CASE WHEN ? THEN strftime('%Y-%m-%dT%H:%M:%fZ','now') END,
                    completed_by_id=?,version=version+1 WHERE id=? RETURNING *""",
                    (data["completed"], actor_id if data["completed"] else None, entry_id)).fetchone())
        else:
            new = old if row[name] == label else dict(conn.execute(f"UPDATE {table} SET {name}=?{version_increment} WHERE id=? RETURNING *",
                                                                     (label, entry_id)).fetchone())
        version = task["version"]
        if old != new:
            version += 1
            conn.execute("UPDATE tasks SET version=?,updated_at=datetime('now') WHERE id=?", (version, task_id))
            record_task_event(conn, task_id, actor_id, source, "checklist.changed", version,
                              {("checklist_item" if items else "checklist"): {"old": old, "new": new}})
        return {"id": entry_id, "task_id": task_id, "checklist_id": checklist_id, "version": version}
