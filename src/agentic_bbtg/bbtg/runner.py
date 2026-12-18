"""Run bbtg analysis scripts from an external bbtg checkout (spec 'bbtg', 0단계 10번).

bbtg is a separate repository used as an external dependency: the orchestrator
never copies its source. The org policy names a checkout (``bbtg.home``) and
pins it by commit (``bbtg.expected_commit``, checked with ``git rev-parse HEAD``;
a checkout with uncommitted changes fails unless ``bbtg.on_dirty: warn``) and,
as a secondary check, by version (``bbtg.expected_version``, the ``version``
field of the checkout's ``.claude-plugin/plugin.json``).

:func:`run` starts one tool of the fixed allow list :data:`TOOLS`. bbtg's tools
resolve their inputs and outputs against the working directory, and run from a
repository root they read another module's configuration (0단계 10번, 16-1); so
they run from the module directory.

- **Paths.** ``module_dir``, ``out_dir`` and ``bbtg.home`` are resolved (all
  links followed) before anything runs. ``module_dir`` and ``out_dir`` may
  neither lie inside ``bbtg.home`` nor contain it, and ``out_dir`` may neither
  lie inside the module nor contain it.
  A link or special file anywhere under the module's ``.bbtg`` (or ``.bbtg``
  itself as a link) is refused before the run, and a run that leaves ``.bbtg``
  as a link fails.
- **Read-only view.** Tools that only read the module run in a temporary copy of
  it (regular files and directories only; links, special files and ``.git`` are
  left out), so the module itself is not written. A tool with ``view=False``
  would run in place; every tool of :data:`TOOLS` runs in a view. Either way
  every change outside ``.bbtg`` is listed in ``tree_changes``, and after a view
  run the real module is checked as well.
- **Arguments.** argv is built only from each tool's allow list of full option
  names (:attr:`Tool.options`), as ``--name=value``: an option that is not on the
  list, including a partial name that argparse would expand, is refused. The
  list holds only the options the orchestrator passes; no output path can be
  given (the tools write under ``.bbtg`` and to stdout, which the wrapper
  collects). A path value must be relative, without a ``..`` segment, and is
  resolved with ``os.path.realpath`` (links followed on the real filesystem)
  against the directory the tool runs in, once before the run against the
  module and again after the view is made against the view; it must stay
  inside that directory.
- **Interpreter.** ``bbtg.python`` (absolute) or the orchestrator's own Python,
  with ``-E -B -X utf8``. The tool's own directory is the script directory, so a
  file in the module cannot shadow a module.
- **Environment.** An allow list (``PATH``, ``HOME``, locale, ``TZ``,
  ``TMPDIR``, user names), as for git (:func:`collect.git_env`), plus
  ``extra_env`` from the caller (e.g. the run's sidecar ``DOCKER_HOST``).
  :func:`guardrails.credentials.assert_no_credentials` refuses credential-looking
  names and values; ``PYTHON*``, ``LD_*``, ``DYLD_*`` and ``GIT_*`` are refused.
- **Time.** ``timeout_sec`` (default ``bbtg.timeout_sec``). The tool runs in its
  own process group; on timeout the group gets SIGTERM, then SIGKILL after
  :data:`KILL_GRACE_SEC`.
- **Outputs.** stdout and stderr go to ``out_dir/stdout.txt`` and
  ``stderr.txt``. Files the tool created or changed under ``.bbtg/`` are
  collected into ``out_dir/bbtg/``; links and special files are not collected
  (``skipped``). For tools that should only read the module any change outside
  ``.bbtg`` fails the run (:class:`BbtgTreeModified`); so does a change of the
  bbtg checkout's ``git status`` during any run.
- **Manifest.** ``out_dir/bbtg-run.json`` (schema ``bbtg-run``). For the four
  analysis tools it holds the material of a context-store entry (spec '맥락 저장과
  재사용'): item ``bbtg-<tool>`` (or ``item``), producer
  ``bbtg/<tool>@<version>+<commit12>#<key>``, where ``key`` digests the tool
  name, its arguments, the content the tool reads (the view as made, or the
  module in place) and the bbtg commit, plus the content of every changed file
  of a dirty checkout (:func:`context_key`), so another argument, module
  content or checkout never hits this run's entry.

``run`` raises :class:`BbtgError` before starting anything when the tool, the
checkout, the arguments, the environment or the directories are not
acceptable, and (with ``check=True``) :class:`BbtgRunFailed` after a non-zero
exit or a timeout; once the tool has started the manifest is written either way.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from agentic_bbtg import schemas
from agentic_bbtg.collect import GIT_SAFE, git_env
from agentic_bbtg.guardrails.credentials import (CredentialLeak, assert_no_credentials,
                                                 is_credential_name)

PLUGIN_JSON = ".claude-plugin/plugin.json"
LIBRARY_DIR = "skills/common_lib"   # imported by the tools; not a tool itself
MANIFEST_NAME = "bbtg-run.json"
KILL_GRACE_SEC = 5.0
MISMATCH_MODES = ("fail", "warn")

_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "USER",
             "LOGNAME", "SYSTEMROOT")
_ENV_DENY_PREFIX = ("PYTHON", "LD_", "DYLD_", "GIT_")
_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+.][0-9A-Za-z.+-]*)?$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_ITEM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")

# Option kinds: an input path (relative, inside the directory the tool runs in),
# a value that is not a path, a flag without a value. There is no output-path
# kind: the tools write under .bbtg and to stdout, which the wrapper collects.
PATH, VALUE, FLAG = "path", "value", "flag"


@dataclass(frozen=True)
class Tool:
    """One bbtg tool: its entry script (relative to ``bbtg.home``) and how it is run.

    ``options``: the only options passed, by full name, with their kind.
    ``context_inputs``: globs
    (relative to the module) whose change makes the output stale; None for tools
    whose output is a run result. ``writes_tree``: the tool builds or runs the
    module, so changes outside ``.bbtg`` are expected. ``view``: run in a
    temporary copy of the module (False: in place).
    """

    script: str
    options: Mapping[str, str] = field(default_factory=dict)
    context_inputs: tuple[str, ...] | None = None
    writes_tree: bool = False
    view: bool = True


_SOURCES = ("src/main/**",)
_BUILD = ("pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
          "settings.gradle.kts", "gradle.properties")

# Entry points of bbtg main v1.1.6 (83ea6fd) and only the options the
# orchestrator passes (REST generation: endpoints, dependencies, external calls,
# stack, auth). Add an option or a tool when a caller needs it. Paths and option
# names only: no bbtg code lives in this repository.
TOOLS: Mapping[str, Tool] = {
    "dependency-map": Tool(
        "skills/dependency-map/cli.py", {"--file": PATH, "--method": VALUE},
        context_inputs=_SOURCES),
    "find-external-calls": Tool(
        "skills/find-external-calls/cli.py",
        {"--file": PATH, "--method": VALUE, "--include-di-analysis": FLAG},
        context_inputs=_SOURCES),
    "inspect-stack": Tool(
        "skills/inspect-stack/cli.py", {"--path": PATH},
        context_inputs=_BUILD + ("src/main/resources/**", "docker/**", "Dockerfile",
                                 "docker-compose.yml", "docker-compose.yaml",
                                 "compose.yml", "compose.yaml")),
    "inspect-auth": Tool(
        "skills/inspect-auth/cli.py", {"--src-root": PATH, "--endpoint": VALUE},
        context_inputs=_SOURCES + ("docker/init-db/**", "db/**")),
}


class BbtgError(Exception):
    """bbtg cannot be run as asked (configuration, checkout, arguments); or see subclasses."""


class BbtgRunFailed(BbtgError):
    """The tool ran and failed: non-zero exit, timeout, or a forbidden change."""

    def __init__(self, message: str, manifest_path: Path, status: str):
        super().__init__(message)
        self.manifest_path = manifest_path
        self.status = status


class BbtgTreeModified(BbtgRunFailed):
    """A read-only tool changed the module outside ``.bbtg``, or a tool changed the
    bbtg checkout or left ``.bbtg`` as a link."""


@dataclass(frozen=True)
class BbtgSettings:
    """The ``bbtg`` section of the configuration (org policy only)."""

    home: Path | None
    expected_version: str = ""
    on_version_mismatch: str = "fail"
    timeout_sec: float = 600
    python: str = ""
    expected_commit: str = ""
    on_dirty: str = "fail"

    @classmethod
    def from_config(cls, cfg: Any) -> "BbtgSettings":
        values = cfg if isinstance(cfg, Mapping) else getattr(cfg, "values", None)
        if not isinstance(values, Mapping):
            raise BbtgError("bbtg settings need the loaded configuration")
        c = dict(values.get("bbtg") or {})
        home = c.get("home") or ""
        if not isinstance(home, str):
            raise BbtgError("bbtg.home must be a path")
        expected = c.get("expected_version") or ""
        if not isinstance(expected, str) or (expected and not _VERSION.fullmatch(expected)):
            raise BbtgError(f"bbtg.expected_version is not a version: {str(expected)[:40]!r}")
        commit = c.get("expected_commit") or ""
        if not isinstance(commit, str) or (commit and not _COMMIT.fullmatch(commit)):
            raise BbtgError("bbtg.expected_commit must be a full 40-character commit sha "
                            f"in lower case: {str(commit)[:44]!r}")
        modes = {}
        for key in ("on_version_mismatch", "on_dirty"):
            modes[key] = c.get(key, "fail")
            if modes[key] not in MISMATCH_MODES:
                raise BbtgError(f"bbtg.{key} must be fail or warn: {str(modes[key])[:20]!r}")
        timeout = c.get("timeout_sec", 600)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise BbtgError("bbtg.timeout_sec must be a positive number")
        python = c.get("python") or ""
        if not isinstance(python, str) or (python and not os.path.isabs(python)):
            raise BbtgError("bbtg.python must be an absolute path (or empty)")
        return cls(home=Path(home) if home else None, expected_version=expected,
                   on_version_mismatch=modes["on_version_mismatch"], timeout_sec=timeout,
                   python=python, expected_commit=commit, on_dirty=modes["on_dirty"])


@dataclass(frozen=True)
class Checkout:
    """A checked bbtg checkout: resolved home, version, HEAD ("" if not a git checkout)."""

    home: Path
    version: str
    commit: str
    dirty: bool
    status: bytes          # ``git status --porcelain`` output (empty if not git)
    warnings: tuple[str, ...]
    dirty_digest: str = ""  # digest of the status and every changed file's content


# ------------------------------------------------------------------ checkout


def checkout_version(home: Path | str) -> str:
    """The ``version`` field of ``<home>/.claude-plugin/plugin.json``; BbtgError if unusable."""
    path = Path(home) / PLUGIN_JSON
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise BbtgError(f"bbtg checkout has no {PLUGIN_JSON}; cannot tell its version") from None
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise BbtgError(f"cannot read the bbtg version from {PLUGIN_JSON}: {exc}") from None
    version = doc.get("version") if isinstance(doc, dict) else None
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise BbtgError(f"{PLUGIN_JSON} has no usable version field")
    return version


def _git_out(home: Path, *args: str) -> bytes | None:
    try:
        res = subprocess.run(["git", *GIT_SAFE, "-C", str(home), *args], capture_output=True,
                             env=git_env(), stdin=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def checkout_commit(home: Path | str) -> str:
    """HEAD of the checkout at ``home`` (``git rev-parse HEAD``); "" if it is not a
    git checkout of its own."""
    home = Path(home)
    if not (home / ".git").exists():
        return ""
    out = _git_out(home, "rev-parse", "--verify", "HEAD")
    commit = out.decode(errors="replace").strip() if out is not None else ""
    return commit if _COMMIT.fullmatch(commit) else ""


def _git_status(home: Path) -> bytes:
    out = _git_out(home, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                   "--ignored=no")
    if out is None:
        raise BbtgError("cannot read the git status of the bbtg checkout")
    return out


def _status_paths(status: bytes) -> list[bytes]:
    """Paths named by ``git status --porcelain=v1 -z`` (both sides of a rename)."""
    tokens = status.split(b"\0")
    paths = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        i += 1
        if len(t) < 4:
            continue
        paths.append(t[3:])
        if t[:1] in (b"R", b"C") and i < len(tokens):
            paths.append(tokens[i])
            i += 1
    return paths


def _dirty_digest(home: Path, status: bytes) -> str:
    """sha256 over the status and the content of every path it names (links not
    followed), so two different edits of the same files differ."""
    if not status:
        return ""
    h = hashlib.sha256(status)
    for rel in sorted(set(_status_paths(status))):
        full = os.path.join(os.fsencode(home), rel)
        try:
            mode = os.lstat(full).st_mode
        except FileNotFoundError:
            kind, digest = b"missing", b""
        else:
            if stat.S_ISREG(mode):
                kind, digest = b"f", _sha(Path(os.fsdecode(full)))[0].encode()
            elif stat.S_ISLNK(mode):
                kind, digest = b"l", os.readlink(full)
            elif stat.S_ISDIR(mode):
                kind, digest = b"d", _tree_digest(Path(os.fsdecode(full))).encode()
            else:
                kind, digest = b"s", b""
        h.update(rel + b"\0" + kind + b"\0" + digest + b"\n")
    return h.hexdigest()


def _checkout_state(home: Path) -> tuple[bytes, str]:
    status = _git_status(home)
    return status, _dirty_digest(home, status)


def _home(settings: BbtgSettings) -> Path:
    if settings.home is None or not settings.home.is_absolute():
        raise BbtgError("bbtg.home must be the absolute path of a bbtg checkout")
    home = _real(settings.home)
    if not home.is_dir():
        raise BbtgError(f"bbtg.home is not a directory: {settings.home}")
    if not (home / LIBRARY_DIR).is_dir():
        raise BbtgError(f"bbtg checkout has no {LIBRARY_DIR} (the tools' library)")
    return home


def check_checkout(settings: BbtgSettings) -> Checkout:
    """Resolve ``bbtg.home`` and check its commit, cleanliness and version."""
    home = _home(settings)
    version = checkout_version(home)
    warnings: list[str] = []

    def mismatch(msg: str) -> None:
        if settings.on_version_mismatch == "fail":
            raise BbtgError(msg)
        warnings.append(msg)

    commit = checkout_commit(home)
    if settings.expected_commit:
        if not commit:
            raise BbtgError("bbtg.home is not a git checkout (or has no HEAD); "
                            "cannot check bbtg.expected_commit")
        if commit != settings.expected_commit:
            mismatch(f"bbtg checkout is at commit {commit}, bbtg.expected_commit is "
                     f"{settings.expected_commit}")
    else:
        warnings.append("bbtg.expected_commit is not set; running bbtg "
                        f"{commit or '(not a git checkout)'} unpinned")
    status, digest = _checkout_state(home) if commit else (b"", "")
    if status:
        msg = "bbtg checkout has uncommitted changes (git status is not clean)"
        if settings.on_dirty == "fail":
            raise BbtgError(msg)
        warnings.append(msg)
    if not settings.expected_version:
        warnings.append(f"bbtg.expected_version is not set; version {version} unchecked")
    elif version != settings.expected_version:
        mismatch(f"bbtg checkout is version {version}, bbtg.expected_version is "
                 f"{settings.expected_version}")
    return Checkout(home, version, commit, bool(status), status, tuple(warnings), digest)


def _script(home: Path, name: str, tool: Tool) -> Path:
    path = home / tool.script
    try:
        resolved = path.resolve(strict=True)
    except (FileNotFoundError, RuntimeError):
        raise BbtgError(f"{name}: the bbtg checkout has no {tool.script}") from None
    if not resolved.is_relative_to(home):
        raise BbtgError(f"{name}: {tool.script} points outside bbtg.home")
    if not resolved.is_file():
        raise BbtgError(f"{name}: {tool.script} is not a file")
    return resolved


# ------------------------------------------------------------------ paths


def _real(p: Path | str) -> Path:
    """All links followed on the real filesystem (``..`` is not collapsed as text
    first). A relative ``p`` is taken from the current directory."""
    return Path(os.path.realpath(p))


def _inside(p: Path, root: Path) -> bool:
    return p == root or p.is_relative_to(root)


def _overlaps(a: Path, b: Path) -> bool:
    return _inside(a, b) or _inside(b, a)


def _given(p: Path | str) -> Path:
    """``p`` made absolute without collapsing ``..`` as text."""
    return Path(os.path.join(os.getcwd(), p))


def _module(module_dir: Path | str, home: Path) -> Path:
    raw = _given(module_dir)
    if raw.is_symlink() or not raw.is_dir():
        raise BbtgError(f"module_dir is not a directory: {raw}")
    module = _real(raw)
    if _overlaps(module, home):
        raise BbtgError(f"module_dir must not overlap bbtg.home: {module}")
    return module


def _out_dir(out_dir: Path | str, module: Path, home: Path) -> Path:
    raw = _given(out_dir)
    if raw.is_symlink():
        raise BbtgError(f"out_dir must be a new or empty directory, not a link: {raw}")
    out = _real(raw)
    for root, what in ((module, "module_dir"), (home, "bbtg.home")):
        if _overlaps(out, root):
            raise BbtgError(f"out_dir must be outside {what} and not contain it: {out}")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise BbtgError(f"out_dir must be a new or empty directory: {out}")
    return out


def _make_out(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    if out.is_symlink() or _real(out) != out or not out.is_dir() or any(out.iterdir()):
        raise BbtgError(f"out_dir changed while it was being made: {out}")


def _check_bbtg_dir(module: Path) -> None:
    """Refuse a ``.bbtg`` that is a link, or holds a link or a special file."""
    base = module / ".bbtg"
    try:
        mode = os.lstat(base).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        kind = "a link" if stat.S_ISLNK(mode) else "not a directory"
        raise BbtgError(f"module_dir/.bbtg is {kind}; refusing to run")
    for dirpath, dirnames, filenames in os.walk(base):
        for n in dirnames + filenames:
            p = os.path.join(dirpath, n)
            m = os.lstat(p).st_mode
            if not (stat.S_ISDIR(m) or stat.S_ISREG(m)):
                rel = os.path.relpath(p, module).replace(os.sep, "/")
                what = "a link" if stat.S_ISLNK(m) else "a special file"
                raise BbtgError(f"module_dir/{rel} is {what}; refusing to run")


# ------------------------------------------------------------------ arguments and env


def _parse_args(name: str, tool: Tool, args: Sequence[Any]) -> list[tuple[str, str | None, str]]:
    """Check ``args`` against the tool's allow list: [(option, value, kind)].

    Every option must be one of :attr:`Tool.options` by its full name (argparse
    would also take a prefix); positional arguments are refused. A path value
    must be relative and hold no ``..`` segment; :func:`_check_paths` resolves it.
    """
    if isinstance(args, (str, bytes)):
        raise BbtgError("args must be a list of strings")
    items = []
    for a in args:
        if not isinstance(a, str) or "\x00" in a:
            raise BbtgError(f"{name}: arguments must be text without NUL: {str(a)[:40]!r}")
        items.append(a)
    parsed: list[tuple[str, str | None, str]] = []
    i = 0
    while i < len(items):
        a = items[i]
        i += 1
        if not a.startswith("-"):
            raise BbtgError(f"{name}: unexpected argument {a[:60]!r}")
        opt, eq, value = a.partition("=")
        kind = tool.options.get(opt)
        if kind is None:
            raise BbtgError(f"{name}: {opt[:60]} is not an allowed option "
                            f"(allowed: {', '.join(sorted(tool.options)) or 'none'})")
        if kind == FLAG:
            if eq:
                raise BbtgError(f"{name}: {opt} takes no value")
            parsed.append((opt, None, kind))
            continue
        if not eq:
            if i >= len(items):
                raise BbtgError(f"{name}: {opt} needs a value")
            value = items[i]
            i += 1
        if kind == PATH:
            if os.path.isabs(value) or value.startswith("~"):
                raise BbtgError(f"{name}: path argument {value[:80]!r} must be relative "
                                "to the module")
            if ".." in re.split(r"[/\\]", value):
                raise BbtgError(f"{name}: path argument {value[:80]!r} may not hold '..'")
        parsed.append((opt, value, kind))
    return parsed


def _check_paths(name: str, parsed: Sequence[tuple[str, str | None, str]], cwd: Path) -> None:
    """Resolve every path value against ``cwd`` (the directory the tool runs in)
    with all links followed on the real filesystem; it must stay inside ``cwd``."""
    for opt, value, kind in parsed:
        if kind != PATH or value is None:
            continue
        target = Path(os.path.realpath(os.path.join(cwd, value)))
        if not _inside(target, cwd):
            raise BbtgError(f"{name}: path argument {value[:80]!r} is outside the module")


def _argv(parsed: Sequence[tuple[str, str | None, str]]) -> list[str]:
    """argv after the script: ``--name=value`` or a bare flag."""
    return [opt if value is None else f"{opt}={value}" for opt, value, _ in parsed]


def _redact(args: Sequence[str]) -> list[str]:
    out = []
    for a in args:
        flag, eq, _ = a.partition("=")
        if a.startswith("-") and eq and is_credential_name(flag.lstrip("-").replace("-", "_")):
            out.append(f"{flag}=***")
        else:
            out.append(a)
    return out


def _env(extra: Mapping[str, str] | None, environ: Mapping[str, str]) -> dict[str, str]:
    env = {k: environ[k] for k in _ENV_KEEP if k in environ}
    for k, v in dict(extra or {}).items():
        if not isinstance(k, str) or not isinstance(v, str) or not k or "=" in k \
                or "\x00" in k or "\x00" in v:
            raise BbtgError("extra_env must map variable names to text values")
        if k.upper().startswith(_ENV_DENY_PREFIX):
            raise BbtgError(f"extra_env: {k} may not be set for a bbtg tool")
        env[k] = v
    try:
        assert_no_credentials(env, where="bbtg tool", environ=environ)
    except CredentialLeak as exc:
        raise BbtgError(str(exc)) from None
    return env


# ------------------------------------------------------------------ tree state


def _walk(root: Path, skip_top: frozenset[str]) -> dict[str, tuple]:
    """lstat signature of every entry under ``root`` (links not followed, and a
    ``root`` that is a link is not walked)."""
    state: dict[str, tuple] = {}
    try:
        if not stat.S_ISDIR(os.lstat(root).st_mode):
            return state
    except FileNotFoundError:
        return state
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir == ".":
            dirnames[:] = [d for d in dirnames if d not in skip_top]
            filenames = [f for f in filenames if f not in skip_top]
        for n in dirnames + filenames:
            p = os.path.join(dirpath, n)
            rel = os.path.normpath(os.path.join(rel_dir, n))
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                continue
            sig = ("dir",) if stat.S_ISDIR(st.st_mode) else (
                stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns, st.st_mode, st.st_ino)
            state[rel.replace(os.sep, "/")] = sig
    return state


def _diff(before: Mapping[str, tuple], after: Mapping[str, tuple]) -> list[str]:
    return sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p)
                  and after.get(p) != ("dir",))


def _copy_view(src: Path, dest: Path) -> int:
    """Copy the regular files and directories of ``src`` (not ``.git``) to ``dest``;
    returns how many links and special files were left out."""
    left_out = 0
    dest.mkdir()
    for dirpath, dirnames, filenames in os.walk(src):
        rel = os.path.relpath(dirpath, src)
        target = dest if rel == "." else dest / rel
        if rel == ".":
            dirnames[:] = [d for d in dirnames if d != ".git"]
            filenames = [f for f in filenames if f != ".git"]
        keep = []
        for d in dirnames:
            if stat.S_ISDIR(os.lstat(os.path.join(dirpath, d)).st_mode):
                (target / d).mkdir()
                keep.append(d)
            else:
                left_out += 1
        dirnames[:] = keep
        for f in filenames:
            p = os.path.join(dirpath, f)
            if stat.S_ISREG(os.lstat(p).st_mode):
                shutil.copy2(p, target / f, follow_symlinks=False)
            else:
                left_out += 1
    return left_out


@contextmanager
def _module_lock(module: Path) -> Iterator[None]:
    lock_dir = Path(tempfile.gettempdir()) / "agentic-bbtg-locks"
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    key = hashlib.sha256(str(module).encode()).hexdigest()[:32]
    fd = os.open(lock_dir / f"{key}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


# ------------------------------------------------------------------ cache key


def _sha(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _tree_digest(root: Path, skip_top: frozenset[str] = frozenset(), view: bool = False) -> str:
    """sha256 over the paths, kinds and contents under ``root`` (links not followed).

    ``view``: only what :func:`_copy_view` copies (regular files; links and special
    files left out), so the digest of a module equals that of its view."""
    try:
        mode = os.lstat(root).st_mode
    except FileNotFoundError:
        return "missing"
    if stat.S_ISREG(mode):
        return _sha(root)[0]
    if not stat.S_ISDIR(mode):
        return "special"
    entries = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir == ".":
            dirnames[:] = [d for d in dirnames if d not in skip_top]
            filenames = [f for f in filenames if f not in skip_top]
        links = [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]
        for n in filenames + links:
            p = os.path.join(dirpath, n)
            rel = os.path.normpath(os.path.join(rel_dir, n)).replace(os.sep, "/")
            m = os.lstat(p).st_mode
            if stat.S_ISREG(m):
                entries.append((rel, "f", _sha(Path(p))[0]))
            elif view:
                continue
            elif stat.S_ISLNK(m):
                entries.append((rel, "l", os.readlink(p)))
            else:
                entries.append((rel, "s", ""))
    h = hashlib.sha256()
    for e in sorted(entries):
        h.update(json.dumps(e).encode() + b"\n")
    return h.hexdigest()


def _key(tool: str, argv: Sequence[str], content: str, checkout: Checkout) -> str:
    """Digest of what a run's output depends on: tool name, arguments, the digest
    of the content the tool reads, and the bbtg commit (with the content of a
    dirty checkout's changed files)."""
    doc = {"tool": tool, "argv": list(argv), "module": content,
           "bbtg_commit": checkout.commit, "bbtg_version": checkout.version,
           "bbtg_dirty": checkout.dirty_digest}
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()[:16]


def _content(spec: Tool, root: Path) -> str:
    """Digest of what the tool reads in ``root`` (its view, or the module in place)."""
    return _tree_digest(root, frozenset({".git"}), view=spec.view)


@dataclass
class _Plan:
    tool: str
    spec: Tool
    settings: BbtgSettings
    checkout: Checkout
    script: Path
    module: Path
    parsed: list
    argv: list[str]
    item: str


def _plan(tool: str, module_dir: Path | str, args: Sequence[str], settings: Any,
          item: str | None) -> _Plan:
    if not isinstance(tool, str) or tool not in TOOLS:
        raise BbtgError(f"not an allowed bbtg tool: {str(tool)[:40]!r}")
    spec = TOOLS[tool]
    if not isinstance(settings, BbtgSettings):
        settings = BbtgSettings.from_config(settings)
    if item is not None and (not isinstance(item, str) or not _ITEM.fullmatch(item)):
        raise BbtgError(f"invalid context item name: {str(item)[:40]!r}")
    checkout = check_checkout(settings)
    home = checkout.home
    script = _script(home, tool, spec)
    module = _module(module_dir, home)
    _check_bbtg_dir(module)
    parsed = _parse_args(tool, spec, args)
    _check_paths(tool, parsed, module)
    return _Plan(tool, spec, settings, checkout, script, module, parsed, _argv(parsed),
                 item or f"bbtg-{tool}")


def _context(plan: _Plan, content: str) -> dict | None:
    if plan.spec.context_inputs is None:
        return None
    c = plan.checkout
    pin = c.version + (f"+{c.commit[:12]}" if c.commit else "")
    key = _key(plan.tool, plan.argv, content, c)
    return {"item": plan.item, "producer": f"bbtg/{plan.tool}@{pin}#{key}",
            "inputs": list(plan.spec.context_inputs), "path": f"{plan.item}/stdout.txt"}


def context_key(tool: str, module_dir: Path | str, args: Sequence[str] = (), *,
                settings: BbtgSettings | Mapping[str, Any], item: str | None = None) -> dict | None:
    """The context entry (item, producer, inputs, path) that :func:`run` with the
    same arguments would record now, without running anything; None for tools
    whose output is a run result. Use it to ``resolve`` an item before running.
    The digest is taken over what the tool's view would hold, so it equals the
    run's as long as the module does not change in between."""
    plan = _plan(tool, module_dir, args, settings, item)
    if plan.spec.context_inputs is None:
        return None
    return _context(plan, _content(plan.spec, plan.module))


# ------------------------------------------------------------------ run


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _execute(argv: list[str], cwd: Path, env: dict, out: Path, timeout: float) -> tuple[str, int | None]:
    with open(out / "stdout.txt", "wb") as so, open(out / "stderr.txt", "wb") as se:
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=so,
                                    stderr=se, start_new_session=True)
        except OSError as exc:
            raise BbtgError(f"cannot start {argv[0]}: {exc.strerror or exc}") from None
        try:
            code = proc.wait(timeout=timeout)
            return ("ok" if code == 0 else "failed"), code
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            return "timeout", proc.returncode
        except BaseException:
            _kill_group(proc)
            raise


