"""Changed-path guardrail (spec '가드레일 다섯 겹' 4(a), plan Task 17).

Before anything is built, the orchestrator's own change (and any change it is
about to build) may touch only the module test directories and
``.agentic-bbtg/manifest/``. Build settings (pom.xml, build.gradle, wrappers,
``.mvn/``), configuration and production code are refused; the pjacoco build
change goes only through the human-merged adoption PR.

:func:`check_changed_paths` compares the *stored trees* of two commits with
``git diff-tree -r -z -M -C`` (raw modes, rename and copy detection). It never
reads the working tree or the index, so an uncommitted file can neither hide
nor add a change. Git runs with the same hardening as :mod:`agentic_bbtg.collect`
(environment allowlist; no fsmonitor, hooks, external diff or textconv) and
with replace refs switched off, so a local ``refs/replace/`` cannot swap a tree.

A changed entry is refused for each of these reasons (``PathViolation.reason``):

``unsafe-path``
    A path git would store but a filesystem may read differently: not UTF-8,
    not NFC, a control, format (zero-width, bidi), private-use, unassigned or
    non-ASCII space character, NUL, a backslash, a colon, a leading ``/``, or
    an empty, ``.`` or ``..`` name. Nothing else is judged for such a path.
``git-metadata``
    A ``.git`` name (also ``.GIT``, ``.git.``, the NTFS short name ``git~1``),
    ``.gitattributes`` or ``.gitmodules`` anywhere.
``build-file``
    A build file anywhere (``pom.xml``, ``*.gradle``, ``*.gradle.kts``,
    ``gradle.properties``, ``mvnw``, ``gradlew``, ``build.xml``,
    ``libs.versions.toml``, ``gradle-wrapper.*``), anything under ``.mvn/``,
    ``gradle/wrapper/`` or ``buildSrc/``.
``production-source``
    Anything under a ``src/main/`` directory at any depth, so
    ``src/main/java/src/test/Evil.java`` cannot pass as a test directory.
``test-config``
    Test-wide runtime configuration: files a test framework or build plugin
    finds by name on the test classpath, each of which changes every test of
    the module (a JUnit ``PostDiscoveryFilter`` drops tests, an autodetected
    extension turns failures green, a listener switch or ``jacoco-agent``
    setting turns coverage off). A name list cannot keep up with every
    framework, so the rule is structural first. Under the first ``src/test``
    of a path: any file directly in ``src/test/resources/`` (the classpath
    root) or anywhere under ``src/test/resources/config/``; any file other than
    a ``.java``/``.kt`` source directly in another ``src/test/<dir>/`` root;
    any ``*.groovy`` or ``*.kts`` script (the generator writes Java). And by
    name at any depth: anything under a ``META-INF/`` or
    ``mockito-extensions/`` directory; ``module-info.java``;
    ``junit*.properties`` and ``junit-platform*``; ``surefire*``,
    ``failsafe*``, ``jacoco*`` and ``pjacoco*`` ``.properties``/``.xml``;
    ``testcontainers*.properties``; ``simplelogger.properties``;
    ``application*`` and ``bootstrap*`` ``.properties``/``.yml``/``.yaml``;
    ``logback*.groovy``; ``log4j2-test.*`` and ``log4j2.*``;
    ``cucumber.properties``; ``archunit*.properties``/``.txt``;
    ``SpockConfig.groovy``; ``kotest.properties``; ``allure.properties``;
    ``*.factories``. ``logback*.xml`` and other ``junit*.xml`` are only read
    from the classpath root, so the structural rule covers them and test data
    with such names may sit in a subfolder. Names are folded like build files.
    Generated test data must live in subfolders of ``src/test/resources``
    (``sql/``, ``wiremock/mappings/``, ``wiremock/__files/``, ``mappings/``,
    ``__files/``, ``data/``, ``fixtures/`` ...) and generated tests in
    packages; if a template ever needs one of the refused files, allow that
    exact path, not the class.
``symlink`` / ``gitlink``
    Mode 120000 or 160000 on either side of the change: a symbolic link or a
    submodule pointer added, changed, retargeted or removed, inside the allowed
    directories too.
``executable``
    The new side is mode 100755 (the bit added, or an executable file changed).
``bad-mode``
    Any other mode.
``outside-allowed``
    No allowed glob matches. Matching is exact and case-sensitive; ``detail``
    says when only a case-variant would match (``SRC/Test/...``). A glob with
    a ``src/test`` part (the default ``**/src/test/**``) counts only for a
    real module test directory: the directory holding the path's first
    ``src/test`` must not lie under a dot directory (``.claude/``, ``.kiro/``,
    ``.github/`` ...) or a non-module root (``docs/``, ``node_modules/``,
    ``target/`` ...), and must hold a regular-file ``pom.xml``,
    ``build.gradle`` or ``build.gradle.kts`` in ``head``'s tree (the repo root
    for ``src/test/...``). ``detail`` then says why it is not a module. A
    Gradle subproject configured only from its parent has no build file of its
    own and is refused (fail-closed).

The first six checks hold whatever ``allowed_globs`` says, so a glob mistake
such as ``**`` still refuses build files, git metadata, production sources,
test configuration, links and executables. Names are compared for the first
four after NFKC,
case folding and dropping trailing dots and spaces, so ``POM.XML``,
``pom.xml.`` and fullwidth ``ｐｏｍ.xml`` are build files too.

A rename or copy is judged on both its old and its new path; a deletion on its
old path, like any other change. Bad arguments and git failures raise
:class:`PathCheckError`: no result is ever "ok" by default.

What the caller must guarantee (the check sees only the two commits' trees):

* ``base`` and ``head`` are full object ids (40 or 64 lowercase hex digits)
  of commits; revision syntax (``HEAD``, ref names, ``@{...}``, ``:/text``,
  short ids) is refused. ``base`` is the commit the orchestrator started
  from, never a commit it or the agent made.
* The build that follows uses exactly ``head``'s tree: build from a fresh,
  clean checkout (or ``git archive``) of the checked ``head``, never from a
  work tree that already held files, and never write generated files through
  a pre-existing symbolic link (a path component that is a link in the work
  tree would let a write land outside the checked paths). A "ok" result says
  nothing about any other tree.
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from agentic_bbtg.collect import GIT_SAFE, git_env
from agentic_bbtg.context.digest import check_glob, glob_matches

DEFAULT_ALLOWED_GLOBS = ("**/src/test/**", ".agentic-bbtg/manifest/**")

BUILD_NAMES = frozenset({
    "pom.xml", "build.xml", "gradle.properties", "libs.versions.toml",
    "mvnw", "mvnw.cmd", "gradlew", "gradlew.bat",
    "gradle-wrapper.properties", "gradle-wrapper.jar",
})
BUILD_SUFFIXES = (".gradle", ".gradle.kts")
BUILD_DIRS = frozenset({".mvn", "buildsrc"})
GIT_NAMES = frozenset({".git", "git~1", ".gitattributes", ".gitmodules"})
SAFE_MODES = frozenset({"100644", "100755"})
# Test-wide configuration (compared as _key of the file name / directory names).
TEST_CONFIG_DIRS = frozenset({"meta-inf", "mockito-extensions"})
# Refused by name at any depth. Names that are only read from the classpath
# root (logback*.xml, junit-*.xml other than junit-platform*) are left to the
# classpath-root rule below, so test data with such names may sit in a subfolder.
TEST_CONFIG_PATTERNS = (
    "module-info.java", "simplelogger.properties", "testcontainers*.properties",
    "junit*.properties", "junit-platform*",
    *(f"{tool}*.{ext}" for tool in ("surefire", "failsafe", "jacoco", "pjacoco")
      for ext in ("properties", "xml")),
    *(f"{stem}*.{ext}" for stem in ("application", "bootstrap")
      for ext in ("properties", "yml", "yaml")),
    "logback*.groovy", "log4j2-test.*", "log4j2.*",
    "cucumber.properties", "archunit*.properties", "archunit*.txt", "spockconfig.groovy",
    "kotest.properties", "allure.properties", "*.factories",
)
# Under src/test: script sources the generator never writes (it writes Java).
TEST_SCRIPT_SUFFIXES = (".groovy", ".kts")
# Sources allowed directly in a src/test/<dir>/ root (the default package).
TEST_SOURCE_SUFFIXES = (".java", ".kt")
# Directories a src/test below which is never a module's test directory.
NON_MODULE_DIRS = frozenset({"docs", "doc", "node_modules", "bower_components", "vendor",
                             "third_party", "target", "build", "out"})
MODULE_BUILD_FILES = ("pom.xml", "build.gradle", "build.gradle.kts")
_FULL_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


class PathCheckError(ValueError):
    """The change cannot be judged (bad argument, unknown revision, git failure)."""


@dataclass(frozen=True, order=True)
class PathViolation:
    """One refused changed path. ``path`` is printable: bytes that are not UTF-8
    show as ``\\xNN``, unprintable characters as ``\\uNNNN``."""

    path: str
    reason: str
    status: str  # git's status letter: A, M, D, T, R or C
    detail: str = ""


@dataclass(frozen=True)
class PathCheck:
    ok: bool
    violations: tuple[PathViolation, ...]

    def __post_init__(self) -> None:
        if self.ok != (not self.violations):
            raise ValueError("PathCheck: ok must be true exactly when there are no violations")


# ------------------------------------------------------------------------ git

def _git(repo: Path, *args: str) -> bytes:
    env = {**git_env(), "GIT_NO_REPLACE_OBJECTS": "1"}
    try:
        res = subprocess.run(["git", "--no-replace-objects", *GIT_SAFE, "-C", str(repo), *args],
                             capture_output=True, env=env)
    except OSError as exc:
        raise PathCheckError(f"git {args[0]}: {exc}") from None
    if res.returncode != 0:
        raise PathCheckError(f"git {args[0]} failed: {res.stderr.decode(errors='replace').strip()}")
    return res.stdout


def _commit(repo: Path, rev: object, what: str) -> str:
    """``rev`` itself when it is the full id of a commit in ``repo``."""
    if not isinstance(rev, str) or _FULL_ID.fullmatch(rev) is None:
        raise PathCheckError(f"{what}: not a full commit id (40 or 64 lowercase hex): {rev!r}")
    try:
        kind = _git(repo, "cat-file", "-t", rev).decode().strip()
    except PathCheckError:
        raise PathCheckError(f"{what}: no such commit in {repo}: {rev!r}") from None
    if kind != "commit":
        raise PathCheckError(f"{what}: {rev} is a {kind}, not a commit")
    return rev


def _module_dirs(repo: Path, commit: str) -> frozenset[str]:
    """Directories of ``commit``'s tree holding a regular-file module build file
    (``""`` for the root)."""
    raw = _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit)
    out = set()
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        mode = meta.split(b" ", 1)[0].decode("ascii", "replace")
        try:
            text = path.decode("utf-8")
        except UnicodeDecodeError:
            continue
        parent, _, name = text.rpartition("/")
        if name in MODULE_BUILD_FILES and mode in SAFE_MODES:
            out.add(parent)
    return frozenset(out)


@dataclass(frozen=True)
class _Entry:
    old_mode: str
    new_mode: str
    status: str
    old_path: bytes | None  # None for an addition
    new_path: bytes | None  # None for a deletion


def _entries(raw: bytes) -> list[_Entry]:
    """Parse ``diff-tree -r -z`` raw output (``:om nm os ns S\\0path\\0[path\\0]``)."""
    fields = raw.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    out, i = [], 0
    while i < len(fields):
        head = fields[i].decode("ascii", "replace").split()
        if len(head) != 5 or not head[0].startswith(":"):
            raise PathCheckError(f"git diff-tree: unexpected record {fields[i]!r}")
        old_mode, new_mode, _old_sha, _new_sha, status = head
        old_mode, letter = old_mode[1:], status[:1]
        paths = 2 if letter in "RC" else 1
        names = fields[i + 1:i + 1 + paths]
        if len(names) != paths:
            raise PathCheckError("git diff-tree: record without its path")
        i += 1 + paths
        if letter in "RC":
            out.append(_Entry(old_mode, new_mode, letter, names[0], names[1]))
        elif letter == "A":
            out.append(_Entry(old_mode, new_mode, letter, None, names[0]))
        elif letter == "D":
            out.append(_Entry(old_mode, new_mode, letter, names[0], None))
        elif letter in "MT":
            out.append(_Entry(old_mode, new_mode, letter, names[0], names[0]))
        else:  # U (unmerged) or X (unknown) cannot come from two trees: refuse to guess
            raise PathCheckError(f"git diff-tree: unexpected status {status!r}")
    return out


# ---------------------------------------------------------------- path rules

def _show(raw: bytes) -> str:
    text = raw.decode("utf-8", "backslashreplace")
    return "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in text)


def _path_problem(raw: bytes) -> str | None:
    """Why ``raw`` is not a plain relative path, or None when it is."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "not UTF-8"
    if not text:
        return "empty path"
    if unicodedata.normalize("NFC", text) != text:
        return "not in Unicode NFC form"
    for c in text:
        cat = unicodedata.category(c)
        if cat in _BAD_CATEGORIES or (cat == "Zs" and c != " "):
            return f"character U+{ord(c):04X} ({cat})"
    if "\\" in text:
        return "backslash"
    if ":" in text:
        return "colon"
    if text.startswith("/"):
        return "absolute path"
    if any(name in ("", ".", "..") for name in text.split("/")):
        return "empty, '.' or '..' name"
    return None


