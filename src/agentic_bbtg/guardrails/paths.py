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
    says when only a case-variant would match (``SRC/Test/...``).

The first five checks hold whatever ``allowed_globs`` says, so a glob mistake
such as ``**`` still refuses build files, git metadata, production sources,
links and executables. Names are compared for the first three after NFKC,
case folding and dropping trailing dots and spaces, so ``POM.XML``,
``pom.xml.`` and fullwidth ``ｐｏｍ.xml`` are build files too.

A rename or copy is judged on both its old and its new path; a deletion on its
old path, like any other change. Bad arguments and git failures raise
:class:`PathCheckError`: no result is ever "ok" by default.
"""

from __future__ import annotations

import posixpath
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from agentic_bbtg.collect import _GIT_SAFE, _git_env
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
    env = {**_git_env(), "GIT_NO_REPLACE_OBJECTS": "1"}
    try:
        res = subprocess.run(["git", "--no-replace-objects", *_GIT_SAFE, "-C", str(repo), *args],
                             capture_output=True, env=env)
    except OSError as exc:
        raise PathCheckError(f"git {args[0]}: {exc}") from None
    if res.returncode != 0:
        raise PathCheckError(f"git {args[0]} failed: {res.stderr.decode(errors='replace').strip()}")
    return res.stdout


def _commit(repo: Path, rev: object, what: str) -> str:
    if not isinstance(rev, str) or not rev or rev.startswith("-"):
        raise PathCheckError(f"{what}: not a revision: {rev!r}")
    try:
        return _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options",
                    f"{rev}^{{commit}}").decode().strip()
    except PathCheckError:
        raise PathCheckError(f"{what}: no such commit in {repo}: {rev!r}") from None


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
    return out


def _allowed(text: str, globs: Sequence[str]) -> bool:
    return any(glob_matches(g, text) for g in globs)


def _path_reasons(raw: bytes, globs: Sequence[str], folded_globs: Sequence[str]) -> list[tuple[str, str]]:
    problem = _path_problem(raw)
    if problem is not None:
        return [("unsafe-path", problem)]
    text = raw.decode("utf-8")
    out = _fixed_reasons(text.split("/"))
    if not _allowed(text, globs):
        folded = posixpath.join(*(_key(n) for n in text.split("/")))
        detail = "a case-variant of an allowed path" if _allowed(folded, folded_globs) else ""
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
    """Judge every path that differs between the trees of ``base`` and ``head``.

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
    found: set[PathViolation] = set()
    for entry in _entries(raw):
        shown = _show(entry.new_path if entry.new_path is not None else entry.old_path)
        for reason, detail in _mode_reasons(entry):
            found.add(PathViolation(shown, reason, entry.status, detail))
        for path in {p for p in (entry.old_path, entry.new_path) if p is not None}:
            for reason, detail in _path_reasons(path, globs, folded_globs):
                found.add(PathViolation(_show(path), reason, entry.status, detail))
    violations = tuple(sorted(found))
    return PathCheck(ok=not violations, violations=violations)
