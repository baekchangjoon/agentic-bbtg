"""The rule `coverage-per-test`: coverage files per executed test case, and recording or requiring a threshold."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from evaluator import coverage, jacoco
from evaluator.config import load_config
from evaluator.errors import ToolError
from evaluator.jacoco import Inspection, LineCounts
from evaluator.runs import CoverageTarget
from evaluator.selection import select
from tests.evaluator.conftest import (BBTG_EVAL, FAKE_RUNNER, REPO_ROOT, SANDBOX_IMAGE,
                                      fake_command, format_off, java, run_eval)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "coverage"
CLASSES = FIXTURE / "classes"
CASE_CLASS = "fixture.CaseIT"
ONE = f"{CASE_CLASS}#one"
TWO = f"{CASE_CLASS}#two"
ONE_EXEC = f"{ONE}.exec"
TWO_EXEC = f"{TWO}.exec"
EMPTY = None
"""A planned coverage file with no bytes."""
REPORT = "target/surefire-reports/TEST-fixture.CaseIT.xml"
TEST_GLOB = "src/test/java/**/*.java"
RULE = "coverage-per-test"
CASE_SOURCE = """
    package fixture;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-message")
    class CaseIT {
        @Test
        void one() {}

    %s    @Test
        void two() {}
    }
"""
TWO_METHOD_LINE = 12
ONE_ONLY_SOURCE = """
    package fixture;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-message")
    class CaseIT {
        @Test
        void one() {}
    }
