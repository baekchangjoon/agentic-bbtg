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
  and constant folding live in ``java_lexer`` (explicit type arguments such as
  ``System.<Object>exit`` are dropped there, and text blocks are stripped
  before their escapes are read, as javac does); the per-call checks
  (paths, hosts, RestAssured specs held in variables or returned by
  helpers, GPath strings, which Groovy evaluates) live in ``java_calls``. A
  GPath must be a literal or a constant of the file and parse in the strict
  grammar of ``gpath`` (after ``withArgs``/``path`` arguments are formatted
  into it, which is modelled only for plain ``%s`` and ``%%``); a GPath that
  is not a literal, or a template with any other format specifier, is
  ``unverifiable-gpath``. A URL that is only the expected
  value of an assertion, a write under a JUnit ``@TempDir`` and a RestAssured
  port parsed from configuration are not findings.
* ``semgrep`` runs as well when the binary is found (``engine="auto"``), with
  ``rules/java-dangerous.yml``. Its ``network-host`` matches are re-checked
  against ``allow_hosts`` by the builtin code.

Everything fails closed: a file that cannot be read, decoded or lexed, a path
that is missing, not Java or a symbolic link, and any semgrep failure is a
finding (``unparsable`` or ``engine-error``). Every finding names its engine.
"""

from __future__ import annotations

import bisect
import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

from .java_calls import (
    RA_CONFIG,
    RA_REQUESTS,
    SUSPICIOUS_GROOVY,
    build_ctx,
    check_call,
    gpath_assignment,
    normalize_host,
    restassured_setting,
    url_problems,
)
from .java_lexer import LexError, Source, Tok, is_ignorable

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
    "unverifiable-gpath": "GPath (evaluated by Groovy) is not a literal, so what it runs cannot be checked",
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


def _normalize_allow(allow_hosts) -> frozenset[str]:
    if isinstance(allow_hosts, str):
        allow_hosts = [allow_hosts]
    return frozenset(normalize_host(h) for h in allow_hosts if normalize_host(h))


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
        "findMethods invokeMethod invokeStaticMethod invokeConstructor readFieldValue XMLDecoder EventHandler "
        # Spring calls a method named in a string; logging config can name classes to load
        "MethodInvokingFactoryBean MethodInvokingBean setStaticMethod setTargetMethod readConfiguration "
        "updateConfiguration"
    ),
    "script-engine": (
        "ScriptEngineManager ScriptEngine ScriptEngineFactory GroovyShell GroovyClassLoader "
        "JavaCompiler ToolProvider JShell NashornScriptEngineFactory getEngineByName "
        "getEngineByExtension getEngineByMimeType "
        # Groovy (on every RestAssured classpath) runs strings as code
        "Eval ProcessGroovyMethods DefaultGroovyMethods GroovyScriptEngine SimpleTemplateEngine "
        "GStringTemplateEngine StreamingTemplateEngine XmlTemplateEngine MarkupTemplateEngine"
    ),
    "spel-eval": (
        "SpelExpressionParser ExpressionParser StandardEvaluationContext SimpleEvaluationContext "
        "parseExpression TemplateParserContext Ognl OgnlContext MVEL ELProcessor ExpressionFactory"
    ),
    "file-outside-workdir": (
        "getParent getParentFile getRoot listRoots FileSystems getFileSystem createTempFile "
        "createTempDirectory FileSystemResource PathResource FileUrlResource userRoot systemRoot "
        "userNodeForPackage systemNodeForPackage"
    ),
    "network-host": (
        "ProxySpecification getByAddress DatagramSocket DatagramChannel MulticastSocket HttpHost HttpClients "
        "HttpClientBuilder"
    ),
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

_GROOVY_PACKAGES = r"(?<![\w$.])groovy\.|\borg\.(?:codehaus|apache)\.groovy\b"
_CLIENT_PACKAGES = (
    r"\borg\.apache\.http\.(?!client\.params\b|params\b)(?:client|impl|conn|HttpHost)\b|\borg\.apache\.hc\.|"
    r"\borg\.apache\.kafka\.clients\b|\bcom\.rabbitmq\.client\b|\borg\.springframework\.amqp\.rabbit\.connection\b|"
    r"\borg\.springframework\.kafka\.core\b|\borg\.apache\.activemq\b|\bcom\.ibm\.(?:mq|msg\.client)\b"
)
_RA_METHODS = "|".join(sorted(RA_REQUESTS | {"proxy", "baseUri", "basePath", "port"}))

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
    ("script-engine", re.compile(_GROOVY_PACKAGES), "Groovy runs strings as code"),
    ("network-host", re.compile(_CLIENT_PACKAGES), "HTTP or messaging client; its host cannot be checked here"),
    (
        "network-host",
        re.compile(rf"\b(?:RestAssured|RequestSpecification|RequestSender|FilterableRequestSpecification)::"
                   rf"(?:{_RA_METHODS})\b|\b(?:given|with|when)\(\)::"),
        "method reference to a RestAssured request hides its target",
    ),
    (
        "file-outside-workdir",
        re.compile(r"\b(?:java\.util\.prefs|org\.springframework\.core\.io\.(?:FileSystemResource|PathResource|FileUrlResource))\b"),
        "writes outside the working directory (preferences, Spring file resources)",
    ),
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
    ("jvm-control", re.compile(r"\bSystem\.getProperties\("), "System.getProperties() can change JVM system properties"),
    (
        "jvm-control",
        re.compile(r"\bSystem::(?:exit|setProperty|setProperties|clearProperty|setSecurityManager|getProperties)\b"),
        "method reference changes or stops the JVM",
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
    ctx = build_ctx(src, allow, ra_static)

    # 3. calls that take paths or hosts, and RestAssured settings
    for k, t in enumerate(toks):
        if t.kind != "id" or k + 1 >= len(toks):
            continue
        nxt = toks[k + 1].text
        if nxt == "(":
            hits.extend(check_call(src, k, ctx))
        elif nxt in ("=", "+=") and t.text in (*RA_CONFIG, "proxy"):
            receiver = src.receiver(k)
            bare = k == 0 or toks[k - 1].text != "."
            if receiver == "RestAssured" or (bare and ({"*", t.text} & ra_static)):
                hits.extend(restassured_setting(src, k, t.text, k + 2, src.statement_end(k + 2), allow))
        elif nxt == "=" and t.text == "rootPath" and (
                src.receiver(k) == "RestAssured" or ((k == 0 or toks[k - 1].text != ".") and {"*", "rootPath"} & ra_static)):
            hits.extend(gpath_assignment(src, k, ctx))
        elif nxt == "::" and t.text in ctx.spec_vars and k + 2 < len(toks) and toks[k + 2].text in RA_REQUESTS:
            hits.append((t.line, "network-host", f"{t.text}::{toks[k + 2].text}: method reference hides the request target"))
    hits.extend(_parameterized_file_params(src))

    # 4. string constants: folded expressions, dangerous names, URLs
    for first, end, shape in src.chains():
        line = toks[first].line
        if _DANGEROUS_STRING.search(shape):
            hits.append((line, "reflection", "string names a dangerous class or member"))
        if SUSPICIOUS_GROOVY.search(shape):
            hits.append((line, "script-engine", "string holds a Groovy call (GPath strings are evaluated)"))
        if re.search(r"(?i)(?<![a-z0-9+.\-])file:(?=/|\x00|$)", shape):
            hits.append((line, "file-outside-workdir", "file: URL"))
        if (first, end) in ctx.assert_args or (toks[first].text == "(" and (first + 1, end - 1) in ctx.assert_args):
            continue  # the expected value of an assertion is compared, not connected to
        for problem in url_problems(shape, allow):
            hits.append((line, "network-host", problem))

    # one hit per (line, rule); its detail lists everything found there
    merged: dict[tuple[int, str], list[str]] = {}
    for line, rule, detail in hits:
        merged.setdefault((line, rule), []).append(detail)
    return [(line, rule, "; ".join(sorted(set(d)))) for (line, rule), d in sorted(merged.items())]


# File-like types JUnit builds from a parameter's string source (implicit conversion).
_FILE_PARAM_TYPES = frozenset(
    "File Path FileInputStream FileOutputStream FileReader FileWriter RandomAccessFile PrintWriter PrintStream "
    "Formatter FileHandler FileSystemResource".split()
)


def _parameterized_file_params(src: Source) -> list[tuple[int, str, str]]:
    """``@ParameterizedTest`` parameters of a file type: JUnit converts a source string into one."""
    toks, hits = src.toks, []
    for k, t in enumerate(toks):
        if t.text != "ParameterizedTest" or k == 0 or toks[k - 1].text not in ("@", "."):
            continue
        j = k + 1
        while j < len(toks):  # the declaration's parameter list: the first '(' not after an annotation name
            if toks[j].text == "(":
                if toks[j - 1].kind == "id" and toks[j - 2].text not in ("@", "."):
                    break
                j = src.match[j]
            elif toks[j].text in ("{", ";"):
                j = len(toks)
                break
            j += 1
        if j >= len(toks):
            continue
        for a, b in src.args(j):
            names = [x.text for x in toks[a:b]]
            if "TempDir" not in names and set(names) & _FILE_PARAM_TYPES:
                hits.append((toks[a].line, "file-outside-workdir",
                             "parameterized test converts a source string into a file object"))
    return hits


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
