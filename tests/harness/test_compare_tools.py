"""The tools that read judgement runs back and compare what they committed. No model, no container."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.harness.conftest import docker_ps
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
    (folder / "repo/.bbtg/manifest.json").write_text(json.dumps({"suspected_defects": [{"class": "A"}]}))
    return folder


@pytest.mark.parametrize("argument, old_uses", [("skill", 0), ("module", 3)])
def test_a_run_is_read_back_whichever_name_the_skill_argument_had(tmp_path, argument, old_uses):
    one = read_runs.measure(_run_folder(tmp_path / "set", "01", argument))
    assert one["loads"] == [("analyze-target", "inline", "work"), ("judge-tests", "session", "main")]
    assert (one["cost_usd"], one["minutes"], one["sessions"]) == (1.5, 6.0, 3)
    assert (one["input_tokens"], one["output_tokens"], one["tool_calls"]) == (150, 15, 7)
    assert (one["tests"], one["test_lines"], one["body_checks"], one["stub_verified"], one["db_checked"]) == (2, 6, 1, 1, 1)
    assert one["first_verdict"] == {"guards": 3, "does_not_guard": 1, "untestable": 0, "cannot_judge": 0}
    assert (one["marked_tests"], one["defect_requests"], one["main_writes"]) == (1, 1, 0)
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


def test_the_suspected_defects_list_is_not_read_through_a_link(tmp_path):
    folder = _run_folder(tmp_path / "set", "01", "skill")
    (tmp_path / "outside.json").write_text(json.dumps({"suspected_defects": [1, 2, 3]}))
    (folder / "repo/.bbtg/manifest.json").unlink()
    (folder / "repo/.bbtg/manifest.json").symlink_to(tmp_path / "outside.json")
    assert read_runs.measure(folder)["marked_tests"] == 0


def test_a_run_made_before_the_merge_is_read_under_the_earlier_name_of_the_list(tmp_path):
    folder = _run_folder(tmp_path / "set", "01", "skill")
    (folder / "repo/.bbtg/manifest.json").write_text(json.dumps({"set_apart_for_defects": [{"test": "A.b"}, {"test": "C.d"}]}))
    one = read_runs.measure(folder)
    assert one["marked_tests"] == 2 and "set_apart" not in one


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


# --- a target's description decides what differs between services (REQ-127) ---

def _target(**changes):
    from tests.judgement.targets import Target
    base = dict(name="one", source={"repo": "one", "commit": "abc1234", "folder": None},
                source_root="src/main/java/com/one", left_out={}, class_files="target/classes",
                coverage_includes="com.one.*", dependency_caches=("/root/.m2",))
    return Target(**{**base, **changes})


def test_req127_maven_and_gradle_targets_get_their_own_class_files_and_caches(tmp_path):
    maven = _target()
    gradle = _target(name="two", class_files="build/classes/java/main", coverage_includes="io.two.*",
                     dependency_caches=("/root/.gradle",))
    first, second = compare_tests.coverage_script("./verify.sh", maven), compare_tests.coverage_script("./verify.sh", gradle)
    assert "--classfiles /work/target/classes" in first and "includes=com.one.*" in first
    assert "--classfiles /work/build/classes/java/main" in second and "includes=io.two.*" in second
    assert "build/classes" not in first and "com.one" not in second and "target/classes" not in second
    assert compare_tests.mounts(maven, tmp_path) == ["-v", f"{tmp_path / 'm2'}:/root/.m2"]
    assert compare_tests.mounts(gradle, tmp_path) == ["-v", f"{tmp_path / 'gradle'}:/root/.gradle"]
    both = _target(dependency_caches=("/root/.m2", "/root/.gradle"))
    assert len(compare_tests.mounts(both, tmp_path)) == 4


@pytest.mark.parametrize("text, failing", [
    ("> Task :test\n7 tests completed, 2 failed\nThere were failing tests. See the report", 2),
    ("1 test completed, 1 failed", 1),
    ("Tests run: 7, Failures: 1, Errors: 1, Skipped: 0\nThere are test failures.", 2),
    ("Tests run: 3, Failures: 0, Errors: 0, Skipped: 0\nTests run: 9, Failures: 2, Errors: 0, Skipped: 1", 2),
    ("BUILD FAILED\ncompilation error", 0),
])
def test_failing_tests_are_counted_in_gradle_output_too(text, failing):
    assert compare_tests.failing_tests(text) == failing


@pytest.mark.parametrize("code, text, caught", [
    (1, "5 tests completed, 1 failed", True), (1, "There were failing tests", True),
    (1, "There are test failures", True), (1, "the service did not start", False),
    (0, "5 tests completed, 1 failed", False),   # a command that ends well caught nothing, whatever it printed
])
def test_a_place_is_caught_only_by_a_failing_test_and_a_failing_command(code, text, caught):
    assert compare_tests.caught(code, text) is caught


def test_a_place_missing_from_the_commit_is_an_error_not_a_miss(tmp_path):
    source = tmp_path / "src/main/java/com/one"
    source.mkdir(parents=True)
    (source / "A.java").write_text("class A {\n    int limit = 3;\n}\n", encoding="utf-8")
    site = {"name": "숫자를 바꿈 (A.java:2)", "file": "A.java", "line": 2, "rule": "숫자를 바꿈",
            "before": "    int limit = 3;", "after": "    int limit = 4;"}
    assert compare_tests.put_in(tmp_path, _target(), site) is None
    assert "limit = 4" in (source / "A.java").read_text(encoding="utf-8")
    assert compare_tests.put_in(tmp_path, _target(), site)   # the line is no longer there: the agent's commit changed it
    hand = ("이름", "A.java", "limit = 4", "limit = 5")
    assert compare_tests.put_in(tmp_path, _target(), hand) is None
    assert compare_tests.put_in(tmp_path, _target(), hand)
    rows = [_row("one", "01", "coverage", 0, False, coverage=COVERAGE), _row("one", "01", "site-01", 1, True),
            {"arm": "one", "run": "01", "job": "site-02", "defect": "x", "error": "the line to change is not in A.java exactly once"}]
    told = compare_tests.report(rows)["one"]
    assert told["defect_jobs"] == 1 and told["caught"] == 1 and told["errors"] == [("01", "site-02")]


def test_a_run_without_a_coverage_record_reports_none_not_zero(tmp_path):
    assert compare_tests.counters(tmp_path) is None
    rows = [_row("one", "01", "coverage", 0, False, coverage=None), _row("one", "02", "coverage", 0, False, coverage=COVERAGE)]
    told = compare_tests.report(rows)["one"]
    assert told["coverage"]["line"]["covered"] == [COVERAGE["line"]["covered"]]
    assert told["coverage_missing"] == ["01"]


def test_hand_written_defects_are_refused_for_another_target(tmp_path):
    with pytest.raises(SystemExit):   # no places given: only the first target has defects written by hand
        compare_tests.parse(["a=" + str(tmp_path), "--target", "spring-petclinic"])
    sites = tmp_path / "sites.json"
    sites.write_text(json.dumps({"target": "tainted-spring-community", "sites": []}), encoding="utf-8")
    args = compare_tests.parse(["a=" + str(tmp_path), "--target", "tainted-spring-community", "--sites", str(sites)])
    assert args.target == "tainted-spring-community"
    with pytest.raises(ValueError):   # the places of one target are not put into another
        compare_tests.changes(compare_tests.parse(["a=" + str(tmp_path), "--target", "spring-petclinic", "--sites", str(sites)]))
    plain = compare_tests.parse(["a=" + str(tmp_path)])   # as before: the first target, the defects written by hand
    assert plain.target is None and len(compare_tests.changes(plain)) == 17
    assert compare_tests.parse(["--report", "--target", "spring-petclinic"]).report


def test_this_measurement_s_containers_carry_its_own_mark(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(compare_tests, "export", lambda run_folder, dest: dest.mkdir(parents=True) and None)
    monkeypatch.setattr(compare_tests, "verify_command", lambda run_folder: "./verify.sh")
    monkeypatch.setattr(compare_tests, "tools", lambda: tmp_path / "tools")
    monkeypatch.setattr(compare_tests, "tail_of", lambda argv, timeout: (started.append(argv), (0, "Tests run: 3, Failures: 0, Errors: 0, Skipped: 0"))[1])
    row = compare_tests.job("one", "01", tmp_path / "run", "plain-1", None, False, _target(), tmp_path / "keep")
    argv = started[0]
    assert argv[argv.index("--label") + 1] == f"bbtg-compare={compare_tests.MEASURE}" != "bbtg-compare=1"
    assert row["measure"] == compare_tests.MEASURE and row["exit"] == 0 and not row["caught"]
    asked = []
    monkeypatch.setattr(compare_tests, "docker", lambda *args, **more: (asked.append(args), type("Done", (), {"stdout": ""})())[1])
    assert compare_tests.remove_own() == 0
    assert all(f"label=bbtg-compare={compare_tests.MEASURE}" in args for args in asked)   # never found by the bare label


def test_a_run_again_with_nothing_changed_that_did_not_end_is_a_failure_too():
    rows = [_row("one", "01", "coverage", 0, False, coverage=COVERAGE), _row("one", "01", "plain-1", None, False),
            _row("one", "01", "plain-2", 0, False), _row("one", "01", "site-01", 1, True),
            _row("one", "02", "coverage", 0, False, coverage=COVERAGE),
            {"arm": "one", "run": "02", "job": "plain-1", "defect": None, "error": "export: timed out"},
            _row("one", "02", "site-01", 1, True)]
    told = compare_tests.report(rows)["one"]
    assert told["runs"] == [] and told["left_out_runs"] == ["01", "02"] and told["defect_jobs"] == 0


def test_the_places_of_a_file_are_named_site_01_onwards(tmp_path):
    sites = tmp_path / "sites.json"
    place = {"name": "n", "file": "A.java", "line": 1, "rule": "r", "before": "a", "after": "b"}
    sites.write_text(json.dumps({"target": "tainted-spring-community", "sites": [place, {**place, "name": "m"}]}), encoding="utf-8")
    named = compare_tests.changes(compare_tests.parse(["a=" + str(tmp_path), "--target", "tainted-spring-community", "--sites", str(sites)]))
    assert [name for name, _ in named] == ["site-01", "site-02"] and named[1][1]["name"] == "m"


def test_a_commit_that_fails_once_with_nothing_changed_is_left_out():
    rows = [_row("one", "01", "coverage", 0, False, coverage=COVERAGE), _row("one", "01", "plain-1", 0, False),
            _row("one", "01", "plain-2", 1, True), _row("one", "01", "site-01", 1, True),
            _row("one", "02", "coverage", 0, False, coverage=COVERAGE), _row("one", "02", "plain-1", 0, False),
            _row("one", "02", "plain-2", 0, False), _row("one", "02", "site-01", 1, True)]
    told = compare_tests.report(rows)["one"]
    assert told["runs"] == ["02"] and told["left_out_runs"] == ["01"]
    assert told["defect_jobs"] == 1 and told["caught"] == 1   # the runs with nothing changed are no places


def test_with_places_fixed_beforehand_a_job_is_run_once(tmp_path, monkeypatch):
    """A job that did not end, or whose place could not be put in, is not run again when the places are fixed."""
    import inspect
    source = inspect.getsource(compare_tests.main)
    assert "if args.sites or (" in source   # every row there is counts as done; without --sites only the ended ones
    monkeypatch.setattr(compare_tests, "docker", lambda *args, **more: type("Done", (), {"stdout": "sha256:other\n"})())
    assert compare_tests.image_id() == "sha256:other"


def test_a_container_docker_could_not_start_is_an_error_not_a_miss(tmp_path, monkeypatch):
    monkeypatch.setattr(compare_tests, "export", lambda run_folder, dest: dest.mkdir(parents=True) and None)
    monkeypatch.setattr(compare_tests, "verify_command", lambda run_folder: "./verify.sh")
    monkeypatch.setattr(compare_tests, "tools", lambda: tmp_path / "tools")
    named = []
    monkeypatch.setattr(compare_tests, "tail_of", lambda argv, timeout: (named.append(argv[argv.index("--name") + 1]), (125, "docker: Error response from daemon"))[1])
    row = compare_tests.job("one", "01", tmp_path / "run", "plain-1", None, False, _target(), tmp_path / "keep")
    assert "error" in row and "exit" not in row and compare_tests.MEASURE in named[0]


def test_a_broken_line_in_the_records_does_not_hide_the_commit(tmp_path):
    folder = tmp_path / "01" / "state" / "decisions"
    folder.mkdir(parents=True)
    good = json.dumps({"kind": "tool_call", "tool": "request_commit", "args": {"verify_command": "./verify.sh"},
                       "result": {"committed": True}})
    (folder / "run.jsonl").write_text('{"kind": "tool_call", "tool": "requ\n' + good + "\n", encoding="utf-8")
    assert compare_tests.verify_command(tmp_path / "01") == "./verify.sh"


def test_a_command_cannot_pass_itself_off_as_a_container_that_did_not_start(tmp_path, monkeypatch):
    monkeypatch.setattr(compare_tests, "OUTPUT_FILE", str(tmp_path / "out"))
    done = subprocess.run(compare_tests.bounded("echo ran; exit 125"), capture_output=True, text=True)
    assert done.returncode == 1 and "ran" in done.stdout          # 125 is docker's own answer, never the command's
    assert subprocess.run(compare_tests.bounded("exit 3"), capture_output=True).returncode == 3
    assert subprocess.run(compare_tests.bounded("true"), capture_output=True).returncode == 0


# --- ended from outside: its containers go, and what was running leaves no row ---

def _end_when(ready, after: float = 0.0):
    """Sends this process SIGTERM once `ready` holds (and `after` seconds have passed): no fixed time is relied on."""
    import signal
    import threading

    def watch() -> None:
        while not ready():
            threading.Event().wait(0.01)
        threading.Event().wait(after)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=watch, daemon=True).start()


def _blocked_jobs(monkeypatch):
    """Jobs that run until this measurement's containers are removed, as a container would."""
    import threading
    released, started, removed = threading.Event(), [], []

    def job(arm, number, *rest):
        started.append(number)
        released.wait(30)
        return {"arm": arm, "run": number, "job": "plain-1", "exit": 137, "caught": False}

    monkeypatch.setattr(compare_tests, "job", job)
    monkeypatch.setattr(compare_tests, "remove_own", lambda: (removed.append(1), released.set(), 0)[2])
    monkeypatch.setattr(compare_tests, "STOPPING", threading.Event())
    return started, removed


