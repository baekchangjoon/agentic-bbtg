"""Run bbtg analysis scripts from an external bbtg checkout (spec 'bbtg', 0단계 10번).

bbtg is a separate repository used as an external dependency: the orchestrator
never copies its source. The org policy names a checkout (``bbtg.home``) and,
optionally, the version it must be (``bbtg.expected_version``, read from the
checkout's ``.claude-plugin/plugin.json``; only its ``version`` field is read).

:func:`run` starts one tool of the fixed allow list :data:`TOOLS` with
``module_dir`` as the working directory. bbtg's tools resolve their inputs and
outputs against the working directory, and run from a repository root they read
another module's configuration (0단계 10번, 16-1); from the module directory they
read that module's only.

- **Interpreter.** ``bbtg.python`` (absolute) or the orchestrator's own Python,
  with ``-E -B -X utf8``: no ``PYTHON*`` variable is honoured and no bytecode is
  written into the checkout. The tool's own directory is the script directory,
  so a file in ``module_dir`` cannot shadow a module (Python adds the script's
  directory, not the working directory, to ``sys.path``).
- **Environment.** An allow list (``PATH``, ``HOME``, locale, ``TZ``,
  ``TMPDIR``, user names), as for git (:func:`collect.git_env`), plus
  ``extra_env`` from the caller (e.g. the run's sidecar ``DOCKER_HOST``). No
  token reaches a tool: :func:`guardrails.credentials.assert_no_credentials`
  refuses credential-looking names and values carrying a credential of the
  orchestrator's environment, and variables that change how a program loads
  (``PYTHON*``, ``LD_*``, ``DYLD_*``, ``GIT_*``) are refused too.
- **Arguments.** Strings only, no NUL. A path argument (absolute, or relative
  with a ``..`` segment) must resolve inside ``module_dir`` or one of
  ``allowed_paths``, so a tool is never pointed at files elsewhere.
  ``triage-ci-failures`` runs only its local ``analyze`` subcommand (the others
  call Jira and GitHub with tokens; the orchestrator has its own Jira reporter)
  and is refused while the checkout holds ``skills/.env`` (the script loads it
  at import). ``inspect-stack`` may not ``--generate-test-infra`` (it writes
  build files into the module).
- **Time.** ``timeout_sec`` (default ``bbtg.timeout_sec``). The tool runs in its
  own process group; on timeout the group gets SIGTERM, then SIGKILL after
  :data:`KILL_GRACE_SEC`.
- **Outputs.** stdout and stderr go to ``out_dir/stdout.txt`` and
  ``stderr.txt``. Files the tool created or changed under ``module_dir/.bbtg/``
  are collected into ``out_dir/bbtg/`` (created ones moved, changed ones copied);
  a ``.bbtg`` directory that did not exist before is removed. Links and special
  files are not collected (``skipped``). Any other change in ``module_dir``
  is listed in ``tree_changes``; for tools that should only read the module
  (all but ``server-coverage``, which builds and runs it) that fails the run
  (:class:`BbtgTreeModified`): the caller must not build or commit that tree.
  ``out_dir`` must be new (or empty) and outside ``module_dir``.
- **Manifest.** ``out_dir/bbtg-run.json`` (schema ``bbtg-run``): tool, script,
  checkout version, argv (credential-flag values replaced by ``***``), status
  (``ok`` | ``failed`` | ``timeout``), exit code, files with sha256, and for the
  four analysis tools the material of a context-store entry (spec '맥락 저장과
  재사용'): item ``bbtg-<tool>`` (or ``item``), producer ``bbtg/<tool>@<version>``,
  input globs relative to the module, main file ``<item>/stdout.txt``.
  :func:`save_to_context` saves it through
  :class:`~agentic_bbtg.context.manifest.ContextManifest`. Tools whose output is a
  run result (coverage, failure diagnosis) get ``context: null``.

One run per ``module_dir`` at a time (a lock in the temporary directory keyed
by the module path), because outputs are told apart by diffing ``.bbtg``.

``run`` raises :class:`BbtgError` before starting anything when the tool, the
checkout, the version, the arguments, the environment or the directories are
not acceptable, and (with ``check=True``) :class:`BbtgRunFailed` after a
non-zero exit or a timeout; the manifest is written either way.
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
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from agentic_bbtg import schemas
from agentic_bbtg.guardrails.credentials import (CredentialLeak, assert_no_credentials,
                                                 is_credential_name)

PLUGIN_JSON = ".claude-plugin/plugin.json"
LIBRARY_DIR = "skills/common_lib"   # imported by the tools; not a tool itself
SECRETS_FILE = "skills/.env"        # read by triage-ci-failures at import
MANIFEST_NAME = "bbtg-run.json"
KILL_GRACE_SEC = 5.0
MISMATCH_MODES = ("fail", "warn")

_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "USER",
             "LOGNAME", "SYSTEMROOT")
_ENV_DENY_PREFIX = ("PYTHON", "LD_", "DYLD_", "GIT_")
_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+.][0-9A-Za-z.+-]*)?$")
_ITEM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
# Options of the allowed tools whose values are not file paths (URL paths,
# addresses, names, commands), so the path check below leaves them alone.
NON_PATH_OPTIONS = frozenset({
    "--endpoint", "--method", "--server-url", "--health-url", "--wiremock-url", "--db-url",
    "--broker-url", "--broker-prop", "--kafka-bootstrap", "--includes", "--base-package",
    "--classes", "--test-classes", "--start-cmd", "--test-cmd", "--test-task",
    "--app-service", "--project-name", "--orm-type", "--db-user", "--db-password",
})


@dataclass(frozen=True)
class Tool:
    """One bbtg tool: its entry script (relative to ``bbtg.home``) and how it is run.

    ``context_inputs``: globs (relative to the module) whose change makes the
    output stale; None for tools whose output is a run result, not context.
    ``writes_tree``: the tool builds or runs the module, so changes outside
    ``.bbtg`` are expected. ``subcommands``: the only first arguments allowed.
    ``denied_args``: options that are never passed.
    """

    script: str
    context_inputs: tuple[str, ...] | None = None
    writes_tree: bool = False
    subcommands: tuple[str, ...] | None = None
    denied_args: tuple[str, ...] = ()


_SOURCES = ("src/main/**",)
_BUILD = ("pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
          "settings.gradle.kts", "gradle.properties")

# Entry points of bbtg main v1.1.6 (83ea6fd), found under skills/<tool>/ of the
# checkout. Paths only: no bbtg code lives in this repository.
TOOLS: Mapping[str, Tool] = {
    "dependency-map": Tool("skills/dependency-map/cli.py", context_inputs=_SOURCES),
    "find-external-calls": Tool("skills/find-external-calls/cli.py", context_inputs=_SOURCES),
    "inspect-stack": Tool(
        "skills/inspect-stack/cli.py",
        context_inputs=_BUILD + ("src/main/resources/**", "docker/**", "Dockerfile",
                                 "docker-compose.yml", "docker-compose.yaml",
                                 "compose.yml", "compose.yaml"),
        denied_args=("--generate-test-infra",)),
    "inspect-auth": Tool("skills/inspect-auth/cli.py",
                         context_inputs=_SOURCES + ("docker/init-db/**", "db/**")),
    "assess-coverage": Tool("skills/assess-coverage/cli.py"),
    "server-coverage": Tool("skills/server-coverage/cli.py", writes_tree=True),
    "triage-ci-failures": Tool("skills/triage-ci-failures/ci_failure_triage.py",
                               subcommands=("analyze",)),
    "troubleshoot-failures": Tool("skills/troubleshoot-failures/cli.py"),
}


class BbtgError(Exception):
    """bbtg cannot be run as asked (configuration, checkout, arguments); or see subclasses."""


class BbtgRunFailed(BbtgError):
    """The tool ran and failed: non-zero exit, timeout, or a forbidden tree change."""

    def __init__(self, message: str, manifest_path: Path, status: str):
        super().__init__(message)
        self.manifest_path = manifest_path
        self.status = status


class BbtgTreeModified(BbtgRunFailed):
    """A read-only tool changed ``module_dir`` outside ``.bbtg``."""


@dataclass(frozen=True)
class BbtgSettings:
    """The ``bbtg`` section of the configuration (org policy only)."""

    home: Path | None
    expected_version: str = ""
    on_version_mismatch: str = "fail"
    timeout_sec: float = 600
    python: str = ""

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
        mode = c.get("on_version_mismatch", "fail")
        if mode not in MISMATCH_MODES:
            raise BbtgError(f"bbtg.on_version_mismatch must be fail or warn: {str(mode)[:20]!r}")
        timeout = c.get("timeout_sec", 600)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise BbtgError("bbtg.timeout_sec must be a positive number")
        python = c.get("python") or ""
        if not isinstance(python, str) or (python and not os.path.isabs(python)):
            raise BbtgError("bbtg.python must be an absolute path (or empty)")
        return cls(home=Path(home) if home else None, expected_version=expected,
                   on_version_mismatch=mode, timeout_sec=timeout, python=python)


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


def _home(settings: BbtgSettings) -> Path:
    if settings.home is None or not settings.home.is_absolute():
        raise BbtgError("bbtg.home must be the absolute path of a bbtg checkout")
    home = settings.home.resolve()
    if not home.is_dir():
        raise BbtgError(f"bbtg.home is not a directory: {settings.home}")
    if not (home / LIBRARY_DIR).is_dir():
        raise BbtgError(f"bbtg checkout has no {LIBRARY_DIR} (the tools' library)")
    return home


def check_checkout(settings: BbtgSettings) -> tuple[Path, str, list[str]]:
    """Resolve ``bbtg.home`` and check its version: (home, version, warnings)."""
    home = _home(settings)
    version = checkout_version(home)
    warnings = []
    if not settings.expected_version:
        warnings.append(f"bbtg.expected_version is not set; running bbtg {version} unchecked")
    elif version != settings.expected_version:
        msg = f"bbtg checkout is version {version}, bbtg.expected_version is {settings.expected_version}"
        if settings.on_version_mismatch == "fail":
            raise BbtgError(msg)
        warnings.append(msg)
    return home, version, warnings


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


# ------------------------------------------------------------------ arguments and env


def _check_args(name: str, tool: Tool, args: Sequence[Any], module: Path,
                allowed: Sequence[Path]) -> list[str]:
    if isinstance(args, (str, bytes)):
        raise BbtgError("args must be a list of strings")
    out = []
    for a in args:
        if not isinstance(a, str) or "\x00" in a:
            raise BbtgError(f"{name}: arguments must be text without NUL: {str(a)[:40]!r}")
        out.append(a)
    if tool.subcommands is not None and (not out or out[0] not in tool.subcommands):
        raise BbtgError(f"{name}: only the subcommand(s) {', '.join(tool.subcommands)} may run")
    for a in out:
        flag = a.split("=", 1)[0]
        if flag in tool.denied_args:
            raise BbtgError(f"{name}: {flag} is not allowed (it writes into the module)")
    roots = [module, *allowed]
    for i, a in enumerate(out):
        if a.startswith("-") and "=" in a:
            flag, value = a.split("=", 1)
        else:
            flag, value = (out[i - 1] if i else ""), a
        if flag in NON_PATH_OPTIONS:
            continue
        if not value or not (os.path.isabs(value) or ".." in Path(value).parts):
            continue
        target = Path(os.path.normpath(module / value))
        if not any(target == r or target.is_relative_to(r) for r in roots):
            raise BbtgError(f"{name}: path argument {value[:80]!r} is outside the module "
                            f"(add it to allowed_paths to read it)")
    return out


def _redact(args: Sequence[str]) -> list[str]:
    out, hide_next = [], False
    for a in args:
        if hide_next:
            out.append("***")
            hide_next = False
            continue
        if a.startswith("-"):
            flag, eq, _ = a.partition("=")
            if is_credential_name(flag.lstrip("-").replace("-", "_")):
                if eq:
                    out.append(f"{flag}=***")
                else:
                    out.append(a)
                    hide_next = True
                continue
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
    """lstat signature of every entry under ``root`` (links not followed)."""
    state: dict[str, tuple] = {}
    if not root.exists():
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
            sig = (stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns, st.st_mode,
                   st.st_ino) if not stat.S_ISDIR(st.st_mode) else ("dir",)
            state[rel.replace(os.sep, "/")] = sig
    return state


def _diff(before: Mapping[str, tuple], after: Mapping[str, tuple]) -> list[str]:
    return sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p)
                  and after.get(p) != ("dir",))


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


# ------------------------------------------------------------------ run


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _sha(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _out_dir(out_dir: Path | str, module: Path, home: Path) -> Path:
    out = Path(os.path.abspath(out_dir))
    for root, what in ((module, "module_dir"), (home, "bbtg.home")):
        if out == root or out.is_relative_to(root):
            raise BbtgError(f"out_dir must be outside {what}: {out}")
    if out.is_symlink() or (out.exists() and (not out.is_dir() or any(out.iterdir()))):
        raise BbtgError(f"out_dir must be a new or empty directory: {out}")
    return out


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


def _collect(module: Path, out: Path, before: Mapping[str, tuple], existed: bool,
             files: list, skipped: list) -> None:
    base = module / ".bbtg"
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


def run(tool: str, module_dir: Path | str, out_dir: Path | str, args: Sequence[str] = (), *,
        settings: BbtgSettings | Mapping[str, Any], timeout_sec: float | None = None,
        extra_env: Mapping[str, str] | None = None, allowed_paths: Sequence[Path | str] = (),
        item: str | None = None, check: bool = True,
        environ: Mapping[str, str] | None = None) -> Path:
    """Run ``tool`` from ``module_dir``; outputs and the manifest go to ``out_dir``.

    Returns the manifest path (``out_dir/bbtg-run.json``). See the module docstring.
    """
    if not isinstance(tool, str) or tool not in TOOLS:
        raise BbtgError(f"not an allowed bbtg tool: {str(tool)[:40]!r}")
    spec = TOOLS[tool]
    if not isinstance(settings, BbtgSettings):
        settings = BbtgSettings.from_config(settings)
    if item is not None and (not isinstance(item, str) or not _ITEM.fullmatch(item)):
        raise BbtgError(f"invalid context item name: {str(item)[:40]!r}")
    home, version, warnings = check_checkout(settings)
    script = _script(home, tool, spec)
    if tool == "triage-ci-failures" and (home / SECRETS_FILE).exists():
        raise BbtgError(f"{tool}: the bbtg checkout holds {SECRETS_FILE}, which this script "
                        "loads at import; remove it (the orchestrator passes no tokens)")
    module = Path(os.path.abspath(module_dir))
    if not module.is_dir() or module.is_symlink():
        raise BbtgError(f"module_dir is not a directory: {module}")
    module = module.resolve()
    if module == home or module.is_relative_to(home) or home.is_relative_to(module):
        raise BbtgError(f"module_dir must not overlap bbtg.home: {module}")
    allowed = [Path(os.path.abspath(p)) for p in allowed_paths]
    argv_args = _check_args(tool, spec, args, module, allowed)
    env = _env(extra_env, os.environ if environ is None else environ)
    timeout = settings.timeout_sec if timeout_sec is None else timeout_sec
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise BbtgError("timeout_sec must be a positive number")
    out = _out_dir(out_dir, module, home)
    python = settings.python or sys.executable
    argv = [python, "-E", "-B", "-X", "utf8", str(script), *argv_args]

    with _module_lock(module):
        base = module / ".bbtg"
        existed = base.exists()
        bbtg_before = _walk(base, frozenset())
        tree_before = _walk(module, frozenset({".bbtg", ".git"}))
        out.mkdir(parents=True, exist_ok=True)
        started = _now()
        status, code = _execute(argv, module, env, out, timeout)
        finished = _now()
        tree_changes = _diff(tree_before, _walk(module, frozenset({".bbtg", ".git"})))
        files: list[dict] = []
        skipped: list[dict] = []
        for name in ("stdout.txt", "stderr.txt"):
            digest, size = _sha(out / name)
            files.append({"path": name, "sha256": digest, "size": size})
        _collect(module, out, bbtg_before, existed, files, skipped)

    if tree_changes and spec.writes_tree:
        warnings.append(f"{tool} changed the module outside .bbtg: "
                        + ", ".join(tree_changes[:20]) + (" ..." if len(tree_changes) > 20 else ""))
    context = None
    if spec.context_inputs is not None:
        name = item or f"bbtg-{tool}"
        context = {"item": name, "producer": f"bbtg/{tool}@{version}",
                   "inputs": list(spec.context_inputs), "path": f"{name}/stdout.txt"}
    manifest = {
        "schema_version": 1, "tool": tool, "script": spec.script, "bbtg_version": version,
        "expected_version": settings.expected_version, "argv": _redact(argv_args),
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
