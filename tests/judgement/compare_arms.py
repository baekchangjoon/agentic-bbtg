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

A run that is already there (run.json) is not made again. Every run goes through the ledger of
budget.py. A run that does not end is cut after 75 minutes and its containers are removed.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path

import yaml

from tests.judgement import budget
from tests.judgement.precheck_targets import SAFE_GIT, baseline
from tests.judgement.targets import Target, load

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


def new_run_id(before: set[str], after: set[str]) -> str | None:
    """The one folder the run left in .run-state. None when there is none, or more than one."""
    new = sorted(after - before)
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
    """Runs the command and returns its exit code, or None when it was cut. Only that process is signalled."""
    env = {key: value for key, value in os.environ.items() if key not in ("VIRTUAL_ENV", "PYTHONPATH")}
    with log.open("wb") as out:
        process = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, env=env)
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            return None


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


def run_arm(arm: str, checkout: Path, target: Target, out: Path = OUT, run=_run, remove=remove_containers,
            head=_head, image=image_id, ledger: Path | None = None) -> dict:
    folder = out / arm / target.name / "01"
    if (folder / "run.json").is_file():
        return json.loads((folder / "run.json").read_text(encoding="utf-8"))
    ledger = ledger or WORK
    entry = budget.start(ledger, f"{arm}/{target.name}", budget.from_env())
    try:
        if folder.exists():   # a run that did not reach its end: kept aside, its reserve stays in the ledger
            folder.rename(folder.with_name(f"01.unfinished-{int(time.time())}"))
        folder.mkdir(parents=True)
        started_head = prepare(target, folder / "repo")
        policy = policy_file(checkout, folder)
        image_name = yaml.safe_load(policy.read_text(encoding="utf-8"))["execution"]["image"]
        states = checkout / ".run-state"
        before = set(os.listdir(states)) if states.is_dir() else set()
        started = time.time()
        code = run(command(checkout, folder / "repo", policy), checkout, folder / "bbtg.log", CUT_AFTER_S)
        run_id = new_run_id(before, set(os.listdir(states)) if states.is_dir() else set())
        record = {}
        if run_id:
            shutil.move(str(states / run_id), str(folder / "state"))
            kept = folder / "state" / "runs" / f"{run_id}.json"
            record = json.loads(kept.read_text(encoding="utf-8")) if kept.is_file() else {}
        row = {"arm": arm, "target": target.name, "run_id": run_id, "exit": code,
               "stop_reason": "cut" if code is None else record.get("stop_reason") or "no record",
               "cost_usd": (record.get("usage") or {}).get("cost_usd"),
               "seconds": round(time.time() - started), "final_text_chars": len(record.get("final_text") or ""),
               "committed": head(folder / "repo") != started_head, "image": image(image_name),
               "containers_left": remove(run_id) if run_id else None,
               "checkout_head": subprocess.run([*SAFE_GIT, "-C", str(checkout), "rev-parse", "HEAD"],
                                               capture_output=True, text=True).stdout.strip(),
               "started": time.strftime("%F %T", time.localtime(started))}
        (folder / "run.json").write_text(json.dumps(row, ensure_ascii=False, indent=1), encoding="utf-8")
        row["counted_usd"] = budget.finish(ledger, entry, row["cost_usd"], row["stop_reason"])
        return row
    finally:
        budget.release(ledger)


def main(arguments: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="python -m tests.judgement.compare_arms", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--goal", type=Path, required=True)
    parser.add_argument("targets", nargs="*", help="only these targets, in the order fixed beforehand")
    args = parser.parse_args(arguments)
    if os.environ.get("BBTG_JUDGEMENT") != "1":
        raise SystemExit("compare_arms: these runs cost money; set BBTG_JUDGEMENT=1 after approval")
    fixed = json.loads(RECORD.read_text(encoding="utf-8"))
    checkouts = {"base": args.base.resolve(), "goal": args.goal.resolve()}
    for arm, checkout in checkouts.items():   # each configuration is exactly its commit: nothing changed in it
        dirty = subprocess.run([*SAFE_GIT, "-C", str(checkout), "status", "--porcelain"], capture_output=True, text=True).stdout
        if dirty.strip():
            raise SystemExit(f"compare_arms: the {arm} checkout has changes that are not committed")
    theirs = checkouts["goal"] / RECORD.relative_to(Path(__file__).resolve().parents[2])
    if not theirs.is_file() or theirs.read_bytes() != RECORD.read_bytes():
        raise SystemExit("compare_arms: the goal checkout does not hold this record fixed beforehand")
    for name, arms in fixed["order"]:
        if args.targets and name not in args.targets:
            continue
        for arm in arms:
            try:
                row = run_arm(arm, checkouts[arm], load(name))
            except budget.BudgetError as stopped:
                raise SystemExit(f"compare_arms: stopped before {arm}/{name}: {stopped}")
            print(json.dumps(row, ensure_ascii=False), flush=True)
    print(f"spent or set aside: {budget.spent(WORK):.2f}")


if __name__ == "__main__":
    main(sys.argv[1:])
