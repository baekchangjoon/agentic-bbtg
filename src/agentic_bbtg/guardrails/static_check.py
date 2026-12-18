"""Static check of generated Java code (spec '가드레일 다섯 겹' 4(b)).

``scan(paths, allow_hosts)`` looks for code a generated test must never contain:
process execution, reflection and class loading, script engines, expression
languages (SpEL and friends), file access outside the working directory,
network addresses outside the allow list, native code, ``sun.misc.Unsafe`` and
method handles. The spec is explicit that this layer can be bypassed and that
the isolated containers and the network allow list are the real defence; this
check exists to stop the obvious cases early and to leave a record.

Two engines report the same rule ids (``RULE_IDS``):

* ``builtin`` always runs. It applies Java's unicode-escape translation first
  (JLS 3.3, so ``\\u0022`` ends a string and ``\\u000a`` ends a ``//`` comment
  exactly as javac sees it), lexes the file (comments, strings, text blocks and
  char literals handled by a real lexer, not by regular expressions), and then
  matches the rule list on identifiers, on the comment- and string-free text
  and on folded string constants. Only the builtin engine knows the run's
  ``allow_hosts``, and it gives the same verdict on every machine.
* ``semgrep`` runs as well when the binary is found (``engine="auto"``), with
  ``rules/java-dangerous.yml``. Its ``network-host`` matches are re-checked
  against ``allow_hosts`` by the builtin code.

Everything fails closed: a file that cannot be read, decoded or lexed, a path
that is missing, not Java or a symbolic link, and any semgrep failure is a
finding (``unparsable`` or ``engine-error``). Every finding names its engine.
"""

from __future__ import annotations

import bisect
import ipaddress
import json
import os
import posixpath
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

RULES_FILE = Path(__file__).resolve().parent / "rules" / "java-dangerous.yml"

RULE_TEXT = {
    "process-exec": "starts or controls an operating-system process",
    "reflection": "reflection or class loading can reach any API, process execution included",
    "script-engine": "evaluates code at run time (script engine, shell or compiler)",
    "spel-eval": "evaluates an expression language (SpEL, OGNL, MVEL, EL) that can call any method",
    "file-outside-workdir": "file access not provably inside the working directory",
    "network-host": "network address outside the allow list",
    "native-code": "loads or declares native code",
    "unsafe": "uses JDK internals such as sun.misc.Unsafe",
    "method-handles": "method handles can call any method, like reflection",
}
PATTERN_RULE_IDS = frozenset(RULE_TEXT)
RULE_IDS = PATTERN_RULE_IDS | {"unparsable", "engine-error"}
ENGINES = ("auto", "builtin", "semgrep")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule_id: str
    message: str
    engine: str  # "builtin" | "semgrep"

    def to_dict(self) -> dict:
        return asdict(self)


class Findings(list):
    """``list[Finding]`` that also says which engines ran (for the record)."""

    def __init__(self, items: Iterable[Finding] = (), engines: tuple[str, ...] = ()):
        super().__init__(items)
        self.engines = engines


def scan(
    paths,
    allow_hosts: Iterable[str],
    *,
    engine: str = "auto",
    semgrep_bin: str | None = None,
    timeout: float = 300.0,
) -> Findings:
    """Check Java files (directories are searched for ``*.java``).

    ``engine``: ``auto`` (builtin, plus semgrep when installed), ``builtin``, or
    ``semgrep`` (semgrep alone; a missing binary is an ``engine-error``).
    """
    if engine not in ENGINES:
        raise ValueError(f"unknown engine {engine!r}; expected one of {ENGINES}")
    allow = _normalize_allow(allow_hosts)
    files, problems = _collect(paths)
    semgrep = semgrep_bin or shutil.which("semgrep")
    engines: list[str] = []
    if engine in ("auto", "builtin"):
        engines.append("builtin")
    if engine == "semgrep" or (engine == "auto" and semgrep):
        engines.append("semgrep")

    out: list[Finding] = [
        Finding(path, 0, "unparsable", f"file could not be checked: {why}", engines[0])
        for path, why in problems
    ]
    if "builtin" in engines:
        for path in files:
            out.extend(_builtin_file(path, allow))
    if "semgrep" in engines:
        out.extend(_semgrep_files(semgrep, files, allow, timeout))

    unique = sorted(set(out), key=lambda f: (f.path, f.line, f.rule_id, f.engine, f.message))
    return Findings(unique, tuple(engines))


