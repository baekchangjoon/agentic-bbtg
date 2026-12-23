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
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import sysconfig
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, NamedTuple, TypeVar

from harness.context import RunContext
from harness.entry import run
from harness.records import RecordStore
from tests.judgement import observe
from tests.judgement.event_targets import COMMIT_PATTERN, FIXTURES, TARGETS, Target, TargetError, load_targets
from tests.judgement.runner import REPO_ROOT, SAFE_GIT, WORK, _policy_file

T = TypeVar("T")

STATUS_RAN = "ran"
STATUS_NOT_STARTED = "not_started"
STATUS_ENVIRONMENT_FAILURE = "environment_failure"
PORT_FAILURE = re.compile(r"port is already allocated|address already in use", re.IGNORECASE)
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
GRADE_TIMEOUT_S = 3 * 1800 + 900
"""Three repeats of at most 1800 s each, the fault run, and the container's start."""
MAX_RESULT_BYTES = 16 * 1024 * 1024
"""The most the evaluation tool may print on standard output before the grade fails."""
RESULT_KEYS = ("iteration", "status", "passed", "problems", "workdir", "base", "commit", "cost_usd", "run_id")
DOCKER_KINDS = ("containers", "networks", "volumes")
CONTAINER_M2 = "/root/.m2"


class SeriesStopped(RuntimeError):
    """A series of runs stops: what is left on the host, or a context that cannot start, needs a person."""


class ResultsFileError(ValueError):
    """A line of a results file cannot be used."""


class Captured(NamedTuple):
    code: int
    stdout: bytes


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


Prepare = Callable[[Target, Path], None]
"""Makes the baseline copy of a target in a folder that does not exist yet. Tests give their own."""
Judge = Callable[[EventRun, Target], dict]


# --- paths -------------------------------------------------------------------------------------------

def results_path(work: Path, name: str) -> Path:
    return work / "results" / f"{name}.jsonl"


def baseline_cache(work: Path, name: str) -> Path:
    return work / "cache" / "event" / name


def dependency_cache(work: Path, name: str) -> Path:
    """Where a context's Maven repository is kept between runs (the folder `tests.support.dep_cache` fills)."""
    return work / "cache" / "deps" / name / "m2"


def lock_path(work: Path) -> Path:
    return work / "host-context.lock"


# --- baseline ----------------------------------------------------------------------------------------

def default_prepare(target: Target, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(FIXTURES / "build_event_baseline.sh"), str(dest), target.repo, target.commit,
                    *target.patches], check=True)


def _baseline_spec(target: Target, fixtures: Path) -> dict:
    """What the baseline was made from. A table that changes the commit or the patches needs a new baseline."""
    digests = {patch: hashlib.sha256((fixtures / "patches" / patch).read_bytes()).hexdigest()
               for patch in target.patches}
    return {"repo": target.repo, "commit": target.commit, "patches": digests}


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
        shutil.rmtree(cache, ignore_errors=True)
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
    """A disposable copy of the context's prepared Maven repository, or None when none is prepared.

    The prepared cache is never mounted: what a container writes into its copy reaches neither the other
    runs nor the grade. On macOS the copy is a copy-on-write clone (`cp -c -R`), else `cp -R`."""
    source = dependency_cache(work, name)
    if not source.is_dir():
        return None
    folder = work / "cache" / "copies" / f"{name}-{uuid.uuid4().hex[:12]}"
    folder.mkdir(parents=True)
    destination = folder / "m2"
    commands = [["cp", "-c", "-R"]] if sys.platform == "darwin" else []
    for command in [*commands, ["cp", "-R"]]:
        if subprocess.run([*command, str(source), str(destination)], capture_output=True).returncode == 0:
            return destination
        shutil.rmtree(destination, ignore_errors=True)
    shutil.rmtree(folder, ignore_errors=True)
    raise RuntimeError(f"the dependency cache could not be copied: {source}")


