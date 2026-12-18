"""Call-site checks for the static check (Task 18): paths, hosts, RestAssured.

``static_check`` owns the rule lists and the scan; this module looks at one
call (or assignment) at a time with the file-level facts in ``Ctx``: which
variables hold a RestAssured request specification, a JsonPath/XmlPath or
``System.getProperties()``, which names are JUnit ``@TempDir`` directories (and
paths resolved from them with constant names), which argument ranges are the
expected values of assertions, and which RestAssured members are statically
imported.

GPath strings (RestAssured ``body``/``path``/``rootPath``, JsonPath and
XmlPath getters, and the ``withArgs`` values formatted into them) are
evaluated by Groovy, so a string such as ``"collect { 'id'.execute() }"`` runs
a process. A GPath must be a literal (or a constant declared as one in the
same file) in the strict grammar of ``gpath.gpath_problem``; one that is not
a literal (a local variable, a parameter, a ``@CsvSource`` value) cannot be
verified and is an ``unverifiable-gpath`` finding.
"""

from __future__ import annotations

import ipaddress
import posixpath
import re
from dataclasses import dataclass, field

from .gpath import SAFE_UNKNOWN_ARG, format_problem, gpath_problem, java_format
from .java_lexer import GAP, Source

# gpath_problem is imported here for callers of this module; the grammar lives in gpath.py.

