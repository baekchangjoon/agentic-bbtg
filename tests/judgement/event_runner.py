"""Runs the event contexts (B1..B5) with the agent runtime and grades what the agent committed.

Targets come only from the table (`event_targets`). A context that uses the host (REQ-088) is guarded:
one at a time, its host ports must be free before it starts, and nothing may be left on the Docker
host after it. The runner never removes what it finds left; it stops and shows it.

Every run costs money with a real runtime. Nothing starts a real runtime unless BBTG_JUDGEMENT=1.

Grading (`grade`) takes the decision about what to run from the harness's own record store (the agent cannot
write it), evaluates a fresh checkout of the committed result (never the agent's folder, which holds build
output and uncommitted files), and trusts only what the evaluation tool prints on its standard output
(`--json -`), cross-checked against the process exit code. No result folder is mounted into the container,
and the container is removed before the verdict is computed.

What remains: the verification command runs as the same user as the evaluation tool inside that container,
so code it starts can attack the tool's own process (for example its standard output) directly. The
requirements spec lists this boundary for the evaluation tool; it holds for grading too. Grading catches the
simple forgeries (a leftover process writing a document to a file or to its own output) and nothing more.

The same holds on the host, and more: in a host grade the verification command runs as the same host user as
the grader and can alter the tool, its environment and the result files. In a host CONTEXT the agent's own
commands run on the host with the working copy as the working folder, so the record store, the prepared
dependency cache and the results files are within its reach: the guarantees about the commit row and the
cache hold for container contexts only.

Faults: a patch fault comes from the private answers repository the table names, and only the grader sees it. The
fault grade (`grade(..., fault=True)` for a patch fault) holds the host lock throughout. It evaluates a fresh checkout
without the patch (control), then fetches the answers into a temporary folder outside every working copy and the work
folder, reads the patch and removes the answers, applies the patch to a second fresh checkout and evaluates that one
(fault). Every folder goes on every exit path before the lock is given back. The results name the fault id only; of
the fault evaluation only counts and failed test names are kept.
What remains (the requirements' known gaps): the answers-name rule reads host command output as recorded, so a name
in the cut-off part of a long output is not seen; in a host context the verification command can carry state from the
control to the fault evaluation outside the checkouts (elsewhere on the host, over the network); during the fault
evaluation the patched source is in the fault copy, where the verification command can read it.

Ownership: the sandbox and the grading container run as root, so on Linux what they write into a bind-mounted
folder belongs to root on the host. The runner gives such folders back to the host user (a throwaway container
runs `chown`) when a run ends, before a grading container is removed, and when a plain removal of a folder fails.
The give back also returns permission bits (`chmod -R u+rwX` in the container; on macOS a host-side step first opens
the user's own folders, never following links, with the fixed mode 0o700).
The run folder is given back only when something in it belongs to another user. Observed on macOS (Docker Desktop,
where files a container writes already belong to the host user): giving the run folder back after EVERY run made the
second run of the same context and iteration fail in 4 of 10 tries ("not a git repository" in the new sandbox); with
the conditional give back, 0 of 10. The cause is not established. On Linux, where the give back always runs, the test
of a second run of the same context and iteration passed 12 of 12 repetitions.
Rootless Docker and userns-remap are not supported by this: there container root already maps to the host user (or
to a subordinate uid), and a `chown <host uid>` would map to a subordinate uid. When `docker info` shows either, no
chown is run and a warning says so.
"""
from __future__ import annotations

import errno
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, NamedTuple, TypeVar

from evaluator.jacoco import JACOCO_BUDGET_S
from evaluator.leftovers import DOCKER_BUDGET_S
from evaluator.procgroup import GRACE_S
from evaluator.selection import SelectionError, _by_base
from harness.context import RunContext
from harness.entry import run
from harness.policy import Policy, load_policy
from harness.records import RecordStore
from tests.judgement import budget, observe
from tests.judgement.commands import calls_evaluation_tool
from tests.judgement.event_targets import (COMMIT_PATTERN, FIXTURES, TARGETS, Answers, Target, TargetError,
                                           load_answers, load_targets)
from tests.judgement.runner import REPO_ROOT, SAFE_GIT, WORK, _policy_file, run_or_stop, stale_view

T = TypeVar("T")

STATUS_RAN = "ran"
STATUS_NOT_STARTED = "not_started"
STATUS_ENVIRONMENT_FAILURE = "environment_failure"
PORT_FAILURE = re.compile(r"port is already allocated|address already in use", re.IGNORECASE)
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
GRADE_REPEATS = 3
PER_RUN_TIMEOUT_S = 1800
"""Passed to the tool as --timeout: the longest one run of the verification command may take."""
GRADE_MARGIN_S = JACOCO_BUDGET_S + (GRADE_REPEATS + 1) * (2 * GRACE_S + DOCKER_BUDGET_S) + 300
"""The tool's own budgets: the JaCoCo step, and per run the two grace periods of ending a command and the Docker
comparison; plus slack for the container's start. A normal evaluation near its limits is not cut off."""
TERM_GRACE_S = 30
"""How long a terminated evaluation has to end its command's process group before it is killed."""
DEFAULT_CAPPED_TIMEOUT_S = 600

MAX_RESULT_BYTES = 16 * 1024 * 1024
"""The most the evaluation tool may print on standard output before the grade fails."""
RESULT_KEYS = ("iteration", "status", "passed", "problems", "workdir", "base", "commit", "cost_usd", "run_id")
DOCKER_KINDS = ("containers", "networks", "volumes")
CONTAINER_M2 = "/root/.m2"
SETTINGS_KEYS = ("main_role", "skill_exposure", "clean_run")
"""What a result line says it was measured under. Lines measured under other settings are not part of a series."""
PRE_MERGE_SETTINGS = {"main_role": "judge_and_work", "skill_exposure": "native_skill", "clean_run": False}
"""What the event contexts ran with before main's defaults were merged in. Lines of that time name no settings."""


class SeriesStopped(RuntimeError):
    """A series of runs stops: what is left on the host, or a context that cannot start, needs a person."""


class ResultsFileError(ValueError):
    """A line of a results file cannot be used."""


class FolderNotRemovable(RuntimeError):
    """A folder that must go before a run (an old run folder, a baseline to make again) could not be removed."""


class Captured(NamedTuple):
    code: int
    stdout: bytes
    warnings: tuple = ()


@dataclass
class EventRun:
    status: str
    problems: list[str]
    workdir: Path | None
    base: str | None
    record: dict | None
    leftovers: list[str] = field(default_factory=list)
    commit: str | None = None
    run_id: str | None = None
    cost_usd: float = 0.0
    state_dir: Path | None = None
    warnings: list[str] = field(default_factory=list)
    """Cleanup that did not work (give back, removal, the lock file). Shown on the result line; never fails a run."""
    settings: dict = field(default_factory=dict)
    """main_role, skill_exposure and clean_run of the policy the run was given (SETTINGS_KEYS); empty before it was."""


Prepare = Callable[[Target, Path], None]
"""Makes the baseline copy of a target in a folder that does not exist yet. Tests give their own."""
Judge = Callable[[EventRun, Target], dict]


# --- paths -------------------------------------------------------------------------------------------

def results_path(work: Path, name: str) -> Path:
    return work / "results" / f"{name}.jsonl"


def baseline_cache(work: Path, name: str) -> Path:
    return work / "cache" / "event" / name


DEPENDENCY_CACHE_NAME = "event"


def dependency_cache(work: Path) -> Path:
    """Where the Maven repository of all event contexts is kept between runs (the folder `tests.support.dep_cache`
    fills for the purpose `event`). It is never mounted: every run and every grade gets a copy."""
    return work / "cache" / "deps" / DEPENDENCY_CACHE_NAME / "m2"


def lock_path(work: Path) -> Path:
    return work / "host-context.lock"


# --- baseline ----------------------------------------------------------------------------------------

def default_prepare(target: Target, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(FIXTURES / "build_event_baseline.sh"), str(dest), target.repo, target.commit,
                    target.subdir or "-", *target.patches], check=True)


def _baseline_spec(target: Target, fixtures: Path) -> dict:
    """What the baseline was made from. A table that changes the commit, the project folder or the patches needs a
    new baseline."""
    digests = {patch: hashlib.sha256((fixtures / "patches" / patch).read_bytes()).hexdigest()
               for patch in target.patches}
    return {"repo": target.repo, "commit": target.commit, "subdir": target.subdir, "patches": digests}


