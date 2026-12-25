"""The full mode: repeated runs of the caller's command judged from the JUnit reports they wrote."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from evaluator import procgroup
from tests.evaluator.conftest import BBTG_EVAL, fake_command, format_off, java, rules_dir, run_eval

ORDER = "com.example.OrderIT"
SETTLEMENT = "com.example.SettlementIT"
PLACES = f"{ORDER}#places"
CANCELS = f"{ORDER}#cancels"
REPORT = "target/surefire-reports/TEST-com.example.OrderIT.xml"
TEST_GLOB = "src/test/java/**/*.java"
RUN_ID = re.compile(r"^bbtg-eval-[0-9a-f]{12}$")
ORDER_SOURCE = """
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-api")
    class OrderIT {
        @Test
        void places() {}

        @Test
        void cancels() {}
    }
"""
SETTLEMENT_SOURCE = """
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-process")
    class SettlementIT {
        @Test
        void settles() {}
    }
"""


def run(statuses: dict[str, str] | None = None, *, exit_code: int = 0, report: str = REPORT, **extra) -> dict:
    """A fake run writing one report with the OrderIT cases (all passed unless named in `statuses`)."""
    statuses = statuses or {}
    cases = [[ORDER, method, statuses.get(method, "passed")] for method in ("places", "cancels")]
    return {"exit_code": exit_code, "reports": {report: cases}, **extra}


@pytest.fixture
def repo(tmp_path) -> Path:
    folder = tmp_path / "repo"
    java(folder, "src/test/java/com/example/OrderIT.java", ORDER_SOURCE)
    return folder


def full(repo: Path, tmp_path: Path, plan: dict, *extra: str, rules: Path | None = None, env=None):
    command = fake_command(tmp_path, plan)
    return run_eval(repo, "full", "--files", TEST_GLOB, "--rules", str(rules or format_off(tmp_path)),
                    "--command", command, *extra, env=env)


def plan_folder(tmp_path: Path) -> Path:
    """The folder of the last plan fake_command wrote."""
    return max(tmp_path.glob("fake-*"), key=lambda folder: int(folder.name.split("-")[1]))


def run_count(tmp_path: Path) -> int:
    count = plan_folder(tmp_path) / "count"
    return int(count.read_text()) if count.exists() else 0


def recorded_env(tmp_path: Path, number: int) -> dict:
    return json.loads((plan_folder(tmp_path) / f"env-{number}.json").read_text())


def test_req060_repeats_and_flaky(repo, tmp_path):
    passing = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "3")
    assert passing.code == 0, passing.stdout
    assert passing.data["verdict"] == "met"
    assert len(passing.data["runs"]) == 3
    assert [entry["kind"] for entry in passing.data["runs"]] == ["repeat"] * 3
    assert [entry["tests"] for entry in passing.data["runs"]] == [2, 2, 2]

    once_failing = full(repo, tmp_path, {"runs": [run(), run({"places": "failed"}, exit_code=1), run()]},
                        "--repeats", "3")
    assert once_failing.code == 1, once_failing.stdout
    assert once_failing.data["flaky"] == [PLACES]
    assert len(once_failing.data["runs"]) == 3
    assert once_failing.data["runs"][1]["failed"] == [PLACES]
    assert run_count(tmp_path) == 3  # the runs after the failing one still ran

    nonzero_without_failures = full(repo, tmp_path, {"runs": [run(exit_code=3)]}, "--repeats", "1")
    assert nonzero_without_failures.code == 1, nonzero_without_failures.stdout
    assert nonzero_without_failures.data["runs"][0]["failed"] == []
    assert nonzero_without_failures.data["runs"][0]["exit_code"] == 3
    assert any("종료 코드 3" in problem for problem in nonzero_without_failures.data["problems"])


def test_req060_failing_in_every_repeat_is_not_flaky(repo, tmp_path):
    result = full(repo, tmp_path, {"runs": [run({"places": "failed"}, exit_code=1)]}, "--repeats", "2")
    assert result.code == 1
    assert result.data["flaky"] == []
    assert [entry["failed"] for entry in result.data["runs"]] == [[PLACES], [PLACES]]


def test_req061_test_set_must_match(repo, tmp_path):
    one_dropped = full(repo, tmp_path, {"runs": [run(), {"reports": {REPORT: [[ORDER, "places", "passed"]]}}]},
                       "--repeats", "2")
    assert one_dropped.code == 1, one_dropped.stdout
    assert one_dropped.data["set_mismatch"] == [CANCELS]
    assert one_dropped.data["flaky"] == []

    java(repo, "src/test/java/com/example/SettlementIT.java", SETTLEMENT_SOURCE)
    class_missing = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "1")
    assert class_missing.code == 1, class_missing.stdout
    assert class_missing.data["runs"][0]["missing_classes"] == [SETTLEMENT]
    (repo / "src/test/java/com/example/SettlementIT.java").unlink()

    legacy = ["com.example.LegacyIT", "old", "failed"]
    outside_failure = {"exit_code": 1, "reports": {
        REPORT: [[ORDER, "places", "passed"], [ORDER, "cancels", "passed"]],
        "target/surefire-reports/TEST-com.example.LegacyIT.xml": [legacy]}}
    outside = full(repo, tmp_path, {"runs": [outside_failure]}, "--repeats", "1")
    assert outside.code == 1, outside.stdout
    assert outside.data["runs"][0]["failed"] == []
    assert outside.data["runs"][0]["failed_outside"] == ["com.example.LegacyIT#old"]

    # The build filtered one method out: the report has only the other one and no failure.
    method_filtered = full(repo, tmp_path, {"runs": [{"reports": {REPORT: [[ORDER, "places", "passed"]]}}]},
                           "--repeats", "2")
    assert method_filtered.code == 1, method_filtered.stdout
    assert [entry["missing_tests"] for entry in method_filtered.data["runs"]] == [[CANCELS], [CANCELS]]
    assert any(CANCELS in problem for problem in method_filtered.data["problems"])

    # A method disabled with a reason is in the report as skipped, so it is not missing.
    java(repo, "src/test/java/com/example/OrderIT.java",
         ORDER_SOURCE.replace("        @Test\n        void cancels", '        @Test\n        @Disabled("대역 없음")\n        void cancels')
         .replace("import org.junit.jupiter.api.Tag;", "import org.junit.jupiter.api.Disabled;\nimport org.junit.jupiter.api.Tag;"))
    disabled = full(repo, tmp_path, {"runs": [run({"cancels": "skipped"})]}, "--repeats", "1")
    assert disabled.code == 0, disabled.stdout
    assert disabled.data["runs"][0]["missing_tests"] == []
    java(repo, "src/test/java/com/example/OrderIT.java", ORDER_SOURCE)


def test_req061_abstract_bases_and_factories_are_checked_by_class(tmp_path):
    repo = tmp_path / "repo"
    java(repo, "src/test/java/com/example/BaseIT.java", """
        package com.example;

        import org.junit.jupiter.api.Tag;
        import org.junit.jupiter.api.Test;

        @Tag("event-api")
        abstract class BaseIT {
            @Test
            void inherited() {}
        }
    """)
    java(repo, "src/test/java/com/example/ContractIT.java", """
        package com.example;

        import org.junit.jupiter.api.Tag;
        import org.junit.jupiter.api.Test;

        @Tag("event-api")
        interface ContractIT {
            @Test
            default void fromInterface() {}
        }
    """)
    java(repo, "src/test/java/com/example/PaymentIT.java", """
        package com.example;

        import java.util.stream.Stream;
        import org.junit.jupiter.api.DynamicTest;
        import org.junit.jupiter.api.Tag;
        import org.junit.jupiter.api.Test;
        import org.junit.jupiter.api.TestFactory;

        @Tag("event-api")
        class PaymentIT extends BaseIT implements ContractIT {
            @Test
            void pays() {}

            @TestFactory
            Stream<DynamicTest> refunds() { return Stream.empty(); }
        }
    """)
    payment = "com.example.PaymentIT"
    report = {"target/surefire-reports/TEST-com.example.PaymentIT.xml": [
        [payment, "pays()", "passed"], [payment, "inherited()", "passed"],
        [payment, "fromInterface()", "passed"], [payment, "refunds()[1]", "passed"]]}
    result = full(repo, tmp_path, {"runs": [{"reports": report}]}, "--repeats", "1")
    assert result.code == 0, result.stdout
    entry = result.data["runs"][0]
    assert entry["missing_tests"] == []
    assert entry["missing_classes"] == []
    assert entry["failed_outside"] == []

    # The factory's cases carry another name; with the class present it is still not missing.
    renamed = {"target/surefire-reports/TEST-com.example.PaymentIT.xml": [
        [payment, "pays()", "passed"], [payment, "[1] first refund", "passed"]]}
    factory = full(repo, tmp_path, {"runs": [{"reports": renamed}]}, "--repeats", "1")
    assert factory.code == 0, factory.stdout
    assert factory.data["runs"][0]["missing_tests"] == []


CHANGED_ABSTRACT = """
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-api")
    abstract class ChangedIT {
        @Test
        void important() {}
    }
