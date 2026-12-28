"""Texts of the formats that outside services keep their words in, as plain text: the document format of
Jira (ADF) here.

What comes in is the service's JSON, so nothing in it is trusted: what is not of the shape that is expected is ignored,
and what is nested deeper than MAX_DEPTH is cut (where it is cut, `[…]` stands)."""
from __future__ import annotations

import re
from datetime import datetime, timezone

MAX_DEPTH = 50
CUT = "[…]"
# what ends with a line break
BLOCKS = {"paragraph", "heading", "blockquote", "panel", "rule", "mediaSingle", "mediaGroup", "blockCard"}
LISTS = {"bulletList", "orderedList", "taskList", "decisionList"}
ITEMS = {"listItem", "taskItem", "blockTaskItem", "decisionItem"}
TASKS = {"taskItem", "blockTaskItem"}
CELLS = {"tableCell", "tableHeader"}
EXPANDS = {"expand", "nestedExpand"}


def adf_to_text(node: object) -> str:
    """The words of an ADF document, one block to a line. A link is `text (address)`, a mention `@name`, a list item
    `- text` (`1. text` in a numbered list, `- [x] text` for a task); code and tables are set off by an empty line. At
    most one empty line in a row, none at the ends."""
    text = _render(node, 0).replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _inside(content: object, depth: int) -> str:
    """What the children are, or the cut where the children would be deeper than allowed."""
    if not isinstance(content, (list, str)) or not content:
        return ""
    return CUT if depth >= MAX_DEPTH else _render(content, depth + 1)


def _render(node: object, depth: int) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        if depth >= MAX_DEPTH:
            return CUT if node else ""
        return "".join(_render(each, depth + 1) for each in node)
    if not isinstance(node, dict):
        return ""
    kind = node.get("type")
    attrs = node.get("attrs")
    attrs = attrs if isinstance(attrs, dict) else {}
    if kind == "text":
        return _words(node)
    if kind == "hardBreak":
        return "\n"
    if kind == "mention":
        name = attrs.get("text") if isinstance(attrs.get("text"), str) and attrs.get("text") else attrs.get("id")
        return "@" + name.lstrip("@") if isinstance(name, str) else ""
    if kind in ("inlineCard", "blockCard"):
        address = _address(attrs)
        return _block(address) if kind == "blockCard" else address
    if kind == "emoji":
        shown = attrs.get("text") or attrs.get("shortName")
        return shown if isinstance(shown, str) else ""
    if kind == "status":
        return attrs["text"] if isinstance(attrs.get("text"), str) else ""
    if kind == "date":
        return _date(attrs.get("timestamp"))
    if kind in ("media", "mediaInline"):
        alt = attrs.get("alt")
        return f"[그림: {alt}]" if isinstance(alt, str) and alt else "[그림]"
    if kind == "table":
        return "\n" + _table(node, depth) + "\n"
    if kind in LISTS:
        return _block(_list(node, attrs, depth))
    inner = _inside(node.get("content"), depth)
    if kind == "codeBlock":
        return "\n" + inner.rstrip("\n") + "\n\n"
    if kind in ITEMS:   # one that is not in a list of its own kind
        return _item(inner, "- ")
    if kind in EXPANDS:
        title = attrs.get("title")
        return _block(f"{title}\n{inner}" if isinstance(title, str) and title else inner)
    return _block(inner) if kind in BLOCKS else inner


def _block(text: str) -> str:
    return text if text.endswith("\n") else text + "\n"


def _address(attrs: dict) -> str:
    data = attrs.get("data")
    for address in (attrs.get("url"), data.get("url") if isinstance(data, dict) else None):
        if isinstance(address, str) and address:
            return address
    return ""


def _date(timestamp: object) -> str:
    """A date is a time in milliseconds, a number or the digits of one."""
    if isinstance(timestamp, str) and re.fullmatch(r"[0-9]{1,18}", timestamp):
        timestamp = int(timestamp)
    if type(timestamp) is not int:
        return ""
    try:
        return datetime.fromtimestamp(timestamp / 1000, timezone.utc).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def _item(inner: str, marker: str) -> str:
    first, *more = inner.rstrip("\n").split("\n")
    indent = " " * len(marker)
    return marker + first + "".join("\n" + (indent + line if line else line) for line in more) + "\n"


def _list(node: dict, attrs: dict, depth: int) -> str:
    content = node.get("content")
    if not isinstance(content, list) or not content:
        return ""
    if depth >= MAX_DEPTH:
        return CUT
    number = attrs.get("order")
    number = number if type(number) is int and number >= 0 else 1
    items = []
    for each in content:
        kind = each.get("type") if isinstance(each, dict) else None
        inner = _render(each.get("content"), depth + 2) if kind in ITEMS else _render(each, depth + 1)
        if kind not in ITEMS:
            items.append(inner)
            continue
        if node.get("type") == "orderedList":
            marker, number = f"{number}. ", number + 1
        elif kind in TASKS:
            state = each.get("attrs")
            marker = "- [x] " if isinstance(state, dict) and state.get("state") == "DONE" else "- [ ] "
        else:
            marker = "- "
        items.append(_item(inner, marker))
    return "".join(items)


def _words(node: dict) -> str:
    value = node.get("text")
    if not isinstance(value, str):
        return ""
    marks = node.get("marks")
    marks = [mark for mark in marks if isinstance(mark, dict)] if isinstance(marks, list) else []
    if any(mark.get("type") == "strike" for mark in marks) and value.strip():
        value = f"~~{value}~~"
    for mark in marks:
        if mark.get("type") == "link":
            attrs = mark.get("attrs")
            address = attrs.get("href") if isinstance(attrs, dict) else None
            if isinstance(address, str) and address:
                return address if value == address or not value.strip() else f"{value} ({address})"
    return value


def _table(node: dict, depth: int) -> str:
    rows = node.get("content")
    if depth >= MAX_DEPTH:
        return CUT + "\n" if rows else ""
    lines = []
    for row in rows if isinstance(rows, list) else []:
        cells = row.get("content") if isinstance(row, dict) and row.get("type") == "tableRow" else None
        lines.append(" | ".join(" ".join(_render(cell, depth + 2).split())
                                for cell in cells if isinstance(cell, dict) and cell.get("type") in CELLS)
                     if isinstance(cells, list) else "")
    return "".join(line + "\n" for line in lines)
