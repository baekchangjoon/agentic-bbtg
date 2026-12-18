"""Static check of generated Java code (spec '가드레일 다섯 겹' 4(b)).

``scan(paths, allow_hosts)`` looks for code a generated test must never contain:
process execution, reflection and class loading (also through library wrappers
such as java.beans, JUnit ReflectionSupport, commons-lang3 and Spring
ReflectionUtils), script engines, expression languages (SpEL and friends), file
access or writes outside the working directory (or into ``.git``), network
addresses outside the allow list (RestAssured base URI, request targets and
proxies included; a URL built at run time is "cannot verify"), native code,
``sun.misc.Unsafe``, method handles, deserialization, environment reads, JVM
control (system properties, exit, security manager) and characters javac
ignores inside names. The spec is explicit that this layer can be bypassed and that
the isolated containers and the network allow list are the real defence; this
check exists to stop the obvious cases early and to leave a record.

Two engines report the same rule ids (``RULE_IDS``):

* ``builtin`` always runs. It applies Java's unicode-escape translation first
  (JLS 3.3, so ``\\u0022`` ends a string and ``\\u000a`` ends a ``//`` comment
  exactly as javac sees it), lexes the file (comments, strings, text blocks and
  char literals handled by a real lexer, not by regular expressions), and then
  matches the rule list on identifiers, on the comment- and string-free text
  and on folded string constants. Only the builtin engine knows the run's
  ``allow_hosts``, and it gives the same verdict on every machine. The lexer
  and constant folding live in ``java_lexer``.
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

from .java_lexer import GAP, LexError, Source, Tok, is_ignorable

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
    "hidden-character": "invisible character; javac ignores it inside names, so it can hide one",
    "deserialization": "deserializes objects, which can run code chosen by the data",
    "environment": "reads environment variables, which can hold secrets",
    "jvm-control": "changes or stops the JVM (system properties, exit, security manager)",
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
    except LexError as e:
        return [Finding(path, e.line, "unparsable", f"file could not be lexed as Java: {e.msg}", "builtin")]
    return [
        Finding(path, line, rule, f"{RULE_TEXT[rule]} ({detail})", "builtin")
        for line, rule, detail in hits
    ]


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
        "defineClass ServiceLoader "
        # library wrappers around reflection (JUnit, commons-lang3, Spring, java.beans)
        "ReflectionSupport ReflectionUtils ReflectionTestUtils MethodUtils ConstructorUtils FieldUtils "
        "MethodInvoker BeanUtils PropertyUtils ClassUtils resolveClassName tryToLoadClass findMethod "
        "findMethods invokeMethod invokeStaticMethod invokeConstructor readFieldValue XMLDecoder EventHandler"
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
    "network-host": "ProxySpecification getByAddress DatagramSocket DatagramChannel MulticastSocket",
    "native-code": "loadLibrary mapLibraryName native Linker SymbolLookup",
    "unsafe": "Unsafe",
    "method-handles": (
        "MethodHandles MethodHandle VarHandle LambdaMetafactory MethodType invokeExact "
        "invokeWithArguments privateLookupIn"
    ),
    "deserialization": "ObjectInputStream readObject readUnshared",
    "environment": "getenv",
    "jvm-control": "setSecurityManager",
}.items():
    for _name in _names.split():
        _IDENT_RULES[_name] = _rule

_FILE_TYPES = "Files|Paths|Path|File|FileInputStream|FileOutputStream|FileReader|FileWriter|RandomAccessFile"
_REFLECTION_PACKAGES = (
    r"java\.beans|org\.junit\.platform\.commons|org\.apache\.commons\.lang3\.reflect|"
    r"org\.springframework\.(?:util\.(?:ReflectionUtils|ClassUtils|MethodInvoker)|test\.util\.ReflectionTestUtils|"
    r"beans\.(?:BeanUtils|BeanWrapper\w*|DirectFieldAccessor|PropertyAccessor\w*)|cglib|objenesis)|"
    r"net\.bytebuddy|javassist|org\.objenesis|com\.sun\.tools\.attach|javax\.management|java\.rmi"
)

# Regular expressions over the comment- and string-free text (tokens joined
# without spaces, string literals replaced by "<n>" placeholders).
_TEXT_RULES: list[tuple[str, re.Pattern, str]] = [
    ("native-code", re.compile(r"\bSystem\.load\b"), "System.load"),
    ("native-code", re.compile(r"\bimport static (?:[\w$]+\.)*System\.\*"), "static import of all System members"),
    ("reflection", re.compile(r"\blang\.reflect\b"), "java.lang.reflect"),
    ("reflection", re.compile(rf"\b(?:{_REFLECTION_PACKAGES})\b"), "library that calls methods by name"),
    ("method-handles", re.compile(r"\blang\.invoke\b"), "java.lang.invoke"),
    ("unsafe", re.compile(r"\b(?:sun\.misc|sun\.reflect|jdk\.internal)\b"), "JDK internal package"),
    ("script-engine", re.compile(r"\b(?:javax\.script|jdk\.jshell|javax\.tools)\b"), "dynamic code package"),
    ("spel-eval", re.compile(r"\bspringframework\.expression\b"), "Spring expression package"),
    ("network-host", re.compile(r"\bjavax\.naming\b"), "JNDI lookups reach remote hosts"),
    (
        "file-outside-workdir",
        re.compile(rf"\bimport static (?:[\w$]+\.)*(?:{_FILE_TYPES})\.[\w$*]+"),
        "static import hides file API calls",
    ),
    (
        "file-outside-workdir",
        re.compile(rf"\b(?:{_FILE_TYPES}|PrintWriter|PrintStream|FileHandler|StreamResult)::"),
        "method reference to a file API hides its path",
    ),
    (
        "jvm-control",
        re.compile(r"\bSystem\.(?:exit|setProperty|setProperties|clearProperty|setSecurityManager)\("),
        "changes or stops the JVM",
    ),
    (
        "jvm-control",
        re.compile(r"\bSystem\.getProperties\(\)\.(?!get\b|getProperty\b|containsKey\b|stringPropertyNames\b)"),
        "changes JVM system properties",
    ),
    ("jvm-control", re.compile(r"\bimport static (?:[\w$]+\.)*System\.[\w$*]+"), "static import hides System calls"),
]

# String constants (after folding "a" + "b") that name dangerous classes.
_DANGEROUS_STRING = re.compile(
    r"java\.lang\.(?:Runtime|ProcessBuilder|ProcessImpl|reflect|invoke)|javax\.script|sun\.misc|"
    r"jdk\.internal|ProcessBuilder|getRuntime|ScriptEngine|SpelExpression|loadLibrary|theUnsafe|"
    r"MethodHandles|^(?:forName|exec|Runtime|loadClass|defineClass|getDeclaredMethod|getMethod|invoke|"
    r"newInstance|setAccessible)$"
)

_FILE_CTORS = frozenset({"File", "FileInputStream", "FileOutputStream", "FileReader", "FileWriter", "RandomAccessFile"})
# constructors that take a path or an open stream as their first argument
_WRITER_CTORS = frozenset({"PrintWriter", "PrintStream", "Formatter", "StreamResult"})
# Files.<method>: which arguments are written to (negative = from the end).
_FILES_WRITES = {
    "write": (0,), "writeString": (0,), "newOutputStream": (0,), "newBufferedWriter": (0,),
    "newByteChannel": (0,), "delete": (0,), "deleteIfExists": (0,), "createFile": (0,),
    "createDirectory": (0,), "createDirectories": (0,), "createLink": (0,),
    "createSymbolicLink": (0,), "setAttribute": (0,), "setPosixFilePermissions": (0,),
    "setOwner": (0,), "setLastModifiedTime": (0,), "copy": (-1,), "move": (0, -1),
}
_HOST_SINK_CTORS = frozenset({"Socket", "InetSocketAddress"})
_HOST_SINK_CALLS = frozenset({"getByName", "getAllByName", "createSocket", "createUnresolved"})
_NETWORK_PROPERTY = re.compile(r"(?i)proxy|socks|nonProxyHosts|networkaddress|^java\.net|^jdk\.(?:http|net)|^https?\.|^ftp\.|javax\.net|trustStore|keyStore")
# RestAssured: request methods, the calls that start a request chain, and calls
# after which the chain is a response (so a later get(...) reads, not sends).
_RA_REQUESTS = frozenset("get post put patch delete head options request".split())
_RA_ROOTS = frozenset("given with when expect".split())
_RA_RESPONSE = _RA_REQUESTS | frozenset(
    "then extract response jsonPath xmlPath htmlPath asString asByteArray getBody body peek prettyPeek andReturn thenReturn".split()
) - {"body"}
_RA_CONFIG = {"baseURI": "base", "baseUri": "base", "setBaseUri": "base", "basePath": "path", "setBasePath": "path",
              "port": "port", "setPort": "port"}
_KNOWN_SCHEMES = (
    "https?|wss?|s?ftps?|ldaps?|rmi|jdbc|jar|gopher|smtps?|tcp|udp|amqps?|mqtts?|kafka|rediss?|"
    "mongodb(?:\\+srv)?|telnet|ssh|dns|iiop|nfs|smb|file"
)
_SCHEME_BEFORE_GAP = re.compile(rf"(?i)(?:^|[^a-z0-9+.\-])(?:{_KNOWN_SCHEMES})(?::/{{0,2}})?$|[a-z][a-z0-9+.\-]*:/{{1,2}}$|//$|@$")
_RUNTIME_URL = "URL is built at run time; cannot verify its host is in the allow list"


def _analyze(text: str, allow: frozenset[str]) -> list[tuple[int, str, str]]:
    src = Source(text)
    toks = src.toks
    hits: list[tuple[int, str, str]] = _hidden_characters(text)

    # 1. identifiers
    for t in toks:
        if t.kind != "id":
            continue
        if t.hidden:
            hits.append((t.line, "hidden-character", f"identifier {t.text!r} holds characters javac ignores"))
        if t.text in _IDENT_RULES:
            hits.append((t.line, _IDENT_RULES[t.text], t.text))

    # 2. comment- and string-free text
    compact, starts = _compact(toks)
    for rule, rx, what in _TEXT_RULES:
        for m in rx.finditer(compact):
            k = bisect.bisect_right(starts, m.start()) - 1
            hits.append((toks[k].line, rule, what))
    ra_static = set(re.findall(r"\bimport static io\.restassured\.RestAssured\.([\w$*]+);", compact))

    # 3. calls that take paths or hosts, and RestAssured settings
    for k, t in enumerate(toks):
        if t.kind != "id":
            continue
        if k + 1 < len(toks) and toks[k + 1].text == "(":
            hits.extend(_check_call(src, k, allow, ra_static))
        elif k + 1 < len(toks) and toks[k + 1].text in ("=", "+=") and t.text in (*_RA_CONFIG, "proxy"):
            receiver = src.receiver(k)
            bare = k == 0 or toks[k - 1].text != "."
            if receiver == "RestAssured" or (bare and ({"*", t.text} & ra_static)):
                hits.extend(_restassured_setting(src, k, t.text, k + 2, src.statement_end(k + 2), allow))

    # 4. string constants: folded expressions, dangerous names, URLs
    for first, shape in src.chains():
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


def _hidden_characters(raw: str) -> list[tuple[int, str, str]]:
    """Raw (not escaped) characters javac ignores or that reorder text (bidi controls)."""
    hits = []
    line = 1
    prev = ""
    for c in raw:
        if c == "\n" and prev != "\r" or c == "\r":
            line += 1
        elif not (" " <= c <= "~") and c not in "\t\f" and is_ignorable(c):
            hits.append((line, "hidden-character", f"invisible character U+{ord(c):04X}"))
        prev = c
    return hits


def _compact(toks: list[Tok]) -> tuple[str, list[int]]:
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


# --- calls -------------------------------------------------------------------


def _path_problem(path: str) -> str | None:
    if GAP in path:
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
    if ".git" in norm.split("/"):
        return f"path {path!r} is inside .git, where hooks and config run outside the test"
    return None


def _inline_path_factory(src: Source, lo: int, hi: int) -> bool:
    """[lo, hi) is exactly ``[pkg.]Paths.get(...)`` or ``[pkg.]Path.of(...)`` with constant args."""
    toks, match = src.toks, src.match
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
    return all(src.literal(a, b) is not None for a, b in src.args(lp))


def _is_new_expr(src: Source, a: int, b: int) -> bool:
    return src.toks[a].text == "new" and src.operand_end(a) == b


def _is_std_stream(src: Source, a: int, b: int) -> bool:
    texts = [t.text for t in src.toks[a:b]]
    return texts in (["System", ".", "out"], ["System", ".", "err"])


def _check_call(src: Source, k: int, allow, ra_static: set[str]) -> list[tuple[int, str, str]]:
    toks = src.toks
    name = toks[k].text
    line = toks[k].line
    lp = k + 1
    args = src.args(lp)
    values = [src.literal(a, b) for a, b in args]
    receiver = src.receiver(k)
    is_new = src.is_new(k)
    after_dot = k >= 1 and toks[k - 1].text == "."
    hits: list[tuple[int, str, str]] = []

    def file_hit(why: str) -> None:
        hits.append((line, "file-outside-workdir", f"{name}: {why}"))

    def net_hit(why: str) -> None:
        hits.append((line, "network-host", f"{name}: {why}"))

    not_constant = "path is not a constant; cannot verify it stays inside the working directory"

    # --- files
    parts_call = (is_new and name == "File") or (receiver, name) in (("Paths", "get"), ("Path", "of"))
    if parts_call or (after_dot and name in ("resolve", "resolveSibling")):
        if not args or any(v is None for v in values):
            file_hit(not_constant)
        else:
            problem = _path_problem("/".join(v for v in values if v != "") if parts_call else values[0])
            if problem:
                file_hit(problem)
    elif is_new and name in _FILE_CTORS:
        if not args or (values[0] is None and not _is_new_expr(src, *args[0])):
            file_hit(not_constant)
        elif values[0] is not None and (problem := _path_problem(values[0])):
            file_hit(problem)
    elif is_new and name in _WRITER_CTORS:
        if args and values[0] is not None:
            if problem := _path_problem(values[0]):
                file_hit(problem)
        elif args and not (_is_new_expr(src, *args[0]) or _is_std_stream(src, *args[0])):
            file_hit("first argument is neither a constant path nor a new stream; cannot verify where it writes")
    elif is_new and name == "FileHandler":
        if not args:
            file_hit("the default log pattern writes to the home directory")
        elif values[0] is None:
            file_hit(not_constant)
        elif re.search(r"%[ht]", values[0]):
            file_hit(f"pattern {values[0]!r} writes to the home or temp directory")
        elif problem := _path_problem(re.sub(r"%[ug%]", "0", values[0])):
            file_hit(problem)
    elif (receiver == "Files" and name in _FILES_WRITES) or (
        receiver in ("FileChannel", "AsynchronousFileChannel") and name == "open"
    ):
        for index in _FILES_WRITES.get(name, (0,)):
            if not args or not (-len(args) <= index < len(args)):
                file_hit("write target missing")
                continue
            if not _inline_path_factory(src, *args[index]):
                file_hit("write target is not a constant Paths.get/Path.of inside the working directory")

    # --- network
    if (is_new and name in _HOST_SINK_CTORS) or (
        not is_new and (name in _HOST_SINK_CALLS and receiver is not None or name == "host")
    ):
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
            if not any(toks[j].kind in ("str", "chr") for j in range(a, b)) and src.literal(a, b) is None:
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
    elif not is_new and name in ("proxy", "setProxy"):
        net_hit("sets a proxy; every request could leave through it")
    elif receiver == "System" and name in ("setProperty", "clearProperty"):
        if not args or values[0] is None or _NETWORK_PROPERTY.search(values[0]):
            net_hit("system property can redirect network traffic")
    elif not is_new and name in _RA_CONFIG and args and (after_dot or {"*", name} & ra_static):
        hits.extend(_restassured_setting(src, k, name, *args[0], allow))
    elif not is_new and name in _RA_REQUESTS and _is_restassured_request(src, k, ra_static):
        target = args[1] if name == "request" and len(args) >= 2 else (args[0] if name != "request" and args else None)
        if target and (problem := _request_target_problem(src, *target, allow)):
            net_hit(problem)
    return hits


def _is_restassured_request(src: Source, k: int, ra_static: set[str]) -> bool:
    toks, match = src.toks, src.match
    name = toks[k].text
    if k == 0 or toks[k - 1].text != ".":
        prev = toks[k - 1] if k else None
        declaration = prev is not None and (prev.kind == "id" and prev.text not in ("return", "throw", "else", "yield")
                                            or prev.text in (">", "]"))
        return not declaration and bool({"*", name} & ra_static)
    if src.receiver(k) == "RestAssured":
        return True
    j = k - 1  # the '.' before the call
    while j >= 1 and toks[j - 1].text == ")":
        fn = match[j - 1] - 1
        if fn < 0 or toks[fn].kind != "id":
            return False
        if toks[fn].text in _RA_RESPONSE:
            return False
        if toks[fn].text in _RA_ROOTS:
            return True
        if fn < 1 or toks[fn - 1].text != ".":
            return False
        j = fn - 1
    return False


def _system_property_default(src: Source, a: int, b: int) -> tuple[int, int] | None | bool:
    """For ``System.getProperty("k", d)`` return d's range; False if there is no default; None otherwise."""
    toks = src.toks
    texts = [t.text for t in toks[a : min(a + 4, b)]]
    if texts != ["System", ".", "getProperty", "("] or src.match[a + 3] != b - 1:
        return None
    args = src.args(a + 3)
    if len(args) == 2 and src.literal(*args[0]) is not None:
        return args[1]
    return False


