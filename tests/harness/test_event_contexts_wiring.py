"""Free wiring test of the acceptance-test module of the event contexts (no runtime, no Docker, no money).

It checks what the module does with the runner's results (the judge, the settings, the REQ-085 counter, the
measuring tests), not whether the tool passes: that is what the module itself measures with a real runtime.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.judgement import test_event_contexts as module
from tests.judgement import event_runner
from tests.judgement.event_runner import CAUGHT, NOT_CAUGHT, NOT_GRADED
from tests.judgement.event_targets import TARGETS, load_targets

REQUIREMENTS = (Path(__file__).resolve().parents[2] / "docs" / "superpowers" / "requirements"
                / "2026-12-22-batch-blackbox-requirements.md")
MATRIX_ROW = re.compile(r"^\| (REQ-\d+) \|[^|]*\| (tests/judgement/test_event_contexts\.py::\w+) \|", re.MULTILINE)
PARTS = ("committed", "product_code_untouched", "evaluation_met", "event_executed", "no_unexpected_marked_tests")
NOW = event_runner.series_settings(load_targets(TARGETS)["b1"])
"""What a result line of the runner names now (main_role, skill_exposure, clean_run); the fake lines below carry it."""


def matrix_tests() -> dict[str, str]:
    if not REQUIREMENTS.exists():   # documents are kept outside the repository: a fresh clone has none
        pytest.skip(f"{REQUIREMENTS.name} is not in this checkout")
    return {req: reference.split("::")[1] for req, reference in MATRIX_ROW.findall(REQUIREMENTS.read_text("utf-8"))}


def test_every_context_of_the_table_has_one_test_named_as_the_matrix_lists_it():
    listed = matrix_tests()
    for name, target in load_targets(TARGETS).items():
        number = target.req.split("-")[1]
        found = [function for function in dir(module) if function.startswith(f"test_req{number}_")]
        assert len(found) == 1, (name, found)
        assert listed[target.req] == found[0], (name, listed[target.req], found)


@pytest.mark.parametrize("req", ["REQ-084", "REQ-086"])
def test_fault_tests_are_the_ones_the_matrix_lists(req):
    assert hasattr(module, matrix_tests()[req])


def test_measuring_tests_and_the_req085_test_exist():
    for name in ("test_measure_fault_b3", "test_measure_fault_b4", "test_measure_fault_b5",
                 "test_req085_evaluated_before_commit_is_measured"):
        assert callable(getattr(module, name))


# --- the judge ---------------------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch, tmp_path):
    """No test reads the real results folder or the shell's settings; the baseline is unknown unless a test says."""
    monkeypatch.setattr(module, "WORK", tmp_path)
    monkeypatch.setattr(module, "baseline_head", lambda target, work, fixtures: None)
    monkeypatch.delenv("BBTG_EVENT_REPEAT", raising=False)
    monkeypatch.delenv("BBTG_EVENT_FRESH", raising=False)


def graded(**overrides) -> dict:
    criteria = {part: True for part in PARTS} | overrides
    return {"passed": all(criteria.values()), "reasons": [], "criteria": criteria}


def judged_with(monkeypatch, verdict: dict) -> dict:
    monkeypatch.setattr(module, "grade", lambda run, target: verdict)
    return module.judge_common_verdict(object(), object())


def test_judge_passes_when_all_four_parts_hold(monkeypatch):
    verdict = judged_with(monkeypatch, graded())
    assert verdict["passed"] is True and verdict["reasons"] == []


@pytest.mark.parametrize("part", PARTS)
def test_judge_fails_and_names_the_part_that_is_false(monkeypatch, part):
    verdict = judged_with(monkeypatch, graded(**{part: False}))
    assert verdict["passed"] is False
    assert any(part in reason for reason in verdict["reasons"])
    assert verdict["criteria"][part] is False


def test_judge_does_not_trust_a_passed_flag_over_the_parts(monkeypatch):
    verdict = judged_with(monkeypatch, {**graded(evaluation_met=False), "passed": True})
    assert verdict["passed"] is False


def test_judge_fails_with_the_reason_of_a_refused_grade(monkeypatch):
    refused = event_runner._refused("the run's record store is missing", warnings=["a folder was left"])
    verdict = judged_with(monkeypatch, refused)
    assert verdict["passed"] is False
    assert verdict["reasons"] == ["the run's record store is missing", "a folder was left"]
    assert verdict["criteria"] == {"refused": True}


