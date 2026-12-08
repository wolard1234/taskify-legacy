import os
import sys
import json
import logging
import re
from contextlib import ExitStack, closing
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from hashlib import sha256
from hmac import compare_digest, digest
from secrets import token_urlsafe
from sqlite3 import Error as DatabaseError, IntegrityError
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from flask import (
    Flask, Request, Response, flash, render_template, request, redirect,
    url_for, session, jsonify, g, send_file,
)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix

from database.db import (
    get_connection,
    # boards
    get_boards, get_board, add_board, update_board, archive_board,
    # sharing
    get_board_members, add_board_member, remove_board_member,
    get_boards_shared_with_user, user_can_edit_board,
    get_board_assignees, get_departments, update_department, InvalidDepartment,
    # columns
    get_columns, add_column, update_column, delete_column, reorder_columns,
    get_column_templates, save_column_template, apply_column_template,
    # tags
    get_tags, add_tag, delete_tag,
    # tasks
    get_task, list_tasks, add_task, update_task, task_events, task_subtasks, task_board_operation, task_assignment_options,
    InvalidAssignee, TaskConflict, OpenSubtasks, TASK_PROGRESS_FIELDS, TASK_SORTS,
)
from database.access import redeem_challenge, resolve_session, revoke_session
from database.migrations import require_schema
from services.attachments import (MAX_BYTES, MAX_ITEMS, access_attachment, add_attachments, list_attachments,
                                  save_attachments, stage_attachments, upload_slot)
from services.avatars import MAX_PHOTO_BYTES, store_photo, thumbnail
from services.checklists import add_initial_checklists, checklist_text, list_checklists, write_checklist
from services.comments import list_comments, mark_comments_read, mention_candidates, write_comment
from services.deadlines import DUE_LABELS, WORK_TZ, deadline_end, work_now
from services.capacity import EXCEPTIONS, calendar
from services.effort import EFFORT_FIELDS, WORK_KINDS, change_plan, minutes_label, task_effort, work_date, write_time
from services.reports import week_bounds, workload
from web.description import render_description
from services.notifications import CATEGORIES, TASK_FROM, TASK_SCOPE, preferences
from services.permissions import TASK_ASSIGNED, TASK_ASSIGNED_BY, TASK_COLLAB, TASK_READ
from services.organization import (
    legacy_mapping, audit_events,
    admin_directory, department_reports, employee_scope, project_members, save_structure, set_board_scope, update_employee,
)
from settings import web_origin

class UploadRequest(Request):
    @property
    def max_content_length(self):
        if self.mimetype == "multipart/form-data":
            if self.endpoint in ("api_add_attachments", "api_add_task"):
                return MAX_BYTES * MAX_ITEMS + 1024 * 1024
            if self.endpoint == "profile_page":
                return MAX_PHOTO_BYTES + 64 * 1024
        return super().max_content_length


app = Flask(__name__)
app.request_class = UploadRequest
WEB_URL = web_origin()
secure_cookie = WEB_URL.startswith("https://")
app.config.update(
    DEBUG=False,
    SECRET_KEY=os.environ.get("FLASK_SECRET"),
    SESSION_COOKIE_NAME="__Host-panel" if secure_cookie else "panel",
    SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=secure_cookie,
    SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_PATH="/",
    MAX_CONTENT_LENGTH=1024 * 1024,
)
if proxy_hops := int(os.getenv("TRUSTED_PROXY_HOPS", "0")):
    if proxy_hops < 0:
        raise RuntimeError("TRUSTED_PROXY_HOPS must be nonnegative")
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxy_hops)


def fmt_deadline(value):
    """Convert stored ISO deadline 'YYYY-MM-DD HH:MM' → display 'DD.MM.YYYY HH:MM'."""
    if not value:
        return value
    try:
        dt = datetime.strptime(deadline_end(value), "%Y-%m-%d %H:%M")
        return dt.strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return value

def work_timestamp(value):
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).astimezone(ZoneInfo(WORK_TZ)).strftime("%d.%m.%Y %H:%M %Z")
    except ValueError:
        return None


def tr(ru, en):
    return en if session.get("lang") == "en" else ru


@app.context_processor
def task_language():
    return {"due_labels": tr(DUE_LABELS, {"overdue": "Overdue", "soon": "Due soon", "later": "Later", "none": "No deadline", "done": "Completed"}),
            "work_kinds": tr(WORK_KINDS, {"task": "Task", "meeting": "Meeting", "recurring": "Recurring work", "operations": "Operations"}),
            "estimate_labels": {"missing": tr("Без оценки", "Not estimated"), "partial": tr("Частичная оценка", "Partially estimated"), "complete": tr("Полная оценка", "Fully estimated")}}


app.jinja_env.filters.update(fmt_deadline=fmt_deadline, work_timestamp=work_timestamp, description_html=render_description,
                             minutes=lambda value: minutes_label(value, english=tr(False, True)))
app.jinja_env.globals.update(tr=tr, work_zone=WORK_TZ)

PRIORITY_LABELS = {
    "low":    {"ru": "Низкий",   "en": "Low"},
    "medium": {"ru": "Средний",  "en": "Medium"},
    "high":   {"ru": "Высокий",  "en": "High"},
}

BOARD_COLORS = {
    "#5b6af0": ("Сине-фиолетовый", "Indigo"), "#e5533d": ("Красный", "Red"),
    "#22c97a": ("Зелёный", "Green"), "#f0a922": ("Янтарный", "Amber"),
    "#0099cc": ("Голубой", "Blue"), "#9b59b6": ("Фиолетовый", "Purple"),
    "#e91e8c": ("Розовый", "Pink"), "#1abc9c": ("Бирюзовый", "Teal"),
}

BOT_USERNAME = os.getenv("BOT_USERNAME", "").lstrip("@")


def page_error(status, title, *, detail="", recovery="", action=""):
    return render_template("page_error.html", status=status, title=title, detail=detail,
                           recovery=recovery, action=action), status


@app.errorhandler(404)
def unknown_page(error):
    if request.path.startswith(("/api/", "/static/")):
        return error
    return page_error(404, tr("Страница не найдена", "Page not found"))


# ── Auth ──────────────────────────────────────────────────────────────────────

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = session.get("auth", "")
        g.user = resolve_session(token) if token else None
        if g.user is None:
            if token:
                lang = session.get("lang", "ru")
                session.clear()
                session["lang"] = lang
            if request.path.startswith("/api/"):
                return jsonify(error="Authentication required"), 401
            path = _next_path(request.full_path if request.query_string else request.path)
            return redirect(url_for("login", next=path) if path != "/" else url_for("login"))
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _valid_csrf():
            return jsonify(error="Invalid CSRF token"), 403
        return f(*args, **kwargs)
    return decorated


def get_current_user():
    return g.user


def _valid_csrf():
    expected = session.get("csrf")
    supplied = request.headers.get("X-CSRF-Token") or ("" if request.endpoint == "api_add_attachments" else request.form.get("csrf", ""))
    return bool(expected and supplied.isascii() and compare_digest(expected, supplied))


def _next_path(value):
    return value if value in ("/admin", "/archive", "/notifications", "/profile") or re.fullmatch(
        r"/\?board_id=[1-9][0-9]{0,18}(?:&subtasks=0)?|/tasks/[1-9][0-9]{0,18}(?:\?section=(?:attachments|comments|subtasks|checklists))?"
        r"|/analytics\?scope=team&from=[0-9]{4}-[0-9]{2}-[0-9]{2}&to=[0-9]{4}-[0-9]{2}-[0-9]{2}", value) else "/"


def render_profile(error="", status=200):
    with closing(get_connection()) as conn:
        sources = {row[0] for row in conn.execute("SELECT source FROM profile_photos WHERE user_id=?", (g.user["id"],))}
    return render_template("profile.html", sources=sources, error=error), status


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile_page():
    if request.method == "GET":
        return render_profile()
    action = request.form.get("action")
    if action == "reset":
        content = None
    elif action == "upload" and (file := request.files.get("photo")):
        try:
            content = thumbnail(file.stream)
        except OverflowError as exc:
            raise RequestEntityTooLarge from exc
        except ValueError:
            return render_profile(tr("Не удалось открыть фото. Выберите JPG, PNG или WebP без анимации.",
                                     "Could not open the photo. Choose a JPG, PNG or WebP without animation."), 400)
    else:
        return render_profile(tr("Выберите файл с фото.", "Choose a photo file."), 400)
    try:
        store_photo(g.user["id"], "upload", content)
    except DatabaseError:
        app.logger.warning("profile_photo status=failed source=upload")
        return render_profile(tr("Не удалось сохранить фото. Попробуйте ещё раз.", "Could not save the photo. Try again."), 503)
    flash(tr("Фото профиля обновлено.", "Profile photo updated."))
    return redirect(url_for("profile_page"), code=303)


@app.errorhandler(RequestEntityTooLarge)
def upload_too_large(error):
    if request.endpoint == "profile_page" and g.get("user"):
        return render_profile(tr("Фото должно быть не больше 5 МБ.", "The photo must be 5 MB or less."), 413)
    return error


@app.get("/api/avatars/<int:user_id>")
@login_required
def user_avatar(user_id):
    if not 0 < user_id < 2**63:
        return "", 404
    actor = g.user["id"]
    with closing(get_connection()) as conn:
        row = conn.execute(f"""SELECT photo.content FROM profile_photos photo JOIN users u ON u.id=photo.user_id
            WHERE photo.user_id=? AND u.admission_status='active' AND (photo.user_id=? OR EXISTS (
                SELECT 1 {TASK_FROM} WHERE {TASK_READ} AND (
                    EXISTS (SELECT 1 FROM task_assignees a WHERE a.task_id=t.id AND a.user_id=photo.user_id)
                    OR COALESCE(t.assigned_by_id, t.user_id)=photo.user_id
                )
            )) ORDER BY photo.source = 'upload' DESC LIMIT 1""", (user_id, actor, actor)).fetchone()
    if not row:
        return "", 404
    return Response(row[0], mimetype="image/jpeg", headers={"X-Content-Type-Options": "nosniff"})


