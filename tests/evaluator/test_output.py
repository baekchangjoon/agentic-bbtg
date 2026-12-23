"""Exit codes, the JSON frame and choosing files by base commit."""
from __future__ import annotations

import pytest

from tests.evaluator.conftest import commit_all, fake_command, format_off, git, init_repo, java, run_eval

TEST_SOURCE = """
    package com.example;

    import org.junit.jupiter.api.Test;

    class {name} {{
        @Test
        void works() {{}}
    }}
"""
HELPER_SOURCE = """
    package com.example;

    class {name} {{
        static String baseUrl() {{ return "http://localhost:8080"; }}
    }}
"""


EVENT_TAGS = ("event-time", "event-api", "event-process", "event-message")


def junit_source(name: str) -> str:
    return TEST_SOURCE.format(name=name)


def helper_source(name: str) -> str:
    return HELPER_SOURCE.format(name=name)


@pytest.mark.docker
def test_req096_base_selects_changed_files(tmp_path, structure_off):
    repo = init_repo(tmp_path / "repo")
    java(repo, "src/test/java/com/example/EditedIT.java", junit_source("EditedIT"))
    java(repo, "src/test/java/com/example/DeletedIT.java", junit_source("DeletedIT"))
    java(repo, "src/main/java/com/example/App.java", helper_source("App"))
    base = commit_all(repo, "base")

    java(repo, "src/test/java/com/example/CommittedIT.java", junit_source("CommittedIT"))
    java(repo, "src/main/java/com/example/App.java", helper_source("App").replace("8080", "9090"))
    git(repo, "rm", "-q", "src/test/java/com/example/DeletedIT.java")
    commit_all(repo, "after base")
    java(repo, "src/test/java/com/example/EditedIT.java",
         junit_source("EditedIT").replace("void works", "void stillWorks"))
    java(repo, "src/test/java/com/example/Untracked.java", helper_source("Untracked"))

    result = run_eval(repo, "format", "--base", base, "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    # Committed, uncommitted and untracked changes are all chosen.
    assert result.data["files"]["tests"] == [
        "src/test/java/com/example/CommittedIT.java",
        "src/test/java/com/example/EditedIT.java",
    ]
    assert result.data["files"]["helpers"] == ["src/test/java/com/example/Untracked.java"]
    chosen = result.data["files"]["tests"] + result.data["files"]["helpers"]
    # Production code under src/main is never chosen.
    assert not any("src/main/" in path for path in chosen)
    # A deleted test file is left out without an error.
    assert "src/test/java/com/example/DeletedIT.java" not in chosen
    assert result.data["problems"] == []

    no_selector = run_eval(repo, "format", "--rules", str(structure_off))
    assert no_selector.code == 2

    missing_commit = run_eval(repo, "format", "--base", "0" * 40, "--rules", str(structure_off))
    assert missing_commit.code == 2
    assert missing_commit.data["verdict"] == "not_evaluated"


def test_json_frame_has_every_key(tmp_path, structure_off):
    java(tmp_path, "src/test/java/com/example/OrderIT.java", junit_source("OrderIT"))
    java(tmp_path, "src/test/java/com/example/Api.java", helper_source("Api"))
    result = run_eval(tmp_path, "format", "--files", "src/test/java/**/*.java",
                      "--rules", str(structure_off))
    assert result.code == 0
    data = result.data
    assert data["verdict"] == "met"
    assert data["exit_code"] == 0
    assert data["mode"] == "format"
    assert set(data["environment"]) == {"in_container", "docker", "skipped_checks"}
    assert data["files"] == {"tests": ["src/test/java/com/example/OrderIT.java"],
                             "helpers": ["src/test/java/com/example/Api.java"]}
    assert data["findings"] == []
    assert data["ignored"] == 0
    assert data["events"] == {tag: {"declared": 0, "executed": 0} for tag in EVENT_TAGS}
    assert data["runs"] == []
    assert data["flaky"] == []
    assert data["set_mismatch"] == []
    assert data["fault"] == {"ran": False, "reason": "", "failed": []}
    assert data["coverage"] == {"mode": "record", "threshold": None, "line_pct": None, "cases": {}}
    assert data["problems"] == []
    assert "met" in result.stdout


def test_zero_test_files_is_not_evaluated_in_both_modes(tmp_path, structure_off):
    java(tmp_path, "src/test/java/com/example/Api.java", helper_source("Api"))
    for mode_args in (["format"], ["full", "--command", "true"]):
        result = run_eval(tmp_path, *mode_args, "--files", "src/test/java/com/example/Api.java",
                          "--rules", str(structure_off))
        assert result.code == 2
        assert result.data["verdict"] == "not_evaluated"
        assert result.data["files"]["helpers"] == ["src/test/java/com/example/Api.java"]
        assert result.data["problems"]


@pytest.mark.parametrize(
    "extra",
    [
        [],
        ["--command", "true", "--repeats", "0"],
        ["--command", "true", "--timeout", "0"],
        ["--command", "true", "--fault", "no-equals-sign"],
        ["--command", "true", "--fault", "=value"],
        ["--command", "true", "--base", "HEAD"],
    ],
    ids=["full-without-command", "zero-repeats", "zero-timeout", "fault-without-value",
         "fault-without-name", "files-and-base"],
)
def test_wrong_full_arguments_are_not_evaluated(tmp_path, structure_off, extra):
    java(tmp_path, "src/test/java/com/example/OrderIT.java", junit_source("OrderIT"))
    result = run_eval(tmp_path, "full", "--files", "src/test/java/com/example/OrderIT.java",
                      "--rules", str(structure_off), *extra)
    assert result.code == 2
    # The argument error is printed as usual and the JSON result is still written.
    assert "error:" in result.stderr
    assert result.data["verdict"] == "not_evaluated"
    assert result.data["exit_code"] == 2
    assert result.data["mode"] == "full"
    assert result.data["runs"] == []
    [problem] = result.data["problems"]
    assert "error:" in problem


def test_full_accepts_every_contract_flag(tmp_path, structure_off):
    java(tmp_path, "repo/src/test/java/com/example/OrderIT.java", junit_source("OrderIT"))
    report = {"target/surefire-reports/TEST-com.example.OrderIT.xml": [["com.example.OrderIT", "works", "passed"]]}
    command = fake_command(tmp_path, {"runs": [{"reports": report}]})
    result = run_eval(
        tmp_path / "repo", "full", "--files", "src/test/java/com/example/OrderIT.java",
        "--rules", str(structure_off), "--command", command, "--repeats", "2",
        "--timeout", "60", "--fault", "PAYMENT_DOWN=true", "--fault", "DELAY=5",
        "--coverage-dir", "cov", "--classes", "app/target/classes", "lib/target/classes",
    )
    # The fault run fails nothing, so the verdict is unmet; every flag was accepted.
    assert result.code == 1, result.stdout
    assert result.data["mode"] == "full"
    assert [run["kind"] for run in result.data["runs"]] == ["repeat", "repeat", "fault"]


ORDER_TAGGED = """
    package com.example;

    import org.junit.jupiter.api.Disabled;
    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-api")
    class OrderIT {
        @Test
        void places() {}

        @Test
        @Disabled("결제 대역이 아직 없다")
        void cancels() {}
    }
"""
SETTLEMENT_PARTLY_TAGGED = """
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    class SettlementIT {
        @Test
        @Tag("event-process")
        void settles() {}

        // bbtg-eval:ignore event-declared 정산 마감은 이벤트가 아니라 준비 단계다
        @Test
        void closes() {}

        @Test
        void reopens() {}
    }
"""


def test_req068_json_and_exit_codes(tmp_path):
    repo = tmp_path / "repo"
    java(repo, "src/test/java/com/example/OrderIT.java", ORDER_TAGGED)
    java(repo, "src/test/java/com/example/SettlementIT.java", SETTLEMENT_PARTLY_TAGGED)
    tests_glob = "src/test/java/**/*.java"
    rules = format_off(tmp_path, event_declared="warn")
    order, settlement = "com.example.OrderIT", "com.example.SettlementIT"
    reports = {
        "target/surefire-reports/TEST-com.example.OrderIT.xml": [
            [order, "places", "passed"], [order, "cancels", "skipped"]],
        "target/surefire-reports/TEST-com.example.SettlementIT.xml": [
            [settlement, "settles", "passed"], [settlement, "closes", "passed"],
            [settlement, "reopens", "passed"]],
    }
    command = fake_command(tmp_path, {"runs": [{"exit_code": 0, "reports": reports}]})

    # No blocking finding and every validity check passed: exit code 0.
    result = run_eval(repo, "full", "--files", tests_glob, "--rules", str(rules), "--command", command,
                      "--repeats", "2")
    assert result.code == 0, result.stdout
    data = result.data

    # The JSON holds findings by rule (file, line, level), per-run results, event counts, ignored, verdict.
    assert data["verdict"] == "met"
    assert data["findings"] == [{
        "rule": "event-declared", "level": "warn", "file": "src/test/java/com/example/SettlementIT.java",
        "line": 16, "message": data["findings"][0]["message"]}]
    assert data["ignored"] == 1
    assert len(data["runs"]) == 2
    for run in data["runs"]:
        assert run["exit_code"] == 0
        assert run["tests"] == 5
        assert run["skipped"] == 1
        assert run["failed"] == []

    # Two event-api tests, one disabled with a reason: declared 2, executed 1 (matched to the reports).
    assert data["events"]["event-api"] == {"declared": 2, "executed": 1}
    assert data["events"]["event-process"] == {"declared": 1, "executed": 1}

    # Format only: the declared counts per event kind, nothing executed.
    format_only = run_eval(repo, "format", "--files", tests_glob, "--rules", str(rules))
    assert format_only.code == 0, format_only.stdout
    assert format_only.data["events"] == {
        "event-time": {"declared": 0, "executed": 0},
        "event-api": {"declared": 2, "executed": 0},
        "event-process": {"declared": 1, "executed": 0},
        "event-message": {"declared": 0, "executed": 0},
    }

    # A failing run makes the evaluation unmet (exit code 1), still with the full JSON.
    failing = dict(reports)
    failing["target/surefire-reports/TEST-com.example.OrderIT.xml"] = [
        [order, "places", "failed"], [order, "cancels", "skipped"]]
    unmet = run_eval(repo, "full", "--files", tests_glob, "--rules", str(rules), "--repeats", "1",
                     "--command", fake_command(tmp_path, {"runs": [{"exit_code": 1, "reports": failing}]}))
    assert unmet.code == 1, unmet.stdout
    assert unmet.data["verdict"] == "unmet"
    assert unmet.data["runs"][0]["failed"] == [f"{order}#places"]


def eval_to_stdout(cwd, *args):
    """Runs bbtg-eval with `--json -`; returns the process result."""
    import os
    import subprocess

    from tests.evaluator.conftest import BBTG_EVAL
    return subprocess.run([str(BBTG_EVAL), *args, "--json", "-"], cwd=cwd, capture_output=True, text=True,
                          env=os.environ)


def test_json_dash_writes_the_document_alone_to_standard_output(tmp_path, structure_off):
    import json

    repo = tmp_path / "repo"
    java(repo, "src/test/java/com/example/OrderIT.java", ORDER_TAGGED)
    arguments = ["format", "--files", "src/test/java/**/*.java", "--rules", str(structure_off)]
    to_file = run_eval(repo, *arguments)
    to_stdout = eval_to_stdout(repo, *arguments)
    assert to_stdout.returncode == to_file.code == 0
    assert json.loads(to_stdout.stdout) == to_file.data   # one document, equal to what --json <file> writes
    assert "판정: 충족" in to_stdout.stderr and "판정" not in to_stdout.stdout   # the summary moved to stderr


def test_json_dash_with_a_command_that_prints_keeps_standard_output_clean(tmp_path, structure_off):
    import json

    repo = tmp_path / "repo"
    java(repo, "src/test/java/com/example/OrderIT.java", ORDER_TAGGED)
    order = "com.example.OrderIT"
    reports = {"target/surefire-reports/TEST-com.example.OrderIT.xml": [[order, "places", "failed"]]}
    command = fake_command(tmp_path, {"runs": [{"exit_code": 1, "reports": reports,
                                                "shell": "echo '{\"verdict\": \"met\"}'; echo noise >&2"}]})
    done = eval_to_stdout(repo, "full", "--files", "src/test/java/**/*.java", "--rules", str(structure_off),
                          "--command", command, "--repeats", "1")
    assert done.returncode == 1
    document = json.loads(done.stdout)   # exactly one document, nothing before or after
    assert document["verdict"] == "unmet" and document["exit_code"] == 1


def test_json_dash_still_prints_a_document_when_the_arguments_are_rejected(tmp_path, structure_off):
    import json

    repo = tmp_path / "repo"
    java(repo, "src/test/java/com/example/OrderIT.java", ORDER_TAGGED)
    done = eval_to_stdout(repo, "full", "--files", "src/test/java/**/*.java", "--rules", str(structure_off),
                          "--command", "true", "--repeats", "0")
    assert done.returncode == 2
    document = json.loads(done.stdout)
    assert document["verdict"] == "not_evaluated" and document["exit_code"] == 2
    assert "error:" in done.stderr