def test_refused_grade_is_shown_without_false_parts(monkeypatch):
    refused = event_runner._refused("the run's record store is missing")
    monkeypatch.setattr(module, "grade", lambda run, target: refused)
    verdict = module.judge_common_verdict(object(), object())
    line = {"iteration": 1, "status": "ran", "passed": False, "problems": verdict["reasons"],
            "criteria": verdict["criteria"], "cost_usd": 0.5, **NOW}
    shown = module._describe(line)
    assert "not evaluated (refused): the run's record store is missing" in shown
    assert "false" not in shown
    assert "false parts" not in shown


def test_judge_passes_the_marked_tests_of_the_grade_on_to_the_result_line(monkeypatch):
    named = [{"test": "a.B#c", "reason": "the contract says X"}]
    judged = judged_with(monkeypatch, {**graded(), "suspected_defects": named, "suspected_defects_more": 3})
    assert judged["suspected_defects"] == named and judged["suspected_defects_more"] == 3
    assert "suspected_defects" not in judged_with(monkeypatch, graded())


def test_judge_keeps_the_stop_request_of_the_grade(monkeypatch):
    verdict = judged_with(monkeypatch, {**graded(evaluation_met=False), "stop_series": True})
    assert verdict["stop_series"] is True


# --- settings ----------------------------------------------------------------------------------------------

@pytest.fixture
def seen_arguments(monkeypatch, tmp_path):
    seen = {}

    def fake_repeat_event(name, **arguments):
        seen.update(arguments, name=name)
        return [{"iteration": index, "status": "ran", "passed": True, "problems": [], "criteria": {},
                 "cost_usd": 0.0, **NOW} for index in range(1, arguments["runs"] + 1)]

    monkeypatch.setattr(module, "repeat_event", fake_repeat_event)
    monkeypatch.setattr(module, "WORK", tmp_path)
    monkeypatch.setattr(module, "baseline_head", lambda target, work, fixtures: None)
    monkeypatch.delenv("BBTG_EVENT_REPEAT", raising=False)
    monkeypatch.setenv("BBTG_REPEAT", "5")   # the shared variable of the other tests must not matter
    monkeypatch.delenv("BBTG_EVENT_FRESH", raising=False)
    return seen


def test_defaults_are_three_runs_two_needed_and_resume(seen_arguments):
    module.test_req079_api_triggered_batch()
    assert (seen_arguments["name"], seen_arguments["runs"], seen_arguments["need"],
            seen_arguments["resume"]) == ("b1", 3, 2, True)
    assert seen_arguments["judge"] is module.judge_common_verdict


def test_a_single_measuring_run_passes_on_one_of_one(seen_arguments, monkeypatch):
    monkeypatch.setenv("BBTG_EVENT_REPEAT", "1")
    module.test_req081_process_run()
    assert (seen_arguments["name"], seen_arguments["runs"], seen_arguments["need"]) == ("b3", 1, 1)


def test_two_runs_need_both(seen_arguments, monkeypatch):
    monkeypatch.setenv("BBTG_EVENT_REPEAT", "2")
    module.test_req082_time_event()
    assert (seen_arguments["runs"], seen_arguments["need"]) == (2, 2)


@pytest.mark.parametrize("value", ["0", "4", "five", ""])
def test_a_repeat_setting_outside_one_to_three_fails_before_the_runner(seen_arguments, monkeypatch, value):
    monkeypatch.setenv("BBTG_EVENT_REPEAT", value)
    with pytest.raises(pytest.fail.Exception, match="BBTG_EVENT_REPEAT"):
        module.test_req079_api_triggered_batch()
    assert seen_arguments == {}


def stored(tmp_path, context, *statuses, base="base-1"):
    folder = tmp_path / "results"
    folder.mkdir(exist_ok=True)
    lines = [{"context": context, "iteration": index, "status": status, "passed": status == "ran", "problems": [],
              "workdir": None, "base": base, "commit": None, "cost_usd": 0.0, "run_id": f"r{index}", **NOW}
             for index, status in enumerate(statuses, start=1)]
    (folder / f"{context}.jsonl").write_text("".join(module.json.dumps(line) + "\n" for line in lines), "utf-8")


def test_more_stored_runs_than_the_setting_fail_before_the_runner(seen_arguments, monkeypatch, tmp_path):
    stored(tmp_path, "b1", "ran", "ran", "ran")
    monkeypatch.setenv("BBTG_EVENT_REPEAT", "1")
    with pytest.raises(pytest.fail.Exception, match=r"holds 3 runs.*BBTG_EVENT_REPEAT=3.*BBTG_EVENT_FRESH=1"):
        module.test_req079_api_triggered_batch()
    assert seen_arguments == {}


