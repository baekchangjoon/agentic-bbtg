"""A small Java lexer and constant folder for the static check (Task 18).

Not a parser. It does what javac does before parsing, closely enough that the
rule list in ``static_check`` sees the same names javac sees:

* JLS 3.3 unicode escapes are translated first, with the even-backslash rule,
  so ``\\u0022`` ends a string and ``\\u000a`` ends a ``//`` comment.
* Comments, strings, text blocks and char literals are lexed, not stripped by
  regular expressions, and the raw line of every token is kept. Text blocks
  follow JLS 3.10.6: incidental white space is stripped before escapes are
  interpreted.
* Explicit type arguments after ``.``, ``::`` or ``new`` are dropped, so
  ``Files.<Object>write(`` is matched as ``Files.write(``.
* Identifier-ignorable characters (``Character.isIdentifierIgnorable``: format
  characters such as ZWJ, ZWNJ and the soft hyphen, and the C0/C1 controls
  U+0000-0008, U+000E-001B, U+007F-009F) are dropped from identifiers, as
  javac does, so ``Run\\u200dtime`` is ``Runtime``. Such a token is marked
  ``hidden`` so the check can report it.

``Source`` adds what the rules need on top of the tokens: call arguments,
receivers, constant folding of ``"a" + 'b' + CONST`` and a *shape* of any
string expression, in which every part that is only known at run time is
replaced by ``GAP``. The shape follows ``+``, ``concat``, ``String.join``,
``String.format``/``formatted``, ``String.valueOf`` and ``StringBuilder``
``append`` chains. ``static final`` constants declared in the same file are
folded in unless the name is declared again or used as a lambda parameter.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

GAP = "\x00"  # stands for a part of a string that is only known at run time


class LexError(Exception):
    def __init__(self, line: int, msg: str):
        super().__init__(f"line {line}: {msg}")
        self.line = line
        self.msg = msg


@dataclass(frozen=True)
class Tok:
    kind: str  # id | num | str | chr | op
    text: str
    value: str | None
    line: int
    hidden: bool = False  # identifier contained characters javac ignores


def is_ignorable(c: str) -> bool:
    """``Character.isIdentifierIgnorable`` (Python's Unicode tables for Cf)."""
    o = ord(c)
    return o <= 0x08 or 0x0E <= o <= 0x1B or 0x7F <= o <= 0x9F or unicodedata.category(c) == "Cf"


_HEX = frozenset("0123456789abcdefABCDEF")


def translate_unicode(raw: str) -> tuple[str, list[int]]:
    """JLS 3.3 unicode escapes -> characters, with the raw line of each character.

    A backslash starts an escape only when an even number of raw backslashes
    precede it; a translated character never starts another escape.
    """
    out: list[str] = []
    lines: list[int] = []
    line = 1
    run = 0  # raw backslashes immediately before position i
    i, n = 0, len(raw)
    while i < n:
        c = raw[i]
        if c == "\\" and run % 2 == 0 and i + 1 < n and raw[i + 1] == "u":
            j = i + 1
            while j < n and raw[j] == "u":
                j += 1
            digits = raw[j : j + 4]
            if len(digits) != 4 or not set(digits) <= _HEX:
                raise LexError(line, "invalid unicode escape")
            out.append(chr(int(digits, 16)))
            lines.append(line)
            run = 0
            i = j + 4
            continue
        out.append(c)
        lines.append(line)
        run = run + 1 if c == "\\" else 0
        if c == "\n" or (c == "\r" and (i + 1 >= n or raw[i + 1] != "\n")):
            line += 1
        i += 1
    return "".join(out), lines


_NUM_RE = re.compile(
    r"0[xX][0-9a-fA-F_]*(?:\.[0-9a-fA-F_]*)?(?:[pP][+-]?[0-9_]+)?[lLfFdD]?"
    r"|0[bB][01_]+[lL]?"
    r"|(?:[0-9][0-9_]*\.?[0-9_]*|\.[0-9][0-9_]*)(?:[eE][+-]?[0-9_]+)?[lLfFdD]?"
)
_OPS3 = ("...",)
_OPS2 = ("->", "::", "++", "--", "&&", "||", "==", "!=", "<=", ">=", "+=", "-=", "*=", "/=", "&=", "|=", "^=", "%=")
_OPS1 = frozenset("(){}[];,.@=<>!~?:+-*/&|^%")
_SIMPLE_ESC = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", "s": " ", '"': '"', "'": "'", "\\": "\\"}
_WS = frozenset(" \t\f\n\r")


def _escape(s: str, j: int, line: int, text_block: bool) -> tuple[str, int]:
    """Decode the escape whose backslash is at ``j``; return (value, next index)."""
    if j + 1 >= len(s):
        raise LexError(line, "unterminated escape")
    c = s[j + 1]
    if c in _SIMPLE_ESC:
        return _SIMPLE_ESC[c], j + 2
    if c in "01234567":
        k = j + 1
        limit = 3 if c in "0123" else 2
        while k < len(s) and k - (j + 1) < limit and s[k] in "01234567":
            k += 1
        return chr(int(s[j + 1 : k], 8)), k
    if text_block and c in "\n\r":
        k = j + 2
        if c == "\r" and k < len(s) and s[k] == "\n":
            k += 1
        return "", k
    raise LexError(line, f"illegal escape character \\{c}")


def lex(s: str, lines: list[int]) -> list[Tok]:
    toks: list[Tok] = []
    i, n = 0, len(s)

    def ln(k: int) -> int:
        return lines[min(k, n - 1)] if n else 1

    while i < n:
        c = s[i]
        if c in _WS:
            i += 1
        elif s.startswith("//", i):
            while i < n and s[i] not in "\n\r":
                i += 1
        elif s.startswith("/*", i):
            end = s.find("*/", i + 2)
            if end < 0:
                raise LexError(ln(i), "unterminated comment")
            i = end + 2
        elif s.startswith('"""', i):
            # JLS 3.10.6: strip incidental white space from the raw content
            # first, then interpret escapes (so a "\<newline>" continuation
            # joins the lines exactly as javac does)
            start = i
            j = i + 3
            while j < n and s[j] in " \t\f":
                j += 1
            if j >= n or s[j] not in "\n\r":
                raise LexError(ln(i), "text block must start with a line break")
            j += 2 if s.startswith("\r\n", j) else 1
            body_start = j
            while True:
                if j >= n:
                    raise LexError(ln(start), "unterminated text block")
                if s[j] == "\\":
                    j += 2  # an escaped character never closes the block
                    continue
                if s.startswith('"""', j):
                    break
                j += 1
            value = _unescape(_strip_text_block(s[body_start:j]), ln(start))
            toks.append(Tok("str", s[start : j + 3], value, ln(start)))
            i = j + 3
        elif c == '"' or c == "'":
            start = i
            j = i + 1
            buf = []
            while True:
                if j >= n or s[j] in "\n\r":
                    raise LexError(ln(start), "unterminated literal")
                if s[j] == c:
                    break
                if s[j] == "\\":
                    v, j = _escape(s, j, ln(j), False)
                    buf.append(v)
                else:
                    buf.append(s[j])
                    j += 1
            value = "".join(buf)
            if c == "'" and len(value) != 1:
                raise LexError(ln(start), "char literal must hold one character")
            toks.append(Tok("str" if c == '"' else "chr", s[start : j + 1], value, ln(start)))
            i = j + 1
        elif c.isdigit() or (c == "." and i + 1 < n and s[i + 1].isdigit()):
            m = _NUM_RE.match(s, i)
            toks.append(Tok("num", m.group(), None, ln(i)))
            i = m.end()
        elif (c == "$" or c.isidentifier()) and not is_ignorable(c):
            j = i + 1
            name = [c]
            hidden = False
            while j < n:
                d = s[j]
                if is_ignorable(d):
                    hidden = True  # javac drops it from the name
                elif d == "$" or ("a" + d).isidentifier():
                    name.append(d)
                else:
                    break
                j += 1
            toks.append(Tok("id", "".join(name), None, ln(i), hidden))
            i = j
        else:
            for op in _OPS3 + _OPS2:
                if s.startswith(op, i):
                    break
            else:
                op = c if c in _OPS1 else ""
            if not op:
                raise LexError(ln(i), f"unexpected character {c!r}")
            toks.append(Tok("op", op, None, ln(i)))
            i += len(op)
    return toks


_TB_WS = " \t\f\x0b\x1c\x1d\x1e\x1f"  # Character.isWhitespace, without line breaks


def _strip_text_block(body: str) -> str:
    """``String.stripIndent`` on the raw content; the closing line always counts."""
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    def indent(x: str) -> int:
        return len(x) - len(x.lstrip(_TB_WS))

    counted = [indent(x) for x in lines[:-1] if x.strip(_TB_WS)] + [indent(lines[-1])]
    cut = min(counted)
    return "\n".join(x[cut:].rstrip(_TB_WS) if x.strip(_TB_WS) else "" for x in lines)


def _unescape(s: str, line: int) -> str:
    out: list[str] = []
    j = 0
    while j < len(s):
        if s[j] == "\\":
            v, j = _escape(s, j, line, True)
            out.append(v)
        else:
            out.append(s[j])
            j += 1
    return "".join(out)


def drop_type_arguments(toks: list[Tok]) -> list[Tok]:
    """Drop explicit type arguments (``X.<T>m(``, ``X::<T>m``, ``new <T>X(``).

    javac accepts them even on methods that are not generic, so without this
    ``System.<Object>exit(3)`` would not look like ``System.exit(3)``. A list
    that cannot be read as type arguments is a lex error (fail closed).
    """
    out: list[Tok] = []
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        prev = out[-1] if out else None
        if t.kind == "op" and t.text == "<" and prev is not None and (
            (prev.kind == "op" and prev.text in (".", "::")) or (prev.kind == "id" and prev.text == "new")
        ):
            depth = 0
            j = i
            while j < n:
                tt = toks[j]
                if tt.text == "<":
                    depth += 1
                elif tt.text == ">":
                    depth -= 1
                    if depth == 0:
                        break
                elif not (tt.kind == "id" or tt.text in (".", ",", "?", "[", "]", "&", "@")):
                    raise LexError(t.line, "explicit type arguments could not be read")
                j += 1
            if j >= n or j + 1 >= n or toks[j + 1].kind != "id":
                raise LexError(t.line, "explicit type arguments could not be read")
            i = j + 1
            continue
        out.append(t)
        i += 1
    return out


def match_brackets(toks: list[Tok]) -> dict[int, int]:
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack: list[int] = []
    match: dict[int, int] = {}
    for k, t in enumerate(toks):
        if t.kind != "op":
            continue
        if t.text in pairs:
            stack.append(k)
        elif t.text in (")", "]", "}"):
            if not stack or pairs[toks[stack[-1]].text] != t.text:
                raise LexError(t.line, f"unbalanced {t.text!r}")
            open_ = stack.pop()
            match[open_] = k
            match[k] = open_
    if stack:
        raise LexError(toks[stack[-1]].line, f"unclosed {toks[stack[-1]].text!r}")
    return match


# ---------------------------------------------------------------------------
# expressions over the token list
# ---------------------------------------------------------------------------

_MODIFIERS = frozenset("static private public protected transient volatile".split())
_CONST_TYPES = frozenset("String int long short Integer Long".split())
# keywords after which a bare name is an expression, not a declaration
_EXPR_KEYWORDS = frozenset("return throw case else assert yield do new".split())
_FORMAT_SPEC = re.compile(r"%(?:%|n|[-#+ 0,(<]*[0-9]*(?:\$)?[-#+ 0,(<]*[0-9]*(?:\.[0-9]+)?[a-zA-Z])")
_PASS_THROUGH = frozenset("toString strip trim intern stripLeading stripTrailing".split())


class Source:
    """Tokens of one file plus the helpers the rules need."""

    def __init__(self, text: str):
        translated, lines = translate_unicode(text)
        self.toks = drop_type_arguments(lex(translated, lines))
        self.match = match_brackets(self.toks)
        self.consts: dict[str, tuple[str, bool]] = {}
        self.consts = self._constants()

    # --- small helpers ---------------------------------------------------

    def args(self, lp: int) -> list[tuple[int, int]]:
        """Top-level argument ranges [lo, hi) of the call whose '(' is at ``lp``."""
        toks, rp = self.toks, self.match[lp]
        out: list[tuple[int, int]] = []
        lo = j = lp + 1
        while j < rp:
            t = toks[j]
            if t.kind == "op" and t.text in "([{":
                j = self.match[j] + 1
                continue
            if t.kind == "op" and t.text == ",":
                out.append((lo, j))
                lo = j + 1
            j += 1
        if lo < rp or out:
            out.append((lo, rp))
        return out

    def is_new(self, k: int) -> bool:
        """``toks[k]`` is the class name of a ``new [a.b.]X(...)`` expression."""
        toks = self.toks
        j = k - 1
        while j >= 1 and toks[j].text == "." and toks[j - 1].kind == "id":
            j -= 2
        return j >= 0 and toks[j].text == "new"

    def receiver(self, k: int) -> str | None:
        toks = self.toks
        if k >= 2 and toks[k - 1].text == "." and toks[k - 2].kind == "id":
            return toks[k - 2].text
        return None

    def statement_end(self, k: int) -> int:
        """Index of the ';' (or closing bracket) that ends the expression at ``k``."""
        toks, j = self.toks, k
        while j < len(toks):
            t = toks[j]
            if t.kind == "op" and t.text in "([{":
                j = self.match[j] + 1
                continue
            if t.kind == "op" and t.text in (";", ")", "]", "}", ","):
                return j
            j += 1
        return j

    def _const(self, j: int, hi: int) -> tuple[str, bool] | None:
        """Value of a bare constant name at ``j`` (not ``a.NAME``, ``NAME(``, ``NAME.x``)."""
        toks = self.toks
        t = toks[j]
        if t.kind != "id" or t.text not in self.consts:
            return None
        if j > 0 and toks[j - 1].text == ".":
            return None
        if j + 1 < hi and toks[j + 1].kind == "op" and toks[j + 1].text in (".", "(", "["):
            return None
        return self.consts[t.text]

    # --- constants -------------------------------------------------------

    def literal(self, lo: int, hi: int) -> str | None:
        """Value of a constant string expression ("a" + 'b' + 1 + CONST), else None."""
        toks, match = self.toks, self.match
        if lo >= hi:
            return None
        parts: list[str] = []
        has_text = False
        j = lo
        want_operand = True
        while j < hi:
            t = toks[j]
            if want_operand:
                if t.kind in ("str", "chr"):
                    parts.append(t.value)
                    has_text = True
                    j += 1
                elif t.kind == "num":
                    parts.append(t.text.rstrip("lLfFdD"))
                    j += 1
                elif (c := self._const(j, hi)) is not None:
                    parts.append(c[0])
                    has_text = has_text or c[1]
                    j += 1
                elif t.text == "(" and t.kind == "op" and match[j] < hi:
                    inner = self.literal(j + 1, match[j])
                    if inner is None:
                        return None
                    parts.append(inner)
                    has_text = True
                    j = match[j] + 1
                else:
                    return None
                want_operand = False
            else:
                if t.kind == "op" and t.text == "+":
                    want_operand = True
                    j += 1
                else:
                    return None
        return "".join(parts) if has_text and not want_operand else None

    def number(self, lo: int, hi: int) -> bool:
        """[lo, hi) is a numeric literal or a numeric constant."""
        if hi - lo != 1:
            return False
        t = self.toks[lo]
        if t.kind == "num":
            return True
        c = self._const(lo, hi)
        return c is not None and not c[1]

    def _constants(self) -> dict[str, tuple[str, bool]]:
        toks = self.toks
        found: dict[str, tuple[str, bool]] = {}
        decl: dict[str, int] = {}
        for k, t in enumerate(toks):
            if t.kind != "id" or t.text != "final":
                continue
            j = k + 1
            while j < len(toks) and toks[j].kind == "id" and toks[j].text in _MODIFIERS:
                j += 1
            if j + 2 >= len(toks) or toks[j].text not in _CONST_TYPES or toks[j + 1].kind != "id":
                continue
            if toks[j + 2].text != "=":
                continue
            end = self.statement_end(j + 3)
            if end >= len(toks) or toks[end].text != ";":
                continue
            value = self.literal(j + 3, end)
            if value is None and end == j + 4 and toks[j + 3].kind == "num":
                value = toks[j + 3].text.rstrip("lLfFdD")
            if value is not None:
                found[toks[j + 1].text] = (value, toks[j].text == "String")
                decl[toks[j + 1].text] = j + 1
        if not found:
            return found
        lambda_params: set[str] = set()
        for q, t in enumerate(toks):
            if t.text != "->" or q == 0:
                continue
            if toks[q - 1].text == ")":
                lambda_params.update(x.text for x in toks[self.match[q - 1] : q] if x.kind == "id")
            elif toks[q - 1].kind == "id":
                lambda_params.add(toks[q - 1].text)
        for name in list(found):
            for m, t in enumerate(toks):
                if t.kind != "id" or t.text != name or m == decl[name]:
                    continue
                prev = toks[m - 1] if m else None
                nxt = toks[m + 1] if m + 1 < len(toks) else None
                if prev is not None and prev.text == ".":
                    continue
                declares = prev is not None and (
                    (prev.kind == "id" and prev.text not in _EXPR_KEYWORDS) or prev.text in (">", "]", "...")
                )
                assigns = nxt is not None and nxt.kind == "op" and (
                    nxt.text in ("=", "++", "--") or (nxt.text.endswith("=") and nxt.text not in ("==", "!=", "<=", ">="))
                )
                if declares or assigns or name in lambda_params:
                    del found[name]
                    break
        return found

    # --- shapes ----------------------------------------------------------

    def shape(self, lo: int, hi: int) -> tuple[str, bool]:
        """(shape, known): the string expression with run-time parts as ``GAP``.

        ``known`` says whether any constant text took part at the top level.
        """
        toks, match = self.toks, self.match
        if lo >= hi:
            return GAP, False
        operands: list[tuple[int, int]] = []
        start = j = lo
        while j < hi:
            t = toks[j]
            if t.kind == "op" and t.text in "([{":
                j = match[j] + 1
                continue
            if t.kind == "op" and t.text == "+":
                operands.append((start, j))
                start = j + 1
            elif t.kind == "op" and t.text in ("?", ":", "==", "!=", "&&", "||", "=", "->", ","):
                return GAP, False
            j += 1
        operands.append((start, hi))
        pieces: list[str] = []
        known = False
        for a, b in operands:
            piece, ok = self._operand(a, b, len(operands) > 1)
            pieces.append(piece)
            known = known or ok
        return "".join(pieces), known

    def _operand(self, a: int, b: int, in_concat: bool) -> tuple[str, bool]:
        toks, match = self.toks, self.match
        if a >= b:
            return GAP, False
        t = toks[a]
        if b - a == 1:
            if t.kind in ("str", "chr"):
                return t.value, True
            if t.kind == "num" and in_concat:
                return t.text.rstrip("lLfFdD"), False
            if (c := self._const(a, b)) is not None:
                return c[0], c[1]
            return GAP, False
        # primary
        cur: str | None = None
        known = False
        j = a
        if t.kind in ("str", "chr"):
            cur, known, j = t.value, True, a + 1
        elif t.kind == "op" and t.text == "(":
            cur, known = self.shape(a + 1, match[a])
            j = match[a] + 1
        elif t.kind == "id" and t.text == "new" and a + 2 < b and toks[a + 1].text in ("StringBuilder", "StringBuffer") \
                and toks[a + 2].text == "(":
            lp = a + 2
            args = self.args(lp)
            if not args or (len(args) == 1 and self.number(*args[0])):
                cur = ""
            elif len(args) == 1:
                cur, known = self.shape(*args[0])
            j = match[lp] + 1
        else:
            jj = a
            if t.kind == "id" and t.text == "java" and a + 4 < b and toks[a + 2].text == "lang":
                jj = a + 4  # java.lang.String
            if jj + 3 < b and toks[jj].text == "String" and toks[jj + 1].text == "." and toks[jj + 3].text == "(":
                fn, lp = toks[jj + 2].text, jj + 3
                args = self.args(lp)
                if fn == "join" and len(args) >= 2:
                    sep, k1 = self.shape(*args[0])
                    parts = [self.shape(*r) for r in args[1:]]
                    cur, known = sep.join(p for p, _ in parts), k1 or any(k for _, k in parts)
                elif fn == "format" and args:
                    fmt, known = self.shape(*args[0])
                    cur = _apply_format(fmt)
                elif fn in ("valueOf", "copyValueOf") and len(args) == 1:
                    cur, known = self.shape(*args[0])
                j = match[lp] + 1
            elif t.kind == "id" and t.text in self.consts and (a == 0 or toks[a - 1].text != ".") \
                    and toks[a + 1].text == ".":
                cur, known = self.consts[t.text]
                j = a + 1
        if cur is None:
            return GAP, False
        # suffix calls
        while j < b:
            if not (toks[j].text == "." and j + 2 < b and toks[j + 1].kind == "id" and toks[j + 2].text == "("):
                return GAP, False
            fn, lp = toks[j + 1].text, j + 2
            args = self.args(lp)
            if fn in ("concat", "append") and len(args) == 1:
                piece, k1 = self.shape(*args[0])
                cur += piece
                known = known or k1
            elif fn == "formatted":
                cur = _apply_format(cur)
            elif fn in _PASS_THROUGH and not args:
                pass
            else:
                return GAP, False
            j = match[lp] + 1
        return cur, known

    def operand_end(self, i: int) -> int | None:
        toks, match = self.toks, self.match
        n = len(toks)
        t = toks[i]
        if t.kind in ("str", "chr", "num"):
            j = i + 1
        elif t.kind == "id" and t.text == "new":
            j = i + 1
            while j < n and (toks[j].kind == "id" or toks[j].text == "."):
                j += 1
            if j < n and toks[j].text == "<":
                depth = 0
                while j < n:
                    if toks[j].text == "<":
                        depth += 1
                    elif toks[j].text == ">":
                        depth -= 1
                        if depth == 0:
                            j += 1
                            break
                    elif toks[j].kind == "op" and toks[j].text not in (",", ".", "?", "[", "]"):
                        break
                    j += 1
            while j < n and toks[j].kind == "op" and toks[j].text in "([{":
                j = match[j] + 1
        elif t.kind == "id":
            j = i + 1
        elif t.kind == "op" and t.text == "(":
            j = match[i] + 1
        else:
            return None
        while j < n:
            tt = toks[j]
            if tt.kind == "op" and tt.text == "." and j + 1 < n and toks[j + 1].kind == "id":
                j += 2
            elif tt.kind == "op" and tt.text in ("(", "["):
                j = match[j] + 1
            else:
                break
        return j

    def chains(self):
        """Yield (first, end, shape) for each string expression with constant text."""
        toks = self.toks
        n = len(toks)
        for i in range(n):
            if i > 0 and toks[i - 1].kind == "op" and toks[i - 1].text in ("+", "."):
                continue
            end = self.operand_end(i)
            if end is None:
                continue
            j = end
            while j + 1 < n and toks[j].kind == "op" and toks[j].text == "+":
                nxt = self.operand_end(j + 1)
                if nxt is None:
                    break
                j = nxt
            shape, known = self.shape(i, j)
            if known:
                yield i, j, shape
            elif toks[i].kind in ("str", "chr") and end > i + 1:
                yield i, i + 1, toks[i].value  # a literal whose method result is unknown


def _apply_format(fmt: str) -> str:
    def repl(m: re.Match) -> str:
        spec = m.group()
        if spec == "%%":
            return "%"
        if spec == "%n":
            return "\n"
        return GAP

    return _FORMAT_SPEC.sub(repl, fmt)
