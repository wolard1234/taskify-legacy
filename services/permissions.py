"""Shared SQL expressions; actor is an active user, scoped_board a board, t a task."""

BOARD_EDIT = """(scoped_board.archived_at IS NULL AND (scoped_board.user_id = actor.id OR EXISTS (
    SELECT 1 FROM board_members bm WHERE bm.board_id = scoped_board.id AND bm.user_id = actor.id
    AND bm.role = 'editor') OR (scoped_board.visibility = 'project' AND EXISTS (
    SELECT 1 FROM projects p WHERE p.id = scoped_board.project_id AND p.archived_at IS NULL AND (
        p.owner_id = actor.id OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id = p.id
         AND pm.user_id = actor.id AND pm.role = 'editor'))))))"""

BOARD_READ = f"""(scoped_board.archived_at IS NULL AND ({BOARD_EDIT} OR EXISTS (
    SELECT 1 FROM board_members bm WHERE bm.board_id = scoped_board.id AND bm.user_id = actor.id
    AND bm.role = 'viewer') OR (scoped_board.visibility = 'project' AND EXISTS (
    SELECT 1 FROM projects p JOIN project_members pm ON pm.project_id = p.id
    WHERE p.id = scoped_board.project_id AND p.archived_at IS NULL AND pm.user_id = actor.id
     AND pm.role = 'viewer'))))"""

TASK_ASSIGNED = "EXISTS (SELECT 1 FROM task_assignees a WHERE a.task_id = t.id AND a.user_id = actor.id)"
TASK_ASSIGNED_BY = "t.setter_id = actor.id AND EXISTS (SELECT 1 FROM task_assignees a WHERE a.task_id = t.id AND a.user_id != actor.id)"
TASK_PARTICIPANT = f"(actor.id IN (t.user_id, t.assigned_by_id, t.setter_id) OR {TASK_ASSIGNED})"
TASK_READ = f"({TASK_PARTICIPANT} OR {BOARD_READ})"
TASK_COLLAB = f"(t.archived_at IS NULL AND ({TASK_PARTICIPANT} OR {BOARD_EDIT}))"
TASK_TRANSITION = f"({BOARD_EDIT} OR actor.id = t.assignee_id OR (t.assignee_id IS NULL AND actor.id = t.user_id))"
COMMENT_COUNT = "(SELECT COUNT(*) FROM comments cm WHERE cm.task_id=t.id AND cm.deleted_at IS NULL)"
UNREAD_COMMENTS = """(SELECT COUNT(*) FROM comments cm WHERE cm.task_id=t.id AND cm.author_id!=actor.id
    AND cm.deleted_at IS NULL AND NOT EXISTS (SELECT 1 FROM task_comment_reads rd WHERE rd.comment_id=cm.id AND rd.user_id=actor.id))"""


def organization_role(conn, user_id):
    row = conn.execute("""SELECT m.role FROM organization_members m JOIN users u ON u.id = m.user_id
        WHERE m.org_id = 1 AND m.user_id = ? AND u.admission_status = 'active'""", (user_id,)).fetchone()
    return row[0] if row else None