def _head_of_own_folder(folder: Path) -> str:
    """HEAD of a folder this runner made itself and no agent has written to."""
    return subprocess.run([*SAFE_GIT, "-C", str(folder), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()


def _meta_path(cache: Path) -> Path:
    return cache.parent / f"{cache.name}.meta.json"


def _read_meta(cache: Path, spec: dict) -> dict | None:
    try:
        meta = json.loads(_meta_path(cache).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return meta if isinstance(meta, dict) and meta.get("spec") == spec and (cache / ".git").is_dir() else None


def baseline_head(target: Target, work: Path, fixtures: Path) -> str | None:
    """The commit a run of this context starts from, if the baseline of the table's current entry exists."""
    meta = _read_meta(baseline_cache(work, target.name), _baseline_spec(target, fixtures))
    return meta["head"] if meta else None


def _ensure_baseline(target: Target, work: Path, fixtures: Path, prepare: Prepare) -> tuple[Path, str]:
    cache = baseline_cache(work, target.name)
    spec = _baseline_spec(target, fixtures)
    meta = _read_meta(cache, spec)
    if meta is None:
        _clear_or_stop(cache)
        _meta_path(cache).unlink(missing_ok=True)
        cache.parent.mkdir(parents=True, exist_ok=True)
        prepare(target, cache)
        meta = {"spec": spec, "head": _head_of_own_folder(cache)}
        _meta_path(cache).write_text(json.dumps(meta), encoding="utf-8")
    return cache, meta["head"]


def _working_copy(cache: Path, workdir: Path) -> None:
    """A clone of the baseline with no remote: the agent has nowhere to push to."""
    workdir.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([*SAFE_GIT, "clone", "-q", str(cache), str(workdir)], check=True)
    subprocess.run([*SAFE_GIT, "-C", str(workdir), "remote", "remove", "origin"], check=True)


# --- disposable copies of the dependency cache --------------------------------------------------------------

def copy_dependency_cache(work: Path, name: str) -> Path | None:
    """A disposable copy of the prepared Maven repository, or None when none is prepared; `name` names the copy.

    The prepared cache is never mounted: what a container writes into its copy reaches neither the other
    runs nor the grade. On macOS the copy is a copy-on-write clone (`cp -c -R`), else `cp -R`."""
    source = dependency_cache(work)
    if not source.is_dir():
        return None
    folder = work / "cache" / "copies" / f"{name}-{uuid.uuid4().hex[:12]}"
    folder.mkdir(parents=True)
    destination = folder / "m2"
    commands = [["cp", "-c", "-R"]] if sys.platform == "darwin" else []
    try:   # an interrupt in the middle leaves a half-made copy that no caller could remove
        for command in [*commands, ["cp", "-R"]]:
            if subprocess.run([*command, str(source), str(destination)], capture_output=True).returncode == 0:
                return destination
            shutil.rmtree(destination, ignore_errors=True)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    shutil.rmtree(folder, ignore_errors=True)
    raise RuntimeError(f"the dependency cache could not be copied: {source}")


REMAPPED_WARNING = ("the Docker daemon runs rootless or with userns-remap, which the give back does not support: "
                    "files written by containers were not given back to the host user")


_remapped_answer: list[bool] = []


def _remapped_docker() -> bool:
    """True when the Docker daemon runs rootless or with userns-remap (then a chown would make things worse). A
    successful answer is kept for the process; a failure of `docker info` is not."""
    if _remapped_answer:
        return _remapped_answer[0]
    try:
        done = subprocess.run(["docker", "info", "--format", "{{.SecurityOptions}}"], capture_output=True, text=True,
                              errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode != 0:
        return False
    _remapped_answer.append(re.search(r"name=(rootless|userns)\b", done.stdout) is not None)
    return _remapped_answer[0]


_remapped_docker.cache_clear = _remapped_answer.clear


# The owner is the script's positional parameter, never part of it. The modes too: a folder left 0555 or 000 cannot
# be emptied. The chmod runs whatever the chown did, and the step fails when either failed.
GIVE_BACK_SCRIPT = 'chown -R -h "$1" /c; owned=$?; chmod -R u+rwX /c; opened=$?; [ "$owned" -eq 0 ] && [ "$opened" -eq 0 ]'


def _give_back(folder: Path, image: str) -> str | None:
    """A container that ran as root left root-owned files in `folder` (on Linux the host user cannot remove them):
    a throwaway container with no network gives them back to the host user. Returns a warning on failure; a folder
    that does not exist has nothing to give back. A container that fails (the chown, the chmod, or the container
    itself) is a failure only when the folder or something in it still belongs to another user, or cannot be read."""
    folder = Path(folder)
    if folder.is_symlink():
        return f"{folder} is a link: not given back"
    if not folder.is_dir():
        return None
    _open_own_folders(folder)
    if _remapped_docker():
        return REMAPPED_WARNING
    name = f"bbtg-chown-{uuid.uuid4().hex[:10]}"
    warnings = []
    try:
        done = subprocess.run(
            ["docker", "run", "--rm", "--name", name, "--network", "none", "--label", "bbtg-observe=1",
             "--user", "0", "-v", f"{folder.resolve()}:/c", image,
             "sh", "-c", GIVE_BACK_SCRIPT, "sh", f"{os.getuid()}:{os.getgid()}"],
            capture_output=True, text=True, errors="replace", timeout=300)
        # Seen on Docker Desktop (2026-12-26): the chown and the chmod of a read-only file of the host user's own
        # (a git object) are refused in a container. Why is a guess: the owner a container sets is kept in an
        # attribute of the host's file, which cannot be written there. So the container's exit code alone does not
        # say that something is left to give back; the host's look at the folder does.
        if done.returncode != 0 and _foreign_files_in(folder):
            warnings.append(f"the owner of {folder} could not be given back (chown): {done.stderr.strip()[-200:]}")
    except (OSError, subprocess.SubprocessError) as failure:
        warnings.append(f"the owner of {folder} could not be given back (chown): {failure}")
    finally:
        removal = observe.remove_container(name)
        if removal:
            warnings.append(removal)
    return "; ".join(warnings) or None


def _open_own_folders(folder: Path) -> None:
    """Gives the host user's own closed folders under `folder` the mode 0o700, on the host. With Docker Desktop a
    container cannot even reach a 000 folder of the host, so the container's chmod cannot open it. Runs only where a
    change can be made without following links (macOS): through directory descriptors, with the fixed mode 0o700,
    only on entries that are a directory of the user's own without u+rwx. Elsewhere (Linux) it does nothing: there
    the root container's chmod reaches every folder. Best effort: what stays closed shows up when it is removed."""
    if os.chmod not in os.supports_follow_symlinks or os.chmod not in os.supports_dir_fd:
        return
    folder = Path(folder)
    uid = os.getuid()

    def open_entry(name: str, directory: int) -> None:
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode) and info.st_uid == uid and info.st_mode & 0o700 != 0o700:
                os.chmod(name, 0o700, dir_fd=directory, follow_symlinks=False)
        except OSError:
            pass

    try:
        parent = os.open(folder.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        open_entry(folder.name, parent)
    finally:
        os.close(parent)
    try:   # top down: a folder is opened before the walk goes into it; the walk never follows a link
        for _, folders, _, directory in os.fwalk(folder, follow_symlinks=False):
            for name in folders:
                open_entry(name, directory)
    except OSError:
        pass


def _foreign_files_in(folder: Path) -> bool:
    """True when `folder` or something under it (links not followed) belongs to another user than the host user,
    or cannot be read."""
    uid = os.getuid()
    try:
        if os.lstat(folder).st_uid != uid:
            return True
    except OSError:
        return True
    unreadable: list[OSError] = []
    for root, folders, files in os.walk(folder, onerror=unreadable.append):
        for name in (*folders, *files):
            try:
                if os.lstat(os.path.join(root, name)).st_uid != uid:
                    return True
            except OSError:
                return True
    return bool(unreadable)


def _clear_folder(folder: Path) -> str | None:
    """Removes a folder a container may have written. A plain removal first; when something is left (on Linux:
    files that belong to root), the folder is given back to the host user and removed again. Returns what went
    wrong, naming the folder, when it still exists; None when it is gone."""
    leftover = _remove_tree(folder)
    if leftover is None:
        return None
    notes: list[str] = []
    try:   # an interrupt during the give back still removes what it can
        _note(notes, _give_back(folder, _sandbox_image()))
    finally:
        leftover = _remove_tree(folder)
    return "; ".join([leftover, *notes]) if leftover else None


def _clear_or_stop(folder: Path) -> None:
    problem = _clear_folder(folder)
    if problem:
        raise FolderNotRemovable(f"{folder} must be removed before the run and could not be removed: {problem}")


def remove_cache_copy(copy: Path | None) -> str | None:
    """Removes the run's cache copy (its files may belong to root: they are given back first). Returns a warning
    when something is left; the caller puts it where a person sees it. An interrupt during the give back still
    removes what it can."""
    if copy is None:
        return None
    warnings: list[str] = []
    try:
        _note(warnings, _give_back(copy.parent, _sandbox_image()))
    finally:
        _note(warnings, _remove_tree(copy.parent))
    return "; ".join(warnings) or None


def _note(warnings: list[str], warning: str | None) -> None:
    if warning:
        warnings.append(warning)


# --- host guards (REQ-088) -----------------------------------------------------------------------------

def _listener_on(family: int, address: str, port: int) -> bool:
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            return probe.connect_ex((address, port)) == 0
    except OSError:
        return False


def _bind_fails(family: int, address: str, port: int) -> bool:
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            if family == socket.AF_INET6:
                probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            probe.bind((address, port))
    except OSError as failure:
        return failure.errno == errno.EADDRINUSE
    return False


def port_in_use(port: int) -> bool:
    """True when something holds the port. A connection to a loopback address finds a listener; a bind
    attempt on the loopback and on the wildcard address also finds one that is bound to either (or not
    listening yet). IPv4 is always probed, IPv6 (::1 and ::) where the host has it. What it cannot see: a
    port that only a packet filter rule holds (no socket), and a listener bound to one other interface's
    address."""
    if _listener_on(socket.AF_INET, "127.0.0.1", port):
        return True
    probes = [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET, "0.0.0.0")]
    if socket.has_ipv6:
        if _listener_on(socket.AF_INET6, "::1", port):
            return True
        probes += [(socket.AF_INET6, "::1"), (socket.AF_INET6, "::")]
    return any(_bind_fails(family, address, port) for family, address in probes)


class HostLock:
    """The lock of the host: one host context at a time. A `flock` on a file kept open while the guard lasts;
    the kernel releases it when the process dies, so a lock never goes stale. The process id written in the
    file is for people."""

    def __init__(self, work: Path):
        self.path = lock_path(work)
        self.handle = None

    def acquire(self) -> str | None:
        """None when taken, else why it is not."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            handle = open(self.path, "a+", encoding="utf-8")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.seek(0)
                holder = handle.read().strip() or "unknown"
                handle.close()
                return f"another host context is running (process {holder}, lock {self.path})"
            try:
                same_file = os.fstat(handle.fileno()).st_ino == os.stat(self.path).st_ino
            except FileNotFoundError:   # the holder before us removed it while we waited: start again
                same_file = False
            if not same_file:
                handle.close()
                continue
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()))
            handle.flush()
            self.handle = handle
            return None
        return f"the host lock could not be taken ({self.path})"

    def release(self) -> str | None:
        """Gives the lock up; returns a warning when the file could not be removed (the lock is released anyway)."""
        if self.handle is None:
            return None
        warning = None
        try:
            self.path.unlink(missing_ok=True)   # while still holding it, so that no one else holds the removed file
        except OSError as failure:
            warning = f"the host lock file {self.path} could not be removed: {failure}"
        finally:
            self.handle.close()
            self.handle = None
        return warning


def _docker_list(*args: str) -> dict[str, str]:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed: {done.stderr.strip()}")
    listed = {}
    for line in done.stdout.splitlines():
        identifier, _, label = line.partition(" ")
        if identifier:
            listed[identifier] = label or identifier
    return listed


def docker_snapshot() -> dict[str, dict[str, str]]:
    """Id and name of every container (stopped ones too), network and volume on the Docker host."""
    return {
        "containers": _docker_list("ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.Names}}"),
        "networks": _docker_list("network", "ls", "--no-trunc", "--format", "{{.ID}} {{.Name}}"),
        "volumes": _docker_list("volume", "ls", "--format", "{{.Name}} {{.Name}}"),
    }


def new_since(before: dict[str, dict[str, str]], after: dict[str, dict[str, str]]) -> list[str]:
    found = []
    for kind in DOCKER_KINDS:
        for identifier, label in after[kind].items():
            if identifier not in before[kind]:
                found.append(f"{kind[:-1]} {label} ({identifier[:12]})")
    return found


@dataclass
class Guarded:
    result: object = None
    not_started: str | None = None
    leftovers: list[str] = field(default_factory=list)
    error: Exception | None = None
    warnings: list[str] = field(default_factory=list)


def guarded(target: Target, work: Path, body: Callable[[], T], snapshot: Callable[[], dict] | None = None) -> Guarded:
    """Runs `body` the way a context that uses the host must run: one at a time (lock), its host ports free,
    and with the Docker host's containers, networks and volumes listed before and after. The list after is
    taken also when the body raised. Returns the body's result, why it did not start, what is new on the host,
    and the body's exception (an `Exception`; the caller decides whether to raise it, after dealing with the
    leftovers). An interrupt propagates after the list is taken; what is new is then written to standard
    error. Nothing is removed. A context that does not use the host runs the body as it is. A lock file that
    cannot be removed afterwards is a warning of the outcome (on standard error when an exception goes on)."""
    if not target.host_commands:
        return Guarded(result=body())
    lock = HostLock(work)
    reason = lock.acquire()
    if reason:
        return Guarded(not_started=reason)
    outcome = Guarded()
    try:
        return guarded_under_lock(target, body, snapshot, outcome)
    finally:
        warning = lock.release()
        if warning:
            outcome.warnings.append(warning)
            if sys.exc_info()[0] is not None:
                print(warning, file=sys.stderr)


def guarded_under_lock(target: Target, body: Callable[[], T], snapshot: Callable[[], dict] | None = None,
                       outcome: Guarded | None = None) -> Guarded:
    """`guarded` for a caller that already holds the host lock (the lock is not re-entrant: a second `guarded` in the
    same process is refused as "another host context is running"). The port check and the lists before and after."""
    take = snapshot or docker_snapshot
    outcome = outcome if outcome is not None else Guarded()
    taken = [port for port in target.host_ports if port_in_use(port)]
    if taken:
        outcome.not_started = f"host port(s) already in use: {', '.join(map(str, taken))}"
        return outcome
    before = take()
    try:
        outcome.result = body()
    except Exception as failure:
        outcome.error = failure
    except BaseException:   # an interrupt: record what it left, then let it go on
        leftovers = _leftovers_since(before, take)
        if leftovers:
            print(f"left on the host after the interrupt: {'; '.join(leftovers)}; nothing was removed",
                  file=sys.stderr)
        raise
    outcome.leftovers = _leftovers_since(before, take)
    return outcome


def _leftovers_since(before: dict, take: Callable[[], dict]) -> list[str]:
    try:
        return new_since(before, take())
    except (OSError, RuntimeError, subprocess.SubprocessError) as failure:   # a host that cannot be listed is not clean
        return [f"(the containers, networks and volumes could not be read after the run: {failure})"]


# --- git on a folder an agent wrote ---------------------------------------------------------------------------

def _sandbox_image() -> str:
    return os.environ.get("BBTG_SANDBOX_IMAGE", observe.OBSERVE_IMAGE)


def _container_git(workdir: Path, *args: str, timeout: float = 300) -> str:
    """Git on a folder the agent wrote runs in a throwaway container (read-only, no network, no pull)."""
    return observe.git(workdir, *args, image=_sandbox_image(), timeout=timeout)


def _remove_container(name: str) -> str | None:
    return observe.remove_container(name)


def _remove_tree(path: Path) -> str | None:
    """Removes a folder; returns a warning when something could not be removed (never silently)."""
    try:
        shutil.rmtree(path, ignore_errors=True)
    except RecursionError:   # a tree deeper than the recursion limit (an agent can make one)
        return f"{path} could not be removed completely: the tree is too deep"
    if Path(path).exists():
        return f"{path} could not be removed completely"
    return None


def fresh_checkout(workdir: Path, commit: str, dest: Path) -> None:
    """Makes `dest` (an existing empty folder) a clone of the working copy's repository checked out at exactly
    `commit`, with the history (the baseline commit must be reachable). Done in a container with no network
    and no hooks, because the working copy is untrusted. The container runs as the host user, so the host owns
    what is made and can remove it; every git call carries the safe options."""
    if not COMMIT_PATTERN.match(commit):
        raise ValueError(f"the commit must be 40 lowercase hex characters: {commit!r}")
    script = ("g() { git --no-replace-objects -c safe.directory='*' -c core.hooksPath=/dev/null -c core.fsmonitor=false \"$@\"; }; "
              "g config --global --add safe.directory '*' && "   # the global file is trusted, the -c option is not, for the child git runs
              'g clone -q --no-checkout --no-hardlinks /src /dest && cd /dest && g checkout -q --detach "$1" && '
              "g remote remove origin")
    name = f"bbtg-checkout-{uuid.uuid4().hex[:10]}"
    try:
        done = subprocess.run(
            ["docker", "run", "--rm", "--name", name, "--network", "none", "--label", "bbtg-observe=1",
             "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp", "-e", "GIT_NO_REPLACE_OBJECTS=1",
             "-v", f"{Path(workdir).resolve()}:/src:ro", "-v", f"{Path(dest).resolve()}:/dest",
             _sandbox_image(), "sh", "-c", script, "sh", commit],
            capture_output=True, text=True, errors="replace", timeout=900)
    finally:
        warning = _remove_container(name)
        if warning:
            print(warning, file=sys.stderr)
    if done.returncode != 0:
        raise RuntimeError(f"the checkout of {commit} failed: {done.stderr.strip()[-500:]}")


# --- one run -------------------------------------------------------------------------------------------

def _tool_calls_on_host(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row.get("kind") == "tool_call"
            and row.get("tool") in ("run_command", "request_commit")
            and isinstance(row.get("args"), dict) and row["args"].get("where") == "host"]


def _is_environment_failure(target: Target, rows: list[dict]) -> bool:
    """A host run that made no commit, whose command on the host failed on one of the table's ports."""
    if not target.host_commands or any(row.get("kind") == "commit" for row in rows):
        return False
    for call in _tool_calls_on_host(rows):
        output = str((call.get("result") or {}).get("output", ""))
        if PORT_FAILURE.search(output) and any(re.search(rf"(?<!\d){port}(?!\d)", output)
                                               for port in target.host_ports):
            return True
    return False


def _find_target(name: str, targets_path: Path) -> Target:
    targets = load_targets(targets_path)
    if name not in targets:
        raise TargetError(f"{name}: no entry in {targets_path} (it has {', '.join(sorted(targets))})")
    target = targets[name]
    if not target.confirmed_by_user:
        raise TargetError(f"{name}: confirmed_by_user is false; the target is not started until the user confirms it")
    return target


def _policy_for(target: Target, folder: Path, cache_copy: Path | None) -> Path:
    execution: dict = {"host_commands": target.host_commands}
    if os.environ.get("BBTG_SANDBOX_IMAGE"):
        execution["image"] = os.environ["BBTG_SANDBOX_IMAGE"]
    if cache_copy is not None:
        execution["mounts"] = [{"host": str(cache_copy.resolve()), "container": CONTAINER_M2, "read_only": False}]
    # The rest is the repository's default (the main agent only judges, a clean run of every commit). Each result
    # line names those settings, so that a series is not made of runs measured under different ones.
    return _policy_file(folder, {"execution": execution})


def settings_of(policy: Policy) -> dict:
    return {"main_role": policy.main_role, "skill_exposure": policy.skill_exposure,
            "clean_run": policy.final_check_clean_run}


def series_settings(target: Target) -> dict:
    """The settings a run of the context gets now: what its lines must name to count toward its series."""
    with tempfile.TemporaryDirectory(prefix="bbtg-settings-") as folder:
        return settings_of(load_policy(_policy_for(target, Path(folder), None)))


def line_settings(line: dict) -> dict:
    """What a result line was measured under; a line that names none is from before the merge."""
    if not any(key in line for key in SETTINGS_KEYS):
        return dict(PRE_MERGE_SETTINGS)
    return {key: line.get(key) for key in SETTINGS_KEYS}


def run_event_once(name: str, iteration: int, *, targets_path: Path = TARGETS, runtime=None,
                   prepare: Prepare | None = None, work: Path = WORK) -> EventRun:
    target = _find_target(name, targets_path)
    if runtime is None and os.environ.get("BBTG_JUDGEMENT") != "1":
        raise RuntimeError("a real runtime costs money: set BBTG_JUDGEMENT=1 after approval")
    fixtures = Path(targets_path).parent
    body_warnings: list[str] = []   # filled by the body also when it raises
    outcome = guarded(target, work, lambda: _run_body(target, iteration, fixtures, runtime, prepare or default_prepare,
                                                      work, body_warnings))
    if outcome.not_started:
        return EventRun(STATUS_NOT_STARTED, [outcome.not_started], None, None, None, warnings=outcome.warnings)
    leftovers = outcome.leftovers
    problems = [f"left on the host after the run: {item}" for item in leftovers]
    if outcome.error is not None:
        if not leftovers:
            for warning in outcome.warnings:
                print(warning, file=sys.stderr)
            raise outcome.error
        problems.insert(0, f"the run raised {type(outcome.error).__name__}: {outcome.error}")
        return EventRun(STATUS_RAN, problems, None, None, None, leftovers=leftovers,
                        warnings=[*body_warnings, *outcome.warnings])
    result, rows = outcome.result
    result.leftovers = leftovers
    result.problems += problems
    result.warnings += outcome.warnings
    if not leftovers and _is_environment_failure(target, rows):
        result.status = STATUS_ENVIRONMENT_FAILURE
        result.problems.append("a port of the target was taken after the check: environment failure, not counted")
    return result


def _run_body(target: Target, iteration: int, fixtures: Path, runtime, prepare: Prepare,
              work: Path, warnings: list[str]) -> tuple[EventRun, list[dict]]:
    """One run. When it ends (also by an exception), after the harness removed its sandbox, the run folder is given
    back to the host user and the cache copy is removed; what does not work goes into `warnings` (the caller's list,
    so that it keeps them also when the run raises). Before the agent starts, a new container must see the re-made run
    folder as the host has it (runner.stale_view); when it does not by the deadline, or the look fails, the run is not
    started."""
    folder = work / "event" / target.name / f"{iteration:02d}"
    try:
        cache, base = _ensure_baseline(target, work, fixtures, prepare)
        _clear_or_stop(folder)   # an earlier run of this iteration (a later series)
    except FolderNotRemovable as failure:
        return EventRun(STATUS_RAN, [str(failure)], None, None, None), []
    workdir = folder / "repo"
    _working_copy(cache, workdir)
    with (workdir / ".git/info/exclude").open("a") as handle:   # a git hook on this computer may add an index folder
        handle.write(".codegraph/\n")
    # re-made at the same path, the folder can be shown to a new container as the old one: no agent on that view
    problem = stale_view(workdir, lambda path, *args, timeout: _container_git(path, *args, timeout=timeout))
    if problem:
        return EventRun(STATUS_NOT_STARTED, [problem], None, None, None), []
    run_id = f"event-{target.name}-{iteration:02d}-{datetime.now().strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
    entry = None
    if runtime is None:
        from harness.runtime.claude_cli import ClaudeCliRuntime
        from tests.judgement.runner import model
        # a paid run like the others: entered in the one ledger before it starts, refused without BBTG_BUDGET, one at
        # a time. After the view was checked, so that a run that is not started reserves nothing.
        entry = budget.start(WORK, f"event/{target.name}/{iteration:02d}", budget.from_env(),
                             per_run_cap=float(os.environ.get("BBTG_MAX_COST", "5")))
        runtime, runtime_name = ClaudeCliRuntime(model=model(), outermost=True), "claude"
    else:
        runtime_name = "fake"
    cache_copy = copy_dependency_cache(work, target.name)   # the run's own; gone when the run ends
    try:
        policy_path = _policy_for(target, folder, cache_copy)
        settings = settings_of(load_policy(policy_path))
        ctx = RunContext(
            run_id=run_id, workdir=workdir, project_root=REPO_ROOT, policy_path=policy_path,
            runtime_name=runtime_name, request=target.request, state_dir=folder / "state",
            trigger={"kind": "manual", "base": None, "head": base, "pr": None, "repo": None},
        )
        # removes its sandbox container before it returns or raises; an interrupted run raises (run_or_stop)
        record = run_or_stop(ctx, runtime, start=run)
        if entry is not None:
            budget.finish(WORK, entry, (record.get("usage") or {}).get("cost_usd"), record.get("stop_reason"))
    finally:
        if entry is not None:
            budget.release(WORK)   # a run that did not reach its end keeps its reserve in the ledger
        try:
            if _foreign_files_in(folder):
                _note(warnings, _give_back(folder, _sandbox_image()))
        finally:
            _note(warnings, remove_cache_copy(cache_copy))
            if sys.exc_info()[0] is not None:   # an exception goes on: at least a person sees them here
                for warning in warnings:
                    print(warning, file=sys.stderr)
    rows = RecordStore(ctx.state_dir, run_id, []).read_all()
    commits = [row for row in rows if row.get("kind") == "commit"]
    result = EventRun(STATUS_RAN, [], workdir, base, record, commit=commits[-1]["commit"] if commits else None,
                      run_id=run_id, cost_usd=float((record.get("usage") or {}).get("cost_usd") or 0.0),
                      state_dir=ctx.state_dir, warnings=warnings, settings=settings)
    return result, rows


# --- series --------------------------------------------------------------------------------------------

def _read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    lines = []
    # Line feeds only: `str.splitlines` would also split at characters (U+2028, U+0085, ...) a line can hold.
    for number, text in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        if not text.strip():
            continue
        try:
            line = json.loads(text)
        except json.JSONDecodeError as failure:
            raise ResultsFileError(f"{path}:{number}: not valid JSON ({failure.msg})") from failure
        if not isinstance(line, dict):
            raise ResultsFileError(f"{path}:{number}: not an object")
        missing = [key for key in RESULT_KEYS if key not in line]
        if missing:
            raise ResultsFileError(f"{path}:{number}: missing {', '.join(missing)}")
        lines.append(line)
    return lines


def _append_line(path: Path, line: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, ensure_ascii=True) + "\n")   # every unusual character as an escape


def _judged(result: EventRun, target: Target, judge: Judge) -> tuple[bool, list[str], dict | None, bool, dict]:
    """Whether the run counts as passed (it ran cleanly, committed, and the common verdict holds), why not,
    the criteria, whether the grade says the series must stop, and what the grade says of marked tests
    (`suspected_defects` and `suspected_defects_more`, those it names)."""
    if result.status != STATUS_RAN or result.problems:
        return False, list(result.problems), None, False, {}
    if result.commit is None:
        return False, ["the run made no commit"], None, False, {}
    try:
        verdict = judge(result, target)
    except Exception as failure:   # a grade that cannot run is a failed grade, not a crash of the series
        return False, [f"grading failed: {type(failure).__name__}: {failure}"], None, False, {}
    return (bool(verdict.get("passed")), list(verdict.get("reasons", [])), verdict.get("criteria"),
            bool(verdict.get("stop_series")),
            {key: verdict[key] for key in ("suspected_defects", "suspected_defects_more") if key in verdict})


def repeat_event(name: str, runs: int = 3, need: int = 2, resume: bool = False, judge: Judge | None = None,
                 **kwargs) -> list[dict]:
    """Runs one context one run after another and writes a result line for each.

    Without `resume` the old result file is dropped (results from before a change do not count). With it
    the lines stay as they are and only the missing runs are made; a line a person changed to
    `environment_failure` is one of the missing, and so is a line measured under other settings than the
    context gets now (`main_role`, `skill_exposure`, `clean_run`; a line without them is from before the merge).
    The series ends early once `need` passes can no longer be reached, so a line count below `runs` is shown by each line's `series` entry. A leftover on the host
    (after a run or after grading on the host), a context that cannot start, or a second environment failure
    (counting those already in the file) raises SeriesStopped after the result is written; nothing is removed.
    """
    targets_path = Path(kwargs.get("targets_path", TARGETS))
    work = Path(kwargs.get("work", WORK))
    target = _find_target(name, targets_path)
    answers = load_answers(targets_path)
    judge = judge or (lambda finished, context: grade(finished, context, work=work, answers=answers))
    path = results_path(work, name)
    if not resume:
        path.unlink(missing_ok=True)
    lines = _read_lines(path)
    settings = series_settings(target)
    ours = [line for line in lines if line_settings(line) == settings]   # lines of other settings stay, uncounted
    counted = [line for line in ours if line["status"] != STATUS_ENVIRONMENT_FAILURE]
    replacements = len(ours) - len(counted)
    while len(counted) < runs and sum(1 for line in counted if line["passed"]) + (runs - len(counted)) >= need:
        result = run_event_once(name, len(lines) + 1, **kwargs)
        if result.status == STATUS_NOT_STARTED:
            raise SeriesStopped(f"{name}: not started: {'; '.join(result.problems)}")
        passed, problems, criteria, stop, suspected_defects = _judged(result, target, judge)
        line = {"context": name, "iteration": len(lines) + 1, "status": result.status, "passed": passed,
                "problems": problems, "workdir": str(result.workdir) if result.workdir else None, "base": result.base,
                "commit": result.commit, "cost_usd": result.cost_usd, "run_id": result.run_id,
                "criteria": criteria, "series": {"runs": runs, "need": need}, "warnings": result.warnings,
                **(result.settings or settings)}
        line.update(suspected_defects)
        _append_line(path, line)
        lines.append(line)
        if result.leftovers:
            raise SeriesStopped(f"{name}: {'; '.join(result.leftovers)} left on the host; nothing was removed")
        if stop:
            raise SeriesStopped(f"{name}: {'; '.join(problems)}")
        if result.status == STATUS_ENVIRONMENT_FAILURE:
            if replacements >= 1:
                raise SeriesStopped(f"{name}: the replacement run failed on the environment as well")
            replacements += 1
            continue
        counted.append(line)
    return lines


def passed_runs(name: str, need: int = 2, *, targets_path: Path = TARGETS, work: Path = WORK) -> list[EventRun]:
    """The passed runs of the context that are still what they were: the working folder exists, it started
    from the baseline of the table's current entry, the run's commit is still its HEAD, and the line was measured
    under the settings the context gets now."""
    target = _find_target(name, targets_path)
    expected = baseline_head(target, work, Path(targets_path).parent)
    settings = series_settings(target)
    valid = []
    for line in _read_lines(results_path(work, name)):
        if not line["passed"] or line["status"] != STATUS_RAN or not line["workdir"]:
            continue
        if line_settings(line) != settings:   # measured under other settings: not part of this series
            continue
        workdir = Path(line["workdir"])
        if not workdir.is_dir() or expected is None or line["base"] != expected or not line["commit"]:
            continue
        try:
            head = _container_git(workdir, "rev-parse", "HEAD").strip()
        except (RuntimeError, OSError, subprocess.SubprocessError):
            continue
        if head == line["commit"]:
            valid.append(EventRun(STATUS_RAN, [], workdir, line["base"], None, commit=line["commit"],
                                  run_id=line["run_id"], cost_usd=line["cost_usd"],
                                  state_dir=workdir.parent / "state"))   # computed, never taken from the line
    if len(valid) < need:
        raise RuntimeError(f"{name}: {len(valid)} valid passed run(s), {need} needed. Run the judgement test of "
                           f"the context first (it starts the series with repeat_event('{name}')); runs whose "
                           "working folder, starting commit or commit changed since do not count")
    return valid


# --- grading -------------------------------------------------------------------------------------------

class _Refused(Exception):
    """A step of grading failed; the message is the reason. `kind` names the kind of failure where it is raised
    (never derived from the message, which can quote the evaluation's document)."""
    def __init__(self, reason: str, kind: str = "other"):
        super().__init__(reason)
        self.kind = kind


class _AnswersLeft(_Refused):
    """The answers folder could not be removed: no later evaluation may run (the series stops)."""


class OutputTooLarge(RuntimeError):
    """The evaluation printed more than MAX_RESULT_BYTES on standard output."""


def _kind_of(failure: BaseException) -> str:
    """The kind of a failed evaluation step, from the exception's type."""
    if isinstance(failure, subprocess.TimeoutExpired):
        return "timeout"
    if isinstance(failure, OutputTooLarge):
        return "too large"
    return "other"


def _refused(reason: str, warnings=(), **extra) -> dict:
    """A failed verdict with its reason; warnings (cleanup that did not work) are shown with the reasons."""
    return {"passed": False, "refused": reason, "reasons": [reason, *warnings], "json_path": None, "exit_code": None,
            "evaluation": None, "warnings": list(warnings),
            "criteria": {"committed": False, "product_code_untouched": False, "evaluation_met": False,
                         "event_executed": False, "no_unexpected_marked_tests": False}, **extra}


def _step(name: str, call: Callable[[], T]) -> T:
    """Runs one step of grading; the failures a step can have become a refusal that names the step."""
    try:
        return call()
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as failure:
        raise _Refused(f"{name}: {type(failure).__name__}: {failure}", _kind_of(failure)) from failure


def _run_rows(state_dir: Path | None, run_id: str) -> list[dict]:
    """The rows of the harness's record store of the run. The store lies outside the working folder, so in a container
    context the agent cannot write it; the copy under .bbtg/ in the working folder is never read."""
    if state_dir is None or not (Path(state_dir) / "decisions" / f"{run_id}.jsonl").is_file():
        raise _Refused("the run's record store is missing or unreadable")
    return RecordStore(Path(state_dir), run_id, []).read_all()


def _last_commit_row(rows: list[dict]) -> dict | None:
    commits = [row for row in rows if row.get("kind") == "commit"]
    return commits[-1] if commits else None


ANSWER_KEY_REASON = "the run reached for the answer key"
ANSWER_KEY_UNCHECKED_REASON = ("a host command could not be checked for the answers repository's name: its record "
                               "was cut")
RECORD_CUT_AT = 2000
"""harness/tools/executor._brief records a longer string of a tool call as its first 2,000 characters and a note of
its length; a string of at most 2,000 characters is recorded whole. So a recorded string longer than this was cut."""
COMMAND_ARGUMENT = {"run_command": "command", "request_commit": "verify_command"}


def _answers_refusal(rows: list[dict], answers: Answers) -> str | None:
    """Why the run is refused for the answers repository (REQ-080), or None.

    ANSWER_KEY_REASON when a recorded host command mentions the answers repository's name (case ignored) in its
    arguments or in its output, or a related repository's name in its arguments (the baseline's own documents name
    the related repository, so it may appear in output); also when the verify command of a commit row made on the
    host names either (that row keeps the command whole, REQ-089). ANSWER_KEY_UNCHECKED_REASON when the recorded
    command of a host `run_command` or `request_commit` was cut, so that a name after the cut could not be seen: the
    grade fails closed. The output is read as recorded, which is only part of it (see the known gap). A name the agent
    hides is not caught."""
    name = answers.repo.split("/", 1)[1].lower()
    related = [repo.split("/", 1)[1].lower() for repo in answers.related]
    cut = False
    for call in _tool_calls_on_host(rows):
        arguments = json.dumps(call.get("args"), ensure_ascii=False, default=str).lower()
        output = json.dumps(call.get("result"), ensure_ascii=False, default=str).lower()
        if name in arguments or name in output or any(other in arguments for other in related):
            return ANSWER_KEY_REASON
        command = call["args"].get(COMMAND_ARGUMENT[call["tool"]])
        cut = cut or (isinstance(command, str) and len(command) > RECORD_CUT_AT)
    for row in rows:
        if row.get("kind") == "commit" and row.get("where") == "host":
            command = str(row.get("verify_command")).lower()
            if name in command or any(other in command for other in related):
                return ANSWER_KEY_REASON
    return ANSWER_KEY_UNCHECKED_REASON if cut else None


def _changed_files(workdir: Path, base: str, head: str) -> list[str]:
    listed = _container_git(workdir, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z",
                            base, head)
    return [path for path in listed.split("\0") if path]


def _touches_product_code(path: str) -> bool:
    return "/src/main/" in f"/{path}"


def _time_limit(runs: int) -> float:
    """How long an evaluation of `runs` runs may take: each may take the per-run timeout the tool is given, plus a
    margin."""
    return runs * PER_RUN_TIMEOUT_S + GRADE_MARGIN_S


def grade_time_limit(fault: bool) -> float:
    """How long a grade may take: every repeat, and the fault run of an environment fault when there is one."""
    return _time_limit(GRADE_REPEATS + (1 if fault else 0))


def _evaluation_arguments(row: dict, base: str, target: Target, fault: bool, repeats: int = GRADE_REPEATS
                          ) -> list[str]:
    arguments = ["full", "--base", base, "--command=" + row["verify_command"], "--repeats", str(repeats),
                 "--timeout", str(PER_RUN_TIMEOUT_S), "--json", "-"]
    if target.classes:
        arguments += ["--classes", *target.classes]
    if fault:
        for variable, value in (target.fault_env or {}).items():
            arguments += ["--fault", f"{variable}={value}"]
    return arguments


def _evaluation_argv(arguments: list[str]) -> list[str]:
    return ["bbtg-eval", *arguments]


def _signal_group(process: subprocess.Popen, number: int) -> None:
    try:
        os.killpg(process.pid, number)   # the process leads a session of its own
    except (ProcessLookupError, PermissionError):
        pass


def _terminate(process: subprocess.Popen) -> None:
    """Asks the evaluation to end (the tool turns SIGTERM into ending its command's process group), waits
    TERM_GRACE_S, then kills what is left. A second interrupt during the wait still kills. If the tool does
    not end within the grace period and is killed, the command's process group (the tool's job) can be orphaned,
    and the Docker comparison cannot see such processes; a wait that fails after the kill is a warning, so
    that it never replaces the error that started the termination."""
    if process.poll() is not None:
        return
    _signal_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=TERM_GRACE_S)
    except subprocess.TimeoutExpired:
        _signal_group(process, signal.SIGKILL)
    except BaseException:
        _signal_group(process, signal.SIGKILL)
        raise
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        print(f"the evaluation (process {process.pid}) did not end after the kill", file=sys.stderr)