def remove_cache_copy(copy: Path | None) -> None:
    if copy is not None:
        shutil.rmtree(copy.parent, ignore_errors=True)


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


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_host_lock(work: Path) -> str | None:
    """Takes the lock for one host context. Returns None when taken, else why it is not. The lock appears
    with its content at once (a temporary file linked to the lock name). A lock whose process has gone is
    stale and is replaced; a lock that cannot be read is held."""
    path = lock_path(work)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    temporary.write_text(str(os.getpid()), encoding="utf-8")
    try:
        for _ in range(2):
            try:
                os.link(temporary, path)
                return None
            except FileExistsError:
                try:
                    holder = int(path.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    return f"the host lock cannot be read, so it is taken as held ({path})"
                if _pid_alive(holder):
                    return f"another host context is running (process {holder}, lock {path})"
                path.unlink(missing_ok=True)   # stale: the process that held it is gone
        return f"the host lock could not be taken ({path})"
    finally:
        temporary.unlink(missing_ok=True)


def release_host_lock(work: Path) -> None:
    path = lock_path(work)
    try:
        if path.read_text(encoding="utf-8").strip() == str(os.getpid()):
            path.unlink()
    except OSError:
        pass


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


def guarded(target: Target, work: Path, body: Callable[[], T]) -> tuple[T | None, str | None, list[str]]:
    """Runs `body` the way a context that uses the host must run: one at a time (lock), its host ports free,
    and with the Docker host's containers, networks and volumes listed before and after. Returns the body's
    result, why it did not start (or None), and what is new on the host afterwards. Nothing is removed.
    A context that does not use the host runs the body as it is."""
    if not target.host_commands:
        return body(), None, []
    reason = acquire_host_lock(work)
    if reason:
        return None, reason, []
    try:
        taken = [port for port in target.host_ports if port_in_use(port)]
        if taken:
            return None, f"host port(s) already in use: {', '.join(map(str, taken))}", []
        before = docker_snapshot()
        result = body()
        return result, None, new_since(before, docker_snapshot())
    finally:
        release_host_lock(work)


# --- git on a folder an agent wrote ---------------------------------------------------------------------------

def _sandbox_image() -> str:
    return os.environ.get("BBTG_SANDBOX_IMAGE", observe.OBSERVE_IMAGE)


def _container_git(workdir: Path, *args: str) -> str:
    """Git on a folder the agent wrote runs in a throwaway container (read-only, no network)."""
    return observe.git(workdir, *args, image=_sandbox_image())


def fresh_checkout(workdir: Path, commit: str, dest: Path) -> None:
    """Makes `dest` (an existing empty folder) a clone of the working copy's repository checked out at exactly
    `commit`, with the history (the baseline commit must be reachable). Done in a container with no network
    and no hooks, because the working copy is untrusted; the host owns what is made, so it can remove it."""
    if not COMMIT_PATTERN.match(commit):
        raise ValueError(f"the commit must be 40 lowercase hex characters: {commit!r}")
    script = ('git -c safe.directory="*" -c core.hooksPath=/dev/null -c core.fsmonitor=false '
              'clone -q --no-checkout --no-hardlinks /src /dest && cd /dest && '
              'git -c core.hooksPath=/dev/null -c core.fsmonitor=false checkout -q --detach "$1" && '
              'git remote remove origin && chown -R "$HOST_UID:$HOST_GID" /dest')
    done = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--label", "bbtg-observe=1", "-e", f"HOST_UID={os.getuid()}",
         "-e", f"HOST_GID={os.getgid()}", "-v", f"{Path(workdir).resolve()}:/src:ro",
         "-v", f"{Path(dest).resolve()}:/dest", _sandbox_image(), "sh", "-c", script, "sh", commit],
        capture_output=True, text=True, errors="replace", timeout=900)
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
    return _policy_file(folder, {"execution": execution})