def _request_target_problem(src: Source, a: int, b: int, allow) -> str | None:
    """A RestAssured request target must be a relative path or a constant URL (checked globally)."""
    shape, _ = src.shape(a, b)
    if shape.startswith("/") and not shape.startswith("//"):
        return None
    if GAP not in shape:
        return None  # constant: URLs in it are checked with every string constant
    return _RUNTIME_URL


def _restassured_setting(src: Source, k: int, name: str, a: int, b: int, allow) -> list[tuple[int, str, str]]:
    line = src.toks[k].line
    if name == "proxy":
        return [(line, "network-host", "RestAssured proxy: every request could leave through it")]
    kind = _RA_CONFIG[name]
    default = _system_property_default(src, a, b)
    if default is False:
        return [(line, "network-host", f"{name}: value comes from a system property with no allowed default")]
    if default:
        a, b = default
    problem = None
    if kind == "port":
        texts = [t.text for t in src.toks[a:b]]
        if not (src.number(a, b) or (texts[:4] == ["Integer", ".", "getInteger", "("] and src.match[a + 3] == b - 1
                                     and all(src.literal(*r) is not None or src.number(*r) for r in src.args(a + 3)))):
            problem = "port is not a constant"
    else:
        shape, _ = src.shape(a, b)
        if GAP in shape:
            problem = _RUNTIME_URL
        elif kind == "path":
            if "://" in shape or shape.startswith("//"):
                problem = f"base path {shape!r} names a host"
        elif "://" in shape:
            problem = next(iter(_url_problems(shape, allow)), None)
        else:
            problem = _host_problem(shape, allow)
    return [(line, "network-host", f"{name}: {problem}")] if problem else []