def _kill_group(proc: subprocess.Popen) -> None:
    for sig, wait in ((signal.SIGTERM, KILL_GRACE_SEC), (signal.SIGKILL, KILL_GRACE_SEC)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            continue
        if sig == signal.SIGTERM:
            # The leader is gone; children in the group may linger.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return


def _collect(work: Path, out: Path, before: Mapping[str, tuple], existed: bool,
             files: list, skipped: list) -> bool:
    """Collect what the tool left under ``work/.bbtg``; False (nothing collected)
    if ``.bbtg`` is no longer a directory."""
    base = work / ".bbtg"
    try:
        replaced = not stat.S_ISDIR(os.lstat(base).st_mode)
    except FileNotFoundError:
        replaced = False
    if replaced:
        if not existed:
            os.unlink(base)
        return False
    after = _walk(base, frozenset())
    for rel in _diff(before, after):
        src = base / rel
        dest_rel = f"bbtg/{rel}"
        if rel not in after:
            continue  # removed by the tool
        st = os.lstat(src)
        if stat.S_ISLNK(st.st_mode):
            skipped.append({"path": dest_rel, "reason": "symlink"})
            continue
        if not stat.S_ISREG(st.st_mode):
            skipped.append({"path": dest_rel, "reason": "not a regular file"})
            continue
        dest = out / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest, follow_symlinks=False)
        digest, size = _sha(dest)
        files.append({"path": dest_rel, "sha256": digest, "size": size})
    if not existed:
        shutil.rmtree(base, ignore_errors=True)
    else:
        for rel in sorted(set(after) - set(before), key=lambda p: -p.count("/")):
            p = base / rel
            try:
                if p.is_dir() and not p.is_symlink():
                    p.rmdir()
                else:
                    p.unlink()
            except OSError:
                pass
    return True