def _key(name: str) -> str:
    """A name as case-insensitive, compatibility-folding filesystems may see it."""
    return unicodedata.normalize("NFKC", name).casefold().rstrip(" .")


def _fixed_reasons(names: Sequence[str]) -> list[tuple[str, str]]:
    """Reasons that hold whatever the allowed globs say."""
    keys = [_key(n) for n in names]
    out = []
    if any(k in GIT_NAMES for k in keys):
        out.append(("git-metadata", ""))
    base = keys[-1]
    if (base in BUILD_NAMES or base.endswith(BUILD_SUFFIXES)
            or any(k in BUILD_DIRS for k in keys[:-1])
            or any(a == "gradle" and b == "wrapper" for a, b in zip(keys, keys[1:-1]))):
        out.append(("build-file", ""))
    if any(a == "src" and b == "main" for a, b in zip(keys, keys[1:-1])):
        out.append(("production-source", ""))
    if (any(k in TEST_CONFIG_DIRS for k in keys[:-1])
            or any(fnmatch.fnmatchcase(base, p) for p in TEST_CONFIG_PATTERNS)):
        out.append(("test-config", ""))
    else:
        detail = _classpath_root_problem(keys)
        if detail is not None:
            out.append(("test-config", detail))
    return out


def _classpath_root_problem(keys: Sequence[str]) -> str | None:
    """Why a file under the first ``src/test`` of ``keys`` (folded names) sits
    where a test framework may find it by name, or None.

    Generated test data lives in subfolders of ``src/test/resources`` (``sql/``,
    ``wiremock/mappings/``, ``wiremock/__files/``, ``mappings/``, ``__files/``,
    ``data/``, ``fixtures/`` ...) and generated tests in packages, so files at a
    classpath root are never generated output.
    """
    for i in range(len(keys) - 1):
        if keys[i] == "src" and keys[i + 1] == "test":
            rest = keys[i + 2:]
            break
    else:
        return None
    if keys[-1].endswith(TEST_SCRIPT_SUFFIXES):
        return "Groovy or Kotlin script under src/test (only Java/Kotlin sources are generated)"
    if len(rest) < 2:
        return None
    if rest[0] == "resources":
        if len(rest) == 2:
            return "file in the test resources root (classpath root); put test data in a subfolder"
        if rest[1] == "config":
            return "file under the test resources config/ directory (read as configuration)"
        return None
    if len(rest) == 2 and not keys[-1].endswith(TEST_SOURCE_SUFFIXES):
        return f"non-source file in a test source root (src/test/{rest[0]}/)"
    return None


