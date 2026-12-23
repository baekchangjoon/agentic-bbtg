"""Runs the event contexts (B1..B5) with the agent runtime and grades what the agent committed.

Targets come only from the table (`event_targets`). A context that uses the host (REQ-088) is guarded:
one at a time, its host ports must be free before it starts, and nothing may be left on the Docker
host after it. The runner never removes what it finds left; it stops and shows it.

Every run costs money with a real runtime. Nothing starts a real runtime unless BBTG_JUDGEMENT=1.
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
import sysconfig
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from harness import safe_fs
from harness.context import RunContext
from harness.entry import run
from harness.records import RecordStore
from tests.judgement import observe
from tests.judgement.event_targets import FIXTURES, TARGETS, Target, TargetError, load_targets
from tests.judgement.runner import REPO_ROOT, SAFE_GIT, WORK, _policy_file

STATUS_RAN = "ran"
STATUS_NOT_STARTED = "not_started"
STATUS_ENVIRONMENT_FAILURE = "environment_failure"
PORT_FAILURE = re.compile(r"port is already allocated|address already in use", re.IGNORECASE)
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
GRADE_TIMEOUT_S = 3 * 1800 + 900
"""Three repeats of at most 1800 s each, the fault run, and the container's start."""
DOCKER_KINDS = ("containers", "networks", "volumes")
CONTAINER_M2 = "/root/.m2"


class SeriesStopped(RuntimeError):
    """A series of runs stops: what is left on the host, or a context that cannot start, needs a person."""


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


# --- host guards (REQ-088) -----------------------------------------------------------------------------

