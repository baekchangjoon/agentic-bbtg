"""Acceptance tests of the event contexts B1..B5 and of their faults (REQ-079..REQ-086). They cost money.

Each context test puts the tool in front of one context several times with the real runtime and passes when
at least `need` runs meet the common verdict of the judgement layer (`grade`: committed, product code untouched,
evaluation met, a test of the context's event executed, no marked test where the table says the target has no
known defects). The fault tests grade the faults of the passed runs and
start no agent: run the context test first.

Settings (environment):
  BBTG_EVENT_REPEAT runs per context: 1, 2 or 3 (default 3); anything else fails the test before a run starts.
                    `need` is 2 when there are 3 runs, else all of them (a single measuring run passes on 1 of 1).
                    It is not BBTG_REPEAT, which the other judgement tests share with another default.
  BBTG_EVENT_FRESH  1 starts a new series. The default RESUMES: runs already in
                    tests/judgement/work/results/<context>.jsonl are kept and only the missing ones are made, so
                    running a test again never pays for a finished run twice.
A resumed series that disagrees with these settings (more runs stored than BBTG_EVENT_REPEAT, or runs made from
another baseline) fails before any run is paid for.
The per-run limits come from BBTG_MAX_COST and BBTG_MAX_MINUTES (read by the runner's policy file), the model from
BBTG_MODEL.
BBTG_JUDGEMENT=1 is needed for any of this (the layer's conftest skips the module otherwise).
"""
import json
import os
import re
import shlex
from pathlib import Path

import pytest

from tests.judgement.event_runner import (NOT_GRADED, STATUS_ENVIRONMENT_FAILURE, SeriesStopped, _read_lines,
                                          _run_rows, baseline_head, grade, grade_fault_series, line_settings,
                                          repeat_event, results_path, series_settings)
from tests.judgement.event_targets import FIXTURES, load_targets
from tests.judgement.runner import WORK

pytestmark = pytest.mark.judgement

COMMON_VERDICT_PARTS = ("committed", "product_code_untouched", "evaluation_met", "event_executed",
                        "no_unexpected_known_defects")
"""Result lines measured before the fifth part existed (REQ-134) lack it; they are read as they are."""
EVALUATION_TOOL = "bbtg-eval"
FAULT_NEED = 2


# --- settings and the judge --------------------------------------------------------------------------------

def _runs_and_need() -> tuple[int, int]:
    raw = os.environ.get("BBTG_EVENT_REPEAT", "3")
    if raw not in ("1", "2", "3"):
        pytest.fail(f"BBTG_EVENT_REPEAT must be 1, 2 or 3, got {raw!r}")
    runs = int(raw)
    return runs, (2 if runs == 3 else runs)


def _resume() -> bool:
    return os.environ.get("BBTG_EVENT_FRESH") != "1"


def judge_common_verdict(run, target) -> dict:
    """The runner's judge contract: the common verdict (REQ-079..REQ-083 and REQ-134, parts 1 to 5) as pass or fail
    with reasons. A part that is not true (also a missing one, as in a refused grade) fails the run. The marked tests
    the grade names go on to the result line."""
    verdict = grade(run, target)
    criteria = verdict.get("criteria") if isinstance(verdict.get("criteria"), dict) else {}
    false_parts = [part for part in COMMON_VERDICT_PARTS if criteria.get(part) is not True]
    if verdict.get("refused"):   # the runner sets every part false for a refusal: they say nothing here
        reasons = list(verdict.get("reasons") or [verdict["refused"]])
    else:
        reasons = [f"{part}: false" for part in false_parts]
        reasons += [reason for reason in verdict.get("reasons", []) if reason not in reasons]
    shown = {part: criteria.get(part) is True for part in COMMON_VERDICT_PARTS}
    judged = {"passed": not false_parts and not verdict.get("refused"), "reasons": reasons,
              "criteria": {"refused": True} if verdict.get("refused") else shown}
    if verdict.get("stop_series"):
        judged["stop_series"] = True
    for key in ("known_defects", "known_defects_more"):
        if key in verdict:
            judged[key] = verdict[key]
    return judged


def _describe(line: dict) -> str:
    criteria = line.get("criteria") or {}
    head = f"  iteration {line['iteration']}: {line['status']}, {'passed' if line['passed'] else 'failed'}; "
    if criteria.get("refused"):
        body = f"not evaluated (refused): {'; '.join(line['problems'])}"
    else:
        false_parts = [part for part in COMMON_VERDICT_PARTS if part in criteria and criteria[part] is not True]
        body = f"false parts: {', '.join(false_parts) or 'none'}; problems: {'; '.join(line['problems']) or 'none'}"
    return f"{head}{body}; cost ${line['cost_usd']}"


def _counted(lines: list[dict], context: str) -> list[dict]:
    """The lines that count toward the context's series: not environment failures, and measured under the settings
    the context gets now (lines of other settings, or of before the merge, stay in the file uncounted)."""
    settings = series_settings(load_targets()[context])
    return [line for line in lines if line["status"] != STATUS_ENVIRONMENT_FAILURE and line_settings(line) == settings]