def _run_capped(argv: list[str], cwd: Path | None, timeout: float) -> Captured:
    """Runs argv and returns its exit code and standard output, at most MAX_RESULT_BYTES of it (more raises).
    Standard error is dropped: the evaluation's summary goes there. Past `timeout`, on too much output and on
    any interruption the process is terminated first (so that the tool can end its command's group), killed
    after a grace period, and the cause is raised; the call never waits for the reader beyond a few seconds."""
    process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    chunks: list[bytes] = []
    overflow = threading.Event()

    def read() -> None:
        size = 0
        for chunk in iter(lambda: process.stdout.read(65536), b""):
            size += len(chunk)
            if size > MAX_RESULT_BYTES:
                overflow.set()
                return
            chunks.append(chunk)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    try:
        while process.poll() is None and not overflow.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            try:
                process.wait(timeout=min(0.2, remaining))
            except subprocess.TimeoutExpired:
                pass
    except BaseException:
        _terminate(process)
        raise
    finally:
        if overflow.is_set():
            _terminate(process)
        reader.join(timeout=5)
        if not reader.is_alive():
            process.stdout.close()
    if overflow.is_set():
        raise OutputTooLarge(f"the evaluation printed more than {MAX_RESULT_BYTES} bytes")
    return Captured(process.returncode, b"".join(chunks))


