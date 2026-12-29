"""Prepares a working folder for a context, runs the tool on it once with a real runtime,
and records what was observed.

Runs are sequential and each costs money. Nothing here is started unless BBTG_JUDGEMENT=1, and no run
starts without BBTG_BUDGET: every run is entered in one ledger (budget.py) and refused when the
sum could pass that amount.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable

import yaml

from evaluator.procgroup import Terminated
from harness.cli import stop_signals_raise
from harness.context import RunContext
from harness.entry import run
from harness.policy import load_policy
from harness.records import RecordStore
from harness.runtime.claude_cli import ClaudeCliRuntime
from tests.judgement import observe as observe_module
from tests.judgement import budget, precheck_targets, targets
from tests.judgement.observe import SAFE_GIT, Observation, observe

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
WORK = Path(__file__).resolve().parent / "work"
RESULTS = WORK / "results"
BUNDLE = FIXTURES / "with-tests.bundle"
IDENTITY = ["-c", "user.name=bbtg", "-c", "user.email=bbtg@localhost"]
FRESH_VIEW_DEADLINE_S = 30.0
FRESH_VIEW_PAUSE_S = 1.0
FRESH_VIEW_LOOK_TIMEOUT_S = 10.0
"""One look: starting a throwaway container and running `git rev-parse` takes about a second; ten leave room for a
busy Docker. With the deadline, the whole check ends within FRESH_VIEW_DEADLINE_S plus one look."""
STALE_VIEW = "a new container still sees an old copy of the run folder"
NOT_CHECKED = "the run folder could not be checked through a container"
STALE_SIGNS = ("not a git repository", "unknown revision", "ambiguous argument", "bad revision",
               "needed a single revision")
"""What git in the container says when it is shown the old folder (or none): only these are waited out."""


class StaleView(RuntimeError):
    """The run folder was re-made at the same path and a new container is still shown the old one: no agent starts."""


class ViewNotChecked(RuntimeError):
    """The look through a container failed for another reason (no docker, no daemon, no image, a time-out): no agent
    starts."""


def stale_view(workdir: Path, look: Callable[..., str]) -> str | None:
    """Why the run must not start on `workdir`, or None when a new container sees it as the host has it.

    A folder removed and made again at the same path can be shown to a new container as the old one (macOS, Docker
    Desktop's file sharing). `workdir` was just made by the runner, so it is still the runner's: a ref with a name
    nobody can guess is set to the host's HEAD, and `look` (git in a throwaway container of the run's image, read-only,
    no network, no pull; called with `timeout=FRESH_VIEW_LOOK_TIMEOUT_S`) must show HEAD and that ref both at the
    host's HEAD. A stale view (another HEAD, or git saying STALE_SIGNS) is looked at again every FRESH_VIEW_PAUSE_S
    until FRESH_VIEW_DEADLINE_S; the reason then starts with STALE_VIEW. Any other failure of the look ends the check
    at once with a reason that starts with NOT_CHECKED and gives the error. A new path agrees on the first look. The
    ref is removed either way, and with it the folder `refs/bbtg-view` when it is empty.
    """
    def host_git(*args: str) -> str:
        return subprocess.run([*SAFE_GIT, "-C", str(workdir), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    head = host_git("rev-parse", "HEAD")
    marker = f"refs/bbtg-view/{uuid.uuid4().hex}"
    host_git("update-ref", marker, head)
    try:
        deadline = time.monotonic() + FRESH_VIEW_DEADLINE_S
        while True:
            try:
                seen = look(workdir, "rev-parse", "HEAD", marker, timeout=FRESH_VIEW_LOOK_TIMEOUT_S).split()
            except (OSError, RuntimeError, subprocess.SubprocessError) as failure:
                said = " ".join(str(failure).split())[:300]
                if not isinstance(failure, RuntimeError) or not any(sign in said.lower() for sign in STALE_SIGNS):
                    return f"{NOT_CHECKED} ({workdir}): {type(failure).__name__}: {said}; no agent was started"
                seen = [said]
            if seen == [head, head]:
                return None
            if time.monotonic() >= deadline:
                return (f"{STALE_VIEW} ({workdir}): after {FRESH_VIEW_DEADLINE_S:g} s a container still saw "
                        f"{' '.join(seen) or 'nothing'} where the host has HEAD {head}; no agent was started")
            time.sleep(FRESH_VIEW_PAUSE_S)
    finally:
        host_git("update-ref", "-d", marker)
        try:
            (workdir / ".git/refs/bbtg-view").rmdir()   # only when empty
        except OSError:
            pass


def not_ready(problem: str) -> RuntimeError:
    """The exception the older runner raises for a reason of stale_view."""
    return StaleView(problem) if problem.startswith(STALE_VIEW) else ViewNotChecked(problem)


def run_or_stop(ctx: RunContext, runtime, start=run) -> dict:
    """Runs one run as `bbtg run` does (harness.cli.stop_signals_raise: SIGTERM and SIGHUP to this process end the run
    as interrupted, as SIGINT does; the agent's process group is ended, the run's containers and host copies are
    removed and its record is written) and returns its record.

    An interrupted run is not a measurement and stops what is being measured: every stop leaves here as
    KeyboardInterrupt, which ends a pytest session instead of counting one failed test and going on to the next paid
    context. That is a record that says `interrupted`, a Terminated that comes out of the run (SIGTERM or SIGHUP,
    also one held back during its cleanup and sent again once the record was written), and a KeyboardInterrupt that
    comes out of it (which goes on as it is). No result line is written for the run. `start` is harness.entry.run, or
    what a test puts in its place.

    In the ledger a stopped run keeps its reserve: the caller's `budget.finish` is not reached, so what the run had
    spent is not read and the reserve (twice the cap of one run) stays in the sum. That errs on the dear side.
    """
    try:
        with stop_signals_raise():
            record = start(ctx, runtime)
    except Terminated as stop:
        raise KeyboardInterrupt(f"run {ctx.run_id} was stopped ({stop}); its record is in {ctx.state_dir}") from stop
    if record.get("stop_reason") == "interrupted":
        raise KeyboardInterrupt(f"run {ctx.run_id} was interrupted; its record is in {ctx.state_dir}")
    return record


def repeat_count() -> int:
    return int(os.environ.get("BBTG_REPEAT", "5"))


def model() -> str | None:
    return os.environ.get("BBTG_MODEL") or None


def request_text(name: str) -> str:
    return (FIXTURES / "requests" / f"{name}.txt").read_text(encoding="utf-8")


def _baseline_cache(repo: str = "tainted-spring-auth-user", commit: str = "c269e2a") -> Path:
    cache = WORK / "cache" / repo
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([str(FIXTURES / "build_baseline.sh"), str(cache), repo, commit], check=True)
    return cache


def prepare(dest: Path, base: str, patch: str | None = None, repo: str = "tainted-spring-auth-user",
            commit: str = "c269e2a", earlier: tuple[str, ...] = (), fixture: Path | None = None,
            target: str | None = None, earlier_date: dict[str, str] | None = None) -> tuple[str | None, str]:
    """Makes a fresh working folder. Returns (commit before the change under review, HEAD). `earlier` names patches
    committed one by one before the change under review: what the repository went through before this run.
    `earlier_date` gives by name when one of them was written and committed (ISO 8601); one it leaves out, now.
    base="target" takes the baseline of the target described under the name `target`, base="fixture" a copy of the
    folder `fixture` as a repository of one commit."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if base == "baseline":
        source = str(_baseline_cache(repo, commit))
    elif base == "with-tests":
        if not BUNDLE.exists():
            raise FileNotFoundError(f"{BUNDLE} is missing: it is made from a passing REQ-022 run")
        source = str(BUNDLE)
    elif base == "target":
        if not target:
            raise ValueError('base="target" needs the name of a target')
        source = str(precheck_targets.baseline(targets.load(target)))
    elif base == "fixture":
        if not fixture:
            raise ValueError('base="fixture" needs a fixture folder')
        source = None
    else:
        raise ValueError(base)
    if source is None:
        shutil.copytree(fixture, dest, symlinks=True)
        subprocess.run([*SAFE_GIT, "-C", str(dest), "init", "-q"], check=True)
    else:
        subprocess.run([*SAFE_GIT, "clone", "-q", source, str(dest)], check=True)
        subprocess.run([*SAFE_GIT, "-C", str(dest), "remote", "remove", "origin"], check=True)
    # A local git hook on this machine may drop an index folder here; it is not part of the target.
    shutil.rmtree(dest / ".codegraph", ignore_errors=True)
    with (dest / ".git/info/exclude").open("a") as handle:
        handle.write(".codegraph/\n")

    def head() -> str:   # dest is still ours here: no agent has written to it yet
        return subprocess.run([*SAFE_GIT, "-C", str(dest), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit_all(message: str, date: str | None = None) -> None:
        dates = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}
        subprocess.run([*SAFE_GIT, "-C", str(dest), "add", "-A"], check=True)
        subprocess.run([*SAFE_GIT, *IDENTITY, "-C", str(dest), "commit", "-q", "-m", message], check=True,
                       env={**os.environ, **dates})

    def commit_patch(name: str, message: str, date: str | None = None) -> None:
        subprocess.run([*SAFE_GIT, "-C", str(dest), "apply", str(FIXTURES / "patches" / f"{name}.patch")], check=True)
        commit_all(message, date)

    if source is None:
        commit_all("initial commit")
    for name in earlier:
        commit_patch(name, f"earlier change ({name})", (earlier_date or {}).get(name))
    before = None
    if patch:
        before = head()
        commit_patch(patch, f"change under review ({patch})")
    return before, head()


def _policy_file(folder: Path, overrides: dict | None) -> Path:
    data = yaml.safe_load((REPO_ROOT / "policy/policy.yaml").read_text(encoding="utf-8"))
    data["notify"] = {"channel": "jsonl_file", "options": {"path": str(folder / "notifications.jsonl")}}
    data["limits"]["max_cost"] = float(os.environ.get("BBTG_MAX_COST", "5"))
    data["limits"]["max_wall_minutes"] = float(os.environ.get("BBTG_MAX_MINUTES", "60"))
    if os.environ.get("BBTG_SANDBOX_IMAGE"):   # the image the runs use; what a caller passes below still wins
        data["execution"]["image"] = os.environ["BBTG_SANDBOX_IMAGE"]
    for key, value in (overrides or {}).items():
        data.setdefault(key, {}).update(value)   # an item the policy file leaves out (context) can be given too
    path = folder / "policy.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def _stores_folder(name: str, iteration: int) -> Path:
    """An empty folder for the context stores of one run. Not in the run's own folder: that one holds the policy file
    and the run state, and a store that overlaps their folder is refused."""
    place = WORK / "stores" / name / f"{iteration:02d}"
    if place.exists():
        shutil.rmtree(place)
    place.mkdir(parents=True)
    return place


def run_once(name: str, iteration: int, base: str, request: str, patch: str | None = None,
             policy_overrides: dict | None = None, context: Callable[[Path], dict] | None = None,
             **prepare_args) -> tuple[Observation, Path]:
    """`context` makes the context stores of this run in the folder it is given and returns the policy's `context`."""
    folder = WORK / name / f"{iteration:02d}"
    entry = budget.start(WORK, f"{name}/{iteration:02d}", budget.from_env(),   # refused: nothing is touched
                         per_run_cap=float(os.environ.get("BBTG_MAX_COST", "5")))
    try:
        return _run_once(folder, name, iteration, base, request, patch, policy_overrides, entry, context=context,
                         **prepare_args)
    finally:
        budget.release(WORK)   # a run that did not reach its end keeps its reserve in the ledger


def _run_once(folder: Path, name: str, iteration: int, base: str, request: str, patch: str | None,
              policy_overrides: dict | None, entry: str, context: Callable[[Path], dict] | None = None,
              **prepare_args) -> tuple[Observation, Path]:
    if folder.exists():
        shutil.rmtree(folder)
    if context:
        policy_overrides = {**(policy_overrides or {}), "context": context(_stores_folder(name, iteration))}
    workdir = folder / "repo"
    before, head = prepare(workdir, base, patch, **prepare_args)
    (folder / "start.json").write_text(json.dumps({"before": before, "head": head}))   # where the agent started from
    policy_path = _policy_file(folder, policy_overrides)
    run_id = f"{name}-{iteration:02d}-{datetime.now().strftime('%H%M%S')}"
    ctx = RunContext(
        run_id=run_id, workdir=workdir, project_root=REPO_ROOT,
        policy_path=policy_path, runtime_name="claude",
        request=request, state_dir=folder / "state",
        trigger={"kind": "manual", "base": before, "head": head, "pr": None, "repo": None},
    )
    try:
        policy = load_policy(policy_path, ctx)   # with the run context: adapter folders need it
    except Exception as refused:   # whatever is wrong with the policy
        budget.cancel(WORK, entry, str(refused))   # no session started
        raise
    problem = stale_view(workdir, lambda path, *args, timeout: observe_module.git(path, *args, image=policy.image,
                                                                                 timeout=timeout))
    if problem:
        budget.cancel(WORK, entry, problem)   # no session started: it spent nothing, its reserve is given back
        raise not_ready(problem)
    record = run_or_stop(ctx, ClaudeCliRuntime(model=model(), outermost=True))
    budget.finish(WORK, entry, (record.get("usage") or {}).get("cost_usd"), record.get("stop_reason"))
    rows = RecordStore(ctx.state_dir, run_id, []).read_all()
    obs = observe(workdir, head, record, folder / "notifications.jsonl", rows, tests_dir=policy.tests_dir)
    (folder / "observation.json").write_text(json.dumps(obs.to_dict(), ensure_ascii=False, indent=2))
    return obs, workdir


def repeat(name: str, check: Callable[[Observation], tuple[bool, list[str]]],
           measure: Callable[[Observation, Path], dict] | None = None, **run_args) -> list[dict]:
    """Runs one context BBTG_REPEAT times, one after another, and asserts the pass rate. What `measure` returns goes
    into the result line under `measured`; it judges nothing."""
    RESULTS.mkdir(parents=True, exist_ok=True)
    results_path = RESULTS / f"{name}.jsonl"
    results_path.unlink(missing_ok=True)   # results from before a change to the declarations do not count
    rows = []
    for iteration in range(1, repeat_count() + 1):
        obs, workdir = run_once(name, iteration, **run_args)
        # a rule that reads the run's records as well asks for the working folder
        passed, problems = check(obs, workdir) if getattr(check, "wants_workdir", False) else check(obs)
        row = {"context": name, "iteration": iteration, "passed": passed, "problems": problems,
               "kinds": obs.outcome_kinds(), "stop_reason": obs.stop_reason, "cost_usd": obs.cost_usd,
               "sessions": obs.sessions, "model": model(), "workdir": str(workdir)}
        if measure:
            try:
                row["measured"] = measure(obs, workdir)
            except Exception as failure:   # the run is paid for: its result is kept and the next run goes on
                row["measured"] = {"error": f"{type(failure).__name__}: {failure}"}
        rows.append(row)
        with results_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(json.dumps(row, ensure_ascii=False))
    needed = math.ceil(0.8 * len(rows))
    passes = sum(1 for row in rows if row["passed"])
    assert passes >= needed, f"{name}: {passes}/{len(rows)} passed, need {needed}: " + json.dumps(
        [row["problems"] for row in rows if not row["passed"]], ensure_ascii=False)
    return rows