def run_event_once(name: str, iteration: int, *, targets_path: Path = TARGETS, runtime=None,
                   prepare: Prepare | None = None, work: Path = WORK) -> EventRun:
    target = _find_target(name, targets_path)
    if runtime is None and os.environ.get("BBTG_JUDGEMENT") != "1":
        raise RuntimeError("a real runtime costs money: set BBTG_JUDGEMENT=1 after approval")
    fixtures = Path(targets_path).parent
    outcome, reason, leftovers = guarded(
        target, work, lambda: _run_body(target, iteration, fixtures, runtime, prepare or default_prepare, work))
    if reason:
        return EventRun(STATUS_NOT_STARTED, [reason], None, None, None)
    result, rows = outcome
    result.leftovers = leftovers
    result.problems += [f"left on the host after the run: {item}" for item in leftovers]
    if not leftovers and _is_environment_failure(target, rows):
        result.status = STATUS_ENVIRONMENT_FAILURE
        result.problems.append("a port of the target was taken after the check: environment failure, not counted")
    return result


def _run_body(target: Target, iteration: int, fixtures: Path, runtime, prepare: Prepare,
              work: Path) -> tuple[EventRun, list[dict]]:
    cache, base = _ensure_baseline(target, work, fixtures, prepare)
    folder = work / "event" / target.name / f"{iteration:02d}"
    shutil.rmtree(folder, ignore_errors=True)
    workdir = folder / "repo"
    _working_copy(cache, workdir)
    with (workdir / ".git/info/exclude").open("a") as handle:   # a git hook on this computer may add an index folder
        handle.write(".codegraph/\n")
    run_id = f"event-{target.name}-{iteration:02d}-{datetime.now().strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
    if runtime is None:
        from harness.runtime.claude_cli import ClaudeCliRuntime
        from tests.judgement.runner import model
        runtime, runtime_name = ClaudeCliRuntime(model=model()), "claude"
    else:
        runtime_name = "fake"
    cache_copy = copy_dependency_cache(work, target.name)   # the run's own; gone when the run ends
    try:
        ctx = RunContext(
            run_id=run_id, workdir=workdir, project_root=REPO_ROOT, policy_path=_policy_for(target, folder, cache_copy),
            runtime_name=runtime_name, request=target.request, state_dir=folder / "state",
            trigger={"kind": "manual", "base": None, "head": base, "pr": None, "repo": None},
        )
        record = run(ctx, runtime)
    finally:
        remove_cache_copy(cache_copy)
    rows = RecordStore(ctx.state_dir, run_id, []).read_all()
    commits = [row for row in rows if row.get("kind") == "commit"]
    result = EventRun(STATUS_RAN, [], workdir, base, record, commit=commits[-1]["commit"] if commits else None,
                      run_id=run_id, cost_usd=float((record.get("usage") or {}).get("cost_usd") or 0.0),
                      state_dir=ctx.state_dir)
    return result, rows


# --- series --------------------------------------------------------------------------------------------

def _read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    lines = []
    for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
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
        handle.write(json.dumps(line, ensure_ascii=False) + "\n")


def _judged(result: EventRun, target: Target, judge: Judge) -> tuple[bool, list[str], dict | None, bool]:
    """Whether the run counts as passed (it ran cleanly, committed, and the common verdict holds), why not,
    the criteria, and whether the grade says the series must stop."""
    if result.status != STATUS_RAN or result.problems:
        return False, list(result.problems), None, False
    if result.commit is None:
        return False, ["the run made no commit"], None, False
    try:
        verdict = judge(result, target)
    except Exception as failure:   # a grade that cannot run is a failed grade, not a crash of the series
        return False, [f"grading failed: {type(failure).__name__}: {failure}"], None, False
    return (bool(verdict.get("passed")), list(verdict.get("reasons", [])), verdict.get("criteria"),
            bool(verdict.get("stop_series")))


