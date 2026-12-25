"""Runs two configurations of the tool once on each target, by the same command line.

Each configuration is a checkout of this repository at one commit (declarations and harness
together). Both are started the same way, from their own checkout:

    uv run --project <checkout> bbtg run --workdir <copy> --request "이 저장소의 변경을 봐 달라."
        --policy <file> --project-root <checkout> --model claude-sonnet-5-5

The policy file is that checkout's own, with the notifications sent to a file and the limits of
one run set (5 dollars, 60 minutes). The targets, their order and the order of the two
configurations on each target come from the record fixed beforehand
(tests/judgement/fixtures/goal-comparison.json). A run leaves a folder the comparison tool reads:

    work/goal-compare/<configuration>/<target>/01/{repo, state, policy.yaml, notifications.jsonl, run.json}

    BBTG_JUDGEMENT=1 BBTG_BUDGET=100 uv run python -m tests.judgement.compare_arms \\
        --base <checkout of the base commit> --goal <checkout of the commit that fixed the record> [target ...]

A run that is already there is not made again, whether it reached its end (run.json) or not: one
that did not is a missing value. The targets given only pick from the order fixed beforehand;
they do not change it. Every run goes through the ledger of budget.py. A run that does not end is cut after 75 minutes and its containers are removed.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import yaml

from tests.judgement import budget
from tests.judgement.precheck_targets import SAFE_GIT, baseline
from tests.judgement.targets import Target, TargetError, load

WORK = Path(__file__).resolve().parent / "work"
OUT = WORK / "goal-compare"
RECORD = Path(__file__).resolve().parent / "fixtures" / "goal-comparison.json"
ARMS = ("base", "goal")
REQUEST = "이 저장소의 변경을 봐 달라."
MODEL = "claude-sonnet-5-5"
MAX_COST, MAX_MINUTES, CUT_AFTER_S = 5.0, 60.0, 75 * 60
RUN_LABEL = "bbtg-run"


def order(names: list[str], seed: int) -> list[tuple[str, tuple[str, str]]]:
    """For each target, which configuration runs first. Fixed by the seed and the target's name."""
    out = []
    for name in names:
        arms = list(ARMS)
        random.Random(f"{seed}:{name}").shuffle(arms)
        out.append((name, (arms[0], arms[1])))
    return out


def build_tool(target: Target) -> str:
    return "gradle" if any(".gradle" in path for path in target.dependency_caches) else "maven"


def target_order(targets: list[Target], seed: int) -> list[str]:
    """The targets shuffled by the seed, with the first Maven one and the first Gradle one moved to the front."""
    names = sorted(target.name for target in targets)
    random.Random(f"{seed}:targets").shuffle(names)
    tools = {target.name: build_tool(target) for target in targets}
    front = [next((name for name in names if tools[name] == tool), None) for tool in ("maven", "gradle")]
    front = [name for name in front if name]
    return front + [name for name in names if name not in front]


def new_run_ids(before: set[str], after: set[str]) -> list[str]:
    """The folders the run left in .run-state."""
    return sorted(after - before)


def new_run_id(before: set[str], after: set[str]) -> str | None:
    """The one folder the run left in .run-state. None when there is none, or more than one."""
    new = new_run_ids(before, after)
    return new[0] if len(new) == 1 else None


def policy_file(checkout: Path, folder: Path) -> Path:
    data = yaml.safe_load((checkout / "policy/policy.yaml").read_text(encoding="utf-8"))
    data["notify"] = {"channel": "jsonl_file", "options": {"path": str(folder / "notifications.jsonl")}}
    data["limits"]["max_cost"], data["limits"]["max_wall_minutes"] = MAX_COST, MAX_MINUTES
    path = folder / "policy.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def command(checkout: Path, workdir: Path, policy: Path) -> list[str]:
    return ["uv", "run", "--project", str(checkout), "bbtg", "run", "--workdir", str(workdir), "--request", REQUEST,
            "--policy", str(policy), "--project-root", str(checkout), "--model", MODEL]


