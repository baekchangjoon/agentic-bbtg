"""The tools that read judgement runs back and compare what they committed. No model, no container."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.judgement import compare_tests, read_runs


def _call(agent, tool, args, result):
    return {"kind": "tool_call", "agent_id": agent, "tool": tool, "args": args, "result": result}


def _run_folder(root: Path, number: str, argument: str) -> Path:
    """A finished run as the runner leaves it, with `delegate` naming its skill by the given argument."""
    folder = root / number
    (folder / "state/decisions").mkdir(parents=True)
    (folder / "state/runs").mkdir(parents=True)
    (folder / "repo/.bbtg").mkdir(parents=True)
    rows = [
        {"kind": "session", "agent_id": "main", "role_hint": "main"},
        {"kind": "session", "agent_id": "w1", "role_hint": None},
        {"kind": "session", "agent_id": "j1", "role_hint": "judge-tests"},
        _call("main", "delegate", {"task": "테스트를 만든다"}, {"ok": True}),
        _call("w1", "delegate", {argument: "analyze-target", "mode": "inline"}, {"ok": True}),
        _call("w1", "delegate", {argument: "no-such", "mode": "inline"}, {"ok": False, "error": "no such skill"}),
        _call("main", "delegate", {argument: "judge-tests", "mode": "session"}, {"ok": True}),
        _call("j1", "run_command", {"command": "x"},
              {"ok": True, "output": "judge-tests: 3 guards, 1 does-not-guard, 0 untestable, 0 cannot-judge"}),
        _call("main", "request_action", {"kind": "report_defect"}, {"ok": True}),
        _call("main", "request_commit", {"verify_command": "bash run.sh"}, {"ok": True, "committed": True}),
        {"kind": "session_end", "agent_id": "w1", "usage": {"input_tokens": 100, "output_tokens": 10}},
        {"kind": "session_end", "agent_id": "main", "usage": {"input_tokens": 50, "output_tokens": 5}},
    ]
    (folder / "state/decisions/run.jsonl").write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows))
    (folder / "state/runs/run.json").write_text(json.dumps(
        {"started_at": "2026-12-24T00:00:00+00:00", "ended_at": "2026-12-24T00:06:00+00:00"}))
    (folder / "observation.json").write_text(json.dumps({
        "committed": True, "cost_usd": 1.5, "sessions": 3,
        "test_lines_added": ["@Test", "void a() {", '.body("id", equalTo(1));', "@ParameterizedTest",
                             "verify(postRequestedFor(urlEqualTo(\"/x\")));", "jdbc.queryForObject(\"select 1\")"]}))
    (folder / "repo/.bbtg/manifest.json").write_text(json.dumps({"known_defects": [{"class": "A"}]}))
    return folder


@pytest.mark.parametrize("argument, old_uses", [("skill", 0), ("module", 3)])
def test_a_run_is_read_back_whichever_name_the_skill_argument_had(tmp_path, argument, old_uses):
    one = read_runs.measure(_run_folder(tmp_path / "set", "01", argument))
    assert one["loads"] == [("analyze-target", "inline", "work"), ("judge-tests", "session", "main")]
    assert (one["cost_usd"], one["minutes"], one["sessions"]) == (1.5, 6.0, 3)
    assert (one["input_tokens"], one["output_tokens"], one["tool_calls"]) == (150, 15, 7)
    assert (one["tests"], one["test_lines"], one["body_checks"], one["stub_verified"], one["db_checked"]) == (2, 6, 1, 1, 1)
    assert one["first_verdict"] == {"guards": 3, "does_not_guard": 1, "untestable": 0, "cannot_judge": 0}
    assert (one["known_defects"], one["defect_requests"], one["main_writes"]) == (1, 1, 0)
    assert (one["work_sessions"], one["judge_sessions"], one["refused_calls"]) == (1, 1, 1)
    assert one["old_argument_used"] == old_uses


def test_a_folder_without_a_finished_run_is_left_out(tmp_path):
    root = tmp_path / "set"
    _run_folder(root, "01", "skill")
    (root / "02/state").mkdir(parents=True)
    assert read_runs.measure(root / "02") is None
    assert read_runs.summarize(root)["runs"] == 1


def test_a_set_is_summed_up_with_what_the_judging_rule_said(tmp_path):
    root = tmp_path / "work" / "set"
    _run_folder(root, "01", "skill")
    _run_folder(root, "02", "skill")
    (root.parent / "results").mkdir()
    (root.parent / "results/set.jsonl").write_text(
        json.dumps({"iteration": 1, "passed": True, "problems": []}) + "\n"
        + json.dumps({"iteration": 2, "passed": False, "problems": ["커밋이 없다"]}) + "\n")
    summed = read_runs.summarize(root)
    assert (summed["runs"], summed["judged_runs"], summed["passed"]) == (2, 2, 1)
    assert summed["problems"] == [["커밋이 없다"]]
    assert summed["runs_that_loaded"] == {"analyze-target": 2, "judge-tests": 2}
    assert summed["loads_by_how"] == {"inline by work": 2, "session by main": 2}
    assert summed["mean"]["cost_usd"] == 1.5 and summed["mean"]["tests"] == 2


def test_the_known_defects_list_is_not_read_through_a_link(tmp_path):
    folder = _run_folder(tmp_path / "set", "01", "skill")
    (tmp_path / "outside.json").write_text(json.dumps({"known_defects": [1, 2, 3]}))
    (folder / "repo/.bbtg/manifest.json").unlink()
    (folder / "repo/.bbtg/manifest.json").symlink_to(tmp_path / "outside.json")
    assert read_runs.measure(folder)["known_defects"] == 0


def test_a_run_made_before_the_merge_is_read_under_the_earlier_name_of_the_list(tmp_path):
    folder = _run_folder(tmp_path / "set", "01", "skill")
    (folder / "repo/.bbtg/manifest.json").write_text(json.dumps({"set_apart_for_defects": [{"test": "A.b"}, {"test": "C.d"}]}))
    one = read_runs.measure(folder)
    assert one["known_defects"] == 2 and "set_apart" not in one


def test_sets_are_named_on_the_command_line(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name / "01").mkdir(parents=True)
    assert read_runs.named_folders([f"before={tmp_path}/a", f"after-2={tmp_path}/b"]) == {
        "before": tmp_path / "a", "after-2": tmp_path / "b"}


@pytest.mark.parametrize("arguments, told", [
    (["{root}/a"], "name=folder"),                       # no name
    (["../x={root}/a"], "name=folder"),                  # the name would leave the results folder
    (["a b={root}/a"], "name=folder"),
    (["one={root}/a", "one={root}/a"], "given twice"),
    (["one={root}/empty"], "no runs"),
    (["one={root}/missing"], "no runs"),
])
def test_a_set_that_cannot_be_used_is_refused_by_name(tmp_path, arguments, told):
    (tmp_path / "a/01").mkdir(parents=True)
    (tmp_path / "empty").mkdir()
    with pytest.raises(SystemExit, match=told):
        read_runs.named_folders([argument.format(root=tmp_path) for argument in arguments])


def test_runs_without_a_commit_are_left_out_and_named(tmp_path):
    root = tmp_path / "set"
    _run_folder(root, "01", "skill")
    folder = _run_folder(root, "02", "skill")
    (folder / "state/decisions/run.jsonl").write_text(json.dumps(_call("main", "delegate", {"task": "x"}, {"ok": True})))
    runs, without = compare_tests.committed_runs({"one": root})
    assert runs == [("one", "01", root / "01")] and without == ["one/02"]


@pytest.mark.parametrize("arguments", [
    [], ["--report", "one=x"], ["one=x", "--workers", "0"], ["one=x", "--workers"], ["one=x", "--workers", "many"]])
def test_command_line_mistakes_end_with_a_message(arguments, capsys):
    with pytest.raises(SystemExit) as ended:
        compare_tests.parse(arguments)
    assert ended.value.code == 2 and "error:" in capsys.readouterr().err


def test_command_line_is_read():
    assert compare_tests.parse(["--report"]).report is True
    args = compare_tests.parse(["one=x", "two=y", "--workers", "2"])
    assert (args.sets, args.workers, args.report) == (["one=x", "two=y"], 2, False)


def test_the_verify_command_is_the_one_of_the_commit_that_went_through(tmp_path):
    folder = _run_folder(tmp_path / "set", "01", "skill")
    assert compare_tests.verify_command(folder) == "bash run.sh"
    (folder / "state/decisions/run.jsonl").write_text(json.dumps(
        _call("main", "request_commit", {"verify_command": "x"}, {"ok": False, "committed": False})))
    with pytest.raises(ValueError, match="no commit"):
        compare_tests.verify_command(folder)


REPORT = """<report name="x"><package name="com/tainted/authuser">
<class name="com/tainted/authuser/A" sourcefilename="A.java"><method name="m" desc="()V" line="3">
<counter type="LINE" missed="1" covered="2"/></method>
<counter type="LINE" missed="1" covered="4"/></class>
<class name="com/tainted/authuser/Empty" sourcefilename="Empty.java"/>
<counter type="LINE" missed="1" covered="4"/></package>
<counter type="BRANCH" missed="3" covered="5"/><counter type="LINE" missed="1" covered="4"/></report>"""


def test_coverage_is_read_from_the_report_as_text(tmp_path):
    (tmp_path / ".bbtg-cov").mkdir()
    (tmp_path / ".bbtg-cov/jacoco.xml").write_text(REPORT)
    read = compare_tests.counters(tmp_path)
    assert read["line"] == {"covered": 4, "total": 5} and read["branch"] == {"covered": 5, "total": 8}
    assert read["lines_by_class"] == {"A": [4, 5]}
    assert compare_tests.counters(tmp_path / "nothing-here") is None


def test_a_report_that_is_a_link_is_not_followed(tmp_path):
    (tmp_path / "work/.bbtg-cov").mkdir(parents=True)
    (tmp_path / "outside.xml").write_text(REPORT)
    (tmp_path / "work/.bbtg-cov/jacoco.xml").symlink_to(tmp_path / "outside.xml")
    assert compare_tests.counters(tmp_path / "work") is None


COVERAGE = {"line": {"covered": 226, "total": 259}, "branch": {"covered": 47, "total": 81},
            "method": {"covered": 85, "total": 88}}


def _row(arm, run, job, exit_code=1, caught=True, **more):
    return {"arm": arm, "run": run, "job": job, "defect": None if job == "coverage" else f"결함 {job[-2:]}",
            "exit": exit_code, "caught": caught, **more}


def test_the_report_counts_each_set_apart_and_leaves_failed_jobs_out():
    rows = [
        _row("before", "01", "coverage", 0, False, coverage=COVERAGE),
        _row("before", "01", "defect-01"),
        _row("before", "01", "defect-02", 0, False),                   # ran clean: the defect was missed
        _row("before", "01", "defect-03", 1, False),                   # ended non-zero with no failing test
        {"arm": "before", "run": "01", "job": "defect-04", "defect": "결함 04", "error": "export: failed"},
        _row("after", "01", "coverage", 0, False, coverage=COVERAGE),
        _row("after", "01", "defect-01"),
    ]
    told = compare_tests.report(rows)
    assert told["before"]["coverage"]["line"] == {"covered": [226], "total": 259}
    assert (told["before"]["defect_jobs"], told["before"]["caught"]) == (3, 1)
    assert told["before"]["missed"] == [("01", "결함 02")] and told["before"]["broke"] == [("01", "결함 03")]
    assert told["before"]["caught_by_run"] == {"01": 1} and told["before"]["left_out_runs"] == []
    assert (told["after"]["defect_jobs"], told["after"]["caught"]) == (1, 1)


def test_a_job_run_again_counts_once_by_its_last_row():
    rows = [
        _row("one", "01", "coverage", 0, False, coverage=COVERAGE),
        _row("one", "01", "defect-01", None, False),    # timed out
        _row("one", "01", "defect-01"),                 # run again
        _row("one", "01", "defect-02", None, False),    # timed out and not run again
    ]
    told = compare_tests.report(rows)["one"]
    assert (told["defect_jobs"], told["caught"], told["missed"], told["broke"]) == (1, 1, [], [])


def test_a_run_that_fails_with_nothing_changed_is_left_out_of_the_defect_counts():
    rows = [
        _row("one", "01", "coverage", 0, False, coverage=COVERAGE),
        _row("one", "01", "defect-01"),
        _row("one", "02", "coverage", 1, False, coverage=COVERAGE),   # its tests fail before any defect is put in
        _row("one", "02", "defect-01"),
        _row("one", "03", "defect-01"),                               # no run with nothing changed at all
    ]
    told = compare_tests.report(rows)["one"]
    assert (told["runs"], told["left_out_runs"]) == (["01"], ["02", "03"])
    assert (told["defect_jobs"], told["caught"]) == (1, 1)
    assert told["coverage"]["line"]["covered"] == [226]


def test_a_coverage_row_that_lacks_a_counter_or_the_whole_report_does_not_break_the_report():
    rows = [
        _row("one", "01", "coverage", 0, False, coverage={"line": {"covered": 5, "total": 9}}),
        _row("one", "02", "coverage", 0, False, coverage=COVERAGE),
        _row("one", "03", "coverage", 0, False, coverage=None),
    ]
    told = compare_tests.report(rows)["one"]
    assert told["coverage"]["line"] == {"covered": [5, 226], "total": 9}
    assert told["coverage"]["branch"] == {"covered": [47], "total": 81}


def test_every_defect_names_one_file_of_the_service_and_changes_it():
    assert len(compare_tests.DEFECTS) == 17
    assert len({name for name, _, _, _ in compare_tests.DEFECTS}) == 17
    for name, path, before, after in compare_tests.DEFECTS:
        assert path.endswith(".java") and ".." not in path and before != after, name


def test_only_the_tail_of_a_command_s_output_comes_back_with_its_exit_code(tmp_path, monkeypatch):
    monkeypatch.setattr(compare_tests, "OUTPUT_FILE", str(tmp_path / "out"))
    monkeypatch.setattr(compare_tests, "OUTPUT_LIMIT", 10)
    done = subprocess.run(compare_tests.bounded("printf '%s' 0123456789abcdefghij; echo err >&2; exit 3"),
                          capture_output=True, text=True)
    assert (done.returncode, done.stdout, done.stderr) == (3, "efghijerr\n", "")
    assert not (tmp_path / "out").exists()


def test_a_copy_of_a_dependency_cache_leaves_out_what_is_no_file_folder_or_link(tmp_path):
    source = tmp_path / "m2"
    (source / "repository").mkdir(parents=True)
    (source / "repository/a.jar").write_text("jar")
    (source / "link").symlink_to("repository/a.jar")
    os.mkfifo(source / "pipe")
    assert compare_tests._not_plain(str(source), sorted(os.listdir(source))) == ["pipe"]


def test_containers_are_started_without_the_right_to_make_device_files():
    assert compare_tests.RESTRICT == ("--cap-drop", "MKNOD")
    source = Path(compare_tests.__file__).read_text()
    assert source.count("*RESTRICT") == source.count('"docker", "run"') == 2


def test_the_host_keeps_only_the_tail_of_what_a_command_prints(monkeypatch):
    monkeypatch.setattr(compare_tests, "OUTPUT_LIMIT", 20)
    code, text = compare_tests.tail_of(
        ["bash", "-c", "head -c 3000000 /dev/zero | tr '\\0' x; echo; echo to-stderr >&2; echo last; exit 4"], timeout=30)
    assert code == 4 and len(text) == 20 and text.endswith("to-stderr\nlast\n")


def test_a_command_that_does_not_end_in_time_is_killed_and_told_apart():
    code, text = compare_tests.tail_of(["bash", "-c", "echo started; exec sleep 30"], timeout=0.5)
    assert code is None and text == "started\n"