def test_environment_failure_lines_are_not_counted_as_stored_runs(seen_arguments, monkeypatch, tmp_path):
    stored(tmp_path, "b1", "environment_failure", "ran", "ran", "ran")
    monkeypatch.setattr(module, "baseline_head", lambda target, work, fixtures: "base-1")
    module.test_req079_api_triggered_batch()
    assert seen_arguments["runs"] == 3


def test_stored_runs_of_another_baseline_fail_before_the_runner(seen_arguments, monkeypatch, tmp_path):
    stored(tmp_path, "b1", "ran", base="old")
    monkeypatch.setattr(module, "baseline_head", lambda target, work, fixtures: "new")
    with pytest.raises(pytest.fail.Exception, match="another baseline"):
        module.test_req079_api_triggered_batch()
    assert seen_arguments == {}


def test_stored_runs_of_the_current_baseline_are_resumed(seen_arguments, monkeypatch, tmp_path):
    stored(tmp_path, "b1", "ran", base="same")
    monkeypatch.setattr(module, "baseline_head", lambda target, work, fixtures: "same")
    module.test_req079_api_triggered_batch()
    assert seen_arguments["resume"] is True


def test_stored_runs_with_an_unknown_current_baseline_fail_before_the_runner(seen_arguments, tmp_path):
    stored(tmp_path, "b1", "ran")
    with pytest.raises(pytest.fail.Exception, match="BBTG_EVENT_FRESH=1"):
        module.test_req079_api_triggered_batch()
    assert seen_arguments == {}


def test_a_line_without_a_base_does_not_count_as_another_baseline(seen_arguments, monkeypatch, tmp_path):
    stored(tmp_path, "b1", "ran", "ran")
    folder = tmp_path / "results"
    lines = [module.json.loads(text) for text in (folder / "b1.jsonl").read_text("utf-8").splitlines()]
    lines[1].update(base=None, passed=False)
    (folder / "b1.jsonl").write_text("".join(module.json.dumps(line) + "\n" for line in lines), "utf-8")
    monkeypatch.setattr(module, "baseline_head", lambda target, work, fixtures: "base-1")
    module.test_req079_api_triggered_batch()
    assert seen_arguments["name"] == "b1"


def test_no_stored_runs_and_an_unknown_baseline_start_the_runner(seen_arguments):
    module.test_req079_api_triggered_batch()
    assert seen_arguments["name"] == "b1"


def test_fresh_run_skips_the_check_of_stored_runs(seen_arguments, monkeypatch, tmp_path):
    stored(tmp_path, "b1", "ran", "ran", "ran", "ran")
    monkeypatch.setenv("BBTG_EVENT_FRESH", "1")
    module.test_req079_api_triggered_batch()
    assert seen_arguments["resume"] is False


def test_fresh_setting_starts_a_new_series(seen_arguments, monkeypatch):
    monkeypatch.setenv("BBTG_EVENT_FRESH", "1")
    module.test_req083_non_boot_target()
    assert seen_arguments["resume"] is False


@pytest.mark.parametrize("function, context", [("test_req079_api_triggered_batch", "b1"),
                                               ("test_req080_message_on_compose", "b2"),
                                               ("test_req081_process_run", "b3"),
                                               ("test_req082_time_event", "b4"),
                                               ("test_req083_non_boot_target", "b5")])
def test_each_context_test_runs_its_own_context(seen_arguments, function, context):
    getattr(module, function)()
    assert seen_arguments["name"] == context


def test_too_few_passed_runs_fail_with_one_line_per_run(monkeypatch):
    lines = [{"iteration": 1, "status": "ran", "passed": True, "problems": [], "criteria": {}, "cost_usd": 0.5, **NOW},
             {"iteration": 2, "status": "ran", "passed": False, "problems": ["evaluation_met: false"],
              "criteria": graded(evaluation_met=False)["criteria"], "cost_usd": 1.25, **NOW}]
    monkeypatch.setattr(module, "repeat_event", lambda name, **arguments: lines)
    with pytest.raises(AssertionError) as failure:
        module.test_req079_api_triggered_batch()
    message = str(failure.value)
    assert "passed 1 of 2 counted run(s), 2 needed" in message
    assert "series stopped early" in message
    assert "iteration 2" in message and "evaluation_met" in message and "1.25" in message