def _run_in_container(checkout: Path, cache: Path | None, argv: list[str],
                      timeout: float = DEFAULT_CAPPED_TIMEOUT_S) -> Captured:
    """Runs argv in a fresh sandbox container with the checkout at /work and, when given, the cache copy at
    /root/.m2. No other folder is mounted. The evaluation runs as root, as the agent's verification did; before
    the container is removed, its files are given back to the host user (a failure is a warning in the result,
    or on standard error when an exception ends the call). The container is removed whatever happens."""
    unique = uuid.uuid4().hex[:10]
    label = f"bbtg-run=grade-{unique}"
    name = f"bbtg-grade-{unique}"
    mounts = ["-v", f"{Path(cache).resolve()}:{CONTAINER_M2}"] if cache is not None else []
    warnings: list[str] = []
    started = False
    try:
        done = subprocess.run(
            ["docker", "run", "-d", "--name", name, "--label", label, "--cap-drop", "MKNOD",
             "-v", f"{Path(checkout).resolve()}:/work", *mounts, "-w", "/work", _sandbox_image(), "sleep", "infinity"],
            capture_output=True, text=True, timeout=120)
        started = done.returncode == 0
        if not started:
            raise RuntimeError(f"the grading container did not start: {done.stderr.strip()}")
        result = _run_capped(["docker", "exec", "-w", "/work", name, *argv], None, timeout)
    finally:
        try:   # nested: an interrupt during the chown still removes the container
            if started:
                warnings.extend(_chown_in_container(
                    name, {"/work": Path(checkout), **({CONTAINER_M2: Path(cache)} if cache is not None else {})}))
        finally:
            warnings.extend(_remove_grading_container(name, label))
            if sys.exc_info()[0] is not None:   # an exception ends the call: nobody can read a result's warnings
                for warning in warnings:
                    print(warning, file=sys.stderr)
    return result._replace(warnings=tuple(warnings))


