import os
import sys
import json
import logging
import re
from contextlib import closing
from datetime import datetime
from functools import wraps
from hashlib import sha256
from hmac import compare_digest, digest
from secrets import token_urlsafe
from sqlite3 import Error as DatabaseError, IntegrityError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from flask import (
    Flask, Request, render_template, request, redirect,
    url_for, session, jsonify, g, send_file,
)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix

from database.db import (
    get_connection,
    # boards
    get_boards, get_board, add_board, update_board, delete_board,
    get_or_create_default_board,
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
    get_tasks_by_column, get_task, list_tasks, add_task, update_task, task_events, task_subtasks, InvalidAssignee, TaskConflict, OpenSubtasks,
    # stats
    get_board_stats,
)
from database.access import redeem_challenge, resolve_session, revoke_session
from database.migrations import require_schema
from services.attachments import MAX_BYTES, MAX_ITEMS, access_attachment, add_attachments, list_attachments, upload_slot
from services.checklists import list_checklists, write_checklist
from services.comments import list_comments, mark_comments_read, mention_candidates, write_comment
from services.notifications import CATEGORIES, TASK_SCOPE, preferences
from services.permissions import TASK_COLLAB
from services.organization import (
    legacy_mapping, audit_events,
    admin_directory, department_reports, employee_scope, project_members, save_structure, set_board_scope, update_employee,
)
from settings import web_origin

class UploadRequest(Request):
    @property
    def max_content_length(self):
        if self.endpoint == "api_add_attachments" and self.mimetype == "multipart/form-data":
            return MAX_BYTES * MAX_ITEMS + 1024 * 1024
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
        dt = datetime.strptime(str(value).strip(), "%Y-%m-%d %H:%M")
        return dt.strftime("%d.%m.%Y %H:%M")
    except ValueError:
        try:
            dt = datetime.strptime(str(value).strip(), "%Y-%m-%d")
            return dt.strftime("%d.%m.%Y")
        except ValueError:
            return value

app.jinja_env.filters["fmt_deadline"] = fmt_deadline

PRIORITY_LABELS = {
    "low":    {"ru": "Низкий",   "en": "Low"},
    "medium": {"ru": "Средний",  "en": "Medium"},
    "high":   {"ru": "Высокий",  "en": "High"},
}

BOARD_COLORS = [
    "#5b6af0", "#e5533d", "#22c97a", "#f0a922",
    "#0099cc", "#9b59b6", "#e91e8c", "#1abc9c",
]

BOT_USERNAME = os.getenv("BOT_USERNAME", "").lstrip("@")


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
    return value if value in ("/admin", "/archive", "/notifications") or re.fullmatch(
        r"(?:/\?board_id=[1-9][0-9]{0,18}(?:&subtasks=0)?|/tasks/[1-9][0-9]{0,18}(?:\?section=(?:attachments|comments|subtasks|checklists))?)", value) else "/"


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
        bot_link += f"?start=web_task_{next_path.rsplit('/', 1)[1]}"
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
        return "Доступ запрещён", 403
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
        return "Board not found", 404

    if not all_boards:
        active_board = get_or_create_default_board(user["id"])
        boards = get_boards(user["id"])
        all_boards = boards
    else:
        active_board = next((b for b in all_boards if b["id"] == board_id), all_boards[0])

    session["active_board_id"] = active_board["id"]
    is_owner = active_board["user_id"] == user["id"]

    columns = get_columns(active_board["id"])
    show_subtasks = request.args.get("subtasks") != "0"
    columns_data = []
    for col in columns:
        columns_data.append({
            **col,
            "tasks": [task for task in get_tasks_by_column(active_board["id"], col["id"], user["id"])
                      if show_subtasks or task["parent_task_id"] is None],
        })

    # show board owner's tags when viewing a shared board
    tag_owner_id = active_board["user_id"] if not is_owner else user["id"]
    tags = get_tags(tag_owner_id)
    stats = get_board_stats(active_board["id"])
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
        show_subtasks=show_subtasks,
        is_owner=is_owner,
        readonly=not user_can_edit_board(active_board["id"], user["id"]),
        is_admin=employee_scope(user["id"])["role"] == "admin",
        columns=columns_data,
        column_templates=get_column_templates(user["id"], lang),
        tags=tags,
        stats=stats,
        members=members if is_owner else [],
        assignees=assignees,
        departments=departments,
        lang=lang,
        priority_labels=PRIORITY_LABELS,
        board_colors=BOARD_COLORS,
        now=datetime.now().strftime("%Y-%m-%d %H:%M"),
    )