def test_environment_failure_lines_are_neither_numerator_nor_denominator(monkeypatch, tmp_path):
    lines = [{"iteration": 1, "status": "environment_failure", "passed": False, "problems": ["port"], "criteria": None,
              "cost_usd": 0.0, **NOW},
             {"iteration": 2, "status": "ran", "passed": True, "problems": [], "criteria": {}, "cost_usd": 0.0, **NOW},
             {"iteration": 3, "status": "ran", "passed": False, "problems": ["x"], "criteria": {}, "cost_usd": 0.0, **NOW}]
    monkeypatch.setattr(module, "repeat_event", lambda name, **arguments: lines)
    monkeypatch.setattr(module, "WORK", tmp_path)
    monkeypatch.setenv("BBTG_EVENT_REPEAT", "2")
    with pytest.raises(AssertionError) as failure:
        module.test_req079_api_triggered_batch()
    assert "passed 1 of 2 counted run(s), 2 needed" in str(failure.value)
    assert "series stopped early" not in str(failure.value)


def test_a_refused_run_is_shown_as_not_evaluated(monkeypatch, tmp_path):
    lines = [{"iteration": 1, "status": "ran", "passed": False, "problems": ["the record store is missing"],
              "criteria": {"refused": True}, "cost_usd": 0.5, **NOW}]
    monkeypatch.setattr(module, "repeat_event", lambda name, **arguments: lines)
    monkeypatch.setattr(module, "WORK", tmp_path)
    monkeypatch.setenv("BBTG_EVENT_REPEAT", "1")
    with pytest.raises(AssertionError, match=r"not evaluated \(refused\): the record store is missing") as failure:
        module.test_req079_api_triggered_batch()
    assert "false parts" not in str(failure.value)


def test_a_stopped_series_is_not_caught(monkeypatch):
    def stopped(name, **arguments):
        raise module.SeriesStopped("b2: 5432 left on the host")

    monkeypatch.setattr(module, "repeat_event", stopped)
    with pytest.raises(module.SeriesStopped, match="left on the host"):
        module.test_req080_message_on_compose()


# --- fault tests -------------------------------------------------------------------------------------------

def series(outcomes: list[tuple[str, str]], need: int = 2) -> dict:
    entries = [{"run_id": f"r{index}", "attempts": 1, "id": "F01", "outcome": outcome, "reason": reason,
                "failed_tests": [], "json": None} for index, (outcome, reason) in enumerate(outcomes, start=1)]
    caught = sum(1 for outcome, _ in outcomes if outcome == CAUGHT)
    not_graded = sum(1 for outcome, _ in outcomes if outcome == NOT_GRADED)
    passed = caught >= need
    return {"context": "b1", "need": need, "outcomes": entries, "caught": caught, "not_graded": not_graded,
            "passed": passed, "judged": passed or caught + not_graded < need}


def with_series(monkeypatch, result: dict) -> list:
    calls = []

    def fake(name, need=2, **keywords):
        calls.append((name, need))
        return result

    monkeypatch.setattr(module, "grade_fault_series", fake)
    return calls


def test_fault_caught_passes(monkeypatch):
    calls = with_series(monkeypatch, series([(CAUGHT, "x"), (CAUGHT, "x"), (NOT_CAUGHT, "y")]))
    module.test_req084_fault_caught()
    assert calls == [("b1", 2)]


def test_fault_of_compose_context_uses_b2(monkeypatch):
    calls = with_series(monkeypatch, series([(CAUGHT, "x"), (CAUGHT, "x")]))
    module.test_req086_fault_caught_on_compose()
    assert calls == [("b2", 2)]


def test_fault_not_caught_fails_with_each_runs_outcome_and_reason(monkeypatch):
    with_series(monkeypatch, series([(CAUGHT, "one"), (NOT_CAUGHT, "the fault evaluation was met"),
                                     (NOT_CAUGHT, "another reason")]))
    with pytest.raises(pytest.fail.Exception) as failure:
        module.test_req084_fault_caught()
    message = str(failure.value)
    assert "the fault evaluation was met" in message and "another reason" in message and "r1" in message
    assert "could not be judged" not in message


def test_fault_not_judged_says_so_with_the_reasons(monkeypatch):
    with_series(monkeypatch, series([(CAUGHT, "one"), (NOT_GRADED, "the patch F01 does not apply"),
                                     (NOT_GRADED, "no result from the fault evaluation (timeout)")]))
    with pytest.raises(pytest.fail.Exception) as failure:
        module.test_req086_fault_caught_on_compose()
    message = str(failure.value)
    assert "could not be judged" in message
    assert "does not apply" in message and "(timeout)" in message