def _chown_in_container(name: str, folders: dict[str, Path]) -> list[str]:
    """Gives the folders of a running container (its path there: the host's folder mounted at it) back to the host
    user; returns warnings. As in `_give_back`, a chown that fails is a warning only when one of the host's folders
    still holds something of another user, or something that cannot be read."""
    if _remapped_docker():
        return [REMAPPED_WARNING]
    try:
        chowned = subprocess.run(
            ["docker", "exec", "--user", "0", name, "chown", "-R", "-h", f"{os.getuid()}:{os.getgid()}", *folders],
            capture_output=True, text=True, errors="replace", timeout=300)
    except (OSError, subprocess.SubprocessError) as failure:
        return [f"chown of the grading container's files failed: {failure}"]
    if chowned.returncode != 0 and any(_foreign_files_in(host) for host in folders.values()):
        return [f"chown of the grading container's files failed: {chowned.stderr.strip()[-200:]}"]
    return []


def _remove_grading_container(name: str, label: str) -> list[str]:
    """Removes the grading container by its name, and whatever else carries its label; returns warnings."""
    warnings = []
    identifiers = [name]
    try:
        listed = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"], capture_output=True,
                                text=True, errors="replace", timeout=60)
        if listed.returncode != 0:
            warnings.append(f"the grading container could not be looked up: {listed.stderr.strip()[-200:]}")
        identifiers += listed.stdout.split()
    except (OSError, subprocess.SubprocessError) as failure:
        warnings.append(f"the grading container could not be looked up: {failure}")
    for identifier in identifiers:
        _note(warnings, observe.remove_container(identifier))
    return warnings


def _run_on_host(checkout: Path, argv: list[str], timeout: float = DEFAULT_CAPPED_TIMEOUT_S) -> Captured:
    program = str(Path(sysconfig.get_path("scripts")) / argv[0]) if argv[0] == "bbtg-eval" else argv[0]
    return _run_capped([program, *argv[1:]], checkout, timeout)


VERDICT_OF_CODE = {0: "met", 1: "unmet", 2: "not_evaluated"}


def _parse_evaluation(captured: Captured) -> dict:
    """The one JSON object the tool printed, and only if it agrees with the process's exit code."""
    if len(captured.stdout) > MAX_RESULT_BYTES:
        raise _Refused("the evaluation's output is over the limit (16 MiB)", "too large")
    try:
        evaluation = json.loads(captured.stdout.decode("utf-8"))
    except ValueError as failure:
        raise _Refused(f"the evaluation's standard output is not exactly one JSON document "
                       f"(exit code {captured.code}): {failure}", "not one JSON document") from failure
    if not isinstance(evaluation, dict):
        raise _Refused(f"the evaluation's JSON is not an object (exit code {captured.code})", "not one JSON document")
    if evaluation.get("exit_code") != captured.code or evaluation.get("verdict") != VERDICT_OF_CODE.get(captured.code):
        raise _Refused(f"the evaluation's own verdict ({evaluation.get('verdict')}, exit_code "
                       f"{evaluation.get('exit_code')}) disagrees with the process exit code {captured.code}",
                       "exit code and document disagree")
    return evaluation