def test_req118_a_measurement_ended_from_outside_removes_its_containers_and_keeps_no_row_of_what_ran(tmp_path, monkeypatch):
    import functools
    import signal
    import threading
    started, removed = _blocked_jobs(monkeypatch)
    results = tmp_path / "results.jsonl"
    (tmp_path / "logs").mkdir()
    for number in ("01", "02"):
        (tmp_path / "logs" / f"one-{number}-plain-1.log").write_text("what the removed container printed")
    before = signal.signal(signal.SIGTERM, compare_tests._interrupt)
    _end_when(lambda: len(started) == 2)
    try:
        with pytest.raises(KeyboardInterrupt):
            compare_tests.run_all([("one", f"{number:02d}") for number in range(1, 7)], 2,
                                  functools.partial(compare_tests.keep_row, results))
    finally:
        signal.signal(signal.SIGTERM, before)
    assert list((tmp_path / "logs").iterdir()) == []      # the log of a job cut short is not kept either
    assert compare_tests.STOPPING.is_set() and removed     # the containers were removed before the jobs were waited for
    assert sorted(started) == ["01", "02"]                 # the jobs that waited their turn were not started
    assert not results.exists()                            # a job cut short is no result: it is run again next time
    cut = [json.loads(line) for line in (tmp_path / "interrupted.jsonl").read_text().splitlines()]
    assert sorted(row["run"] for row in cut) == ["01", "02"] and all(row["job"] == "plain-1" for row in cut)