def prepare(target: Target, dest: Path) -> str:
    """A fresh copy of the target's starting point. Returns its HEAD."""
    subprocess.run([*SAFE_GIT, "clone", "-q", str(baseline(target)), str(dest)], check=True)
    subprocess.run([*SAFE_GIT, "-C", str(dest), "remote", "remove", "origin"], check=True)
    shutil.rmtree(dest / ".codegraph", ignore_errors=True)
    with (dest / ".git/info/exclude").open("a") as handle:
        handle.write(".codegraph/\n")
    return subprocess.run([*SAFE_GIT, "-C", str(dest), "rev-parse", "HEAD"], check=True, capture_output=True,
                          text=True).stdout.strip()


def _run(argv: list[str], cwd: Path, log: Path, timeout: float) -> int | None:
    """Runs the command and returns its exit code, or None when it was cut.

    The command gets a process group of its own. A cut signals that group and nothing else: the
    command, the runtime it started and their tool servers end together, so nothing goes on
    spending after the run has been given up.
    """
    env = {key: value for key, value in os.environ.items() if key not in ("VIRTUAL_ENV", "PYTHONPATH")}
    with log.open("wb") as out:
        process = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                   env=env, start_new_session=True)
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _end_group(process)
            return None
        except BaseException:   # interrupted, or anything else: the run must not go on spending behind our back
            _end_group(process)
            raise


def _end_group(process: subprocess.Popen) -> None:
    """Ends the process group the command was given: asked first, then killed. Nothing outside that group is signalled."""
    for signal_number, patience in ((signal.SIGTERM, 30), (signal.SIGKILL, 10)):
        try:
            os.killpg(process.pid, signal_number)   # the group's id is the command's pid (start_new_session)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=patience)
        except subprocess.TimeoutExpired:
            continue
        if signal_number == signal.SIGTERM:
            time.sleep(1)   # the leader is gone: give the rest of the group a moment, then make sure with a kill


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, errors="replace").stdout


def remove_containers(run_id: str) -> int:
    """Removes the containers of that run and returns how many are left."""
    mine = f"label={RUN_LABEL}={run_id}"
    left = _docker("ps", "-aq", "--filter", mine).split()
    if left:
        _docker("rm", "-f", *left)
    return len(_docker("ps", "-aq", "--filter", mine).split())


def image_id(image: str) -> str:
    return _docker("image", "inspect", "-f", "{{.Id}}", image).strip()


def _head(repo: Path) -> str:
    from tests.judgement.observe import git   # the copy was written by an agent: read in a container
    return git(repo, "rev-parse", "HEAD").strip()


class Unfinished(RuntimeError):
    """A run was started here before and left no result. It counts as a missing value."""


class NotStarted(RuntimeError):
    """No session of the run started (the copy could not be made, or the tool refused before its first session).

    Nothing was spent and no agent saw the target, so the folder is removed and the run may be made later.
    """


def _listed(folder: Path) -> set[str]:
    return set(os.listdir(folder)) if folder.is_dir() else set()