def run(tool: str, module_dir: Path | str, out_dir: Path | str, args: Sequence[str] = (), *,
        settings: BbtgSettings | Mapping[str, Any], timeout_sec: float | None = None,
        extra_env: Mapping[str, str] | None = None,
        item: str | None = None, check: bool = True,
        environ: Mapping[str, str] | None = None) -> Path:
    """Run ``tool`` from ``module_dir``; outputs and the manifest go to ``out_dir``.

    Returns the manifest path (``out_dir/bbtg-run.json``). See the module docstring.
    """
    plan = _plan(tool, module_dir, args, settings, item)
    spec, settings, checkout, module = plan.spec, plan.settings, plan.checkout, plan.module
    home = checkout.home
    warnings = list(checkout.warnings)
    env = _env(extra_env, os.environ if environ is None else environ)
    timeout = settings.timeout_sec if timeout_sec is None else timeout_sec
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise BbtgError("timeout_sec must be a positive number")
    out = _out_dir(out_dir, module, home)
    python = settings.python or sys.executable

    with _module_lock(module):
        _check_bbtg_dir(module)
        view_root = None
        try:
            if spec.view:
                real_before = _walk(module, frozenset({".git"}))
                view_root = _real(tempfile.mkdtemp(prefix="agentic-bbtg-view-"))
                work = view_root / module.name
                left_out = _copy_view(module, work)
                if left_out:
                    warnings.append(f"{left_out} link(s) or special file(s) of the module are "
                                    "not in the tool's read-only view")
                env = {**env, "GIT_CEILING_DIRECTORIES": str(view_root)}
            else:
                work = module
            # Paths are checked again against the directory the tool really runs
            # in, and the key is taken over the bytes it will read.
            _check_paths(tool, plan.parsed, work)
            context = _context(plan, _content(spec, work))
            if checkout.commit and _checkout_state(home) != (checkout.status,
                                                              checkout.dirty_digest):
                raise BbtgError("the bbtg checkout changed after it was checked")
            _make_out(out)
            argv = [python, "-E", "-B", "-X", "utf8", str(plan.script), *plan.argv]
            base = work / ".bbtg"
            existed = base.exists()
            bbtg_before = _walk(base, frozenset())
            tree_before = _walk(work, frozenset({".bbtg", ".git"}))
            started = _now()
            status, code = _execute(argv, work, env, out, timeout)
            finished = _now()
            tree_changes = _diff(tree_before, _walk(work, frozenset({".bbtg", ".git"})))
            files: list[dict] = []
            skipped: list[dict] = []
            for name in ("stdout.txt", "stderr.txt"):
                digest, size = _sha(out / name)
                files.append({"path": name, "sha256": digest, "size": size})
            hard = []
            if not _collect(work, out, bbtg_before, existed, files, skipped):
                tree_changes = sorted(set(tree_changes) | {".bbtg"})
                hard.append("left .bbtg as a link or file")
            if spec.view:
                real_changes = _diff(real_before, _walk(module, frozenset({".git"})))
                if real_changes:
                    tree_changes = sorted(set(tree_changes) | set(real_changes))
                    hard.append("changed the module itself, outside its read-only view: "
                                + ", ".join(real_changes[:20]))
            if checkout.commit and _checkout_state(home) != (checkout.status,
                                                              checkout.dirty_digest):
                hard.append("changed the bbtg checkout (its git status or a changed file "
                            "differs after the run)")
        finally:
            if view_root is not None:
                shutil.rmtree(view_root, ignore_errors=True)

    if tree_changes and spec.writes_tree:
        warnings.append(f"{tool} changed the module outside .bbtg: "
                        + ", ".join(tree_changes[:20]) + (" ..." if len(tree_changes) > 20 else ""))
    warnings.extend(f"{tool} {h}" for h in hard)
    manifest = {
        "schema_version": 1, "tool": tool, "script": spec.script,
        "bbtg_version": checkout.version, "bbtg_commit": checkout.commit,
        "bbtg_dirty": checkout.dirty, "expected_commit": settings.expected_commit,
        "expected_version": settings.expected_version,
        "view": "copy" if spec.view else "in_place", "argv": _redact(plan.argv),
        "module_dir": str(module), "started_at": started, "finished_at": finished,
        "timeout_sec": timeout, "status": status, "exit_code": code,
        "stdout": "stdout.txt", "stderr": "stderr.txt", "files": files, "skipped": skipped,
        "tree_changes": tree_changes, "env_names": sorted(env), "warnings": warnings,
        "context": context,
    }
    schemas.validate("bbtg-run", manifest)
    path = out / MANIFEST_NAME
    tmp = out / f".{MANIFEST_NAME}.tmp"
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)

    if hard:
        raise BbtgTreeModified(f"{tool} " + "; ".join(hard), path, status)
    if tree_changes and not spec.writes_tree:
        raise BbtgTreeModified(f"{tool} changed the module outside .bbtg: "
                               + ", ".join(tree_changes[:20]), path, status)
    if check and status != "ok":
        what = "timed out" if status == "timeout" else f"exited with {code}"
        raise BbtgRunFailed(f"{tool} {what} (see {path})", path, status)
    return path


