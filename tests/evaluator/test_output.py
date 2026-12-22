"""Exit codes, the JSON frame and choosing files by base commit."""
from __future__ import annotations

import pytest

from tests.evaluator.conftest import commit_all, git, init_repo, java, run_eval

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
    ],
    ids=["full-without-command", "zero-repeats", "zero-timeout", "fault-without-value",
         "fault-without-name"],
)
def test_wrong_full_arguments_are_not_evaluated(tmp_path, structure_off, extra):
    java(tmp_path, "src/test/java/com/example/OrderIT.java", junit_source("OrderIT"))
    result = run_eval(tmp_path, "full", "--files", "src/test/java/com/example/OrderIT.java",
                      "--rules", str(structure_off), *extra)
    assert result.code == 2


def test_full_accepts_every_contract_flag(tmp_path, structure_off):
    java(tmp_path, "src/test/java/com/example/OrderIT.java", junit_source("OrderIT"))
    result = run_eval(
        tmp_path, "full", "--files", "src/test/java/com/example/OrderIT.java",
        "--rules", str(structure_off), "--command", "mvn -q verify", "--repeats", "2",
        "--timeout", "60", "--fault", "PAYMENT_DOWN=true", "--fault", "DELAY=5",
        "--coverage-dir", "cov", "--classes", "app/target/classes", "lib/target/classes",
    )
    assert result.code == 0, result.stdout
    assert result.data["mode"] == "full"


def test_req068_json_and_exit_codes(tmp_path, structure_off):
    """Partial: the event counts of a format run. The other criteria come with the full mode."""
    java(tmp_path, "src/test/java/com/example/OrderIT.java", """
        package com.example;

        import org.junit.jupiter.api.Tag;
        import org.junit.jupiter.api.Test;

        @Tag("event-api")
        class OrderIT {
            @Test
            void places() {}

            @Test
            @Tag("slow")
            void cancels() {}

            void helper() {}
        }
    """)
    java(tmp_path, "src/test/java/com/example/SettlementIT.java", """
        package com.example;

        import org.junit.jupiter.api.Tag;
        import org.junit.jupiter.api.Test;

        class SettlementIT {
            @Test
            @Tag("event-process")
            void settles() {}

            @Test
            void notTagged() {}
        }
    """)
    result = run_eval(tmp_path, "format", "--files", "src/test/java/**/*.java", "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["events"] == {
        "event-time": {"declared": 0, "executed": 0},
        "event-api": {"declared": 2, "executed": 0},
        "event-process": {"declared": 1, "executed": 0},
        "event-message": {"declared": 0, "executed": 0},
    }