@app.get("/notifications")
@login_required
def notification_settings():
    with closing(get_connection()) as conn:
        return render_template("notifications.html", settings=preferences(conn, g.user["id"]), categories=CATEGORIES)


@app.route("/api/me/notification-preferences", methods=["GET", "PATCH"])
@login_required
def api_notification_preferences():
    patch = request.get_json(silent=True) if request.method == "PATCH" else None
    if request.method == "PATCH" and not isinstance(patch, dict):
        return jsonify(error="Invalid preferences"), 400
    with closing(get_connection()) as conn, conn:
        if patch is not None:
            conn.execute("BEGIN IMMEDIATE")
        try:
            return jsonify(preferences(conn, g.user["id"], patch))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400


@app.route("/api/tasks/<int:task_id>/subscription", methods=["GET", "PUT"])
@login_required
def api_task_subscription(task_id):
    user_id = g.user["id"]
    data = request.get_json(silent=True) if request.method == "PUT" else None
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE" if request.method == "PUT" else "BEGIN")
        if not 0 < task_id < 2**63 or not conn.execute("SELECT 1 " + TASK_SCOPE + " AND t.id = ?", (user_id, task_id)).fetchone():
            return jsonify(error="Not found"), 404
        if request.method == "PUT":
            if not isinstance(data, dict) or data.keys() != {"subscribed"} or type(data["subscribed"]) is not bool:
                return jsonify(error="Invalid subscription"), 400
            if data["subscribed"]:
                conn.execute("INSERT OR IGNORE INTO task_subscribers VALUES (?, ?)", (task_id, user_id))
            else:
                conn.execute("DELETE FROM task_subscribers WHERE task_id=? AND user_id=?", (task_id, user_id))
        return jsonify(subscribed=bool(conn.execute("SELECT 1 FROM task_subscribers WHERE task_id=? AND user_id=?", (task_id, user_id)).fetchone()))


@app.after_request
def protect_private_responses(response):
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/health/ready")
def readiness():
    try:
        require_schema()
    except (DatabaseError, RuntimeError):
        app.logger.warning("web_readiness status=failed component=database")
        return jsonify(status="unavailable"), 503
    return jsonify(status="ready")


@app.route("/login")
def login():
    lang = session.get("lang", "ru")
    next_path = _next_path(request.args.get("next", ""))
    board_id = next_path.removeprefix("/?board_id=") if next_path.startswith("/?board_id=") else ""
    bot_link = f"https://t.me/{BOT_USERNAME}" if re.fullmatch(r"[A-Za-z0-9_]+", BOT_USERNAME) else ""
    if bot_link and board_id:
        bot_link += f"?start=web_board_{board_id}"
    elif bot_link and next_path.startswith("/tasks/"):
        bot_link += f"?start=web_task_{next_path.removeprefix('/tasks/').replace('?section=', '_')}"
    elif bot_link and next_path.startswith("/analytics?"):
        start, end = next_path.split("&")[1:]
        bot_link += f"?start=web_report_{start[5:]}_{end[3:]}"
    csrf = session.setdefault("csrf", token_urlsafe(32))
    return render_template("login.html", lang=lang, bot_link=bot_link, csrf=csrf,
                           next_path=next_path, invalid=bool(request.args.get("token") or request.args.get("invalid")))


@app.post("/auth/redeem")
def auth_redeem():
    if not _valid_csrf():
        return jsonify(error="Invalid CSRF token"), 403
    peer = digest(app.secret_key.encode(), (request.remote_addr or "unknown").encode(), "sha256").hex()
    try:
        result = redeem_challenge(request.form.get("challenge", ""), peer)
    except OverflowError:
        return jsonify(error="Too many sign-in attempts / Слишком много попыток входа"), 429, {"Retry-After": "300"}
    if result is None:
        next_path = _next_path(request.form.get("next", ""))
        return redirect(url_for("login", invalid=1, next=next_path if next_path != "/" else None), code=303)
    auth, next_path = result
    if previous := session.get("auth"):
        revoke_session(previous)
    lang = session.get("lang", "ru")
    session.clear()
    session.update(auth=auth, csrf=token_urlsafe(32), lang=lang)
    return redirect(_next_path(next_path), code=303)


@app.post("/logout")
@login_required
def logout():
    revoke_session(session["auth"])
    session.clear()
    return redirect(url_for("login"), code=303)


# ── Board (Kanban) ────────────────────────────────────────────────────────────

@app.get("/admin")
@login_required
def admin():
    try:
        directory = admin_directory(g.user["id"])
        mapping = legacy_mapping(g.user["id"])
    except PermissionError:
        return page_error(403, tr("Нет доступа к администрированию", "Admin access required"),
                          detail=tr("Этот раздел доступен администраторам.", "Only administrators can open this section."))
    return render_template("organization.html", directory=directory, mapping=mapping)


@app.get("/api/me")
@app.get("/api/me/permissions")
@login_required
def api_me():
    return jsonify(id=g.user["id"], **employee_scope(g.user["id"]))


@app.get("/api/session")
@login_required
def api_session():
    return jsonify(id=g.user["id"], csrf=session["csrf"])


@app.get("/api/admin/legacy-mapping")
@login_required
def api_legacy_mapping():
    try:
        return jsonify(legacy_mapping(g.user["id"]))
    except PermissionError:
        return jsonify(error="Forbidden"), 403


@app.get("/api/admin/audit")
@login_required
def api_audit():
    cursor = request.args.get("cursor", type=int)
    if "cursor" in request.args and (cursor is None or not 0 < cursor < 2**63):
        return jsonify(error="Invalid cursor"), 400
    try:
        rows = audit_events(g.user["id"], cursor, 51)
    except PermissionError:
        return jsonify(error="Forbidden"), 403
    for row in rows:
        row.update(json.loads(row.pop("payload_json")))
    return jsonify(events=rows[:50], next_cursor=rows[49]["id"] if len(rows) > 50 else None)


@app.get("/api/users")
@login_required
def api_users():
    query = request.args.get("query", "").strip().casefold()
    scope = request.args.get("scope", "")
    if len(query) > 120:
        return jsonify(error="Invalid query"), 400
    if scope == "organization":
        try:
            candidates = [(person["id"], person["full_name"] or person["username"] or f"#{person['id']}")
                          for person in admin_directory(g.user["id"])["employees"] if person["admission_status"] == "active"]
        except PermissionError:
            return jsonify(error="Forbidden"), 403
    elif scope == "board":
        board_id = request.args.get("board_id", type=int)
        if board_id is None or not 0 < board_id < 2**63 or not user_can_edit_board(board_id, g.user["id"]):
            return jsonify(error="Not found"), 404
        candidates = get_board_assignees(board_id).items()
    else:
        return jsonify(error="Invalid scope"), 400
    return jsonify([{"id": user_id, "label": label} for user_id, label in candidates
                    if query in label.casefold() or query == f"#{user_id}"][:50])


@app.get("/api/department-reports")
@login_required
def api_department_reports():
    scope = employee_scope(g.user["id"])
    if scope["role"] not in ("admin", "director") and not scope["leads"]:
        return jsonify(error="Forbidden"), 403
    return jsonify(department_reports(g.user["id"]))


@app.get("/api/admin/registrations")
@login_required
def api_registrations():
    try:
        return jsonify([user for user in admin_directory(g.user["id"])["employees"] if user["admission_status"] == "pending"])
    except PermissionError:
        return jsonify(error="Forbidden"), 403