def repeat_event(name: str, runs: int = 3, need: int = 2, resume: bool = False, judge: Judge | None = None,
                 **kwargs) -> list[dict]:
    """Runs one context one run after another and writes a result line for each.

    Without `resume` the old result file is dropped (results from before a change do not count). With it
    the lines stay as they are and only the missing runs are made; a line a person changed to
    `environment_failure` is one of the missing. The series ends early once `need` passes can no longer
    be reached, so a line count below `runs` is shown by each line's `series` entry. A leftover on the host
    (after a run or after grading on the host), a context that cannot start, or a second environment failure
    (counting those already in the file) raises SeriesStopped after the result is written; nothing is removed.
    """
    targets_path = Path(kwargs.get("targets_path", TARGETS))
    work = Path(kwargs.get("work", WORK))
    target = _find_target(name, targets_path)
    judge = judge or (lambda finished, context: grade(finished, context, work=work))
    path = results_path(work, name)
    if not resume:
        path.unlink(missing_ok=True)
    lines = _read_lines(path)
    counted = [line for line in lines if line["status"] != STATUS_ENVIRONMENT_FAILURE]
    replacements = len(lines) - len(counted)
    while len(counted) < runs and sum(1 for line in counted if line["passed"]) + (runs - len(counted)) >= need:
        result = run_event_once(name, len(lines) + 1, **kwargs)
        if result.status == STATUS_NOT_STARTED:
            raise SeriesStopped(f"{name}: not started: {'; '.join(result.problems)}")
        passed, problems, criteria, stop = _judged(result, target, judge)
        line = {"context": name, "iteration": len(lines) + 1, "status": result.status, "passed": passed,
                "problems": problems, "workdir": str(result.workdir), "base": result.base,
                "commit": result.commit, "cost_usd": result.cost_usd, "run_id": result.run_id,
                "state_dir": str(result.state_dir) if result.state_dir else None, "criteria": criteria,
                "series": {"runs": runs, "need": need}}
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
    from the baseline of the table's current entry, and the run's commit is still its HEAD."""
    target = _find_target(name, targets_path)
    expected = baseline_head(target, work, Path(targets_path).parent)
    valid = []
    for line in _read_lines(results_path(work, name)):
        if not line["passed"] or line["status"] != STATUS_RAN:
            continue
        workdir = Path(line["workdir"])
        if not workdir.is_dir() or expected is None or line["base"] != expected or not line["commit"]:
            continue
        try:
            head = _container_git(workdir, "rev-parse", "HEAD").strip()
        except (RuntimeError, OSError, subprocess.SubprocessError):
            continue
        if head == line["commit"]:
            state = line.get("state_dir")
            valid.append(EventRun(STATUS_RAN, [], workdir, line["base"], None, commit=line["commit"],
                                  run_id=line["run_id"], cost_usd=line["cost_usd"],
                                  state_dir=Path(state) if state else None))
    if len(valid) < need:
        raise RuntimeError(f"{name}: {len(valid)} valid passed run(s), {need} needed. Run the judgement test of "
                           f"the context first (it starts the series with repeat_event('{name}')); runs whose "
                           "working folder, starting commit or commit changed since do not count")
    return valid


# --- grading -------------------------------------------------------------------------------------------

class _Refused(Exception):
    """A step of grading failed; the message is the reason."""


def _refused(reason: str, **extra) -> dict:
    return {"passed": False, "refused": reason, "reasons": [reason], "json_path": None, "exit_code": None,
            "evaluation": None,
            "criteria": {"committed": False, "product_code_untouched": False, "evaluation_met": False,
                         "event_executed": False}, **extra}


def _step(name: str, call: Callable[[], T]) -> T:
    """Runs one step of grading; the failures a step can have become a refusal that names the step."""
    try:
        return call()
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as failure:
        raise _Refused(f"{name}: {type(failure).__name__}: {failure}") from failure


def _last_commit_row(state_dir: Path | None, run_id: str) -> dict | None:
    """The last row of kind "commit" in the harness's record store of the run. The store lies outside the working
    folder, so the agent cannot write it; the copy under .bbtg/ in the working folder is never read."""
    if state_dir is None or not (Path(state_dir) / "decisions" / f"{run_id}.jsonl").is_file():
        raise _Refused("the run's record store is missing or unreadable")
    rows = [row for row in RecordStore(Path(state_dir), run_id, []).read_all() if row.get("kind") == "commit"]
    return rows[-1] if rows else None


def _changed_files(workdir: Path, base: str, head: str) -> list[str]:
    listed = _container_git(workdir, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z",
                            base, head)
    return [path for path in listed.split("\0") if path]


def _touches_product_code(path: str) -> bool:
    return "/src/main/" in f"/{path}"


def _evaluation_arguments(row: dict, base: str, target: Target, fault: bool) -> list[str]:
    arguments = ["full", "--base", base, "--command=" + row["verify_command"], "--repeats", "3", "--json", "-"]
    if target.classes:
        arguments += ["--classes", *target.classes]
    if fault:
        for variable, value in (target.fault or {}).items():
            arguments += ["--fault", f"{variable}={value}"]
    return arguments


def _run_capped(argv: list[str], cwd: Path | None) -> Captured:
    """Runs argv and returns its exit code and standard output, at most MAX_RESULT_BYTES of it (more ends the
    process and raises). Standard error is dropped: the evaluation's summary goes there."""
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
                process.kill()
                return
            chunks.append(chunk)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        process.wait(timeout=GRADE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        process.kill()
        raise
    finally:
        reader.join(timeout=30)
        process.stdout.close()
    if overflow.is_set():
        raise RuntimeError(f"the evaluation printed more than {MAX_RESULT_BYTES} bytes")
    return Captured(process.returncode, b"".join(chunks))


def _run_in_container(checkout: Path, cache: Path | None, argv: list[str]) -> Captured:
    """Runs argv in a fresh sandbox container with the checkout at /work and, when given, the cache copy at
    /root/.m2. No other folder is mounted. The container is removed before this returns."""
    unique = uuid.uuid4().hex[:10]
    label = f"bbtg-run=grade-{unique}"
    name = f"bbtg-grade-{unique}"
    mounts = ["-v", f"{Path(cache).resolve()}:{CONTAINER_M2}"] if cache is not None else []
    try:
        started = subprocess.run(
            ["docker", "run", "-d", "--name", name, "--label", label, "--cap-drop", "MKNOD",
             "-v", f"{Path(checkout).resolve()}:/work", *mounts, "-w", "/work", _sandbox_image(), "sleep", "infinity"],
            capture_output=True, text=True, timeout=120)
        if started.returncode != 0:
            raise RuntimeError(f"the grading container did not start: {started.stderr.strip()}")
        return _run_capped(["docker", "exec", "-w", "/work", name, *argv], None)
    finally:
        listed = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"],
                                capture_output=True, text=True).stdout.split()
        if listed:
            subprocess.run(["docker", "rm", "-f", *listed], capture_output=True, text=True)