"""
MERGED_LINE_PCT = 84.62
"""11 of 13 lines (the header of fixtures/coverage/build.sh)."""
ONE_LINE_PCT = 23.08
TWO_LINE_PCT = 69.23


def case_source(before_two: str = "") -> str:
    return CASE_SOURCE % (f"    {before_two}\n    " if before_two else "")


def repo_with(tmp_path: Path, source: str = "", name: str = "repo") -> Path:
    folder = tmp_path / name
    java(folder, "src/test/java/fixture/CaseIT.java", source or case_source())
    return folder


def passed(*methods: str, class_name: str = CASE_CLASS) -> list[list[str]]:
    return [[class_name, method, "passed"] for method in methods]


def run(files: dict[str, str | None], cases: list[list[str]] | None = None, **extra) -> dict:
    """A fake run that reports `cases` and writes coverage files: each written name maps to the fixture file
    whose bytes it gets (EMPTY: a file without bytes)."""
    return {"exit_code": 0, "reports": {REPORT: cases or passed("one", "two")}, "coverage": list(files),
            "coverage_source": {name: str(FIXTURE / source) for name, source in files.items() if source},
            "coverage_empty": [name for name, source in files.items() if source is None], **extra}


BOTH = {ONE_EXEC: ONE_EXEC, TWO_EXEC: TWO_EXEC}
ONLY_ONE = {ONE_EXEC: ONE_EXEC}


def rules(tmp_path: Path, level: str = "block", **options) -> Path:
    """Every other rule off; `options` (mode, threshold) go into the entry of coverage-per-test."""
    folder = format_off(tmp_path, coverage_per_test=level)
    if options:
        config_path = folder / "config.yaml"
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        config["rules"][RULE].update(options)
        config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return folder


def evaluate(repo: Path, tmp_path: Path, plan: dict, *extra: str, rules_folder: Path | None = None, env=None):
    command = fake_command(tmp_path, plan)
    return run_eval(repo, "full", "--files", TEST_GLOB, "--rules", str(rules_folder or rules(tmp_path)),
                    "--command", command, "--repeats", "1", *extra, env=env)


def plan_folder(tmp_path: Path) -> Path:
    return max(tmp_path.glob("fake-*"), key=lambda folder: int(folder.name.split("-")[1]))


def recorded_env(tmp_path: Path, number: int) -> dict:
    return json.loads((plan_folder(tmp_path) / f"env-{number}.json").read_text())


def coverage_findings(result) -> list[dict]:
    return [finding for finding in result.data["findings"] if finding["rule"] == RULE]


@pytest.mark.docker
def test_req090_coverage_per_test_case(tmp_path):
    repo = repo_with(tmp_path)

    both = evaluate(repo, tmp_path, {"runs": [run(BOTH)]})
    assert both.code == 0, both.stdout
    assert coverage_findings(both) == []
    assert both.data["coverage"]["cases"][ONE]["present"] is True
    assert both.data["coverage"]["cases"][TWO]["present"] is True

    missing = evaluate(repo, tmp_path, {"runs": [run(ONLY_ONE)]})
    assert missing.code == 1, missing.stdout
    [finding] = coverage_findings(missing)
    assert (finding["file"], finding["line"], finding["level"]) == ("src/test/java/fixture/CaseIT.java",
                                                                    TWO_METHOD_LINE, "block")
    assert TWO in finding["message"]
    assert missing.data["coverage"]["cases"][TWO] == {"present": False, "files": 0, "line_pct": None}

    no_records = evaluate(repo, tmp_path, {"runs": [run({ONE_EXEC: ONE_EXEC, TWO_EXEC: EMPTY})]})
    assert no_records.code == 1, no_records.stdout
    assert [finding["line"] for finding in coverage_findings(no_records)] == [TWO_METHOD_LINE]

    without_records = evaluate(repo, tmp_path, {"runs": [run({ONE_EXEC: ONE_EXEC, TWO_EXEC: "empty.exec"})]})
    assert without_records.code == 1, without_records.stdout  # a file that has bytes but no execution record

    only_first = evaluate(repo, tmp_path, {"runs": [run(BOTH), run(BOTH), run({})]}, "--repeats", "3")
    assert only_first.code == 1, only_first.stdout
    assert len(coverage_findings(only_first)) == 2

    evaluate(repo, tmp_path, {"runs": [run(BOTH)]}, "--repeats", "2")
    directories = [recorded_env(tmp_path, number)["BBTG_EVAL_COVERAGE_DIR"] for number in (1, 2)]
    assert len(set(directories)) == 2
    default_root = (repo / ".bbtg-eval" / "coverage").resolve()
    assert all(Path(directory).resolve().parent == default_root for directory in directories)

    single_file = evaluate(
        repo_with(tmp_path, name="param-repo", source=PARAMETERIZED_SOURCE), tmp_path,
        {"runs": [run({PARAM_EXEC: ONE_EXEC}, parameterized_cases())]})
    assert single_file.code == 0, single_file.stdout
    assert coverage_findings(single_file) == []

    numbered = evaluate(
        repo_with(tmp_path, name="numbered-repo", source=PARAMETERIZED_SOURCE), tmp_path,
        {"runs": [run({f"{PARAM}[1].exec": ONE_EXEC, f"{PARAM}[2].exec": ONE_EXEC, f"{PARAM}[3].exec": TWO_EXEC},
                      parameterized_cases())]})
    assert numbered.code == 0, numbered.stdout
    assert coverage_findings(numbered) == []
    assert numbered.data["coverage"]["cases"][PARAM]["files"] == 3

    one_numbered_empty = evaluate(
        repo_with(tmp_path, name="numbered-empty", source=PARAMETERIZED_SOURCE), tmp_path,
        {"runs": [run({f"{PARAM}[1].exec": ONE_EXEC, f"{PARAM}[2].exec": EMPTY, f"{PARAM}[3].exec": ONE_EXEC},
                      parameterized_cases())]})
    assert one_numbered_empty.code == 1, one_numbered_empty.stdout
    assert PARAM in coverage_findings(one_numbered_empty)[0]["message"]

    inner = evaluate(
        repo_with(tmp_path, name="inner-repo", source=INNER_SOURCE), tmp_path,
        {"runs": [run({f"{CASE_CLASS}$Inner#works.exec": ONE_EXEC},
                      passed("works", class_name=f"{CASE_CLASS}$Inner"))]})
    assert inner.code == 0, inner.stdout
    assert coverage_findings(inner) == []

    ignored_repo = repo_with(tmp_path, case_source(f"// bbtg-eval:ignore {RULE} 이 케이스는 따로 잰다"), "ignored-repo")
    ignored = evaluate(ignored_repo, tmp_path, {"runs": [run(ONLY_ONE)]})
    assert ignored.code == 0, ignored.stdout
    assert coverage_findings(ignored) == []
    assert ignored.data["ignored"] == 1

    format_only = run_eval(repo, "format", "--files", TEST_GLOB, "--rules", str(rules(tmp_path)))
    assert format_only.code == 0, format_only.stdout
    assert format_only.data["runs"] == []
    assert coverage_findings(format_only) == []


def test_req090_rule_off_does_not_use_coverage(tmp_path):
    repo = repo_with(tmp_path)
    result = evaluate(repo, tmp_path, {"runs": [run({})]}, rules_folder=rules(tmp_path, "off"))
    assert result.code == 0, result.stdout
    assert coverage_findings(result) == []
    assert "BBTG_EVAL_COVERAGE_DIR" not in recorded_env(tmp_path, 1)
    assert not (repo / ".bbtg-eval" / "coverage").exists()
    assert result.data["runs"][0]["coverage_dir"] == ""


@pytest.mark.docker
def test_req090_warn_level_is_reported_only(tmp_path):
    result = evaluate(repo_with(tmp_path), tmp_path, {"runs": [run(ONLY_ONE)]}, rules_folder=rules(tmp_path, "warn"))
    assert result.code == 0, result.stdout
    [finding] = coverage_findings(result)
    assert finding["level"] == "warn"


@pytest.mark.docker
def test_req090_files_are_found_by_listing_not_by_following_links(tmp_path):
    repo = repo_with(tmp_path)
    secret = tmp_path / "secret.exec"
    shutil.copy(FIXTURE / TWO_EXEC, secret)
    plan = {"runs": [run(ONLY_ONE, shell=(
        'ln -s ' + f'"{secret}" "$BBTG_EVAL_COVERAGE_DIR/{TWO_EXEC}"'))]}
    linked = evaluate(repo, tmp_path, plan)
    assert linked.code == 2, linked.stdout
    assert any(TWO in problem and "링크" in problem for problem in linked.data["problems"])
    assert [finding["line"] for finding in coverage_findings(linked)] == [TWO_METHOD_LINE]

    folder_plan = {"runs": [run(ONLY_ONE, shell=f'mkdir "$BBTG_EVAL_COVERAGE_DIR/{TWO_EXEC}"')]}
    folder = evaluate(repo, tmp_path, folder_plan)
    assert folder.code == 2, folder.stdout
    assert any(TWO in problem for problem in folder.data["problems"])


@pytest.mark.docker
def test_req090_a_replaced_coverage_folder_is_not_read(tmp_path):
    repo = repo_with(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in (ONE_EXEC, TWO_EXEC):
        shutil.copy(FIXTURE / name, outside / name)
    plan = {"runs": [run({}, shell='rm -rf "$BBTG_EVAL_COVERAGE_DIR" && ln -s ' + f'"{outside}" "$BBTG_EVAL_COVERAGE_DIR"')]}
    replaced = evaluate(repo, tmp_path, plan)
    assert replaced.code == 2, replaced.stdout
    assert any("커버리지 폴더" in problem for problem in replaced.data["problems"])


@pytest.mark.docker
def test_req090_names_with_special_characters_are_passed_as_arguments(tmp_path):
    method = "does x $HOME 'q' \"d\" `t` #h"
    repo = repo_with(tmp_path)
    cases = [*passed("one", "two"), [CASE_CLASS, method, "passed"]]
    name = f"{CASE_CLASS}#{method}[1].exec"
    result = evaluate(repo, tmp_path, {"runs": [run({**BOTH, name: ONE_EXEC}, cases)]})
    assert result.code == 0, result.stdout
    assert result.data["coverage"]["cases"][f"{CASE_CLASS}#{method}"]["present"] is True

    newline_method = "first\nsecond"
    newline_name = f"{CASE_CLASS}#{newline_method}.exec"
    unusable = evaluate(repo, tmp_path, {"runs": [run({**BOTH, newline_name: ONE_EXEC},
                                                      [*passed("one", "two"), [CASE_CLASS, newline_method, "passed"]])]})
    assert unusable.code == 1, unusable.stdout
    [finding] = coverage_findings(unusable)
    assert "first" in finding["message"]
    assert "\n" not in finding["message"]


@pytest.mark.docker
def test_req090_a_name_from_a_report_never_leaves_the_coverage_folder(tmp_path):
    traversing = "../../planted"
    repo = repo_with(tmp_path)
    cases = [*passed("one", "two"), [CASE_CLASS, traversing, "passed"]]
    plan = {"runs": [run(BOTH, cases, shell='cp "' + str(FIXTURE / ONE_EXEC)
                         + '" "$BBTG_EVAL_COVERAGE_DIR/../../planted.exec"')]}
    result = evaluate(repo, tmp_path, plan)
    assert result.code == 1, result.stdout
    [finding] = coverage_findings(result)
    assert traversing in finding["message"]
    assert result.data["coverage"]["cases"][f"{CASE_CLASS}#{traversing}"]["present"] is False


@pytest.mark.docker
def test_req090_jacoco_failing_for_every_file_is_not_evaluated(tmp_path):
    garbage = tmp_path / "garbage.exec"
    garbage.write_bytes(b"not a jacoco file")
    all_garbage = {"runs": [run(BOTH)]}
    all_garbage["runs"][0]["coverage_source"] = {ONE_EXEC: str(garbage), TWO_EXEC: str(garbage)}
    result = evaluate(repo_with(tmp_path), tmp_path, all_garbage)
    assert result.code == 2, result.stdout

    one_bad = {"runs": [run(BOTH)]}
    one_bad["runs"][0]["coverage_source"][TWO_EXEC] = str(garbage)
    partly = evaluate(repo_with(tmp_path, name="partly"), tmp_path, one_bad)
    assert partly.code == 1, partly.stdout
    assert [finding["line"] for finding in coverage_findings(partly)] == [TWO_METHOD_LINE]


def test_req090_listing_is_bounded(tmp_path, monkeypatch):
    folder = tmp_path / "cov"
    folder.mkdir()
    for number in range(5):
        (folder / f"a#m{number}.exec").write_bytes(b"x")
    monkeypatch.setattr(coverage, "MAX_ENTRIES", 4)
    with pytest.raises(ToolError, match="항목"):
        coverage.list_coverage_folder(folder, tmp_path, {"a#m0"})
    monkeypatch.setattr(coverage, "MAX_ENTRIES", 10)
    monkeypatch.setattr(coverage, "MAX_EXEC_BYTES", 0)
    with pytest.raises(ToolError, match="크다"):
        coverage.list_coverage_folder(folder, tmp_path, {"a#m0"})
    listing = coverage.list_coverage_folder(folder, tmp_path, {"other#m"})
    assert listing.files == {}


# ----- REQ-091 -----

THRESHOLD_FINDING_FILE = "src/test/java/fixture/CaseIT.java"


@pytest.mark.docker
def test_req091_record_or_threshold(tmp_path):
    before = set(tool_containers())
    repo = repo_with(tmp_path)
    classes = ("--classes", str(CLASSES))

    default_mode = rules(tmp_path)
    config = yaml.safe_load((default_mode / "config.yaml").read_text(encoding="utf-8"))
    del config["rules"][RULE]["mode"]
    (default_mode / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    unspecified = evaluate(repo, tmp_path, {"runs": [run(BOTH)]}, rules_folder=default_mode)
    assert unspecified.code == 0, unspecified.stdout
    assert unspecified.data["coverage"]["mode"] == "record"

    recorded = evaluate(repo, tmp_path, {"runs": [run(BOTH)]}, *classes,
                        rules_folder=rules(tmp_path, mode="record", threshold=99))
    assert recorded.code == 0, recorded.stdout
    block = recorded.data["coverage"]
    assert (block["mode"], block["threshold"], block["line_pct"]) == ("record", None, MERGED_LINE_PCT)
    assert block["cases"][ONE] == {"present": True, "files": 1, "line_pct": ONE_LINE_PCT}
    assert block["cases"][TWO] == {"present": True, "files": 1, "line_pct": TWO_LINE_PCT}

    without_classes = evaluate(repo, tmp_path, {"runs": [run(BOTH)]})
    assert without_classes.code == 0, without_classes.stdout
    assert without_classes.data["coverage"]["line_pct"] is None
    assert without_classes.data["coverage"]["cases"][ONE] == {"present": True, "files": 1, "line_pct": None}

    one_repo = repo_with(tmp_path, ONE_ONLY_SOURCE, "one-repo")
    one_plan = {"runs": [run(ONLY_ONE, passed("one"))]}
    below = evaluate(one_repo, tmp_path, one_plan, *classes, rules_folder=rules(tmp_path, mode="threshold", threshold=80))
    assert below.code == 1, below.stdout
    [finding] = coverage_findings(below)
    assert finding["file"] == THRESHOLD_FINDING_FILE
    assert "23.08" in finding["message"] and "80" in finding["message"]
    assert below.data["coverage"]["threshold"] == 80
    assert below.data["coverage"]["line_pct"] == ONE_LINE_PCT

    enough = evaluate(one_repo, tmp_path, one_plan, *classes,
                      rules_folder=rules(tmp_path, mode="threshold", threshold=20))
    assert enough.code == 0, enough.stdout
    assert coverage_findings(enough) == []

    plan = {"runs": [run(BOTH)]}
    missing_classes = evaluate(repo, tmp_path, plan, rules_folder=rules(tmp_path, mode="threshold", threshold=80))
    assert missing_classes.code == 2, missing_classes.stdout
    assert "--classes" in "".join(missing_classes.data["problems"])
    assert not (plan_folder(tmp_path) / "count").exists()  # the command was never run

    for options in ({"mode": "sometimes"}, {"mode": "threshold", "threshold": 101}):
        for mode_args in (("format", "--files", TEST_GLOB), ("full", "--files", TEST_GLOB, "--command", "true")):
            bad = run_eval(repo, *mode_args, "--rules", str(rules(tmp_path, **options)))
            assert bad.code == 2, (options, bad.stdout)

    other_test = {**ONLY_ONE, TWO_EXEC: TWO_EXEC}
    not_merged = evaluate(one_repo, tmp_path, {"runs": [run(other_test, passed("one"))]}, *classes,
                          rules_folder=rules(tmp_path, mode="threshold", threshold=30))
    assert not_merged.code == 1, not_merged.stdout  # merged with the non-target file it would be 84.62 and pass
    assert not_merged.data["coverage"]["line_pct"] == ONE_LINE_PCT
    assert list(not_merged.data["coverage"]["cases"]) == [ONE]

    missing_image = evaluate(repo, tmp_path, {"runs": [run(BOTH)]}, *classes,
                             env={"BBTG_SANDBOX_IMAGE": "bbtg-missing:none"})
    assert missing_image.code == 2, missing_image.stdout
    assert "bbtg-missing:none" in "".join(missing_image.data["problems"])
    assert set(tool_containers()) - before == set()  # no container the tool started is left


@pytest.mark.docker
def test_req091_classes_paths_are_checked(tmp_path):
    repo = repo_with(tmp_path)
    plan = {"runs": [run(BOTH)]}
    for bad in (tmp_path / "no-such-folder", FIXTURE / ONE_EXEC):
        result = evaluate(repo, tmp_path, plan, "--classes", str(bad))
        assert result.code == 2, result.stdout
        assert str(bad) in "".join(result.data["problems"])
    awkward = tmp_path / 'with,comma'
    awkward.mkdir()
    refused = evaluate(repo, tmp_path, plan, "--classes", str(awkward))
    assert refused.code == 2, refused.stdout


@pytest.mark.docker
def test_sigterm_during_jacoco_leaves_no_container(tmp_path):
    methods = [f"case{number}" for number in range(12)]
    source = ("package fixture;\n\nimport org.junit.jupiter.api.Tag;\nimport org.junit.jupiter.api.Test;\n\n"
              '@Tag("event-message")\nclass CaseIT {\n'
              + "".join(f"    @Test\n    void {method}() {{}}\n\n" for method in methods) + "}\n")
    repo = repo_with(tmp_path, source)
    files = {f"{CASE_CLASS}#{method}.exec": ONE_EXEC for method in methods}
    command = fake_command(tmp_path, {"runs": [run(files, passed(*methods))]})
    json_path = tmp_path / "result.json"
    before = set(tool_containers())
    process = subprocess.Popen(
        [str(BBTG_EVAL), "full", "--files", TEST_GLOB, "--rules", str(rules(tmp_path)), "--command", command,
         "--repeats", "1", "--json", str(json_path)],
        cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while not set(tool_containers()) - before:
            assert process.poll() is None, "the evaluation ended before JaCoCo was running"
            assert time.monotonic() < deadline, "JaCoCo never started"
            time.sleep(0.05)
        os.kill(process.pid, signal.SIGTERM)
        assert process.wait(timeout=30) == 2
        assert set(tool_containers()) - before == set()
        assert json.loads(json_path.read_text(encoding="utf-8"))["verdict"] == "not_evaluated"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        remaining = sorted(set(tool_containers()) - before)
        if remaining:
            subprocess.run(["docker", "rm", "-f", *remaining], capture_output=True)


def tool_containers() -> list[str]:
    return subprocess.run(["docker", "ps", "-aq", "--filter", "label=bbtg-eval-tool"],
                          capture_output=True, text=True).stdout.split()


@pytest.mark.docker
def test_req091_in_the_sandbox_image_jacoco_is_called_directly(tmp_path):
    """`bbtg-eval full` inside the sandbox image: all coverage present, numbers reported, no finding.

    The image holds the evaluator as it was built, so the working tree's evaluator folder is mounted over it."""
    mount = tmp_path / "mnt"
    repo = repo_with(mount, name="repo")
    fake = mount / "fake"
    fake.mkdir(parents=True)
    shutil.copy(FAKE_RUNNER, fake / "fake_runner.py")
    shutil.copytree(FIXTURE, fake / "coverage")
    shutil.copytree(rules(tmp_path), mount / "rules")
    plan = run({ONE_EXEC: ONE_EXEC, TWO_EXEC: TWO_EXEC})
    plan["coverage_source"] = {name: f"/mnt/fake/coverage/{name}" for name in (ONE_EXEC, TWO_EXEC)}
    (fake / "plan.json").write_text(json.dumps({"runs": [plan]}), encoding="utf-8")
    label = f"bbtg-eval-test={uuid.uuid4().hex}"
    before = set(tool_containers())
    container = None
    try:
        container = subprocess.run(
            ["docker", "run", "-d", "--pull", "never", "--network", "none", "--label", label,
             "-v", f"{mount}:/mnt", "-v", f"{REPO_ROOT / 'evaluator'}:/opt/bbtg-eval/evaluator:ro",
             "-w", "/mnt/repo", SANDBOX_IMAGE, "sleep", "infinity"],
            capture_output=True, text=True, check=True).stdout.strip()
        completed = subprocess.run(
            ["docker", "exec", container, "bbtg-eval", "full", "--files", TEST_GLOB, "--rules", "/mnt/rules",
             "--command", "python3 /mnt/fake/fake_runner.py /mnt/fake/plan.json", "--repeats", "1",
             "--classes", "/mnt/fake/coverage/classes", "--json", "/mnt/result.json"],
            capture_output=True, text=True)
        data = json.loads((mount / "result.json").read_text(encoding="utf-8"))
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert data["coverage"]["line_pct"] == MERGED_LINE_PCT
        assert [finding for finding in data["findings"] if finding["rule"] == RULE] == []
        assert set(tool_containers()) - before == set()
    finally:
        left = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"],
                              capture_output=True, text=True).stdout.split()
        if left:
            subprocess.run(["docker", "rm", "-f", *left], capture_output=True)
        assert subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"],
                              capture_output=True, text=True).stdout.split() == []


