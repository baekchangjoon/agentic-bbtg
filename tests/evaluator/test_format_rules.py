"""The pattern rules (Semgrep) and the format verdict."""
from __future__ import annotations

import json
import stat
import textwrap

import pytest

from tests.evaluator.conftest import commit_all, init_repo, java, patterns_only, run_eval

TEST_FILE = "src/test/java/com/example/OrderIT.java"


def java_test_source(*, class_annotations: str = "", body: str = "", method_annotations: str = "@Test") -> str:
    return f"""
package com.example;

import org.junit.jupiter.api.Test;
import java.util.concurrent.TimeUnit;

{class_annotations}
class OrderIT {{
    {method_annotations}
    void places() throws Exception {{
        {body}
    }}
}}
"""


def format_run(tmp_path, source: str, *, rules=None, path: str = TEST_FILE):
    java(tmp_path, path, source)
    return run_eval(tmp_path, "format", "--files", path, "--rules", str(rules or patterns_only(tmp_path)))


def rule_findings(result, rule: str) -> list[dict]:
    return [finding for finding in result.data["findings"] if finding["rule"] == rule]


@pytest.mark.parametrize(
    "class_annotations, body, expected_line",
    [
        ("@SpringBootTest", "", 6),
        ("@SpringBootTest(webEnvironment = RANDOM_PORT)", "", 6),
        ("@SpringBatchTest", "", 6),
        ("", "MockMvc mvc = null;", 10),
        ("", "SpringApplication.run(OrderIT.class);", 10),
    ],
    ids=["spring-boot-test", "spring-boot-test-with-arguments", "spring-batch-test", "mock-mvc",
         "spring-application-run"],
)
def test_req049_no_in_process_boot(tmp_path, class_annotations, body, expected_line):
    result = format_run(tmp_path, java_test_source(class_annotations=class_annotations, body=body))
    assert result.code == 1, result.stdout
    [finding] = rule_findings(result, "no-in-process-boot")
    assert finding["level"] == "block"
    assert finding["file"] == TEST_FILE
    assert finding["line"] == expected_line
    assert finding["message"].strip()


def test_req049_clean_file_has_no_finding(tmp_path):
    result = format_run(tmp_path, java_test_source(body='System.out.println("MockMvc and @SpringBootTest in text");'))
    assert result.code == 0, result.stdout
    assert result.data["findings"] == []
    assert result.data["verdict"] == "met"


@pytest.mark.parametrize(
    "body",
    ["Thread.sleep(500);", "TimeUnit.SECONDS.sleep(2);", "java.util.concurrent.TimeUnit.MILLISECONDS.sleep(5);"],
    ids=["thread-sleep", "time-unit-sleep", "qualified-time-unit-sleep"],
)
def test_req050_no_fixed_wait(tmp_path, body):
    result = format_run(tmp_path, java_test_source(body=f"int before = 1;\n        {body}"))
    assert result.code == 1, result.stdout
    [finding] = rule_findings(result, "no-fixed-wait")
    assert (finding["level"], finding["file"], finding["line"]) == ("block", TEST_FILE, 11)


def test_req050_bounded_wait_has_no_finding(tmp_path):
    body = "long deadline = System.nanoTime() + 5_000_000_000L;\n        while (System.nanoTime() < deadline) { Thread.onSpinWait(); }"
    result = format_run(tmp_path, java_test_source(body=body))
    assert result.code == 0, result.stdout
    assert result.data["findings"] == []


@pytest.mark.parametrize(
    "annotations, line",
    [
        ("@Test\n    @Disabled", 9),
        ("@Disabled\n    @Test", 8),
        ('@Test\n    @Disabled("")', 9),
        ('@Test\n    @Disabled(value = "")', 9),
    ],
    ids=["after-test", "before-test", "empty-reason", "empty-named-reason"],
)
def test_req054_no_unexplained_skip(tmp_path, annotations, line):
    source = java_test_source(method_annotations=annotations).replace(
        "import org.junit.jupiter.api.Test;", "import org.junit.jupiter.api.Test;\nimport org.junit.jupiter.api.Disabled;")
    result = format_run(tmp_path, source)
    assert result.code == 0, result.stdout
    assert result.data["verdict"] == "met"
    [finding] = rule_findings(result, "no-unexplained-skip")
    assert (finding["level"], finding["file"], finding["line"]) == ("warn", TEST_FILE, line + 1)
    assert "no-unexplained-skip" in result.stdout


def test_req054_explained_skip_and_other_annotations_have_no_finding(tmp_path):
    source = java_test_source(method_annotations='@Test\n    @Disabled("flaky upstream, tracked in the backlog")\n    @DisabledOnOs(OS.WINDOWS)')
    result = format_run(tmp_path, source)
    assert result.code == 0, result.stdout
    assert result.data["findings"] == []