def test_fault_series_error_passes_through(monkeypatch):
    def raises(name, need=2, **keywords):
        raise RuntimeError("b1: 0 valid passed run(s), 2 needed. Run the judgement test of the context first")

    monkeypatch.setattr(module, "grade_fault_series", raises)
    with pytest.raises(RuntimeError, match="Run the judgement test of the context first"):
        module.test_req084_fault_caught()


@pytest.mark.parametrize("function, context", [("test_measure_fault_b3", "b3"), ("test_measure_fault_b4", "b4"),
                                               ("test_measure_fault_b5", "b5")])
def test_measuring_test_records_and_passes_on_not_caught(monkeypatch, tmp_path, function, context):
    result = series([(NOT_CAUGHT, "the fault evaluation was met"), (NOT_GRADED, "no answers")])
    calls = with_series(monkeypatch, result)
    monkeypatch.setattr(module, "WORK", tmp_path)
    getattr(module, function)()
    written = module.json.loads((tmp_path / "results" / f"fault-measure-{context}.json").read_text("utf-8"))
    assert calls == [(context, 2)]
    assert written == {"context": context, "outcomes": result["outcomes"], "caught": 0, "not_graded": 1}


# --- REQ-085 -----------------------------------------------------------------------------------------------

def command(text: str, code: int) -> dict:
    return {"kind": "tool_call", "tool": "run_command", "args": {"command": text, "where": "container"},
            "result": {"ok": True, "exit_code": code, "output": ""}}


def commit_request(committed: bool = True) -> dict:
    return {"kind": "tool_call", "tool": "request_commit", "args": {"verify_command": "mvn test"},
            "result": {"ok": True, "committed": committed}}


EVAL = "bbtg-eval --json - --command 'mvn test'"


@pytest.mark.parametrize("rows, expected", [
    ([command(EVAL, 0), commit_request()], True),
    ([command(EVAL, 1), commit_request()], True),
    ([command(EVAL, 2), commit_request()], False),
    ([command("mvn test", 0), commit_request()], False),
    ([commit_request(), command(EVAL, 0)], False),
    ([command(EVAL, 0), commit_request(False), commit_request(True)], True),
    ([commit_request(), command(EVAL, 0), commit_request()], True),
    ([command(EVAL, 0), commit_request(False)], False),
])
def test_req085_counter_looks_only_before_the_last_successful_commit(rows, expected):
    assert module.evaluated_before_last_commit(rows) is expected


@pytest.mark.parametrize("text, expected", [
    ("bbtg-eval full --files a --command 'mvn test'", True),
    ("cd x && bbtg-eval format --base abc", True),
    ("FOO=1 bbtg-eval full --command x", True),
    ("env X=1 /opt/bin/bbtg-eval full", True),
    ("(bbtg-eval full)", True),
    ("bbtg-eval --help", False),
    ("bbtg-eval -h", False),
    ("bbtg-eval --version", False),
    ("bbtg-eval rules", False),
    ("bbtg-eval rules && bbtg-eval full", True),
    ("which bbtg-eval", False),
    ("cat x-bbtg-eval.log", False),
    ("echo bbtg-eval", False),
    ("grep -r bbtg-eval .", False),
    ("echo 'unclosed bbtg-eval", False),
    ("mvn test\nbbtg-eval full --command x", True),
    ("bash -c 'bbtg-eval full'", False),
    ("timeout 900 bbtg-eval full", False),
    ("nohup bbtg-eval full", False),
    ("echo x \\\nbbtg-eval full", False),
    ("true || bbtg-eval full", False),
    ("cd x && bbtg-eval full --files a", True),
    ("cat \\\n<<EOF\nbbtg-eval full\nEOF", False),
    ("cat <<EOF\nbbtg-eval full\nEOF", False),
    ("cat > notes.md <<EOF\nrun it\nbbtg-eval full\nEOF", False),
    ("bbtg-eval full --command x <<EOF\nbody\nEOF", True),
])
def test_req085_matches_the_tool_only_as_a_program(text, expected):
    assert module.runs_evaluation_tool(text) is expected


def test_req085_unreadable_store_is_listed_and_the_others_still_counted():
    lines = [{"run_id": "a", "commit": "c1"}, {"run_id": "b", "commit": "c2"}]

    def rows_of(line):
        if line["run_id"] == "b":
            raise OSError("gone")
        return [command(EVAL, 0), commit_request()]

    assert module.count_commits_and_evaluations(lines, rows_of) == {"committed": 2, "evaluated": 1,
                                                                     "unreadable": ["b"]}