# ------------------------------------------------------------------ manifest and context


def load_manifest(path: Path | str) -> dict:
    """Read and check a manifest written by :func:`run`."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BbtgError(f"cannot read bbtg run manifest {path}: {exc}") from None
    schemas.validate("bbtg-run", doc)
    return doc


def _hidden(rel: str) -> bool:
    return any(seg.startswith(".") for seg in rel.split("/"))


def context_files(manifest_path: Path | str) -> dict[str, bytes]:
    """The run's files as context-item files ``<item>/<name>`` (stdout and collected
    artifacts; stderr and hidden files left out), each checked against its sha256."""
    manifest_path = Path(manifest_path)
    m = load_manifest(manifest_path)
    if m["context"] is None:
        raise BbtgError(f"{m['tool']} output is a run result, not a context item")
    out = manifest_path.parent.resolve()
    item = m["context"]["item"]
    files = {}
    for f in m["files"]:
        rel = f["path"]
        if rel == "stderr.txt" or _hidden(rel):
            continue
        p = (out / rel)
        if p.is_symlink() or not p.resolve().is_relative_to(out):
            raise BbtgError(f"{rel}: not a file of the run's out_dir")
        data = p.read_bytes()
        if hashlib.sha256(data).hexdigest() != f["sha256"]:
            raise BbtgError(f"{rel}: sha256 differs from the manifest")
        files[f"{item}/{rel}"] = data
    return files


def save_to_context(manifest_path: Path | str, ctx, *, run_id: str, base_commit: str,
                    module_rel: str = "") -> dict:
    """Save a successful analysis run as a context item through ``ctx``
    (a :class:`~agentic_bbtg.context.manifest.ContextManifest`).

    ``module_rel`` is the module's directory relative to the repository root; the
    tool's input globs are prefixed with it. Returns the manifest entry written.
    """
    m = load_manifest(manifest_path)
    if m["status"] != "ok" or m["tree_changes"] and not TOOLS[m["tool"]].writes_tree:
        raise BbtgError(f"{m['tool']} run has status {m['status']}; not saved as context")
    if m["context"] is None:
        raise BbtgError(f"{m['tool']} output is a run result, not a context item")
    prefix = module_rel.strip("/")
    if prefix and (prefix.startswith(".") or ".." in prefix.split("/") or "\\" in prefix):
        raise BbtgError(f"invalid module_rel: {module_rel!r}")
    c = m["context"]
    inputs = [f"{prefix}/{g}" if prefix else g for g in c["inputs"]]
    return ctx.save(c["item"], context_files(manifest_path), producer=c["producer"],
                    inputs=inputs, run_id=run_id, base_commit=base_commit, path=c["path"])