def test_req054_disabled_class_without_reason_is_reported(tmp_path):
    result = format_run(tmp_path, java_test_source(class_annotations="@Disabled"))
    [finding] = rule_findings(result, "no-unexplained-skip")
    assert finding["line"] == 6


def test_req059_format_verdict_is_deterministic(tmp_path):
    java(tmp_path, "src/test/java/com/example/BIT.java", java_test_source(body="Thread.sleep(1);").replace("OrderIT", "BIT"))
    java(tmp_path, "src/test/java/com/example/AIT.java",
         java_test_source(class_annotations="@SpringBootTest", body="Thread.sleep(2);\n        MockMvc mvc = null;",
                     method_annotations="@Test\n    @Disabled").replace("OrderIT", "AIT"))
    arguments = ["format", "--files", "src/test/java/com/example/BIT.java", "src/test/java/com/example/AIT.java",
                 "--rules", str(patterns_only(tmp_path))]
    first = run_eval(tmp_path, *arguments)
    second = run_eval(tmp_path, *arguments)
    assert first.code == second.code == 1
    assert first.data == second.data
    assert first.stdout == second.stdout
    keys = [(finding["file"], finding["line"], finding["rule"]) for finding in first.data["findings"]]
    assert len(keys) >= 4
    assert keys == sorted(keys)
    assert len(set(keys)) == len(keys)


# Threat model: nothing in the evaluated repository may hide a finding.

SLEEPING_TEST = java_test_source(body="Thread.sleep(1);")


def test_semgrepignore_in_the_repository_does_not_hide_a_finding(tmp_path):
    java(tmp_path, ".semgrepignore", f"{TEST_FILE}\nsrc/test/\n*.java\n")
    result = format_run(tmp_path, SLEEPING_TEST)
    assert result.code == 1, result.stdout
    assert [finding["line"] for finding in rule_findings(result, "no-fixed-wait")] == [10]


def test_gitignore_and_nosemgrep_do_not_hide_a_finding(tmp_path):
    repo = init_repo(tmp_path / "repo")
    java(repo, ".gitignore", "src/test/\n")
    source = java_test_source(body="Thread.sleep(1); // nosemgrep: no-fixed-wait")
    java(repo, TEST_FILE, source)
    commit_all(repo, "base")
    result = run_eval(repo, "format", "--files", TEST_FILE, "--rules", str(patterns_only(tmp_path)))
    assert result.code == 1, result.stdout
    assert [finding["line"] for finding in rule_findings(result, "no-fixed-wait")] == [10]


def test_file_reached_through_a_link_inside_the_folder_is_scanned(tmp_path):
    java(tmp_path, "real/OrderIT.java", SLEEPING_TEST)
    (tmp_path / "src/test/java").mkdir(parents=True)
    (tmp_path / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / TEST_FILE).symlink_to(tmp_path / "real/OrderIT.java")
    result = run_eval(tmp_path, "format", "--files", TEST_FILE, "--rules", str(patterns_only(tmp_path)))
    assert result.code == 1, result.stdout
    assert [finding["file"] for finding in rule_findings(result, "no-fixed-wait")] == ["real/OrderIT.java"]