def _is_test_glob(glob: str) -> bool:
    segs = glob.split("/")
    return any(a == "src" and b == "test" for a, b in zip(segs, segs[1:]))


def _not_a_module(names: Sequence[str], modules: frozenset[str]) -> str | None:
    """Why the first ``src/test`` of ``names`` is not a module test directory."""
    for i in range(len(names) - 1):
        if names[i] == "src" and names[i + 1] == "test":
            prefix = names[:i]
            break
    else:
        return "no src/test directory"
    where = "/".join(prefix) or "."
    for name in prefix:
        if name.startswith("."):
            return f"not a module: dot directory {name!r} above src/test ({where})"
        if _key(name) in NON_MODULE_DIRS:
            return f"not a module: {name!r} is not a module root ({where})"
    if "/".join(prefix) not in modules:
        return f"not a module: no pom.xml or build.gradle(.kts) in {where}"
    return None


def _allowed(text: str, globs: Sequence[str], module_problem) -> tuple[bool, str]:
    """(allowed, detail): a src/test glob counts only for a real module."""
    detail = ""
    for g in globs:
        if not glob_matches(g, text):
            continue
        if not _is_test_glob(g):
            return True, ""
        problem = module_problem()
        if problem is None:
            return True, ""
        detail = problem
    return False, detail


