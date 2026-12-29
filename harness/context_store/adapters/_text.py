"""Texts of the formats that outside services keep their words in, as plain text: the document format of
Jira (ADF) and the HTML of Teams.

What comes in is the service's, so nothing in it is trusted: what is not of the shape that is expected is ignored. ADF
that is nested deeper than MAX_DEPTH is cut (where it is cut, `[…]` stands); HTML is read tag by tag, without a tree."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from html.parser import HTMLParser

MAX_DEPTH = 50
CUT = "[…]"
# what ends with a line break
BLOCKS = {"paragraph", "heading", "blockquote", "panel", "rule", "mediaSingle", "mediaGroup", "blockCard"}
LISTS = {"bulletList", "orderedList", "taskList", "decisionList"}
ITEMS = {"listItem", "taskItem", "blockTaskItem", "decisionItem"}
TASKS = {"taskItem", "blockTaskItem"}
CELLS = {"tableCell", "tableHeader"}
EXPANDS = {"expand", "nestedExpand"}

HTML_BLOCKS = {"address", "article", "aside", "caption", "dd", "div", "dl", "dt", "figcaption", "figure", "footer",
               "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "main", "nav", "p", "section"}
HTML_CODE = {"pre", "codeblock"}
HTML_STRUCK = {"s", "strike", "del"}
HTML_EMOJI = {"emoji", "customemoji"}
HTML_UNSEEN = {"script", "style"}
HTML_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track",
             "wbr"}   # nothing is inside them, and no end tag comes
# How older clients of Teams put a message they answer into the body. From memory: the documentation does not show it.
OLD_QUOTE = re.compile(r"https?://schema\.skype\.com/reply/?", re.IGNORECASE)
QUOTED = "[인용한 글: 내용은 싣지 않음]"
# What may hold a ";" that ends no declaration: a comment, a string (a backslash escapes the character after it), or
# what is inside brackets, where a string may hold a ")". Each alternative takes a character once and ends at the end of
# the text if it is not closed, so the match is linear. Without its end it goes on to the end of the style.
_STRING = r"""\"(?:[^"\\]|\\.|\\\Z)*(?:"|\Z)|'(?:[^'\\]|\\.|\\\Z)*(?:'|\Z)"""
# An unquoted url( ) goes to its ")": an apostrophe in it (url(it's.png)) opens no string.
STYLE_INSIDES = re.compile(rf"/\*.*?(?:\*/|\Z)|{_STRING}|(?i:url)\((?!\s*[\"'])[^)]*(?:\)|\Z)"
                           rf"|\((?:{_STRING}|[^)\"'])*(?:\)|\Z)", re.DOTALL)
STYLE_NAMES = {"display": "display", "visibility": "visibility", "text-decoration": "line",
               "text-decoration-line": "line"}
# A browser drops a declaration whose value it does not know, and the one before it stands. Only for what hides.
GLOBAL_VALUES = {"inherit", "initial", "unset", "revert", "revert-layer"}
STYLE_VALUES = {
    "display": GLOBAL_VALUES | {
        "none", "contents", "block", "inline", "run-in", "flow", "flow-root", "flex", "grid", "table", "ruby", "math",
        "list-item", "inline-block", "inline-flex", "inline-grid", "inline-table", "table-row", "table-cell",
        "table-caption", "table-column", "table-column-group", "table-footer-group", "table-header-group",
        "table-row-group", "ruby-base", "ruby-text", "ruby-base-container", "ruby-text-container", "-webkit-box",
        "-webkit-inline-box", "-webkit-flex", "-webkit-inline-flex", "-ms-flexbox", "-ms-inline-flexbox", "-ms-grid",
        "-ms-inline-grid"},
    "visibility": GLOBAL_VALUES | {"visible", "hidden", "collapse"}}
LONG_REFERENCE = re.compile(r"&#(?:([0-9]{8,})|[xX]([0-9a-fA-F]{8,}));?")
MAX_INDENTS = 10   # quotes and lists deeper than this are not set in further: a prefix is on every line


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


def html_to_text(html: str) -> str:
    """The words of an HTML text, one block to a line. A link is `text (address)`, a mention `@name`, a list item
    `- text` or `1. text`, a table row `a | b`, struck text `~~text~~`; the lines of a quote begin with `> `, and code
    keeps its line breaks. What a reader of the page does not see is left out, and a message quoted the old way is only
    marked. At most one empty line in a row, none at the ends."""
    reader = _HtmlText()
    reader.feed(LONG_REFERENCE.sub(_short_reference, html))
    reader.close()
    return reader.text()


class _List:
    def __init__(self, number: int | None) -> None:
        self.number = number   # of the next item; None in a list without numbers
        self.width = 0         # of the marker of the item that is open


class _HtmlText(HTMLParser):
    """Writes lines as the tags come. There is no tree, so tags that are not closed, or closed in another order, cost
    nothing and lose no words. What stands before a line (quotes, indents, the marker of an item) is made when the line
    ends, so every change of it comes after `_block`."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._lines: list[str] = []
        self._line: list[str] = []
        self._space = False        # a blank that is written only when more words follow on the line
        self._after_blank = False
        self._unseen = False
        self._code = 0
        self._quotes = 0
        self._lists: list[_List] = []
        self._marker = ""
        self._cells: list[int] = []   # of the open row of each open table
        self._in_cell = False         # a row is one line, whatever its cells hold
        self._mention = False
        self._address = ""            # of the open link
        self._link_words: list[str] = []
        self._struck = 0
        self._strike_open = False
        self._hidden = 0
        # For each tag that struck or hid something: whether each open one does the one and the other.
        self._effects: dict[str, list[tuple[bool, bool]]] = {}

    def text(self) -> str:
        self._end_link()
        self._end_line()
        return "\n".join(self._lines).strip("\n")

    # --- what the parser finds ----------------------------------------------------------------------------------------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        given: dict[str, str] = {}
        for name, value in attrs:   # of one that is there twice the first counts, as in a browser
            given.setdefault(name, value or "")
        style = _style(given.get("style", ""))
        hidden = "hidden" in given or style.get("display") == "none" or style.get("visibility") == "hidden"
        if tag == "p":   # it ends one that was not closed
            while self._effects.get(tag):
                self._end_effect(tag)
        if tag == "blockquote" and OLD_QUOTE.fullmatch(given.get("itemtype", "").strip()) and not hidden:
            if not self._hidden:
                self._block()
                self._write(QUOTED)
                self._block()
            hidden = True
        if tag not in HTML_VOID:
            self._begin_effect(tag, tag in HTML_STRUCK or "line-through" in style.get("line", "").split(), hidden)
        if tag in HTML_UNSEEN:
            self._unseen = True
        elif hidden or self._hidden:
            return
        elif tag == "br":
            self._break()
        elif tag == "a":
            self._end_link()
            self._address = " ".join(given.get("href", "").split())
        elif tag == "at":
            self._mention = True
        elif tag == "img":
            alt = " ".join(given.get("alt", "").split())
            self._write(f"[그림: {alt}]" if alt else "[그림]")
        elif tag in HTML_EMOJI:
            self._write(given.get("alt", ""))
        elif tag == "blockquote":
            self._block()
            if self._in_cell:
                self._mark(">")
            else:
                self._quotes += 1
        elif tag in ("ul", "ol"):
            self._block()
            first = _number(given.get("start"))
            self._lists.append(_List(None if tag == "ul" else 1 if first is None else first))
        elif tag == "li":
            self._item(_number(given.get("value")))
        elif tag == "table":
            self._block()
            self._cells.append(0)
        elif tag == "tr":
            self._row()
        elif tag in ("td", "th"):
            self._cell()
        elif tag in HTML_CODE:
            self._block()
            self._code += 1
        elif tag in HTML_BLOCKS:
            self._block()

    def handle_endtag(self, tag: str) -> None:
        was_hidden = self._hidden > 0
        self._end_effect(tag)
        if tag in HTML_UNSEEN:
            self._unseen = False
        elif was_hidden:   # as its start tag was, which did nothing
            return
        elif tag == "a":
            self._end_link()
        elif tag == "at":
            self._mention = False
        elif tag == "blockquote":
            self._block()
            if self._quotes and not self._in_cell:
                self._quotes -= 1
        elif tag in ("ul", "ol", "li"):
            self._block()
            self._marker = ""
            if tag != "li" and self._lists:
                self._lists.pop()
        elif tag == "table":
            if self._cells:
                self._cells.pop()
            self._in_cell = self._in_cell and bool(self._cells)
            self._block()
        elif tag == "tr":
            self._row()
        elif tag in HTML_CODE:
            self._block()
            self._code = max(0, self._code - 1)
        elif tag in HTML_BLOCKS:
            self._block()

    def handle_data(self, data: str) -> None:
        if self._unseen or self._hidden:
            return
        if self._code:
            for index, line in enumerate(data.replace("\r\n", "\n").split("\n")):
                if index:
                    self._break()
                self._write(line)
            return
        words = re.sub(r"[ \t\r\n\f]+", " ", data)   # not a no-break space, which is written to be seen
        self._space = self._space or words.startswith(" ")
        self._write(words.strip(" "))
        self._space = self._space or words.endswith(" ")

    def _begin_effect(self, tag: str, struck: bool, hidden: bool) -> None:
        if struck or hidden or self._effects.get(tag):
            self._effects.setdefault(tag, []).append((struck, hidden))
            self._struck += struck
            self._hidden += hidden

    def _end_effect(self, tag: str) -> None:
        if self._effects.get(tag):
            struck, hidden = self._effects[tag].pop()
            self._struck -= struck
            self._hidden -= hidden
            if not self._struck:
                self._end_strike()

    # --- lines --------------------------------------------------------------------------------------------------------

    def _write(self, words: str) -> None:
        if not words:
            return
        words = words.replace("\xa0", " ")
        if self._mention:
            words = "@" + words.lstrip("@")
            self._mention = False
        if self._space and self._line and self._line[-1] != " | ":
            self._line.append(" ")
        self._space = False
        if self._struck and not self._strike_open and words.strip():
            self._line.append("~~")
            self._strike_open = True
        self._line.append(words)
        if self._address:
            self._link_words.append(words)

    def _mark(self, marker: str) -> None:
        """A marker inside a cell, where no line begins."""
        self._write(marker)
        self._space = True

    def _block(self) -> None:
        if self._in_cell:
            self._space = True
        elif self._line:
            self._end_line()

    def _break(self) -> None:
        if self._in_cell:
            self._space = True
        else:
            self._end_line()

    def _end_line(self) -> None:
        """Ends the line; one without words is an empty line, and only the first of those in a row stays."""
        self._end_strike()
        words = "".join(self._line).rstrip()
        self._line, self._space = [], False
        before = "> " * min(self._quotes, MAX_INDENTS)
        if words:
            depth = min(MAX_INDENTS, len(self._lists) - bool(self._lists and self._marker))
            before += " " * sum(each.width for each in self._lists[:depth]) + self._marker
            self._marker = ""
        if words or not self._after_blank:
            self._lines.append((before + words).rstrip())
        self._after_blank = not words

    def _end_strike(self) -> None:
        if self._strike_open:
            self._line.append("~~")
            self._strike_open = False

    def _end_link(self) -> None:
        if not self._address:
            return
        address, self._address = self._address, ""
        words, self._link_words = " ".join("".join(self._link_words).split()), []
        if words == address:
            return
        if words and self._line:
            self._line.append(f" ({address})")
        else:
            self._write(f"({address})" if words else address)

    # --- lists and tables ---------------------------------------------------------------------------------------------

    def _item(self, number: int | None) -> None:
        self._block()
        marker = "- "
        if self._lists and self._lists[-1].number is not None:
            number = self._lists[-1].number if number is None else number
            self._lists[-1].number = number + 1
            marker = f"{number}. "
        if self._in_cell:
            self._mark(marker.rstrip())
            return
        self._marker = marker
        if self._lists:
            self._lists[-1].width = len(marker)

    def _row(self) -> None:
        if len(self._cells) <= 1:   # a table inside a cell stays on the line of that cell
            self._in_cell = False
        self._block()
        if self._cells:
            self._cells[-1] = 0

    def _cell(self) -> None:
        if not self._cells:
            self._block()
            return
        self._block()
        if self._cells[-1]:
            self._space = False
            self._end_strike()
            self._line.append(" | ")
        self._cells[-1] += 1
        self._in_cell = True


def _style(text: str) -> dict[str, str]:
    """The declarations that hide or strike a text: the last of each, but an important one before the others. One a
    browser would drop (an empty value, or for display and visibility a value that is no keyword) is not one.
    Accepted: a child that sets visibility:visible inside a visibility:hidden parent is not shown either. It follows
    ordinary styles, not a browser's whole CSS grammar: a text hidden by a contrived style can be given."""
    found: dict[str, str] = {}
    fixed = set()
    for declaration in STYLE_INSIDES.sub(" ", text).lower().split(";"):
        name, _, value = declaration.partition(":")
        name = STYLE_NAMES.get(name.strip())
        value, mark, important = value.partition("!")
        if name is None or mark and important.strip() != "important" or name in fixed and not mark:
            continue
        value = value.strip()
        if not value or name in STYLE_VALUES and not set(value.split()) <= STYLE_VALUES[name]:
            continue
        found[name] = value
        if mark:
            fixed.add(name)
    return found


def _short_reference(match: re.Match) -> str:
    """A character's number of any length as the parser can read it: Python refuses to convert thousands of digits."""
    digits, hexadecimal = match[1], match[2]
    short = (digits or hexadecimal).lstrip("0")
    if len(short) > 7:   # there is no such character
        return "\ufffd"
    return f"&#{'' if digits else 'x'}{short or 0};"


def _number(text: str | None) -> int | None:
    return int(text) if text and re.fullmatch(r"[0-9]{1,9}", text) else None