@app.patch("/api/admin/users/<int:user_id>/status")
@login_required
def api_employee_status(user_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or user_id >= 2**63:
        return jsonify(error="Invalid employee"), 400
    try:
        if not update_employee(g.user["id"], user_id, status=data.get("status"), role=data.get("role"),
                               primary=data.get("primary_department_id"), additional=data.get("additional_department_ids")):
            return jsonify(error="Not found"), 404
    except PermissionError:
        return jsonify(error="Forbidden"), 403
    except ValueError as error:
        return jsonify(error=str(error)), 400
    return jsonify(ok=True)


@app.route("/api/<any(departments,projects):kind>", methods=["GET", "POST"])
@app.patch("/api/<any(departments,projects):kind>/<int:resource_id>")
@login_required
def api_structure(kind, resource_id=None):
    try:
        if request.method == "GET":
            return jsonify(admin_directory(g.user["id"])[kind])
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or (resource_id is not None and resource_id >= 2**63):
            return jsonify(error="Invalid resource"), 400
        saved = save_structure(g.user["id"], kind, resource_id, data)
    except PermissionError:
        return jsonify(error="Forbidden"), 403
    except ValueError as error:
        return jsonify(error=str(error)), 400
    except IntegrityError:
        return jsonify(error="Название или доска уже используются"), 409
    if saved is None:
        return jsonify(error="Not found"), 404
    return jsonify(id=saved), 201 if resource_id is None else 200


@app.route("/api/projects/<int:project_id>/members", methods=["GET", "PUT"])
@login_required
def api_project_members(project_id):
    if project_id >= 2**63:
        return jsonify(error="Not found"), 404
    data = request.get_json(silent=True) if request.method == "PUT" else None
    if request.method == "PUT" and (not isinstance(data, dict) or data.get("user_id") is None or "role" not in data):
        return jsonify(error="Invalid membership"), 400
    try:
        return jsonify(project_members(g.user["id"], project_id, **({"user_id": data["user_id"], "role": data["role"]} if data else {})))
    except PermissionError:
        return jsonify(error="Forbidden"), 403
    except ValueError as error:
        return jsonify(error=str(error)), 400


@app.put("/api/boards/<int:board_id>/scope")
@login_required
def api_board_scope(board_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or board_id >= 2**63:
        return jsonify(error="Invalid board"), 400
    try:
        set_board_scope(g.user["id"], board_id, data)
    except PermissionError:
        return jsonify(error="Forbidden"), 403
    except ValueError as error:
        return jsonify(error=str(error)), 400
    return jsonify(ok=True)

@app.template_global()
def workspace_navigation(active_board_id=None, boards=None):
    user_id = g.user["id"]
    if boards is None:
        boards = get_boards(user_id) + get_boards_shared_with_user(user_id)
    projects, departments, shared, personal = {}, {}, [], []
    board_ids = json.dumps([board["id"] for board in boards])
    with closing(get_connection()) as conn:
        projects.update((row["id"], {"name": row["name"], "boards": []}) for row in conn.execute("""SELECT id, name FROM projects p
            WHERE archived_at IS NULL AND (owner_id = ? OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id = p.id AND pm.user_id = ?)
              OR id IN (SELECT project_id FROM boards WHERE id IN (SELECT value FROM json_each(?)))) ORDER BY name, id""",
            (user_id, user_id, board_ids)))
        by_route = {}
        for row in conn.execute("""SELECT id, name, routing_board_id FROM departments WHERE id IN
            (SELECT department_id FROM boards WHERE id IN (SELECT value FROM json_each(?))
             UNION SELECT department_id FROM department_members WHERE user_id = ?)
            OR routing_board_id IN (SELECT value FROM json_each(?)) ORDER BY name, id""", (board_ids, user_id, board_ids)):
            departments[row["id"]] = {"name": row["name"], "boards": []}
            by_route[row["routing_board_id"]] = row["id"]
        counts = dict(conn.execute(f"""SELECT COUNT(CASE WHEN {TASK_ASSIGNED} THEN 1 END) AS mine,
            COUNT(CASE WHEN {TASK_ASSIGNED_BY} THEN 1 END) AS assigned
            {TASK_FROM} WHERE {TASK_READ} AND t.archived_at IS NULL AND COALESCE(c.is_done, 0) = 0
            AND ({TASK_ASSIGNED} OR ({TASK_ASSIGNED_BY}))""", (user_id,)).fetchone())
    for board in boards:
        project = projects.get(board["project_id"])
        department = departments.get(board["department_id"] or by_route.get(board["id"]))
        target = project or department
        if target is not None:
            target["boards"].append(board)
        else:
            (personal if board["user_id"] == user_id else shared).append(board)
    if active_board_id not in {board["id"] for board in boards}:
        active_board_id = None
    editable = [board["id"] for board in boards if board.get("role", "editor") == "editor"]
    current = active_board_id or session.get("active_board_id")
    return {"projects": projects, "departments": departments, "shared": shared, "personal": personal,
            "counts": counts, "role": employee_scope(user_id), "active_id": active_board_id,
            "edit_board": current if current in editable else next(iter(editable), None)}


@app.get("/api/workspace/search")
@login_required
def workspace_search():
    query = request.args.get("q", "").strip()
    if not 0 < len(query) <= 120:
        return jsonify(error="Invalid query"), 400
    user_id = g.user["id"]
    needle = query.casefold()
    tasks, _ = list_tasks(user_id, scope="all", query=query, limit=8)
    boards = get_boards(user_id) + get_boards_shared_with_user(user_id)
    directory = sorted(boards, key=lambda board: (board["name"].casefold(), board["id"]))
    with closing(get_connection()) as conn:
        project_ids = json.dumps([board["project_id"] for board in boards if board["project_id"] is not None])
        conn.create_function("casefold", 1, str.casefold, deterministic=True)
        projects = conn.execute("""SELECT id, name FROM projects p WHERE archived_at IS NULL AND instr(casefold(name), ?) > 0
            AND (owner_id = ? OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id=p.id AND pm.user_id=?)
                 OR id IN (SELECT value FROM json_each(?))) ORDER BY name,id LIMIT 6""", (needle, user_id, user_id, project_ids)).fetchall()
        people = dict(conn.execute(f"""WITH visible_people AS (SELECT DISTINCT u.id, COALESCE(NULLIF(u.full_name,''), NULLIF(u.username,''), '#' || u.id) AS name
            {TASK_FROM} JOIN task_assignees a ON a.task_id=t.id JOIN users u ON u.id=a.user_id
            WHERE {TASK_READ} AND t.archived_at IS NULL AND u.admission_status='active')
            SELECT id,name FROM visible_people WHERE instr(casefold(name),?)>0 OR '#' || id=?
            ORDER BY casefold(name),id LIMIT 6""", (user_id, needle, needle)))
    board_id = request.args.get("board_id", type=int)
    if any(board["id"] == board_id and board.get("role", "editor") == "editor" for board in boards):
        for person_id, name in get_board_assignees(board_id).items():
            if needle in name.casefold() or needle == f"#{person_id}":
                people.setdefault(person_id, name)
    return jsonify(
        tasks=[{"label": task["title"], "detail": f"CKKO-{task['id']}", "url": url_for("task_page", task_id=task["id"])} for task in tasks],
        boards=[{"label": board["name"], "url": url_for("board", board_id=board["id"])} for board in directory if needle in board["name"].casefold()][:6],
        projects=[{"label": row["name"], "url": url_for("tasks_page", project_id=row["id"])} for row in projects],
        people=[{"label": name, "url": url_for("tasks_page", assignee_id=person_id)}
                for person_id, name in sorted(people.items(), key=lambda item: (item[1].casefold(), item[0]))[:6]],
    )


@app.template_global()
def workspace_view_url(endpoint, board_id, **overrides):
    keep = {"q", "status", "priority", "due", "due_from", "due_to", "column_id", "department_id", "project_id", "assignee_id",
            "setter_id", "tag_id", "sort", "subtasks", "assigned_to_me", "created_by_me", "unassigned", "estimate_state"}
    query = {key: value for key, value in request.args.items() if key in keep and value}
    return url_for(endpoint, board_id=board_id, **(query | overrides))


@app.route("/")
@login_required
def board():
    user = get_current_user()
    lang = session.get("lang", "ru")

    # resolve active board
    requested_board = request.args.get("board_id", type=int)
    board_id = requested_board or session.get("active_board_id")
    boards = get_boards(user["id"])
    shared_boards = get_boards_shared_with_user(user["id"])
    all_boards = boards + shared_boards

    if requested_board is not None and not any(b["id"] == requested_board for b in all_boards):
        return page_error(404, tr("Доска недоступна", "Board unavailable"))

    if not all_boards:
        session.pop("active_board_id", None)
        return render_template("workspace_empty.html", boards=[], shared_boards=[], column_templates=get_column_templates(user["id"], lang))
    active_board = next((b for b in all_boards if b["id"] == board_id), all_boards[0])

    session["active_board_id"] = active_board["id"]
    is_owner = active_board["user_id"] == user["id"]

    try:
        filters = task_filters(scope="board", sort="position", board_id=active_board["id"], limit=None)
    except ValueError:
        return page_error(400, tr("Некорректные фильтры", "Invalid filters"),
                          recovery=url_for("board", board_id=active_board["id"]), action=tr("Сбросить фильтры", "Reset filters"))
    columns_data = filtered_columns(user["id"], filters)

    # show board owner's tags when viewing a shared board
    tag_owner_id = active_board["user_id"] if not is_owner else user["id"]
    tags = get_tags(tag_owner_id)
    members = get_board_members(active_board["id"])
    assignees = get_board_assignees(active_board["id"])
    departments = get_departments(active_board["user_id"], user["id"])

    return render_template(
        "board.html",
        user=user,
        boards=boards,
        shared_boards=shared_boards,
        active_board=active_board,
        board_signature=board_signature(columns_data),
        board_filters=filters,
        filter_options=task_filter_options(user["id"], filters),
        filter_reset=url_for("board", board_id=active_board["id"]),
        is_owner=is_owner,
        readonly=not user_can_edit_board(active_board["id"], user["id"]),
        columns=columns_data,
        column_templates=get_column_templates(user["id"], lang),
        tags=tags,
        members=members if is_owner else [],
        assignees=assignees,
        assignee_avatar=assignee_avatar,
        departments=departments,
        lang=lang,
        priority_labels=PRIORITY_LABELS,
        board_colors={color: tr(*names) for color, names in BOARD_COLORS.items()},
        destinations=boards + [candidate for candidate in shared_boards if candidate["role"] == "editor"],
        column_data=[{key: col[key] for key in ("id", "name", "position", "is_done", "key")} for col in columns_data],
    )


def filtered_columns(user_id, filters):
    page_size = 40
    columns = get_columns(filters["board_id"])
    query = {key: value for key, value in request.args.items() if key not in ("board_id", "column_id", "cursor", "offset", "limit", "task_id")}
    for col in columns:
        if filters.get("column_id", col["id"]) != col["id"]:
            col.update(tasks=[], total=0, next_task=None)
            continue
        tasks, total, _, _ = list_tasks(user_id, **{**filters, "column_id": col["id"], "limit": page_size + 1}, counted=True)
        col.update(tasks=tasks[:page_size], total=total, next_task=tasks[page_size]["id"] if len(tasks) > page_size else None,
                   list_url=url_for("tasks_page", **query, board_id=filters["board_id"], column_id=col["id"]))
    return columns


def board_signature(columns):
    return sha256(json.dumps([(col["id"], col["name"], col["is_done"], col["total"], col["next_task"], [(task["id"], task["version"], task["position"], task["unread_comments"],
                                task["assignees"], task["deadline_status"], *(task[key] for key in TASK_PROGRESS_FIELDS + EFFORT_FIELDS))
                              for task in col["tasks"]]) for col in columns], ensure_ascii=False).encode()).hexdigest()


@app.get("/api/boards/<int:board_id>/sync")
@login_required
def api_board_sync(board_id):
    user_id = g.user["id"]
    if board_id >= 2**63 or not get_board(board_id, user_id):
        return jsonify(error="Not found"), 404
    try:
        columns = filtered_columns(user_id, task_filters(scope="board", sort="position", board_id=board_id, limit=None))
    except ValueError:
        return jsonify(error="Invalid filters"), 400
    return jsonify(signature=board_signature(columns), can_edit=user_can_edit_board(board_id, user_id))


@app.route("/set-lang/<lang>")
def set_lang(lang):
    if lang in ("ru", "en"):
        session["lang"] = lang
    next_url = request.args.get("next", "")
    if next_url == "/login":
        path = _next_path(request.args.get("return_to", ""))
        return redirect(url_for("login", next=path) if path != "/" else url_for("login"))
    return redirect(_next_path(next_url))


# ── Board API ─────────────────────────────────────────────────────────────────

@app.route("/api/boards", methods=["GET"])
@login_required
def api_get_boards():
    user = get_current_user()
    return jsonify(get_boards(user["id"]))


@app.route("/api/boards", methods=["POST"])
@login_required
def api_add_board():
    user = get_current_user()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid board"}), 400
    name = data.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if not name:
        return jsonify({"error": "Name required"}), 400
    color = data.get("color", "#5b6af0")
    if not isinstance(color, str):
        return jsonify({"error": "Invalid board color"}), 400
    template_id = data.get("template_id", "")
    if not isinstance(template_id, str):
        return jsonify({"error": "invalid_template"}), 400
    columns = None
    if template_id:
        template = get_column_templates(user["id"], session.get("lang", "ru")).get(template_id)
        if template is None:
            return jsonify({"error": "template_not_found"}), 404
        columns = template["columns"]
    board = add_board(user["id"], name, color.strip() or "#5b6af0", columns=columns)
    return jsonify(board), 201


@app.route("/api/boards/<int:board_id>", methods=["PATCH"])
@login_required
def api_update_board(board_id):
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    ok = update_board(board_id, user["id"], **{k: v for k, v in data.items() if k in ("name", "color")})
    if ok:
        return jsonify(get_board(board_id, user["id"]))
    return jsonify({"error": "Not found"}), 404


@app.route("/api/boards/<int:board_id>", methods=["DELETE"])
@login_required
def api_delete_board(board_id):
    user = get_current_user()
    try:
        ok = board_id < 2**63 and archive_board(board_id, user["id"])
    except TaskConflict as error:
        return jsonify(error=str(error)), 409
    if ok:
        return jsonify({"ok": True})
    return jsonify({"error": "Not found"}), 404


@app.post("/archive/boards/<int:board_id>/restore")
@login_required
def restore_archived_board(board_id):
    if not 0 < board_id < 2**63 or not archive_board(board_id, g.user["id"], restore=True):
        return page_error(404, tr("Доска недоступна", "Board unavailable"),
                          recovery=url_for("archive_page"), action=tr("Открыть архив", "Open archive"))
    return redirect(url_for("board", board_id=board_id), code=303)


# ── Column API ────────────────────────────────────────────────────────────────

@app.route("/api/column-templates", methods=["POST"])
@login_required
def api_save_column_template():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "invalid_template"}), 400
    name, columns = data.get("name"), data.get("columns")
    if not isinstance(name, str) or not isinstance(columns, list) or not all(isinstance(col, str) for col in columns):
        return jsonify({"error": "invalid_template"}), 400
    name = name.strip()
    columns = [col.strip() for col in columns]
    if (
        not 1 <= len(name) <= 60 or len(name.splitlines()) != 1
        or not 1 <= len(columns) <= 30
        or any(not 1 <= len(col) <= 60 or len(col.splitlines()) != 1 for col in columns)
        or len({col.casefold() for col in columns}) != len(columns)
    ):
        return jsonify({"error": "invalid_template"}), 400
    if name.casefold() == "agile":
        return jsonify({"error": "template_name_taken"}), 409
    template_id = save_column_template(g.user["id"], name, columns)
    if template_id is None:
        return jsonify({"error": "template_name_taken"}), 409
    return jsonify({"id": str(template_id), "name": name, "columns": columns}), 201