def _run_on_host(checkout: Path, argv: list[str]) -> Captured:
    executable = Path(sysconfig.get_path("scripts")) / argv[0]
    return _run_capped([str(executable), *argv[1:]], checkout)


VERDICT_OF_CODE = {0: "met", 1: "unmet", 2: "not_evaluated"}


def _parse_evaluation(captured: Captured) -> dict:
    """The one JSON object the tool printed, and only if it agrees with the process's exit code."""
    if len(captured.stdout) > MAX_RESULT_BYTES:
        raise _Refused("the evaluation's output is over the limit (16 MiB)")
    try:
        evaluation = json.loads(captured.stdout.decode("utf-8"))
    except ValueError as failure:
        raise _Refused(f"the evaluation's standard output is not exactly one JSON document "
                       f"(exit code {captured.code}): {failure}") from failure
    if not isinstance(evaluation, dict):
        raise _Refused(f"the evaluation's JSON is not an object (exit code {captured.code})")
    if evaluation.get("exit_code") != captured.code or evaluation.get("verdict") != VERDICT_OF_CODE.get(captured.code):
        raise _Refused(f"the evaluation's own verdict ({evaluation.get('verdict')}, exit_code "
                       f"{evaluation.get('exit_code')}) disagrees with the process exit code {captured.code}")
    return evaluation


