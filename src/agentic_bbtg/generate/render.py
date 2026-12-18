"""Template loading, slot rendering and writing of generated tests (plan Task 21).

Spec '템플릿 계약' and stage 4 of the flow: a template fixes the skeleton of a
test kind and the LLM fills only the slots; writing files, building and git are
the orchestrator's. This module is the only place generated test files come
from.

Templates live in ``templates/<kind>/``: a ``template.yaml`` (checked against
the ``template`` schema) and Mustache skeletons rendered with ``chevron``.

**Slots are values only.** :func:`render` refuses the whole request before it
renders anything when a slot is unknown, missing, of the wrong type, too long,
outside its enum or bounds, or fails its ``format`` (``identifier``,
``gpath`` in the static check's strict grammar, ``header-name``,
``header-value`` (no CR/LF: no request smuggling), ``url-path``). Text may hold any character but NUL, unpaired surrogates and
control characters other than tab, LF and CR. Every value is then escaped for
the file it lands in, never with Mustache's HTML escaping:

* Java: a complete string literal (quotes included), with ``"`` and ``\\``
  escaped, tab/LF/CR as ``\\t \\n \\r`` and every non-ASCII character as a
  ``\\uXXXX`` escape. The literal never contains a raw quote, backslash or
  line break, and no ``\\u`` escape that javac would translate into one (an
  input backslash is always doubled, so the JLS 3.3 even-backslash rule keeps
  ``\\u0022`` text). Integers and booleans are plain literals after their
  bounds were checked.
* SQL: a single-quoted literal with ``'`` doubled. Values bound for SQL must
  hold no backslash (MySQL reads ``\\'`` as a quote) and no control character
  (one statement per line); such a slot is refused. Table and column names are
  ``identifier`` slots, the only values written bare.
* JSON: ``json.dumps`` with ASCII output.

Names the code supplies (package, class and case names, URLs from the target,
file paths, matcher expressions) are checked identifiers or built from escaped
literals. Skeletons are checked when the template is loaded: only variable,
section, inverted-section and comment tags (no ``{{{ }}}``/``{{& }}``,
partials or delimiter changes), every name declared (as a slot or a code
name), no dotted names, an optional slot only inside its own section, and
arrays and objects only as sections. When rendering, every variable becomes an
unescaped tag over the pre-escaped value, so what a slot holds is never read
as template text either.

**The template contract is always there.** The rest skeleton always has
setup/teardown SQL, the RUN_ID isolation key (fixture keys and the
``X-BBTG-Run-Id`` header), per-test coverage through the pjacoco 2.0.0 testkit
(``@ExtendWith(PjacocoExtension.class)`` names each test ``<FQCN>#<method>``
and ``PjacocoRestAssured.baggageFilter()`` on the class's own request spec
sends it as OpenTelemetry baggage ``test.id``; WireMock stubs match on that
baggage), ``@Tag("bbtg-generated")`` and a source manifest
``.agentic-bbtg/manifest/<module>/<package>.<Class>.json`` (template, version,
digest, commit, the test id of every case, the test dependencies and the
source of every assertion: spec E6). No global RestAssured setting is
assigned: requests start from per-class ``RequestSpecBuilder`` specs with an
explicit base URI, port and base path. The skeleton is Java 8 source.

**Generator marker.** Every rendered file names its origin
(``<kind>:<module>:<FQCN>``) and, for stubs, its case id: the first line of a
Java or SQL file (``// agentic-bbtg-generated origin=... run=<run id>``), the
``agentic-bbtg-generated`` entry of the manifest and of a stub's WireMock
``metadata`` (``run`` key). The run id names the run that generated the file
(``RestTarget.run_id``; left out when empty); the bodies keep the
``__RUN_ID__`` placeholder, filled in when the test runs. :func:`generated_marker`
reads the marker back (with or without the run).

**Case ids** are renumbered by :func:`renumber_case_ids` (0단계 16-2: bbtg's
plan gives HTTP-style names such as ``errorPath_code500`` more than once).

**Writing.** :func:`write_generated` writes only files that :func:`render`
produced (anything an agent container left behind is never read, and a
``GeneratedFile`` built elsewhere is refused), only into the output places the
template declares (:func:`output_places`), only inside the work directory,
never through a symbolic link (every directory is opened relative to its
parent with ``O_NOFOLLOW``), and never over an existing file unless the place
is ``replaceable`` *and* the file carries the generator marker of the same
origin and case (regenerate; a hand-written file is never replaced). Stale
generated stubs of the same test are removed, again only when they carry its
marker. The write is all or nothing: files are staged as temporary files in
their own directories, existing ones are moved aside as backups, and any
failure puts every backup back and removes what this call made.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import secrets
import stat
import string
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import chevron
import yaml
from chevron.tokenizer import ChevronError, tokenize

from agentic_bbtg import schemas
from agentic_bbtg.guardrails.gpath import gpath_problem

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
RUN_ID_PLACEHOLDER = "__RUN_ID__"
RUN_ID_HEADER = "X-BBTG-Run-Id"
MARKER = "agentic-bbtg-generated"
# pjacoco 2.0.0 testkit (spec row pjacoco; beltian/parallel-per-test-coverage tag v2.0.0):
# io.pjacoco.testkit.junit5.PjacocoExtension, io.pjacoco.testkit.restassured.PjacocoRestAssured.
REST_TEST_DEPENDENCIES = (
    "io.github.beltian.pjacoco:pjacoco-testkit-junit5:2.0.0",
    "io.github.beltian.pjacoco:pjacoco-testkit-restassured:2.0.0",
)
MAX_MARKER_READ = 4 * 1024 * 1024
MAX_JSON_DEPTH = 20
INT32 = (-(2**31), 2**31 - 1)

_KIND = re.compile(r"[a-z][a-z0-9-]*")
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_HEX_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_MARKER_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")  # records.check_run_id
_HOST = r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?"
_HTTP_URL = re.compile(rf"https?://{_HOST}")
_JDBC_URL = re.compile(rf"jdbc:[a-z][a-z0-9]*://{_HOST}/[A-Za-z0-9_][A-Za-z0-9_.-]*")
_SEGMENT = r"(?:[A-Za-z0-9_~-][A-Za-z0-9._~-]*|\{[A-Za-z_][A-Za-z0-9_]*\})"
_ENDPOINT = re.compile(rf"/|(?:/{_SEGMENT})+")
_BASE_PATH = re.compile(r"(?:/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)*")
_MODULE_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_WRITE_PART = re.compile(r"[A-Za-z0-9._-]+")
_PLACEHOLDERS = frozenset({"module", "package_dir", "package", "test_class", "case_id", "index"})
_EACH_PLACEHOLDERS = frozenset({"case_id", "index"})
_HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")

JAVA_KEYWORDS = frozenset(
    "abstract assert boolean break byte case catch char class const continue default do double "
    "else enum extends final finally float for goto if implements import instanceof int interface "
    "long native new package private protected public return short static strictfp super switch "
    "synchronized this throw throws transient try void volatile while true false null _ var yield "
    "record sealed permits exports module open opens provides requires to transitive uses with when".split()
)
# Method names a generated case may not take: the skeleton's helpers, Object's
# methods, and names the skeleton calls unqualified (a member method of the same
# name would shadow the static import, JLS 15.12.1): RestAssured's DSL entry
# points and the Hamcrest matchers.
RESERVED_CASE_NAMES = frozenset(
    "configure setUp tearDown keep isolate runSql registerStub equals hashCode toString getClass "
    "notify notifyAll wait clone finalize "
    "given when with expect then spec request response get post put patch delete head options "
    "equalTo notNullValue nullValue hasSize containsString greaterThan lessThan".split()
)


class RenderError(ValueError):
    """A template, slot, target or write was refused."""


class TemplateError(RenderError):
    """``templates/<kind>/`` is missing or breaks the template rules."""


class SlotError(RenderError):
    """A slot value is outside the slot schema. ``pointer`` is a JSON Pointer."""

    def __init__(self, pointer: str, message: str) -> None:
        super().__init__(f"slot {pointer or '/'}: {message}")
        self.pointer = pointer
        self.message = message


class WriteError(RenderError):
    """``write_generated`` refused the files; nothing was left half-written."""


# ------------------------------------------------------------------ data types

_ORIGIN = object()  # marks files made by this module's renderer


@dataclass(frozen=True)
class GeneratedFile:
    """One rendered file. ``path`` is relative to the repository root (POSIX)."""

    path: str
    content: str
    role: str
    origin: object = field(default=None, repr=False, compare=False)
    origin_id: str = ""  # generator marker: "<kind>:<module>:<FQCN>"
    case_id: str = ""  # generator marker case ("" but for per-case files)


def _renderer_file(path: str, content: str, role: str, origin_id: str = "", case_id: str = "") -> GeneratedFile:
    return GeneratedFile(path=path, content=content, role=role, origin=_ORIGIN, origin_id=origin_id,
                         case_id=case_id)


@dataclass(frozen=True)
class OutputPlace:
    """A place a template may write: ``pattern`` is a full-match regex over the
    repository-relative path."""

    role: str
    pattern: str
    replaceable: bool = False
    # For a per-item output (``each``): the directory, relative to the work
    # directory, in which stale generated files of the same origin are removed.
    sweep_dir: str | None = None


@dataclass(frozen=True)
class RestTarget:
    """What the code (not the LLM) knows about one REST target.

    ``method``/``path`` come from the SUT inventory; URLs from the run's
    configuration (they must also be on the static check's allow list);
    ``commit`` is the commit the test is generated from; ``module`` is the
    module directory ("" for the repository root); ``base_path`` is RestAssured's
    base path.
    """

    method: str
    path: str
    package: str
    sut_url: str
    wiremock_url: str
    db_url: str
    commit: str
    module: str = ""
    base_path: str = ""
    run_id: str = ""  # the generating run: in every file's marker header ("" = none)


@dataclass(frozen=True)
class _Spec:
    name: str
    type: str
    required: bool
    format: str = "text"
    min_length: int | None = None
    max_length: int | None = None
    pattern: re.Pattern | None = None
    enum: tuple | None = None
    minimum: int | None = None
    maximum: int | None = None
    min_items: int | None = None
    max_items: int | None = None
    items: "_Spec | None" = None
    properties: tuple["_Spec", ...] = ()


@dataclass(frozen=True)
class Template:
    kind: str
    version: str
    descriptor: dict
    slots: tuple[_Spec, ...]
    outputs: tuple[dict, ...]
    tokens: Mapping[str, tuple]  # skeleton file name -> chevron tokens
    digest: str  # sha256 over the template directory's files
    test_dependencies: tuple[str, ...] = ()  # Maven coordinates the generated tests need


# ------------------------------------------------------------- view values

class _Value:
    """One pre-escaped scalar in a render view.

    Not a ``str``: chevron falls back to ``getattr`` on scopes, and a ``str``
    scope would answer names such as ``count`` or ``format`` with its methods.
    """

    __slots__ = ("_text", "_truth")
    _CHEVRON_return_scope_when_falsy = True

    def __init__(self, text: str, truth: bool = True) -> None:
        self._text = text
        self._truth = truth

    def __str__(self) -> str:
        return self._text

    def __bool__(self) -> bool:
        return self._truth

    def __getattr__(self, name: str):
        raise AttributeError(name)


def java_literal(text: str) -> str:
    """``text`` as a complete Java string literal (see module docstring)."""
    out = ['"']
    for ch in text:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif 0x20 <= o < 0x7F:
            out.append(ch)
        elif o < 0x20 or o == 0x7F:
            out.append(f"\\{o:03o}")  # octal escape: never a \u escape of a control
        else:
            units = ch.encode("utf-16-be")
            out.extend(f"\\u{units[i]:02x}{units[i + 1]:02x}" for i in range(0, len(units), 2))
    out.append('"')
    return "".join(out)


def sql_literal(text: str) -> str:
    """``text`` as a standard SQL literal. Refuses what is unsafe in MySQL or
    breaks the one-statement-per-line format."""
    if "\\" in text or any(_is_control(c) for c in text):
        raise RenderError("SQL values may not hold a backslash or a control character")
    return "'" + text.replace("'", "''") + "'"


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(", ", ": "))


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _literal(text: str, lang: str) -> _Value:
    if lang == "java":
        return _Value(java_literal(text))
    if lang == "sql":
        return _Value(sql_literal(text))
    return _Value(json_text(text))


def _raw(text: str) -> _Value:
    return _Value(text)


def _is_control(c: str) -> bool:
    o = ord(c)
    return o < 0x20 or 0x7F <= o <= 0x9F


# ------------------------------------------------------------ template load

def load_template(kind: str, *, templates_dir: Path | str | None = None) -> Template:
    """Load and check ``templates/<kind>/``. Raises :class:`TemplateError`."""
    if not isinstance(kind, str) or not _KIND.fullmatch(kind):
        raise TemplateError(f"bad template kind: {kind!r}")
    if kind not in _KINDS:
        raise TemplateError(f"no renderer for template kind {kind!r}")
    base = Path(templates_dir) if templates_dir is not None else TEMPLATES_DIR
    root = base / kind
    try:
        st = os.lstat(root)
    except OSError:
        raise TemplateError(f"no template directory for {kind!r}: {root}") from None
    if not stat.S_ISDIR(st.st_mode):
        raise TemplateError(f"{root} is not a plain directory")
    files: dict[str, bytes] = {}
    for entry in sorted(os.listdir(root)):
        if entry == "__pycache__":
            continue
        st = os.lstat(root / entry)
        if not stat.S_ISREG(st.st_mode):
            raise TemplateError(f"{root / entry}: not a regular file")
        files[entry] = (root / entry).read_bytes()
    if "template.yaml" not in files:
        raise TemplateError(f"{root}: template.yaml missing")
    try:
        desc = yaml.safe_load(files["template.yaml"].decode("utf-8"))
        schemas.validate("template", desc)
    except (yaml.YAMLError, UnicodeDecodeError, schemas.SchemaError) as exc:
        raise TemplateError(f"{root}/template.yaml: {exc}") from None
    if desc["kind"] != kind:
        raise TemplateError(f"template.yaml kind {desc['kind']!r} is not {kind!r}")
    if "outputs" not in desc:
        raise TemplateError("template.yaml: outputs missing (the writer's allow list)")

    slots = tuple(_spec(s, f"/slots/{i}") for i, s in enumerate(desc["slots"]))
    _unique([s.name for s in slots], "/slots")
    outputs = tuple(desc["outputs"])
    skeletons = _check_outputs(outputs, files)
    for name in [*desc["setup"], *desc["teardown"]]:
        if name not in skeletons:
            raise TemplateError(f"setup/teardown names {name!r}, which is no output skeleton")

    kind_def = _KINDS[kind]
    tokens = {}
    for out in outputs:
        if "skeleton" not in out:
            continue
        name = out["skeleton"]
        try:
            text = files[name].decode("utf-8")
            toks = tuple(tokenize(text))
        except (UnicodeDecodeError, ChevronError) as exc:
            raise TemplateError(f"{name}: {exc}") from None
        _check_tags(toks, kind_def.scope(slots, out["role"]), name)
        tokens[name] = tuple(("no escape", k) if t == "variable" else (t, k) for t, k in toks)

    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode() + b"\0" + str(len(data)).encode() + b"\0" + data)
    return Template(kind=kind, version=str(desc["version"]), descriptor=desc, slots=slots,
                    outputs=outputs, tokens=tokens, digest=digest.hexdigest(),
                    test_dependencies=kind_def.test_dependencies)


def _unique(names: Sequence[str], where: str) -> None:
    seen = set()
    for n in names:
        if n.casefold() in seen:
            raise TemplateError(f"{where}: duplicate name {n!r}")
        seen.add(n.casefold())


def _spec(raw: Mapping, where: str, named: bool = True) -> _Spec:
    t = raw["type"]
    name = raw.get("name", "")
    if named and not _NAME.fullmatch(name):
        raise TemplateError(f"{where}: slot names start with a letter: {name!r}")
    fmt = raw.get("format", "text")
    if "format" in raw and t != "string":
        raise TemplateError(f"{where}: format is only for strings")
    if t in ("string", "json") and "max_length" not in raw:
        raise TemplateError(f"{where}: {t} slot needs max_length")
    if t == "array" and ("max_items" not in raw or "items" not in raw):
        raise TemplateError(f"{where}: array slot needs items and max_items")
    if t == "object" and not raw.get("properties"):
        raise TemplateError(f"{where}: object slot needs properties")
    if t in ("integer", "number"):
        if "minimum" not in raw or "maximum" not in raw:
            raise TemplateError(f"{where}: {t} slot needs minimum and maximum")
        if raw["minimum"] < INT32[0] or raw["maximum"] > INT32[1] or raw["minimum"] > raw["maximum"]:
            raise TemplateError(f"{where}: bounds must lie within a Java int")
    for key in ("min_length", "pattern", "enum"):
        if key in raw and t != "string":
            raise TemplateError(f"{where}: {key} is only for strings")
    if "max_length" in raw and t not in ("string", "json"):
        raise TemplateError(f"{where}: max_length is only for strings and json")
    for key in ("min_items", "max_items", "items"):
        if key in raw and t != "array":
            raise TemplateError(f"{where}: {key} is only for arrays")
    if "properties" in raw and t != "object":
        raise TemplateError(f"{where}: properties are only for objects")
    if "enum" in raw and not all(isinstance(v, str) for v in raw["enum"]):
        raise TemplateError(f"{where}: enum values must be strings")
    try:
        pattern = re.compile(raw["pattern"]) if "pattern" in raw else None
    except re.error as exc:
        raise TemplateError(f"{where}: bad pattern: {exc}") from None
    props = tuple(_spec(p, f"{where}/properties/{i}") for i, p in enumerate(raw.get("properties", ())))
    _unique([p.name for p in props], where)
    return _Spec(
        name=name, type=t, required=bool(raw.get("required", True)), format=fmt,
        min_length=raw.get("min_length"), max_length=raw.get("max_length"), pattern=pattern,
        enum=tuple(raw["enum"]) if "enum" in raw else None,
        minimum=raw.get("minimum"), maximum=raw.get("maximum"),
        min_items=raw.get("min_items"), max_items=raw.get("max_items"),
        items=_spec(raw["items"], f"{where}/items", named=False) if "items" in raw else None,
        properties=props,
    )


def _check_outputs(outputs: Sequence[Mapping], files: Mapping[str, bytes]) -> set[str]:
    roles, skeletons = set(), set()
    for i, out in enumerate(outputs):
        where = f"/outputs/{i}"
        if out["role"] in roles:
            raise TemplateError(f"{where}: role {out['role']!r} declared twice")
        roles.add(out["role"])
        if ("skeleton" in out) == ("generator" in out):
            raise TemplateError(f"{where}: give exactly one of skeleton and generator")
        if "skeleton" in out:
            if out["skeleton"] not in files:
                raise TemplateError(f"{where}: skeleton {out['skeleton']!r} not in the template directory")
            skeletons.add(out["skeleton"])
        names = {f for _, f, _, _ in string.Formatter().parse(out["path"]) if f is not None}
        if not names <= _PLACEHOLDERS:
            raise TemplateError(f"{where}: unknown path placeholders {sorted(names - _PLACEHOLDERS)}")
        if (names & _EACH_PLACEHOLDERS) and out.get("each") != "stub":
            raise TemplateError(f"{where}: {{case_id}}/{{index}} only in an output with each: stub")
        if out.get("each") == "stub" and not _EACH_PLACEHOLDERS <= names:
            raise TemplateError(f"{where}: an each: stub output needs {{case_id}} and {{index}} in its path")
        last = out["path"].rsplit("/", 1)[-1]
        if (names & _EACH_PLACEHOLDERS) and "/" in out["path"] and any(
                "{" + n + "}" in out["path"][: -len(last)] for n in _EACH_PLACEHOLDERS):
            raise TemplateError(f"{where}: {{case_id}}/{{index}} only in the file name")
    extra = set(files) - skeletons - {"template.yaml"}
    if extra:
        raise TemplateError(f"files the template does not declare: {sorted(extra)}")
    return skeletons


# Scope nodes for the skeleton tag check.
@dataclass(frozen=True)
class _Scalar:
    required: bool = True


@dataclass(frozen=True)
class _Object:
    fields: Mapping[str, Any]
    required: bool = True


@dataclass(frozen=True)
class _Array:
    item: Any
    required: bool = True


def _node(spec: _Spec):
    if spec.type == "object":
        return _Object({p.name: _node(p) for p in spec.properties}, spec.required)
    if spec.type == "array":
        return _Array(_node(spec.items), spec.required)
    return _Scalar(spec.required)


def _check_tags(tokens: Sequence[tuple[str, str]], root: _Object, name: str) -> None:
    # frames: (key, object node or None for a scalar/inverted section)
    frames: list[tuple[str | None, _Object | None]] = [(None, root)]

    def resolve(key: str):
        if not _IDENT.fullmatch(key) or key.startswith("_"):
            raise TemplateError(f"{name}: tag name {key!r} is not a plain name")
        for _, obj in reversed(frames):
            if obj is not None and key in obj.fields:
                return obj.fields[key]
        raise TemplateError(f"{name}: {{{{{key}}}}} is neither a slot nor a code name")

    for tag, key in tokens:
        if tag in ("literal", "comment"):
            continue
        if tag == "variable":
            node = resolve(key)
            if not isinstance(node, _Scalar):
                raise TemplateError(f"{name}: {{{{{key}}}}} is not a single value; use a section")
            if not node.required and key not in [k for k, _ in frames]:
                raise TemplateError(f"{name}: optional {{{{{key}}}}} used outside {{{{#{key}}}}}")
        elif tag == "section":
            node = resolve(key)
            if isinstance(node, _Array):
                if not isinstance(node.item, _Object):
                    raise TemplateError(f"{name}: section {key!r} iterates bare values")
                frames.append((key, node.item))
            elif isinstance(node, _Object):
                frames.append((key, node))
            else:
                frames.append((key, None))
        elif tag == "inverted section":
            resolve(key)
            frames.append((key, None))
        elif tag == "end":
            if len(frames) == 1 or frames[-1][0] != key:
                raise TemplateError(f"{name}: unbalanced {{{{/{key}}}}}")
            frames.pop()
        else:
            raise TemplateError(f"{name}: {tag} tags are not allowed ({key!r})")
    if len(frames) != 1:
        raise TemplateError(f"{name}: section {frames[-1][0]!r} not closed")


# ----------------------------------------------------------- slot checking

def _fail(pointer: str, message: str):
    raise SlotError(pointer, message)


def _check_text(value: str, pointer: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _fail(pointer, "not valid Unicode (unpaired surrogate)")
    for c in value:
        if _is_control(c) and c not in "\t\n\r":
            _fail(pointer, f"control character U+{ord(c):04X}")


def _check_json(value: Any, pointer: str, depth: int = 0) -> None:
    if depth > MAX_JSON_DEPTH:
        _fail(pointer, f"JSON nested deeper than {MAX_JSON_DEPTH}")
    if value is None or isinstance(value, bool) or (isinstance(value, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail(pointer, "JSON numbers must be finite")
        return
    if isinstance(value, str):
        _check_text(value, pointer)
        return
    if isinstance(value, list):
        for v in value:
            _check_json(v, pointer, depth + 1)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                _fail(pointer, "JSON object keys must be strings")
            _check_text(k, pointer)
            _check_json(v, pointer, depth + 1)
        return
    _fail(pointer, f"not a JSON value: {type(value).__name__}")


def _check_value(value: Any, spec: _Spec, pointer: str) -> None:
    t = spec.type
    if t == "json":
        _check_json(value, pointer)
        if len(_compact_json(value)) > spec.max_length:
            _fail(pointer, f"JSON longer than {spec.max_length} characters")
    elif t == "string":
        if not isinstance(value, str):
            _fail(pointer, "expected a string")
        _check_text(value, pointer)
        if len(value) > spec.max_length:
            _fail(pointer, f"longer than {spec.max_length} characters")
        if spec.min_length is not None and len(value) < spec.min_length:
            _fail(pointer, f"shorter than {spec.min_length} characters")
        if spec.enum is not None and value not in spec.enum:
            _fail(pointer, f"not one of {list(spec.enum)}")
        if spec.pattern is not None and not spec.pattern.fullmatch(value):
            _fail(pointer, "does not match the slot pattern")
        _check_format(value, spec.format, pointer)
    elif t in ("integer", "number"):
        ok = isinstance(value, int) or (t == "number" and isinstance(value, float))
        if not ok or isinstance(value, bool):
            _fail(pointer, f"expected an {t}")
        if isinstance(value, float) and not math.isfinite(value):
            _fail(pointer, "must be finite")
        if not spec.minimum <= value <= spec.maximum:
            _fail(pointer, f"outside {spec.minimum}..{spec.maximum}")
    elif t == "boolean":
        if not isinstance(value, bool):
            _fail(pointer, "expected true or false")
    elif t == "array":
        if not isinstance(value, list):
            _fail(pointer, "expected an array")
        if len(value) > spec.max_items:
            _fail(pointer, f"more than {spec.max_items} items")
        if spec.min_items is not None and len(value) < spec.min_items:
            _fail(pointer, f"fewer than {spec.min_items} items")
        for i, v in enumerate(value):
            _check_value(v, spec.items, f"{pointer}/{i}")
    elif t == "object":
        _check_object(value, spec.properties, pointer)


def _check_object(value: Any, props: Sequence[_Spec], pointer: str) -> None:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        _fail(pointer, "expected an object with string keys")
    known = {p.name: p for p in props}
    for key in value:
        if key not in known:
            _fail(f"{pointer}/{_escape_pointer(key)}", "unknown slot")
    for p in props:
        if p.name not in value:
            if p.required:
                _fail(f"{pointer}/{p.name}", "required slot missing")
            continue
        _check_value(value[p.name], p, f"{pointer}/{p.name}")


def _escape_pointer(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def _check_format(value: str, fmt: str, pointer: str) -> None:
    if fmt == "identifier":
        if not _IDENT.fullmatch(value):
            _fail(pointer, "not an identifier ([A-Za-z_][A-Za-z0-9_]*)")
    elif fmt == "gpath":
        problem = gpath_problem(value) if value else "is empty"
        if problem is None and "%" in value:
            problem = "may not hold % (RestAssured would format it)"
        if problem:
            _fail(pointer, f"GPath outside the safe grammar: {problem}")
    elif fmt == "header-name":
        if not _HEADER_NAME.fullmatch(value):
            _fail(pointer, "not an HTTP header name")
    elif fmt == "header-value":
        if any(_is_control(c) and c != "\t" for c in value):
            _fail(pointer, "header values may not hold CR, LF or other control characters")
    elif fmt == "url-path":
        if not value.startswith("/") or any(c.isspace() or _is_control(c) for c in value):
            _fail(pointer, "not a URL path (starts with /, no spaces or control characters)")


# ---------------------------------------------------------------- views

def _view(value: Any, spec: _Spec, lang: str):
    """Slot value -> render view: dicts, lists, pre-escaped :class:`_Value`."""
    t = spec.type
    if t == "object":
        return {p.name: (_view(value[p.name], p, lang) if p.name in value else False)
                for p in spec.properties}
    if t == "array":
        return [_view(v, spec.items, lang) for v in value]
    if t == "boolean":
        return _Value(("TRUE" if value else "FALSE") if lang == "sql" else ("true" if value else "false"),
                      value)
    if t in ("integer", "number"):
        return _Value(repr(value))
    if t == "json":
        if lang == "json":
            return _Value(json_text(value))
        return _literal(value if isinstance(value, str) else _compact_json(value), lang)
    if spec.format == "identifier" and lang == "sql":
        return _raw(value)
    return _literal(value, lang)


def _render(template: Template, skeleton: str, view: dict) -> str:
    return chevron.render(list(template.tokens[skeleton]), view)


# -------------------------------------------------------- case renumbering

def _sanitize(name: Any) -> str:
    text = name if isinstance(name, str) else ""
    s = re.sub(r"[^A-Za-z0-9_]+", "_", text).strip("_")[:60].rstrip("_")
    if not s:
        s = "case"
    if s[0].isdigit():
        s = "case_" + s
    if s in JAVA_KEYWORDS or s in RESERVED_CASE_NAMES:
        s = "case_" + s
    return s


def _content_key(case: Mapping) -> str:
    rest = {k: v for k, v in case.items() if k not in ("name", "case_id")}
    return json.dumps(rest, sort_keys=True, ensure_ascii=True, separators=(",", ":"), default=repr)


def renumber_case_ids(cases: Iterable[Mapping]) -> list[dict]:
    """Give every case a unique, deterministic ``case_id`` (0단계 16-2).

    The id is the case ``name`` made a Java method name (``[A-Za-z0-9_]``,
    at most 60 characters, never a keyword or a skeleton helper name). Names
    that collide (also when they differ only by letter case, since stub files
    named after them would collide on a case-insensitive file system, or when
    different names normalise to the same id, such as ``a b`` and ``a-b``) all
    get ``_<n>``, numbered in the order of a stable key (the case's content,
    every field but the name, then its original name), so the ids do not depend
    on the order the plan listed them in, and never take an id another case
    already has. Only exact duplicates (same original name, same content) are
    kept once. Returns copies with ``case_id`` set, sorted by ``case_id``; the
    input is not changed.
    """
    groups: dict[str, list[tuple[str, str, str, dict]]] = {}
    for case in cases:
        if not isinstance(case, Mapping):
            raise RenderError("each case must be an object")
        base = _sanitize(case.get("name"))
        original = case.get("name") if isinstance(case.get("name"), str) else ""
        entry = (_content_key(case), original, base, dict(case))
        group = groups.setdefault(base.casefold(), [])
        if not any(e[0] == entry[0] and e[1] == entry[1] for e in group):
            group.append(entry)
    used = {k for k, g in groups.items() if len(g) == 1}
    out = []
    for key in sorted(groups):
        group = groups[key]
        if len(group) == 1:
            _, _, base, case = group[0]
            out.append({**case, "case_id": base})
            continue
        n = 0
        for _, _, base, case in sorted(group, key=lambda e: (e[0], e[1], e[2])):
            n += 1
            while f"{base}_{n}".casefold() in used:
                n += 1
            used.add(f"{base}_{n}".casefold())
            out.append({**case, "case_id": f"{base}_{n}"})
    return sorted(out, key=lambda c: c["case_id"])


# --------------------------------------------------------------- rest kind

def _pascal(text: str) -> str:
    # Same rule as collect._name_rule_tests, which finds existing tests by name.
    return "".join(w[:1].upper() + w[1:] for w in re.split(r"[^A-Za-z0-9]+", text) if w)


@dataclass(frozen=True)
class _RestNames:
    test_class: str
    package: str
    module_dir: str  # "" or "<module>/"
    placeholders: frozenset[str]
    origin: str  # generator marker origin: "rest:<module>:<FQCN>"
    sut_port: int
    wiremock_port: int

    @property
    def fqcn(self) -> str:
        return f"{self.package}.{self.test_class}"


def _url_port(url: str) -> int:
    """The port of a checked ``http(s)://host[:port]``: explicit, or the scheme's default."""
    authority = url.split("://", 1)[1]
    if ":" in authority:
        port = int(authority.rsplit(":", 1)[1])
        if not 1 <= port <= 65535:
            raise RenderError(f"port of {url!r} is outside 1..65535")
        return port
    return 443 if url.startswith("https:") else 80


def _rest_names(target: Any) -> _RestNames:
    if not isinstance(target, RestTarget):
        raise RenderError("target must be a RestTarget")
    for name in ("method", "path", "package", "sut_url", "wiremock_url", "db_url", "commit",
                 "module", "base_path", "run_id"):
        if not isinstance(getattr(target, name), str):
            raise RenderError(f"target.{name} must be a string")
    if target.method not in _HTTP_METHODS:
        raise RenderError(f"target.method {target.method!r} is not one of {_HTTP_METHODS}")
    if not _ENDPOINT.fullmatch(target.path) or any(p in (".", "..") for p in target.path.split("/")):
        raise RenderError(f"target.path {target.path!r} is not a plain endpoint path")
    parts = target.package.split(".")
    if not all(_IDENT.fullmatch(p) and p not in JAVA_KEYWORDS for p in parts):
        raise RenderError(f"target.package {target.package!r} is not a Java package name")
    for name in ("sut_url", "wiremock_url"):
        if not _HTTP_URL.fullmatch(getattr(target, name)):
            raise RenderError(f"target.{name} must be http(s)://host[:port]")
    if not _JDBC_URL.fullmatch(target.db_url):
        raise RenderError("target.db_url must be jdbc:<driver>://host[:port]/<database>")
    if not _HEX_ID.fullmatch(target.commit):
        raise RenderError("target.commit must be a full commit id")
    if target.module and not all(_MODULE_PART.fullmatch(p) and p != ".." for p in target.module.split("/")):
        raise RenderError(f"target.module {target.module!r} is not a relative module directory")
    if target.run_id and not _MARKER_RUN.fullmatch(target.run_id):
        raise RenderError(f"target.run_id {target.run_id[:80]!r} is not a run id")
    if not _BASE_PATH.fullmatch(target.base_path):
        raise RenderError(f"target.base_path {target.base_path!r} is not a plain path")
    test_class = f"{_pascal(target.path)}{target.method.capitalize()}BlackBoxTest"
    if not _IDENT.fullmatch(test_class) or test_class[0].isdigit():
        raise RenderError(f"endpoint {target.path!r} gives no valid class name ({test_class})")
    placeholders = frozenset(re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", target.path))
    return _RestNames(test_class, target.package, f"{target.module}/" if target.module else "",
                      placeholders, f"rest:{target.module}:{target.package}.{test_class}",
                      _url_port(target.sut_url), _url_port(target.wiremock_url))


def _rest_check(slots: Mapping, names: _RestNames) -> None:
    """Rules of the rest kind that one slot spec cannot say."""
    for i, fx in enumerate(slots.get("fixtures", [])):
        seen: dict[str, int] = {}
        for j, v in enumerate(fx["values"]):
            if v["column"].casefold() in seen:
                _fail(f"/fixtures/{i}/values/{j}/column", "column given twice")
            seen[v["column"].casefold()] = j
            if "\\" in v["value"] or any(_is_control(c) for c in v["value"]):
                _fail(f"/fixtures/{i}/values/{j}/value",
                      "SQL values may not hold a backslash or a control character")
        if fx["key_column"].casefold() not in seen:
            _fail(f"/fixtures/{i}/key_column", "key_column is not one of the row's columns")
        j = seen[fx["key_column"].casefold()]
        if RUN_ID_PLACEHOLDER not in fx["values"][j]["value"]:
            _fail(f"/fixtures/{i}/values/{j}/value",
                  f"the key column's value must contain {RUN_ID_PLACEHOLDER} (isolation key)")
    for i, case in enumerate(slots["cases"]):
        params = [p["name"] for p in case.get("path_params", [])]
        if len(set(params)) != len(params) or set(params) != names.placeholders:
            _fail(f"/cases/{i}/path_params",
                  f"must name each path placeholder once: {sorted(names.placeholders)}")
        for j, a in enumerate(case.get("assertions", [])):
            _matcher_expr(a, f"/cases/{i}/assertions/{j}")
        for j, stub in enumerate(case.get("stubs", [])):
            seen_h: set[str] = set()
            for k, h in enumerate(stub.get("headers", [])):
                if h["name"].casefold() in seen_h:
                    _fail(f"/cases/{i}/stubs/{j}/headers/{k}/name", "header given twice")
                seen_h.add(h["name"].casefold())


def _int32(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and INT32[0] <= v <= INT32[1]


def _matcher_expr(a: Mapping, pointer: str) -> str:
    """The Hamcrest matcher for one assertion, as Java built from literals."""
    m, has, v = a["matcher"], "value" in a, a.get("value")
    if m in ("notNullValue", "nullValue"):
        if has:
            _fail(f"{pointer}/value", f"{m} takes no value")
        return f"{m}()"
    if not has:
        _fail(f"{pointer}/value", f"{m} needs a value")
    if m == "equalTo":
        if isinstance(v, str):
            return f"equalTo(isolate({java_literal(v)}))"
        if isinstance(v, bool):
            return f"equalTo({'true' if v else 'false'})"
        if _int32(v):
            return f"equalTo({v})"
        _fail(f"{pointer}/value", "equalTo takes a string, a boolean or an int")
    if m == "containsString":
        if isinstance(v, str):
            return f"containsString(isolate({java_literal(v)}))"
        _fail(f"{pointer}/value", "containsString takes a string")
    if m == "hasSize":
        if _int32(v) and v >= 0:
            return f"hasSize({v})"
        _fail(f"{pointer}/value", "hasSize takes a non-negative int")
    if _int32(v):
        return f"{m}({v})"
    _fail(f"{pointer}/value", f"{m} takes an int")
    raise AssertionError("unreachable")


def _merge(*parts: Mapping[str, Any]) -> dict:
    """Join name maps; a name in two of them is a template error (a slot must
    never shadow a name the code supplies, or the other way round)."""
    out: dict = {}
    for part in parts:
        clash = set(out) & set(part)
        if clash:
            raise TemplateError(f"names declared twice (slot and code): {sorted(clash)}")
        out.update(part)
    return out


def _scope_rest(slots: Sequence[_Spec], role: str) -> _Object:
    code = {k: _Scalar() for k in (
        "package", "test_class", "sut_url", "sut_port", "base_path", "wiremock_url", "wiremock_port", "db_url",
        "setup_sql_path", "teardown_sql_path", "run_id_placeholder", "run_id_header", "http_method",
        "endpoint_path", "origin", "run_marker")}
    by_name = {s.name: s for s in slots}
    if role == "stub":
        stub = _node(by_name["cases"]).item.fields["stubs"].item
        return _Object(_merge(code, stub.fields, {"baggage_match": _Scalar(), "body_key": _Scalar(),
                                                  "case_marker": _Scalar(),
                                                  "response_headers": _Scalar(False)}))
    root = {s.name: _node(s) for s in slots}
    if role == "test":
        case = root["cases"].item
        assertion = case.fields["assertions"].item
        fields = {k: v for k, v in case.fields.items() if k != "assertions"}
        case = _Object(_merge(fields, {"case_id": _Scalar(), "display_name": _Scalar(),
                                       "stub_files": _Array(_Object({"stub_file": _Scalar()})),
                                       "assertions": _Array(_Object(_merge(
                                           assertion.fields, {"matcher_expr": _Scalar()})), False)}))
        root["cases"] = _Array(case)
    elif role == "setup":
        fixture = root["fixtures"].item
        value = fixture.fields["values"].item
        fields = {k: v for k, v in fixture.fields.items() if k != "values"}
        root["fixtures"] = _Array(_Object(_merge(fields, {"values": _Array(
            _Object(_merge(value.fields, {"sep": _Scalar()})))})), False)
    elif role == "teardown":
        root = _merge(root, {"teardown_rows": _Array(_Object(
            {k: _Scalar() for k in ("table", "key_column", "key_value")}))})
    return _Object(_merge(code, root))


@dataclass(frozen=True)
class _KindDef:
    scope: Any  # (slot specs, role) -> _Object: names a skeleton of that role may use
    names: Any  # target -> checked names (raises RenderError)
    check: Any  # (slots, names) -> None: rules one slot spec cannot say
    files: Any  # (template, slots, target, names) -> [GeneratedFile]
    fixed: Any  # names -> path placeholder values
    test_dependencies: tuple[str, ...] = ()


def _fill(path_template: str, values: Mapping[str, str]) -> str:
    return path_template.format_map(values)


def _rest_fixed(names: _RestNames) -> dict[str, str]:
    return {"module": names.module_dir, "package_dir": names.package.replace(".", "/"),
            "package": names.package, "test_class": names.test_class}


def _rest_files(template: Template, slots: Mapping, target: RestTarget, names: _RestNames) -> list[GeneratedFile]:
    outs = {o["role"]: o for o in template.outputs}
    fixed = _rest_fixed(names)
    by_name = {s.name: s for s in template.slots}
    case_spec = by_name["cases"].items
    stub_spec = next(p for p in case_spec.properties if p.name == "stubs").items
    cases = renumber_case_ids(slots["cases"])

    def module_rel(path: str) -> str:  # the test opens files relative to its module directory
        return path[len(names.module_dir):]

    def code(lang: str) -> dict:
        return {
            "package": _raw(names.package), "test_class": _raw(names.test_class),
            "sut_url": _literal(target.sut_url, lang), "base_path": _literal(target.base_path, lang),
            "wiremock_url": _literal(target.wiremock_url, lang), "db_url": _literal(target.db_url, lang),
            "setup_sql_path": _literal(module_rel(_fill(outs["setup"]["path"], fixed)), lang),
            "teardown_sql_path": _literal(module_rel(_fill(outs["teardown"]["path"], fixed)), lang),
            "run_id_placeholder": _literal(RUN_ID_PLACEHOLDER, lang),
            "run_id_header": _literal(RUN_ID_HEADER, lang),
            "http_method": _literal(target.method, lang), "endpoint_path": _literal(target.path, lang),
            "sut_port": _raw(str(names.sut_port)), "wiremock_port": _raw(str(names.wiremock_port)),
            # marker origin: bare in a Java/SQL line comment (checked characters only), a literal in JSON
            "origin": _literal(names.origin, "json") if lang == "json" else _raw(names.origin),
            # the generating run in the marker: " run=<id>" in a header line, a key in JSON
            "run_marker": _raw((f', "run": {json_text(target.run_id)}' if lang == "json"
                                else f" run={target.run_id}") if target.run_id else ""),
        }

    files: list[GeneratedFile] = []

    # stubs (one file per stub of each case)
    stub_paths: dict[str, list[str]] = {}
    for case in cases:
        for n, stub in enumerate(case.get("stubs", []), start=1):
            path = _fill(outs["stub"]["path"], {**fixed, "case_id": case["case_id"], "index": str(n)})
            view = {**code("json"), **_view(stub, stub_spec, "json"),
                    "baggage_match": _literal(_test_id_baggage_regex(names, case["case_id"]), "json"),
                    "case_marker": _literal(case["case_id"], "json"),
                    "body_key": _literal("body" if isinstance(stub.get("body"), str) else "jsonBody", "json"),
                    "response_headers": (_Value(json_text({h["name"]: h["value"] for h in stub["headers"]}))
                                         if stub.get("headers") else False)}
            text = _render(template, outs["stub"]["skeleton"], view)
            try:
                if not isinstance(json.loads(text), dict):
                    raise ValueError("not an object")
            except ValueError as exc:
                raise RenderError(f"rendered stub {path} is not a JSON object: {exc}") from None
            files.append(_renderer_file(path, text, "stub", names.origin, case["case_id"]))
            stub_paths.setdefault(case["case_id"], []).append(path)

    # test class
    view = {**code("java"),
            **{s.name: (_view(slots[s.name], s, "java") if s.name in slots else False) for s in template.slots},
            "cases": [_view(c, case_spec, "java") for c in cases]}
    for vc, case in zip(view["cases"], cases):
        vc["case_id"] = _raw(case["case_id"])
        vc["display_name"] = _literal(case.get("description", case["name"]), "java")
        vc["stub_files"] = [{"stub_file": _literal(module_rel(p), "java")}
                            for p in stub_paths.get(case["case_id"], [])]
        if "content_type" not in case and "body" in case and not isinstance(case["body"], str):
            vc["content_type"] = _literal("application/json", "java")  # JSON body: JSON content type
        if vc["assertions"]:
            for va, a in zip(vc["assertions"], case["assertions"]):
                va["matcher_expr"] = _raw(_matcher_expr(a, ""))
    test_path = _fill(outs["test"]["path"], fixed)
    files.append(_renderer_file(test_path, _render(template, outs["test"]["skeleton"], view), "test",
                                names.origin))

    # setup / teardown SQL
    fixtures = slots.get("fixtures", [])
    fixture_spec = by_name["fixtures"]
    sview = {**code("sql"), "fixtures": _view(fixtures, fixture_spec, "sql") if fixtures else False}
    for vf in sview["fixtures"] or []:
        for k, vv in enumerate(vf["values"]):
            vv["sep"] = _raw(", " if k < len(vf["values"]) - 1 else "")
    rows = []
    for fx in reversed(fixtures):
        key = next(v["value"] for v in fx["values"] if v["column"].casefold() == fx["key_column"].casefold())
        rows.append({"table": _raw(fx["table"]), "key_column": _raw(fx["key_column"]),
                     "key_value": _literal(key, "sql")})
    tview = {**code("sql"), "teardown_rows": rows}
    for role, v, expected in (("setup", sview, len(fixtures)), ("teardown", tview, len(fixtures))):
        text = _render(template, outs[role]["skeleton"], v)
        # Lines as the test splits them (String.split("\n")): U+2028 in a literal is data.
        statements = [ln for ln in text.split("\n") if ln.strip() and not ln.startswith("--")]
        if len(statements) != expected:
            raise RenderError(f"rendered {role} SQL has {len(statements)} statements, expected {expected}")
        files.append(_renderer_file(_fill(outs[role]["path"], fixed), text, role, names.origin))

    # source manifest
    manifest = {
        MARKER: {"origin": names.origin, "case": "",
                 **({"run": target.run_id} if target.run_id else {})},
        "schema_version": 1,
        "test": names.fqcn,
        "test_class": names.test_class,
        "module": target.module,
        "target": f"{target.method} {target.path}",
        "template": {"kind": template.kind, "version": template.version, "digest": template.digest},
        "commit": target.commit,
        "isolation_key": template.descriptor["isolation_key"],
        "coverage_link": template.descriptor["coverage_link"],
        # pjacoco's JUnit 5 extension names each test <FQCN>#<method> and its RestAssured
        # filter sends that as baggage test.id: the key of the per-test .exec.
        "coverage": {"link": template.descriptor["coverage_link"], "test_id": "<FQCN>#<method>",
                     "baggage": "test.id"},
        "test_dependencies": list(template.test_dependencies),
        "files": sorted(f.path for f in files),
        "cases": [{
            "id": c["case_id"],
            "test_id": f"{names.fqcn}#{c['case_id']}",
            "original_name": c["name"],
            "assertions": [{"kind": "status", "expected": c["expected_status"],
                            "source": c["expected_status_source"]}]
                          + [{"kind": "body", "path": a["path"], "matcher": a["matcher"], "source": a["source"]}
                             for a in c.get("assertions", [])],
        } for c in cases],
    }
    files.append(_renderer_file(_fill(outs["manifest"]["path"], fixed),
                                json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
                                "manifest", names.origin))
    for f in files:  # every file must read back as this origin's (the writer relies on it)
        if generated_marker(f.path, f.content.encode("utf-8")) != (f.origin_id, f.case_id):
            raise RenderError(f"rendered {f.path} does not carry its generator marker")
    return files


def _test_id_baggage_regex(names: _RestNames, case_id: str) -> str:
    """WireMock ``matches`` regex (Java syntax, whole header value) for a W3C
    baggage header holding the member ``test.id=<FQCN>#<case_id>``, possibly
    among other members or with properties; ``#`` may arrive percent-encoded.
    ``test.id`` counts only as a list member (at the start or after ``,``);
    after ``;`` it would be a property of another member."""
    fqcn = re.escape(names.fqcn)  # identifiers and dots only: escapes are \. alone
    return rf"(?:.*,)?\s*test\.id={fqcn}(?:#|%23){case_id}\s*(?:[,;].*)?"


_KINDS: dict[str, _KindDef] = {
    "rest": _KindDef(scope=_scope_rest, names=_rest_names, check=_rest_check, files=_rest_files,
                     fixed=_rest_fixed, test_dependencies=REST_TEST_DEPENDENCIES),
}


# ------------------------------------------------------------- public API

def render(template: Template, slots: Any, target: Any) -> list[GeneratedFile]:
    """Validate ``slots`` against the template's slot schema and render every
    output for ``target``. Returns the files sorted by path; writes nothing.

    Raises :class:`SlotError` (with a JSON Pointer) for a slot outside the
    schema, :class:`RenderError` for a bad target or template.
    """
    if not isinstance(template, Template) or template.kind not in _KINDS:
        raise RenderError("template must come from load_template")
    kind = _KINDS[template.kind]
    names = kind.names(target)
    _check_object(slots, template.slots, "")
    kind.check(slots, names)
    files = kind.files(template, slots, target, names)
    places = output_places(template, target)
    for f in files:
        if not any(p.role == f.role and re.fullmatch(p.pattern, f.path) for p in places):
            raise RenderError(f"rendered {f.path} lies outside the template's output places")
    return sorted(files, key=lambda f: f.path)


def output_places(template: Template, target: Any) -> tuple[OutputPlace, ...]:
    """The template's declared outputs for ``target``: the allow list for
    :func:`write_generated`."""
    if not isinstance(template, Template) or template.kind not in _KINDS:
        raise RenderError("template must come from load_template")
    kind = _KINDS[template.kind]
    fixed = kind.fixed(kind.names(target))
    places = []
    for out in template.outputs:
        parts = []
        for literal, fname, _, _ in string.Formatter().parse(out["path"]):
            parts.append(re.escape(literal))
            if fname is None:
                continue
            if fname == "case_id":
                parts.append(r"[A-Za-z_][A-Za-z0-9_]{0,99}")
            elif fname == "index":
                parts.append(r"[1-9][0-9]{0,3}")
            else:
                parts.append(re.escape(fixed[fname]))
        sweep = None
        if out.get("each"):
            head = out["path"].rsplit("/", 1)[0] if "/" in out["path"] else ""
            sweep = _fill(head, fixed).rstrip("/") or None
        places.append(OutputPlace(out["role"], "".join(parts), bool(out.get("replaceable", False)), sweep))
    return tuple(places)


def generated_marker(path: str, data: bytes) -> tuple[str, str] | None:
    """The generator marker ``(origin, case)`` a file carries, or None.

    Java and SQL: the first line is exactly ``// agentic-bbtg-generated origin=<origin>``
    (``--`` for SQL), case "". JSON: an object whose ``agentic-bbtg-generated``
    entry (top level, or in WireMock ``metadata``) is ``{"origin": str, "case": str}``.
    """
    try:
        text = data.decode("utf-8")
    except (UnicodeDecodeError, AttributeError):
        return None
    if path.endswith((".java", ".sql")):
        prefix = "//" if path.endswith(".java") else "--"
        first = text.split("\n", 1)[0]
        m = re.fullmatch(rf"{prefix} {MARKER} origin=([A-Za-z0-9._:/-]+)"
                         rf"(?: run={_MARKER_RUN.pattern})?", first)
        return (m.group(1), "") if m else None
    if path.endswith(".json"):
        try:
            obj = json.loads(text)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        mark = obj.get(MARKER)
        if mark is None and isinstance(obj.get("metadata"), dict):
            mark = obj["metadata"].get(MARKER)
        if (isinstance(mark, dict) and set(mark) in ({"origin", "case"}, {"origin", "case", "run"})
                and isinstance(mark["origin"], str) and isinstance(mark["case"], str) and mark["origin"]
                and ("run" not in mark or (isinstance(mark["run"], str)
                                           and _MARKER_RUN.fullmatch(mark["run"])))):
            return mark["origin"], mark["case"]
    return None


# ---------------------------------------------------------------- writing

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)


def _split_path(path: Any) -> list[str]:
    if not isinstance(path, str) or not path or len(path) > 1000:
        raise WriteError(f"bad path {path!r}")
    parts = path.split("/")
    for p in parts:
        if not _WRITE_PART.fullmatch(p) or p in (".", ".."):
            raise WriteError(f"refused path {path!r}: component {p!r}")
        if p.casefold().rstrip(".") in (".git", "git~1"):
            raise WriteError(f"refused path {path!r}: git metadata")
    return parts


def _open_dir(parent: int, name: str) -> int:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
            raise WriteError(f"{name!r} is a symbolic link or not a directory") from None
        raise


def _walk(root: int, dirs: Sequence[str], journal: list | None = None) -> int:
    """An fd (the caller closes it) of ``root/dirs``, every step ``O_NOFOLLOW``.
    With ``journal``, missing directories are made and recorded; without it a
    missing one raises FileNotFoundError."""
    fd = os.dup(root)
    try:
        for i, name in enumerate(dirs):
            try:
                nxt = _open_dir(fd, name)
            except FileNotFoundError:
                if journal is None:
                    raise
                try:
                    os.mkdir(name, 0o755, dir_fd=fd)
                    journal.append(("mkdir", list(dirs[:i]), name))
                except FileExistsError:
                    pass
                nxt = _open_dir(fd, name)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


@dataclass
class _Item:
    path: str
    parts: list[str]
    data: bytes
    role: str
    replaceable: bool
    origin_id: str
    case_id: str
    tmp: str = ""


def _read_marker(dir_fd: int, name: str, path: str) -> tuple[str, str] | None:
    """The marker of ``name`` in ``dir_fd`` if it is a regular file (never followed)."""
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_MARKER_READ:
            return None
        chunks, total = [], 0
        while total <= MAX_MARKER_READ:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > MAX_MARKER_READ:
            return None
        return generated_marker(path, b"".join(chunks))
    finally:
        os.close(fd)


def _ours(mark: tuple[str, str] | None, item: _Item) -> bool:
    return bool(item.origin_id) and mark == (item.origin_id, item.case_id)


def write_generated(files: Iterable[GeneratedFile], workdir: Path | str,
                    allowed: Iterable[OutputPlace]) -> list[str]:
    """Write rendered ``files`` under ``workdir``; returns the paths written.

    ``allowed`` is the explicit allow list (normally :func:`output_places` of
    the template and target the files were rendered for). Refused, before
    anything is written (:class:`WriteError`): a file not made by
    :func:`render`, a path outside ``allowed`` (role and full-match pattern),
    a path with anything but ``[A-Za-z0-9._-]`` components, ``.``/``..`` or
    ``.git``, two paths equal when case is ignored, a symbolic link anywhere
    on the way (``workdir`` included), and an existing file unless its place is
    ``replaceable`` and the file is a regular file carrying the generator
    marker of the same origin and case (a hand-written or another test's file
    is never replaced).

    Regenerate: files of a per-item place (stubs) that carry the same origin's
    marker and are not in ``files`` are stale and removed; files without that
    marker are left alone.

    All or nothing: every file is first staged as a temporary file (``O_EXCL``,
    0644) in its own directory, then existing files are moved aside as backups
    (and their marker read again from the moved file) and the staged file is
    linked into place (a file that appeared meanwhile makes the link fail);
    stale files are moved aside last. Any failure removes what this call made
    and puts every backup back; on success the backups are deleted.
    """
    places = tuple(allowed)
    if not all(isinstance(p, OutputPlace) for p in places):
        raise WriteError("allowed must hold OutputPlace entries")
    plan: list[_Item] = []
    seen: set[str] = set()
    for f in files:
        if not isinstance(f, GeneratedFile) or f.origin is not _ORIGIN:
            raise WriteError("refused a file that render() did not produce "
                             f"({getattr(f, 'path', f)!r}); agent output is never written")
        parts = _split_path(f.path)
        if f.path.casefold() in seen:
            raise WriteError(f"{f.path!r} given twice (letter case ignored)")
        seen.add(f.path.casefold())
        place = next((p for p in places if p.role == f.role and re.fullmatch(p.pattern, f.path)), None)
        if place is None:
            raise WriteError(f"{f.path!r} ({f.role}) is not one of the template's output places")
        try:
            data = f.content.encode("utf-8")
        except (AttributeError, UnicodeEncodeError):
            raise WriteError(f"{f.path!r}: content is not valid text") from None
        plan.append(_Item(f.path, parts, data, f.role, place.replaceable, f.origin_id, f.case_id))
    plan.sort(key=lambda it: it.parts)

    try:
        root = os.open(os.fspath(workdir), _DIR_FLAGS)
    except OSError as exc:
        raise WriteError(f"work directory {workdir}: {exc.strerror or exc}") from None
    journal: list[tuple] = []
    try:
        for item in plan:
            _preflight(root, item)
        stale = _find_stale(root, plan, places, seen)
        for item in plan:
            _stage(root, item, journal)
        for item in plan:
            _install(root, item, journal)
        for parts, origins in stale:
            _remove_stale(root, parts, origins, journal)
    except OSError as exc:
        _rollback(root, journal)
        if exc.errno == errno.ELOOP:
            raise WriteError("symbolic link refused") from None
        raise WriteError(f"writing generated files: {exc.strerror or exc}") from None
    except BaseException:
        _rollback(root, journal)
        raise
    else:
        _commit(root, journal)
    finally:
        os.close(root)
    return sorted(item.path for item in plan)


def _preflight(root: int, item: _Item) -> None:
    try:
        fd = _walk(root, item.parts[:-1])
    except FileNotFoundError:
        return
    try:
        try:
            st = os.stat(item.parts[-1], dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not item.replaceable:
            raise WriteError(f"{item.path} exists and its place is not replaceable")
        if not stat.S_ISREG(st.st_mode):
            raise WriteError(f"{item.path} exists and is not a regular file")
        if not _ours(_read_marker(fd, item.parts[-1], item.path), item):
            raise WriteError(f"{item.path} exists and is not generated from {item.origin_id or '?'}"
                             f"{' case ' + item.case_id if item.case_id else ''}; it is never replaced")
    finally:
        os.close(fd)


def _find_stale(root: int, plan: Sequence[_Item], places: Sequence[OutputPlace],
                new: set[str]) -> list[tuple[list[str], frozenset[str]]]:
    """Generated per-item files (stubs) of the tests in ``plan`` that ``plan`` no longer has.

    The origins come from every file of the plan, not only its per-item files:
    a regenerated test with no stubs left still sweeps its old stubs."""
    out = []
    origins = frozenset(i.origin_id for i in plan if i.origin_id)
    if not origins:
        return out
    for place in places:
        if not place.sweep_dir or not place.replaceable:
            continue
        dparts = _split_path(place.sweep_dir)
        try:
            fd = _walk(root, dparts)
        except FileNotFoundError:
            continue
        try:
            for name in sorted(os.listdir(fd)):
                path = "/".join([*dparts, name])
                if path.casefold() in new or not _WRITE_PART.fullmatch(name) \
                        or not re.fullmatch(place.pattern, path):
                    continue
                mark = _read_marker(fd, name, path)
                if mark is not None and mark[0] in origins:
                    out.append(([*dparts, name], origins))
        finally:
            os.close(fd)
    return out


def _stage(root: int, item: _Item, journal: list) -> None:
    fd = _walk(root, item.parts[:-1], journal)
    try:
        tmp = f".{item.parts[-1]}.{secrets.token_hex(8)}.tmp"
        _create(fd, tmp, item.data)
        journal.append(("temp", item.parts[:-1], tmp))
        item.tmp = tmp
    finally:
        os.close(fd)


def _install(root: int, item: _Item, journal: list) -> None:
    dirs, name = item.parts[:-1], item.parts[-1]
    fd = _walk(root, dirs)
    try:
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
            exists = True
        except FileNotFoundError:
            exists = False
        if exists:
            if not item.replaceable:
                raise WriteError(f"{item.path} appeared while writing")
            backup = f".{name}.{secrets.token_hex(8)}.bak"
            os.rename(name, backup, src_dir_fd=fd, dst_dir_fd=fd)
            journal.append(("aside", dirs, name, backup))
            if not _ours(_read_marker(fd, backup, item.path), item):
                raise WriteError(f"{item.path} changed while writing; it is not generated from {item.origin_id}")
        try:
            os.link(item.tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except FileExistsError:
            raise WriteError(f"{item.path} appeared while writing") from None
        journal.append(("link", dirs, name))
        os.unlink(item.tmp, dir_fd=fd)
    finally:
        os.close(fd)


def _remove_stale(root: int, parts: list[str], origins: frozenset[str], journal: list) -> None:
    dirs, name = parts[:-1], parts[-1]
    fd = _walk(root, dirs)
    try:
        backup = f".{name}.{secrets.token_hex(8)}.bak"
        os.rename(name, backup, src_dir_fd=fd, dst_dir_fd=fd)
        journal.append(("aside", dirs, name, backup))
        mark = _read_marker(fd, backup, "/".join(parts))
        if mark is None or mark[0] not in origins:
            raise WriteError(f"{'/'.join(parts)} changed while writing; it is not a stale generated file")
    finally:
        os.close(fd)


def _create(dir_fd: int, name: str, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(name, flags, 0o644, dir_fd=dir_fd)
    try:
        os.fchmod(fd, 0o644)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    except BaseException:
        os.close(fd)
        os.unlink(name, dir_fd=dir_fd)
        raise
    os.close(fd)


def _in_dir(root: int, dirs: Sequence[str], action) -> None:
    try:
        fd = _walk(root, dirs)
    except (OSError, WriteError):
        return
    try:
        action(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _rollback(root: int, journal: list) -> None:
    """Undo ``journal`` newest first: unlink linked files, put backups back,
    remove temporary files and the directories this call made."""
    for op in reversed(journal):
        kind, dirs, name = op[0], op[1], op[2]
        if kind == "link":
            _in_dir(root, dirs, lambda fd, n=name: os.unlink(n, dir_fd=fd))
        elif kind == "aside":
            _in_dir(root, dirs, lambda fd, n=name, b=op[3]: os.rename(b, n, src_dir_fd=fd, dst_dir_fd=fd))
        elif kind == "temp":
            _in_dir(root, dirs, lambda fd, n=name: os.unlink(n, dir_fd=fd))
        elif kind == "mkdir":
            _in_dir(root, dirs, lambda fd, n=name: os.rmdir(n, dir_fd=fd))
    journal.clear()


def _commit(root: int, journal: list) -> None:
    """Success: delete the backups and any temporary file still there (best effort)."""
    for op in journal:
        if op[0] == "aside":
            _in_dir(root, op[1], lambda fd, b=op[3]: os.unlink(b, dir_fd=fd))
        elif op[0] == "temp":
            _in_dir(root, op[1], lambda fd, n=op[2]: os.unlink(n, dir_fd=fd))
    journal.clear()