def _path_reasons(raw: bytes, globs: Sequence[str], folded_globs: Sequence[str],
                  modules) -> list[tuple[str, str]]:
    problem = _path_problem(raw)
    if problem is not None:
        return [("unsafe-path", problem)]
    text = raw.decode("utf-8")
    names = text.split("/")
    out = _fixed_reasons(names)
    ok, detail = _allowed(text, globs, lambda: _not_a_module(names, modules()))
    if not ok:
        if not detail:
            folded = posixpath.join(*(_key(n) for n in names))
            if any(glob_matches(g, folded) for g in folded_globs):
                detail = "a case-variant of an allowed path"
        out.append(("outside-allowed", detail))
    return out


def _mode_reasons(entry: _Entry) -> list[tuple[str, str]]:
    modes = [m for m in (entry.old_mode, entry.new_mode) if m != "000000"]
    out = []
    if "120000" in modes:
        out.append(("symlink", f"mode {entry.old_mode} -> {entry.new_mode}"))
    if "160000" in modes:
        out.append(("gitlink", f"mode {entry.old_mode} -> {entry.new_mode}"))
    if entry.new_mode == "100755":
        out.append(("executable", f"mode {entry.old_mode} -> {entry.new_mode}"))
    if any(m not in SAFE_MODES | {"120000", "160000"} for m in modes):
        out.append(("bad-mode", f"mode {entry.old_mode} -> {entry.new_mode}"))
    return out