# ---------------------------------------------------------------------------
# inputs
# ---------------------------------------------------------------------------


def _normalize_host(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host.rstrip(".")


def _normalize_allow(allow_hosts) -> frozenset[str]:
    if isinstance(allow_hosts, str):
        allow_hosts = [allow_hosts]
    return frozenset(_normalize_host(h) for h in allow_hosts if _normalize_host(h))


def _collect(paths) -> tuple[list[str], list[tuple[str, str]]]:
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    files: list[str] = []
    problems: list[tuple[str, str]] = []
    for given in paths:
        p = Path(given)
        if p.is_symlink():
            problems.append((str(p), "symbolic link; not followed"))
        elif p.is_dir():
            for root, dirs, names in os.walk(p):
                dirs.sort()
                for d in list(dirs):
                    if (Path(root) / d).is_symlink():
                        problems.append((str(Path(root) / d), "symbolic link; not followed"))
                        dirs.remove(d)
                for name in sorted(names):
                    fp = Path(root) / name
                    if not name.endswith(".java"):
                        continue
                    if fp.is_symlink():
                        problems.append((str(fp), "symbolic link; not followed"))
                    else:
                        files.append(str(fp))
        elif p.is_file():
            if p.suffix == ".java":
                files.append(str(p))
            else:
                problems.append((str(p), "not a Java source file"))
        else:
            problems.append((str(p), "file does not exist"))
    return files, problems


def _builtin_file(path: str, allow: frozenset[str]) -> list[Finding]:
    try:
        raw = Path(path).read_bytes()
    except OSError as e:
        return [Finding(path, 0, "unparsable", f"file could not be read: {e}", "builtin")]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        line = raw[: e.start].count(b"\n") + 1
        return [Finding(path, line, "unparsable", "file is not valid UTF-8", "builtin")]
    try:
        hits = _analyze(text, allow)
    except _LexError as e:
        return [Finding(path, e.line, "unparsable", f"file could not be lexed as Java: {e.msg}", "builtin")]
    return [
        Finding(path, line, rule, f"{RULE_TEXT[rule]} ({detail})", "builtin")
        for line, rule, detail in hits
    ]


# ---------------------------------------------------------------------------
# lexer
# ---------------------------------------------------------------------------


class _LexError(Exception):
    def __init__(self, line: int, msg: str):
        super().__init__(f"line {line}: {msg}")
        self.line = line
        self.msg = msg


@dataclass(frozen=True)
class _Tok:
    kind: str  # id | num | str | chr | op
    text: str
    value: str | None
    line: int


_HEX = frozenset("0123456789abcdefABCDEF")


def _translate_unicode(raw: str) -> tuple[str, list[int]]:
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
                raise _LexError(line, "invalid unicode escape")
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
        raise _LexError(line, "unterminated escape")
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
    raise _LexError(line, f"illegal escape character \\{c}")


def _lex(s: str, lines: list[int]) -> list[_Tok]:
    toks: list[_Tok] = []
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
                raise _LexError(ln(i), "unterminated comment")
            i = end + 2
        elif s.startswith('"""', i):
            start = i
            j = i + 3
            while j < n and s[j] in " \t\f":
                j += 1
            if j >= n or s[j] not in "\n\r":
                raise _LexError(ln(i), "text block must start with a line break")
            j += 2 if s.startswith("\r\n", j) else 1
            buf: list[str] = []
            while True:
                if j >= n:
                    raise _LexError(ln(start), "unterminated text block")
                if s.startswith('"""', j):
                    break
                if s[j] == "\\":
                    v, j = _escape(s, j, ln(j), True)
                    buf.append(v)
                else:
                    buf.append(s[j])
                    j += 1
            value = _strip_text_block("".join(buf))
            toks.append(_Tok("str", s[start : j + 3], value, ln(start)))
            i = j + 3
        elif c == '"' or c == "'":
            start = i
            j = i + 1
            buf = []
            while True:
                if j >= n or s[j] in "\n\r":
                    raise _LexError(ln(start), "unterminated literal")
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
                raise _LexError(ln(start), "char literal must hold one character")
            toks.append(_Tok("str" if c == '"' else "chr", s[start : j + 1], value, ln(start)))
            i = j + 1
        elif c.isdigit() or (c == "." and i + 1 < n and s[i + 1].isdigit()):
            m = _NUM_RE.match(s, i)
            toks.append(_Tok("num", m.group(), None, ln(i)))
            i = m.end()
        elif c == "$" or c.isidentifier():
            j = i + 1
            while j < n and (s[j] == "$" or ("a" + s[j]).isidentifier()):
                j += 1
            toks.append(_Tok("id", s[i:j], None, ln(i)))
            i = j
        else:
            for op in _OPS3 + _OPS2:
                if s.startswith(op, i):
                    break
            else:
                op = c if c in _OPS1 else ""
            if not op:
                raise _LexError(ln(i), f"unexpected character {c!r}")
            toks.append(_Tok("op", op, None, ln(i)))
            i += len(op)
    return toks


def _strip_text_block(body: str) -> str:
    body_lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    indents = [len(x) - len(x.lstrip(" \t")) for x in body_lines if x.strip()]
    cut = min(indents) if indents else 0
    return "\n".join(x[cut:].rstrip(" \t") for x in body_lines)


def _match_brackets(toks: list[_Tok]) -> dict[int, int]:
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
                raise _LexError(t.line, f"unbalanced {t.text!r}")
            open_ = stack.pop()
            match[open_] = k
            match[k] = open_
    if stack:
        raise _LexError(toks[stack[-1]].line, f"unclosed {toks[stack[-1]].text!r}")
    return match


# ---------------------------------------------------------------------------
# rule list (builtin engine). rules/java-dangerous.yml mirrors it for semgrep.
# ---------------------------------------------------------------------------

# Identifiers that are dangerous wherever they appear: in a call, a type, an
# import (static or not), a fully-qualified name or a method reference.
_IDENT_RULES: dict[str, str] = {}
for _rule, _names in {
    "process-exec": "ProcessBuilder Runtime ProcessHandle ProcessImpl getRuntime exec",
    "reflection": (
        "forName getMethod getMethods getDeclaredMethod getDeclaredMethods getField getFields "
        "getDeclaredField getDeclaredFields getConstructor getConstructors getDeclaredConstructor "
        "getDeclaredConstructors newInstance invoke setAccessible trySetAccessible ClassLoader "
        "URLClassLoader getClassLoader getSystemClassLoader getContextClassLoader loadClass "
        "defineClass ServiceLoader"
    ),
    "script-engine": (
        "ScriptEngineManager ScriptEngine ScriptEngineFactory GroovyShell GroovyClassLoader "
        "JavaCompiler ToolProvider JShell NashornScriptEngineFactory getEngineByName "
        "getEngineByExtension getEngineByMimeType"
    ),
    "spel-eval": (
        "SpelExpressionParser ExpressionParser StandardEvaluationContext SimpleEvaluationContext "
        "parseExpression TemplateParserContext Ognl OgnlContext MVEL ELProcessor ExpressionFactory"
    ),
    "file-outside-workdir": (
        "getParent getParentFile getRoot listRoots FileSystems getFileSystem createTempFile "
        "createTempDirectory"
    ),
    "native-code": "loadLibrary mapLibraryName native Linker SymbolLookup",
    "unsafe": "Unsafe",
    "method-handles": (
        "MethodHandles MethodHandle VarHandle LambdaMetafactory MethodType invokeExact "
        "invokeWithArguments privateLookupIn"
    ),
}.items():
    for _name in _names.split():
        _IDENT_RULES[_name] = _rule

_FILE_TYPES = "Files|Paths|Path|File|FileInputStream|FileOutputStream|FileReader|FileWriter|RandomAccessFile"

# Regular expressions over the comment- and string-free text (tokens joined
# without spaces, string literals replaced by "<n>" placeholders).
_TEXT_RULES: list[tuple[str, re.Pattern, str]] = [
    ("native-code", re.compile(r"\bSystem\.load\b"), "System.load"),
    ("native-code", re.compile(r"\bimport static (?:[\w$]+\.)*System\.\*"), "static import of all System members"),
    ("reflection", re.compile(r"\blang\.reflect\b"), "java.lang.reflect"),
    ("method-handles", re.compile(r"\blang\.invoke\b"), "java.lang.invoke"),
    ("unsafe", re.compile(r"\b(?:sun\.misc|sun\.reflect|jdk\.internal)\b"), "JDK internal package"),
    ("script-engine", re.compile(r"\b(?:javax\.script|jdk\.jshell|javax\.tools)\b"), "dynamic code package"),
    ("spel-eval", re.compile(r"\bspringframework\.expression\b"), "Spring expression package"),
    (
        "file-outside-workdir",
        re.compile(rf"\bimport static (?:[\w$]+\.)*(?:{_FILE_TYPES})\.[\w$*]+"),
        "static import hides file API calls",
    ),
    (
        "file-outside-workdir",
        re.compile(rf"\b(?:{_FILE_TYPES}|PrintWriter|PrintStream)::"),
        "method reference to a file API hides its path",
    ),
]

# String constants (after folding "a" + "b") that name dangerous classes.
_DANGEROUS_STRING = re.compile(
    r"java\.lang\.(?:Runtime|ProcessBuilder|ProcessImpl|reflect|invoke)|javax\.script|sun\.misc|"
    r"jdk\.internal|ProcessBuilder|getRuntime|ScriptEngine|SpelExpression|loadLibrary|theUnsafe|"
    r"MethodHandles"
)

_FILE_CTORS = frozenset({"File", "FileInputStream", "FileOutputStream", "FileReader", "FileWriter", "RandomAccessFile"})
_LITERAL_ONLY_CTORS = frozenset({"PrintWriter", "PrintStream", "Formatter"})
# Files.<method>: which arguments are written to (negative = from the end).
_FILES_WRITES = {
    "write": (0,), "writeString": (0,), "newOutputStream": (0,), "newBufferedWriter": (0,),
    "newByteChannel": (0,), "delete": (0,), "deleteIfExists": (0,), "createFile": (0,),
    "createDirectory": (0,), "createDirectories": (0,), "createLink": (0,),
    "createSymbolicLink": (0,), "setAttribute": (0,), "setPosixFilePermissions": (0,),
    "setOwner": (0,), "setLastModifiedTime": (0,), "copy": (-1,), "move": (0, -1),
}
_HOST_SINK_CTORS = frozenset({"Socket", "InetSocketAddress"})
_HOST_SINK_CALLS = frozenset({"getByName", "getAllByName", "createSocket", "createUnresolved", "host"})
_KNOWN_SCHEMES = (
    "https?|wss?|s?ftps?|ldaps?|rmi|jdbc|jar|gopher|smtps?|tcp|udp|amqps?|mqtts?|kafka|rediss?|"
    "mongodb(?:\\+srv)?|telnet|ssh|dns|iiop|nfs|smb|file"
)
_SCHEME_BEFORE_GAP = re.compile(rf"(?i)(?:^|[^a-z0-9+.\-])(?:{_KNOWN_SCHEMES})(?::/{{0,2}})?$|[a-z][a-z0-9+.\-]*:/{{1,2}}$|//$|@$")
_GAP = "\x00"  # stands for a non-constant part of a string concatenation


def _analyze(text: str, allow: frozenset[str]) -> list[tuple[int, str, str]]:
    s, lines = _translate_unicode(text)
    toks = _lex(s, lines)
    match = _match_brackets(toks)
    hits: list[tuple[int, str, str]] = []

    # 1. identifiers
    for t in toks:
        if t.kind == "id" and t.text in _IDENT_RULES:
            hits.append((t.line, _IDENT_RULES[t.text], t.text))

    # 2. comment- and string-free text
    compact, starts = _compact(toks)
    for rule, rx, what in _TEXT_RULES:
        for m in rx.finditer(compact):
            k = bisect.bisect_right(starts, m.start()) - 1
            hits.append((toks[k].line, rule, what))

    # 3. calls that take paths or hosts
    for k, t in enumerate(toks):
        if t.kind != "id" or k + 1 >= len(toks) or toks[k + 1].text != "(":
            continue
        hits.extend(_check_call(toks, match, k, allow))

    # 4. string constants: folded concatenations, dangerous names, URLs
    for first, shape in _chains(toks, match):
        line = toks[first].line
        if _DANGEROUS_STRING.search(shape):
            hits.append((line, "reflection", "string names a dangerous class or member"))
        if re.search(r"(?i)(?<![a-z0-9+.\-])file:(?=/|\x00|$)", shape):
            hits.append((line, "file-outside-workdir", "file: URL"))
        for problem in _url_problems(shape, allow):
            hits.append((line, "network-host", problem))

    # one hit per (line, rule); its detail lists everything found there
    merged: dict[tuple[int, str], list[str]] = {}
    for line, rule, detail in hits:
        merged.setdefault((line, rule), []).append(detail)
    return [(line, rule, "; ".join(sorted(set(d)))) for (line, rule), d in sorted(merged.items())]


def _compact(toks: list[_Tok]) -> tuple[str, list[int]]:
    parts: list[str] = []
    starts: list[int] = []
    pos = 0
    prev_word = False
    for k, t in enumerate(toks):
        if t.kind == "str":
            piece = f'"{k}"'
        elif t.kind == "chr":
            piece = f"'{k}'"
        else:
            piece = t.text
        word = t.kind in ("id", "num")
        if word and prev_word:
            parts.append(" ")
            pos += 1
        starts.append(pos)
        parts.append(piece)
        pos += len(piece)
        prev_word = word
    return "".join(parts), starts


# --- call arguments --------------------------------------------------------


def _args(toks: list[_Tok], match: dict[int, int], lp: int) -> list[tuple[int, int]]:
    """Top-level argument ranges [lo, hi) of the call whose '(' is at ``lp``."""
    rp = match[lp]
    out: list[tuple[int, int]] = []
    lo = j = lp + 1
    while j < rp:
        t = toks[j]
        if t.kind == "op" and t.text in "([{":
            j = match[j] + 1
            continue
        if t.kind == "op" and t.text == ",":
            out.append((lo, j))
            lo = j + 1
        j += 1
    if lo < rp or out:
        out.append((lo, rp))
    return out


def _literal(toks: list[_Tok], match: dict[int, int], lo: int, hi: int) -> str | None:
    """Value of a constant string expression ("a" + 'b' + 1), else None."""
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
            elif t.text == "(" and t.kind == "op" and match[j] < hi:
                inner = _literal(toks, match, j + 1, match[j])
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


def _is_new(toks: list[_Tok], k: int) -> bool:
    """``toks[k]`` is the class name of a ``new [a.b.]X(...)`` expression."""
    j = k - 1
    while j >= 1 and toks[j].text == "." and toks[j - 1].kind == "id":
        j -= 2
    return j >= 0 and toks[j].text == "new"


def _receiver(toks: list[_Tok], k: int) -> str | None:
    if k >= 2 and toks[k - 1].text == "." and toks[k - 2].kind == "id":
        return toks[k - 2].text
    return None


def _path_problem(path: str) -> str | None:
    if _GAP in path:
        return "path is built at run time; cannot verify it stays inside the working directory"
    if "\\" in path or re.match(r"^[A-Za-z]:", path):
        return f"Windows-style path {path!r}"
    if path.startswith("/"):
        return f"absolute path {path!r}"
    if path.startswith("~"):
        return f"home-directory path {path!r}"
    if re.match(r"(?i)^file:", path):
        return f"file: URL {path!r}"
    norm = posixpath.normpath(path) if path else "."
    if norm == ".." or norm.startswith("../"):
        return f"path {path!r} leaves the working directory"
    return None


def _inline_path_factory(toks: list[_Tok], match: dict[int, int], lo: int, hi: int) -> bool:
    """[lo, hi) is exactly ``[pkg.]Paths.get(...)`` or ``[pkg.]Path.of(...)`` with constant args."""
    if hi - lo < 4 or toks[hi - 1].text != ")":
        return False
    lp = match[hi - 1]
    if lp < lo + 3 or toks[lp - 1].kind != "id" or (toks[lp - 3].text, toks[lp - 1].text) not in (
        ("Paths", "get"),
        ("Path", "of"),
    ) or toks[lp - 2].text != ".":
        return False
    j = lp - 3
    while j > lo and toks[j - 1].text == "." and j - 2 >= lo and toks[j - 2].kind == "id":
        j -= 2
    if j != lo:
        return False
    return all(_literal(toks, match, a, b) is not None for a, b in _args(toks, match, lp))


def _check_call(toks: list[_Tok], match: dict[int, int], k: int, allow) -> list[tuple[int, str, str]]:
    name = toks[k].text
    line = toks[k].line
    lp = k + 1
    args = _args(toks, match, lp)
    values = [_literal(toks, match, a, b) for a, b in args]
    receiver = _receiver(toks, k)
    is_new = _is_new(toks, k)
    hits: list[tuple[int, str, str]] = []

    def file_hit(why: str) -> None:
        hits.append((line, "file-outside-workdir", f"{name}: {why}"))

    def net_hit(why: str) -> None:
        hits.append((line, "network-host", f"{name}: {why}"))

    # --- files
    parts_call = (is_new and name == "File") or (receiver, name) in (("Paths", "get"), ("Path", "of"))
    after_dot = k >= 1 and toks[k - 1].text == "."
    if parts_call or (after_dot and name in ("resolve", "resolveSibling")):
        if not args or any(v is None for v in values):
            file_hit("path is not a constant; cannot verify it stays inside the working directory")
        else:
            problem = _path_problem("/".join(v for v in values if v != "") if parts_call else values[0])
            if problem:
                file_hit(problem)
    elif is_new and name in _FILE_CTORS:
        if not args or values[0] is None:
            file_hit("path is not a constant; cannot verify it stays inside the working directory")
        elif problem := _path_problem(values[0]):
            file_hit(problem)
    elif is_new and name in _LITERAL_ONLY_CTORS:
        if args and values[0] is not None and (problem := _path_problem(values[0])):
            file_hit(problem)
    elif receiver == "Files" and name in _FILES_WRITES:
        for index in _FILES_WRITES[name]:
            if not args or not (-len(args) <= index < len(args)):
                file_hit("write target missing")
                continue
            a, b = args[index]
            if not _inline_path_factory(toks, match, a, b):
                file_hit("write target is not a constant Paths.get/Path.of inside the working directory")

    # --- network
    if (is_new and name in _HOST_SINK_CTORS) or (not is_new and name in _HOST_SINK_CALLS and receiver is not None):
        if args:
            a, b = args[0]
            if b - a == 1 and toks[a].kind == "num":
                pass  # port only, no host
            elif values[0] is None:
                net_hit("host is not a constant; cannot verify it is in the allow list")
            elif problem := _host_problem(values[0], allow):
                net_hit(problem)
    elif (is_new and name in ("URL", "URI")) or (receiver in ("URI", "URL") and name in ("create", "of")):
        if len(args) == 1:
            a, b = args[0]
            if not any(toks[j].kind in ("str", "chr") for j in range(a, b)):
                net_hit("address is not a constant; cannot verify it is in the allow list")
        elif len(args) > 1:
            for (a, b), v in zip(args, values):
                if v is None:
                    if b - a == 1 and (toks[a].text == "null" or toks[a].kind == "num"):
                        continue
                    net_hit("address part is not a constant; cannot verify it is in the allow list")
                    break
                if v == "" or "://" in v or (v.startswith("/") and not v.startswith("//")):
                    continue
                if re.fullmatch(rf"(?i)(?:{_KNOWN_SCHEMES})", v):
                    continue
                authority = v[2:] if v.startswith("//") else v
                authority = re.match(r"[^/?#]*", authority).group()
                if problem := _authority_problem(authority, allow):
                    net_hit(problem)
    return hits


# --- string chains ----------------------------------------------------------


def _operand_end(toks: list[_Tok], match: dict[int, int], i: int) -> int | None:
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


def _chains(toks: list[_Tok], match: dict[int, int]):
    """Yield (first literal index, shape) for each string concatenation.

    The shape is the concatenation with constants filled in and every
    non-constant operand replaced by ``_GAP``.
    """
    n = len(toks)
    for i in range(n):
        if i > 0 and toks[i - 1].kind == "op" and toks[i - 1].text in ("+", "."):
            continue
        end = _operand_end(toks, match, i)
        if end is None:
            continue
        operands = [(i, end)]
        j = end
        while j + 1 < n and toks[j].kind == "op" and toks[j].text == "+":
            nxt = _operand_end(toks, match, j + 1)
            if nxt is None:
                break
            operands.append((j + 1, nxt))
            j = nxt
        pieces: list[str] = []
        first = None
        for a, b in operands:
            if b - a == 1 and toks[a].kind in ("str", "chr"):
                pieces.append(toks[a].value)
                first = a if first is None else first
            elif b - a == 1 and toks[a].kind == "num" and len(operands) > 1:
                pieces.append(toks[a].text.rstrip("lLfFdD"))
            elif toks[a].text == "(" and match[a] == b - 1 and (v := _literal(toks, match, a + 1, b - 1)) is not None:
                pieces.append(v)
                first = a if first is None else first
            else:
                pieces.append(_GAP)
        if first is not None:
            yield first, "".join(pieces)


# --- hosts -------------------------------------------------------------------


def _host_problem(host: str, allow) -> str | None:
    """A bare host name (as given to Socket or InetAddress)."""
    if _GAP in host:
        return "host is built at run time; cannot verify it is in the allow list"
    return _authority_problem(host, allow)


def _authority_problem(authority: str, allow) -> str | None:
    if _GAP in authority:
        return "URL host is built at run time; cannot verify it is in the allow list"
    if any(c in authority for c in "\\%") or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in authority):
        return f"address {authority!r} has characters URL parsers disagree on"
    if "@" in authority:
        return f"address {authority!r} has user info; the text before '@' can hide the real host"
    if authority.startswith("["):
        end = authority.find("]")
        rest = authority[end + 1 :] if end >= 0 else "x"
        if end < 0 or (rest and not re.fullmatch(r":[0-9]*", rest)):
            return f"malformed address {authority!r}"
        host = authority[1:end]
    else:
        host, _, port = authority.partition(":")
        if ":" in port or (port and not port.isdigit()):
            return f"malformed address {authority!r}"
    host = _normalize_host(host)
    if not host:
        return "URL has no host"
    if host in allow:
        return None
    kind = "IP literal" if _looks_like_ip(host) else "host"
    return f"{kind} {host!r} is not in the allow list"


