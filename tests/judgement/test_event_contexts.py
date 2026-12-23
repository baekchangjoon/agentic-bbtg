"""Acceptance tests of the event contexts B1..B5 and of their faults (REQ-079..REQ-086). They cost money.

Each context test puts the tool in front of one context several times with the real runtime and passes when
at least `need` runs meet the common verdict of the judgement layer (`grade`: committed, product code untouched,
evaluation met, a test of the context's event executed). The fault tests grade the faults of the passed runs and
start no agent: run the context test first.

Settings (environment):
  BBTG_REPEAT       runs per context, default 3. `need` is 2 when there are 3 or more runs, else all of them
                    (a single measuring run passes on 1 of 1).
  BBTG_EVENT_FRESH  1 starts a new series. The default RESUMES: runs already in
                    tests/judgement/work/results/<context>.jsonl are kept and only the missing ones are made, so
                    running a test again never pays for a finished run twice.
BBTG_JUDGEMENT=1 is needed for any of this (the layer's conftest skips the module otherwise).
"""
import json
import os
from pathlib import Path

import pytest

from tests.judgement.event_runner import (CAUGHT, NOT_GRADED, SeriesStopped, _read_lines, _run_rows, grade,
                                          grade_fault_series, repeat_event, results_path)
from tests.judgement.event_targets import load_targets
from tests.judgement.runner import WORK

pytestmark = pytest.mark.judgement

COMMON_VERDICT_PARTS = ("committed", "product_code_untouched", "evaluation_met", "event_executed")
EVALUATION_TOOL = "bbtg-eval"
FAULT_NEED = 2


# --- settings and the judge --------------------------------------------------------------------------------

def _runs_and_need() -> tuple[int, int]:
    runs = int(os.environ.get("BBTG_REPEAT", "3"))
    return runs, (2 if runs >= 3 else runs)


def _resume() -> bool:
    return os.environ.get("BBTG_EVENT_FRESH") != "1"


def judge_common_verdict(run, target) -> dict:
    """The runner's judge contract: the common verdict (REQ-079..REQ-083, parts 1 to 4) as pass or fail with reasons.
    A part that is not true (also a missing one, as in a refused grade) fails the run."""
    verdict = grade(run, target)
    criteria = verdict.get("criteria") if isinstance(verdict.get("criteria"), dict) else {}
    false_parts = [part for part in COMMON_VERDICT_PARTS if criteria.get(part) is not True]
    reasons = [f"{part}: false" for part in false_parts]
    if verdict.get("refused"):
        reasons = [verdict["refused"], *reasons]
    reasons += [reason for reason in verdict.get("reasons", []) if reason not in reasons]
    judged = {"passed": not false_parts and not verdict.get("refused"), "reasons": reasons,
              "criteria": {part: criteria.get(part) is True for part in COMMON_VERDICT_PARTS}}
    if verdict.get("stop_series"):
        judged["stop_series"] = True
    return judged


def _describe(line: dict) -> str:
    criteria = line.get("criteria") or {}
    false_parts = [part for part in COMMON_VERDICT_PARTS if part in criteria and criteria[part] is not True]
    return (f"  iteration {line['iteration']}: {line['status']}, {'passed' if line['passed'] else 'failed'}; "
            f"false parts: {', '.join(false_parts) or 'none'}; problems: {'; '.join(line['problems']) or 'none'}; "
            f"cost ${line['cost_usd']}")


def _run_context(context: str) -> None:
    runs, need = _runs_and_need()
    lines = repeat_event(context, runs=runs, need=need, resume=_resume(), judge=judge_common_verdict)
    passed = sum(1 for line in lines if line["passed"])
    assert passed >= need, (f"{context}: passed {passed} of {len(lines)} run(s), {need} needed (runs {runs})\n"
                            + "\n".join(_describe(line) for line in lines))


def test_req079_api_triggered_batch():
    _run_context("b1")


