import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

WORK_TZ = os.getenv("TZ", "Europe/Moscow")
DUE_LABELS = {"overdue": "Просрочено", "soon": "Срок близко", "later": "Позже",
              "none": "Без срока", "done": "Завершено"}


def work_now():
    return datetime.now(ZoneInfo(WORK_TZ))


def deadline_end(value):
    return value + " 23:59" if value and len(value) == 10 else value


def deadline_status(value, done, now=None):
    if done:
        return "done"
    if not value:
        return "none"
    now = work_now() if now is None else now
    end = deadline_end(value)
    if end < now.strftime("%Y-%m-%d %H:%M"):
        return "overdue"
    return "soon" if end <= (now + timedelta(days=1)).strftime("%Y-%m-%d %H:%M") else "later"