def board_signature(columns):
    return sha256(json.dumps([(col["id"], col["name"], col["is_done"], [(task["id"], task["version"], task["position"], task["unread_comments"])
                              for task in col["tasks"]]) for col in columns], ensure_ascii=False).encode()).hexdigest()


@app.get("/api/boards/<int:board_id>/sync")
@login_required
def api_board_sync(board_id):
    user_id = g.user["id"]
    if board_id >= 2**63 or not get_board(board_id, user_id):
        return jsonify(error="Not found"), 404
    show_subtasks = request.args.get("subtasks") != "0"
    columns = [{**col, "tasks": [task for task in get_tasks_by_column(board_id, col["id"], user_id)
                 if show_subtasks or task["parent_task_id"] is None]} for col in get_columns(board_id)]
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
        ok = board_id < 2**63 and delete_board(board_id, user["id"])
    except TaskConflict as error:
        return jsonify(error=str(error)), 409
    if ok:
        return jsonify({"ok": True})
    return jsonify({"error": "Not found"}), 404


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
        return "Задача не найдена", 404
    return render_template("task.html", task=task)


@app.get("/api/tasks/<int:task_id>/events")
@login_required
def api_task_events(task_id):
    cursor = request.args.get("cursor", type=int)
    limit = request.args.get("limit", 30, type=int)
    if not 1 <= limit <= 100 or ("cursor" in request.args and (cursor is None or not 0 < cursor < 2**63)):
        return jsonify(error="Invalid pagination"), 400
    events = task_events(task_id, g.user["id"], cursor, limit) if 0 < task_id < 2**63 else None
    return jsonify(events) if events is not None else (jsonify(error="Not found"), 404)


def task_dto(task):
    return {"parent_task_id": task["visible_parent_id"], **{key: task[key] for key in (
        "id", "title", "description", "priority", "deadline", "tags", "assignee_id", "assignees", "column_id", "col_name", "is_done",
        "board_id", "department_id", "project_id", "origin_board_id", "version", "updated_at", "completed_at", "archived_at",
        "can_open_board", "can_edit", "can_transition", "can_archive", "sender_name", "self_assigned", "unread_comments", "is_subtask",
    )}}


@app.get("/api/tasks")
@login_required
def api_list_tasks():
    scope = request.args.get("scope", "mine")
    status = request.args.get("status", "")
    archive = request.args.get("archived", "0")
    query = request.args.get("q", "").strip()
    ids = {key: request.args.get(key, type=int) for key in ("cursor", "department_id", "board_id", "limit")}
    if (scope not in ("mine", "created", "assigned_by", "board", "all") or status not in ("", "open", "done")
            or archive not in ("0", "1") or (scope == "board" and ids["board_id"] is None)
            or any(key in request.args and (value is None or not 0 < value < 2**63) for key, value in ids.items())
            or len(query) > 200 or (ids["limit"] is not None and ids["limit"] > 100)):
        return jsonify(error="Invalid filters"), 400
    if scope == "board" and not get_board(ids["board_id"], g.user["id"]):
        return jsonify(error="Not found"), 404
    ids["limit"] = ids["limit"] or 50
    tasks, cursor = list_tasks(g.user["id"], scope=scope, status={"": None, "open": 0, "done": 1}[status], archived=archive == "1", query=query, **ids)
    return jsonify(tasks=[task_dto(task) for task in tasks], next_cursor=cursor)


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
    if not isinstance(data, dict) or data.keys() - {"title", "description", "column_id", "version", "deadline", "priority", "assignee_id", "co_assignee_ids"}:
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
                         request_key=key, source_kind="web")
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
@login_required
def archive_page():
    cursor = request.args.get("cursor", type=int)
    if cursor is not None and not 0 < cursor < 2**63:
        return "Архив не найден", 404
    tasks, next_cursor = list_tasks(g.user["id"], scope="all", board_id=None, department_id=None,
                                    status=None, cursor=cursor, limit=50, archived=True)
    return render_template("archive.html", tasks=tasks, next_cursor=next_cursor)