def test_only_the_first_signal_is_raised(monkeypatch):
    import inspect
    import threading
    monkeypatch.setattr(compare_tests, "STOPPING", threading.Event())
    with pytest.raises(KeyboardInterrupt):
        compare_tests._interrupt(15, None)
    assert compare_tests.STOPPING.is_set()   # set where the signal lands, before anything can catch it
    compare_tests._interrupt(2, None)        # already on the way out: nothing is raised into the cleaning up
    source = inspect.getsource(compare_tests.main)
    assert "(signal.SIGINT, signal.SIGTERM, signal.SIGHUP)" in source   # an interrupt typed twice is one of them


def test_a_signal_that_lands_while_jobs_are_waited_for_after_a_failure_still_stops_them(tmp_path, monkeypatch):
    """A job raised, the others are waited for, and the signal comes then: their containers go and no row is kept."""
    import signal
    import threading
    started, removed = _blocked_jobs(monkeypatch)
    results = tmp_path / "results.jsonl"

    raised = []

    def run_one(args):
        if args[1] == "01":
            while len(started) < 1:
                threading.Event().wait(0.01)
            raised.append(args)
            raise ValueError("no commit")
        return compare_tests.keep_row(results, args)

    before = signal.signal(signal.SIGTERM, compare_tests._interrupt)
    _end_when(lambda: raised, after=0.3)
    try:
        with pytest.raises(KeyboardInterrupt) as stop:
            compare_tests.run_all([("one", "01"), ("one", "02"), ("one", "03")], 2, run_one)
    finally:
        signal.signal(signal.SIGTERM, before)
    assert isinstance(stop.value.__context__, ValueError)   # the signal landed while the failure was being left
    # the third job may have been picked up before the waiting ones were dropped: it is stopped with the second
    assert removed and "02" in started and not results.exists()


