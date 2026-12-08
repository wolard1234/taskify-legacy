import re
from html import escape
from urllib.parse import urlsplit

from markupsafe import Markup

INLINE = re.compile(r"\*\*([^*\n]+)\*\*|\*([^*\n]+)\*|\[([^\]\n]+)\]\(([^\s)]+)\)")
LIST_ITEM = re.compile(r"^\s*(?:(?P<ul>[-*])|(?P<ol>[0-9]{1,4})\.)\s+(.+)$")


def render_description(value, plain=False):
    blocks, lines, active = [], [], "p"
    for line in (value or "").splitlines() + [""]:
        item = LIST_ITEM.match(line)
        kind = ("ul" if item["ul"] else "ol") if item else "p"
        if lines and (not line.strip() or kind != active):
            if plain:
                blocks.extend(lines)
            else:
                contents = "<br>".join(lines) if active == "p" else "".join(f"<li>{text}</li>" for text in lines)
                blocks.append(f"<{active}>{contents}</{active}>")
            lines.clear()
        active = kind
        if not line.strip():
            continue
        text = item[3] if item else line
        parts = []
        start = 0
        for token in INLINE.finditer(text):
            parts.append(text[start:token.start()] if plain else escape(text[start:token.start()]))
            start = token.end()
            bold, italic, label, target = token.groups()
            if plain:
                parts.append(bold or italic or label)
            elif bold:
                parts.append(f"<strong>{escape(bold)}</strong>")
            elif italic:
                parts.append(f"<em>{escape(italic)}</em>")
            else:
                try:
                    url = urlsplit(target)
                    valid = (url.scheme == "https" and bool(url.hostname) and url.username is None and url.password is None
                             and not any(ord(c) < 33 or c in '\\<>"\'' for c in target))
                except ValueError:
                    valid = False
                parts.append(f'<a href="{escape(target)}" rel="noreferrer noopener">{escape(label)}</a>' if valid else escape(token[0]))
        lines.append("".join(parts) + (text[start:] if plain else escape(text[start:])))
    return " ".join(blocks) if plain else Markup("".join(blocks))