def _looks_like_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return bool(re.fullmatch(r"(?:0x)?[0-9a-f.x]+", host)) and any(c.isdigit() for c in host)


def _url_problems(shape: str, allow) -> list[str]:
    problems: list[str] = []
    seen_authority_starts: set[int] = set()
    for m in re.finditer("://", shape):
        start = m.end()
        seen_authority_starts.add(start)
        scheme = re.search(r"([A-Za-z][A-Za-z0-9+.\-]*)$", shape[: m.start()])
        if scheme and scheme.group(1).lower() == "file":
            continue  # reported as file-outside-workdir
        problems.extend(_authority_at(shape, start, allow))
    if shape.startswith("//") and 2 not in seen_authority_starts:
        problems.extend(_authority_at(shape, 2, allow))
    if _GAP in shape:
        pieces = shape.split(_GAP)
        for idx, piece in enumerate(pieces):
            if idx < len(pieces) - 1 and _SCHEME_BEFORE_GAP.search(piece):
                problems.append("URL is built at run time; cannot verify its host is in the allow list")
            if idx > 0 and re.match(r":/(?!/)|//|@", piece):
                problems.append("URL is built at run time; cannot verify its host is in the allow list")
    return list(dict.fromkeys(problems))


def _authority_at(shape: str, start: int, allow) -> list[str]:
    rest = shape[start:]
    authority = re.match(r"[^/?#]*", rest).group()
    if authority == "" and (rest == "" or rest.startswith(_GAP)):
        return ["URL host is built at run time; cannot verify it is in the allow list"]
    problem = _authority_problem(authority, allow)
    return [problem] if problem else []