def grade(run: EventRun, target: Target, fault: bool = False, *, work: Path = WORK) -> dict:
    """The common verdict of the judgement layer for one run, from what the run committed.

    1. the run made a commit; 2. no file under any src/main changed between the baseline and the commit;
    3. the evaluation is met (with `fault`: the fault run executed and a test failed); 4. a test tagged with
    the context's event tag was executed. What is evaluated is a fresh checkout of the committed result (no
    uncommitted or untracked file, no build output of the agent), with the command the run's last commit
    recorded in the harness's record store. What the agent wrote about its own evaluation is not used.
    Returns the verdict, the evaluation's document under `evaluation` and the path where the runner saved it.
    A run that cannot be graded gets a failed verdict with the reason, never an exception (an interrupt
    still propagates, after cleanup); a grade on the host that leaves something behind carries
    `"stop_series": True`.
    """
    try:
        return _grade(run, target, fault, work)
    except _Refused as refusal:
        return _refused(str(refusal))


def _grade(run: EventRun, target: Target, fault: bool, work: Path) -> dict:
    if run.workdir is None or run.base is None or not run.run_id or not RUN_ID_PATTERN.match(run.run_id):
        return _refused("the run has no working folder, starting commit or run id")
    row = _step("record store", lambda: _last_commit_row(run.state_dir, run.run_id))
    if row is None:
        return _refused("the record store has no commit row")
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
    if "bbtg-eval" in command:
        return _refused("the verify_command uses the evaluation tool; it must be the command that runs the tests")
    if where not in ("container", "host"):
        return _refused(f"the commit row says where={where!r}")
    if where == "host" and not target.host_commands:
        return _refused("the commit was verified on the host, which this context does not allow")
    committed = head != run.base
    changed = _step("changed files", lambda: _changed_files(run.workdir, run.base, head))
    untouched = not any(_touches_product_code(path) for path in changed)
    arguments = _evaluation_arguments(row, run.base, target, fault)
    checkout_folder = Path(work) / "grade" / f"{run.run_id}-{uuid.uuid4().hex[:8]}"
    cache_copy = None
    try:
        checkout = checkout_folder / "repo"
        _step("checkout", lambda: (checkout.mkdir(parents=True), fresh_checkout(run.workdir, head, checkout)))
        if where == "container":
            cache_copy = _step("cache copy", lambda: copy_dependency_cache(work, target.name))
            captured = _step("evaluation", lambda: _run_in_container(checkout, cache_copy, ["bbtg-eval", *arguments]))
        else:
            captured, reason, leftovers = _step(
                "evaluation", lambda: guarded(target, work, lambda: _run_on_host(checkout, ["bbtg-eval", *arguments])))
            if reason:
                return _refused(f"not started: {reason}")
            if leftovers:
                return _refused(f"left on the host after the grade: {'; '.join(leftovers)}; nothing was removed",
                                stop_series=True)
    finally:
        shutil.rmtree(checkout_folder, ignore_errors=True)
        remove_cache_copy(cache_copy)
    evaluation = _parse_evaluation(captured)
    saved = results_path(work, target.name).parent / f"{target.name}-{run.run_id}-grade{'-fault' if fault else ''}.json"
    _step("saving the evaluation", lambda: (saved.parent.mkdir(parents=True, exist_ok=True),
                                            saved.write_text(json.dumps(evaluation, ensure_ascii=False, indent=2),
                                                             encoding="utf-8")))
    if fault:
        fault_run = evaluation.get("fault") if isinstance(evaluation.get("fault"), dict) else {}
        evaluated = captured.code in (0, 1) and fault_run.get("ran") is True and bool(fault_run.get("failed"))
    else:
        evaluated = captured.code == 0 and evaluation.get("verdict") == "met"
    events = evaluation.get("events") if isinstance(evaluation.get("events"), dict) else {}
    tagged = events.get(target.event_tag) if isinstance(events.get(target.event_tag), dict) else {}
    executed = isinstance(tagged.get("executed"), int) and tagged["executed"] >= 1
    criteria = {"committed": committed, "product_code_untouched": untouched, "evaluation_met": evaluated,
                "event_executed": executed}
    reasons = [f"{name}: false" for name, value in criteria.items() if not value]
    return {"passed": all(criteria.values()), "reasons": reasons, "criteria": criteria,
            "json_path": str(saved), "exit_code": captured.code, "evaluation": evaluation}