def normalize_host(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host.rstrip(".")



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
RA_REQUESTS = frozenset("get post put patch delete head options request".split())
_RA_ROOTS = frozenset("given with when expect".split())
_RA_RESPONSE = RA_REQUESTS | frozenset(
    "then extract response jsonPath xmlPath htmlPath asString asByteArray getBody body peek prettyPeek andReturn thenReturn".split()
) - {"body"}
RA_CONFIG = {"baseURI": "base", "baseUri": "base", "setBaseUri": "base", "basePath": "path", "setBasePath": "path",
              "port": "port", "setPort": "port"}
_KNOWN_SCHEMES = (
    "https?|wss?|s?ftps?|ldaps?|rmi|jdbc|jar|gopher|smtps?|tcp|udp|amqps?|mqtts?|kafka|rediss?|"
    "mongodb(?:\\+srv)?|telnet|ssh|dns|iiop|nfs|smb|file"
)
_SCHEME_BEFORE_GAP = re.compile(rf"(?i)(?:^|[^a-z0-9+.\-])(?:{_KNOWN_SCHEMES})(?::/{{0,2}})?$|[a-z][a-z0-9+.\-]*:/{{1,2}}$|//$|@$")
_RUNTIME_URL = "URL is built at run time; cannot verify its host is in the allow list"


# --- calls -------------------------------------------------------------------


def path_problem(path: str) -> str | None:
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


def _new_of(src: Source, a: int, b: int, classes: frozenset[str]) -> bool:
    """[a, b) is exactly ``new [pkg.]X(...)`` with X in ``classes`` and no call after it."""
    toks = src.toks
    if b - a < 4 or toks[a].text != "new" or toks[b - 1].text != ")":
        return False
    lp = src.match[b - 1]
    j = a + 1
    while j < lp and (toks[j].kind == "id" or toks[j].text == "."):
        j += 1
    return j == lp and toks[lp - 1].kind == "id" and toks[lp - 1].text in classes


def _is_std_stream(src: Source, a: int, b: int) -> bool:
    texts = [t.text for t in src.toks[a:b]]
    return texts in (["System", ".", "out"], ["System", ".", "err"])


def _segments(src: Source, a: int, b: int) -> list[tuple[str, int | None]] | None:
    """``a.b(x).c`` -> [("a", None), ("b", lp), ("c", None)]; None if [a, b) is not such a chain."""
    toks = src.toks
    out: list[tuple[str, int | None]] = []
    j = a
    while j < b:
        if toks[j].kind != "id" or toks[j].text == "new":
            return None
        name, lp = toks[j].text, None
        j += 1
        if j < b and toks[j].text == "(":
            lp = j
            j = src.match[j] + 1
        out.append((name, lp))
        if j == b:
            return out
        if toks[j].text != "." or j + 1 >= b:
            return None
        j += 1
    return None


# Groovy calls in any string constant (a GPath can reach its call through a variable).
SUSPICIOUS_GROOVY = re.compile(
    r"execute['\"]?\s*\(|evaluate\s*\(|getClass\s*\(|\bmetaClass\b|\bEval\s*\.|\bRuntime\s*\.|\bProcessBuilder\b|"
    r"\binvokeMethod\s*\(|\.&\s*[A-Za-z_]"
)


@dataclass
class Ctx:
    """File-level facts the call checks need."""

    allow: frozenset[str]
    ra_static: set[str] = field(default_factory=set)
    spec_vars: set[str] = field(default_factory=set)
    gpath_vars: set[str] = field(default_factory=set)
    props_vars: set[str] = field(default_factory=set)
    temp_names: set[str] = field(default_factory=set)
    temp_paths: set[str] = field(default_factory=set)
    assert_args: set[tuple[int, int]] = field(default_factory=set)
    var_types: dict[str, set[str]] = field(default_factory=dict)  # declared types by name
    spec_holders: set[str] = field(default_factory=set)  # e.g. Supplier<RequestSpecification> s
    spec_methods: set[str] = field(default_factory=set)  # methods declared to return a request spec
    gpath_methods: set[str] = field(default_factory=set)  # methods declared to return a JsonPath/XmlPath
    handled_withargs: set[int] = field(default_factory=set)  # '(' of withArgs checked with their template
    declared_methods: set[str] = field(default_factory=set)  # methods declared in this file
    foreign_static: set[str] = field(default_factory=set)  # names (or '*') statically imported from unknown classes


_SPEC_TYPES = frozenset("RequestSpecification RequestSender FilterableRequestSpecification".split())
_GPATH_TYPES = frozenset("JsonPath XmlPath".split())
_GPATH_PRODUCERS = frozenset("jsonPath xmlPath htmlPath".split())
# declared types of a variable whose own get(..) takes a GPath (Response etc.: only as the direct receiver)
_GPATH_GET_TYPES = _GPATH_TYPES | frozenset("ValidatableResponse Response ExtractableResponse".split())
_ASSERT_CALLS = frozenset(
    "assertThat assertEquals assertNotEquals assertSame assertNotSame isEqualTo isNotEqualTo isEqualToIgnoringCase "
    "equalTo equalToIgnoringCase is not containsString startsWith endsWith hasItem hasItems contains "
    "containsInAnyOrder hasEntry hasValue hasKey hasToString isIn oneOf matchesPattern containsEntry "
    "containsExactly containsOnly doesNotContain".split()
)
_DECL_STOP = frozenset("return throw else yield case new".split())
# classes whose static members are known not to be user code named like a matcher
_TRUSTED_STATIC = r"(?:org\.hamcrest|io\.restassured|org\.junit|org\.assertj|java)\."


def build_ctx(src: Source, allow: frozenset[str], ra_static: set[str]) -> Ctx:
    toks = src.toks
    ctx = Ctx(allow, ra_static)
    types: dict[str, set[str]] = {}
    rhs: dict[str, list[tuple[int, int]]] = {}
    for k, t in enumerate(toks):
        if t.kind != "id" or k + 1 >= len(toks):
            continue
        nxt = toks[k + 1].text
        prev = toks[k - 1] if k else None
        if prev is not None and prev.kind == "id" and prev.text not in _DECL_STOP and nxt in (";", ",", ")", "=", ":"):
            types.setdefault(t.text, set()).add(prev.text)
        if prev is not None and prev.text == ">" and nxt in (";", ",", ")", "=", ":") and \
                (owner := _generic_owner(toks, k - 1)) in _GPATH_GET_TYPES:
            types.setdefault(t.text, set()).add(owner)  # ExtractableResponse<Response> r
        if prev is not None and prev.text == ">" and nxt in (";", ",", ")", "=", ":", "("):
            if _type_arguments(toks, k - 1) & _SPEC_TYPES:  # Supplier<RequestSpecification> s = () -> given();
                (ctx.spec_methods if nxt == "(" else ctx.spec_holders).add(t.text)
        if prev is not None and prev.kind == "id" and prev.text in _SPEC_TYPES and nxt == "(":
            ctx.spec_methods.add(t.text)  # RequestSpecification spec() { return given(); }
        if prev is not None and prev.kind == "id" and prev.text in _GPATH_TYPES and nxt == "(":
            ctx.gpath_methods.add(t.text)  # JsonPath json(Response r) { return r.jsonPath(); }
        if nxt == "(" and prev is not None and (
                (prev.kind == "id" and prev.text not in _DECL_STOP) or prev.text in (">", "]")):
            ctx.declared_methods.add(t.text)
        if t.text == "import" and nxt == "static":
            j = k + 2
            parts: list[str] = []
            while j < len(toks) and toks[j].text != ";":
                if toks[j].text != ".":
                    parts.append(toks[j].text)
                j += 1
            owner = ".".join(parts[:-1])
            if parts and not re.match(_TRUSTED_STATIC, owner):
                ctx.foreign_static.add(parts[-1])
        if nxt == "=" and toks[k + 1].kind == "op" and (prev is None or prev.text != "." or (k >= 2 and toks[k - 2].text == "this")):
            rhs.setdefault(t.text, []).append((k + 2, src.statement_end(k + 2)))
        if t.text in _ASSERT_CALLS and nxt == "(":
            ctx.assert_args.update(src.args(k + 1))
        if t.text == "TempDir" and prev is not None and (prev.text == "@" or prev.text == "." ):
            j = k + 1
            if j < len(toks) and toks[j].text == "(":
                j = src.match[j] + 1
            end = min(len(toks) - 1, j + 12)
            while j < end and not (toks[j].kind == "id" and toks[j + 1].text in (";", ",", ")", "=")):
                j += 1
            if toks[j].kind == "id":
                ctx.temp_names.add(toks[j].text)
    ctx.temp_names -= set(rhs)  # a @TempDir name that is assigned is not trusted

    def chain(a: int, b: int):
        segs = _segments(src, a, b)
        if segs and segs[0][0] == "this" and len(segs) > 1:
            segs = segs[1:]
        return segs

    def is_spec(a: int, b: int) -> bool:
        segs = chain(a, b)
        if not segs:
            return False
        names = [n for n, _ in segs]
        start = None
        for idx, (name, lp) in enumerate(segs):
            if lp is not None:
                if name in _RA_ROOTS and all(n[:1].islower() or n == "RestAssured" for n in names[:idx]):
                    start = idx
                break
        if start is None and segs[0][1] is None and segs[0][0] in ctx.spec_vars:
            start = 0
        return start is not None and not any(n in _RA_RESPONSE for n, lp in segs[start + 1 :] if lp is not None)

    def is_gpath(a: int, b: int) -> bool:
        segs = chain(a, b)
        if not segs:
            return False
        names = {n for n, _ in segs}
        return bool(names & (_GPATH_PRODUCERS | _GPATH_TYPES)) and not segs[-1][0].startswith("get") or (
            len(segs) == 1 and segs[0][0] in ctx.gpath_vars
        )

    def is_props(a: int, b: int) -> bool:
        segs = chain(a, b)
        return bool(segs) and [n for n, _ in segs][-2:] == ["System", "getProperties"] and segs[-1][1] is not None

    ctx.var_types = types
    for name, ts in types.items():
        if ts & _SPEC_TYPES:
            ctx.spec_vars.add(name)
        if ts & _GPATH_TYPES:
            ctx.gpath_vars.add(name)
    for _ in range(4):  # variables assigned from other variables
        for name, ranges in rhs.items():
            if any(is_spec(a, b) for a, b in ranges):
                ctx.spec_vars.add(name)
            if any(is_gpath(a, b) for a, b in ranges):
                ctx.gpath_vars.add(name)
            if any(is_props(a, b) for a, b in ranges):
                ctx.props_vars.add(name)
            if all(temp_expr(src, a, b, ctx) for a, b in ranges):
                ctx.temp_paths.add(name)
    return ctx


def _generic_owner(toks, gt: int) -> str | None:
    """The type name before the ``<...>`` that ends at ``toks[gt]`` (a '>')."""
    depth, j = 0, gt
    while j >= 0:
        if toks[j].text == ">":
            depth += 1
        elif toks[j].text == "<":
            depth -= 1
            if depth == 0:
                return toks[j - 1].text if j >= 1 and toks[j - 1].kind == "id" else None
        j -= 1
    return None


def _type_arguments(toks, gt: int) -> set[str]:
    """Names inside the ``<...>`` that ends at ``toks[gt]`` (a '>')."""
    depth, j, names = 0, gt, set()
    while j >= 0:
        t = toks[j]
        if t.text == ">":
            depth += 1
        elif t.text == "<":
            depth -= 1
            if depth == 0:
                return names
        elif t.kind == "id":
            names.add(t.text)
        elif t.text not in (",", ".", "?", "[", "]", "&"):
            return set()
        j -= 1
    return set()


def temp_expr(src: Source, a: int, b: int, ctx: Ctx) -> bool:
    """[a, b) is a @TempDir name, or one resolved with constant relative names."""
    segs = _segments(src, a, b)
    if segs and segs[0][0] == "this" and len(segs) > 1:
        segs = segs[1:]
    if not segs or segs[0][1] is not None or segs[0][0] not in ctx.temp_names | ctx.temp_paths:
        return False
    for name, lp in segs[1:]:
        if name not in ("resolve", "toFile", "toString") or lp is None:
            return False
        args = src.args(lp)
        if name == "resolve":
            value = src.literal(*args[0]) if len(args) == 1 else None
            if value is None or path_problem(value):
                return False
        elif args:
            return False
    return True


_UNVERIFIED_HOST = "host is not a constant; cannot verify it is in the allow list"
_WRITER_SINKS = frozenset(
    "File FileOutputStream FileWriter BufferedOutputStream BufferedWriter OutputStreamWriter ByteArrayOutputStream "
    "StringWriter CharArrayWriter PrintStream PrintWriter".split()
)
_REST_TEMPLATE = frozenset(
    "getForObject getForEntity postForObject postForEntity postForLocation patchForObject headForHeaders "
    "optionsForAllow exchange".split()
)
_GPATH_ARG_CALLS = frozenset(
    "path rootPath root appendRootPath appendRoot setRootPath setRoot detachRootPath detachRoot getList getMap "
    "getString getInt getLong getDouble getFloat getBoolean getObject getJsonObject getNode getNodeChildren "
    "getUUID getShort getByte getChar".split()
)
_BOOTSTRAP = re.compile(r"(?i)bootstrap[._]servers")


def check_call(src: Source, k: int, ctx: Ctx) -> list[tuple[int, str, str]]:
    toks = src.toks
    allow = ctx.allow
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

    def temp_arg(a: int, b: int) -> bool:
        return temp_expr(src, a, b, ctx)

    # --- files
    parts_call = (is_new and name == "File") or (receiver, name) in (("Paths", "get"), ("Path", "of"))
    if parts_call or (after_dot and name in ("resolve", "resolveSibling")):
        if not args or any(v is None for v in values):
            file_hit(not_constant)
        else:
            problem = path_problem("/".join(v for v in values if v != "") if parts_call else values[0])
            if problem:
                file_hit(problem)
    elif is_new and name in _FILE_CTORS:
        if not args or (values[0] is None and not (_new_of(src, *args[0], frozenset({"File"})) or temp_arg(*args[0]))):
            file_hit(not_constant)
        elif values[0] is not None and (problem := path_problem(values[0])):
            file_hit(problem)
    elif is_new and name in _WRITER_CTORS:
        sinks = _WRITER_SINKS | ({"StringBuilder", "StringBuffer"} if name == "Formatter" else set())
        if args and values[0] is not None:
            if problem := path_problem(values[0]):
                file_hit(problem)
        elif args and not (_new_of(src, *args[0], frozenset(sinks)) or _is_std_stream(src, *args[0]) or temp_arg(*args[0])):
            file_hit("first argument is neither a constant path nor a new stream; cannot verify where it writes")
    elif is_new and name == "FileHandler":
        if not args:
            file_hit("the default log pattern writes to the home directory")
        elif values[0] is None:
            file_hit(not_constant)
        elif re.search(r"%[ht]", values[0]):
            file_hit(f"pattern {values[0]!r} writes to the home or temp directory")
        elif problem := path_problem(re.sub(r"%[ug%]", "0", values[0])):
            file_hit(problem)
    elif (receiver == "Files" and name in _FILES_WRITES) or (
        receiver in ("FileChannel", "AsynchronousFileChannel") and name == "open"
    ):
        for index in _FILES_WRITES.get(name, (0,)):
            if not args or not (-len(args) <= index < len(args)):
                file_hit("write target missing")
                continue
            if not (_inline_path_factory(src, *args[index]) or temp_arg(*args[index])):
                file_hit("write target is not a constant Paths.get/Path.of inside the working directory")
    elif after_dot and name in ("setFile", "setFileName", "setFileNamePattern"):
        if not args or (values[0] is None and not temp_arg(*args[0])):
            file_hit(not_constant)
        elif values[0] is not None and (problem := path_problem(values[0])):
            file_hit(problem)

    # --- network
    if (is_new and name in _HOST_SINK_CTORS) or (
        not is_new and (name in _HOST_SINK_CALLS and receiver is not None or name == "host" or after_dot and name == "setHost")
    ):
        if args:
            a, b = args[0]
            if b - a == 1 and toks[a].kind == "num":
                pass  # port only, no host
            elif values[0] is None:
                net_hit(_UNVERIFIED_HOST)
            elif problem := _host_problem(values[0], allow):
                net_hit(problem)
    elif (is_new and name in ("URL", "URI")) or (receiver in ("URI", "URL") and name in ("create", "of")):
        if len(args) == 1:
            a, b = args[0]
            if src.literal(a, b) is None:
                # a constant start (scheme and host, or a relative path) is checked with the string constants
                shape, known = src.shape(a, b)
                if not known or shape.startswith(GAP):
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
    elif not is_new and name in RA_CONFIG and args and (after_dot or {"*", name} & ctx.ra_static):
        hits.extend(restassured_setting(src, k, name, *args[0], allow))
    elif not is_new and name in RA_REQUESTS and _is_restassured_request(src, k, ctx):
        target = args[1] if name == "request" and len(args) >= 2 else (args[0] if name != "request" and args else None)
        if target and (problem := _request_target_problem(src, *target, allow)):
            net_hit(problem)
    elif after_dot and (name == "uri" or (receiver == "HttpRequest" and name == "newBuilder")) and len(args) == 1:
        if values[0] is None and not _uri_expr(src, *args[0]):
            net_hit(_RUNTIME_URL)
    elif (receiver == "DriverManager" and name == "getConnection") or (after_dot and name == "setJdbcUrl"):
        if args and values[0] is None:
            net_hit(_RUNTIME_URL)
    elif after_dot and name in _REST_TEMPLATE and (args if name != "exchange" else len(args) >= 2):
        if problem := _request_target_problem(src, *args[0], allow):
            net_hit(problem)
    elif after_dot and name == "setParam" and args and values[0] is not None and _NETWORK_PROPERTY.search(values[0]):
        net_hit("client parameter can set a proxy")
    elif after_dot and name in ("put", "setProperty") and len(args) == 2 and _bootstrap_key(src, *args[0], values[0]):
        if values[1] is None:
            net_hit(_UNVERIFIED_HOST)
        else:
            for server in values[1].split(","):
                server = server.strip()
                problems = url_problems(server, allow) if "://" in server else [_authority_problem(server, allow)]
                for problem in filter(None, problems):
                    net_hit(problem)

    # --- JVM: Properties from System.getProperties() changed through a variable
    if after_dot and receiver in ctx.props_vars and name not in ("get", "getProperty", "containsKey", "stringPropertyNames"):
        hits.append((line, "jvm-control", f"{receiver}.{name}: changes JVM system properties"))

    # --- GPath strings (Groovy)
    for rule, detail in gpath_site(src, k, ctx):
        hits.append((line, rule, f"{name}: {detail}"))
    return hits


def _bootstrap_key(src: Source, a: int, b: int, value: str | None) -> bool:
    if value is not None:
        return bool(_BOOTSTRAP.search(value))
    return b > a and src.toks[b - 1].text.endswith("BOOTSTRAP_SERVERS_CONFIG")


def _uri_expr(src: Source, a: int, b: int) -> bool:
    """[a, b) is ``URI.create(...)``/``new URI(...)`` (checked where it is built)."""
    if _new_of(src, a, b, frozenset({"URI", "URL"})):
        return True
    segs = _segments(src, a, b)
    return bool(segs) and len(segs) >= 2 and segs[-2][0] == "URI" and segs[-1][0] in ("create", "of") \
        and segs[-1][1] is not None and all(lp is None for _, lp in segs[:-1])


def _gpath_receiver(src: Source, k: int, ctx: Ctx) -> bool:
    """The ``get(`` at ``k`` is called on a JsonPath/XmlPath.

    A chain from ``jsonPath()``/``JsonPath.from(..)``, a variable of type
    JsonPath/XmlPath (or assigned from one), a cast ``((JsonPath) o)``, an
    undotted call of a method declared to return one, or, as the direct
    receiver, a variable of type Response/ValidatableResponse/ExtractableResponse.
    """
    toks, match = src.toks, src.match
    j = k - 1  # the '.'
    direct = True
    while j >= 1:
        prev = toks[j - 1]
        if prev.text == ")":
            lp = match[j - 1]
            fn = lp - 1
            if fn < 0 or toks[fn].kind != "id":
                return _gpath_group(src, lp, j - 1, ctx)
            if toks[fn].text in _GPATH_PRODUCERS or toks[fn].text in _GPATH_TYPES:
                return True
            dotted = fn >= 1 and toks[fn - 1].text == "."
            if toks[fn].text in ctx.gpath_methods and (not dotted or (fn >= 2 and toks[fn - 2].text == "this")):
                return True
            j = fn
        elif prev.kind == "id":
            if prev.text in _GPATH_TYPES or prev.text in ctx.gpath_vars:
                return True
            if direct and not (j >= 2 and toks[j - 2].text == ".") and \
                    ctx.var_types.get(prev.text, set()) & _GPATH_GET_TYPES:
                return True
            j -= 1
        else:
            return False
        direct = False
        if j < 1 or toks[j - 1].text != ".":
            return False
        j -= 1
    return False


def _gpath_group(src: Source, lp: int, rp: int, ctx: Ctx) -> bool:
    """``( .. )`` at [lp, rp] is a cast to JsonPath/XmlPath or a parenthesized JsonPath variable."""
    toks, match = src.toks, src.match
    first = lp + 1
    if first < rp and toks[first].text == "(":
        close = match[first]
        names = [t.text for t in toks[first + 1 : close] if t.kind == "id"]
        return bool(names) and names[-1] in _GPATH_TYPES and all(
            t.kind == "id" or t.text == "." for t in toks[first + 1 : close])
    if rp - first == 1 and toks[first].kind == "id":
        return toks[first].text in ctx.gpath_vars
    return False


# --- GPath sites ----------------------------------------------------------------

_GPATH_ROOT_CALLS = frozenset("rootPath root appendRootPath appendRoot setRootPath setRoot detachRootPath detachRoot".split())
_GPATH_GETTERS = _GPATH_ARG_CALLS - _GPATH_ROOT_CALLS - {"path"}
_WITHARGS = frozenset(("withArgs", "withArguments"))
_NUMERIC_TYPES = frozenset("int long short byte float double Integer Long Short Byte Float Double".split())
# types whose path/getString/... take a GPath; a receiver of another declared type is not RestAssured
_RA_VALUE_TYPES = frozenset(
    "Response ValidatableResponse ExtractableResponse ResponseBody ResponseBodyExtractionOptions ResponseBodyData "
    "ResponseOptions ValidatableResponseOptions ExtractableResponseOptions ResponseSpecification ResponseSpecBuilder "
    "JsonPath XmlPath var Object".split()
)
# calls after which a RestAssured chain is a response or a response expectation (body(k, m) checks it)
_RA_RESPONSE_SIDE = _RA_RESPONSE | frozenset("expect assertThat statusCode rootPath appendRootPath".split())
# Hamcrest matcher factories: body(matcher, matchers...) has no path
_MATCHERS = frozenset(
    "anything allOf anyOf both either describedAs everyItem is isA not nullValue notNullValue sameInstance "
    "theInstance instanceOf any containsString containsStringIgnoringCase startsWith startsWithIgnoringCase endsWith "
    "endsWithIgnoringCase equalTo equalToIgnoringCase equalToIgnoringWhiteSpace equalToCompressingWhiteSpace "
    "emptyString emptyOrNullString blankString blankOrNullString isEmptyString isEmptyOrNullString matchesPattern "
    "matchesRegex stringContainsInOrder hasLength hasToString typeCompatibleWith closeTo comparesEqualTo greaterThan "
    "greaterThanOrEqualTo lessThan lessThanOrEqualTo notANumber array arrayContaining arrayContainingInAnyOrder "
    "arrayWithSize emptyArray hasItemInArray hasItem hasItems contains containsInAnyOrder containsInRelativeOrder "
    "empty emptyIterable emptyCollectionOf hasSize iterableWithSize hasEntry hasKey hasValue aMapWithSize anEmptyMap "
    "isIn oneOf isOneOf hasProperty samePropertyValuesAs hasXPath".split()
)
_UNVERIFIABLE = "GPath is not a literal; Groovy evaluates it and its text cannot be verified"


def gpath_site(src: Source, k: int, ctx: Ctx) -> list[tuple[str, str]]:
    """GPath findings for the call whose name is at ``k`` (rule id, detail)."""
    toks = src.toks
    name = toks[k].text
    lp = k + 1
    args = src.args(lp)
    after_dot = k >= 1 and toks[k - 1].text == "."
    if name in _WITHARGS:
        if src.is_new(k) or lp in ctx.handled_withargs:
            return []
        values, out = _format_values(src, args)
        for value in values or ():
            if not SAFE_UNKNOWN_ARG.fullmatch(value):
                out.append(("script-engine", f"withArgs value {value!r} is formatted into a GPath that is not in "
                                             "this call; only letters, digits, '_', '.' and '-' are allowed there"))
        return out
    if not after_dot or not args:
        return []
    if name in ("body", "expectBody"):
        if len(args) < 2 or (name == "body" and _body_is_request(src, k, ctx)):
            return []
        return _body_paths(src, k, args, ctx)
    if name == "path" or name in _GPATH_ROOT_CALLS:
        return _path_arg(src, k, args[0], args[1:], ctx)
    if name in _GPATH_GETTERS or (name == "get" and _gpath_receiver(src, k, ctx)):
        return _path_arg(src, k, args[0], [], ctx)
    return []


def gpath_assignment(src: Source, k: int, ctx: Ctx) -> list[tuple[int, str, str]]:
    """``RestAssured.rootPath = ...``: the value is a GPath prefix for every later path."""
    end = src.statement_end(k + 2)
    if end <= k + 2:
        return []
    return [(src.toks[k].line, rule, f"rootPath: {detail}") for rule, detail in _path_arg(src, k, (k + 2, end), [], ctx)]


def _withargs_lp(src: Source, a: int, b: int) -> int | None:
    """'(' of [a, b) when it is exactly ``[RestAssured.]withArgs(...)``."""
    toks = src.toks
    if b - a < 3 or toks[b - 1].text != ")":
        return None
    lp = src.match[b - 1]
    if toks[lp - 1].text not in _WITHARGS:
        return None
    j = lp - 1
    while j > a and toks[j - 1].text == "." and j - 2 >= a and toks[j - 2].kind == "id":
        j -= 2
    return lp if j == a else None


def _is_matcher(src: Source, a: int, b: int, ctx: Ctx) -> bool:
    """[a, b) is ``[Matchers.]equalTo(...)``-style: a Hamcrest matcher factory call."""
    toks = src.toks
    if b - a < 3 or toks[b - 1].text != ")":
        return False
    lp = src.match[b - 1]
    name = toks[lp - 1].text
    if name not in _MATCHERS:
        return False
    j = lp - 1
    while j > a and toks[j - 1].text == "." and j - 2 >= a and toks[j - 2].kind == "id":
        j -= 2
    if j != a:
        return False
    if j == lp - 1:  # unqualified: not if the file declares or imports something else by that name
        return name not in ctx.declared_methods and not ({name, "*"} & ctx.foreign_static)
    return toks[lp - 3].text in ("Matchers", "CoreMatchers", "RestAssuredMatchers") and (
        lp - 3 == a or toks[a].text == "org")


def _format_values(src: Source, ranges: list[tuple[int, int]]) -> tuple[list[str] | None, list[tuple[str, str]]]:
    """Literal values of format arguments; None (and a finding) when one is not a literal."""
    toks = src.toks
    values: list[str] = []
    for a, b in ranges:
        if (v := src.literal(a, b)) is not None:
            values.append(v)
        elif b - a == 1 and toks[a].text in ("true", "false", "null"):
            values.append(toks[a].text)
        elif b - a == 1 and toks[a].kind == "num" and (n := _java_integer_text(toks[a].text)) is not None:
            values.append(n)
        elif b - a == 2 and toks[a].text == "-" and toks[a + 1].kind == "num" and \
                (n := _java_integer_text(toks[a + 1].text)) is not None:
            values.append(str(-int(n)))
        elif src.number(a, b) and (n := _java_integer_text(src.consts.get(toks[a].text, (toks[a].text,))[0])) \
                is not None:
            values.append(n)
        else:
            return None, [("unverifiable-gpath", "withArgs/path argument is not a string, char, boolean or "
                                                 "integer literal; it is formatted into a GPath that Groovy "
                                                 "evaluates")]
    return values, []


_INT_LITERAL = re.compile(r"(?i)(0x[0-9a-f_]+|0b[01_]+|[0-9][0-9_]*)l?")


def _java_integer_text(raw: str) -> str | None:
    """What ``%s`` prints for the Java integer literal ``raw``; None for anything else (floating point)."""
    m = _INT_LITERAL.fullmatch(raw)
    if not m:
        return None
    body = m.group(1).replace("_", "").lower()
    if body.startswith("0x"):
        return str(int(body[2:], 16))
    if body.startswith("0b"):
        return str(int(body[2:], 2))
    if len(body) > 1 and body.startswith("0"):
        return str(int(body, 8)) if re.fullmatch(r"[0-7]+", body) else None
    return str(int(body))


def _gpath_text(src: Source, a: int, b: int, ctx: Ctx) -> tuple[str, bool, bool] | None:
    """(text, unknown, built): the GPath at [a, b) with run-time parts as ``x``.

    ``unknown``: a part is not a literal (nor a number); ``built``: it is not a
    plain concatenation of literals and names (a method call builds it).
    None when [a, b) is a number, not a path string.
    """
    toks = src.toks
    if (v := src.literal(a, b)) is not None:
        return v, False, False
    if src.number(a, b) or (b - a == 1 and toks[a].kind == "num") or (
            b - a == 1 and toks[a].kind == "id" and _numeric_name(toks[a].text, ctx)):
        return None
    operands: list[tuple[int, int]] = []
    start = j = a
    while j < b:
        t = toks[j]
        if t.kind == "op" and t.text in "([{":
            j = src.match[j] + 1
            continue
        if t.kind == "op" and t.text == "+":
            operands.append((start, j))
            start = j + 1
        j += 1
    operands.append((start, b))
    parts: list[str] = []
    unknown = built = False
    for x, y in operands:
        if (v := src.literal(x, y)) is not None:
            parts.append(v)
        elif src.number(x, y) or (y - x == 1 and toks[x].kind == "num") or (
                y - x == 1 and toks[x].kind == "id" and _numeric_name(toks[x].text, ctx)):
            parts.append("0")
        else:
            unknown = True
            shape, known = src.shape(x, y)
            parts.append(shape.replace(GAP, "x") if known else "x")
            if not known and not all(t.kind == "id" or t.text == "." for t in toks[x:y]):
                built = True
    return "".join(parts), unknown, built


def _numeric_name(name: str, ctx: Ctx) -> bool:
    types = ctx.var_types.get(name)
    return bool(types) and types <= _NUMERIC_TYPES


def _path_arg(src: Source, k: int, arg: tuple[int, int], extra: list[tuple[int, int]], ctx: Ctx) -> list[tuple[str, str]]:
    """Check one GPath argument; ``extra`` are its format arguments (values or one withArgs)."""
    out: list[tuple[str, str]] = []
    got = _gpath_text(src, *arg, ctx)
    if got is None:
        return out
    text, unknown, built = got
    values: list[str] | None = None
    if extra:
        if len(extra) == 1 and (wl := _withargs_lp(src, *extra[0])) is not None:
            ctx.handled_withargs.add(wl)
            extra = src.args(wl)
        values, out = _format_values(src, extra)
    if unknown and _maybe_restassured(src, k, ctx):
        out.append(("unverifiable-gpath", _UNVERIFIABLE))
    if built:
        out.append(("script-engine", "GPath expression is built by a method call at run time; cannot verify it"))
    if "%" in text and (problem := format_problem(text)):
        out.append(("unverifiable-gpath", problem))
        return out
    formatted = java_format(text, values) if (extra and values is not None) or "%" in text else text
    if extra and values is not None and formatted is None:
        out.append(("script-engine", f"GPath {text!r} cannot be formatted with its arguments"))
    elif formatted is not None and (problem := gpath_problem(formatted)):
        out.append(("script-engine", problem))
    elif formatted is None and (problem := gpath_problem(text)):
        out.append(("script-engine", problem))
    return out


def _body_paths(src: Source, k: int, args: list[tuple[int, int]], ctx: Ctx) -> list[tuple[str, str]]:
    """``body(path, [withArgs(..),] matcher, path, [withArgs(..),] matcher, ...)``: every path."""
    if _is_matcher(src, *args[0], ctx):
        return []  # body(matcher, matchers...)
    out: list[tuple[str, str]] = []
    i = 0
    if (wl := _withargs_lp(src, *args[0])) is not None:
        # body(withArgs(..), matcher, ...): the template is the root path, set elsewhere
        ctx.handled_withargs.discard(wl)
        out.extend(gpath_site(src, wl - 1, ctx))
        ctx.handled_withargs.add(wl)
        i = 2
    while i < len(args):
        key = args[i]
        i += 1
        fmt: list[tuple[int, int]] = []
        if i < len(args) and _withargs_lp(src, *args[i]) is not None:
            fmt = [args[i]]
            i += 1
        out.extend(_path_arg(src, k, key, fmt, ctx))
        i += 1  # the matcher
    return out


def _chain_root(src: Source, k: int) -> tuple[str, int] | None:
    """Walk ``a.b(..).c(..).<k>`` back to its start: ("var", idx), ("call", idx), ("new", idx) or None."""
    toks, match = src.toks, src.match
    j = k - 1  # the '.'
    while j >= 1:
        prev = toks[j - 1]
        if prev.text == ")":
            fn = match[j - 1] - 1
            if fn < 0 or toks[fn].kind != "id":
                return None
            if fn >= 1 and toks[fn - 1].text == ".":
                j = fn - 1
                continue
            return ("new" if src.is_new(fn) else "call"), fn
        if prev.kind == "id":
            if j >= 2 and toks[j - 2].text == ".":
                return None  # a field of something, or a qualified class name
            return "var", j - 1
        return None
    return None


def _maybe_restassured(src: Source, k: int, ctx: Ctx) -> bool:
    """The call at ``k`` may be on a RestAssured/JsonPath/XmlPath value (unknown counts as yes)."""
    root = _chain_root(src, k)
    if root is None:
        return True
    kind, idx = root
    name = src.toks[idx].text
    if kind == "new":
        return name in ("JsonPath", "XmlPath", "ResponseSpecBuilder")
    if kind == "var":
        types = ctx.var_types.get(name)
        if not types or name in ctx.spec_vars or name in ctx.gpath_vars:
            return True
        return bool(types & _RA_VALUE_TYPES)
    return True


def _body_is_request(src: Source, k: int, ctx: Ctx) -> bool:
    """``body(..)`` at ``k`` sets a request body (``given().body(obj, mapper)``), not an expectation."""
    toks, match = src.toks, src.match
    j = k - 1
    while j >= 1:
        prev = toks[j - 1]
        if prev.text == ")":
            fn = match[j - 1] - 1
            if fn < 0 or toks[fn].kind != "id":
                return False
            fname = toks[fn].text
            if fname in _RA_RESPONSE_SIDE:
                return False
            dotted = fn >= 1 and toks[fn - 1].text == "."
            if fname in ("given", "with", "when", "request") and (not dotted or src.receiver(fn) == "RestAssured"):
                return True
            if fname in ctx.spec_methods and not dotted:
                return True
            if not dotted:
                return False
            j = fn - 1
        elif prev.kind == "id":
            return prev.text in ctx.spec_vars and not (j >= 2 and toks[j - 2].text == ".")
        else:
            return False
    return False


def _is_restassured_request(src: Source, k: int, ctx: Ctx) -> bool:
    toks, match = src.toks, src.match
    name = toks[k].text
    if k == 0 or toks[k - 1].text != ".":
        prev = toks[k - 1] if k else None
        declaration = prev is not None and (prev.kind == "id" and prev.text not in ("return", "throw", "else", "yield")
                                            or prev.text in (">", "]"))
        return not declaration and bool({"*", name} & ctx.ra_static)
    if src.receiver(k) in ("RestAssured", *ctx.spec_vars):
        return True
    j = k - 1  # the '.' before the call
    while j >= 1 and toks[j - 1].text == ")":
        fn = match[j - 1] - 1
        if fn < 0 or toks[fn].kind != "id":
            # a cast or parenthesized expression: trust nothing that names RestAssured inside it
            inner = {t.text for t in toks[match[j - 1] : j]}
            return bool(inner & (_SPEC_TYPES | _RA_ROOTS | ctx.spec_vars | {"RestAssured"}))
        dotted = fn >= 1 and toks[fn - 1].text == "."
        if dotted and fn >= 2 and toks[fn - 2].kind == "id" and toks[fn - 2].text in ctx.spec_holders:
            return True  # supplier.get(), list.get(0), holder.orElseThrow() ... of a request spec
        if toks[fn].text in ctx.spec_methods and (not dotted or (fn >= 2 and toks[fn - 2].text == "this")):
            return True
        if toks[fn].text in _RA_RESPONSE:
            return False
        if toks[fn].text in _RA_ROOTS:
            return True
        if not dotted:
            return False
        j = fn - 1
        if j >= 1 and toks[j - 1].kind == "id" and toks[j - 1].text in ctx.spec_vars:
            return True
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
    """A request target must be a relative path or a constant URL (checked globally)."""
    shape, _ = src.shape(a, b)
    if shape.startswith("/") and not shape.startswith("//"):
        return None
    if GAP not in shape:
        if "{" in shape and "://" not in shape:
            return f"target {shape!r} is a template; path parameters could supply the host"
        return None  # constant: URLs in it are checked with every string constant
    return _RUNTIME_URL


def _parsed_port(src: Source, a: int, b: int) -> bool:
    """``Integer.parseInt/valueOf(x)`` where x is a constant or a configuration lookup by constant name."""
    toks = src.toks
    texts = [t.text for t in toks[a : min(a + 4, b)]]
    if texts[:2] != ["Integer", "."] or texts[2:3] not in (["parseInt"], ["valueOf"]) or texts[3:4] != ["("] \
            or src.match[a + 3] != b - 1:
        return False
    args = src.args(a + 3)
    if not args:
        return False
    x, y = args[0]
    if src.literal(x, y) is not None or src.number(x, y):
        return True
    look = [t.text for t in toks[x : min(x + 4, y)]]
    if look[:2] != ["System", "."] or look[2:3] not in (["getProperty"], ["getenv"]) or src.match[x + 3] != y - 1:
        return False
    return all(src.literal(*r) is not None for r in src.args(x + 3))


def restassured_setting(src: Source, k: int, name: str, a: int, b: int, allow) -> list[tuple[int, str, str]]:
    line = src.toks[k].line
    if name == "proxy":
        return [(line, "network-host", "RestAssured proxy: every request could leave through it")]
    kind = RA_CONFIG[name]
    default = _system_property_default(src, a, b)
    if default is False:
        return [(line, "network-host", f"{name}: value comes from a system property with no allowed default")]
    if default:
        a, b = default
    problem = None
    if kind == "port":
        texts = [t.text for t in src.toks[a:b]]
        if not (src.number(a, b) or _parsed_port(src, a, b) or (
                texts[:4] == ["Integer", ".", "getInteger", "("] and src.match[a + 3] == b - 1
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
            problem = next(iter(url_problems(shape, allow)), None)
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
    host = normalize_host(host)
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


def url_problems(shape: str, allow) -> list[str]:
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