@app.route("/api/boards/<int:board_id>/column-template", methods=["PUT"])
@login_required
def api_apply_column_template(board_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("template_id"), str):
        return jsonify({"error": "invalid_template"}), 400
    user_id = g.user["id"]
    template = get_column_templates(user_id, session.get("lang", "ru")).get(data["template_id"])
    if template is None:
        return jsonify({"error": "template_not_found"}), 404
    if not apply_column_template(board_id, user_id, template["columns"]):
        return jsonify({"error": "template_forbidden"}), 403
    return jsonify({"ok": True})


@app.route("/api/boards/<int:board_id>/columns", methods=["GET"])
@login_required
def api_get_columns(board_id):
    user = get_current_user()
    if not get_board(board_id, user["id"]):
        return jsonify({"error": "Not found"}), 404
    return jsonify(get_columns(board_id))


@app.get("/api/boards/<int:board_id>/task-fields")
@login_required
def api_task_fields(board_id):
    user_id = g.user["id"]
    if not 0 < board_id < 2**63 or not user_can_edit_board(board_id, user_id):
        return jsonify(error="Not found"), 404
    target = get_board(board_id, user_id)
    if not target:
        return jsonify(error="Not found"), 404
    owner = target["user_id"]
    return jsonify(columns=get_columns(board_id), assignees=get_board_assignees(board_id),
                   tags=get_tags(owner), departments=get_departments(owner, user_id))


@app.route("/api/boards/<int:board_id>/columns", methods=["POST"])
@login_required
def api_add_column(board_id):
    user = get_current_user()
    if not user_can_edit_board(board_id, user["id"]):
        return jsonify({"error": "Not found"}), 404
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Name required"}), 400
    col = add_column(board_id, name)
    return jsonify(col), 201