# ----- sources used above -----

PARAM = f"{CASE_CLASS}#param"
PARAM_EXEC = f"{PARAM}.exec"
PARAMETERIZED_SOURCE = """
    package fixture;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.params.ParameterizedTest;
    import org.junit.jupiter.params.provider.ValueSource;

    @Tag("event-message")
    class CaseIT {
        @ParameterizedTest
        @ValueSource(ints = {1, 2, 3})
        void param(int value) {}
    }
"""
INNER_SOURCE = """
    package fixture;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-message")
    class CaseIT {
        static class Inner {
            @Test
            void works() {}
        }
    }
"""


def parameterized_cases() -> list[list[str]]:
    return [[CASE_CLASS, f"param(int)[{number}]", "passed"] for number in (1, 2, 3)]


# ----- fix round 1 -----

def unit_check(tmp_path: Path, repo: Path, stub, class_arguments=(), **options):
    """`coverage.check` called in process with a stub in place of JaCoCo; the coverage folder is the run's."""
    root = repo.resolve()
    folder = root / ".bbtg-eval" / "coverage" / "run"
    selection = select(root, [TEST_GLOB], None)
    config = load_config(rules(tmp_path, **options))
    runs = SimpleNamespace(coverage_target=CoverageTarget(folder, frozenset({ONE, TWO})))
    return coverage.check(runs, selection, config, list(class_arguments), SimpleNamespace(root=root, **stub))


def plant(repo: Path, names: dict[str, str | None]) -> None:
    folder = repo / ".bbtg-eval" / "coverage" / "run"
    folder.mkdir(parents=True)
    for name, source in names.items():
        (folder / name).write_bytes((FIXTURE / source).read_bytes() if source else b"x")


def forbidden_inspect(*_arguments):
    raise AssertionError("JaCoCo must not be called")


@pytest.mark.docker
def test_req090_too_many_files_for_one_test_are_not_inspected(tmp_path):
    names = [f"{ONE}[{number}].exec" for number in range(1, coverage.MAX_FILES_PER_TEST + 2)]
    plan_run = {"exit_code": 0, "reports": {REPORT: passed("one", "two")}, "coverage": [*names, TWO_EXEC],
                "coverage_source": {TWO_EXEC: str(FIXTURE / TWO_EXEC)}}
    result = evaluate(repo_with(tmp_path), tmp_path, {"runs": [plan_run]})
    assert result.code == 1, result.stdout
    [finding] = coverage_findings(result)
    assert ONE in finding["message"] and str(coverage.MAX_FILES_PER_TEST) in finding["message"]
    assert "JaCoCo가 읽지 못한" not in finding["message"]  # the placeholder files were never given to JaCoCo


def test_req090_total_files_inspected_is_bounded(tmp_path, monkeypatch):
    repo = repo_with(tmp_path)
    plant(repo, {ONE_EXEC: ONE_EXEC, TWO_EXEC: TWO_EXEC})
    monkeypatch.setattr(coverage, "MAX_FILES_INSPECTED", 1)
    with pytest.raises(ToolError, match="1"):
        unit_check(tmp_path, repo, {"inspect": forbidden_inspect})


def test_req091_reports_per_case_are_bounded_and_say_so(tmp_path, monkeypatch):
    repo = repo_with(tmp_path)
    plant(repo, {ONE_EXEC: ONE_EXEC, TWO_EXEC: TWO_EXEC})
    seen = []

    def inspect(folder, names, jobs, classes):
        seen.append(jobs)
        return Inspection([1, 2], [LineCounts(11, 2), LineCounts(3, 10)])

    monkeypatch.setattr(coverage, "MAX_CASE_REPORTS", 1)
    _findings, block, problems = unit_check(tmp_path, repo, {"inspect": inspect}, [CLASSES])
    assert problems == []
    assert len(seen[0]) == 2  # the merged job and one case
    assert block["line_pct"] == MERGED_LINE_PCT
    assert block["cases"][ONE]["line_pct"] == ONE_LINE_PCT
    assert block["cases"][TWO]["line_pct"] is None
    assert str(1) in block["note"]


def wait_for_no_new_containers(before: set[str], seconds: float = 20) -> set[str]:
    """The containers labelled bbtg-eval-tool that appeared since `before` and are still there; the daemon may
    create one a moment after the client that asked for it was killed, so this polls until none is left."""
    deadline = time.monotonic() + seconds
    while True:
        left = set(tool_containers()) - before
        if not left or time.monotonic() > deadline:
            return left
        time.sleep(0.5)


@pytest.mark.docker
def test_jacoco_work_has_one_overall_budget(tmp_path, monkeypatch):
    before = set(tool_containers())
    monkeypatch.setattr(jacoco, "JACOCO_BUDGET_S", 0.2)
    tool = jacoco.Jacoco.prepare(tmp_path)
    with pytest.raises(ToolError, match="예산"):
        tool.inspect(FIXTURE, [ONE_EXEC, TWO_EXEC], [[0, 1]], [CLASSES])
    assert wait_for_no_new_containers(before) == set()