def _check_globs(allowed_globs: object) -> tuple[str, ...]:
    if isinstance(allowed_globs, (str, bytes)) or not isinstance(allowed_globs, Iterable):
        raise PathCheckError(f"allowed_globs: a list of globs, not {allowed_globs!r}")
    globs = tuple(allowed_globs)
    for g in globs:
        try:
            check_glob(g)
        except ValueError as exc:
            raise PathCheckError(f"allowed_globs: {exc}") from None
    return globs


# -------------------------------------------------------------------- check

def check_changed_paths(repo: Path | str, base: str, head: str,
                        allowed_globs: Iterable[str] = DEFAULT_ALLOWED_GLOBS) -> PathCheck:
    """Judge every path that differs between the trees of ``base`` and ``head``
    (full commit ids; see the module docstring for what the caller guarantees).

    ``allowed_globs`` replaces the default allowed globs (``*`` stays inside one
    name, ``**`` spans whole names; see :mod:`agentic_bbtg.context.digest`).
    Returns :class:`PathCheck`; raises :class:`PathCheckError` when it cannot judge.
    """
    globs = _check_globs(allowed_globs)
    folded_globs = tuple(g.casefold() for g in globs)
    repo = Path(repo)
    base_sha = _commit(repo, base, "base")
    head_sha = _commit(repo, head, "head")
    raw = _git(repo, "diff-tree", "-r", "-z", "--raw", "-M", "-C", "--no-ext-diff",
               "--no-textconv", base_sha, head_sha)
    cache: list[frozenset[str]] = []

    def modules() -> frozenset[str]:
        if not cache:
            cache.append(_module_dirs(repo, head_sha))
        return cache[0]

    found: set[PathViolation] = set()
    for entry in _entries(raw):
        shown = _show(entry.new_path if entry.new_path is not None else entry.old_path)
        for reason, detail in _mode_reasons(entry):
            found.add(PathViolation(shown, reason, entry.status, detail))
        for path in {p for p in (entry.old_path, entry.new_path) if p is not None}:
            for reason, detail in _path_reasons(path, globs, folded_globs, modules):
                found.add(PathViolation(_show(path), reason, entry.status, detail))
    violations = tuple(sorted(found))
    return PathCheck(ok=not violations, violations=violations)