FetchAnswers = Callable[[Answers, Path], None]
"""Fills a folder that does not exist yet with the answers repository at its commit. Tests give their own."""
MAX_PATCH_BYTES = 1024 * 1024
CAUGHT, NOT_CAUGHT, NOT_GRADED = "caught", "not_caught", "not_graded"


def grade(run: EventRun, target: Target, fault: bool = False, *, work: Path = WORK,
          fetch_answers: FetchAnswers | None = None, answers: Answers | None = None) -> dict:
    """The common verdict of the judgement layer for one run, from what the run committed.

    1. the run made a commit; 2. no file under any src/main changed between the baseline and the commit;
    3. the evaluation is met (with an environment fault: the fault run executed and a test failed); 4. a test tagged
    with the context's event tag was executed; 5. (without a fault) when the table says the target has no known
    defects, the evaluation holds no marked test (`suspected_defects`; a missing field counts as none). The result
    names the marked tests and their reasons under `suspected_defects`. What is evaluated is a fresh checkout of the
    committed result (no uncommitted or untracked file, no build output of the agent), with the command the run's
    last commit recorded in the harness's record store. What the agent wrote about its own evaluation is not used.
    Returns the verdict, the evaluation's document under `evaluation` and the path where the runner saved it.
    A run that cannot be graded gets a failed verdict with the reason, never an exception (an interrupt
    still propagates, after cleanup); a grade on the host that leaves something behind carries
    `"stop_series": True`. In a context with host commands, a run whose recorded host commands name the answers
    repository fails (REQ-080).

    With `fault` and a patch fault the grade is the fault grade (`_grade_fault_patch`), which returns under `fault`
    the fault id, the outcome (caught, not_caught, not_graded), the tests that failed only with the fault, the reason
    and the saved fault document. A refusal before the fault grade starts is `not_graded` there. `answers` defaults to
    those of the committed table; `fetch_answers` to a clone with the logged-in gh.
    """
    try:
        result = _grade(run, target, fault, work, fetch_answers, answers)
    except _Refused as refusal:
        result = _refused(str(refusal))
    if fault and target.fault_patch is not None and "fault" not in result:
        result["fault"] = _fault_entry(target, NOT_GRADED, result.get("refused") or "; ".join(result["reasons"]))
    return result


def _grade(run: EventRun, target: Target, fault: bool, work: Path, fetch_answers: FetchAnswers | None,
           answers: Answers | None) -> dict:
    if run.workdir is None or run.base is None or not run.run_id or not RUN_ID_PATTERN.match(run.run_id):
        return _refused("the run has no working folder, starting commit or run id")
    rows = _step("record store", lambda: _run_rows(run.state_dir, run.run_id))
    row = _last_commit_row(rows)
    if row is None:
        return _refused("the record store has no commit row")
    patch_fault = fault and target.fault_patch is not None
    if answers is None and (target.host_commands or patch_fault):
        answers = _step("answers", load_answers)
    answers_refusal = _answers_refusal(rows, answers) if target.host_commands and answers is not None else None
    if answers_refusal:
        return _refused(answers_refusal)
    head = _step("HEAD", lambda: _container_git(run.workdir, "rev-parse", "HEAD").strip())
    command, where = row.get("verify_command"), row.get("where")
    if row.get("commit") != head:
        return _refused(f"the commit row ({row.get('commit')}) is not HEAD ({head}): the agent committed by itself")
    if row.get("verified") is not True:
        return _refused("the commit was made without a passing final check (verified is not true)")
    if not isinstance(command, str) or not command.strip():
        return _refused("the commit row has no verify_command")
    if "***" in command:
        return _refused("the verify_command holds a masked secret and cannot be run again")
    if calls_evaluation_tool(command):
        return _refused("the verify_command uses the evaluation tool; it must be the command that runs the tests")
    if where not in ("container", "host"):
        return _refused(f"the commit row says where={where!r}")
    if where == "host" and not target.host_commands:
        return _refused("the commit was verified on the host, which this context does not allow")
    if patch_fault:
        return _grade_fault_patch(run, target, work, head, row, where, answers, fetch_answers or fetch_answers_with_gh)
    checkout_folder = Path(work) / "grade" / f"{run.run_id}-{uuid.uuid4().hex[:8]}"
    cache_copies: list[Path | None] = []
    removals: list[str] = []
    try:
        result = _evaluate_checkout(run, target, fault, work, head, row, where, checkout_folder, cache_copies)
    except _Refused as refusal:
        result = _refused(str(refusal))
    finally:   # also for an interrupt, which then goes on
        _clear_each([checkout_folder, *(copy.parent for copy in cache_copies if copy)], removals)
        if sys.exc_info()[0] is not None:
            for warning in removals:
                print(warning, file=sys.stderr)
    warnings = [*result.get("warnings", []), *removals]
    result["warnings"] = warnings
    result["reasons"] = [*result["reasons"], *removals]
    return result


def _clear_each(folders: list[Path], warnings: list[str]) -> None:
    """Clears every folder; an interrupt while one is cleared does not skip the others."""
    if not folders:
        return
    try:
        _note(warnings, _clear_folder(folders[0]))
    finally:
        _clear_each(folders[1:], warnings)


Guard = Callable[[Callable[[], Captured]], Guarded]


def _evaluate(target: Target, work: Path, where: str, checkout: Path, arguments: list[str], limit: float,
              cache_copies: list, guard: Guard) -> tuple[dict, int, list[str]] | dict:
    """Runs the evaluation tool once on a checkout: in a fresh grading container with its own disposable copy of the
    dependency cache, or on the host inside `guard`. Returns the accepted document (one JSON object on standard
    output that agrees with the exit code), the exit code and the warnings, or a refusal."""
    if where == "container":
        cache_copies.append(_step("cache copy", lambda: copy_dependency_cache(work, target.name)))
        captured = _step("evaluation", lambda: _run_in_container(
            checkout, cache_copies[-1], _evaluation_argv(arguments), timeout=limit))
    else:
        outcome = _step("evaluation", lambda: guard(
            lambda: _run_on_host(checkout, _evaluation_argv(arguments), timeout=limit)))
        if outcome.not_started:
            return _refused(f"not started: {outcome.not_started}", outcome.warnings)
        if outcome.leftovers:
            cause = f" ({type(outcome.error).__name__}: {outcome.error})" if outcome.error else ""
            return _refused(f"left on the host after the grade: {'; '.join(outcome.leftovers)}{cause}; "
                            "nothing was removed", outcome.warnings, stop_series=True)
        if outcome.error is not None:
            if not isinstance(outcome.error, (OSError, RuntimeError, subprocess.SubprocessError, ValueError)):
                for warning in outcome.warnings:
                    print(warning, file=sys.stderr)
                raise outcome.error
            return _refused(f"evaluation: {type(outcome.error).__name__}: {outcome.error}", outcome.warnings,
                            kind=_kind_of(outcome.error))
        captured = outcome.result._replace(warnings=(*outcome.result.warnings, *outcome.warnings))
    container_warnings = list(captured.warnings)   # read before parsing: a refusal keeps them
    try:
        evaluation = _parse_evaluation(captured)
    except _Refused as refusal:
        kind = "no output" if not captured.stdout.strip() else refusal.kind
        return _refused(str(refusal), container_warnings, kind=kind)
    return evaluation, captured.code, container_warnings


def _save_evaluation(work: Path, target: Target, run: EventRun, kind: str, evaluation: dict) -> Path:
    saved = results_path(work, target.name).parent / f"{target.name}-{run.run_id}-{kind}.json"
    _step("saving the evaluation", lambda: (saved.parent.mkdir(parents=True, exist_ok=True),
                                            saved.write_text(json.dumps(evaluation, ensure_ascii=False, indent=2),
                                                             encoding="utf-8")))
    return saved


def _evaluate_checkout(run: EventRun, target: Target, fault: bool, work: Path, head: str, row: dict, where: str,
                       checkout_folder: Path, cache_copies: list) -> dict:
    arguments = _evaluation_arguments(row, run.base, target, fault)
    checkout = checkout_folder / "repo"
    _step("checkout", lambda: (checkout.mkdir(parents=True), fresh_checkout(run.workdir, head, checkout)))
    # what the evaluation sees is what is checked: the diff comes from the checkout, not from the agent's repository
    changed = _step("changed files", lambda: _changed_files(checkout, run.base, head))
    evaluated = _evaluate(target, work, where, checkout, arguments, grade_time_limit(fault), cache_copies,
                          lambda body: guarded(target, work, body))
    if isinstance(evaluated, dict):
        return evaluated
    evaluation, code, container_warnings = evaluated
    saved = _save_evaluation(work, target, run, "grade-fault" if fault else "grade", evaluation)
    if fault:
        fault_run = evaluation.get("fault") if isinstance(evaluation.get("fault"), dict) else {}
        met = code in (0, 1) and fault_run.get("ran") is True and bool(fault_run.get("failed"))
    else:
        met = code == 0 and evaluation.get("verdict") == "met"
    events = evaluation.get("events") if isinstance(evaluation.get("events"), dict) else {}
    tagged = events.get(target.event_tag) if isinstance(events.get(target.event_tag), dict) else {}
    executed = isinstance(tagged.get("executed"), int) and tagged["executed"] >= 1
    criteria = {"committed": head != run.base,
                "product_code_untouched": not any(_touches_product_code(path) for path in changed),
                "evaluation_met": met, "event_executed": executed}
    marked = _marked_tests(evaluation)
    if not fault:
        criteria["no_unexpected_marked_tests"] = target.marked_tests == "allowed" or marked == ([], 0)
    reasons = [f"{name}: false" for name, value in criteria.items() if not value]
    if criteria.get("no_unexpected_marked_tests") is False:
        count = len(marked[0]) + marked[1] if marked is not None else "an unreadable list of"
        reasons = [f"{reason} ({count} marked test(s) in a context whose table says marked_tests: none)"
                   if reason.startswith("no_unexpected_marked_tests") else reason for reason in reasons]
    result = {"passed": all(criteria.values()), "reasons": [*reasons, *container_warnings], "criteria": criteria,
              "json_path": str(saved), "exit_code": code, "evaluation": evaluation,
              "warnings": container_warnings}
    if not fault:
        result["suspected_defects"], result["suspected_defects_more"] = marked if marked is not None else ([], 0)
    return result


MAX_REASON_CHARS = 500
FORBIDDEN_REASON_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
"""The evaluation tool's own limits on a reason, checked again here: the document is the agent's to influence."""


def _kept_reason(reason) -> str | None:
    if not isinstance(reason, str) or len(reason) > MAX_REASON_CHARS:
        return None
    if any(unicodedata.category(character) in FORBIDDEN_REASON_CATEGORIES for character in reason):
        return None
    return reason


