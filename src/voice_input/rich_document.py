"""A small, inert Markdown subset shared by the F8 preview and Windows paste."""
from __future__ import annotations

from html import escape
import re

from . import tables


_HEADING = re.compile(r"(#{1,6})\s+(.+)")
_ITEM = re.compile(r"(?:[-+*•]|([0-9]{1,6})[.)、．])\s+(.+)")
_INLINE = re.compile(r"(\*\*|__|`)(.+?)\1")
_QUOTE = re.compile(r"^>(?![=\d])\s*(.*)")
_NOTE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION|CALLOUT)\]\s*", re.I)
_ICONS = {"NOTE": "💡", "TIP": "💡", "CALLOUT": "💡", "IMPORTANT": "📌",
          "WARNING": "⚠️", "CAUTION": "⚠️"}
_ICON = ("💡", "📌", "⚠", "ℹ", "🔔", "✅")


def _emphasis(escaped: str) -> str:
    """The argument is already escaped. Never interpret links, images or raw HTML."""
    def wrap(match):
        tag = "code" if match[1] == "`" else "strong"
        return f"<{tag}>{match[2]}</{tag}>"

    return _INLINE.sub(wrap, escaped)


def _inline(text: str) -> str:
    return _emphasis(escape(text))


def _quote(lines: list[str]) -> str:
    note = _NOTE.match(lines[0])
    if note:
        lines[0] = lines[0][note.end():]
    content = "<br>".join(_inline(line) for line in lines).strip()
    if note or lines[0].startswith(_ICON):
        if note:
            if not lines[0]:
                content = content.removeprefix("<br>")
            if not content.startswith(_ICON):
                content = _ICONS[note[1].upper()] + " " + content
        content = ('<p style="background-color:#E2F3EB;color:#164E42;">'
                   + content + "</p>")
    return "<blockquote>" + content + "</blockquote>"


def parse_table(source: str) -> tables.Rows:
    """Allow single-dash dividers and check the source and visible cell values."""
    lines = source.strip().splitlines()
    if len(lines) >= 2:
        lines[1] = "|".join(
            "---" if re.fullmatch(r":?-:?", part.strip()) else part
            for part in lines[1].split("|")
        )
    rows = tables.parse_table("\n".join(lines))

    def visible(cell):
        # A marker such as **=SUM(A1)** can expose a formula after rendering.
        plain = _INLINE.sub(r"\2", cell)
        return re.sub("[\u200b-\u200f\u2060\ufeff]", "", plain)

    values = tuple(tuple(visible(cell) for cell in row) for row in rows)
    if values != rows:
        tables.parse_table(tables.markdown(values))
    return rows


def _table(source: str) -> str:
    try:
        rows = parse_table(source)
    except ValueError:
        return "<pre>" + escape(source) + "</pre>"
    html = tables.html_table(rows)
    html = re.sub(r"(?<=>)[^<]+(?=<)", lambda m: _emphasis(m[0]), html)
    return html.replace("<th>", '<th bgcolor="#DFF2EB">')


def render(text: str) -> str:
    """Return an HTML fragment. Unsupported syntax remains readable as text."""
    lines = text.replace("\x00", "\ufffd").splitlines()
    parts: list[str] = []
    paragraph: list[str] = []

    def flush():
        if paragraph:
            parts.append("<p>" + "<br>".join(paragraph) + "</p>")
            paragraph.clear()

    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line:
            flush()
        elif line.startswith(("```", "~~~")):
            flush()
            start = i
            while i < len(lines) and lines[i].strip() != line[:3]:
                i += 1
            # Keep an unmatched opening fence so an unfinished reply is visible.
            if i == len(lines):
                start -= 1
            code = "\n".join(lines[start:i])
            parts.append("<pre>" + escape(code) + "</pre>")
            i += 1
        elif heading := _HEADING.fullmatch(line):
            flush()
            tag = "h" + str(len(heading[1]))
            parts.append(f"<{tag}>{_inline(heading[2])}</{tag}>")
        elif item := _ITEM.fullmatch(line):
            flush()
            tag = "ol" if item[1] else "ul"
            attr = f' start="{int(item[1])}"' if item[1] and item[1] != "1" else ""
            parts.append(f"<{tag}{attr}><li>{_inline(item[2])}</li>")
            while i < len(lines):
                following = _ITEM.fullmatch(lines[i].strip())
                if not following or bool(item[1]) != bool(following[1]):
                    break
                parts.append(f"<li>{_inline(following[2])}</li>")
                i += 1
            parts.append(f"</{tag}>")
        elif re.match(r"^>\s+(?:[=+-]?\d|=)", line):
            paragraph.append(_inline(line))
        elif quoted := _QUOTE.match(line):
            flush()
            quote = [quoted[1]]
            while i < len(lines) and (following := _QUOTE.match(lines[i].strip())):
                bare_marker = len(quote) == 1 and _NOTE.fullmatch(quote[0])
                if _NOTE.match(following[1]) or (following[1].startswith(_ICON) and not bare_marker):
                    break
                quote.append(following[1])
                i += 1
            parts.append(_quote(quote))
        elif ("|" in line and i < len(lines) and "|" in lines[i]
              and re.fullmatch(r"[\s|:-]+", lines[i])):
            flush()
            start = i - 1
            while i < len(lines) and "|" in lines[i]:
                i += 1
            parts.append(_table("\n".join(lines[start:i])))
        else:
            paragraph.append(_inline(line))
    flush()
    return "".join(parts)


def cf_html(text: str) -> bytes:
    """Windows HTML Format uses absolute UTF-8 byte offsets, without the NUL."""
    header = (b"Version:1.0\r\nStartHTML:%010d\r\nEndHTML:%010d\r\n"
              b"StartFragment:%010d\r\nEndFragment:%010d\r\n")
    before = b'<html><head><meta charset="utf-8"></head><body><!--StartFragment-->'
    fragment = render(text).encode("utf-8")
    after = b"<!--EndFragment--></body></html>"
    start = len(header % (0, 0, 0, 0))
    first = start + len(before)
    last = first + len(fragment)
    return header % (start, last + len(after), first, last) + before + fragment + after