def test_req080_message_on_compose():
    _run_context("b2")


def test_req081_process_run():
    _run_context("b3")


def test_req082_time_event():
    _run_context("b4")


def test_req083_non_boot_target():
    _run_context("b5")


# --- faults ------------------------------------------------------------------------------------------------

def _assert_fault_caught(context: str) -> None:
    series = grade_fault_series(context, need=FAULT_NEED)
    if series["passed"]:
        return
    runs = "\n".join(f"  run {outcome['run_id']}: {outcome['outcome']}, {outcome['reason']}"
                     for outcome in series["outcomes"])
    if not series["judged"]:
        pytest.fail(f"{context}: could not be judged: caught {series['caught']}, not graded {series['not_graded']}, "
                    f"{FAULT_NEED} caught needed. Reasons of the runs not graded:\n"
                    + "\n".join(f"  {outcome['reason']}" for outcome in series["outcomes"]
                                if outcome["outcome"] == NOT_GRADED))
    pytest.fail(f"{context}: the fault was caught in {series['caught']} run(s), {FAULT_NEED} needed:\n{runs}")


def test_req084_fault_caught():
    _assert_fault_caught("b1")


def test_req086_fault_caught_on_compose():
    _assert_fault_caught("b2")


def _measure_fault(context: str) -> None:
    series = grade_fault_series(context, need=FAULT_NEED)
    path = Path(WORK) / "results" / f"fault-measure-{context}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"context": context, "outcomes": series["outcomes"], "caught": series["caught"],
                                "not_graded": series["not_graded"]}, ensure_ascii=False, indent=2), encoding="utf-8")


def test_measure_fault_b3():
    """Measures the fault of B3 and only records it (not a requirement)."""
    _measure_fault("b3")


def test_measure_fault_b4():
    """Measures the fault of B4 and only records it (not a requirement)."""
    _measure_fault("b4")


def test_measure_fault_b5():
    """Measures the fault of B5 and only records it (not a requirement)."""
    _measure_fault("b5")


# --- REQ-085: evaluated before the commit (measured, not judged) -------------------------------------------

def _is_successful_commit_request(row: dict) -> bool:
    return (row.get("kind") == "tool_call" and row.get("tool") == "request_commit"
            and isinstance(row.get("result"), dict) and row["result"].get("committed") is True)


def _is_evaluation_that_ran(row: dict) -> bool:
    arguments, result = row.get("args"), row.get("result")
    return (row.get("kind") == "tool_call" and row.get("tool") == "run_command"
            and isinstance(arguments, dict) and EVALUATION_TOOL in str(arguments.get("command", ""))
            and isinstance(result, dict) and result.get("exit_code") in (0, 1))


def evaluated_before_last_commit(rows: list[dict]) -> bool:
    """True when the evaluation tool ended with exit code 0 or 1 before the run's last successful commit request."""
    commits = [index for index, row in enumerate(rows) if _is_successful_commit_request(row)]
    return bool(commits) and any(_is_evaluation_that_ran(row) for row in rows[:commits[-1]])


def count_commits_and_evaluations(lines: list[dict], rows_of) -> dict:
    committed = [line for line in lines if line["commit"]]
    return {"committed": len(committed),
            "evaluated": sum(1 for line in committed if evaluated_before_last_commit(rows_of(line)))}


def run_rows_of(line: dict) -> list[dict]:
    """The run's rows from the harness-owned store next to its working folder (where `grade` reads them)."""
    return _run_rows(Path(line["workdir"]).parent / "state", line["run_id"])


def test_req085_evaluated_before_commit_is_measured():
    """Measures how many committed runs ran the evaluation tool before the commit; always passes."""
    counts = {context: count_commits_and_evaluations(_read_lines(results_path(Path(WORK), context)), run_rows_of)
              for context in sorted(load_targets())}
    path = Path(WORK) / "results" / "req085.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(counts, ensure_ascii=False, indent=2), encoding="utf-8")
