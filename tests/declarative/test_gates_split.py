"""The gates in two steps (plan Task 3; REQ-013, REQ-027).

``validate_attempt`` runs the gates that need no test run (paths, static,
compile, template); ``run_attempt`` runs green and coverage on what it left.
``check_attempt`` is the two in a row. ``surefire_failures`` reads the failure
messages of a surefire report, with the expected and actual status code when
the message is RestAssured's.

The fakes (build runner, coverage reader, repository fixtures) are those of
``tests/test_gates.py``.
"""

from __future__ import annotations

import dataclasses

import test_gates as tg
from agentic_bbtg import gates
from test_gates import base, repo, tpl  # noqa: F401  (fixtures)

STATUS_MESSAGE = "1 expectation failed.&#10;Expected status code &lt;400&gt; but was &lt;404&gt;."


def _suite(*cases: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<testsuite name="{tg.FQCN}" tests="{len(cases)}">' + "".join(cases) + "</testsuite>")


def _case(name: str, inner: str = "") -> str:
    return f'<testcase name="{name}" classname="{tg.FQCN}" time="0.1">{inner}</testcase>'


# ------------------------------------------------------------------ surefire_failures

def test_surefire_failures_reads_expected_and_actual():
    xml = _suite(_case("badRequest_code400",
                       f'<failure message="{STATUS_MESSAGE}" type="java.lang.AssertionError"/>'))
    [failure] = gates.surefire_failures(xml)
    assert failure.case == "badRequest_code400"
    assert failure.expected_status == 400 and failure.actual_status == 404
    assert "Expected status code <400> but was <404>" in failure.message


def test_surefire_failures_keeps_message_when_format_differs():
    xml = _suite(_case("happyPath_code200", '<failure message="boom" type="java.lang.AssertionError"/>'))
    [failure] = gates.surefire_failures(xml)
    assert failure == gates.CaseFailure("happyPath_code200", "boom", None, None)


def test_surefire_failures_lists_every_failed_case_in_order():
    xml = _suite(
        _case("first", f'<failure message="{STATUS_MESSAGE}"/>'),
        _case("passes"),
        _case("ignored", "<skipped/>"),
        _case("second", '<failure message="Expected status code &lt;200&gt; but was &lt;500&gt;."/>'))
    failures = gates.surefire_failures(xml)
    assert [(f.case, f.expected_status, f.actual_status) for f in failures] == [
        ("first", 400, 404), ("second", 200, 500)]


def test_surefire_failures_reads_error_elements():
    xml = _suite(_case("crashes", '<error message="Connection refused" type="java.net.ConnectException"/>'))
    assert gates.surefire_failures(xml) == [
        gates.CaseFailure("crashes", "Connection refused", None, None)]


def test_surefire_failures_reads_the_element_text_without_a_message_attribute():
    text = ("java.lang.AssertionError: 1 expectation failed.\n"
            "Expected status code &lt;400&gt; but was &lt;404&gt;.\n\tat Some.java:12")
    xml = _suite(_case("badRequest_code400", f'<failure type="java.lang.AssertionError">{text}</failure>'))
    [failure] = gates.surefire_failures(xml)
    assert failure.expected_status == 400 and failure.actual_status == 404
    assert failure.message.startswith("java.lang.AssertionError: 1 expectation failed.")


def test_surefire_failures_reads_statuses_from_the_text_when_the_attribute_has_none():
    xml = _suite(_case("badRequest_code400",
                       '<failure message="1 expectation failed.">Expected status code &lt;400&gt; '
                       "but was &lt;404&gt;.</failure>"))
    [failure] = gates.surefire_failures(xml)
    assert failure.message == "1 expectation failed."
    assert (failure.expected_status, failure.actual_status) == (400, 404)


def test_surefire_failures_of_unreadable_xml_is_empty():
    assert gates.surefire_failures("") == []
    assert gates.surefire_failures("<testsuite><testcase name='a'>") == []
    assert gates.surefire_failures("not xml at all") == []
    # entity declarations are refused like everywhere else in the gates
    assert gates.surefire_failures('<!DOCTYPE x [<!ENTITY e "x">]><testsuite/>') == []
    assert gates.surefire_failures(_suite(_case("passes"))) == []


def test_surefire_failures_keeps_non_ascii_messages_and_caps_long_ones():
    xml = _suite(_case("korean", '<failure message="상태 코드가 다릅니다"/>'),
                 _case("long", f'<failure message="{"x" * 50_000}"/>'))
    korean, long = gates.surefire_failures(xml)
    assert korean.message == "상태 코드가 다릅니다"
    assert len(long.message) <= gates.MAX_FAILURE_MESSAGE_CHARS + 1


# ------------------------------------------------------------------ validate, then run

def _ctx(repo, base, work, runner, coverage=None):
    return gates.make_gate_context(work, tg._cfg(), runner, repo=repo, base=base,
                                   coverage_reader=coverage or tg.FakeCoverage(tg.NEW_COV),
                                   base_coverage=tg.BASE_COV)


def _work(tmp_path, name="work"):
    work = tmp_path / name
    work.mkdir()
    return work


def _names_and_statuses(result):
    return [(g.name, g.status, g.reason) for g in result.gates]


def test_validate_then_run_equals_check_attempt(repo, base, tpl, tmp_path):
    target = tg._gate_target(tpl, base)
    for outcomes in ((True, True, True), (True, False), ("skip",)):
        tag = "-".join(str(o) for o in outcomes)
        split_work, whole_work = _work(tmp_path, f"split-{tag}"), _work(tmp_path, f"whole-{tag}")
        split_ctx = _ctx(repo, base, split_work, tg.FakeRunner(split_work, outcomes=outcomes))
        whole_ctx = _ctx(repo, base, whole_work, tg.FakeRunner(whole_work, outcomes=outcomes))

        validated = gates.validate_attempt(target, target.files, 1, split_ctx)
        split = gates.run_attempt(validated, split_ctx)
        whole = gates.check_attempt(target, target.files, 1, whole_ctx)

        assert _names_and_statuses(split) == _names_and_statuses(whole)
        assert [g.name for g in split.gates] == list(gates.GATE_NAMES)
        assert (split.target, split.attempt, split.files, split.passed, split.reason) == \
               (whole.target, whole.attempt, whole.files, whole.passed, whole.reason)
        # the commit id carries the commit time, so two commits of the same files differ
        # by it: the split keeps validation's commit, and both commits hold the same tree
        assert split.head == validated.head
        assert tg._git(repo, "rev-parse", f"{split.head}^{{tree}}") == \
               tg._git(repo, "rev-parse", f"{whole.head}^{{tree}}")
        assert tg._git(repo, "rev-parse", f"{split.head}^") == base
        assert split_ctx.runner.calls and len(split_ctx.runner.calls) == len(whole_ctx.runner.calls)


def test_validate_runs_only_the_gates_before_the_tests(repo, base, tpl, tmp_path):
    work = _work(tmp_path)
    runner = tg.FakeRunner(work)
    target = tg._gate_target(tpl, base)
    validated = gates.validate_attempt(target, target.files, 1, _ctx(repo, base, work, runner))
    assert validated.ok is True
    assert [(g.name, g.status) for g in validated.gates] == [
        ("paths", "pass"), ("static", "pass"), ("compile", "pass"), ("template", "pass")]
    assert validated.fqcn == tg.FQCN and tuple(sorted(validated.ids)) == tg.TEST_IDS
    assert (work / validated.compile_tree / "pom.xml").is_file()
    assert len(runner.calls) == 1 and "test-compile" in runner.calls[0]


def test_validate_failure_does_not_run_tests(repo, base, tpl, tmp_path):
    work = _work(tmp_path)
    runner = tg.FakeRunner(work, compile_rc=1)
    coverage = tg.FakeCoverage(tg.NEW_COV)
    ctx = _ctx(repo, base, work, runner, coverage)
    target = tg._gate_target(tpl, base)

    validated = gates.validate_attempt(target, target.files, 1, ctx)
    assert validated.ok is False
    assert [(g.name, g.status) for g in validated.gates] == [
        ("paths", "pass"), ("static", "pass"), ("compile", "fail"), ("template", "not-run")]

    result = gates.run_attempt(validated, ctx)  # running anyway runs nothing
    assert _names_and_statuses(result)[:6] == [
        ("paths", "pass", ""), ("static", "pass", ""), ("compile", "fail", "compile-error"),
        ("template", "not-run", "earlier-gate-failed"), ("green", "not-run", "earlier-gate-failed"),
        ("coverage", "not-run", "earlier-gate-failed")]
    assert result.passed is False and result.retryable is True
    assert [c for c in runner.calls if "test-compile" not in c] == []
    assert coverage.calls == []


def test_run_attempt_can_follow_one_validation_twice(repo, base, tpl, tmp_path):
    """A failed run does not spend the validation: nothing of it is changed."""
    work = _work(tmp_path)
    runner = tg.FakeRunner(work, outcomes=(False, True, True, True))
    ctx = _ctx(repo, base, work, runner)
    target = tg._gate_target(tpl, base)
    validated = gates.validate_attempt(target, target.files, 1, ctx)
    before = dataclasses.replace(validated, gates=list(validated.gates))

    first = gates.run_attempt(validated, ctx)
    second = gates.run_attempt(validated, ctx)

    assert first.reason == "green:failing" and second.passed is True
    assert validated == before
    assert sum("test-compile" in c for c in runner.calls) == 1


class _MessageRunner(tg.FakeRunner):
    """Fails the first case of every test run with RestAssured's status message."""

    def run(self, command, timeout):
        res = super().run(command, timeout)
        if "test-compile" not in command:
            report = self.root / self._tree(command) / "target" / "surefire-reports" / f"TEST-{tg.FQCN}.xml"
            report.write_text(_suite(
                _case(tg.CASES[0], f'<failure message="{STATUS_MESSAGE}" type="java.lang.AssertionError"/>'),
                _case(tg.CASES[1])))
        return res


def test_green_failure_detail_names_the_failed_cases(repo, base, tpl, tmp_path):
    work = _work(tmp_path)
    ctx = _ctx(repo, base, work, _MessageRunner(work, outcomes=(False,)))
    target = tg._gate_target(tpl, base)
    result = gates.check_attempt(target, target.files, 1, ctx)
    green = result.failed_gate()
    assert green.name == "green" and green.reason == "failing"
    assert len(green.detail["runs"]) == 1 and green.detail["runs"][0]["failed"] == [tg.CASES[0]]
    assert green.detail["failures"] == [{
        "case": tg.CASES[0], "expected_status": 400, "actual_status": 404,
        "message": "1 expectation failed.\nExpected status code <400> but was <404>."}]


def test_green_failure_without_a_report_has_no_failures(repo, base, tpl, tmp_path):
    work = _work(tmp_path)
    ctx = _ctx(repo, base, work, tg.FakeRunner(work, outcomes=("timeout",)))
    target = tg._gate_target(tpl, base)
    green = gates.check_attempt(target, target.files, 1, ctx).failed_gate()
    assert green.reason == "timeout" and green.detail["failures"] == []


def test_make_gate_context_refuses_what_run_gates_refuses(repo, base, tmp_path):
    import pytest
    work = _work(tmp_path)
    with pytest.raises(gates.GateError, match="coverage reader"):
        gates.make_gate_context(work, tg._cfg(), tg.FakeRunner(work), repo=repo, base=base,
                                coverage_reader=None, base_coverage=tg.BASE_COV)
    with pytest.raises(gates.GateError, match="build root"):
        gates.make_gate_context(tmp_path / "absent", tg._cfg(), tg.FakeRunner(work), repo=repo,
                                base=base, coverage_reader=tg.FakeCoverage(), base_coverage=None)


# ------------------------------------------------------------------ failure messages and the secret scan (D-45)

def _fake_secret() -> str:
    return "FAKE-SECRET-" + "0" * 24   # assembled at run time (D-25)


class _LeakyMessageRunner(tg.FakeRunner):
    """Fails two cases: one message quotes a credential the SUT answered with,
    the other is RestAssured's plain status message."""

    def run(self, command, timeout):
        res = super().run(command, timeout)
        if "test-compile" not in command:
            report = self.root / self._tree(command) / "target" / "surefire-reports" / f"TEST-{tg.FQCN}.xml"
            leaked = ("1 expectation failed.&#10;Expected status code &lt;200&gt; but was &lt;401&gt;."
                      f"&#10;Response body: token={_fake_secret()}")
            report.write_text(_suite(
                _case(tg.CASES[0], f'<failure message="{leaked}" type="java.lang.AssertionError"/>'),
                _case(tg.CASES[1], f'<failure message="{STATUS_MESSAGE}" type="java.lang.AssertionError"/>')))
        return res


def test_gates_json_is_written_when_a_failure_message_quotes_a_secret(repo, base, tpl, tmp_path, bare_remote):
    """The existing ``run`` path: the green gate's detail goes into gates.json,
    and every write to the records ref is scanned. A failure message that
    quotes a secret must not make that write be refused."""
    from agentic_bbtg.gitstore import RefStore
    from agentic_bbtg.guardrails import secrets as secret_scan
    from agentic_bbtg.progress import RunArtifacts

    scanner = secret_scan.Scanner((("SUT_TOKEN", _fake_secret()),))
    work = _work(tmp_path)
    ctx = _ctx(repo, base, work, _LeakyMessageRunner(work, outcomes=(False,)))
    target = tg._gate_target(tpl, base)
    with secret_scan.active(scanner):
        result = gates.check_attempt(target, target.files, 1, ctx)
        outcome = gates.TargetOutcome(target, [result], max_attempts=3, passed=False,
                                      abandoned=True, reason=result.reason)
        document = gates.GatesResult("run-1", [outcome], ctx.green_runs, 3,
                                     ctx.static_engine).document()
        artifacts = RunArtifacts(RefStore(str(bare_remote), "agentic-bbtg/records", tmp_path / "w"),
                                 "run-1", buffer_dir=tmp_path / "buf")
        artifacts.write_json("gates", document)     # SecretRefused before the fix
        written = artifacts.read_json("gates")

    assert scanner.hits == []
    green = result.failed_gate()
    assert green.name == "green" and green.reason == "failing"
    assert green.detail["failures"] == [
        {"case": tg.CASES[0], "message": gates.WITHHELD_MESSAGE, "expected_status": 200,
         "actual_status": 401},
        {"case": tg.CASES[1], "expected_status": 400, "actual_status": 404,
         "message": "1 expectation failed.\nExpected status code <400> but was <404>."}]
    assert _fake_secret() not in str(written)
    [stored] = [g for g in written["targets"][0]["gates"] if g["name"] == "green"]
    assert stored["detail"]["failures"] == green.detail["failures"]


def test_failure_messages_are_kept_when_no_scanner_is_active(repo, base, tpl, tmp_path):
    work = _work(tmp_path)
    ctx = _ctx(repo, base, work, _LeakyMessageRunner(work, outcomes=(False,)))
    target = tg._gate_target(tpl, base)
    green = gates.check_attempt(target, target.files, 1, ctx).failed_gate()
    assert _fake_secret() in green.detail["failures"][0]["message"]