# ---------------------------------------------------------------------------
# semgrep engine
# ---------------------------------------------------------------------------


def _semgrep_files(semgrep: str | None, files: list[str], allow, timeout: float) -> list[Finding]:
    def fail(why: str, only: Iterable[str] | None = None) -> list[Finding]:
        return [Finding(p, 0, "engine-error", f"semgrep failed: {why}", "semgrep") for p in (files if only is None else only)]

    if not files:
        return []
    if not semgrep:
        return fail("semgrep was requested but is not installed")
    cmd = [
        semgrep, "scan", "--config", str(RULES_FILE), "--json", "--metrics=off",
        "--disable-version-check", "--no-git-ignore", "--quiet", *files,
    ]
    env = dict(os.environ, SEMGREP_SEND_METRICS="off", SEMGREP_ENABLE_VERSION_CHECK="0")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return fail(str(e))
    if proc.returncode not in (0, 1):
        return fail(f"exit code {proc.returncode}: {proc.stderr.strip()[:200]}")
    try:
        data = json.loads(proc.stdout)
        results = data["results"]
        errors = data["errors"]
        scanned = data.get("paths", {}).get("scanned", [])
    except (ValueError, KeyError, TypeError, AttributeError):
        return fail("output is not semgrep JSON")

    by_real = {os.path.realpath(p): p for p in files}
    out: list[Finding] = []
    covered = {by_real.get(os.path.realpath(p)) for p in scanned}
    out.extend(fail("file was not scanned", [p for p in files if p not in covered]))

    for err in errors:
        path = by_real.get(os.path.realpath(err.get("path", ""))) if err.get("path") else None
        kind = str(err.get("type", ""))
        message = str(err.get("message", ""))[:200]
        if path is None:
            out.extend(fail(f"{kind}: {message}"))
        elif re.search(r"(?i)pars|syntax|lex", kind):
            out.append(Finding(path, 0, "unparsable", f"file could not be parsed by semgrep: {kind}", "semgrep"))
        else:
            out.extend(fail(f"{kind}: {message}", [path]))

    for r in results:
        try:
            rule = str(r["check_id"]).rsplit(".", 1)[-1]
            path = by_real.get(os.path.realpath(r["path"]))
            line = int(r["start"]["line"])
            message = str(r.get("extra", {}).get("message", "")).strip()
        except (KeyError, TypeError, ValueError):
            out.extend(fail("result is not semgrep JSON"))
            continue
        if path is None or rule not in PATTERN_RULE_IDS:
            out.extend(fail(f"unexpected result {r.get('check_id')!r} for {r.get('path')!r}", [path] if path else None))
            continue
        if rule == "network-host":
            problems = _snippet_network_problems(path, r, allow)
            if not problems:
                continue  # the address is in this run's allow list
            message = f"{RULE_TEXT[rule]} ({problems[0]})"
        out.append(Finding(path, line, rule, message or RULE_TEXT[rule], "semgrep"))
    return out


def _snippet_network_problems(path: str, result: dict, allow) -> list[str]:
    """Re-check a semgrep network-host match against the allow list (fail closed)."""
    try:
        raw = Path(path).read_bytes()
        snippet = raw[int(result["start"]["offset"]) : int(result["end"]["offset"])].decode("utf-8")
        hits = _analyze(snippet, allow)
    except (OSError, KeyError, TypeError, ValueError, _LexError):
        return ["semgrep match could not be re-checked against the allow list"]
    if not snippet.strip():
        return ["semgrep match could not be re-checked against the allow list"]
    return [detail for _, rule, detail in hits if rule == "network-host"]
