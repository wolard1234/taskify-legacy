# Taskify

> Open-source task manager with a **Telegram bot** and a **kanban web panel**, synced in real time.

![Python](https://img.shields.io/badge/Python-3.11+-3776ab?logo=python&logoColor=white)
![aiogram](https://img.shields.io/badge/aiogram-3.x-2ca5e0?logo=telegram&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.x-black?logo=flask)
![SQLite](https://img.shields.io/badge/SQLite-3-003b57?logo=sqlite)
![License](https://img.shields.io/badge/license-MIT-green)

---

## Screenshots

| Kanban Board | Task Modal |
|:---:|:---:|
| ![Board](docs/screenshots/board.png) | ![Task Modal](docs/screenshots/task-modal.png) |

| Bot Menu | Create Task in Bot |
|:---:|:---:|
| ![Bot Menu](docs/screenshots/bot-menu.png) | ![Bot Create](docs/screenshots/bot-create.png) |

| Login Page |
|:---:|
| ![Login](docs/screenshots/login.png) |

---

## What is Taskify?

Taskify is a personal task manager that combines a Telegram bot with a web-based kanban board. Create tasks from your phone via Telegram, then organize them on a drag-and-drop board in the browser. Everything stays in sync through a shared SQLite database.

All features are free. No premium tiers, no paywalls.

---

## Features

- **Kanban board** -- drag-and-drop columns and cards in the browser
- **Multiple boards** -- organize projects separately
- **Custom columns** -- add, rename, and delete columns per board
- **Multi-tag system** -- assign multiple color-coded tags to each task
- **Tag filtering** -- click a tag in the sidebar to filter cards across all columns
- **Board sharing** -- public read-only link + invite collaborators by `@username` for full edit access
- **Invite notifications** -- bot sends a message with a direct link when someone is added to a board
- **Priority levels** -- low / medium / high with visual indicators
- **Deadlines** -- set due dates, overdue tasks are highlighted
- **Telegram bot with inline buttons** -- full task management without typing commands
- **Board selection in bot** -- choose which board to add a task to
- **Daily digest** -- morning summary of active tasks (configurable hour)
- **Deadline reminders** -- automatic notifications 24 hours before due date
- **RU/EN interface** -- language toggle on the web panel, bot in Russian
- **Mobile-friendly** -- responsive layout, sidebar collapses on small screens
- **Dev login** -- quick access during development without Telegram

---

## Telegram Bot

In a private chat, send `/start`, choose a department, and enter your full name. Commands and menu buttons are available after registration. Existing users complete the profile once without losing tasks or board access. The list includes boards with a configured department lead. Registered users automatically appear as assignees for their department and can manage assigned tasks in the bot. Registration does not grant board access.

Employees use their task menu after an operator approves their access. Department leads also see their departments’ task counts; the bootstrapped administrator sees counts for all departments. See [INSTALL.md](INSTALL.md) for admission.

Task cards offer only the next column on the task’s board, in Kanban order. The last column has no move button. Task cards and notifications link back to the main menu. Buttons on the latest known chat message update it in place; buttons on older messages open a new message without changing the old one.

| Button | Action |
|---|---|
| My tasks | View active tasks explicitly assigned to you, with quick-action buttons |
| Add | Create a task: pick board -> enter title -> priority -> deadline -> tags |
| All tasks | Browse and open tasks grouped by board and by the current Kanban column order |
| Stats | Task counts by status |
| Web panel | Get a personal login link |
| My profile | See your full name, department, and role |

Text shortcuts still work: `/add`, `/list`, `/stats`, `/web`.

Quick add with pipe syntax: `/add Buy milk | high | 20-04-2026 14:00`

---

## Web Panel

A modern kanban board with a dark sidebar and light content area.

- **Sidebar** -- boards list, shared boards, tags (click to filter), language switch, user info
- **Topbar** -- board name, task counts per board, active tag filter chip, Share / +Task / +Column buttons
- **Board** -- draggable cards across custom columns. Open a card to view and edit its details. Invite approved users; public links are disabled.
- **Column templates** -- choose Agile or a saved personal template for a new board, or apply one from an owned board's column dialog. Applying preserves tasks and keeps unmatched columns that contain tasks.
- **Department routing** -- owners configure a department lead and can add staff under Share. For new tasks, choose a department and an assignee, or leave the lead selected for delegation. Choose Me to self-assign. Tasks start in To Do automatically. Routing within the same owner’s team does not grant access to the target board.
- **Multi-tag** -- assign multiple tags per task, shown as colored badges on cards
- **Tag filter** -- click a tag in the sidebar to show only matching cards; topbar chip shows active filter
- **Board sharing**:
  - Share button opens a modal with a toggle for a public read-only link (copy to clipboard)
  - Invite members by `@username` -- they get full edit access
  - Invited users receive a bot notification with a direct link to the board
  - Shared boards appear in the sidebar under "Shared with me"
- **Modals** -- task editor, board editor, column rename, share modal, custom confirm dialogs (no native alerts)
- **Toast notifications** -- non-intrusive feedback for actions

Login flow: start `@taskifyjobs_bot` in Telegram -> press the "Web panel" button -> click the link.

---

## Tech Stack

| Layer | Technology |
|---|---|
| Bot | Python 3.11+, [aiogram 3](https://docs.aiogram.dev/), APScheduler |
| Web | [Flask 3](https://flask.palletsprojects.com/), Jinja2 |
| Database | SQLite (stdlib `sqlite3`) |
| Frontend | Vanilla HTML / CSS / JS, no frameworks |

---

## Project Structure

```
taskify/
├── run_bot.py              # Bot entry point (polling + scheduler)
├── run_web.py              # Web panel entry point (Gunicorn)
├── requirements.txt
├── .env.example            # Environment variables template
├── .gitignore
│
├── database/
│   └── db.py               # Schema, migrations, all CRUD operations
│
├── bot/
│   ├── scheduler.py         # Daily digest + deadline reminders (APScheduler)
│   └── handlers/
│       ├── start.py         # /start command, main menu keyboard
│       └── tasks.py         # All bot logic: FSM, callbacks, commands
│
├── web/
│   ├── app.py               # Flask routes + API endpoints
│   ├── templates/
│   │   ├── login.html       # Login page with instructions
│   │   ├── board.html       # Kanban board (main app)
│   │   └── admin.html       # Admin panel
│   └── static/
│       ├── css/style.css    # Full stylesheet
│       └── js/app.js        # Board logic: modals, drag & drop, API calls
│
└── docs/
    └── screenshots/         # Screenshots for README
```

---

## Quick Start

### Docker Compose

Install Docker with the Compose plugin, then clone the fork.

```bash
git clone https://github.com/wolard1234/taskify.git
cd taskify
cp .env.example .env
```

Set `FLASK_SECRET` to a random value of at least 32 characters in `.env`.

```bash
docker compose up --build --wait
```

Open [the local sign-in page](http://localhost:5000/login). If port 5000 is busy,
set `PORT=5050` and `WEB_URL=http://localhost:5050` in `.env` and use port 5050.

To run the Telegram bot, set `BOT_TOKEN` and `BOT_USERNAME` in `.env` and
start the `telegram` profile.

```bash
docker compose --profile telegram up --build -d
```

Bootstrap an administrator, then approve employees before they can sign in. See [INSTALL.md](INSTALL.md). The named SQLite and attachment volumes persist between runs; they are not backups.

### Python

```bash
git clone https://github.com/wolard1234/taskify.git
cd taskify
python -m venv .venv
source .venv/bin/activate     # Linux / macOS
pip install -r requirements.txt
cp .env.example .env          # then edit .env with your BOT_TOKEN
```

Run `python manage.py migrate` first, then start in two separate terminals:

```bash
python run_bot.py             # Terminal 1: Telegram bot
python run_web.py             # Terminal 2: Web panel at http://localhost:5000
```

See [INSTALL.md](INSTALL.md) for detailed setup instructions and production deployment.

---

## Configuration

All settings are in the `.env` file:

| Variable | Description | Default |
|---|---|---|
| `BOT_TOKEN` | Telegram bot token from [@BotFather](https://t.me/BotFather) | *required* |
| `BOT_USERNAME` | Bot username used for Telegram sign-in | set to your bot |
| `FLASK_SECRET` | Random secret for Flask cookies, at least 32 characters | *required* |
| `WEB_URL` | Public URL of the web panel | `http://localhost:5000` |
| `TRUSTED_PROXY_HOPS` | Number of trusted proxies for client IP; see [INSTALL.md](INSTALL.md) | `0` |
| `PORT` | Web server port | `5000` |
| `DIGEST_HOUR` | Hour (0-23) for daily digest, Moscow time | `9` |

---

## License

MIT -- free to use, modify, and distribute.

---

## Contributing

Pull requests are welcome. Please open an issue first to discuss what you'd like to change.
