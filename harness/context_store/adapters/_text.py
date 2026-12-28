"""Texts of the formats that outside services keep their words in, as plain text: the document format of
Jira (ADF) here.

What comes in is the service's JSON, so nothing in it is trusted: what is not of the shape that is expected is ignored,
and what is nested deeper than MAX_DEPTH is cut."""
from __future__ import annotations

import re

MAX_DEPTH = 50
BLOCKS = {"paragraph", "heading", "blockquote", "panel", "rule", "mediaSingle", "mediaGroup", "blockCard", "expand",
          "nestedExpand"}   # what ends with a line break
LISTS = {"bulletList", "orderedList", "taskList", "decisionList"}
ITEMS = {"listItem", "taskItem", "decisionItem"}
CELLS = {"tableCell", "tableHeader"}


def adf_to_text(node: object) -> str:
    """The words of an ADF document, one block to a line. A link is `text (address)`, a mention `@name`, a list item
    `- text`; code and tables are set off by an empty line. At most one empty line in a row, none at the ends."""
    text = _render(node, 0).replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _render(node: object, depth: int) -> str:
    if depth > MAX_DEPTH:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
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
        name = attrs.get("text")
        return "@" + name.lstrip("@") if isinstance(name, str) else ""
    if kind in ("inlineCard", "blockCard"):
        address = attrs.get("url")
        address = address if isinstance(address, str) else ""
        return _block(address) if kind == "blockCard" else address
    if kind == "emoji":
        shown = attrs.get("text") or attrs.get("shortName")
        return shown if isinstance(shown, str) else ""
    if kind in ("media", "mediaInline"):
        return ""
    if kind == "table":
        return "\n" + _table(node, depth) + "\n"
    inner = _render(node.get("content"), depth)
    if kind == "codeBlock":
        return "\n" + inner.rstrip("\n") + "\n\n"
    if kind in ITEMS:
        first, *more = inner.rstrip("\n").split("\n")
        return "- " + first + "".join("\n" + ("  " + line if line else line) for line in more) + "\n"
    if kind in LISTS:
        return _block(inner)
    return _block(inner) if kind in BLOCKS else inner


def _block(text: str) -> str:
    return text if text.endswith("\n") else text + "\n"


def _words(node: dict) -> str:
    value = node.get("text")
    if not isinstance(value, str):
        return ""
    marks = node.get("marks")
    for mark in marks if isinstance(marks, list) else []:
        if isinstance(mark, dict) and mark.get("type") == "link":
            attrs = mark.get("attrs")
            address = attrs.get("href") if isinstance(attrs, dict) else None
            if isinstance(address, str) and address:
                return address if value == address or not value.strip() else f"{value} ({address})"
    return value


def _table(node: dict, depth: int) -> str:
    rows = node.get("content")
    lines = []
    for row in rows if isinstance(rows, list) else []:
        cells = row.get("content") if isinstance(row, dict) and row.get("type") == "tableRow" else None
        lines.append(" | ".join(" ".join(_render(cell, depth + 2).split())
                                for cell in cells if isinstance(cell, dict) and cell.get("type") in CELLS)
                     if isinstance(cells, list) else "")
    return "".join(line + "\n" for line in lines)