def test_no_container_is_started_once_the_measurement_stops(tmp_path, monkeypatch):
    import threading
    stopping = threading.Event()
    monkeypatch.setattr(compare_tests, "STOPPING", stopping)
    monkeypatch.setattr(compare_tests, "export", lambda run_folder, dest: (dest.mkdir(parents=True), stopping.set(), None)[2])
    monkeypatch.setattr(compare_tests, "verify_command", lambda run_folder: "./verify.sh")
    monkeypatch.setattr(compare_tests, "tools", lambda: tmp_path / "tools")
    monkeypatch.setattr(compare_tests, "tail_of", lambda argv, timeout: pytest.fail("a container was started"))
    row = compare_tests.job("one", "01", tmp_path / "run", "plain-1", None, False, _target(), tmp_path / "keep")
    assert row["error"] == "stopped" and "exit" not in row


def test_a_job_that_ends_on_its_own_keeps_its_row(tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr(compare_tests, "STOPPING", threading.Event())
    monkeypatch.setattr(compare_tests, "job", lambda *args: {"arm": "one", "run": "01", "job": "plain-1", "exit": 0, "caught": False})
    results = tmp_path / "results.jsonl"
    compare_tests.run_all([("one", "01")], 1, lambda args: compare_tests.keep_row(results, args))
    assert [json.loads(line)["job"] for line in results.read_text().splitlines()] == ["plain-1"]
    compare_tests.STOPPING.set()
    assert compare_tests.keep_row(results, ("one", "02")) is None   # nothing is started once it stops
    assert len(results.read_text().splitlines()) == 1


def test_a_job_that_raises_is_not_taken_for_a_stop(tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr(compare_tests, "STOPPING", threading.Event())
    monkeypatch.setattr(compare_tests, "remove_own", lambda: pytest.fail("containers are removed only on a stop"))

    def broken(args):
        raise ValueError("no commit")

    with pytest.raises(ValueError):
        compare_tests.run_all([("one", "01")], 1, broken)
    assert not compare_tests.STOPPING.is_set()


_DRIVER = """
import sys
from pathlib import Path
from tests.judgement import compare_tests as tool
out, runs = Path(sys.argv[1]), sys.argv[2]
tool.OUT = out
tool.tools = lambda: out / "tools"
sys.argv = ["compare_tests", f"one={runs}", "--workers", "2"]
tool.main()
"""


@pytest.mark.docker
def test_req118_a_measurement_that_is_terminated_leaves_no_container_and_no_row(tmp_path):
    """The whole tool, started as a command and ended with SIGTERM while a container of its own runs."""
    import signal
    import sys
    import time
    root, out = tmp_path / "set", tmp_path / "out"
    (out / "tools").mkdir(parents=True)
    for number in ("01", "02"):
        folder = _run_folder(root, number, "skill")
        (folder / "state/decisions/run.jsonl").write_text(json.dumps(
            _call("main", "request_commit", {"verify_command": "sleep 600"}, {"ok": True, "committed": True})))
        repo = folder / "repo"
        (repo / "README.md").write_text("a target\n")
        for arguments in (["init", "-q"], ["add", "-A"],
                          ["-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "tests"]):
            subprocess.run(["git", "-C", str(repo), *arguments], check=True, capture_output=True)
    project = Path(__file__).resolve().parents[2]
    tool = subprocess.Popen([sys.executable, "-c", _DRIVER, str(out), str(root)], cwd=project, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    mark = None
    try:
        for line in tool.stdout:
            if "containers of this measurement carry " in line:
                mark = line.strip().rsplit(" ", 1)[1]
                break
        assert mark and mark.startswith("bbtg-compare=")

        def running() -> list[str]:
            listed = subprocess.run(["docker", "ps", "--filter", f"label={mark}", "--format", "{{.Names}}"],
                                    capture_output=True, text=True, check=True).stdout.split()
            return [name for name in listed if name.endswith("-coverage")]   # the verify command, not the export

        waited = time.time()
        while len(running()) < 2 and time.time() - waited < 120:
            time.sleep(1)
        assert len(running()) == 2, "the two jobs did not get to their verify commands"
        tool.send_signal(signal.SIGTERM)
        assert tool.wait(timeout=90) != 0
        said = tool.stdout.read()
        assert "leftover containers: 0" in said
        assert docker_ps(mark) == []
        assert not (out / "results.jsonl").exists()
        cut = [json.loads(line) for line in (out / "interrupted.jsonl").read_text().splitlines()]
        assert sorted(row["run"] for row in cut) == ["01", "02"] and {row["job"] for row in cut} == {"coverage"}
    finally:
        if tool.poll() is None:
            tool.kill()
            tool.wait()
        if mark:   # only this measurement's containers, by its own mark
            listed = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={mark}"], capture_output=True, text=True)
            if listed.stdout.split():
                subprocess.run(["docker", "rm", "-f", *listed.stdout.split()], capture_output=True)


def test_req118_an_interrupt_while_jobs_are_handed_over_is_cleaned_up_after_too(tmp_path, monkeypatch):
    """The signal can arrive before every job has been given to the pool."""
    import threading
    started, removed = _blocked_jobs(monkeypatch)
    handed = []

    class Pool(compare_tests.ThreadPoolExecutor):
        def submit(self, run_one, args):
            if len(handed) == 1:   # the first job is running when the second one is handed over: the interrupt comes then
                while not started:
                    threading.Event().wait(0.01)
                handed.append(args)
                raise KeyboardInterrupt("signal 15")
            handed.append(args)
            return super().submit(run_one, args)

    monkeypatch.setattr(compare_tests, "ThreadPoolExecutor", Pool)
    results = tmp_path / "results.jsonl"
    with pytest.raises(KeyboardInterrupt):
        compare_tests.run_all([("one", "01"), ("one", "02"), ("one", "03")], 1,
                              lambda args: compare_tests.keep_row(results, args))
    assert compare_tests.STOPPING.is_set() and removed and started == ["01"] and not results.exists()