@pytest.mark.docker
def test_jacoco_budget_overrun_is_exit_2_through_the_cli(tmp_path, monkeypatch):
    from evaluator import cli
    before = set(tool_containers())
    monkeypatch.setattr(jacoco, "JACOCO_BUDGET_S", 0.2)
    repo = repo_with(tmp_path)
    monkeypatch.chdir(repo)
    json_path = tmp_path / "result.json"
    code = cli.main(["full", "--files", TEST_GLOB, "--rules", str(rules(tmp_path)), "--repeats", "1",
                     "--command", fake_command(tmp_path, {"runs": [run(BOTH)]}), "--json", str(json_path)])
    assert code == 2
    assert any("예산" in problem for problem in json.loads(json_path.read_text(encoding="utf-8"))["problems"])
    assert wait_for_no_new_containers(before) == set()


def counts_file(path: Path, counts: list[int], sections: int | None = None) -> Path:
    path.write_text(f"sections {len(counts) if sections is None else sections}\n"
                    + "".join(f"{index} {count}\n" for index, count in enumerate(counts, start=1)), encoding="utf-8")
    return path


def test_the_counts_of_many_sections_are_read(tmp_path):
    counts = [number % 7 for number in range(20000)]
    assert jacoco._read_counts(counts_file(tmp_path / "counts", counts)) == counts


@pytest.mark.parametrize("text", ["", "sections x\n", "sections 2\n1 3\n", "sections 1\n2 3\n",
                                  "sections 1\n1 -3\n", "sections 1\n1 3\n1 4\n", "sections 1\n1 3 4\n"])
def test_a_malformed_counts_file_is_an_error(tmp_path, text):
    path = tmp_path / "counts"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ToolError):
        jacoco._read_counts(path)


def test_a_section_count_that_differs_from_the_file_count_is_an_error_not_an_index_error(tmp_path):
    (tmp_path / "info-all.ok").write_text("1\n")
    counts_file(tmp_path / "info-all.counts", [1])
    with pytest.raises(ToolError, match="2"):
        jacoco._read_inspection(tmp_path, ["a.exec", "b.exec"], [])


@pytest.mark.docker
def test_only_counts_cross_the_container_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(jacoco, "MAX_OUTPUT_BYTES", 200)  # the raw execinfo text of the two files is larger
    tool = jacoco.Jacoco.prepare(tmp_path)
    inspection = tool.inspect(FIXTURE, [ONE_EXEC, TWO_EXEC, "empty.exec"], [], [])
    assert inspection.class_entries == [1, 2, 0]


@pytest.mark.docker
def test_a_malformed_counts_file_from_the_tool_is_exit_2_through_the_cli(tmp_path, monkeypatch):
    from evaluator import cli
    monkeypatch.setattr(jacoco, "SCRIPT", 'echo 1 >"$2/info-all.ok"; echo garbage >"$2/info-all.counts"; exit 0')
    repo = repo_with(tmp_path)
    monkeypatch.chdir(repo)
    json_path = tmp_path / "result.json"
    code = cli.main(["full", "--files", TEST_GLOB, "--rules", str(rules(tmp_path)), "--repeats", "1",
                     "--command", fake_command(tmp_path, {"runs": [run(BOTH)]}), "--json", str(json_path)])
    assert code == 2
    assert json.loads(json_path.read_text(encoding="utf-8"))["verdict"] == "not_evaluated"


def test_a_threshold_with_more_than_two_decimals_is_a_configuration_error(tmp_path):
    repo = repo_with(tmp_path)
    too_fine = run_eval(repo, "format", "--files", TEST_GLOB, "--rules",
                        str(rules(tmp_path, mode="threshold", threshold=79.994)))
    assert too_fine.code == 2, too_fine.stdout
    assert "79.994" in too_fine.stdout
    fine = run_eval(repo, "format", "--files", TEST_GLOB, "--rules",
                    str(rules(tmp_path, mode="threshold", threshold=79.99)))
    assert fine.code == 0, fine.stdout


@pytest.mark.docker
def test_req091_classes_path_through_an_alias_is_checked_in_the_working_folder(tmp_path):
    repo = repo_with(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(repo.resolve())
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "classes").parent.mkdir()
    shutil.copytree(CLASSES, elsewhere / "classes")
    plant_link = f'ln -s "{elsewhere}" build'
    result = evaluate(repo, tmp_path, {"runs": [run(BOTH, shell=plant_link)]},
                      "--classes", str(alias / "build" / "classes"))
    assert result.code == 2, result.stdout
    assert any("classes" in problem and "링크" in problem for problem in result.data["problems"]), result.data["problems"]
    assert result.data["coverage"]["line_pct"] is None


def test_threshold_is_compared_exactly_and_rounding_never_shows_the_threshold():
    assert LineCounts(19999, 5001).at_least(80) is False  # 79.996 %
    assert LineCounts(4, 1).at_least(80) is True
    assert LineCounts(4, 1).at_least(80.5) is False
    assert LineCounts(19999, 5001).floor_percent == 79.99
    assert LineCounts(11, 2).percent == MERGED_LINE_PCT


@pytest.mark.docker
def test_req091_classes_folder_the_command_creates_is_used(tmp_path):
    copy = f'mkdir -p target && cp -R "{CLASSES}" target/classes'
    result = evaluate(repo_with(tmp_path), tmp_path, {"runs": [run(BOTH, shell=copy)]},
                      "--classes", "target/classes")
    assert result.code == 0, result.stdout
    assert result.data["coverage"]["line_pct"] == MERGED_LINE_PCT