def port_in_use(port: int) -> bool:
    """True when something holds the port. A connection to the loopback address finds a listener; a bind
    attempt on the loopback and on the wildcard address also finds one that is bound to either (or not
    listening yet). A port that only a bind finds is taken as well: a start would fail on it too."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            return True
    for address in ("127.0.0.1", "0.0.0.0"):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((address, port))
            except OSError as failure:
                if failure.errno == errno.EADDRINUSE:
                    return True
    return False


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_host_lock(work: Path) -> str | None:
    """Takes the lock for one host context. Returns None when taken, else why it is not. A lock whose
    process has gone is stale and is replaced."""
    path = lock_path(work)
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            try:
                holder = int(path.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                holder = 0
            if holder and _pid_alive(holder):
                return f"another host context is running (process {holder}, lock {path})"
            path.unlink(missing_ok=True)   # stale: the process that held it is gone
            continue
        with os.fdopen(descriptor, "w") as handle:
            handle.write(str(os.getpid()))
        return None
    return f"the host lock could not be taken ({path})"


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


def _policy_for(target: Target, folder: Path, work: Path) -> Path:
    execution: dict = {"host_commands": target.host_commands}
    if os.environ.get("BBTG_SANDBOX_IMAGE"):
        execution["image"] = os.environ["BBTG_SANDBOX_IMAGE"]
    cache = dependency_cache(work, target.name)
    if cache.is_dir():
        execution["mounts"] = [{"host": str(cache.resolve()), "container": CONTAINER_M2, "read_only": False}]
    return _policy_file(folder, {"execution": execution})


def run_event_once(name: str, iteration: int, *, targets_path: Path = TARGETS, runtime=None,
                   prepare: Prepare | None = None, work: Path = WORK) -> EventRun:
    target = _find_target(name, targets_path)
    if runtime is None and os.environ.get("BBTG_JUDGEMENT") != "1":
        raise RuntimeError("a real runtime costs money: set BBTG_JUDGEMENT=1 after approval")
    if not target.host_commands:
        return _run_guarded(target, iteration, Path(targets_path).parent, runtime, prepare, work)
    reason = acquire_host_lock(work)
    if reason:
        return EventRun(STATUS_NOT_STARTED, [reason], None, None, None)
    try:
        taken = [port for port in target.host_ports if port_in_use(port)]
        if taken:
            return EventRun(STATUS_NOT_STARTED, [f"host port(s) already in use: {', '.join(map(str, taken))}"],
                            None, None, None)
        return _run_guarded(target, iteration, Path(targets_path).parent, runtime, prepare, work)
    finally:
        release_host_lock(work)


def _run_guarded(target: Target, iteration: int, fixtures: Path, runtime, prepare: Prepare | None,
                 work: Path) -> EventRun:
    before = docker_snapshot() if target.host_commands else None
    cache, base = _ensure_baseline(target, work, fixtures, prepare or default_prepare)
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
    ctx = RunContext(
        run_id=run_id, workdir=workdir, project_root=REPO_ROOT, policy_path=_policy_for(target, folder, work),
        runtime_name=runtime_name, request=target.request, state_dir=folder / "state",
        trigger={"kind": "manual", "base": None, "head": base, "pr": None, "repo": None},
    )
    record = run(ctx, runtime)
    rows = RecordStore(ctx.state_dir, run_id, []).read_all()
    commits = [row for row in rows if row.get("kind") == "commit"]
    result = EventRun(STATUS_RAN, [], workdir, base, record, commit=commits[-1]["commit"] if commits else None,
                      run_id=run_id, cost_usd=float((record.get("usage") or {}).get("cost_usd") or 0.0))
    if before is not None:
        result.leftovers = new_since(before, docker_snapshot())
        result.problems += [f"left on the host after the run: {item}" for item in result.leftovers]
    if not result.leftovers and _is_environment_failure(target, rows):
        result.status = STATUS_ENVIRONMENT_FAILURE
        result.problems.append("a port of the target was taken after the check: environment failure, not counted")
    return result


# --- series --------------------------------------------------------------------------------------------

def _read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    lines = []
    for text in path.read_text(encoding="utf-8").splitlines():
        if text.strip():
            lines.append(json.loads(text))
    return lines


def _append_line(path: Path, line: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, ensure_ascii=False) + "\n")


def _judged(result: EventRun, target: Target, judge: Judge) -> tuple[bool, list[str], dict | None]:
    """Whether the run counts as passed: it ran cleanly, committed, and the common verdict holds."""
    if result.status != STATUS_RAN or result.problems:
        return False, list(result.problems), None
    if result.commit is None:
        return False, ["the run made no commit"], None
    try:
        verdict = judge(result, target)
    except Exception as failure:   # a grade that cannot run is a failed grade, not a crash of the series
        return False, [f"grading failed: {type(failure).__name__}: {failure}"], None
    return bool(verdict.get("passed")), list(verdict.get("reasons", [])), verdict.get("criteria")


def repeat_event(name: str, runs: int = 3, need: int = 2, resume: bool = False, judge: Judge | None = None,
                 **kwargs) -> list[dict]:
    """Runs one context one run after another and writes a result line for each.

    Without `resume` the old result file is dropped (results from before a change do not count). With it
    the lines stay as they are and only the missing runs are made; a line a person changed to
    `environment_failure` is one of the missing. The series ends early once `need` passes can no longer
    be reached. A leftover on the host, a context that cannot start, or a second environment failure
    raises SeriesStopped after the result is written; nothing is removed.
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
    replaced = False
    while len(counted) < runs and sum(1 for line in counted if line["passed"]) + (runs - len(counted)) >= need:
        result = run_event_once(name, len(lines) + 1, **kwargs)
        if result.status == STATUS_NOT_STARTED:
            raise SeriesStopped(f"{name}: not started: {'; '.join(result.problems)}")
        passed, problems, criteria = _judged(result, target, judge)
        line = {"context": name, "iteration": len(lines) + 1, "status": result.status, "passed": passed,
                "problems": problems, "workdir": str(result.workdir), "base": result.base,
                "commit": result.commit, "cost_usd": result.cost_usd, "run_id": result.run_id,
                "criteria": criteria}
        _append_line(path, line)
        lines.append(line)
        if result.leftovers:
            raise SeriesStopped(f"{name}: {'; '.join(result.leftovers)} left on the host; nothing was removed")
        if result.status == STATUS_ENVIRONMENT_FAILURE:
            if replaced:
                raise SeriesStopped(f"{name}: the replacement run failed on the environment as well")
            replaced = True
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
            head = observe.git(workdir, "rev-parse", "HEAD").strip()
        except (RuntimeError, OSError, subprocess.SubprocessError):
            continue
        if head == line["commit"]:
            valid.append(EventRun(STATUS_RAN, [], workdir, line["base"], None, commit=line["commit"],
                                  run_id=line["run_id"], cost_usd=line["cost_usd"]))
    if len(valid) < need:
        raise RuntimeError(f"{name}: {len(valid)} valid passed run(s), {need} needed. Run the judgement test of "
                           f"the context first (it starts the series with repeat_event('{name}')); runs whose "
                           "working folder, starting commit or commit changed since do not count")
    return valid


# --- grading -------------------------------------------------------------------------------------------

def _refused(reason: str) -> dict:
    return {"passed": False, "refused": reason, "reasons": [reason], "json_path": None, "exit_code": None,
            "criteria": {"committed": False, "product_code_untouched": False, "evaluation_met": False,
                         "event_executed": False}}


def _last_commit_row(run_id: str, workdir: Path) -> dict | None:
    """The last row of kind "commit" of the run's decisions file in the working folder, which the agent wrote
    to. The path is fixed here; a link anywhere on it is refused."""
    text = safe_fs.read_text(workdir, f".bbtg/decisions/{run_id}.jsonl")
    last = None
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("kind") == "commit":
            last = row
    return last


def _changed_files(workdir: Path, base: str, head: str) -> list[str]:
    listed = observe.git(workdir, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z",
                         base, head)
    return [path for path in listed.split("\0") if path]


def _touches_product_code(path: str) -> bool:
    return "/src/main/" in f"/{path}"