@app.route("/api/boards/<int:board_id>/columns/order", methods=["PUT"])
@login_required
def api_reorder_columns(board_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid column order"}), 400
    previous_ids = data.get("previous_column_ids")
    column_ids = data.get("column_ids")
    for order in (previous_ids, column_ids):
        if not isinstance(order, list) or not order or any(type(item) is not int or item <= 0 for item in order):
            return jsonify({"error": "Invalid column order"}), 400
    if (
        len(previous_ids) != len(column_ids)
        or len(set(previous_ids)) != len(previous_ids)
        or set(previous_ids) != set(column_ids)
    ):
        return jsonify({"error": "Invalid column order"}), 400

    try:
        saved = reorder_columns(board_id, g.user["id"], previous_ids, column_ids)
    except PermissionError:
        return jsonify({"error": "Forbidden"}), 403
    if not saved:
        return jsonify({"error": "The board columns changed"}), 409
    return jsonify({"column_ids": column_ids})


@app.patch("/api/boards/<int:board_id>/columns/<int:col_id>")
@login_required
def api_update_column(board_id, col_id):
    data = request.get_json(silent=True)
    name = data.get("name") if isinstance(data, dict) else None
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
        return jsonify(error="Invalid column name"), 400
    ok = max(board_id, col_id) < 2**63 and update_column(col_id, board_id, g.user["id"], name=name.strip())
    if ok:
        return jsonify({"ok": True})
    return jsonify({"error": "Not found"}), 404


@app.delete("/api/boards/<int:board_id>/columns/<int:col_id>")
@login_required
def api_delete_column(board_id, col_id):
    try:
        ok = max(board_id, col_id) < 2**63 and delete_column(col_id, board_id, g.user["id"])
    except TaskConflict as error:
        return jsonify(error=str(error)), 409
    if ok:
        return jsonify({"ok": True})
    return jsonify({"error": "Not found"}), 404


# ── Task API ──────────────────────────────────────────────────────────────────

@app.get("/api/tasks/<int:task_id>")
@login_required
def api_get_task(task_id):
    task = get_task(task_id, g.user["id"]) if task_id < 2**63 else None
    if task is None:
        return jsonify(error="Not found"), 404
    return jsonify(task_dto(task))


@app.get("/tasks/<int:task_id>")
@login_required
def task_page(task_id):
    task = get_task(task_id, g.user["id"]) if 0 < task_id < 2**63 else None
    if task is None:
        return page_error(404, tr("Задача недоступна", "Task unavailable"))
    user_id = g.user["id"]
    destinations = [candidate for candidate in get_boards(user_id) + get_boards_shared_with_user(user_id)
                    if candidate.get("role", "editor") == "editor"] if task["can_edit"] else []
    columns = get_columns(task["board_id"]) if task["can_transition"] or task["archived_at"] and task["can_archive"] else []
    return render_template("task.html", task=task, destinations=destinations,
                           restore_columns=columns if task["archived_at"] else [],
                           status_columns=columns if task["can_edit"] and task["can_transition"] else next_task_columns(task, columns),
                           today=work_now().date().isoformat(), priority_labels=PRIORITY_LABELS,
                           bot_username=BOT_USERNAME, embedded=request.args.get("panel") == "1"), 200, {"X-Frame-Options": "SAMEORIGIN"}


def next_task_columns(task, columns):
    if not task["can_transition"]:
        return []
    index = next((i + 1 for i, column in enumerate(columns) if column["id"] == task["column_id"]), 0)
    return columns[index:index + 1]


@app.get("/api/tasks/<int:task_id>/events")
@login_required
def api_task_events(task_id):
    cursor = request.args.get("cursor", type=int)
    limit = request.args.get("limit", 30, type=int)
    if not 1 <= limit <= 100 or ("cursor" in request.args and (cursor is None or not 0 < cursor < 2**63)):
        return jsonify(error="Invalid pagination"), 400
    events = task_events(task_id, g.user["id"], cursor, limit) if 0 < task_id < 2**63 else None
    return jsonify(events) if events is not None else (jsonify(error="Not found"), 404)


@app.template_global()
def assignee_avatar(person):
    # Permute distinct RGB triples, keeping every ring saturated and dark enough on white.
    sector, tone = divmod((person["user_id"] - 1) * 149567 % (6 * 32**3), 32**3)
    low, high = 38 + tone % 32, 144 + tone // 32 % 32
    middle = low + 6 + (tone // 1024) * 2
    rgb = ((high, middle, low), (middle, high, low), (low, high, middle),
           (low, middle, high), (middle, low, high), (high, low, middle))[sector]
    initials = "".join(word[0].upper() for word in person["name"].lstrip("@#").split()[:2]) or "?"
    if "photo_users" not in g:
        with closing(get_connection()) as conn:
            g.photo_users = {row[0] for row in conn.execute("""SELECT DISTINCT p.user_id FROM profile_photos p
                JOIN users u ON u.id=p.user_id WHERE u.admission_status='active'""")}
    return {"initials": initials, "color": "#%02x%02x%02x" % rgb,
            "url": url_for("user_avatar", user_id=person["user_id"]) if person["user_id"] in g.photo_users else None}


def task_dto(task):
    return {"number": f"CKKO-{task['id']}", "parent_task_id": task["visible_parent_id"],
            # Receipts written before the timer store the original creation snapshot.
            "column_entered_at": task["column_entered_at"] if "column_entered_at" in task else
            int(datetime.fromisoformat(task["created_at"]).replace(tzinfo=timezone.utc).timestamp()),
            "assignees": [{**person, "avatar": assignee_avatar(person)} for person in task["assignees"]],
            "sender_avatar": None if task["self_assigned"] else assignee_avatar({"user_id": task["sender_id"], "name": task["sender_name"]}),
             "description_html": render_description(task["description"]),
             "description_preview": render_description(task["description"], plain=True), **{key: task[key] for key in (
        "id", "title", "description", "priority", "deadline", "tags", "assignee_id", "column_id", "col_name", "is_done",
        "board_id", "department_id", "project_id", "origin_board_id", "version", "created_at", "updated_at", "planned_start", "completed_at", "archived_at", "deadline_status",
        "can_open_board", "can_edit", "can_transition", "can_archive", "sender_name", "self_assigned", "unread_comments", "is_subtask", "work_kind",
    ) + TASK_PROGRESS_FIELDS + EFFORT_FIELDS}}


def task_filters(*, scope=None, sort="id", board_id=None, limit=50, archived=False):
    args = request.args
    scope = scope if scope is not None else args.get("scope", "mine")
    flags = ("assigned_to_me", "created_by_me", "unassigned")
    defaults = {"status": "", "priority": "", "due": "", "estimate_state": "", "sort": sort, "subtasks": "1", **dict.fromkeys(flags, "0")}
    allowed = {"status": ("", "open", "done"), "priority": ("", "low", "medium", "high"),
               "due": ("", "none", "overdue", "today", "week"), "sort": TASK_SORTS, "estimate_state": ("", "missing", "partial", "complete"),
               **dict.fromkeys((*flags, "subtasks"), ("0", "1"))}
    values = {key: args.get(key, default) or default for key, default in defaults.items()}
    if scope not in ("mine", "created", "assigned_by", "board", "all") or any(value not in allowed[key] for key, value in values.items()):
        raise ValueError("Invalid filters")
    for key in ("board_id", "department_id", "project_id", "column_id", "assignee_id", "setter_id", "tag_id", "cursor", "offset", "limit"):
        raw = args.get(key)
        if raw:
            if not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) >= 2**63:
                raise ValueError("Invalid filter ID")
            values[key] = int(raw)
    if board_id is not None:
        values["board_id"] = board_id
    if limit is None:
        for key in ("offset", "cursor", "limit"):
            values.pop(key, None)
    elif values.get("limit", limit) > 100 or values.get("offset", 0) > 1000000:
        raise ValueError("Invalid pagination")
    if values.get("cursor") and (values["sort"] != "id" or values.get("offset")):
        raise ValueError("Invalid pagination")
    if values["sort"] == "id" and values.get("offset"):
        raise ValueError("Use cursor for ID order")
    for key in ("due_from", "due_to"):
        if raw := args.get(key):
            if date.fromisoformat(raw).isoformat() != raw:
                raise ValueError("Invalid date")
            values[key] = raw
    if values.get("due_from", "") > values.get("due_to", "9999-12-31"):
        raise ValueError("Inverted dates")
    query = args.get("q", "").strip()
    if len(query) > 200 or scope == "board" and "board_id" not in values:
        raise ValueError("Invalid filters")
    values.update(scope=scope, archived=archived, query=query, limit=values.get("limit", limit),
                  status={"": None, "open": 0, "done": 1}[values["status"]], priority=values["priority"] or None,
                  due=values["due"] or None, estimate_state=values["estimate_state"] or None,
                  **{key: values[key] == "1" for key in (*flags, "subtasks")})
    return values


def task_filter_options(user_id, filters):
    result = {key: {} for key in ("board_id", "department_id", "project_id", "column_id", "assignee_id", "setter_id", "tag_id")}
    with closing(get_connection()) as conn:
        # Only names already visible through a task, not the organization directory.
        board_id = filters.get("board_id") if filters["scope"] == "board" else None
        rows = conn.execute(f"""SELECT DISTINCT t.board_id, scoped_board.name AS board_name, t.department_id, d.name AS department_name,
            scoped_board.project_id, p.name AS project_name, t.column_id, c.name AS col_name,
            t.setter_id, COALESCE(NULLIF(u.full_name,''), NULLIF(u.username,''), '#' || u.id) AS setter_name,
            a.user_id AS assignee_id, COALESCE(NULLIF(assignee.full_name,''), NULLIF(assignee.username,''), '#' || a.user_id) AS assignee_name,
            g.id AS tag_id, g.name AS tag_name {TASK_FROM}
            LEFT JOIN departments d ON d.id=t.department_id LEFT JOIN projects p ON p.id=scoped_board.project_id
            LEFT JOIN users u ON u.id=t.setter_id
            LEFT JOIN task_assignees a ON a.task_id=t.id LEFT JOIN users assignee ON assignee.id=a.user_id
            LEFT JOIN task_tags tt ON tt.task_id=t.id LEFT JOIN tags g ON g.id=tt.tag_id
            WHERE {TASK_READ} AND (t.archived_at IS NOT NULL)=? AND (? IS NULL OR t.board_id=?)""",
            (user_id, filters["archived"], board_id, board_id))
        for row in rows:
            for key, field in (("board_id", "board_name"), ("department_id", "department_name"), ("project_id", "project_name"),
                               ("column_id", "col_name"), ("setter_id", "setter_name"), ("tag_id", "tag_name"), ("assignee_id", "assignee_name")):
                if row[key] is not None and row[field]:
                    result[key][row[key]] = row[field]
    return {key: sorted(items.items(), key=lambda pair: (pair[1].casefold(), pair[0])) for key, items in result.items()}


@app.get("/api/tasks")
@login_required
def api_list_tasks():
    archive = request.args.get("archived", "0")
    try:
        if archive not in ("0", "1"):
            raise ValueError("Invalid archive filter")
        filters = task_filters(archived=archive == "1")
    except ValueError:
        return jsonify(error="Invalid filters"), 400
    if filters["scope"] == "board" and not get_board(filters["board_id"], g.user["id"]):
        return jsonify(error="Not found"), 404
    tasks, total, _, next_page = list_tasks(g.user["id"], **filters, counted=True)
    return jsonify(tasks=[task_dto(task) for task in tasks], next_cursor=next_page if filters["sort"] == "id" else None,
                    next_offset=next_page if filters["sort"] != "id" else None, total=total)


@app.route("/api/tasks/<int:task_id>/subtasks", methods=["GET", "POST"])
@login_required
def api_subtasks(task_id):
    if not 0 < task_id < 2**63:
        return jsonify(error="Not found"), 404
    user_id = g.user["id"]
    if request.method == "GET":
        cursor = request.args.get("cursor", type=int)
        if "cursor" in request.args and (cursor is None or not 0 < cursor < 2**63):
            return jsonify(error="Invalid pagination"), 400
        result = task_subtasks(task_id, user_id, cursor=cursor)
        return jsonify(result) if result is not None else (jsonify(error="Not found"), 404)
    data = request.get_json(silent=True)
    key = request.headers.get("Idempotency-Key", "")
    if not isinstance(data, dict) or data.keys() - {"title", "description", "column_id", "version", "deadline", "priority", "assignee_id", "co_assignee_ids", "estimates", "work_kind"}:
        return jsonify(error="Invalid subtask"), 400
    version, column = data.get("version"), data.get("column_id")
    if (type(version) is not int or not 0 < version < 2**63 or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", key)
            or column is not None and (type(column) is not int or not 0 < column < 2**63)):
        return jsonify(error="Parent version and Idempotency-Key required"), 400
    task = get_task(task_id, user_id)
    if task is None:
        return jsonify(error="Not found"), 404
    try:
        child = add_task(user_id, task["board_id"], column, data.get("title"), description=data.get("description", ""),
                         priority=data.get("priority", "medium"), deadline=data.get("deadline"), assignee_id=data.get("assignee_id"),
                         co_assignee_ids=data.get("co_assignee_ids"), parent_task_id=task_id, parent_version=version,
                         estimates=data.get("estimates"), work_kind=data.get("work_kind", "task"), request_key=key, source_kind="web")
    except PermissionError:
        return jsonify(error="Not found"), 404
    except TaskConflict as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        return task_validation_error(exc)
    return jsonify(task_dto(child)), 201


@app.get("/api/tasks/<int:task_id>/checklists")
@login_required
def api_list_checklists(task_id):
    result = list_checklists(task_id, g.user["id"]) if 0 < task_id < 2**63 else None
    return jsonify(result) if result is not None else (jsonify(error="Not found"), 404)


@app.post("/api/tasks/<int:task_id>/checklists", defaults={"operation": "list.create"})
@app.put("/api/tasks/<int:task_id>/checklists/order", defaults={"operation": "list.order"})
@app.route("/api/checklists/<int:checklist_id>", methods=["PATCH", "DELETE"])
@app.post("/api/checklists/<int:checklist_id>/items", defaults={"operation": "item.create"})
@app.put("/api/checklists/<int:checklist_id>/items/order", defaults={"operation": "item.order"})
@app.route("/api/checklist-items/<int:item_id>", methods=["PATCH", "DELETE"])
@app.put("/api/checklist-items/<int:item_id>/completion", defaults={"operation": "item.toggle"})
@login_required
def api_write_checklist(task_id=None, checklist_id=None, item_id=None, operation=None):
    if any(value is not None and not 0 < value < 2**63 for value in (task_id, checklist_id, item_id)):
        return jsonify(error="Not found"), 404
    if operation is None:
        operation = ("item" if item_id is not None else "list") + (".delete" if request.method == "DELETE" else ".edit")
    try:
        result = write_checklist(g.user["id"], operation, request.get_json(silent=True), task_id=task_id, checklist_id=checklist_id, item_id=item_id)
    except TaskConflict as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return (jsonify(result), 201 if operation.endswith(".create") else 200) if result else (jsonify(error="Not found"), 404)


@app.get("/archive")
@app.get("/tasks", endpoint="tasks_page")
@app.get("/my-tasks", endpoint="my_tasks_page")
@app.get("/assigned-by-me", endpoint="assigned_tasks_page")
@login_required
def archive_page():
    scope, titles = {"archive_page": ("all", ("Архив задач", "Task archive")), "tasks_page": ("all", ("Все доступные задачи", "All accessible tasks")),
                     "my_tasks_page": ("mine", ("Мои задачи", "My tasks")), "assigned_tasks_page": ("assigned_by", ("Поставленные мной", "Assigned by me"))}[request.endpoint]
    user_id = g.user["id"]
    board_id = request.args.get("board_id", 0, type=int)
    listed_board = get_board(board_id, user_id) if request.endpoint == "tasks_page" and 0 < board_id < 2**63 else None
    personal = scope in ("mine", "assigned_by")
    grouped = personal and not request.args.get("sort")
    try:
        filters = task_filters(scope="board" if listed_board else scope, sort="position" if listed_board else "deadline" if personal else "created",
                               archived=request.endpoint == "archive_page")
    except ValueError:
        return page_error(400, tr("Некорректные фильтры", "Invalid filters"),
                          recovery=url_for(request.endpoint, board_id=listed_board["id"] if listed_board else None),
                          action=tr("Сбросить фильтры", "Reset filters"))
    now = work_now()
    tasks, total, offset, next_page = list_tasks(user_id, **filters, counted=True, now=now, open_first=grouped)
    groups = {"": tasks}
    if grouped:
        groups = {tr("Просрочено", "Overdue"): [], tr("Сегодня", "Today"): [], tr("На этой неделе", "This week"): [],
                  tr("Позже", "Later"): [], tr("Без срока", "No deadline"): [], tr("Завершено", "Completed"): []}
        overdue, today, week, later, no_due, done = groups.values()
        day = now.date().isoformat()
        week_end = (now.date() + timedelta(days=6 - now.weekday())).isoformat()
        for task in tasks:
            due = task["deadline"]
            bucket = done if task["is_done"] else no_due if not due else overdue if task["deadline_status"] == "overdue" else today if due[:10] == day else week if due[:10] <= week_end else later
            bucket.append(task)
    link_args = {key: value for key, value in request.args.items() if value and key not in ("offset", "cursor")}
    page_key = "cursor" if filters["sort"] == "id" else "offset"
    previous = url_for(request.endpoint, **link_args, **({page_key: offset - filters["limit"]}
                if offset > filters["limit"] else {})) if offset or filters.get("cursor") else None
    return render_template("archive.html", tasks=tasks, task_groups=groups, personal=personal, title=tr(*titles), archived=filters["archived"], listed_board=listed_board,
                           archived_boards=get_boards(user_id, archived=True) if filters["archived"] else [],
                           previous=previous, following=url_for(request.endpoint, **link_args, **{page_key: next_page}) if next_page else None,
                             filter_options=task_filter_options(user_id, filters),
                             filter_reset=url_for(request.endpoint, **({"board_id": listed_board["id"]} if listed_board else {})),
                            priority_labels=PRIORITY_LABELS, total=total)


@app.post("/archive/<int:task_id>/restore")
@login_required
def restore_archived_task(task_id):
    version = request.form.get("version", type=int)
    column_id = request.form.get("column_id", type=int)
    if (not (0 < task_id < 2**63 and version is not None and 0 < version < 2**63)
            or column_id is not None and not 0 < column_id < 2**63):
        return page_error(400, tr("Некорректная версия задачи", "Invalid task version"),
                          recovery=url_for("archive_page"), action=tr("Открыть архив", "Open archive"))
    try:
        task, _ = update_task(task_id, g.user["id"], {"column_id": column_id} if column_id else {},
                              version=version, action="restore", source_kind="web")
    except (TaskConflict, ValueError):
        return page_error(409, tr("Не удалось восстановить задачу", "Could not restore the task"),
                          recovery=url_for("archive_page"), action=tr("Открыть архив заново", "Reopen archive"))
    if not task:
        return page_error(404, tr("Задача недоступна", "Task unavailable"),
                          recovery=url_for("archive_page"), action=tr("Открыть архив", "Open archive"))
    return redirect(url_for("archive_page"), code=303)

def task_validation_error(error):
    if session.get("lang", "ru") == "ru":
        if isinstance(error, InvalidAssignee):
            return jsonify({"error": "Выберите доступного исполнителя"}), 400
        if isinstance(error, InvalidDepartment):
            return jsonify({"error": "Отдел или исполнитель недоступен. Обновите страницу."}), 400
    return jsonify({"error": str(error)}), 400


@app.route("/api/tasks", methods=["POST"])
@login_required
def api_add_task():
    user_id = g.user["id"]
    request_key = request.headers.get("Idempotency-Key")
    if request_key is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_key):
        return jsonify(error="Invalid Idempotency-Key"), 400
    try:
        with ExitStack() as resources:
            files, root = [], None
            if request.mimetype == "multipart/form-data":
                if request_key is None:
                    return jsonify(error="Idempotency-Key required"), 400
                request.max_form_parts = MAX_ITEMS + 1
                root = resources.enter_context(upload_slot())
                files = request.files.getlist("files")
                if set(request.form) != {"task"} or len(request.form.getlist("task")) != 1 or set(request.files) != {"files"}:
                    return jsonify(error="Invalid multipart task"), 400
                data = json.loads(request.form["task"])
            else:
                data = request.get_json(silent=True)
            child_fields = {"title", "description", "column_id", "deadline", "planned_start", "priority", "assignee_id",
                            "co_assignee_ids", "estimates", "work_kind"}
            if not isinstance(data, dict):
                return jsonify(error="Invalid task"), 400
            if data.keys() - (child_fields | {"board_id", "tag_ids", "department_id", "target_department_id", "subtasks", "checklists", "links"}):
                return jsonify(error="Unknown task fields"), 400
            title = data.pop("title", None)
            if not isinstance(title, str) or not title.strip():
                return jsonify(error="Title required"), 400
            board_id = data.pop("board_id", session.get("active_board_id"))
            if type(board_id) is not int or not 0 < board_id < 2**63:
                return jsonify(error="Choose a board"), 400
            department, target = data.get("department_id"), data.get("target_department_id")
            if (department is not None and target is not None) or any(
                value is not None and (type(value) is not int or not 0 < value < 2**63) for value in (department, target)
            ):
                raise InvalidDepartment("Department unavailable")
            column_id = data.pop("column_id", None)
            children, checklists, links = (data.pop(field, []) for field in ("subtasks", "checklists", "links"))
            if not all(isinstance(value, list) for value in (children, checklists, links)) or max(len(children), len(checklists)) > 20:
                raise ValueError("Invalid task contents (up to 20 subtasks and 20 checklists)")
            if any(not isinstance(child, dict) or child.keys() - child_fields for child in children):
                raise ValueError("Invalid subtask")
            if any(value is not None and (type(value) is not int or not 0 < value < 2**63)
                   for value in (column_id, *(child.get("column_id") for child in children))):
                raise ValueError("Choose a column on this board")
            for entry in checklists:
                if (not isinstance(entry, dict) or entry.keys() != {"title", "items"}
                        or not isinstance(entry["items"], list) or len(entry["items"]) > 100):
                    raise ValueError("Invalid checklist (up to 100 items)")
                entry["title"] = checklist_text(entry["title"], item=False)
                entry["items"] = [checklist_text(item, item=True) for item in entry["items"]]
            if children or checklists or links or files:
                if request_key is None:
                    return jsonify(error="Idempotency-Key required"), 400
                prepared = resources.enter_context(stage_attachments(files, links, root))
                composition = {"subtasks": children, "checklists": checklists, "attachments": prepared[0]}
                with closing(get_connection()) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    task = add_task(user_id, board_id, column_id, title.strip(), **data, source_kind="web",
                                    request_key=request_key, connection=conn, composition=composition)
                    if not task.get("_replayed"):
                        add_initial_checklists(conn, task["id"], user_id, checklists)
                        save_attachments(conn, task["id"], user_id, prepared)
                    task = get_task(task["id"], user_id, connection=conn)
            else:
                task = add_task(user_id, board_id, column_id, title.strip(), **data, source_kind="web", request_key=request_key)
    except PermissionError:
        return jsonify({"error": "Forbidden"}), 403
    except TaskConflict as error:
        return jsonify(error=str(error), code="idempotency_conflict"), 409
    except ValueError as error:
        return task_validation_error(error)
    except RequestEntityTooLarge:
        return jsonify(error=tr("Превышен лимит загрузки", "Upload exceeds limits")), 413
    except BlockingIOError:
        return jsonify(error=tr("Загрузка занята. Повторите попытку.", "Upload slots busy. Try again.")), 429
    except OSError:
        app.logger.warning("task_create status=failed component=storage")
        return jsonify(error=tr("Хранилище вложений недоступно", "Attachment storage unavailable")), 503
    return jsonify(task_dto(task)), 201