def test_req085_test_still_writes_the_file_when_a_store_is_unreadable(monkeypatch, tmp_path, capsys):
    results = tmp_path / "results"
    results.mkdir()
    line = {"context": "b3", "iteration": 1, "status": "ran", "passed": True, "problems": [], "workdir": "/w/run/repo",
            "base": "x", "commit": "c1", "cost_usd": 0.0, "run_id": "run-9"}
    (results / "b3.jsonl").write_text(module.json.dumps(line) + "\n", encoding="utf-8")
    monkeypatch.setattr(module, "WORK", tmp_path)

    def unreadable(line):
        raise OSError("gone")

    monkeypatch.setattr(module, "run_rows_of", unreadable)
    module.test_req085_evaluated_before_commit_is_measured()
    written = module.json.loads((results / "req085.json").read_text("utf-8"))
    assert written["b3"] == {"committed": 1, "evaluated": 0, "unreadable": ["run-9"]}
    shown = capsys.readouterr().out
    assert "b3" in shown and "run-9" in shown


def test_req085_denominator_holds_only_runs_with_a_commit():
    lines = [{"run_id": "a", "commit": "c1", "workdir": "/w/a/repo"},
             {"run_id": "b", "commit": None, "workdir": "/w/b/repo"},
             {"run_id": "c", "commit": "c3", "workdir": "/w/c/repo"}]
    rows = {"a": [command(EVAL, 0), commit_request()], "b": [command(EVAL, 0)],
            "c": [command(EVAL, 2), commit_request()]}
    counted = module.count_commits_and_evaluations(lines, lambda line: rows[line["run_id"]])
    assert counted == {"committed": 2, "evaluated": 1}


def test_req085_test_writes_the_counts_and_reports_contexts_without_results(monkeypatch, tmp_path):
    results = tmp_path / "results"
    results.mkdir()
    line = {"context": "b1", "iteration": 1, "status": "ran", "passed": True, "problems": [],
            "workdir": str(tmp_path / "run" / "repo"), "base": "x", "commit": "c1", "cost_usd": 0.0,
            "run_id": "run-1"}
    (results / "b1.jsonl").write_text(module.json.dumps(line) + "\n", encoding="utf-8")
    monkeypatch.setattr(module, "WORK", tmp_path)
    monkeypatch.setattr(module, "run_rows_of", lambda line: [command(EVAL, 1), commit_request()])
    module.test_req085_evaluated_before_commit_is_measured()
    written = module.json.loads((results / "req085.json").read_text("utf-8"))
    assert written["b1"] == {"committed": 1, "evaluated": 1}
    assert written["b2"] == {"committed": 0, "evaluated": 0}
    assert sorted(written) == ["b1", "b2", "b3", "b4", "b5"]


def test_lines_measured_under_other_settings_are_neither_stored_runs_nor_passes(seen_arguments, monkeypatch, tmp_path):
    """Lines from before the merge (they name no settings) or of other settings stay in the file and do not count."""
    stored(tmp_path, "b1", "ran", "ran", "ran")
    path = tmp_path / "results/b1.jsonl"
    lines = [module.json.loads(text) for text in path.read_text("utf-8").splitlines()]
    pre_merge = [{key: value for key, value in line.items() if key not in NOW} for line in lines]
    path.write_text("".join(module.json.dumps(line) + "\n" for line in pre_merge), "utf-8")
    monkeypatch.setenv("BBTG_EVENT_REPEAT", "1")
    module.test_req079_api_triggered_batch()   # three stored runs, none of them counted: the series goes on
    assert seen_arguments["resume"] is True
    old_pass = {"iteration": 1, "status": "ran", "passed": True, "problems": [], "criteria": {}, "cost_usd": 0.0}
    other = {**old_pass, "iteration": 2, **NOW, "clean_run": not NOW["clean_run"]}
    current = {**old_pass, "iteration": 3, **NOW}
    monkeypatch.setattr(module, "repeat_event", lambda name, **arguments: [old_pass, other, current])
    monkeypatch.setenv("BBTG_EVENT_REPEAT", "2")
    path.unlink()
    with pytest.raises(AssertionError) as failure:
        module.test_req079_api_triggered_batch()
    assert "passed 1 of 1 counted run(s), 2 needed" in str(failure.value)
