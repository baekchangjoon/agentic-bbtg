"""REQ-296: one request carried through by the kiro runtime with a real model. It costs credits.

Whether the agent judged well is not looked at, only that the run goes through. The person who pays approves the
context, the credits and the minutes beforehand, so none of the three has a default: without them the test fails
before it starts anything. The ledger of the other paid tests counts dollars and is left alone.

    BBTG_JUDGEMENT=1 BBTG_KIRO_CONTEXT=j3 BBTG_MAX_CREDITS=<credits> BBTG_MAX_MINUTES=<minutes> \\
      uv run pytest tests/judgement/test_kiro_runtime.py -q -s

BBTG_MODEL names another model than auto, BBTG_SANDBOX_IMAGE another image than the policy's. The credits of a session
are known only when it ends, so the run can pass BBTG_MAX_CREDITS.
"""
import json
import math
import os
import sys
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from evaluator.procgroup import Terminated
from harness.cli import stop_signals_raise
from tests.judgement import experiment, skill_contexts
from tests.judgement import observe as observe_module
from tests.judgement.compare_arms import _run, new_run_id, remove_containers
from tests.judgement.roles import read_rows
from tests.judgement.runner import (REPO_ROOT, WORK, _policy_file, model, not_ready, prepare, request_text,
                                    stale_view)

pytestmark = pytest.mark.judgement

# name -> (base, patch, request), as the tests that measure these contexts hand them to the runner
CONTEXTS = {**{name: spec[2:5] for name, spec in experiment.CONTEXTS.items()},
            **{name: spec[1:4] for name, spec in skill_contexts.CONTEXTS.items()}}
AFTER_THE_LIMIT_S = 300   # for the cleanup of a run that its time limit has ended; past it the run is stopped
KIROS_FOLDERS = ("bbtg-kiro-", "runtime-scratch")   # in the path of whatever the adapter makes for the engine
HOLD_PATHS = ("path", "command", "verify_command")   # the arguments of the tools that take a path


def approved() -> tuple[str, float, float]:
    """The context, the credits and the minutes that were approved. Fails when one is missing or is none."""
    problems, limits = [], []
    context = os.environ.get("BBTG_KIRO_CONTEXT", "")
    if context not in CONTEXTS:
        problems.append(f"BBTG_KIRO_CONTEXT must be one of {', '.join(sorted(CONTEXTS))}, got {context!r}")
    for name in ("BBTG_MAX_CREDITS", "BBTG_MAX_MINUTES"):
        given = os.environ.get(name, "")
        try:
            limits.append(float(given))
        except ValueError:
            limits.append(math.nan)
        if not 0 < limits[-1] < math.inf:   # false for nan too
            problems.append(f"{name} must be a finite number above 0, got {given!r}")
    if problems:
        pytest.fail("nothing was started: " + "; ".join(problems), pytrace=False)
    return context, *limits


def run_bbtg(context: str, credits: float, minutes: float) -> tuple[Path, dict]:
    """One `bbtg run` on a fresh copy, as a process of its own. Returns the folder of its state and its record."""
    base, patch, request = CONTEXTS[context]
    # a new folder each time: what an earlier run was paid for is kept
    folder = WORK / "kiro-runtime" / f"{context}-{datetime.now():%Y%m%d-%H%M%S}"
    workdir, log = folder / "repo", folder / "bbtg.log"
    before, head = prepare(workdir, base, patch)
    policy = _policy_file(folder, {"limits": {"max_cost": None, "max_credits": credits, "max_wall_minutes": minutes}})
    image = yaml.safe_load(policy.read_text(encoding="utf-8"))["execution"]["image"]
    problem = stale_view(workdir, lambda path, *args, timeout: observe_module.git(path, *args, image=image,
                                                                                 timeout=timeout))
    if problem:   # no docker or no image, perhaps: found out before anything is paid for
        raise not_ready(problem)
    command = [sys.executable, "-m", "harness.cli", "run", "--runtime", "kiro", "--model", model() or "auto",
               "--workdir", str(workdir), "--request", request_text(request), "--policy", str(policy),
               "--head", head, *(["--base", before] if before else [])]
    states = REPO_ROOT / ".run-state"
    earlier = {path.name for path in states.glob("*")}
    try:
        with stop_signals_raise():
            exit_code = _run(command, REPO_ROOT, log, minutes * 60 + AFTER_THE_LIMIT_S)
    except Terminated as stop:   # as runner.run_or_stop does: it ends the whole of pytest
        raise KeyboardInterrupt(f"the run was stopped ({stop}); see {folder}") from stop
    finally:
        run_id = new_run_id(earlier, {path.name for path in states.glob("*")})
        if run_id:   # bbtg removes them itself, unless it had to be killed
            print(f"containers left: {remove_containers(run_id)}")
    told = log.read_text(encoding="utf-8", errors="replace")[-3000:]
    record = states / str(run_id) / "runs" / f"{run_id}.json"
    assert record.is_file(), f"exit code {exit_code} and no record of one run in {states}:\n{told}"
    print(f"exit code {exit_code}; {folder}; {record.parent.parent}")
    return record.parent.parent, json.loads(record.read_text(encoding="utf-8"))


def summary(record: dict, rows: list[dict]) -> dict:
    commits = [row["result"] for row in rows if row["kind"] == "tool_call" and row["tool"] == "request_commit"
               and row["result"].get("committed")]
    ended = record.get("ended_at")
    return {"credits": record["usage"].get("credits"), "credits_incomplete": "credits_incomplete" in record["usage"],
            "sessions": sum(row["kind"] == "session" for row in rows), "stop_reason": record["stop_reason"],
            "minutes": round((datetime.fromisoformat(ended) - datetime.fromisoformat(record["started_at"])
                              ).total_seconds() / 60, 1) if ended else None,
            "committed": [{"commit": one.get("commit"), "files": one.get("files")} for one in commits],
            "error": record.get("error"), "cleanup_error": record.get("cleanup_error"),
            "cost_limit_after_end": record.get("cost_limit_after_end")}


def in_kiros_folders(rows: list[dict]) -> list[str]:
    """The paths and commands of the tool calls that name a folder of the engine: the agent took it for the target."""
    given = [str(row["args"].get(name) or "") for row in rows if row["kind"] == "tool_call" for name in HOLD_PATHS]
    return [text for text in given if any(folder in text for folder in KIROS_FOLDERS)]


def test_req296_a_real_model_carries_one_request_through():
    state, record = run_bbtg(*approved())
    rows = read_rows(state)
    print(json.dumps(summary(record, rows), ensure_ascii=False, indent=1))
    assert record["stop_reason"] == "completed", record["final_text"]
    assert [row for row in rows if row["kind"] == "session" and row["parent_agent_id"]], "no session was delegated"
    assert record["usage"]["credits"] > 0 and "credits_incomplete" not in record["usage"]
    assert in_kiros_folders(rows) == []
