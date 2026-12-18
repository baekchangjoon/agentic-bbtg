"""Strict grammar for GPath strings (Task 18, static check).

RestAssured, JsonPath and XmlPath hand a GPath string to Groovy, which
evaluates it as code, so a path such as ``"collect { 'id'.execute() }"`` runs a
process. Instead of listing dangerous Groovy forms (an arms race: ``as File``,
``.&``, ``invokeMethod``, unicode escapes ...), ``gpath_problem`` parses the
string with a small grammar of what a test assertion needs and refuses
everything else:

* a path of names: ``a.b``, ``a?.b``, ``items*.id``, ``**.x``, ``it.@type``,
  quoted keys (``data."first-name"``), indexes and ranges (``[0]``, ``[-1]``,
  ``[0..2]``, ``['k']``), a leading ``$`` for the root;
* calls of a fixed set of side-effect-free functions with no argument
  (``size() sum() max() min() flatten() unique() ...``) or with literal
  arguments (``contains('x')``, ``join(',')``);
* closures only after ``find findAll collect any every ...``: ``{ [x ->] e }``
  where ``e`` compares paths that start at ``it`` (or a closure parameter) with
  literals or other such paths, using ``== != < > <= >= =~ ==~ in && || !``;
  the right side of ``=~``/``==~`` must be a single-quoted string or a
  ``/slashy/`` regex that has no ``$`` and does not start with ``*`` or ``/``
  (Groovy's lexer reads ``/*`` and ``//`` as comments, never as a slashy
  string, so such text would be different code to Groovy than to this parser);
* tokens are separated by spaces and tabs only (a newline ends a Groovy
  statement, and other characters that Python calls space can be part of a
  Groovy identifier).

Refused, among others: any call not in the sets (``invokeMethod``,
``execute``, ``with``, ``each``), ``as``, assignment (``=``, ``+=``), method
pointers (``.&``), ``new``, ``.text``, ``class``/``metaClass``, a bare name
inside a closure other than ``it`` or a parameter (it would resolve to a class
such as ``File`` or ``System``), ``$`` (GString interpolation) and every
backslash, so unicode escapes, which Groovy reads like javac, cannot hide a
name.

Names in ``FORBIDDEN`` are matched exactly, because Groovy method names and
class names are case-sensitive. Property names are the exception: Groovy
reads ``x.Text`` through the getter ``"get" + capitalize(name)``, the same
``getText()`` as ``x.text``, so the property-style names in
``_FORBIDDEN_PROPERTIES`` are also refused with any case of their first letter.

``java_format`` applies Java's ``String.format`` the way RestAssured does with
``withArgs(...)`` and ``path(p, args...)``, so the formatted path is what gets
checked. It models only what it can model exactly: ``%%`` and a plain ``%s``
(optionally ``%n$s`` or ``%<s``) with no flag, width or precision.
``format_problem`` names any other specifier (``%.0s`` truncates, ``%b``,
``%c``, ``%h``, ``%d``, ``%n`` ... render the value differently), and the
caller reports such a template as ``unverifiable-gpath``.
"""

from __future__ import annotations

import re

# no-argument calls that only compute on the value
SAFE_NOARG = frozenset(
    "size sum max min flatten unique sort count first last isEmpty keySet values reverse toLowerCase "
    "toUpperCase trim toInteger toLong toDouble toBigDecimal".split()
)
# calls whose arguments must all be literals
SAFE_LITERAL_ARGS = frozenset("contains startsWith endsWith join take drop".split())
# calls that take one closure
SAFE_CLOSURE = frozenset(
    "find findAll collect collectMany any every count sum max min sort unique groupBy countBy findIndexOf".split()
)
FORBIDDEN = frozenset(
    "execute evaluate Eval getClass class metaClass getMetaClass Runtime runtime ProcessBuilder System new "
    "invokeMethod this super owner delegate thisObject binding properties text as instanceof with each tap "
    "identity call curry getProperty setProperty".split()
)
# names Groovy also resolves as a property through a getter, so 'Text' is 'text'
_FORBIDDEN_PROPERTIES = frozenset(
    "class metaClass text properties binding owner delegate thisObject runtime".split()
)