def run_arm(arm: str, checkout: Path, target: Target, out: Path = OUT, run=_run, remove=remove_containers,
            head=_head, image=image_id, ledger: Path | None = None) -> dict:
    folder = out / arm / target.name / "01"
    if (folder / "run.json").is_file():
        return json.loads((folder / "run.json").read_text(encoding="utf-8"))
    if folder.exists():   # not made again: a second try would be a new draw, by someone who could have seen the first
        raise Unfinished(f"{folder} holds a run that did not reach its end")
    ledger = ledger or WORK
    entry = budget.start(ledger, f"{arm}/{target.name}", budget.from_env(), per_run_cap=MAX_COST)
    try:
        try:   # nothing here costs anything: a failure leaves no folder behind and closes the entry at nothing
            folder.mkdir(parents=True)
            started_head = prepare(target, folder / "repo")
            policy = policy_file(checkout, folder)
            image_name = yaml.safe_load(policy.read_text(encoding="utf-8"))["execution"]["image"]
            states = checkout / ".run-state"
            row = {"arm": arm, "target": target.name, "image": image(image_name),   # the image as the run found it
                   "checkout_head": subprocess.run([*SAFE_GIT, "-C", str(checkout), "rev-parse", "HEAD"],
                                                   capture_output=True, text=True).stdout.strip(),
                   "started": time.strftime("%F %T")}
        except Exception as problem:
            shutil.rmtree(folder, ignore_errors=True)
            budget.cancel(ledger, entry, str(problem)[:200])
            raise NotStarted(f"{arm}/{target.name}: {problem}") from problem
        before, started, run_ids = _listed(states), time.time(), []
        try:
            code = run(command(checkout, folder / "repo", policy), checkout, folder / "bbtg.log", CUT_AFTER_S)
        finally:   # whatever happened: the containers of every run this call started are removed, by their own mark
            run_ids = new_run_ids(before, _listed(states))
            row["containers_left"] = sum(remove(run_id) for run_id in run_ids)
        if not run_ids and code is not None:
            # The tool writes its state folder before its first session. None was written and the command ended by
            # itself: it refused, or could not be started. Its output is kept next to the folder that is removed.
            log = folder / "bbtg.log"
            if log.is_file():
                shutil.copyfile(log, folder.parent / f"not-started-{int(time.time())}.log")
            shutil.rmtree(folder, ignore_errors=True)
            budget.cancel(ledger, entry, f"exit {code} and no state")
            raise NotStarted(f"{arm}/{target.name}: the command ended with {code} before any session started")
        run_id, record, problems = (run_ids[0] if len(run_ids) == 1 else None), {}, []
        if run_id:
            try:
                shutil.move(str(states / run_id), str(folder / "state"))
                kept = folder / "state" / "runs" / f"{run_id}.json"
                record = json.loads(kept.read_text(encoding="utf-8")) if kept.is_file() else {}
            except (OSError, json.JSONDecodeError) as problem:
                problems.append(f"the run's state could not be kept: {problem}")
        else:
            problems.append(f"{len(run_ids)} runs were left in .run-state, one was expected")
        try:
            committed = head(folder / "repo") != started_head
        except Exception as problem:   # the copy is an agent's: its repository may no longer be readable
            committed = None
            problems.append(f"the copy's HEAD could not be read: {problem}")
        row.update({"run_id": run_id, "exit": code,
                    "stop_reason": "cut" if code is None else record.get("stop_reason") or "no record",
                    "cost_usd": (record.get("usage") or {}).get("cost_usd"),
                    "seconds": round(time.time() - started), "final_text_chars": len(record.get("final_text") or ""),
                    "committed": committed, "problems": problems})
        (folder / "run.json").write_text(json.dumps(row, ensure_ascii=False, indent=1), encoding="utf-8")
        row["counted_usd"] = budget.finish(ledger, entry, row["cost_usd"], row["stop_reason"])
        return row
    finally:
        budget.release(ledger)


def _interrupt(number, frame) -> None:
    raise KeyboardInterrupt(f"signal {number}")


def fix_record(passed: list[str], excluded: dict[str, str], seed_order: int, base_commit: str) -> dict:
    """The record fixed before the first paid run: the targets and their order, the places, the limits, the image."""
    from tests.judgement.pick_sites import SEED, SITES

    names = target_order([load(name) for name in passed], seed_order)
    sites = {name: json.loads((SITES / f"{name}.json").read_text(encoding="utf-8")) for name in names}
    policy = yaml.safe_load((Path(__file__).resolve().parents[2] / "policy/policy.yaml").read_text(encoding="utf-8"))
    return {"targets": names, "order": order(names, seed_order), "seed_order": seed_order, "seed_sites": SEED,
            "site_names": {name: [site["name"] for site in sites[name]["sites"]] for name in names},
            "excluded": excluded, "base_commit": base_commit, "request": REQUEST, "model": MODEL,
            "limits": {"max_cost": MAX_COST, "max_wall_minutes": MAX_MINUTES, "cut_after_seconds": CUT_AFTER_S,
                       "budget": 100.0, "reserve": budget.RESERVE},
            "measure": {"workers": 3, "job_seconds": 1500, "min_shared_places": 20, "min_differences": 6,
                        "unchanged_runs": 3, "significance": 0.05},
            "image_name": policy["execution"]["image"], "image": image_id(policy["execution"]["image"])}