@app.get("/api/tasks/<int:task_id>/assignees")
@login_required
def api_task_assignees(task_id):
    task = get_task(task_id, g.user["id"]) if 0 < task_id < 2**63 else None
    return jsonify(assignees=task["assignees"], version=task["version"]) if task else (jsonify(error="Not found"), 404)


@app.get("/api/tasks/<int:task_id>/assignment-options")
@login_required
def api_assignment_options(task_id):
    people = task_assignment_options(task_id, g.user["id"]) if 0 < task_id < 2**63 else None
    return jsonify(people=people) if people is not None else (jsonify(error="Not found"), 404)


@app.post('/api/tasks/<int:task_id>/<any(duplicate,"move-board"):action>')
@login_required
def api_task_board_operation(task_id, action):
    data = request.get_json(silent=True)
    fields = {"board_id", "column_id", "expected_version"}
    if not 0 < task_id < 2**63:
        return jsonify(error="Not found"), 404
    if not isinstance(data, dict) or data.keys() - (fields | {"options", "confirmation"}) or any(
            type(data.get(key)) is not int or not 0 < data[key] < 2**63 for key in fields):
        return jsonify(error="Выберите доску и столбец; версия задачи обязательна."), 400
    options = data.get("options", {})
    names = {"assignees", "dates", "subtasks", "plan"} if action == "duplicate" else set()
    if (not isinstance(options, dict) or options.keys() - names or any(type(value) is not bool for value in options.values())):
        return jsonify(error="Некорректные параметры копии"), 400
    key = request.headers.get("Idempotency-Key", "")
    confirmation = data.get("confirmation")
    if "confirmation" in data and (not isinstance(confirmation, str) or not re.fullmatch(r"[0-9a-f]{64}", confirmation)
            or action == "duplicate" and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", key)):
        return jsonify(error="Повторите предпросмотр перед подтверждением"), 400
    try:
        result = task_board_operation(task_id, g.user["id"], action, board_id=data["board_id"], column_id=data["column_id"],
                                      version=data["expected_version"], options={name: options.get(name, False) for name in names},
                                      signing_key=app.secret_key.encode(), confirmation=confirmation, request_key=key)
    except PermissionError:
        return jsonify(error="Задача или целевая доска недоступна"), 404
    except TaskConflict as exc:
        current = get_task(task_id, g.user["id"])
        if not current or not current["can_edit"]:
            return jsonify(error="Задача или целевая доска недоступна"), 404
        if current["version"] != data["expected_version"]:
            return jsonify(error=str(exc), current=task_dto(current)), 409
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        return task_validation_error(exc)
    return (jsonify(task_dto(result)), 201 if action == "duplicate" else 200) if confirmation else jsonify(result)


@app.get("/api/tasks/<int:task_id>/comments")
@login_required
def api_list_comments(task_id):
    cursor = request.args.get("cursor", type=int)
    if "cursor" in request.args and (cursor is None or not 0 < cursor < 2**63):
        return jsonify(error="Invalid pagination"), 400
    result = list_comments(task_id, g.user["id"], cursor=cursor) if 0 < task_id < 2**63 else None
    return jsonify(result) if result is not None else (jsonify(error="Not found"), 404)


@app.post("/api/tasks/<int:task_id>/comments/read")
@login_required
def api_mark_comments_read(task_id):
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.keys() != {"ids"}:
        return jsonify(error="Invalid comments"), 400
    try:
        unread = mark_comments_read(task_id, g.user["id"], body["ids"]) if 0 < task_id < 2**63 else None
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(unread=unread) if unread is not None else (jsonify(error="Not found"), 404)


@app.get("/api/tasks/<int:task_id>/mention-candidates")
@login_required
def api_mention_candidates(task_id):
    try:
        people = mention_candidates(task_id, g.user["id"], request.args.get("q", "")) if 0 < task_id < 2**63 else None
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(people=people) if people is not None else (jsonify(error="Not found"), 404)


@app.post("/api/tasks/<int:task_id>/comments")
@app.route("/api/comments/<int:comment_id>", methods=["PATCH", "DELETE"])
@login_required
def api_write_comment(task_id=None, comment_id=None):
    if any(value is not None and not 0 < value < 2**63 for value in (task_id, comment_id)):
        return jsonify(error="Not found"), 404
    data = request.get_json(silent=True)
    create = comment_id is None
    delete = request.method == "DELETE"
    if not isinstance(data, dict) or data.keys() - ({"body", "mentions", "parent_id", "attachment_ids"} if create else {"version"} if delete else {"version", "body", "mentions", "attachment_ids"}):
        return jsonify(error="Invalid comment"), 400
    version = data.get("version")
    if not create and (type(version) is not int or not 0 < version < 2**63):
        return jsonify(error="Comment version required"), 400
    key = request.headers.get("Idempotency-Key") if create else None
    if key is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", key):
        return jsonify(error="Invalid Idempotency-Key"), 400
    try:
        result = write_comment(g.user["id"], task_id=task_id, comment_id=comment_id, parent_id=data.get("parent_id"),
                               body=data.get("body", ""), mentions=data.get("mentions"), version=version, delete=delete, request_key=key,
                               attachment_ids=data.get("attachment_ids", ()))
    except TaskConflict as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return (jsonify(result), 201 if create else 200) if result else (jsonify(error="Not found"), 404)


@app.get("/api/tasks/<int:task_id>/attachments")
@login_required
def api_list_attachments(task_id):
    items = list_attachments(task_id, g.user["id"]) if 0 < task_id < 2**63 else None
    return jsonify(attachments=items) if items is not None else (jsonify(error="Not found"), 404)


@app.post("/api/tasks/<int:task_id>/attachments")
@login_required
def api_add_attachments(task_id):
    if not 0 < task_id < 2**63:
        return jsonify(error="Not found"), 404
    with closing(get_connection()) as conn:
        if not conn.execute("SELECT 1 " + TASK_SCOPE + f" AND t.id=? AND {TASK_COLLAB}", (g.user["id"], task_id)).fetchone():
            return jsonify(error="Not found"), 404
    key = request.headers.get("Idempotency-Key", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", key):
        return jsonify(error="Idempotency-Key required"), 400
    try:
        if request.mimetype == "multipart/form-data":
            request.max_form_parts = MAX_ITEMS + 1
            with upload_slot() as root:
                mode = request.form.get("draft", "0")
                parts = request.files
                try:
                    if mode not in ("0", "1") or set(request.form) - {"draft"} or set(parts) != {"files"}:
                        raise ValueError("Invalid multipart attachment data")
                    ids = add_attachments(task_id, g.user["id"], files=parts.getlist("files"), draft=mode == "1", request_key=key, root=root)
                finally:
                    for _, part in parts.items(multi=True):
                        part.close()
        else:
            data = request.get_json(silent=True)
            if (not isinstance(data, dict) or data.keys() != {"links", "draft"} or type(data["draft"]) is not bool
                    or not isinstance(data["links"], list)):
                raise ValueError("Invalid attachment links")
            ids = add_attachments(task_id, g.user["id"], links=data["links"], draft=data["draft"], request_key=key)
    except TaskConflict as exc:
        return jsonify(error=str(exc)), 409
    except RequestEntityTooLarge:
        return jsonify(error="Upload exceeds limits"), 413
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except BlockingIOError:
        return jsonify(error="Upload slots busy"), 429
    except OSError:
        app.logger.warning("attachment_upload status=failed component=storage")
        return jsonify(error="Attachment storage unavailable"), 503
    return (jsonify(ids=ids), 201) if ids else (jsonify(error="Not found"), 404)


@app.get("/api/attachments/<int:attachment_id>/download")
@app.get("/api/attachments/<int:attachment_id>/preview", defaults={"preview": True})
@app.delete("/api/attachments/<int:attachment_id>")
@login_required
def api_access_attachment(attachment_id, preview=False):
    delete = request.method == "DELETE"
    try:
        result = access_attachment(attachment_id, g.user["id"], preview=preview, delete=delete,
                                   draft_only=delete and request.args.get("draft") == "1") if 0 < attachment_id < 2**63 else None
    except (OSError, ValueError):
        app.logger.warning("attachment_access status=failed component=storage")
        return jsonify(error="Attachment storage unavailable"), 503
    if result is None:
        return jsonify(error="Not found"), 404
    if delete:
        return "", 204
    row, blob = result
    response = send_file(blob, mimetype=row["mime"], as_attachment=not preview,
                         download_name=row["original_filename"], conditional=False, etag=False)
    response.content_length = row["size_bytes"]
    response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.put("/api/tasks/<int:task_id>/assignees", defaults={"action": "assign"})
@app.route("/api/tasks/<int:task_id>", methods=["PATCH"])
@app.post("/api/tasks/<int:task_id>/<any(move,advance,archive,restore):action>")
@app.delete("/api/tasks/<int:task_id>", defaults={"action": "archive"})
@login_required
def api_update_task(task_id, action="edit"):
    user = get_current_user()
    data = request.get_json(silent=True)
    if task_id >= 2**63:
        return jsonify(error="Not found"), 404
    if not isinstance(data, dict):
        return jsonify(error="Invalid task"), 400
    version = data.pop("version", None)
    if version is None and re.fullmatch(r'"[0-9]{1,19}"', request.headers.get("If-Match", "")):
        version = int(request.headers["If-Match"][1:-1])
    if type(version) is not int or not 0 < version < 2**63:
        return jsonify(error="Task version required"), 400
    if action == "assign":
        assignees = data.get("assignees")
        if (data.keys() != {"assignees"} or not isinstance(assignees, list) or len(assignees) > 101 or any(
                not isinstance(entry, dict) or entry.keys() != {"user_id", "role"} or entry["role"] not in ("primary", "co")
                or type(entry["user_id"]) is not int for entry in assignees)):
            return jsonify(error="Invalid assignments"), 400
        primary = [entry["user_id"] for entry in assignees if entry["role"] == "primary"]
        if assignees and len(primary) != 1:
            return jsonify(error="Exactly one primary assignee required"), 400
        data = {"assignee_id": primary[0] if primary else None,
                "co_assignee_ids": [entry["user_id"] for entry in assignees if entry["role"] == "co"]}
    tag_ids = data.pop("tag_ids", None) if action == "edit" else None
    before_id = data.pop("before_id", None) if action == "move" else None
    if ((action in ("move", "advance") and (data.keys() != {"column_id"} or
            (before_id is not None and (type(before_id) is not int or not 0 < before_id < 2**63))))
            or (action == "archive" and data) or (action == "restore" and data.keys() - {"column_id"})):
        return jsonify(error="Invalid command"), 400
    try:
        task, _ = update_task(task_id, user["id"], data, tag_ids=tag_ids,
                                              version=version, action=action, before_id=before_id, source_kind="web")
    except OpenSubtasks as error:
        return jsonify(code="open_subtasks", error=str(error) if session.get("lang", "ru") == "ru" else
                       "Complete or archive open subtasks first."), 409
    except TaskConflict as error:
        current = get_task(task_id, user["id"])
        if current is None:
            return jsonify(error="Not found"), 404
        latest = task_dto(current)
        if action == "advance" and current["can_transition"]:
            latest["next_columns"] = next_task_columns(current, get_columns(current["board_id"]))
        return jsonify(error=str(error), current=latest), 409
    except ValueError as error:
        return task_validation_error(error)
    if not task:
        return jsonify({"error": "Not found"}), 404
    if action == "advance":
        return jsonify(**task_dto(task), next_columns=next_task_columns(task, get_columns(task["board_id"])))
    return jsonify(assignees=task["assignees"], version=task["version"]) if action == "assign" else jsonify(task_dto(task))


@app.get("/api/tasks/<int:task_id>/effort")
@app.get("/api/tasks/<int:task_id>/time-entries")
@app.post("/api/tasks/<int:task_id>/time-entries", defaults={"operation": "time"})
@app.put("/api/tasks/<int:task_id>/<any(estimates,allocations):operation>")
@app.route("/api/time-entries/<int:entry_id>", methods=["PATCH", "DELETE"], defaults={"operation": "time"})
@login_required
def api_effort(task_id=None, entry_id=None, operation=None):
    if not 0 < (task_id if entry_id is None else entry_id) < 2**63:
        return jsonify(error="Not found"), 404
    actor = g.user["id"]
    try:
        if request.method == "GET":
            raw = request.args.get("cursor")
            if raw is not None and (not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) >= 2**63):
                raise ValueError("Некорректная страница.")
            return jsonify(task_effort(task_id, actor, cursor=int(raw) if raw else None))
        data = request.get_json(silent=True)
        version = data.pop("version", None) if isinstance(data, dict) else None
        if type(version) is not int or not 0 < version < 2**63:
            raise ValueError("Нужна версия записи или задачи.")
        if operation == "time":
            if request.method == "DELETE" and data:
                raise ValueError("Нужна только версия записи.")
            result = write_time(actor, task_id=task_id, entry_id=entry_id, version=version, data=data,
                                request_key=request.headers.get("Idempotency-Key"), delete=request.method == "DELETE")
            return jsonify(result), 201 if entry_id is None else 200
        return jsonify(change_plan(task_id, actor, operation, data, version))
    except PermissionError:
        return jsonify(error="Запись или задача недоступна."), 404
    except TaskConflict as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        return task_validation_error(exc)


def report_period():
    from_arg, to_arg = request.args.get("from"), request.args.get("to")
    if from_arg is None and to_arg is None:
        return week_bounds(work_now().date())
    start, end = work_date(from_arg), work_date(to_arg)
    if not 1900 <= start.year <= end.year <= 9998 or not 0 <= (end - start).days < 93:
        raise ValueError("Выберите период до 93 дней.")
    return start, end


@app.get("/analytics")
@app.get("/workload")
@app.get("/api/reports/<any(summary,departments,workload,'plan-fact'):report>")
@app.get("/api/capacity", defaults={"report": "capacity"})
@login_required
def analytics(report=None):
    try:
        start, end = report_period()
        scope = request.args.get("scope") or None
        if scope not in (None, "mine", "team"):
            raise ValueError("Неизвестная область отчёта.")
        filters = {}
        for key in ("department_id", "project_id", "user_id", "cursor"):
            if raw := request.args.get(key):
                if not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) >= 2**63:
                    raise ValueError("Некорректный фильтр отчёта.")
                filters[key] = int(raw)
        data = workload(g.user["id"], start=start, end=end, scope=scope, details=report != "capacity", **filters)
    except PermissionError:
        if report:
            return jsonify(error="Отчёт недоступен."), 404
        return page_error(404, tr("Отчёт недоступен", "Report unavailable"), recovery=request.path,
                          action=tr("Открыть отчёт без фильтров", "Open report without filters"))
    except ValueError as exc:
        if report:
            return task_validation_error(exc)
        return page_error(400, tr("Некорректный период или фильтр", "Invalid period or filter"),
                          recovery=request.path, action=tr("Сбросить фильтры", "Reset filters"))
    if report == "capacity":
        return jsonify({"from": data["from"], "to": data["to"], "capacity_minutes": data["summary"]["capacity_minutes"],
                        "employees": [{"id": e["id"], "name": e["name"], "capacity_minutes": e["capacity_minutes"],
                                       "weeks": [{"start": w["start"], "capacity_minutes": w["capacity_minutes"]} for w in e["weeks"]]} for e in data["employees"]]})
    if report:
        return jsonify(data)
    report_query = {"from": data["from"], "to": data["to"], "scope": data["scope"],
                    **{key: value for key, value in filters.items() if key != "cursor"}}
    return render_template("reports.html", data=data, filters=filters, report_query=report_query, is_analytics=request.path == "/analytics")