@pytest.mark.docker
def test_req091_classes_folder_replaced_by_a_link_is_refused(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    shutil.copytree(CLASSES, elsewhere)
    swap = f'mkdir -p target && ln -s "{elsewhere}" target/classes'
    result = evaluate(repo_with(tmp_path), tmp_path, {"runs": [run(BOTH, shell=swap)]},
                      "--classes", "target/classes", rules_folder=rules(tmp_path, mode="threshold", threshold=10))
    assert result.code == 2, result.stdout
    assert any("target/classes" in problem for problem in result.data["problems"])
    assert result.data["coverage"]["line_pct"] is None
    assert all(case["line_pct"] is None for case in result.data["coverage"]["cases"].values())


@pytest.mark.docker
def test_req091_classes_folder_never_created_is_not_evaluated(tmp_path):
    result = evaluate(repo_with(tmp_path), tmp_path, {"runs": [run(BOTH)]}, "--classes", "target/classes")
    assert result.code == 2, result.stdout
    assert any("target/classes" in problem for problem in result.data["problems"])
    assert result.data["coverage"]["line_pct"] is None


# ----- fix round 3 -----

@pytest.fixture
def walk(tmp_path):
    """A working folder `repo`, a real classes folder outside it, and a function checking one `--classes` path."""
    top = tmp_path.resolve()
    (top / "repo" / "build" / "classes").mkdir(parents=True)
    (top / "out" / "real" / "classes").mkdir(parents=True)
    (top / "elsewhere" / "classes").mkdir(parents=True)

    def verify(argument: str | Path):
        return coverage._verified_classes(top / "repo", [Path(argument)])

    return top, verify


def test_a_classes_path_inside_the_working_folder_is_accepted(walk):
    top, verify = walk
    assert verify("build/classes") == ([top / "repo" / "build" / "classes"], [])


def test_a_link_to_the_working_folder_whose_target_was_replaced_is_refused(walk):
    top, verify = walk
    (top / "alias_build").symlink_to(top / "repo" / "build")
    assert verify(top / "alias_build" / "classes")[1] == []
    shutil.rmtree(top / "repo" / "build")
    (top / "repo" / "build").symlink_to(top / "elsewhere")  # what the test command did
    folders, problems = verify(top / "alias_build" / "classes")
    assert folders == []
    assert problems and "build" in problems[0]


def test_an_alias_of_the_working_folder_with_a_planted_link_is_refused(walk):
    top, verify = walk
    (top / "alias").symlink_to(top / "repo")
    shutil.rmtree(top / "repo" / "build")
    (top / "repo" / "build").symlink_to(top / "elsewhere")
    assert verify(top / "alias" / "build" / "classes")[0] == []


def test_a_differently_spelled_name_of_the_working_folder_with_a_planted_link_is_refused(walk):
    top, verify = walk
    if not (top / "REPO").exists():
        pytest.skip("the file system tells letter cases apart")
    shutil.rmtree(top / "repo" / "build")
    (top / "repo" / "build").symlink_to(top / "elsewhere")
    folders, problems = verify(top / "REPO" / "build" / "classes")
    assert folders == [] and problems and "build" in problems[0]


def test_links_that_stay_outside_the_working_folder_are_followed(walk):
    top, verify = walk
    (top / "linkdir").symlink_to(top / "out" / "real")
    (top / "rel").symlink_to(Path("out") / "real")
    expected = ([top / "out" / "real" / "classes"], [])
    assert verify(top / "linkdir" / "classes") == expected  # an absolute target
    assert verify(top / "rel" / "classes") == expected  # a relative target
    (top / "out" / "up").symlink_to(Path("..") / "out" / "real")
    assert verify(top / "out" / "up" / "classes") == expected  # a target with `..`


def test_a_link_as_the_last_component_is_refused(walk):
    top, verify = walk
    (top / "out" / "last").symlink_to(top / "out" / "real" / "classes")
    assert verify(top / "out" / "last")[0] == []


def test_a_link_loop_is_refused_without_hanging(walk):
    top, verify = walk
    (top / "a").symlink_to(top / "b")
    (top / "b").symlink_to(top / "a")
    started = time.monotonic()
    folders, problems = verify(top / "a" / "classes")
    assert folders == [] and problems
    assert time.monotonic() - started < 5


@pytest.mark.docker
def test_req091_classes_link_to_a_replaced_folder_is_refused_through_the_cli(tmp_path):
    repo = repo_with(tmp_path)
    top = tmp_path.resolve()
    shutil.copytree(CLASSES, repo / "build" / "classes")
    (top / "alias_build").symlink_to(repo.resolve() / "build")
    elsewhere = top / "elsewhere"
    shutil.copytree(CLASSES, elsewhere / "classes")
    swap = f'rm -rf build && ln -s "{elsewhere}" build'
    result = evaluate(repo, tmp_path, {"runs": [run(BOTH, shell=swap)]},
                      "--classes", str(top / "alias_build" / "classes"))
    assert result.code == 2, result.stdout
    assert any("build" in problem and "링크" in problem for problem in result.data["problems"])
    assert result.data["coverage"]["line_pct"] is None


# ----- the direct branch (inside the sandbox image) -----

def fake_java(directory: Path, body: str) -> None:
    directory.mkdir(exist_ok=True)
    program = directory / "java"
    program.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    program.chmod(0o755)


@pytest.fixture
def direct_tool(tmp_path, monkeypatch):
    """A `Jacoco` on its direct path with a stand-in `java` and JAR; `body` is what the stand-in does."""
    jar = tmp_path / "jacococli.jar"
    jar.write_bytes(b"")
    monkeypatch.setattr(jacoco, "JACOCO_JAR", str(jar))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")

    def make(body: str):
        fake_java(tmp_path / "bin", body)
        return jacoco.Jacoco(None, tmp_path / "root")

    return make


def tool_temp_entries() -> set[str]:
    import tempfile
    return {name for name in os.listdir(tempfile.gettempdir()) if name.startswith(("bbtg-eval-jacoco-", "tmp."))}


def test_a_killed_direct_call_leaves_no_scratch_folder(direct_tool, monkeypatch):
    tool = direct_tool("sleep 30\n")
    monkeypatch.setattr(jacoco, "JACOCO_BUDGET_S", 1)
    before = tool_temp_entries()
    with pytest.raises(ToolError, match="예산"):
        tool.inspect(FIXTURE, [ONE_EXEC], [], [])
    assert tool_temp_entries() - before == set()


EXECINFO_ONE_SECTION = 'if [ "$3" = execinfo ] || [ "$2" = execinfo ]; then echo "CLASS ID         HITS/PROBES   CLASS NAME"; exit 0; fi\n'


def test_a_report_file_beyond_the_output_limit_is_an_error(direct_tool):
    tool = direct_tool(EXECINFO_ONE_SECTION + 'for last; do :; done; head -c 40000000 /dev/zero >"$last"\n')
    with pytest.raises(ToolError, match="종료 코드"):
        tool.inspect(FIXTURE, [ONE_EXEC], [[0]], [CLASSES])


def test_what_the_script_leaves_in_the_output_folder_is_bounded_in_total(direct_tool):
    tool = direct_tool(EXECINFO_ONE_SECTION + "head -c 30000000 /dev/zero\n")  # into each report's log
    with pytest.raises(ToolError, match="256MiB"):
        tool.inspect(FIXTURE, [ONE_EXEC], [[0]] * 10, [CLASSES])


CSV_HEADER = ("GROUP,PACKAGE,CLASS,INSTRUCTION_MISSED,INSTRUCTION_COVERED,BRANCH_MISSED,BRANCH_COVERED,"
              "LINE_MISSED,LINE_COVERED,COMPLEXITY_MISSED,COMPLEXITY_COVERED,METHOD_MISSED,METHOD_COVERED")


def writing_csv(rows: str) -> str:
    return EXECINFO_ONE_SECTION + f'for last; do :; done; {{ echo "{CSV_HEADER}"; {rows}; }} >"$last"\n'


def test_many_large_reports_do_not_hit_the_total_limit_because_only_sums_stay(direct_tool):
    tool = direct_tool(writing_csv("yes 'g,p,C,0,0,0,0,1,2,0,0,0,0' | head -n 1000000"))
    inspection = tool.inspect(FIXTURE, [ONE_EXEC], [[0]] * 10, [CLASSES])  # ten CSVs of 28 MB each
    assert inspection.lines == [jacoco.LineCounts(covered=2_000_000, missed=1_000_000)] * 10


def test_line_sums_are_taken_from_the_columns_named_in_the_header(direct_tool):
    tool = direct_tool(writing_csv("echo 'g,p,A,0,0,0,0,3,4,0,0,0,0'; echo 'g,p,D,0,0,0,0,5,6,0,0,0,0'"))
    assert tool.inspect(FIXTURE, [ONE_EXEC], [[0]], [CLASSES]).lines == [jacoco.LineCounts(covered=10, missed=8)]


@pytest.mark.parametrize("row, message", [("echo 'g,p,C,0,0,0,0,x,2,0,0,0,0'", "숫자가 아니거나"),
                                          ("echo 'g,p,C,0,0,0,0,1,2'", "숫자가 아니거나"),
                                          ("echo 'g,p,C,0,0,0,0,1234567890123,2,0,0,0,0'", "숫자가 아니거나"),
                                          # a quoted class column with a line break, then forged numeric columns
                                          ("printf 'g,p,\"A\\n,0,0,0,0,9,9,0,0,0,0\",0,0,0,0,1,2,0,0,0,0\\n'", "숫자가 아니거나"),
                                          ("echo 'g,p,\"A,B\",0,0,0,0,3,4,0,0,0,0'", "숫자가 아니거나"),
                                          ("echo 'g,p,A,B,0,0,0,0,3,4,0,0,0,0'", "숫자가 아니거나")])
def test_a_malformed_csv_row_is_an_error(direct_tool, row, message):
    tool = direct_tool(writing_csv(row))
    with pytest.raises(ToolError, match=message):
        tool.inspect(FIXTURE, [ONE_EXEC], [[0]], [CLASSES])


@pytest.mark.parametrize("body", [': >"$last"', f'echo "{CSV_HEADER}" >"$last"'])
def test_an_empty_report_is_called_empty(direct_tool, body):
    tool = direct_tool(EXECINFO_ONE_SECTION + f'for last; do :; done; {body}\n')
    with pytest.raises(ToolError, match="비어 있다"):
        tool.inspect(FIXTURE, [ONE_EXEC], [[0]], [CLASSES])


def test_a_csv_without_the_line_columns_is_an_error(direct_tool):
    tool = direct_tool(EXECINFO_ONE_SECTION + 'for last; do :; done; echo "GROUP,PACKAGE,CLASS" >"$last"\n')
    with pytest.raises(ToolError, match="LINE_COVERED"):
        tool.inspect(FIXTURE, [ONE_EXEC], [[0]], [CLASSES])


def test_a_failing_du_is_reported_as_such_not_as_too_much_output(direct_tool, tmp_path):
    tool = direct_tool(writing_csv("echo 'g,p,C,0,0,0,0,1,2,0,0,0,0'"))
    fake_du = tmp_path / "bin" / "du"
    fake_du.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake_du.chmod(0o755)
    with pytest.raises(ToolError, match="크기를 알 수 없다"):
        tool.inspect(FIXTURE, [ONE_EXEC], [[0]], [CLASSES])


# --- the JaCoCo container is removed until none is left (REQ-091), with a stand-in `docker` (no Docker) ---------

def stand_in_docker(tmp_path: Path, monkeypatch, *, run: str, listed: str) -> Path:
    """A `docker` on PATH: `run` does `run`; `ps` prints what the shell snippet `listed` prints (it sees the number of
    the look in $look and whether `rm` was called in $removed); every call is logged to calls.log."""
    folder = tmp_path / "docker-bin"
    folder.mkdir()
    state = tmp_path / "docker-state"
    state.mkdir()
    script = folder / "docker"
    script.write_text(
        "#!/bin/bash\n"
        f"state={state}\n"
        'printf "%s\\n" "$1" >> "$state/calls.log"\n'
        'case "$1" in\n'
        f'  run) {run} ;;\n'
        '  ps) look=$(( $(cat "$state/looks" 2>/dev/null || echo 0) + 1 )); echo "$look" > "$state/looks"\n'
        '      removed=$([ -e "$state/removed" ] && echo yes || echo no)\n'
        f'      {listed}; exit 0 ;;\n'
        '  rm) touch "$state/removed" ;;\n'
        'esac\n', encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return state


def calls_of(state: Path) -> list[str]:
    return (state / "calls.log").read_text().split()


def run_jacoco_container(tmp_path: Path, timeout: float) -> None:
    (tmp_path / "cov").mkdir(exist_ok=True)
    (tmp_path / "out").mkdir(exist_ok=True)
    jacoco.Jacoco("stand-in-image", tmp_path)._run_in_container(tmp_path / "cov", tmp_path / "out", [], [], [],
                                                                timeout)


def test_req091_a_container_that_appears_after_the_client_was_ended_is_removed(tmp_path, monkeypatch):
    # the client is ended by the time limit; the daemon's container shows up only on the second look
    state = stand_in_docker(tmp_path, monkeypatch, run="sleep 30",
                            listed='[ "$look" -ge 2 ] && [ "$removed" = no ] && echo late-container')
    started = time.monotonic()
    with pytest.raises(ToolError, match="끝나지 않았다") as raised:
        run_jacoco_container(tmp_path, timeout=0.5)
    assert "지우지 못했다" not in str(raised.value)   # it was removed: nothing is reported left
    calls = calls_of(state)
    assert calls.count("rm") == 1 and calls.index("rm") > calls.index("ps")
    # after the removal the list stayed empty over the settle time
    assert time.monotonic() - started >= 0.5 + jacoco_selection().REMOVAL_SETTLE_S


def jacoco_selection():
    from evaluator import selection

    return selection


@pytest.mark.parametrize("client", ["ended", "returned"])
def test_req091_a_container_that_never_goes_away_fails_the_evaluation_and_is_named(tmp_path, monkeypatch, client):
    selection = jacoco_selection()
    monkeypatch.setattr(selection, "REMOVAL_DEADLINE_S", 1.5)
    monkeypatch.setattr(selection, "REMOVAL_SETTLE_S", 0.3)
    monkeypatch.setattr(selection, "REMOVAL_LOOK_INTERVAL_S", 0.1)
    stand_in_docker(tmp_path, monkeypatch, run="sleep 30" if client == "ended" else "exit 0",
                    listed="echo stuck-container")
    with pytest.raises(ToolError, match="stuck-container") as raised:
        run_jacoco_container(tmp_path, timeout=0.5)
    assert "지우지 못했다" in str(raised.value)
    if client == "ended":
        assert "끝나지 않았다" in str(raised.value)   # the time limit is still told


def test_req091_a_normal_end_looks_once_and_does_not_wait(tmp_path, monkeypatch):
    state = stand_in_docker(tmp_path, monkeypatch, run="exit 0", listed="true")
    started = time.monotonic()
    run_jacoco_container(tmp_path, timeout=30)
    assert calls_of(state) == ["run", "ps"]
    assert time.monotonic() - started < jacoco_selection().REMOVAL_LOOK_INTERVAL_S + 1.0


def test_req091_the_git_container_of_base_is_removed_after_its_client_was_ended(tmp_path, monkeypatch):
    selection = jacoco_selection()
    monkeypatch.setattr(selection, "GIT_TIMEOUT_SECONDS", 0.5)
    state = stand_in_docker(tmp_path, monkeypatch, run="sleep 30",
                            listed='[ "$look" -ge 2 ] && [ "$removed" = no ] && echo late-git-container')
    (tmp_path / "work").mkdir()
    with pytest.raises(selection.SelectionError, match="끝나지 않았다") as raised:
        selection._base_facts_in_throwaway_container(tmp_path / "work", "HEAD")
    assert "지우지 못했다" not in str(raised.value)
    assert calls_of(state).count("rm") == 1


def short_removal(monkeypatch) -> None:
    selection = jacoco_selection()
    monkeypatch.setattr(selection, "REMOVAL_DEADLINE_S", 1.0)
    monkeypatch.setattr(selection, "REMOVAL_SETTLE_S", 0.3)
    monkeypatch.setattr(selection, "REMOVAL_LOOK_INTERVAL_S", 0.1)


@pytest.mark.parametrize("raised", [KeyboardInterrupt, ValueError], ids=["interruption", "unexpected-exception"])
def test_req091_a_container_that_stays_after_an_interruption_is_named_in_the_result(tmp_path, monkeypatch, raised):
    """The name reaches the result's problem, not only a note of the exception (cli.main's two last branches)."""
    from evaluator import cli

    short_removal(monkeypatch)
    stand_in_docker(tmp_path, monkeypatch, run="exit 0", listed="echo stuck-container")

    def ended(argv, environment, timeout):   # the client is ended while the daemon has made the container
        raise raised("ended")

    monkeypatch.setattr(jacoco, "_run_process", ended)
    monkeypatch.setattr(cli, "evaluate", lambda args: run_jacoco_container(tmp_path, timeout=30))
    json_path = tmp_path / "result.json"
    code = cli.main(["full", "--files", "x.java", "--rules", str(rules(tmp_path)), "--command", "true",
                     "--json", str(json_path)])
    result = json.loads(json_path.read_text(encoding="utf-8"))
    assert code == 2 and result["verdict"] == "not_evaluated"
    [problem] = result["problems"]
    assert "stuck-container" in problem and "지우지 못했다" in problem, problem
    assert ("중단되었다" if raised is KeyboardInterrupt else "ValueError") in problem


def test_req091_at_the_deadline_only_what_a_look_after_the_last_removal_lists_is_reported(tmp_path, monkeypatch):
    selection = jacoco_selection()
    short_removal(monkeypatch)
    # a container keeps appearing until just before the deadline; the last removal works
    state = stand_in_docker(tmp_path, monkeypatch, run="exit 0",
                            listed='[ ! -e "$state/stop" ] && echo appearing-container')

    original = selection._remove_listed

    def remove(ids, deadline):
        original(ids, deadline)
        if time.monotonic() >= deadline - 0.15:   # the removal at the deadline: nothing appears any more
            (state / "stop").touch()

    monkeypatch.setattr(selection, "_remove_listed", remove)
    assert selection.remove_containers("bbtg-eval-tool=x", client_ended=True) == []
    # and one that is still there after the last removal is reported
    (state / "stop").unlink()
    monkeypatch.setattr(selection, "_remove_listed", original)
    assert selection.remove_containers("bbtg-eval-tool=x", client_ended=True) == ["appearing-container"]


# ----- pjacoco's sidecar for a result file without execution data -----

EMPTY_SIDECAR = {"testId": "t", "classCount": 0, "recordedProbes": 0, "keySource": "control,header"}


REST_SOURCE = case_source().replace('@Tag("event-message")', '@Tag("rest-api")')


def sidecar_check(tmp_path: Path, sidecar, name: str = ONE_EXEC.replace(".exec", ".json"), source: str = REST_SOURCE):
    repo = repo_with(tmp_path, source)
    plant(repo, {ONE_EXEC: "empty.exec", TWO_EXEC: TWO_EXEC})
    folder = repo / ".bbtg-eval" / "coverage" / "run"
    if isinstance(sidecar, (dict, list)):
        (folder / name).write_text(json.dumps(sidecar), encoding="utf-8")
    elif sidecar is not None:
        sidecar(folder / name)
    entries = {ONE_EXEC: 0, TWO_EXEC: 1}
    stub = {"inspect": lambda folder, names, jobs, classes: Inspection([entries[name] for name in names], [])}
    return unit_check(tmp_path, repo, stub)


def test_req226_a_measured_test_that_reached_no_instrumented_code_is_not_a_finding(tmp_path):
    findings, block, problems = sidecar_check(tmp_path, EMPTY_SIDECAR)
    assert findings == [] and problems == []
    assert block["cases"][ONE] == {"present": True, "files": 1, "line_pct": None, "measured_empty": True}
    assert "measured_empty" not in block["cases"][TWO]


@pytest.mark.parametrize(
    "source",
    [case_source(), REST_SOURCE.replace("    @Test\n        void one()", '    @Test\n        @Tag("event-message")\n        void one()'),
     case_source().replace('@Tag("event-message")', "")],
    ids=["event-test", "rest-class-with-an-event-method", "untagged-test"],
)
def test_req226_only_a_rest_api_test_passes_as_measured_and_empty(tmp_path, source):
    findings, block, _problems = sidecar_check(tmp_path, EMPTY_SIDECAR, source=source)
    [finding] = findings
    assert "실행 기록이 없는 결과 파일" in finding.message and "rest-api" in finding.message
    assert "measured_empty" not in block["cases"][ONE]


def test_req227_lost_coverage_is_a_finding_that_names_the_dropped_probes(tmp_path):
    findings, block, _problems = sidecar_check(tmp_path, {**EMPTY_SIDECAR, "droppedProbes": 4})
    [finding] = findings
    assert "커버리지를 잃은 결과 파일" in finding.message and "droppedProbes 4" in finding.message
    assert block["cases"][ONE]["present"] is False and block["cases"][ONE]["dropped_probes"] == 4


def _link_to(target: dict):
    def write(path: Path) -> None:
        real = path.parent.parent / "outside.json"
        real.write_text(json.dumps(target), encoding="utf-8")
        path.symlink_to(real)
    return write


@pytest.mark.parametrize(
    "sidecar",
    [None, [], {"recordedProbes": 0, "keySource": "control,header"}, {"classCount": 0, "keySource": "control,header"},
     {**EMPTY_SIDECAR, "keySource": "control"}, {"classCount": 0, "recordedProbes": 0},
     {**EMPTY_SIDECAR, "droppedProbes": 2 ** 63}, {**EMPTY_SIDECAR, "classCount": 1}, {**EMPTY_SIDECAR, "recordedProbes": 3},
     {**EMPTY_SIDECAR, "droppedProbes": "0"}, {**EMPTY_SIDECAR, "classCount": False},
     {**EMPTY_SIDECAR, "droppedProbes": -1}, lambda path: path.write_text("{not json", encoding="utf-8"),
     lambda path: path.write_text(json.dumps({**EMPTY_SIDECAR, "pad": "x" * coverage.MAX_SIDECAR_BYTES})),
     _link_to(EMPTY_SIDECAR), lambda path: path.mkdir()],
    ids=["no-sidecar", "not-an-object", "no-class-count", "no-recorded-probes", "no-linked-request", "no-key-source",
         "count-beyond-a-long", "classes-recorded", "probes-recorded", "text-number",
         "boolean-number", "negative-number", "not-json", "too-large", "a-link", "a-folder"],
)
def test_req226_without_a_sidecar_that_says_so_an_empty_result_file_stays_a_finding(tmp_path, sidecar):
    findings, _block, _problems = sidecar_check(tmp_path, sidecar)
    [finding] = findings
    assert "실행 기록이 없는 결과 파일" in finding.message


def test_req226_a_file_of_zero_bytes_stays_a_finding_whatever_the_sidecar_says(tmp_path):
    repo = repo_with(tmp_path, REST_SOURCE)
    plant(repo, {TWO_EXEC: TWO_EXEC})
    folder = repo / ".bbtg-eval" / "coverage" / "run"
    (folder / ONE_EXEC).write_bytes(b"")
    (folder / ONE_EXEC.replace(".exec", ".json")).write_text(json.dumps(EMPTY_SIDECAR), encoding="utf-8")
    findings, _block, _problems = unit_check(
        tmp_path, repo, {"inspect": lambda folder, names, jobs, classes: Inspection([1], [])})
    [finding] = findings
    assert "0바이트" in finding.message


def test_req226_the_sidecar_of_an_invocation_file_has_the_invocation_in_its_name(tmp_path):
    repo = repo_with(tmp_path, REST_SOURCE)
    first, second = f"{ONE}[1].exec", f"{ONE}[2].exec"
    plant(repo, {first: "empty.exec", second: "empty.exec", TWO_EXEC: TWO_EXEC})
    folder = repo / ".bbtg-eval" / "coverage" / "run"
    (folder / f"{ONE}[1].json").write_text(json.dumps(EMPTY_SIDECAR), encoding="utf-8")
    (folder / f"{ONE}.json").write_text(json.dumps(EMPTY_SIDECAR), encoding="utf-8")  # not the sidecar of [2]
    entries = {first: 0, second: 0, TWO_EXEC: 1}
    stub = {"inspect": lambda folder, names, jobs, classes: Inspection([entries[name] for name in names], [])}
    findings, block, _problems = unit_check(tmp_path, repo, stub)
    [finding] = findings
    assert "[2].exec" in finding.message and "[1].exec" not in finding.message
    assert block["cases"][ONE]["present"] is False and "measured_empty" not in block["cases"][ONE]


def test_req227_dropped_probes_of_a_case_with_execution_data_are_reported_not_a_finding(tmp_path):
    repo = repo_with(tmp_path, REST_SOURCE)
    plant(repo, {ONE_EXEC: ONE_EXEC, TWO_EXEC: TWO_EXEC})
    folder = repo / ".bbtg-eval" / "coverage" / "run"
    (folder / ONE_EXEC.replace(".exec", ".json")).write_text(
        json.dumps({"classCount": 1, "recordedProbes": 5, "droppedProbes": 7, "keySource": "control,header"}))
    findings, block, _problems = unit_check(
        tmp_path, repo, {"inspect": lambda folder, names, jobs, classes: Inspection([1, 1], [])})
    assert findings == []
    assert block["cases"][ONE]["dropped_probes"] == 7 and "dropped_probes" not in block["cases"][TWO]


BASE_SOURCE = """
    package fixture;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    %s
    abstract class Base {
        @Test
        void one() {}
    }
"""
CHILD_SOURCE = """
    package fixture;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    %s
    class CaseIT extends Base {
        @Test
        void two() {}
    }
"""


@pytest.mark.parametrize(
    "base_tag, child_tag, passes",
    [('@Tag("rest-api")', '@Tag("rest-api")', True), ('@Tag("rest-api")', "", True), ("", '@Tag("rest-api")', True),
     ('@Tag("event-message")', '@Tag("rest-api")', False), ('@Tag("rest-api")', '@Tag("event-message")', False), ("", "", False)],
    ids=["both-rest", "base-rest", "child-rest", "base-event", "child-event", "untagged"],
)
def test_req226_an_inherited_test_is_a_rest_test_by_the_tags_it_inherits(tmp_path, base_tag, child_tag, passes):
    repo = repo_with(tmp_path, CHILD_SOURCE % child_tag)
    java(repo, "src/test/java/fixture/Base.java", BASE_SOURCE % base_tag)
    plant(repo, {ONE_EXEC: "empty.exec", TWO_EXEC: TWO_EXEC})
    folder = repo / ".bbtg-eval" / "coverage" / "run"
    (folder / ONE_EXEC.replace(".exec", ".json")).write_text(json.dumps(EMPTY_SIDECAR), encoding="utf-8")
    entries = {ONE_EXEC: 0, TWO_EXEC: 1}
    stub = {"inspect": lambda folder, names, jobs, classes: Inspection([entries[name] for name in names], [])}
    findings, block, _problems = unit_check(tmp_path, repo, stub)
    assert (findings == []) is passes
    assert block["cases"][ONE].get("measured_empty", False) is passes


def test_req226_an_overload_that_is_an_event_test_takes_the_pass_away(tmp_path):
    source = REST_SOURCE.replace("    @Test\n        void two()", """    @org.junit.jupiter.params.ParameterizedTest
        @Tag("event-message")
        void one(int value) {}

        @Test
        void two()""")
    findings, block, _problems = sidecar_check(tmp_path, EMPTY_SIDECAR, source=source)
    [finding] = findings
    assert "실행 기록이 없는 결과 파일" in finding.message
    assert "measured_empty" not in block["cases"][ONE]


def test_a_folder_named_like_a_sidecar_leaks_no_descriptor(tmp_path):
    folder = tmp_path / "coverage"
    folder.mkdir()
    (folder / "a.json").mkdir()
    before = len(os.listdir("/dev/fd"))
    for _attempt in range(50):
        assert coverage._sidecar(folder, "a.exec") is None
    assert len(os.listdir("/dev/fd")) == before


@pytest.mark.parametrize("selected", [True, False], ids=["base-among-the-files", "base-read-from-the-folder"])
def test_req226_a_superclass_outside_the_test_files_is_found_or_the_pass_is_not_given(tmp_path, selected):
    """`unit_check` selects src/test/java only: a base elsewhere is read from the folder through the import."""
    repo = repo_with(tmp_path, (CHILD_SOURCE % "").replace("import org.junit.jupiter.api.Tag;",
                                                          "import org.junit.jupiter.api.Tag;\nimport shared.Base;"))
    base = (BASE_SOURCE % '@Tag("rest-api")').replace("package fixture;", "package shared;").replace(
        "abstract class Base", "public abstract class Base")
    java(repo, ("src/test/java" if selected else "src/shared/java") + "/shared/Base.java", base)
    plant(repo, {ONE_EXEC: "empty.exec", TWO_EXEC: TWO_EXEC})
    folder = repo / ".bbtg-eval" / "coverage" / "run"
    (folder / ONE_EXEC.replace(".exec", ".json")).write_text(json.dumps(EMPTY_SIDECAR), encoding="utf-8")
    entries = {ONE_EXEC: 0, TWO_EXEC: 1}
    stub = {"inspect": lambda folder, names, jobs, classes: Inspection([entries[name] for name in names], [])}
    findings, block, _problems = unit_check(tmp_path, repo, stub)
    assert (findings == []) is selected  # a base in another source root is not found: no pass
    assert block["cases"][ONE].get("measured_empty", False) is selected


def test_req226_a_nested_class_takes_the_tags_of_the_class_around_it(tmp_path):
    source = """
        package fixture;

        import org.junit.jupiter.api.Nested;
        import org.junit.jupiter.api.Tag;
        import org.junit.jupiter.api.Test;

        @Tag("event-message")
        class CaseIT {
            @Test
            void two() {}

            @Nested
            @Tag("rest-api")
            class Inner {
                @Test
                void one() {}
            }
        }
    """
    repo = repo_with(tmp_path, source)
    inner = "fixture.CaseIT$Inner#one"
    folder = repo / ".bbtg-eval" / "coverage" / "run"
    plant(repo, {f"{inner}.exec": "empty.exec"})
    (folder / f"{inner}.json").write_text(json.dumps(EMPTY_SIDECAR), encoding="utf-8")
    selection = select(repo.resolve(), [TEST_GLOB], None)
    assert inner not in coverage._rest_cases(selection, repo.resolve())


def test_req227_dropped_probes_are_summed_over_the_files_of_a_case_and_data_takes_measured_empty_away(tmp_path):
    repo = repo_with(tmp_path, REST_SOURCE)
    first, second = f"{ONE}[1].exec", f"{ONE}[2].exec"
    plant(repo, {first: ONE_EXEC, second: "empty.exec", TWO_EXEC: TWO_EXEC})
    folder = repo / ".bbtg-eval" / "coverage" / "run"
    (folder / f"{ONE}[1].json").write_text(json.dumps(
        {"classCount": 1, "recordedProbes": 5, "droppedProbes": 2, "keySource": "control,header"}))
    (folder / f"{ONE}[2].json").write_text(json.dumps(EMPTY_SIDECAR))
    entries = {first: 1, second: 0, TWO_EXEC: 1}
    stub = {"inspect": lambda folder, names, jobs, classes: Inspection([entries[name] for name in names], [])}
    findings, block, _problems = unit_check(tmp_path, repo, stub)
    assert findings == []
    assert block["cases"][ONE]["dropped_probes"] == 2 and "measured_empty" not in block["cases"][ONE]


@pytest.mark.parametrize("sidecar", [{**EMPTY_SIDECAR, "keySource": "control"}, {"classCount": 0, "recordedProbes": 0}],
                         ids=["control-only", "no-key-source"])
def test_req226_a_test_whose_identifier_never_reached_the_target_is_told_so(tmp_path, sidecar):
    [finding] = sidecar_check(tmp_path, sidecar)[0]
    assert "keySource" in finding.message


def rest_cases_of(repo: Path, *files: str) -> set[str]:
    root = repo.resolve()
    return coverage._rest_cases(select(root, list(files), None), root)


def test_req226_two_classes_that_extend_one_base_outside_the_chosen_files(tmp_path):
    repo = repo_with(tmp_path, CHILD_SOURCE % "")
    java(repo, "src/test/java/fixture/OtherIT.java", (CHILD_SOURCE % "").replace("CaseIT", "OtherIT"))
    java(repo, "src/test/java/fixture/Base.java", BASE_SOURCE % '@Tag("rest-api")')
    cases = rest_cases_of(repo, "src/test/java/fixture/CaseIT.java", "src/test/java/fixture/OtherIT.java")
    assert {ONE, TWO, "fixture.OtherIT#one", "fixture.OtherIT#two"} <= cases


def test_req226_a_base_of_the_same_name_in_another_package_is_not_taken_for_the_imported_one(tmp_path):
    child = (CHILD_SOURCE % "").replace("import org.junit.jupiter.api.Tag;",
                                        "import org.junit.jupiter.api.Tag;\nimport other.Base;")
    repo = repo_with(tmp_path, child)
    java(repo, "src/test/java/fixture/Base.java", BASE_SOURCE % '@Tag("rest-api")')  # same package, not the import
    assert rest_cases_of(repo, TEST_GLOB) & {ONE, TWO} == set()
    java(repo, "src/test/java/other/Base.java", (BASE_SOURCE % '@Tag("rest-api")').replace(
        "package fixture;", "package other;").replace("abstract class Base", "public abstract class Base"))
    assert {ONE, TWO} <= rest_cases_of(repo, TEST_GLOB)


def test_req226_a_nested_class_takes_the_tags_the_class_around_it_inherits(tmp_path):
    source = """
        package fixture;

        import org.junit.jupiter.api.Nested;
        import org.junit.jupiter.api.Tag;
        import org.junit.jupiter.api.Test;

        @Tag("rest-api")
        class CaseIT extends Base {
            @Nested
            class Inner {
                @Test
                void works() {}
            }
        }
    """
    repo = repo_with(tmp_path, source)
    inner = "fixture.CaseIT$Inner#works"
    assert inner not in rest_cases_of(repo, TEST_GLOB)  # the base is not found
    java(repo, "src/test/java/fixture/Base.java", BASE_SOURCE % '@Tag("event-message")')
    assert inner not in rest_cases_of(repo, TEST_GLOB)
    java(repo, "src/test/java/fixture/Base.java", BASE_SOURCE % "")
    assert inner in rest_cases_of(repo, TEST_GLOB)


def test_req226_a_file_that_was_not_read_completely_gives_no_pass(tmp_path):
    repo = repo_with(tmp_path, REST_SOURCE.replace("void two() {}", "void two() { int = ; }"))
    assert rest_cases_of(repo, TEST_GLOB) == set()


# ----- class folders of several services -----

def second_service(folder: Path) -> Path:
    """Another service's class folder: `fixture.B` as it is, and a `fixture.A` of the same name whose bytes
    differ (its SourceFile attribute), as two services of one repository have."""
    (folder / "fixture").mkdir(parents=True)
    (folder / "fixture" / "B.class").write_bytes((CLASSES / "fixture" / "B.class").read_bytes())
    own = (CLASSES / "fixture" / "A.class").read_bytes()
    other = own.replace(b"A.java", b"Z.java")
    assert other != own
    (folder / "fixture" / "A.class").write_bytes(other)
    return folder


@pytest.mark.docker
def test_req228_class_folders_with_different_classes_of_one_name_are_reported_together(tmp_path):
    tool = jacoco.Jacoco.prepare(tmp_path / "evaluated")
    other = second_service(tmp_path / "service-two")
    inspection = tool.inspect(FIXTURE, [ONE_EXEC, TWO_EXEC, "empty.exec"], [[0, 1], [0], [2]], [CLASSES, other])
    # A 6 and B 7 lines in the first folder; of the second only its own A (6 lines, never run) is added:
    # 19 lines in every job, also in the one where neither A ran
    assert inspection.lines == [LineCounts(11, 8), LineCounts(3, 16), LineCounts(0, 19)]


@pytest.mark.docker
def test_req228_different_classes_of_one_name_inside_one_folder_say_what_to_do(tmp_path):
    tool = jacoco.Jacoco.prepare(tmp_path / "evaluated")
    services = tmp_path / "services"
    shutil.copytree(CLASSES, services / "one")
    second_service(services / "two")
    with pytest.raises(ToolError, match="different class with same name") as error:
        tool.inspect(FIXTURE, [ONE_EXEC], [[0]], [services])
    assert "서비스마다 클래스 폴더를 따로" in str(error.value)
    assert "[INFO]" not in str(error.value)


def test_req228_a_failed_report_names_its_cause_and_not_its_progress_lines():
    log = ("[INFO] Loading execution data file /cov/./a.exec.\n" * 50
           + "Exception in thread \"main\" java.io.IOException: Error while analyzing A.class.\n"
           + "\tat org.jacoco.Foo.bar(Foo.java:1)\n"
           + "Caused by: java.lang.IllegalStateException: Can't add different class with same name: fixture/A\n"
           + "\t... 11 more\n")
    cause = jacoco._cause(log)
    assert cause.startswith("Exception in thread") and "Can't add different class with same name: fixture/A" in cause
    assert "[INFO]" not in cause and "Foo.java" not in cause
    assert jacoco._cause("[INFO] only progress") == "[INFO] only progress"
    assert jacoco._cause("Error while analyzing \x1b[31mA.class") == "Error while analyzing \\x1b[31mA.class"


FAKE_JAVA_BY_FOLDER = """
case "$*" in
  *execinfo*) for name in "$@"; do case "$name" in ./*) echo "CLASS ID         HITS/PROBES   CLASS NAME";; esac; done; exit 0;;
esac
folders=0; csv=
while [ "$#" -gt 0 ]; do
  case "$1" in --classfiles) folders=$((folders + 1)); folder=$2;; --csv) csv=$2;; esac
  shift
done
if [ "$folders" -gt 1 ]; then echo "java.lang.IllegalStateException: Can't add different class with same name: x"; exit 1; fi
%s
"""


def two_folders(tmp_path: Path) -> list[Path]:
    folders = [tmp_path / "one", tmp_path / "two"]
    for folder in folders:
        folder.mkdir()
        (folder / "X.class").write_text(folder.name)
    return folders


@pytest.mark.parametrize("fails_from_job", [0, 1], ids=["first-job", "later-job"])
def test_req228_a_folder_that_fails_on_its_own_is_the_cause_that_is_told(tmp_path, direct_tool, fails_from_job):
    count = tmp_path / "count"
    tool = direct_tool(FAKE_JAVA_BY_FOLDER % f"""
echo x >>'{count}'
if [ "$(wc -l <'{count}')" -gt {2 * fails_from_job} ]; then echo "java.io.IOException: broken $folder"; exit 1; fi
printf 'GROUP,LINE_MISSED,LINE_COVERED\\ng,1,2\\n' >"$csv"
""")
    with pytest.raises(ToolError, match="java.io.IOException: broken") as error:
        tool.inspect(tmp_path, ["a.exec", "b.exec"], [[0], [1]], two_folders(tmp_path))
    assert "same name" not in str(error.value)


def test_req228_a_malformed_report_of_the_second_folder_is_an_error(tmp_path, direct_tool):
    tool = direct_tool(FAKE_JAVA_BY_FOLDER % """
case "$csv" in *part-1.csv) row=g,1,2;; *) row=g,1;; esac
printf 'GROUP,LINE_MISSED,LINE_COVERED\\n%s\\n' "$row" >"$csv"
""")
    with pytest.raises(ToolError, match="열의 수가 다르다"):
        tool.inspect(tmp_path, ["a.exec"], [[0]], two_folders(tmp_path))


def test_req228_classes_given_several_times_are_all_kept():
    from evaluator.cli import parse_args
    args = parse_args(["full", "--files", "x", "--command", "true", "--classes", "a", "b", "--classes", "c"])
    assert args.classes == [Path("a"), Path("b"), Path("c")]


@pytest.mark.parametrize("kind", ["unreadable-folder", "dangling-link"])
def test_req228_a_class_folder_that_cannot_be_listed_completely_is_an_error(tmp_path, direct_tool, kind):
    """Both jobs: a listing that failed for the first one is not taken for a complete one by the second."""
    tool = direct_tool(FAKE_JAVA_BY_FOLDER % """printf 'GROUP,LINE_MISSED,LINE_COVERED\\ng,1,2\\n' >"$csv"\n""")
    folders = two_folders(tmp_path)
    inner = folders[1] / "inner"
    if kind == "dangling-link":
        inner.symlink_to(tmp_path / "nowhere")
    else:
        inner.mkdir()
        inner.chmod(0)
    try:
        for jobs in ([[0]], [[0], [1]]):
            with pytest.raises(ToolError, match="report가 종료 코드 1"):
                tool.inspect(tmp_path, ["a.exec", "b.exec"], jobs, folders)
    finally:
        if kind == "unreadable-folder":
            inner.chmod(0o700)


def test_req228_a_class_both_folders_hold_is_left_out_of_the_later_one(tmp_path, direct_tool):
    seen = tmp_path / "seen"
    tool = direct_tool(FAKE_JAVA_BY_FOLDER % f"""
(cd "$folder" && find . ! -type d | LC_ALL=C sort) >>'{seen}'; echo -- >>'{seen}'
printf 'GROUP,LINE_MISSED,LINE_COVERED\\ng,1,2\\n' >"$csv"
""")
    folders = two_folders(tmp_path)
    for folder in folders:
        (folder / "a b").mkdir()
        (folder / "a b" / "Shared$1.class").write_text("same bytes")
    assert tool.inspect(tmp_path, ["a.exec"], [[0]], folders).lines == [LineCounts(4, 2)]
    assert seen.read_text().split("--\n") == ["./X.class\n./a b/Shared$1.class\n", "./X.class\n", ""]