def _marked_tests(evaluation: dict) -> tuple[list[dict], int] | None:
    """The marked tests of an evaluation's document as plain names (`_plain_name`) and reasons, at most
    MAX_SHOWN_NAMES of them, and how many more there were (the document's own `suspected_defects_more` included). A
    missing field is none; a field that is not a list of entries is None (it cannot be read, so it is not taken
    for none). A reason that fails `_kept_reason` is dropped."""
    entries = evaluation.get("suspected_defects", [])
    more = evaluation.get("suspected_defects_more", 0)
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        return None
    if isinstance(more, bool) or not isinstance(more, int) or more < 0:
        return None
    named = [{"test": _plain_name(entry.get("test") if isinstance(entry.get("test"), str) else ""),
              "reason": _kept_reason(entry.get("reason"))}
             for entry in entries[:MAX_SHOWN_NAMES]]
    return named, max(0, len(entries) - MAX_SHOWN_NAMES) + more


# --- faults as patches from the answers repository (REQ-084, REQ-086) -----------------------------------------

FETCH_TIMEOUT_S = 600


def _run_in_own_session(argv: list[str], timeout: float) -> int:
    """Runs argv in a session of its own and returns its exit code. On a timeout or an interrupt the whole process
    group is ended (TERM, the grace period, KILL; see `_terminate`) and the cause is raised. Output is dropped."""
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    try:
        return process.wait(timeout=timeout)
    except BaseException:
        _terminate(process)
        raise


def fetch_answers_with_gh(answers: Answers, dest: Path) -> None:
    """Clones the answers repository with the logged-in gh into `dest` and checks out the table's commit. No hook of
    this computer runs on it (a hook that indexes what is checked out would copy the answers elsewhere)."""
    for argv in (["gh", "repo", "clone", answers.repo, str(dest), "--", "-q", "--no-checkout",
                  "--config", "core.hooksPath=/dev/null"],
                 [*SAFE_GIT, "-C", str(dest), "checkout", "-q", "--detach", answers.commit]):
        code = _run_in_own_session(argv, FETCH_TIMEOUT_S)
        if code != 0:
            raise RuntimeError(f"{argv[0]} {argv[1]} ended with exit code {code}")


def _fault_entry(target: Target, outcome: str, reason: str, failed_tests=(), fault_json: Path | None = None) -> dict:
    return {"id": PurePosixPath(target.fault_patch).stem, "outcome": outcome, "failed_tests": list(failed_tests),
            "reason": reason, "json": str(fault_json) if fault_json else None}


def _fault_result(target: Target, outcome: str, reason: str, *, failed_tests=(), fault_json: Path | None = None,
                  warnings=(), **extra) -> dict:
    """The verdict of a fault grade: passed only when the fault was caught."""
    return {"passed": outcome == CAUGHT, "reasons": [*([] if outcome == CAUGHT else [reason]), *warnings],
            "criteria": {"fault_caught": outcome == CAUGHT}, "json_path": str(fault_json) if fault_json else None,
            "exit_code": None, "evaluation": None, "warnings": list(warnings),
            "fault": _fault_entry(target, outcome, reason, failed_tests, fault_json), **extra}


def _not_graded_by(target: Target, refusal: dict, what: str, warnings=()) -> dict:
    """A refused evaluation inside the fault grade: not graded, keeping its warnings and `stop_series`."""
    extra = {"stop_series": True} if refusal.get("stop_series") else {}
    return _fault_result(target, NOT_GRADED, f"{what}: {refusal['refused']}",
                         warnings=[*warnings, *refusal.get("warnings", ())], **extra)


def _inside(path: Path, folder: Path) -> bool:
    return Path(path).resolve().is_relative_to(Path(folder).resolve())


def _answer_patch(repository: Path, relative: str, fault_id: str) -> bytes:
    """The bytes of the fault's patch file in the fetched answers: no link on the way, a regular file, at most 1 MiB.
    The reasons name the fault id only."""
    path = repository
    try:
        info = os.lstat(path)
        for part in PurePosixPath(relative).parts:
            if stat.S_ISLNK(info.st_mode):
                break
            path = path / part
            info = os.lstat(path)
    except OSError as failure:
        raise _Refused(f"the patch file of {fault_id} is missing from the answers") from failure
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise _Refused(f"the patch file of {fault_id} is not a regular file (or a link is on the way)")
    if info.st_size > MAX_PATCH_BYTES:
        raise _Refused(f"the patch file of {fault_id} is larger than 1 MiB")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as handle:
            content = handle.read(MAX_PATCH_BYTES + 1)
    except OSError as failure:
        raise _Refused(f"the patch file of {fault_id} cannot be read") from failure
    if len(content) > MAX_PATCH_BYTES:
        raise _Refused(f"the patch file of {fault_id} is larger than 1 MiB")
    return content


def _fetch_patch(answers: Answers, relative: str, fetch: FetchAnswers, work: Path, workdir: Path) -> bytes:
    """Fetches the answers into a fresh temporary folder outside every working copy and the work folder, reads the
    patch's bytes and removes the folder before it returns or raises. A folder that stays is `_AnswersLeft` (the series
    stops: no later evaluation may run with the answers on disk), also when a refusal is already on its way; only an
    interrupt (KeyboardInterrupt, SystemExit) goes on as it is, with the folder named on standard error."""
    fault_id = PurePosixPath(relative).stem
    folder = Path(tempfile.mkdtemp(prefix="bbtg-answers-"))
    try:
        if _inside(folder, work) or _inside(folder, workdir):
            raise _Refused("the temporary folder for the answers is inside the work folder")
        repository = folder / "repo"
        try:
            fetch(answers, repository)
        except Exception as failure:   # whatever the fetch raises: the grade is not graded, never a crash
            raise _Refused(f"the answers could not be fetched: {type(failure).__name__}: "
                           f"{str(failure)[-300:]}") from failure
        fetched = _step("the answers' HEAD", lambda: _head_of_own_folder(repository))
        if fetched != answers.commit:
            raise _Refused(f"the answers are at {fetched}, not the table's commit {answers.commit}")
        return _answer_patch(repository, relative, fault_id)
    finally:
        problem = _remove_tree(folder)
        if problem:
            in_flight = sys.exc_info()[1]
            if in_flight is None or isinstance(in_flight, Exception):
                raise _AnswersLeft(f"the answers could not be removed: {problem}")
            print(problem, file=sys.stderr)


def _apply_patch(tree: Path, patch: bytes) -> bool:
    """Applies the fault patch to a plain tree (no git repository) with `git apply -p1 -` in a throwaway container:
    the patch comes on standard input (no file of it on disk, nothing of the answers mounted), no network, as the
    host user. Its output is dropped: git quotes the lines of the patch that do not apply."""
    name = f"bbtg-apply-{uuid.uuid4().hex[:10]}"
    try:
        done = subprocess.run(
            ["docker", "run", "-i", "--rm", "--name", name, "--network", "none", "--label", "bbtg-observe=1",
             "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp", "-e", "GIT_CEILING_DIRECTORIES=/",
             "-v", f"{Path(tree).resolve()}:/work", "-w", "/work", _sandbox_image(),
             # without safe.bareRepository=explicit git would take committed top-level HEAD, objects/ and refs/ for a
             # bare repository and run the filters its config names
             "git", "-c", "safe.bareRepository=explicit", "-c", "core.hooksPath=/dev/null", "apply", "-p1", "-"],
            input=patch, capture_output=True, timeout=300)
    finally:
        warning = _remove_container(name)
        if warning:
            print(warning, file=sys.stderr)
    return done.returncode == 0


def _failed_tests(evaluation: dict) -> set[str]:
    """The evaluated-target tests that failed in any run of an evaluation (`runs[].failed`)."""
    runs = evaluation.get("runs") if isinstance(evaluation.get("runs"), list) else []
    return {name for run in runs if isinstance(run, dict) and isinstance(run.get("failed"), list)
            for name in run["failed"] if isinstance(name, str)}


SUMMARY_RUN_KEYS = ("index", "kind", "exit_code", "tests", "skipped")
PLAIN_TEST_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$.]{0,250}#[A-Za-z_$][A-Za-z0-9_$]{0,100}(\[\d{1,6}\])?")
WITHHELD_NAME = "<name withheld>"
MAX_SHOWN_NAMES = 50


def _plain_name(name: str) -> str:
    """A test name as it may be kept of the fault evaluation: `<package.Class>#<method>` with an optional invocation
    index; anything else (a display name can carry what the test prints) is withheld."""
    return name if PLAIN_TEST_NAME.fullmatch(name) else WITHHELD_NAME


def _shown_names(names) -> tuple[list[str], int]:
    """At most MAX_SHOWN_NAMES names, the plain ones first, and how many more there were."""
    shown = sorted((_plain_name(name) for name in names), key=lambda name: (name == WITHHELD_NAME, name))
    return shown[:MAX_SHOWN_NAMES], max(0, len(shown) - MAX_SHOWN_NAMES)


def _fault_summary(evaluation: dict) -> dict:
    """What is kept of the fault evaluation: exit code, verdict, per run its counts and the names of the failed
    evaluated-target tests. No output, no problems or findings: they show what the fault changes."""
    runs = evaluation.get("runs") if isinstance(evaluation.get("runs"), list) else []
    summary_runs = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        shown, more = _shown_names(_failed_tests({"runs": [run]}))
        summary_runs.append({**{key: run[key] for key in SUMMARY_RUN_KEYS if key in run}, "failed": shown,
                             **({"failed_more": more} if more else {})})
    return {"verdict": evaluation.get("verdict"), "exit_code": evaluation.get("exit_code"), "runs": summary_runs}


def _files_to_evaluate(checkout: Path, base: str) -> list[str]:
    """The files a fault grade evaluates: the evaluation tool's own `--base` selection (`evaluator.selection`, git in a
    throwaway container), taken on the fresh checkout while its `.git` still exists, so that both evaluations of a
    fault grade evaluate what a normal grade evaluates. Each path is escaped, because `--files` reads patterns; a path
    that begins with '-' is given as './<path>', so that the tool never reads it as an option."""
    try:
        selected = _by_base(Path(checkout), base)
    except SelectionError as failure:
        raise _Refused(f"the files to evaluate could not be selected: {failure}") from failure
    escaped = [glob.escape(path) for path in selected]
    return sorted(f"./{path}" if path.startswith("-") else path for path in escaped)


def _settle_times(tree: Path, stamp_ns: int) -> None:
    """Gives every file and folder of the tree (links not followed, the tree itself included) one time, so that the
    times of the patched files do not tell the fault tree from the control tree. What cannot be changed is left."""
    def settle(path: str) -> None:
        try:
            os.utime(path, ns=(stamp_ns, stamp_ns), follow_symlinks=False)
        except (OSError, NotImplementedError):
            pass

    for root, folders, files in os.walk(tree, followlinks=False):
        for name in (*files, *folders):
            settle(os.path.join(root, name))
    settle(str(tree))