def _cap(name: str) -> str:
    return name[:1].upper() + name[1:]


_FORBIDDEN_GETTERS = frozenset(_cap(n) for n in _FORBIDDEN_PROPERTIES)
_LITERAL_WORDS = frozenset("true false null".split())

_OPS = (
    "==~", "?.", "*.", ".@", "..", "**", "==", "!=", "<=", ">=", "&&", "||", "=~", "->",
    ".", "[", "]", "{", "}", "(", ")", ",", "!", "<", ">", "-", "@",
)
_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)*")  # RestAssured quotes hyphenated keys
_NUM = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_STR = re.compile(r"'[^'\\$\n]*'|\"[^\"\\$\n]*\"")
_SQ_STR = re.compile(r"'[^'\\$\n]*'")
# a slashy regex never starts with '*' or '/' (Groovy reads '/*' and '//' as comments)
_SLASHY = re.compile(r"/(?![*/])(?:[^/\\$\n]|\\[^u\n])+/")
_CMP = frozenset(("==", "!=", "<", ">", "<=", ">="))
_REGEX_OPS = frozenset(("=~", "==~"))

# Java format specifiers (java.util.Formatter), with an optional argument index.
FORMAT_SPEC = re.compile(r"%(?:(?P<idx>[0-9]+\$|<)?[-#+ 0,(]*[0-9]*(?:\.[0-9]+)?(?P<conv>[a-zA-Z%]))")
# the specifiers java_format models exactly: %% and a plain %s (with an argument index)
_PLAIN_SPEC = re.compile(r"%(?:%|(?:[1-9][0-9]*\$|<)?s)")


class _Bad(Exception):
    pass


