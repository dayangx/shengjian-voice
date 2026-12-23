"""One validated cell matrix for the preview, HTML clipboard and plain text."""
from __future__ import annotations

from html import escape
import re

Rows = tuple[tuple[str, ...], ...]


def parse_table(text: str) -> Rows:
    """Accept a single rectangular pipe table, never an answer or arbitrary HTML."""
    lines = text.strip().splitlines()
    if not 3 <= len(lines) <= 22:
        raise ValueError("需要表头和 1 至 20 行数据。")
    grid = []
    for line in lines:
        line = line.strip()
        cells = tuple(x.strip() for x in line.removeprefix("|").removesuffix("|").split("|"))
        if not 2 <= len(cells) <= 8 or (grid and len(cells) != len(grid[0])):
            raise ValueError("每行需要相同的 2 至 8 列。")
        if len(grid) == 1:
            if not all(re.fullmatch(r":?-{2,}:?", s) for s in cells):
                raise ValueError("缺少表头分隔行。")
        else:
            if not any(cells) or (not grid and not all(cells)):
                raise ValueError("表头或数据行为空。")
            for s in cells:
                # Both clipboard representations must describe the very same inert cells.
                if (len(s) > 200 or "\t" in s or re.match(r"[=+@＝＋＠－]", s)
                        or (s.startswith("-") and not re.fullmatch(r"-\d+(?:\.\d+)?[%％°℃\w]*", s))
                        or re.search(r"</?[a-zA-Z]|\]\s*\(|```", s)):
                    raise ValueError("单元格含长文本、公式或链接标记。")
        grid.append(cells)
    return (grid[0], *grid[2:])


def markdown(rows: Rows) -> str:
    lines = (rows[0], ("---",) * len(rows[0]), *rows[1:])
    return "\n".join("| " + " | ".join(row) + " |" for row in lines)


def tsv(rows: Rows) -> str:
    return "\r\n".join("\t".join(row) for row in rows)


def html_table(rows: Rows) -> str:
    def row(values, tag):
        cells = "".join(f"<{tag}>{escape(s)}</{tag}>" for s in values)
        return f"<tr>{cells}</tr>"

    body = "".join(row(values, "td") for values in rows[1:])
    return ('<table border="1" cellspacing="0" cellpadding="5"><thead>'
            + row(rows[0], "th") + "</thead><tbody>" + body + "</tbody></table>")


def cf_html(rows: Rows) -> bytes:
    """Windows HTML Format offsets are absolute UTF-8 byte counts, excluding NUL."""
    header = (b"Version:1.0\r\nStartHTML:%010d\r\nEndHTML:%010d\r\n"
              b"StartFragment:%010d\r\nEndFragment:%010d\r\n")
    before = b'<html><head><meta charset="utf-8"></head><body><!--StartFragment-->'
    fragment = html_table(rows).encode("utf-8")
    after = b"<!--EndFragment--></body></html>"
    start = len(header % (0, 0, 0, 0))
    first = start + len(before)
    last = first + len(fragment)
    return header % (start, last + len(after), first, last) + before + fragment + after