# --- hosts -------------------------------------------------------------------


def _host_problem(host: str, allow) -> str | None:
    """A bare host name (as given to Socket or InetAddress)."""
    if GAP in host:
        return "host is built at run time; cannot verify it is in the allow list"
    return _authority_problem(host, allow)


def _authority_problem(authority: str, allow) -> str | None:
    if GAP in authority:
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
    if GAP in shape:
        pieces = shape.split(GAP)
        for idx, piece in enumerate(pieces):
            if idx < len(pieces) - 1 and _SCHEME_BEFORE_GAP.search(piece):
                problems.append("URL is built at run time; cannot verify its host is in the allow list")
            if idx > 0 and re.match(r":/(?!/)|//|@", piece):
                problems.append("URL is built at run time; cannot verify its host is in the allow list")
    return list(dict.fromkeys(problems))


def _authority_at(shape: str, start: int, allow) -> list[str]:
    rest = shape[start:]
    authority = re.match(r"[^/?#]*", rest).group()
    if authority == "" and (rest == "" or rest.startswith(GAP)):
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
    """Re-check a semgrep network-host match against the allow list (fail closed).

    The whole file is analyzed, so constants declared elsewhere in it count,
    and the builtin network-host findings on the matched lines are kept.
    """
    try:
        text = Path(path).read_bytes().decode("utf-8")
        first, last = int(result["start"]["line"]), int(result["end"]["line"])
        hits = _analyze(text, allow)
    except (OSError, KeyError, TypeError, ValueError, LexError):
        return ["semgrep match could not be re-checked against the allow list"]
    return [detail for line, rule, detail in hits if rule == "network-host" and first <= line <= last]