"""
CHANGED_INTERFACE = """
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-api")
    interface ChangedIfIT {
        @Test
        default void important() {}
    }
"""


@pytest.mark.parametrize("name, source", [("ChangedIT", CHANGED_ABSTRACT), ("ChangedIfIT", CHANGED_INTERFACE)],
                         ids=["abstract-class", "interface"])
def test_req061_abstract_types_need_an_executed_class(repo, tmp_path, name, source):
    java(repo, f"src/test/java/com/example/{name}.java", source)
    # Nothing in the selection extends it and no reported class holds its tests: JUnit never ran them.
    unrun = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "1")
    assert unrun.code == 1, unrun.stdout
    assert unrun.data["runs"][0]["missing_classes"] == [f"com.example.{name}"]
    assert any(f"com.example.{name}" in problem for problem in unrun.data["problems"])

    # A subclass outside the selection ran them: its cases carry every test method name of the type.
    elsewhere = run()
    elsewhere["reports"]["target/surefire-reports/TEST-com.example.ElsewhereIT.xml"] = [
        ["com.example.ElsewhereIT", "important()", "passed"]]
    carried = full(repo, tmp_path, {"runs": [elsewhere]}, "--repeats", "1")
    assert carried.code == 0, carried.stdout
    assert carried.data["runs"][0]["missing_classes"] == []


def test_req061_unrelated_selected_class_does_not_carry_an_abstract_type(repo, tmp_path):
    java(repo, "src/test/java/com/example/BaseIT.java", """
        package com.example;

        import org.junit.jupiter.api.Tag;
        import org.junit.jupiter.api.Test;

        @Tag("event-api")
        abstract class BaseIT {
            @Test
            void places() {}
        }
    """)
    # OrderIT is selected, reported and has a places() case, but does not extend BaseIT.
    unrelated = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "1")
    assert unrelated.code == 1, unrelated.stdout
    assert unrelated.data["runs"][0]["not_carried"] == ["com.example.BaseIT"]

    # A class outside the selection that holds the method names still carries it.
    elsewhere = run()
    elsewhere["reports"]["target/surefire-reports/TEST-com.example.ElsewhereIT.xml"] = [
        ["com.example.ElsewhereIT", "places()", "passed"]]
    carried = full(repo, tmp_path, {"runs": [elsewhere]}, "--repeats", "1")
    assert carried.code == 0, carried.stdout


def test_req061_only_factory_and_template_methods_never_count_as_carried(repo, tmp_path):
    java(repo, "src/test/java/com/example/FactoryIT.java", """
        package com.example;

        import java.util.stream.Stream;
        import org.junit.jupiter.api.DynamicTest;
        import org.junit.jupiter.api.Tag;
        import org.junit.jupiter.api.TestFactory;

        @Tag("event-api")
        abstract class FactoryIT {
            @TestFactory
            Stream<DynamicTest> refunds() { return Stream.empty(); }
        }
    """)
    elsewhere = run()
    elsewhere["reports"]["target/surefire-reports/TEST-com.example.ElsewhereIT.xml"] = [
        ["com.example.ElsewhereIT", "refunds()", "passed"], ["com.example.ElsewhereIT", "[1] first", "passed"]]
    result = full(repo, tmp_path, {"runs": [elsewhere]}, "--repeats", "1")
    assert result.code == 1, result.stdout
    assert result.data["runs"][0]["not_carried"] == ["com.example.FactoryIT"]


def test_req062_not_evaluated(repo, tmp_path):
    no_reports = full(repo, tmp_path, {"runs": [{"exit_code": 0}]}, "--repeats", "1")
    assert no_reports.code == 2, no_reports.stdout
    assert no_reports.data["verdict"] == "not_evaluated"
    assert no_reports.data["runs"][0]["tests"] == 0
    searched = [problem for problem in no_reports.data["problems"] if "결과 보고서 0개" in problem]
    assert searched, no_reports.data["problems"]
    for pattern in ("**/target/surefire-reports/TEST-*.xml", "**/target/failsafe-reports/TEST-*.xml",
                    "**/build/test-results/**/TEST-*.xml"):
        assert pattern in searched[0], pattern

    empty_report = full(repo, tmp_path, {"runs": [{"reports": {REPORT: []}}]}, "--repeats", "1")
    assert empty_report.code == 2, empty_report.stdout

    stale = repo / REPORT
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text(f'<testsuite><testcase classname="{ORDER}" name="places"/></testsuite>')
    only_stale = full(repo, tmp_path, {"runs": [{"exit_code": 0}]}, "--repeats", "1")
    assert only_stale.code == 2, only_stale.stdout
    stale.unlink()

    java(repo, "src/test/java/com/example/Api.java", "package com.example;\nclass Api {}\n")
    for mode_args in (["format"], ["full", "--command", fake_command(tmp_path, {"runs": [run()]})]):
        no_test_files = run_eval(repo, *mode_args, "--files", "src/test/java/com/example/Api.java",
                                 "--rules", str(format_off(tmp_path)))
        assert no_test_files.code == 2, no_test_files.stdout
    assert run_count(tmp_path) == 0

    all_skipped = full(repo, tmp_path, {"runs": [run({"places": "skipped", "cancels": "skipped"})]},
                       "--repeats", "1")
    assert all_skipped.code == 2, all_skipped.stdout
    assert all_skipped.data["runs"][0]["skipped"] == 2

    java(repo, "src/test/java/com/example/OrderIT.java", ORDER_SOURCE.replace('@Tag("event-api")', ""))
    finding_and_no_run = full(repo, tmp_path, {"runs": [{"exit_code": 1}]}, "--repeats", "1",
                              rules=format_off(tmp_path, event_declared="block"))
    assert finding_and_no_run.code == 2, finding_and_no_run.stdout
    assert {finding["rule"] for finding in finding_and_no_run.data["findings"]} == {"event-declared"}
    java(repo, "src/test/java/com/example/OrderIT.java", ORDER_SOURCE)

    second_wrote_nothing = full(repo, tmp_path, {"runs": [run(), {"exit_code": 0}]}, "--repeats", "2")
    assert second_wrote_nothing.code == 2, second_wrote_nothing.stdout
    assert len(second_wrote_nothing.data["runs"]) == 2


def test_req063_fault_run(repo, tmp_path):
    caught = full(repo, tmp_path, {"runs": [run()], "when_env": {"PAYMENT_DOWN": run({"places": "failed"}, exit_code=1)}},
                  "--repeats", "2", "--fault", "PAYMENT_DOWN=true")
    assert caught.code == 0, caught.stdout
    assert caught.data["fault"]["ran"] is True
    assert caught.data["fault"]["failed"] == [PLACES]
    assert [entry["kind"] for entry in caught.data["runs"]] == ["repeat", "repeat", "fault"]
    assert recorded_env(tmp_path, 3)["PAYMENT_DOWN"] == "true"
    assert "PAYMENT_DOWN" not in recorded_env(tmp_path, 1)

    powerless = full(repo, tmp_path, {"runs": [run()], "when_env": {"PAYMENT_DOWN": run()}},
                     "--repeats", "1", "--fault", "PAYMENT_DOWN=true")
    assert powerless.code == 1, powerless.stdout
    assert powerless.data["fault"]["ran"] is True
    assert any("검증력이 없다" in problem for problem in powerless.data["problems"])

    nothing_ran = full(repo, tmp_path, {"runs": [run()], "when_env": {"PAYMENT_DOWN": {"exit_code": 1}}},
                       "--repeats", "1", "--fault", "PAYMENT_DOWN=true")
    assert nothing_ran.code == 2, nothing_ran.stdout

    repeat_failed = full(repo, tmp_path, {"runs": [run(), run({"places": "failed"}, exit_code=1)],
                                          "when_env": {"PAYMENT_DOWN": run({"places": "failed"})}},
                         "--repeats", "2", "--fault", "PAYMENT_DOWN=true")
    assert repeat_failed.code == 1, repeat_failed.stdout
    assert repeat_failed.data["fault"]["ran"] is False
    assert repeat_failed.data["fault"]["reason"]
    assert run_count(tmp_path) == 2

    no_fault = full(repo, tmp_path, {"runs": [run()], "watch_env": ["PAYMENT_DOWN"]}, "--repeats", "2")
    assert no_fault.code == 0, no_fault.stdout
    assert no_fault.data["fault"]["ran"] is False
    assert [entry["kind"] for entry in no_fault.data["runs"]] == ["repeat", "repeat"]
    assert run_count(tmp_path) == 2
    for number in (1, 2):
        assert "PAYMENT_DOWN" not in recorded_env(tmp_path, number)


def test_req067_format_only_and_repeat_count(repo, tmp_path):
    plan = {"runs": [run()]}
    format_only = run_eval(repo, "format", "--files", TEST_GLOB, "--rules", str(format_off(tmp_path)),
                           "--command", fake_command(tmp_path, plan))
    assert format_only.code == 0, format_only.stdout
    assert run_count(tmp_path) == 0
    assert not list(plan_folder(tmp_path).glob("env-*.json"))

    default_repeats = full(repo, tmp_path, plan)
    assert default_repeats.code == 0, default_repeats.stdout
    assert run_count(tmp_path) == 3

    two = full(repo, tmp_path, plan, "--repeats", "2")
    assert two.code == 0, two.stdout
    assert run_count(tmp_path) == 2
    assert len(two.data["runs"]) == 2


def test_each_run_gets_its_own_marker(repo, tmp_path):
    result = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "2", "--fault", "X=1")
    assert result.code == 1  # the fault run does not fail anything
    markers = [recorded_env(tmp_path, number) for number in (1, 2, 3)]
    for env, entry in zip(markers, result.data["runs"]):
        assert RUN_ID.match(env["BBTG_EVAL_RUN_ID"])
        assert env["COMPOSE_PROJECT_NAME"] == env["BBTG_EVAL_RUN_ID"] == entry["run_id"]
        assert "BBTG_EVAL_COVERAGE_DIR" not in env  # the coverage rule is off
    assert len({env["BBTG_EVAL_RUN_ID"] for env in markers}) == 3


def test_run_output_is_kept_under_the_working_folder(repo, tmp_path):
    result = full(repo, tmp_path, {"runs": [run(print_bytes=10)]}, "--repeats", "1")
    assert result.code == 0, result.stdout
    entry = result.data["runs"][0]
    log = repo / ".bbtg-eval" / "output" / f"{entry['run_id']}.log"
    assert entry["log"] == log.relative_to(repo).as_posix()
    assert log.read_bytes() == b"x" * 10
    assert entry["output_tail"] == "x" * 10


def test_coverage_folder_per_run_when_the_rule_is_on(repo, tmp_path):
    rules = rules_dir(tmp_path, **dict.fromkeys(("out_of_process", "db_compare", "parallel_on", "event_declared",
                                                 "no_in_process_boot", "no_fixed_wait", "no_unexplained_skip"),
                                                "off"))
    result = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "1", rules=rules)
    entry = result.data["runs"][0]
    expected = repo / ".bbtg-eval" / "coverage" / entry["run_id"]
    assert expected.is_dir()
    assert Path(recorded_env(tmp_path, 1)["BBTG_EVAL_COVERAGE_DIR"]).resolve() == expected.resolve()


COVERAGE_ONLY = dict.fromkeys(("out_of_process", "db_compare", "parallel_on", "event_declared", "no_in_process_boot",
                               "no_fixed_wait", "no_unexplained_skip"), "off")


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, text=True).stdout


def test_the_tools_own_folder_stays_out_of_git(repo, tmp_path):
    _git(repo, "init", "-q")
    result = full(repo, tmp_path, {"runs": [run(print_bytes=10)]}, "--repeats", "1",
                  rules=rules_dir(tmp_path, **COVERAGE_ONLY))
    assert (repo / ".bbtg-eval/output").is_dir() and (repo / ".bbtg-eval/coverage").is_dir(), result.stdout
    assert (repo / ".bbtg-eval/.gitignore").read_text() == "*\n"
    listed = _git(repo, "status", "--porcelain", "--untracked-files=all")
    assert ".bbtg-eval" not in listed and "src/test/java" in listed   # the target's own files are still seen
    assert _git(repo, "add", "-A", "--dry-run").count(".bbtg-eval") == 0


def test_an_ignore_file_already_in_the_tools_folder_is_left_as_it_is(repo, tmp_path):
    (repo / ".bbtg-eval").mkdir()
    (repo / ".bbtg-eval/.gitignore").write_text("output/\n")
    result = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "1")
    assert result.code == 0, result.stdout
    assert (repo / ".bbtg-eval/.gitignore").read_text() == "output/\n"


def test_an_ignore_file_that_is_a_link_is_neither_followed_nor_replaced(repo, tmp_path):
    outside = tmp_path / "outside-ignore"
    (repo / ".bbtg-eval").mkdir()
    (repo / ".bbtg-eval/.gitignore").symlink_to(outside)
    result = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "1")
    assert result.code == 0, result.stdout
    assert not outside.exists() and (repo / ".bbtg-eval/.gitignore").is_symlink()


def test_a_coverage_folder_the_caller_names_gets_no_ignore_file(repo, tmp_path):
    elsewhere = tmp_path / "coverage-elsewhere"
    result = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "1", "--coverage-dir", str(elsewhere),
                  rules=rules_dir(tmp_path, **COVERAGE_ONLY))
    assert elsewhere.is_dir(), result.stdout
    assert not (elsewhere / ".gitignore").exists() and not list(elsewhere.rglob(".gitignore"))


@pytest.mark.parametrize("planted", [".bbtg-eval", ".bbtg-eval/output", ".bbtg-eval/coverage"])
def test_written_folders_never_go_through_a_link(repo, tmp_path, planted):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = repo / planted
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    coverage_on = planted.endswith("coverage")
    rules = (rules_dir(tmp_path, **dict.fromkeys(("out_of_process", "db_compare", "parallel_on", "event_declared",
                                                  "no_in_process_boot", "no_fixed_wait", "no_unexplained_skip"),
                                                 "off"))
             if coverage_on else None)
    result = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "1", rules=rules)
    assert result.code == 2, result.stdout
    assert any(planted in problem for problem in result.data["problems"]), result.data["problems"]
    assert list(outside.iterdir()) == []
    assert run_count(tmp_path) == 0


def test_names_in_reports_are_only_data(repo, tmp_path):
    hostile = ["$(touch pwned)", "../../escape(x)", "failed"]
    plan = {"runs": [{"exit_code": 1, "reports": {
        REPORT: [[ORDER, "places", "passed"], [ORDER, "cancels", "passed"]],
        "target/surefire-reports/TEST-hostile.xml": [hostile]}}]}
    result = full(repo, tmp_path, plan, "--repeats", "1")
    assert result.code == 1
    assert result.data["runs"][0]["failed_outside"] == ["$(touch pwned)#../../escape"]
    assert not (repo / "pwned").exists()


def test_huge_output_is_kept_on_disk(repo, tmp_path):
    plan = {"runs": [run(print_bytes=200 * 1024 * 1024)]}
    command = fake_command(tmp_path, plan)
    json_path = tmp_path / "result.json"
    measure = ("import resource, subprocess, sys\n"
               "subprocess.run(sys.argv[1:])\n"
               "print(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)\n")
    completed = subprocess.run(
        [sys.executable, "-c", measure, str(BBTG_EVAL), "full", "--files", TEST_GLOB,
         "--rules", str(format_off(tmp_path)), "--command", command, "--repeats", "1",
         "--json", str(json_path)],
        cwd=repo, capture_output=True, text=True, check=True)
    peak = int(completed.stdout.split()[-1])
    peak_bytes = peak if sys.platform == "darwin" else peak * 1024
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["exit_code"] == 0, data["problems"]
    assert peak_bytes < 100 * 1024 * 1024
    assert len(data["runs"][0]["output_tail"]) <= 20_000
    log = repo / data["runs"][0]["log"]
    assert log.stat().st_size == 200 * 1024 * 1024


def test_group_is_ended_after_the_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(procgroup, "GRACE_S", 1)
    pid_file = tmp_path / "child.pid"
    command = f"trap '' TERM; sleep 60 & echo $! > {pid_file}; wait"
    started = time.monotonic()
    result = procgroup.run_group(command, tmp_path, dict(os.environ), 1, tmp_path / "out.log")
    assert result.timed_out is True
    assert time.monotonic() - started < 10
    child = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def test_returns_without_waiting_for_children_that_keep_the_output(tmp_path):
    pid_file = tmp_path / "child.pid"
    command = f"sleep 60 & echo $! > {pid_file}; echo started"
    started = time.monotonic()
    try:
        result = procgroup.run_group(command, tmp_path, dict(os.environ), 30, tmp_path / "out.log")
        assert result.exit_code == 0
        assert result.timed_out is False
        assert time.monotonic() - started < 10
        assert (tmp_path / "out.log").read_text() == "started\n"
    finally:
        try:
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
        except (OSError, ValueError):
            pass


def test_output_beyond_the_limit_ends_the_group(tmp_path):
    result = procgroup.run_group("yes", tmp_path, dict(os.environ), 30, tmp_path / "out.log",
                                 max_output_bytes=1024 * 1024)
    assert result.output_limit_hit is True
    assert result.timed_out is False


def test_grace_period_is_not_read_from_the_environment(repo, tmp_path):
    result = run_eval(repo, "format", "--files", TEST_GLOB, "--rules", str(format_off(tmp_path)),
                      env={"BBTG_EVAL_GRACE_S": "ten"})
    assert result.code == 0, result.stderr
    assert result.data["verdict"] == "met"


def test_fake_runner_writes_coverage_files(tmp_path):
    fixture = tmp_path / "fixture.exec"
    fixture.write_bytes(b"\x01\xc0\xc0")
    plan = {"runs": [
        {"coverage": [f"{PLACES}.exec", f"{CANCELS}.exec"], "coverage_source": {f"{PLACES}.exec": str(fixture)},
         "coverage_empty": [f"{CANCELS}.exec"]},
        {"coverage": [f"{PLACES}.exec"]},
    ]}
    command = fake_command(tmp_path, plan)
    folders = [tmp_path / "cov-1", tmp_path / "cov-2"]
    for folder in folders:
        folder.mkdir()
        subprocess.run(["bash", "-c", command], cwd=tmp_path, check=True,
                       env={**os.environ, "BBTG_EVAL_COVERAGE_DIR": str(folder)})
    assert (folders[0] / f"{PLACES}.exec").read_bytes() == b"\x01\xc0\xc0"
    assert (folders[0] / f"{CANCELS}.exec").read_bytes() == b""
    assert sorted(path.name for path in folders[1].iterdir()) == [f"{PLACES}.exec"]
    assert (folders[1] / f"{PLACES}.exec").stat().st_size > 0


def test_abbreviated_options_are_refused(repo, tmp_path):
    abbreviated = tmp_path / "abbreviated.json"
    result = run_eval(repo, "format", "--files", TEST_GLOB, "--rules", str(format_off(tmp_path)),
                      "--js", str(abbreviated))
    assert result.code == 2
    assert not abbreviated.exists()
    assert result.data["verdict"] == "not_evaluated"


@pytest.mark.parametrize("planted", [".bbtg-eval/output", ".bbtg-eval/coverage"])
def test_link_planted_by_a_run_is_refused_before_the_next(repo, tmp_path, planted):
    outside = tmp_path / "outside"
    outside.mkdir()
    rules = (rules_dir(tmp_path, **dict.fromkeys(("out_of_process", "db_compare", "parallel_on", "event_declared",
                                                  "no_in_process_boot", "no_fixed_wait", "no_unexplained_skip"),
                                                 "off"))
             if planted.endswith("coverage") else None)
    plan = {"runs": [run(symlink={planted: str(outside)}), run()]}
    result = full(repo, tmp_path, plan, "--repeats", "2", rules=rules)
    assert result.code == 2, result.stdout
    assert any(planted in problem for problem in result.data["problems"]), result.data["problems"]
    assert list(outside.iterdir()) == []
    assert run_count(tmp_path) == 1


def test_second_interrupt_still_ends_the_group(tmp_path, monkeypatch):
    monkeypatch.setattr(procgroup, "GRACE_S", 30)
    process = subprocess.Popen(["bash", "-c", "trap '' TERM; sleep 60 & wait"], start_new_session=True)
    time.sleep(0.3)
    real_wait = procgroup._group_gone_within
    calls = []

    def interrupted_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real_wait(*args)

    monkeypatch.setattr(procgroup, "_group_gone_within", interrupted_once)
    started = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            procgroup.end_group(process)
        assert time.monotonic() - started < 10
        with pytest.raises(ProcessLookupError):
            os.killpg(process.pid, 0)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        process.wait()


@pytest.mark.parametrize("swap", [
    pytest.param("mkfifo \"$log\"", id="fifo"),
    pytest.param("ln -s \"$OUTSIDE\" \"$log\"", id="symlink-outside-the-folder"),
    pytest.param(":", id="deleted"),
])
def test_log_replaced_by_the_command_is_neither_followed_nor_waited_for(repo, tmp_path, swap):
    outside = tmp_path / "outside.txt"
    outside.write_text("CONTENT-OUTSIDE-THE-FOLDER\n")
    command = f'log=.bbtg-eval/output/$BBTG_EVAL_RUN_ID.log; echo before; rm -f "$log"; {swap}'
    json_path = tmp_path / "result.json"
    completed = subprocess.run(
        [str(BBTG_EVAL), "full", "--files", TEST_GLOB, "--rules", str(format_off(tmp_path)),
         "--command", command, "--repeats", "1", "--json", str(json_path)],
        cwd=repo, capture_output=True, text=True, timeout=120, env={**os.environ, "OUTSIDE": str(outside)})
    assert completed.returncode in (0, 1, 2), completed.stderr
    data = json.loads(json_path.read_text(encoding="utf-8"))
    tail = data["runs"][0]["output_tail"]
    assert "CONTENT-OUTSIDE-THE-FOLDER" not in tail and "Traceback" not in completed.stderr