def _tokenize(text: str) -> list[tuple[str, str]]:
    toks: list[tuple[str, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        c = text[pos]
        if c in " \t":
            pos += 1
            continue
        if toks and toks[-1][0] == "op" and toks[-1][1] in _REGEX_OPS:
            m = (_SLASHY if c == "/" else _SQ_STR).match(text, pos)
            if not m:
                raise _Bad(f"has {toks[-1][1]!r} not followed by a single-quoted string or a /slashy/ regex "
                           "(with no '$', not starting with '*' or '/')")
            toks.append(("str", m.group()))
            pos = m.end()
            continue
        for kind, rx in (("id", _ID), ("num", _NUM), ("str", _STR)):
            m = rx.match(text, pos)
            if m:
                toks.append((kind, m.group()))
                pos = m.end()
                break
        else:
            for op in _OPS:
                if text.startswith(op, pos):
                    toks.append(("op", op))
                    pos += len(op)
                    break
            else:
                raise _Bad(f"has {c!r}, which is outside the safe subset")
    return toks


class _Parser:
    def __init__(self, toks: list[tuple[str, str]]):
        self.toks = toks
        self.i = 0

    # --- helpers --------------------------------------------------------
    def peek(self, off: int = 0) -> tuple[str, str]:
        j = self.i + off
        return self.toks[j] if j < len(self.toks) else ("eof", "")

    def at(self, value: str) -> bool:
        kind, v = self.peek()
        return kind == "op" and v == value

    def take(self, value: str) -> None:
        if not self.at(value):
            kind, v = self.peek()
            raise _Bad(f"expected {value!r} but found {v or 'the end'!r}")
        self.i += 1

    @staticmethod
    def name_ok(name: str) -> None:
        if name in FORBIDDEN or _cap(name) in _FORBIDDEN_GETTERS:
            raise _Bad(f"uses {name!r}")

    # --- grammar --------------------------------------------------------
    def path(self) -> None:
        if self.peek()[0] == "eof":
            return
        self.postfix(scope=None)
        if self.peek()[0] != "eof":
            raise _Bad(f"has {self.peek()[1]!r} after the path; only a path is allowed at the top level")

    def expr(self, scope: frozenset[str]) -> None:
        self.conj(scope)
        while self.at("||"):
            self.i += 1
            self.conj(scope)

    def conj(self, scope: frozenset[str]) -> None:
        self.neg(scope)
        while self.at("&&"):
            self.i += 1
            self.neg(scope)

    def neg(self, scope: frozenset[str]) -> None:
        if self.at("!"):
            self.i += 1
            self.neg(scope)
            return
        self.compare(scope)

    def compare(self, scope: frozenset[str]) -> None:
        self.operand(scope)
        kind, v = self.peek()
        if kind == "op" and v in _CMP:
            self.i += 1
            self.operand(scope)
        elif kind == "op" and v in _REGEX_OPS:
            self.i += 1
            if self.peek()[0] != "str":  # the tokenizer allows nothing else
                raise _Bad(f"has {v!r} without a regular expression literal")
            self.i += 1
        elif kind == "id" and v == "in":
            self.i += 1
            self.operand(scope)

    def operand(self, scope: frozenset[str]) -> None:
        kind, v = self.peek()
        if kind == "num" or kind == "str" or (kind == "id" and v in _LITERAL_WORDS):
            self.i += 1
            return
        if kind == "op" and v == "-" and self.peek(1)[0] == "num":
            self.i += 2
            return
        if kind == "op" and v == "[":  # list literal of literals
            self.i += 1
            if not self.at("]"):
                self.literal()
                while self.at(","):
                    self.i += 1
                    self.literal()
            self.take("]")
            return
        if kind == "op" and v == "(":
            self.i += 1
            self.expr(scope)
            self.take(")")
            return
        self.postfix(scope)

    def literal(self) -> None:
        kind, v = self.peek()
        if kind in ("num", "str") or (kind == "id" and v in _LITERAL_WORDS):
            self.i += 1
        elif kind == "op" and v == "-" and self.peek(1)[0] == "num":
            self.i += 2
        else:
            raise _Bad(f"has {v or 'the end'!r} where only a literal is allowed")

    def postfix(self, scope: frozenset[str] | None) -> None:
        """A path. ``scope`` None: the top level (names are keys of the root)."""
        kind, v = self.peek()
        if scope is None:
            if kind == "id":
                self.name_ok(v)
                self.i += 1
                self.after_name(v)
            elif kind == "str":
                self.name_ok(v[1:-1])
                self.i += 1
            elif kind == "op" and v == "**":
                self.i += 1
            elif kind == "op" and v == "[":
                self.index()
            else:
                raise _Bad(f"starts with {v or 'nothing'!r}")
        else:
            if kind != "id" or (v != "it" and v not in scope):
                raise _Bad(f"has {v or 'nothing'!r} inside a closure; a path there must start at 'it' or a parameter")
            self.i += 1
        while True:
            kind, v = self.peek()
            if kind != "op":
                return
            if v in (".", "?.", "*."):
                self.i += 1
                self.member()
            elif v == ".@":
                self.i += 1
                k2, name = self.peek()
                if k2 != "id":
                    raise _Bad("has '.@' without an attribute name")
                self.name_ok(name)
                self.i += 1
            elif v == "[":
                self.index()
            else:
                return

    def member(self) -> None:
        kind, v = self.peek()
        if kind == "id":
            self.name_ok(v)
            self.i += 1
            self.after_name(v)
        elif kind == "str":
            self.name_ok(v[1:-1])
            self.i += 1
        elif kind == "op" and v == "@":
            self.i += 1
            k2, name = self.peek()
            if k2 != "id":
                raise _Bad("has '@' without an attribute name")
            self.name_ok(name)
            self.i += 1
        elif kind == "op" and v == "**":
            self.i += 1
        else:
            raise _Bad(f"has {v or 'nothing'!r} after '.'")

    def after_name(self, name: str) -> None:
        """A call or closure right after a name."""
        if self.at("("):
            self.i += 1
            if name in SAFE_NOARG and self.at(")"):
                self.i += 1
                return
            if name in SAFE_LITERAL_ARGS:
                self.literal()
                while self.at(","):
                    self.i += 1
                    self.literal()
                self.take(")")
                return
            raise _Bad(f"calls {name!r}, which is not in the safe set")
        if self.at("{"):
            if name not in SAFE_CLOSURE:
                raise _Bad(f"has a closure after {name!r}; only find/findAll/collect-style calls take one")
            self.i += 1
            params: set[str] = set()
            if self.peek()[0] == "id" and (self.peek(1) == ("op", "->") or self.peek(1) == ("op", ",")):
                while True:
                    kind, p = self.peek()
                    if kind != "id" or "-" in p:
                        raise _Bad("has a closure parameter that is not a name")
                    self.name_ok(p)
                    params.add(p)
                    self.i += 1
                    if self.at(","):
                        self.i += 1
                        continue
                    self.take("->")
                    break
            self.expr(frozenset(params))
            self.take("}")
        elif self.peek()[0] in ("str", "num") or (self.peek()[0] == "id" and self.peek()[1] != "in"):
            raise _Bad(f"has a Groovy command expression after {name!r}")

    def index(self) -> None:
        self.take("[")
        kind, v = self.peek()
        if kind == "str":
            self.name_ok(v[1:-1])
            self.i += 1
        else:
            self.number()
            if self.at(".."):
                self.i += 1
                self.number()
        self.take("]")

    def number(self) -> None:
        if self.at("-"):
            self.i += 1
        if self.peek()[0] != "num":
            raise _Bad("has an index that is not a number or a quoted key")
        self.i += 1


def gpath_problem(text: str) -> str | None:
    """None if ``text`` is in the safe GPath grammar, else why not."""
    shown = text
    if text == "$" or text.startswith(("$.", "$[")):
        text = text[1:].lstrip(".") if text.startswith("$.") else text[1:]
    if "\\" in text:
        return f"GPath {shown!r} has a backslash; escapes (unicode escapes too) are outside the safe subset"
    try:
        _Parser(_tokenize(text)).path()
    except _Bad as e:
        return f"GPath {shown!r} {e}"
    return None


def format_problem(template: str) -> str | None:
    """None if every format specifier of ``template`` is one ``java_format`` models exactly."""
    for m in FORMAT_SPEC.finditer(template):
        if not _PLAIN_SPEC.fullmatch(m.group()):
            return (f"GPath template {template!r} has the format specifier {m.group()!r}; only a plain '%s' "
                    "(no flag, width or precision) and '%%' can be checked")
    return None


def java_format(template: str, values: list[str] | None) -> str | None:
    """``String.format(template, values...)`` for ``%%`` and plain ``%s`` specifiers.

    ``values`` None: the arguments are not known; each specifier becomes ``0``
    (the arguments are checked on their own). None is returned when the
    format would fail at run time or uses a specifier that is not modelled
    (see ``format_problem``).
    """
    if format_problem(template):
        return None
    out: list[str] = []
    pos = 0
    nxt = 0
    last: int | None = None
    for m in FORMAT_SPEC.finditer(template):
        out.append(template[pos : m.start()])
        pos = m.end()
        if m.group("conv") == "%":
            out.append("%")
            continue
        idx = m.group("idx")
        if idx == "<":
            if last is None:
                return None
            index = last
        elif idx:
            index = int(idx[:-1]) - 1
        else:
            index = nxt
            nxt += 1
        last = index
        if values is None:
            out.append("0")
            continue
        if not 0 <= index < len(values):
            return None
        out.append(values[index])
    out.append(template[pos:])
    return "".join(out)


SAFE_UNKNOWN_ARG = re.compile(r"[A-Za-z0-9_.\-]*")
