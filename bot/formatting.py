from html import escape

from settings import web_origin

DATE_FORMAT = "ГГГГ-ММ-ДД"


def attachment_summary(task_id, items, section):
    ready = [item for item in items if item["status"] == "ready"]
    if not ready:
        return ""
    names = ", ".join(escape(item["original_filename"][:55]) for item in ready[:3])
    if len(ready) > 3:
        names += f" +{len(ready) - 3}"
    origin = web_origin()
    link = f' · <a href="{escape(origin, quote=True)}/tasks/{task_id}?section={section}">В вебе</a>' if origin.startswith("https://") else ""
    return f"\nВложения: {names}{link}"
