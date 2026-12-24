"""Finding this run's JUnit reports and reading them defensively."""
from __future__ import annotations

import os
import shutil

import pytest

from evaluator import reports
from evaluator.reports import Case, ReportError, fold, fold_marked, new_reports, read_cases, snapshot
from tests.evaluator.conftest import fake_command, format_off, java, run_eval
from tests.evaluator.test_validity import ORDER, ORDER_SOURCE, REPORT, TEST_GLOB

GOOD = f'<testsuite><testcase classname="{ORDER}" name="places"/></testsuite>\n'


def write(path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_truncated_report_is_reported_not_fatal(tmp_path):
    repo = tmp_path / "repo"
    java(repo, "src/test/java/com/example/OrderIT.java", ORDER_SOURCE)
    truncated = "target/failsafe-reports/TEST-com.example.Broken.xml"
    plan = {"runs": [{"reports": {REPORT: [[ORDER, "places", "passed"], [ORDER, "cancels", "passed"]]},
                      "raw": {truncated: '<testsuite><testcase classname="com.exa'}}]}
    result = run_eval(repo, "full", "--files", TEST_GLOB, "--rules", str(format_off(tmp_path)),
                      "--command", fake_command(tmp_path, plan), "--repeats", "1")
    # The tool cannot know what the unreadable report held, so the run is not evaluated.
    assert result.code == 2, result.stdout
    assert result.data["runs"][0]["tests"] == 2
    assert any(truncated in problem for problem in result.data["problems"]), result.data["problems"]


def test_only_reports_this_run_touched_count(tmp_path):
    untouched = write(tmp_path / "target/surefire-reports/TEST-a.xml", GOOD)
    redated = write(tmp_path / "target/surefire-reports/TEST-b.xml", GOOD)
    replaced = write(tmp_path / "module/build/test-results/test/TEST-c.xml", GOOD)
    write(tmp_path / "target/other-reports/TEST-d.xml", GOOD)
    write(tmp_path / "target/surefire-reports/not-a-report.xml", GOOD)
    before = snapshot(tmp_path)
    assert len(before) == 3

    future = redated.stat().st_mtime_ns + 10**12
    os.utime(redated, ns=(future, future))
    replaced.unlink()
    write(replaced, GOOD)  # same content, new inode
    created = write(tmp_path / "target/failsafe-reports/TEST-e.xml", GOOD)

    found = {path.resolve() for path in new_reports(tmp_path, before)}
    assert found == {redated.resolve(), replaced.resolve(), created.resolve()}
    assert untouched.resolve() not in found


def test_search_skips_git_node_modules_and_linked_folders(tmp_path):
    for folder in (".git", "node_modules", "pkg/node_modules"):
        write(tmp_path / folder / "target/surefire-reports/TEST-x.xml", GOOD)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    write(outside / "target/surefire-reports/TEST-y.xml", GOOD)
    try:
        (tmp_path / "linked").symlink_to(outside, target_is_directory=True)
        assert snapshot(tmp_path) == {}
    finally:
        shutil.rmtree(outside)


def test_reading_cases(tmp_path):
    report = write(tmp_path / "target/surefire-reports/TEST-x.xml", f"""
        <testsuites>
          <testsuite>
            <testcase classname="{ORDER}" name="places()"/>
            <testcase classname="{ORDER}" name="byAmount(int)[1]"><failure/></testcase>
            <testcase classname="{ORDER}" name="byAmount(int)[2]"/>
            <testcase classname="{ORDER}" name="later"><skipped/></testcase>
            <testcase classname="{ORDER}$Nested" name="inner"><error/></testcase>
            <testcase classname="{ORDER}" name="retried"><flakyFailure/></testcase>
          </testsuite>
        </testsuites>""".strip())
    cases, unreadable = read_cases([report], root=tmp_path)
    assert unreadable == []
    assert Case(ORDER, "places", "passed", report="target/surefire-reports/TEST-x.xml") in cases
    assert {case.report for case in cases} == {"target/surefire-reports/TEST-x.xml"}   # each case knows its file
    assert [case.status for case in cases if case.method == "byAmount"] == ["failed", "passed"]
    assert fold(cases) == {
        f"{ORDER}#places": "passed",
        f"{ORDER}#byAmount": "failed",
        f"{ORDER}#later": "skipped",
        f"{ORDER}$Nested#inner": "error",
        f"{ORDER}#retried": "failed",
    }


def test_a_marked_test_is_an_expected_failure_only_when_every_invocation_ended_in_an_assertion_failure(tmp_path):
    report = write(tmp_path / "target/surefire-reports/TEST-x.xml", f"""
        <testsuite>
          <testcase classname="{ORDER}" name="always"><failure type="java.lang.AssertionError"/></testcase>
          <testcase classname="{ORDER}" name="always"><failure type="java.lang.AssertionError"/><rerunFailure
              type="java.lang.AssertionError"/></testcase>
          <testcase classname="{ORDER}" name="rerunPassed"><flakyFailure/></testcase>
          <testcase classname="{ORDER}" name="rerunErrored"><failure/><rerunError/></testcase>
          <testcase classname="{ORDER}" name="half(int)[1]"><failure type="java.lang.AssertionError"/></testcase>
          <testcase classname="{ORDER}" name="half(int)[2]"/>
          <testcase classname="{ORDER}" name="partlySkipped(int)[1]"><failure type="java.lang.AssertionError"/></testcase>
          <testcase classname="{ORDER}" name="partlySkipped(int)[2]"><skipped/></testcase>
          <testcase classname="{ORDER}" name="unmarked"><failure/></testcase>
        </testsuite>""".strip())
    cases, _ = read_cases([report], root=tmp_path)
    names = {f"{ORDER}#{method}" for method in ("always", "rerunPassed", "rerunErrored", "half", "partlySkipped")}
    assert fold_marked(cases, names) == {
        f"{ORDER}#always": reports.MARKED_EXPECTED,
        f"{ORDER}#rerunPassed": reports.MARKED_PASSING,
        f"{ORDER}#rerunErrored": reports.MARKED_ERROR,
        f"{ORDER}#half": reports.MARKED_PASSING,
        f"{ORDER}#partlySkipped": reports.MARKED_NOT_RUN,
    }


def test_an_assertion_failure_is_told_by_the_type_of_the_failure(tmp_path):
    entries = {
        "surefire": '<failure message="x" type="org.opentest4j.AssertionFailedError"/>',
        "plain": '<failure type="java.lang.AssertionError"/>',
        "multiple": '<failure type="org.opentest4j.MultipleFailuresError"/>',
        "comparison": '<failure type="org.junit.ComparisonFailure"/>',
        "rerunAssertion": '<failure type="java.lang.AssertionError"/><rerunFailure type="java.lang.AssertionError"/>',
        "error": '<error type="java.lang.IllegalStateException"/>',
        "runtime": '<failure type="java.lang.RuntimeException"/>',
        "timeout": '<failure type="org.awaitility.core.ConditionTimeoutException"/>',
        "untyped": '<failure message="x"/>',
        "rerunRuntime": '<failure type="java.lang.AssertionError"/><rerunFailure type="java.lang.RuntimeException"/>',
        "nameInMiddle": '<failure type="com.example.AssertionErrorWrapper"/>',
    }
    report = write(tmp_path / "target/surefire-reports/TEST-x.xml", "<testsuite>" + "".join(
        f'<testcase classname="{ORDER}" name="{name}">{body}</testcase>' for name, body in entries.items())
        + "</testsuite>")
    cases, _ = read_cases([report], root=tmp_path)
    folded = fold_marked(cases, {f"{ORDER}#{name}" for name in entries})
    expected = {"surefire", "plain", "multiple", "comparison", "rerunAssertion"}
    assert {name for name in entries if folded[f"{ORDER}#{name}"] == reports.MARKED_EXPECTED} == expected
    assert all(folded[f"{ORDER}#{name}"] == reports.MARKED_ERROR for name in set(entries) - expected)
    # Unmarked tests fold as before: a failure of any type is a failure.
    assert fold(cases)[f"{ORDER}#runtime"] == "failed" and fold(cases)[f"{ORDER}#error"] == "error"


def test_fold_marks_skipped_only_when_every_invocation_was():
    cases = [Case("A", "m", "skipped"), Case("A", "m", "passed"), Case("A", "n", "skipped")]
    assert fold(cases) == {"A#m": "passed", "A#n": "skipped"}


def test_unsafe_or_broken_reports_are_unreadable(tmp_path, monkeypatch):
    secret = tmp_path.parent / f"{tmp_path.name}-secret.xml"
    secret.write_text(GOOD)
    linked = tmp_path / "target/surefire-reports/TEST-link.xml"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(secret)
    doctype = write(tmp_path / "target/surefire-reports/TEST-doctype.xml",
                    '<?xml version="1.0"?><!DOCTYPE t [<!ENTITY e "x">]>' + GOOD)
    large = write(tmp_path / "target/surefire-reports/TEST-large.xml", GOOD + " " * 200)
    good = write(tmp_path / "target/surefire-reports/TEST-good.xml", GOOD)
    monkeypatch.setattr(reports, "MAX_REPORT_BYTES", len(GOOD) + 10)
    try:
        cases, unreadable = read_cases([linked, doctype, large, good], root=tmp_path)
    finally:
        secret.unlink()
    assert cases == [Case(ORDER, "places", "passed", report="target/surefire-reports/TEST-good.xml")]
    assert [path for path, _reason in unreadable] == [linked, doctype, large]
    assert all(reason for _path, reason in unreadable)


def test_too_many_reports_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(reports, "MAX_REPORTS", 3)
    for number in range(4):
        write(tmp_path / f"target/surefire-reports/TEST-{number}.xml", GOOD)
    with pytest.raises(ReportError, match="3"):
        snapshot(tmp_path)


def test_reports_are_bounded_in_total(tmp_path, monkeypatch):
    first = write(tmp_path / "target/surefire-reports/TEST-1.xml", GOOD)
    second = write(tmp_path / "target/surefire-reports/TEST-2.xml", GOOD)
    monkeypatch.setattr(reports, "MAX_TOTAL_REPORT_BYTES", len(GOOD) + 1)
    cases, unreadable = read_cases([first, second], root=tmp_path)
    assert cases == [Case(ORDER, "places", "passed", report="target/surefire-reports/TEST-1.xml")]
    assert [path for path, _reason in unreadable] == [second]

    monkeypatch.setattr(reports, "MAX_TOTAL_REPORT_BYTES", 10 * len(GOOD))
    monkeypatch.setattr(reports, "MAX_TOTAL_CASES", 1)
    cases, unreadable = read_cases([first, second], root=tmp_path)
    assert len(cases) == 1
    assert [path for path, _reason in unreadable] == [second]


def test_snapshot_does_not_hash_a_report_beyond_the_cap(tmp_path, monkeypatch):
    large = write(tmp_path / "target/surefire-reports/TEST-large.xml", GOOD * 10)
    monkeypatch.setattr(reports, "MAX_REPORT_BYTES", len(GOOD))

    def refuse_hashing():
        raise AssertionError("a report beyond the cap was hashed")

    monkeypatch.setattr(reports.hashlib, "sha256", refuse_hashing)
    [(relative, fingerprint)] = snapshot(tmp_path).items()
    entry = os.lstat(large)
    assert fingerprint[:2] == (entry.st_mtime_ns, entry.st_ino)
    assert "size" in fingerprint[2]


def test_long_names_in_a_report_make_it_unreadable(tmp_path):
    long_class = write(tmp_path / "target/surefire-reports/TEST-1.xml",
                       f'<testsuite><testcase classname="{"c" * 4_097}" name="m"/></testsuite>')
    long_name = write(tmp_path / "target/surefire-reports/TEST-2.xml",
                      f'<testsuite><testcase classname="{ORDER}" name="{"m" * 4_097}"/></testsuite>')
    at_cap = write(tmp_path / "target/surefire-reports/TEST-3.xml",
                   f'<testsuite><testcase classname="{"c" * 4_096}" name="{"m" * 4_096}"/></testsuite>')
    cases, unreadable = read_cases([long_class, long_name, at_cap], root=tmp_path)
    assert [path for path, _reason in unreadable] == [long_class, long_name]
    assert len(cases) == 1