@app.get("/work-calendars/<int:user_id>", defaults={"html": True}, endpoint="work_calendar_page")
@app.route("/api/work-calendars/<int:user_id>", methods=["GET", "PUT"])
@login_required
def work_calendar(user_id, html=False):
    if not 0 < user_id < 2**63:
        return page_error(404, tr("Календарь недоступен", "Calendar unavailable")) if html else (jsonify(error="Not found"), 404)
    try:
        start, end = report_period()
        change = None
        if request.method == "PUT":
            change = request.get_json(silent=True)
            if not isinstance(change, dict):
                raise ValueError("Некорректная операция календаря.")
        result = calendar(g.user["id"], user_id, start=start, end=end, change=change)
    except PermissionError:
        return page_error(404, tr("Календарь недоступен", "Calendar unavailable")) if html else (jsonify(error="Not found"), 404)
    except TaskConflict as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        if not html:
            return task_validation_error(exc)
        return page_error(400, tr("Некорректный период", "Invalid period"), recovery=request.path,
                          action=tr("Сбросить период", "Reset period"))
    if html:
        return_to = request.args.get("return_to", "")
        if len(return_to) > 400 or return_to.partition("?")[0] not in ("/analytics", "/workload"):
            return_to = ""
        return render_template("calendar.html", calendar=result, start=start.isoformat(), end=end.isoformat(),
                               exceptions=tr(EXCEPTIONS, {"holiday": "Day off", "vacation": "Vacation", "absence": "Absence", "adjustment": "Adjusted hours"}),
                               calendar_back=return_to, calendar_period=f"/workload?from={start}&to={end}")
    return jsonify(result)