@app.post("/archive/<int:task_id>/restore")
@login_required
def restore_archived_task(task_id):
    version = request.form.get("version", type=int)
    if not (0 < task_id < 2**63 and version is not None and 0 < version < 2**63):
        return "Некорректная версия задачи", 400
    try:
        task, _ = update_task(task_id, g.user["id"], {}, version=version, action="restore", source_kind="web")
    except TaskConflict:
        return render_template("archive.html", tasks=[], next_cursor=None, error="Задача изменилась. Откройте архив заново."), 409
    if not task:
        return "Задача не найдена", 404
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
    user = get_current_user()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid task"}), 400
    if data.keys() - {"title", "description", "board_id", "column_id", "tag_ids", "deadline", "priority", "assignee_id", "co_assignee_ids", "department_id", "target_department_id"}:
        return jsonify(error="Unknown task fields"), 400
    request_key = request.headers.get("Idempotency-Key")
    if request_key is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_key):
        return jsonify(error="Invalid Idempotency-Key"), 400
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        return jsonify({"error": "Title required"}), 400

    board_id = data.get("board_id", session.get("active_board_id"))
    department_id = data.get("department_id")
    target_department_id = data.get("target_department_id")
    column_id = data.get("column_id")
    if type(board_id) is not int or not 0 < board_id <= 2**63 - 1:
        return jsonify({"error": "Choose a board"}), 400
    if (department_id is not None and target_department_id is not None) or any(
        value is not None and (type(value) is not int or not 0 < value < 2**63) for value in (department_id, target_department_id)
    ):
        return task_validation_error(InvalidDepartment("Department unavailable"))
    if column_id is not None and (type(column_id) is not int or not 0 < column_id <= 2**63 - 1):
        return jsonify({"error": "Choose a column on this board"}), 400

    try:
        task = add_task(
            user_id=user["id"],
            board_id=board_id,
            column_id=column_id,
            title=title.strip(),
            description=data.get("description", ""),
            tag_ids=data.get("tag_ids"),
            deadline=data.get("deadline"),
            priority=data.get("priority", "medium"),
            assignee_id=data.get("assignee_id"),
            co_assignee_ids=data.get("co_assignee_ids"),
            department_id=department_id,
            target_department_id=target_department_id,
            source_kind="web",
            request_key=request_key,
        )
    except PermissionError:
        return jsonify({"error": "Forbidden"}), 403
    except TaskConflict as error:
        return jsonify(error=str(error), code="idempotency_conflict"), 409
    except ValueError as error:
        return task_validation_error(error)
    return jsonify(task_dto(task)), 201


@app.get("/api/tasks/<int:task_id>/assignees")
@login_required
def api_task_assignees(task_id):
    task = get_task(task_id, g.user["id"]) if 0 < task_id < 2**63 else None
    return jsonify(assignees=task["assignees"], version=task["version"]) if task else (jsonify(error="Not found"), 404)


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
@app.post("/api/tasks/<int:task_id>/<any(move,archive,restore):action>")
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
    if ((action == "move" and (data.keys() != {"column_id"} or
            (before_id is not None and (type(before_id) is not int or not 0 < before_id < 2**63))))
            or (action in ("archive", "restore") and data)):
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
        return jsonify(error=str(error), current=task_dto(current)), 409
    except ValueError as error:
        return task_validation_error(error)
    if not task:
        return jsonify({"error": "Not found"}), 404
    return jsonify(assignees=task["assignees"], version=task["version"]) if action == "assign" else jsonify(task_dto(task))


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