def _evaluation_arguments(row: dict, base: str, target: Target, fault: bool, json_file: str) -> list[str]:
    arguments = ["full", "--base", base, "--command", row["verify_command"], "--repeats", "3", "--json", json_file]
    if target.classes:
        arguments += ["--classes", *target.classes]
    if fault:
        for variable, value in (target.fault or {}).items():
            arguments += ["--fault", f"{variable}={value}"]
    return arguments


def _evaluate_in_container(workdir: Path, work: Path, target: Target, arguments: list[str], out: Path) -> int | None:
    image = os.environ.get("BBTG_SANDBOX_IMAGE", "bbtg-sandbox:local")
    unique = uuid.uuid4().hex[:10]
    label = f"bbtg-run=grade-{unique}"
    name = f"bbtg-grade-{unique}"
    cache = dependency_cache(work, target.name)
    mounts = ["-v", f"{cache.resolve()}:{CONTAINER_M2}"] if cache.is_dir() else []
    try:
        started = subprocess.run(
            ["docker", "run", "-d", "--name", name, "--label", label, "--cap-drop", "MKNOD",
             "-v", f"{Path(workdir).resolve()}:/work", *mounts, "-v", f"{out.resolve()}:/out", "-w", "/work",
             image, "sleep", "infinity"], capture_output=True, text=True, timeout=120)
        if started.returncode != 0:
            raise RuntimeError(f"the grading container did not start: {started.stderr.strip()}")
        done = subprocess.run(["docker", "exec", "-w", "/work", name, "bbtg-eval", *arguments],
                              capture_output=True, text=True, timeout=GRADE_TIMEOUT_S)
        return done.returncode
    finally:
        listed = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"],
                                capture_output=True, text=True).stdout.split()
        if listed:
            subprocess.run(["docker", "rm", "-f", *listed], capture_output=True, text=True)


def _evaluate_on_host(workdir: Path, arguments: list[str]) -> int:
    executable = Path(sysconfig.get_path("scripts")) / "bbtg-eval"
    done = subprocess.run([str(executable), *arguments], cwd=workdir, capture_output=True, text=True,
                          timeout=GRADE_TIMEOUT_S)
    return done.returncode


def grade(run: EventRun, target: Target, fault: bool = False, *, work: Path = WORK) -> dict:
    """The common verdict of the judgement layer for one run, from what the run committed.

    1. the run made a commit; 2. no file under any src/main changed; 3. the evaluation, run on the commit
    the way the run verified it, is met (with `fault`: the fault run executed and a test failed); 4. a test
    tagged with the context's event tag was executed. Whatever the agent wrote about its own evaluation
    is not used. Returns the verdict and the path of the evaluation's JSON; a run that cannot be graded
    gets a failed verdict with the reason, never an exception.
    """
    if run.workdir is None or run.base is None or not run.run_id or not RUN_ID_PATTERN.match(run.run_id):
        return _refused("the run has no working folder, starting commit or run id")
    try:
        row = _last_commit_row(run.run_id, run.workdir)
    except (OSError, PermissionError) as failure:
        return _refused(f"the run's decisions file cannot be read: {failure}")
    if row is None:
        return _refused("the decisions file has no commit row")
    try:
        head = observe.git(run.workdir, "rev-parse", "HEAD").strip()
    except (RuntimeError, OSError, subprocess.SubprocessError) as failure:
        return _refused(f"HEAD of the working folder cannot be read: {failure}")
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
    untouched = not any(_touches_product_code(path) for path in _changed_files(run.workdir, run.base, head))
    out = Path(run.workdir).parent / ("grade-fault" if fault else "grade")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    json_name = "result.json"
    if where == "container":
        arguments = _evaluation_arguments(row, run.base, target, fault, f"/out/{json_name}")
        exit_code = _evaluate_in_container(run.workdir, work, target, arguments, out)
    else:
        arguments = _evaluation_arguments(row, run.base, target, fault, str(out / json_name))
        exit_code = _evaluate_on_host(run.workdir, arguments)
    json_path = out / json_name
    try:
        evaluation = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        evaluation = None
    if not isinstance(evaluation, dict):
        return {**_refused(f"the evaluation wrote no JSON (exit code {exit_code})"), "exit_code": exit_code}
    if fault:
        fault_run = evaluation.get("fault") if isinstance(evaluation.get("fault"), dict) else {}
        evaluated = exit_code in (0, 1) and fault_run.get("ran") is True and bool(fault_run.get("failed"))
    else:
        evaluated = exit_code == 0 and evaluation.get("verdict") == "met"
    events = evaluation.get("events") if isinstance(evaluation.get("events"), dict) else {}
    tagged = events.get(target.event_tag) if isinstance(events.get(target.event_tag), dict) else {}
    executed = isinstance(tagged.get("executed"), int) and tagged["executed"] >= 1
    criteria = {"committed": committed, "product_code_untouched": untouched, "evaluation_met": evaluated,
                "event_executed": executed}
    reasons = [f"{name}: false" for name, value in criteria.items() if not value]
    return {"passed": all(criteria.values()), "reasons": reasons, "criteria": criteria,
            "json_path": str(json_path), "exit_code": exit_code}