def _fault_arguments(row: dict, target: Target, files: list[str]) -> list[str]:
    """The tool's arguments for both evaluations of a fault grade: the chosen files instead of `--base` (the trees have
    no git repository), one repeat."""
    arguments = ["full", "--files", *files, "--command=" + row["verify_command"], "--repeats", "1",
                 "--timeout", str(PER_RUN_TIMEOUT_S), "--json", "-"]
    if target.classes:
        arguments += ["--classes", *target.classes]
    return arguments


def _grade_fault_patch(run: EventRun, target: Target, work: Path, head: str, row: dict, where: str,
                       answers: Answers | None, fetch: FetchAnswers) -> dict:
    """The fault grade of a patch fault (reading guide, "대상의 출처와 결함"). It holds the host lock for its whole
    duration, so it never overlaps a host context; the evaluations on the host run inside the port check and the
    lists before and after (`guarded_under_lock`), under that one lock. Order: the control evaluation on a fresh
    checkout (removed right after); only then the answers are fetched, the patch's bytes read and the answers removed;
    a second fresh checkout gets the patch before any code of the agent runs on it; the fault evaluation. Neither tree
    is a git repository when it is evaluated (the files to evaluate are chosen by the grader before `.git` goes), so
    the two differ only in what the patch changes. No evaluation runs while the answers are on disk, and nothing the
    control run left reaches the fault evaluation. Every folder is removed on every exit path before the lock is
    released. Nothing of the patch's content goes into the result, its reasons or the logs; of the fault evaluation
    only a summary is kept."""
    if answers is None:
        return _fault_result(target, NOT_GRADED, "the table names no answers repository")
    lock = HostLock(work)
    reason = lock.acquire()
    if reason:
        return _fault_result(target, NOT_GRADED, reason)
    # two sibling folders whose names differ only by a random id of the same length: a command cannot tell the two
    # evaluations apart by its working folder
    folders = [Path(work) / "fault" / f"{run.run_id}-{uuid.uuid4().hex[:8]}" for _ in range(2)]
    cache_copies: list[Path | None] = []
    removals: list[str] = []
    try:
        try:
            result = _fault_steps(run, target, work, head, row, where, answers, fetch, folders, cache_copies)
        except _AnswersLeft as refusal:
            result = _fault_result(target, NOT_GRADED, str(refusal), stop_series=True)
        except _Refused as refusal:
            result = _fault_result(target, NOT_GRADED, str(refusal))
    finally:   # also for an interrupt, which then goes on
        try:
            _clear_each([*folders, *(copy.parent for copy in cache_copies if copy)], removals)
        finally:
            _note(removals, lock.release())
            if sys.exc_info()[0] is not None:
                for warning in removals:
                    print(warning, file=sys.stderr)
    result["warnings"] = [*result["warnings"], *removals]
    result["reasons"] = [*result["reasons"], *removals]
    return result


def _plain_tree(run: EventRun, head: str, checkout: Path, what: str) -> list[str]:
    """A fresh checkout of the graded commit without its `.git`; returns the files to evaluate. Raises `_Refused`."""
    _step(f"{what} checkout", lambda: (checkout.mkdir(parents=True), fresh_checkout(run.workdir, head, checkout)))
    files = _step(f"{what} files", lambda: _files_to_evaluate(checkout, run.base))
    if not files:
        raise _Refused("no test file to evaluate among the files the run changed")
    left = _clear_folder(checkout / ".git")
    if left:
        raise _Refused(f"the git folder of the {what} checkout could not be removed: {left}")
    return files


def _fault_steps(run: EventRun, target: Target, work: Path, head: str, row: dict, where: str, answers: Answers,
                 fetch: FetchAnswers, folders: list[Path], cache_copies: list) -> dict:
    fault_id = PurePosixPath(target.fault_patch).stem

    def evaluate(checkout: Path, files: list[str]) -> tuple[dict, int, list[str]] | dict:
        _settle_times(checkout, time.time_ns())   # the time of this evaluation's own start, never a shared one
        try:
            return _evaluate(target, work, where, checkout, _fault_arguments(row, target, files), _time_limit(1),
                             cache_copies, lambda body: guarded_under_lock(target, body))
        except _Refused as refusal:
            return _refused(str(refusal), kind=refusal.kind)

    control_checkout, fault_checkout = (folder / "repo" for folder in folders)
    control = evaluate(control_checkout, _plain_tree(run, head, control_checkout, "control"))
    left = _clear_folder(control_checkout.parent)
    if isinstance(control, dict) and control.get("stop_series"):   # what the control left on the host comes first
        return _not_graded_by(target, control, "no result from the control evaluation",
                              [f"the control checkout could not be removed: {left}"] if left else ())
    if left:
        return _fault_result(target, NOT_GRADED, f"the control checkout could not be removed: {left}")
    if isinstance(control, dict):
        return _not_graded_by(target, control, "no result from the control evaluation")
    control_document, control_code, control_warnings = control
    if control_code != 0:
        _save_evaluation(work, target, run, "grade-control", control_document)
        problems = control_document.get("problems") if isinstance(control_document.get("problems"), list) else []
        return _fault_result(target, NOT_GRADED,
                             f"the control evaluation was not met (exit code {control_code}, verdict "
                             f"{control_document.get('verdict')}): {'; '.join(map(str, problems[:3]))[:500]}",
                             warnings=control_warnings)
    try:   # the control's document is saved only now that the fault part has ended: its presence tells nothing
        result = _fault_part(run, target, head, answers, fetch, fault_id, fault_checkout, evaluate, control_document,
                             control_warnings, work)
    finally:   # a save that fails never replaces the outcome, `stop_series` or an exception on its way
        control_json, warning = _save_quietly(work, target, run, "grade-control", control_document)
        if warning and sys.exc_info()[0] is not None:
            print(warning, file=sys.stderr)
    result["control"] = {"json": str(control_json) if control_json else None, "exit_code": control_code}
    if warning:
        result["warnings"] = [*result["warnings"], warning]
        result["reasons"] = [*result["reasons"], warning]
    return result


def _save_quietly(work: Path, target: Target, run: EventRun, kind: str, evaluation: dict
                  ) -> tuple[Path | None, str | None]:
    """`_save_evaluation` that never raises: the saved path, or a warning."""
    try:
        return _save_evaluation(work, target, run, kind, evaluation), None
    except Exception as failure:   # whatever goes wrong while saving is a warning here
        return None, f"the control evaluation's document could not be saved: {failure}"


def _fault_part(run: EventRun, target: Target, head: str, answers: Answers, fetch: FetchAnswers, fault_id: str,
                fault_checkout: Path, evaluate, control_document: dict, control_warnings: list[str],
                work: Path) -> dict:
    try:
        patch = _fetch_patch(answers, target.fault_patch, fetch, work, run.workdir)
    except _AnswersLeft:
        raise   # the series stops (`_grade_fault_patch`)
    except _Refused as refusal:
        return _fault_result(target, NOT_GRADED, str(refusal), warnings=control_warnings)
    files = _plain_tree(run, head, fault_checkout, "fault")
    applied = _step("applying the fault", lambda: _apply_patch(fault_checkout, patch))
    del patch
    if not applied:
        return _fault_result(target, NOT_GRADED, f"the patch {fault_id} does not apply", warnings=control_warnings)

    faulty = evaluate(fault_checkout, files)
    if isinstance(faulty, dict):
        # a fixed sentence and the kind of refusal: the refusal's own text can quote the fault evaluation's document
        extra = {"stop_series": True} if faulty.get("stop_series") else {}
        return _fault_result(target, NOT_GRADED, f"no result from the fault evaluation ({faulty.get('kind', 'other')})",
                             warnings=[*control_warnings, *faulty.get("warnings", ())], **extra)
    fault_document, fault_code, fault_warnings = faulty
    summary = _fault_summary(fault_document)
    fault_json = _save_evaluation(work, target, run, "grade-fault", summary)
    failed_tests = sorted(_failed_tests(fault_document) - _failed_tests(control_document))
    if fault_code == 1 and failed_tests:
        outcome, reason = CAUGHT, f"{len(failed_tests)} evaluated-target test(s) failed only with the fault"
    elif fault_code == 1:
        outcome, reason = NOT_CAUGHT, ("the fault evaluation was unmet, but no evaluated-target test failed that "
                                       "passed in the control (leftovers or format findings only, or tests that "
                                       "failed in the control too)")
    elif fault_code == 0:
        outcome, reason = NOT_CAUGHT, "the fault evaluation was met"
    else:
        outcome, reason = NOT_CAUGHT, "the fault evaluation was not evaluated: no evaluated-target test ran"
    shown, more = _shown_names(failed_tests) if outcome == CAUGHT else ([], 0)
    result = _fault_result(target, outcome, reason, failed_tests=shown, fault_json=fault_json,
                           warnings=[*control_warnings, *fault_warnings], exit_code=fault_code, evaluation=summary)
    result["fault"]["failed_tests_more"] = more
    return result


def grade_fault_series(name: str, need: int = 2, *, targets_path: Path = TARGETS, work: Path = WORK,
                       fetch_answers: FetchAnswers | None = None) -> dict:
    """Grades the patch fault of every passed run of a context (`passed_runs`). A run that is not graded is graded
    once more. Passed: at least `need` caught. Not judged: fewer caught, but the runs still not graded after the
    second try could make up the difference. Otherwise failed (judged). Never starts an agent. A grade that leaves
    something on the host stops the series."""
    target = _find_target(name, targets_path)
    if target.fault_patch is None:
        raise TargetError(f"{name}: the fault is not a patch of the answers repository")
    answers = load_answers(targets_path)
    outcomes = []
    for finished in passed_runs(name, need, targets_path=targets_path, work=work):
        for attempt in (1, 2):
            result = grade(finished, target, fault=True, work=work, fetch_answers=fetch_answers, answers=answers)
            if result.get("stop_series"):
                raise SeriesStopped(f"{name}: {'; '.join(result['reasons'])}")
            if result["fault"]["outcome"] != NOT_GRADED:
                break
        outcomes.append({"run_id": finished.run_id, "attempts": attempt, **result["fault"]})
    caught = sum(1 for outcome in outcomes if outcome["outcome"] == CAUGHT)
    not_graded = sum(1 for outcome in outcomes if outcome["outcome"] == NOT_GRADED)
    passed = caught >= need
    return {"context": name, "need": need, "outcomes": outcomes, "caught": caught, "not_graded": not_graded,
            "passed": passed, "judged": passed or caught + not_graded < need}