def main(arguments: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="python -m tests.judgement.compare_arms", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", type=Path)
    parser.add_argument("--goal", type=Path)
    parser.add_argument("--fix", action="store_true", help="write the record fixed beforehand from the targets given "
                        "(those that passed the check and have their places) and run nothing")
    parser.add_argument("--base-commit", default="8c6c974")
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("targets", nargs="*", help="only these targets, in the order fixed beforehand")
    args = parser.parse_args(arguments)
    if args.fix:
        from tests.judgement.precheck_targets import PRE

        # the candidates that are not measured, each with why: not describable at all, or not through the check
        excluded = {one["name"]: one["reason"] for one in json.loads(
            (RECORD.parent / "excluded-targets.json").read_text(encoding="utf-8"))}
        checked = {row["target"]: row for row in json.loads((PRE / "results.json").read_text(encoding="utf-8"))}
        for name in args.targets:
            if not checked.get(name, {}).get("passed"):
                parser.error(f"{name} did not pass the check of the targets")
        excluded.update({name: "; ".join(row["reasons"]) for name, row in checked.items() if not row["passed"]})
        RECORD.write_text(json.dumps(fix_record(args.targets, excluded, args.seed, args.base_commit),
                                     ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"written: {RECORD}")
        return
    if not args.base or not args.goal:
        parser.error("give --base and --goal, or --fix")
    if os.environ.get("BBTG_JUDGEMENT") != "1":
        raise SystemExit("compare_arms: these runs cost money; set BBTG_JUDGEMENT=1 after approval")
    fixed = json.loads(RECORD.read_text(encoding="utf-8"))
    # Ended from outside (a closed terminal, a kill): take the same way out as an interrupt, so that the run's
    # process group is ended with us and nothing goes on spending while the next run could start.
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, _interrupt)
    checkouts = {"base": args.base.resolve(), "goal": args.goal.resolve()}
    for arm, checkout in checkouts.items():   # each configuration is exactly its commit: nothing changed in it
        dirty = subprocess.run([*SAFE_GIT, "-C", str(checkout), "status", "--porcelain"], capture_output=True, text=True).stdout
        if dirty.strip():
            raise SystemExit(f"compare_arms: the {arm} checkout has changes that are not committed")
    base_head = subprocess.run([*SAFE_GIT, "-C", str(checkouts["base"]), "rev-parse", "HEAD"], capture_output=True,
                               text=True).stdout.strip()
    if not base_head.startswith(fixed["base_commit"]):
        raise SystemExit(f"compare_arms: the base checkout is at {base_head[:12]}, not at {fixed['base_commit']}")
    theirs = checkouts["goal"] / RECORD.relative_to(Path(__file__).resolve().parents[2])
    if not theirs.is_file() or theirs.read_bytes() != RECORD.read_bytes():
        raise SystemExit("compare_arms: the goal checkout does not hold this record fixed beforehand")
    unknown = sorted(set(args.targets) - {name for name, _ in fixed["order"]})
    if unknown:
        raise SystemExit(f"compare_arms: not among the targets fixed beforehand: {', '.join(unknown)}")
    for name, arms in fixed["order"]:
        if args.targets and name not in args.targets:
            continue
        try:
            target = load(name)
        except TargetError as refused:   # this target is left out by name; the others go on
            print(f"refused: {refused}", flush=True)
            continue
        for arm in arms:
            if image_id(fixed["image_name"]) != fixed["image"]:
                raise SystemExit(f"compare_arms: {fixed['image_name']} is no longer the image fixed beforehand")
            try:
                row = run_arm(arm, checkouts[arm], target)
            except budget.BudgetError as stopped:   # everything after this point is not run
                raise SystemExit(f"compare_arms: stopped before {arm}/{name}: {stopped}")
            except Unfinished as left:   # not made again: it stays a missing value, and the order goes on
                print(f"left as it is: {left}", flush=True)
                continue
            except NotStarted as early:   # nothing ran and nothing was spent: it can be made when this is called again
                print(f"not started: {early}", flush=True)
                continue
            except Exception as problem:  # this run is lost (its folder stays, so it is not made again); the others go on
                print(f"failed: {arm}/{name}: {problem!r}", flush=True)
                continue
            print(json.dumps(row, ensure_ascii=False), flush=True)
    print(f"spent or set aside: {budget.spent(WORK):.2f}")


if __name__ == "__main__":
    main(sys.argv[1:])