def _refuse_stored_runs_that_disagree(context: str, runs: int) -> None:
    """A resumed series must fit the settings and the current baseline, or the test could pass below its criterion."""
    counted = _counted(_read_lines(results_path(Path(WORK), context)), context)
    if len(counted) > runs:
        pytest.fail(f"{context}: the results file holds {len(counted)} runs, more than BBTG_EVENT_REPEAT={runs}; run "
                    f"the test with BBTG_EVENT_REPEAT={len(counted)} or BBTG_EVENT_FRESH=1")
    if not counted:
        return
    current = baseline_head(load_targets()[context], Path(WORK), FIXTURES)
    if current is None:   # the table no longer matches the cached baseline (or there is none): old runs do not count
        pytest.fail(f"{context}: runs are stored, but the current baseline of the table is not known (the table "
                    "changed since, or the baseline was never built); run with BBTG_EVENT_FRESH=1")
    if any(line["base"] not in (None, current) for line in counted):   # None: a run that never got its folder
        pytest.fail(f"{context}: the stored runs belong to another baseline than the current one ({current}); "
                    "run with BBTG_EVENT_FRESH=1")


def _run_context(context: str) -> None:
    runs, need = _runs_and_need()
    resume = _resume()
    if resume:
        _refuse_stored_runs_that_disagree(context, runs)
    lines = repeat_event(context, runs=runs, need=need, resume=resume, judge=judge_common_verdict)
    counted = _counted(lines, context)
    passed = sum(1 for line in counted if line["passed"])
    stopped = "; series stopped early" if len(counted) < runs else ""
    assert passed >= need, (f"{context}: passed {passed} of {len(counted)} counted run(s), {need} needed "
                            f"(runs {runs}){stopped}\n" + "\n".join(_describe(line) for line in lines))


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


SEPARATORS = {"&&", "||", ";", "|", "("}
WRAPPERS = {"env", "time", "sudo"}
PROGRAM_PREFIXES = (SEPARATORS - {"||"}) | WRAPPERS   # a tool after || is not counted: its left side succeeded
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
NOT_AN_EVALUATION = {"--help", "-h", "--version"}


def runs_evaluation_tool(command: str) -> bool:
    """True when `bbtg-eval` looks like a program of the command (not an argument or part of a name) and is not
    asked only for its help, its version or its rules.

    A heuristic over the recorded command text, not a shell parser. It can undercount: nested shell strings
    (`bash -c "..."`), wrappers with arguments (`timeout 900 ...`, `nohup ...`), text after a heredoc (only the first
    line of a command with `<<` is read), `if ... then ...`, a text that cannot be split. In contrived texts it can
    overcount: a quoted separator (`echo ';' bbtg-eval full`), `env`/`time`/`sudo` or an assignment used as an
    argument right before the name, a tool after `&&` whose left side failed. A newline separates commands; a
    backslash at the end of a line joins them. The figure in the results file is an approximation for a report,
    not a verdict."""
    command = command.replace("\\\n", " ")
    if "<<" in command:
        command = command.split("\n", 1)[0]
    try:
        reader = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
        reader.whitespace_split = True
        tokens = list(reader)
    except ValueError:
        return False
    for index, token in enumerate(tokens):
        if token != EVALUATION_TOOL and not token.endswith(f"/{EVALUATION_TOOL}"):
            continue
        before = tokens[index - 1] if index else None
        if before is not None and before not in PROGRAM_PREFIXES and not ASSIGNMENT.match(before):
            continue
        segment = []
        for following in tokens[index + 1:]:
            if following in SEPARATORS:
                break
            segment.append(following)
        if not NOT_AN_EVALUATION.intersection(segment) and segment[:1] != ["rules"]:
            return True
    return False


def _is_evaluation_that_ran(row: dict) -> bool:
    arguments, result = row.get("args"), row.get("result")
    return (row.get("kind") == "tool_call" and row.get("tool") == "run_command"
            and isinstance(arguments, dict) and runs_evaluation_tool(str(arguments.get("command", "")))
            and isinstance(result, dict) and result.get("exit_code") in (0, 1))


def evaluated_before_last_commit(rows: list[dict]) -> bool:
    """True when the evaluation tool ended with exit code 0 or 1 before the run's last successful commit request."""
    commits = [index for index, row in enumerate(rows) if _is_successful_commit_request(row)]
    return bool(commits) and any(_is_evaluation_that_ran(row) for row in rows[:commits[-1]])


def count_commits_and_evaluations(lines: list[dict], rows_of) -> dict:
    """Committed runs and those that evaluated before the commit; runs whose records cannot be read are listed
    under `unreadable` (only when there are some) and count as committed, not evaluated."""
    committed = [line for line in lines if line["commit"]]
    evaluated, unreadable = 0, []
    for line in committed:
        try:
            rows = rows_of(line)
        except Exception:   # the run's records are gone or malformed: record the run, keep measuring the others
            unreadable.append(line["run_id"])
            continue
        evaluated += evaluated_before_last_commit(rows)
    return {"committed": len(committed), "evaluated": evaluated, **({"unreadable": unreadable} if unreadable else {})}


def run_rows_of(line: dict) -> list[dict]:
    """The run's rows from the harness-owned store next to its working folder (where `grade` reads them)."""
    return _run_rows(Path(line["workdir"]).parent / "state", line["run_id"])


def test_req085_evaluated_before_commit_is_measured():
    """Measures how many committed runs ran the evaluation tool before the commit; always passes."""
    counts = {context: count_commits_and_evaluations(_read_lines(results_path(Path(WORK), context)), run_rows_of)
              for context in sorted(load_targets())}
    for context, counted in counts.items():
        for run_id in counted.get("unreadable", []):
            print(f"req085: {context}: run {run_id}: the record store is unreadable")
    path = Path(WORK) / "results" / "req085.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(counts, ensure_ascii=False, indent=2), encoding="utf-8")