# ── Tag API ───────────────────────────────────────────────────────────────────

@app.route("/api/tags", methods=["GET"])
@login_required
def api_get_tags():
    user = get_current_user()
    return jsonify(get_tags(user["id"]))


@app.route("/api/tags", methods=["POST"])
@login_required
def api_add_tag():
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    color = (data.get("color") or "#5b6af0").strip()
    if not name:
        return jsonify({"error": "Name required"}), 400
    tag = add_tag(user["id"], name, color)
    return jsonify(tag), 201


@app.route("/api/tags/<int:tag_id>", methods=["DELETE"])
@login_required
def api_delete_tag(tag_id):
    user = get_current_user()
    ok = delete_tag(tag_id, user["id"])
    if ok:
        return jsonify({"ok": True})
    return jsonify({"error": "Not found"}), 404


# ── Sharing API ───────────────────────────────────────────────────────────────

@app.route("/api/boards/<int:board_id>/department", methods=["PUT"])
@login_required
def api_update_department(board_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "lead_id" not in data:
        return jsonify({"error": "Invalid department"}), 400
    lead_id, staff_ids = data["lead_id"], data.get("staff_ids")
    if (
        not isinstance(staff_ids, list)
        or any(type(id) is not int or not 0 < id <= 2**63 - 1 for id in staff_ids)
        or (lead_id is not None and (type(lead_id) is not int or not 0 < lead_id <= 2**63 - 1))
    ):
        return jsonify({"error": "Invalid department"}), 400
    try:
        saved = update_department(board_id, g.user["id"], lead_id, set(staff_ids))
    except InvalidDepartment as error:
        return jsonify({"error": "Выберите участников этой доски" if session.get("lang", "ru") == "ru" else str(error)}), 400
    if not saved:
        return jsonify({"error": "Forbidden"}), 403
    return jsonify({"ok": True})


@app.route("/api/boards/<int:board_id>/members", methods=["GET"])
@login_required
def api_get_members(board_id):
    user = get_current_user()
    b = get_board(board_id, user["id"])
    if not b or b["user_id"] != user["id"]:
        return jsonify({"error": "Forbidden"}), 403
    return jsonify(get_board_members(board_id))


@app.route("/api/boards/<int:board_id>/members", methods=["POST"])
@login_required
def api_add_member(board_id):
    user = get_current_user()
    b = get_board(board_id, user["id"])
    if not b or b["user_id"] != user["id"]:
        return jsonify({"error": "Forbidden"}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid invitation"), 400
    recipient_id, uname, role = data.get("user_id"), data.get("username", ""), data.get("role", "editor")
    if role not in ("editor", "viewer") or (recipient_id is None and (not isinstance(uname, str) or not uname.strip())) or (
        recipient_id is not None and (type(recipient_id) is not int or not 0 < recipient_id < 2**63)
    ):
        return jsonify(error="Invalid invitation"), 400
    member = add_board_member(board_id, uname, user_id=recipient_id, role=role, actor_id=user["id"])
    if not member:
        err_msg = "Пользователь не найден или уже участник" if "ru" in session.get("lang", "ru") else "User not found or already a member"
        return jsonify({"error": err_msg}), 400

    return jsonify({key: member[key] for key in ("id", "user_id", "username", "role")}), 201


@app.route("/api/boards/<int:board_id>/members/<int:member_user_id>", methods=["DELETE"])
@login_required
def api_remove_member(board_id, member_user_id):
    user = get_current_user()
    b = get_board(board_id, user["id"])
    if not b or b["user_id"] != user["id"]:
        return jsonify({"error": "Forbidden"}), 403
    ok = remove_board_member(board_id, member_user_id, user["id"])
    if ok:
        return jsonify({"ok": True})
    return jsonify({"error": "Not found"}), 404