def fake_semgrep(tmp_path, stdout: str, exit_status: int = 0):
    script = tmp_path / "fake-semgrep"
    script.write_text(f"#!/bin/sh\ncat <<'JSON'\n{stdout}\nJSON\nexit {exit_status}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def semgrep_report(tmp_path, **overrides) -> str:
    """Semgrep JSON with one `no-fixed-wait` result on the test file and nothing wrong, then overridden."""
    path = str((tmp_path / TEST_FILE).resolve())
    report = {
        "results": [{"check_id": "x.y.patterns.no-fixed-wait", "path": path, "start": {"line": 10},
                     "extra": {"message": "m"}}],
        "errors": [],
        "paths": {"scanned": [path]},
    }
    return json.dumps({**report, **overrides})


@pytest.mark.parametrize(
    "overrides, expected_text, expect_finding",
    [
        ({"paths": {"scanned": []}}, "OrderIT.java", True),
        ({"errors": [{"message": "rule could not be parsed", "level": "warn"}]}, "rule could not be parsed", True),
        ({"errors": ["a plain string error"]}, "a plain string error", True),
    ],
    ids=["file-not-scanned", "semgrep-error", "error-is-a-string"],
)
def test_untrustworthy_semgrep_run_is_not_evaluated_but_keeps_findings(
        tmp_path, monkeypatch, overrides, expected_text, expect_finding):
    java(tmp_path, TEST_FILE, SLEEPING_TEST)
    fake = fake_semgrep(tmp_path, semgrep_report(tmp_path, **overrides))
    monkeypatch.setenv("BBTG_EVAL_SEMGREP", str(fake))
    result = run_eval(tmp_path, "format", "--files", TEST_FILE, "--rules", str(patterns_only(tmp_path)))
    assert result.code == 2, result.stdout
    assert result.data["verdict"] == "not_evaluated"
    assert expected_text in result.stdout
    assert any(expected_text in problem for problem in result.data["problems"])
    assert [finding["line"] for finding in rule_findings(result, "no-fixed-wait")] == [10]
    assert "Traceback" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "stdout, exit_status, expected_text",
    [
        ("this is not json", 2, "Semgrep"),
        ("[]", 0, "Semgrep"),
        ('{"results": null, "errors": [], "paths": {"scanned": []}}', 0, "이해하지 못했다"),
        ('{"results": [{"check_id": "a.no-fixed-wait", "path": "/x", "extra": {"message": "m"}}], '
         '"errors": [], "paths": {"scanned": []}}', 0, "이해하지 못했다"),
        ('{"results": [], "errors": [], "paths": []}', 0, "이해하지 못했다"),
        ('{"results": [], "errors": "boom", "paths": {"scanned": []}}', 0, "이해하지 못했다"),
        ('{"results": [], "errors": []}', 0, "이해하지 못했다"),
    ],
    ids=["not-json", "not-an-object", "results-null", "result-without-start", "paths-is-a-list",
         "errors-is-a-string", "no-paths"],
)
def test_unreadable_semgrep_output_is_not_evaluated(tmp_path, monkeypatch, stdout, exit_status, expected_text):
    monkeypatch.setenv("BBTG_EVAL_SEMGREP", str(fake_semgrep(tmp_path, stdout, exit_status)))
    result = format_run(tmp_path, SLEEPING_TEST)
    assert result.code == 2, result.stdout
    assert result.data["verdict"] == "not_evaluated"
    assert expected_text in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_req_syntax_error_in_one_file_keeps_the_findings_of_the_other(tmp_path):
    java(tmp_path, "src/test/java/com/example/BrokenIT.java", "class BrokenIT { void a() { int x = ; Thread.sleep(1) } } }}}\n")
    java(tmp_path, TEST_FILE, SLEEPING_TEST)
    result = run_eval(tmp_path, "format", "--files", "src/test/java/com/example/BrokenIT.java", TEST_FILE,
                      "--rules", str(patterns_only(tmp_path)))
    assert result.code == 2, result.stdout
    assert result.data["verdict"] == "not_evaluated"
    assert any("BrokenIT.java" in problem for problem in result.data["problems"])
    assert [(finding["file"], finding["line"]) for finding in rule_findings(result, "no-fixed-wait")] == [(TEST_FILE, 10)]


def test_unexpected_exception_is_exit_2_without_traceback(tmp_path, monkeypatch):
    from evaluator import cli

    def explode(*arguments):
        raise KeyError("boom")

    monkeypatch.setattr(cli, "check_format", explode)
    java(tmp_path, TEST_FILE, SLEEPING_TEST)
    monkeypatch.chdir(tmp_path)
    code = cli.main(["format", "--files", TEST_FILE, "--rules", str(patterns_only(tmp_path))])
    assert code == 2


def test_missing_semgrep_is_not_evaluated(tmp_path, monkeypatch):
    monkeypatch.setenv("BBTG_EVAL_SEMGREP", str(tmp_path / "no-such-semgrep"))
    result = format_run(tmp_path, SLEEPING_TEST)
    assert result.code == 2, result.stdout
    assert result.data["verdict"] == "not_evaluated"
    assert "Semgrep" in result.stdout
    assert "Traceback" not in result.stderr


def test_semgrep_command_lookup_order(tmp_path, monkeypatch):
    from evaluator import pattern_rules
    from evaluator.errors import ToolError

    monkeypatch.setenv("BBTG_EVAL_SEMGREP", "/chosen/semgrep")
    assert pattern_rules.semgrep_command() == ["/chosen/semgrep"]
    monkeypatch.delenv("BBTG_EVAL_SEMGREP")
    monkeypatch.setattr(pattern_rules, "SANDBOX_SEMGREP", tmp_path / "no-sandbox-semgrep")
    monkeypatch.setattr(pattern_rules.shutil, "which", lambda name: "/bin/uv" if name == "uv" else None)
    assert pattern_rules.semgrep_command() == ["uv", "tool", "run", "--quiet", "--from",
                                               f"semgrep=={pattern_rules.SEMGREP_VERSION}", "semgrep"]
    monkeypatch.setattr(pattern_rules.shutil, "which", lambda name: "/bin/semgrep" if name == "semgrep" else None)
    assert pattern_rules.semgrep_command() == ["/bin/semgrep"]
    monkeypatch.setattr(pattern_rules.shutil, "which", lambda name: None)
    with pytest.raises(ToolError):
        pattern_rules.semgrep_command()
