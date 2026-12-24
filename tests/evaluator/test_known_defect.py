"""Tests that fail because of a defect of the target: marked with `@Tag("known-defect")` and a reason comment,
run with the others, and reported apart (REQ-131..REQ-133)."""
from __future__ import annotations

from pathlib import Path

from tests.evaluator.conftest import fake_command, format_off, java, run_eval

ORDER = "com.example.OrderIT"
DEFECT = "com.example.DefectIT"
PLACES = f"{ORDER}#places"
COMPLETES = f"{DEFECT}#completes"
TOTALS = f"{DEFECT}#totals"
ORDER_REPORT = "target/surefire-reports/TEST-com.example.OrderIT.xml"
DEFECT_REPORT = "target/surefire-reports/TEST-com.example.DefectIT.xml"
TEST_GLOB = "src/test/java/**/*.java"
REASON = "계약은 COMPLETES를 적재한다고 하는데 대상은 NULL로 남긴다"

ORDER_SOURCE = """
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-api")
    class OrderIT {
        @Test
        void places() {}
    }
"""
METHOD_MARKED = f"""
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-process")
    class DefectIT {{
        // bbtg-eval:known-defect {REASON}
        @Test
        @Tag("known-defect")
        void completes() {{}}
    }}
"""
CLASS_MARKED = f"""
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Tags;
    import org.junit.jupiter.api.Test;

    // bbtg-eval:known-defect {REASON}
    @Tags({{@Tag("event-process"), @Tag("known-defect")}})
    class DefectIT {{
        @Test
        void completes() {{}}

        @Test
        void totals() {{}}
    }}
"""
NESTED_MARKED = f"""
    package com.example;

    import org.junit.jupiter.api.Nested;
    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-process")
    @Tag("known-defect")
    // bbtg-eval:known-defect {REASON}
    class DefectIT {{
        @Nested
        class Inner {{
            @Test
            void completes() {{}}
        }}
    }}
"""
PARAMETERIZED_MARKED = f"""
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.params.ParameterizedTest;
    import org.junit.jupiter.params.provider.ValueSource;

    @Tag("event-process")
    class DefectIT {{
        // bbtg-eval:known-defect {REASON}
        @Tag("known-defect")
        @ParameterizedTest
        @ValueSource(ints = {{1, 2}})
        void completes(int game) {{}}
    }}
"""


def cases(*entries: tuple[str, str, str]) -> list[list[str]]:
    return [list(entry) for entry in entries]


def run(order: str = "passed", defect: dict[str, str] | None = None, *, exit_code: int = 0,
        defect_class: str = DEFECT) -> dict:
    """A fake run: OrderIT#places with `order`, and the DefectIT methods with the given statuses."""
    reports = {ORDER_REPORT: cases((ORDER, "places", order))}
    if defect:
        reports[DEFECT_REPORT] = cases(*((defect_class, method, status) for method, status in defect.items()))
    return {"exit_code": exit_code, "reports": reports}


def repo_with(tmp_path: Path, defect_source: str | None, *, order: bool = True, name: str = "repo") -> Path:
    folder = tmp_path / name
    if order:
        java(folder, "src/test/java/com/example/OrderIT.java", ORDER_SOURCE)
    if defect_source is not None:
        java(folder, "src/test/java/com/example/DefectIT.java", defect_source)
    return folder


def full(repo: Path, tmp_path: Path, plan: dict, *extra: str, files: tuple[str, ...] = (TEST_GLOB,),
         rules: Path | None = None):
    command = fake_command(tmp_path, plan)
    return run_eval(repo, "full", "--files", *files, "--rules", str(rules or format_off(tmp_path)),
                    "--command", command, *extra)


def format_only(repo: Path, tmp_path: Path, rules: Path | None = None):
    return run_eval(repo, "format", "--files", TEST_GLOB, "--rules",
                    str(rules or format_off(tmp_path, known_defect_reason="block")))


def entry_of(result, test: str) -> dict:
    return next(item for item in result.data["known_defects"] if item["test"] == test)


def mark_findings(result) -> list[dict]:
    return [finding for finding in result.data["findings"] if finding["rule"] == "known-defect-reason"]


def test_req131_marked_failures_are_reported_apart(tmp_path):
    repo = repo_with(tmp_path, METHOD_MARKED)

    # A marked test ending in an assertion failure, an unmarked test passing, exit code 0, two repeats: met.
    met = full(repo, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "2")
    assert met.code == 0, met.stdout
    assert met.data["known_defects"] == [{"test": COMPLETES, "reason": REASON, "runs": [
        {"index": 1, "kind": "repeat", "failed": True}, {"index": 2, "kind": "repeat", "failed": True}]}]
    assert [entry["failed"] for entry in met.data["runs"]] == [[], []]
    assert met.data["flaky"] == []
    assert "표시한 테스트 1개" in met.stdout and "마지막 반복 실행에서 실패한 것 1개" in met.stdout

    # A marked and an unmarked test both fail: unmet, and only the unmarked one is a failed test.
    both = full(repo, tmp_path, {"runs": [run("failed", {"completes": "failed"}, exit_code=0)]}, "--repeats", "1")
    assert both.code == 1, both.stdout
    assert both.data["runs"][0]["failed"] == [PLACES]

    # Every evaluated test is marked and fails: unmet, no unmarked test was executed.
    only_marked = repo_with(tmp_path, METHOD_MARKED, order=False, name="only-marked")
    alone = full(only_marked, tmp_path, {"runs": [{"reports": {DEFECT_REPORT: cases((DEFECT, "completes", "failed"))}}]},
                 "--repeats", "1")
    assert alone.code == 1, alone.stdout
    assert any("표시하지 않은 테스트가 하나도 실행되지 않았다" in problem for problem in alone.data["problems"])

    # A marked test ending in an exception (error) is an ordinary failed test.
    errored = full(repo, tmp_path, {"runs": [run(defect={"completes": "error"})]}, "--repeats", "1")
    assert errored.code == 1, errored.stdout
    assert errored.data["runs"][0]["failed"] == [COMPLETES]
    assert any("단언의 실패로 끝나야 한다" in problem for problem in errored.data["problems"])

    # The build filtered the marked test out: the method is missing (REQ-061).
    filtered = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "1")
    assert filtered.code == 1, filtered.stdout
    assert COMPLETES in filtered.data["runs"][0]["missing_tests"]
    assert any(COMPLETES in problem for problem in filtered.data["problems"])

    # A marked test reported as skipped: unmet, it was not executed.
    skipped = full(repo, tmp_path, {"runs": [run(defect={"completes": "skipped"})]}, "--repeats", "1")
    assert skipped.code == 1, skipped.stdout
    assert any("표시한 테스트가 실행되지 않았다" in problem and COMPLETES in problem
               for problem in skipped.data["problems"])

    # Only the marked test fails but the command exits non-zero: unmet (REQ-060's exit-code rule).
    nonzero = full(repo, tmp_path, {"runs": [run(defect={"completes": "failed"}, exit_code=1)]}, "--repeats", "1")
    assert nonzero.code == 1, nonzero.stdout
    assert nonzero.data["runs"][0]["failed"] == []

    # The mark on the class covers both of its methods, with the class's reason.
    class_marked = repo_with(tmp_path, CLASS_MARKED, name="class-marked")
    by_class = full(class_marked, tmp_path, {"runs": [run(defect={"completes": "failed", "totals": "failed"})]},
                    "--repeats", "1")
    assert by_class.code == 0, by_class.stdout
    assert {item["test"]: item["reason"] for item in by_class.data["known_defects"]} == {COMPLETES: REASON,
                                                                                       TOTALS: REASON}

    # The mark on the class around a @Nested class covers the nested class's method.
    nested = repo_with(tmp_path, NESTED_MARKED, name="nested")
    inner = f"{DEFECT}$Inner"
    by_outer = full(nested, tmp_path, {"runs": [{"reports": {
        ORDER_REPORT: cases((ORDER, "places", "passed")),
        "target/surefire-reports/TEST-com.example.DefectIT$Inner.xml": cases((inner, "completes", "failed"))}}]},
        "--repeats", "1")
    assert by_outer.code == 0, by_outer.stdout
    assert [item["test"] for item in by_outer.data["known_defects"]] == [f"{inner}#completes"]
    assert entry_of(by_outer, f"{inner}#completes")["reason"] == REASON

    # A marked test in a file not handed to the tool: its failure is a failure outside the evaluated tests.
    outside = full(repo, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "1",
                   files=("src/test/java/com/example/OrderIT.java",))
    assert outside.code == 1, outside.stdout
    assert outside.data["runs"][0]["failed_outside"] == [COMPLETES]
    assert outside.data["known_defects"] == []

    # The event of a context whose tagged tests are all marked: executed 0.
    events = met.data["events"]
    assert events["event-process"] == {"declared": 1, "executed": 0}
    assert events["event-api"]["executed"] == 1


def test_req132_mark_needs_a_reason_and_a_failing_test(tmp_path):
    # A tag without a reason comment: a blocking finding on the test's line, exit code 1, in format mode.
    no_reason = repo_with(tmp_path, METHOD_MARKED.replace(f"        // bbtg-eval:known-defect {REASON}\n", ""),
                          name="no-reason")
    bare = format_only(no_reason, tmp_path)
    assert bare.code == 1, bare.stdout
    [finding] = mark_findings(bare)
    assert finding["level"] == "block" and finding["file"] == "src/test/java/com/example/DefectIT.java"
    assert finding["line"] == 10   # the line of `void completes()`

    # An empty reason: the same finding.
    empty = repo_with(tmp_path, METHOD_MARKED.replace(REASON, "  "), name="empty-reason")
    assert len(mark_findings(format_only(empty, tmp_path))) == 1

    # The tag on the method, the reason only above the class (which has no tag): the same finding.
    misplaced = repo_with(tmp_path, METHOD_MARKED.replace(f"        // bbtg-eval:known-defect {REASON}\n", "")
                          .replace('@Tag("event-process")\n', f'// bbtg-eval:known-defect {REASON}\n@Tag("event-process")\n'),
                          name="misplaced")
    assert len(mark_findings(format_only(misplaced, tmp_path))) == 1

    # A mark on a test method of an abstract class: the same rule's finding.
    abstract = repo_with(tmp_path, METHOD_MARKED.replace("class DefectIT", "abstract class DefectIT"), name="abstract")
    [on_abstract] = mark_findings(format_only(abstract, tmp_path))
    assert "구체 클래스" in on_abstract["message"]

    # An ignore comment does not remove the finding.
    ignored = repo_with(tmp_path, METHOD_MARKED.replace(
        f"// bbtg-eval:known-defect {REASON}", "// bbtg-eval:ignore known-defect-reason 이유는 보고서에 있다"),
        name="ignored")
    kept = format_only(ignored, tmp_path)
    assert kept.code == 1 and len(mark_findings(kept)) == 1 and kept.data["ignored"] == 0

    # The rule switched off: no finding, and the tag without a reason is still not a marked test.
    off = format_off(tmp_path, known_defect_reason="off")
    assert mark_findings(format_only(no_reason, tmp_path, off)) == []
    unmarked = full(no_reason, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "1", rules=off)
    assert unmarked.code == 1 and unmarked.data["runs"][0]["failed"] == [COMPLETES]

    # A reason comment without the tag: not a marked test, its failure counts.
    untagged = repo_with(tmp_path, METHOD_MARKED.replace('        @Tag("known-defect")\n', ""), name="untagged")
    counted = full(untagged, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "1")
    assert counted.code == 1 and counted.data["runs"][0]["failed"] == [COMPLETES]
    assert counted.data["known_defects"] == []

    repo = repo_with(tmp_path, METHOD_MARKED)
    # A marked test that passes: unmet, the mark must come off.
    passing = full(repo, tmp_path, {"runs": [run(defect={"completes": "passed"})]}, "--repeats", "1")
    assert passing.code == 1, passing.stdout
    assert any("표시를 떼야 한다" in problem and COMPLETES in problem for problem in passing.data["problems"])
    assert entry_of(passing, COMPLETES)["runs"] == [{"index": 1, "kind": "repeat", "failed": False}]

    # Failing in the first run and passing in the second: unmet.
    once = full(repo, tmp_path, {"runs": [run(defect={"completes": "failed"}), run(defect={"completes": "passed"})]},
                "--repeats", "2")
    assert once.code == 1, once.stdout
    assert once.data["flaky"] == []

    # A marked parameterized test with one of two invocations failing: unmet, a passing invocation.
    parameterized = repo_with(tmp_path, PARAMETERIZED_MARKED, name="parameterized")
    half = full(parameterized, tmp_path, {"runs": [{"reports": {
        ORDER_REPORT: cases((ORDER, "places", "passed")),
        DEFECT_REPORT: cases((DEFECT, "completes(int)[1]", "failed"), (DEFECT, "completes(int)[2]", "passed"))}}]},
        "--repeats", "1")
    assert half.code == 1, half.stdout
    assert any("통과하는 호출이 있다" in problem for problem in half.data["problems"])
    assert half.data["runs"][0]["failed"] == []
    every = full(parameterized, tmp_path, {"runs": [{"reports": {
        ORDER_REPORT: cases((ORDER, "places", "passed")),
        DEFECT_REPORT: cases((DEFECT, "completes(int)[1]", "failed"), (DEFECT, "completes(int)[2]", "failed"))}}]},
        "--repeats", "1")
    assert every.code == 0, every.stdout

    # A marked class with one of its two methods passing: unmet.
    class_marked = repo_with(tmp_path, CLASS_MARKED, name="class-marked")
    one_passes = full(class_marked, tmp_path, {"runs": [run(defect={"completes": "failed", "totals": "passed"})]},
                      "--repeats", "1")
    assert one_passes.code == 1, one_passes.stdout

    # `bbtg-eval rules` lists the rule, its level and the form of the mark.
    listed = run_eval(tmp_path, "rules")
    row = next(line for line in listed.stdout.splitlines() if line.startswith("known-defect-reason\t"))
    _rule, kind, level, description = row.split("\t")
    assert (kind, level) == ("structure", "block")
    assert '@Tag("known-defect")' in description and "// bbtg-eval:known-defect <이유>" in description


def test_req133_fault_run_ignores_marked_tests(tmp_path):
    repo = repo_with(tmp_path, METHOD_MARKED)
    marked_fails = run(defect={"completes": "failed"})

    # Only the marked test fails, with or without the fault: unmet, no evaluated test failed in the fault run.
    powerless = full(repo, tmp_path, {"runs": [marked_fails], "when_env": {"PAYMENT_DOWN": marked_fails}},
                     "--repeats", "1", "--fault", "PAYMENT_DOWN=true")
    assert powerless.code == 1, powerless.stdout
    assert powerless.data["fault"] == {"ran": True, "reason": "", "failed": []}
    assert any("결함을 켠 실행에서 실패한 평가 대상 테스트가 없다" in problem for problem in powerless.data["problems"])
    assert [item["kind"] for item in entry_of(powerless, COMPLETES)["runs"]] == ["repeat", "fault"]

    # The marked test always fails, the unmarked one only with the fault: met, only the unmarked one failed.
    caught = full(repo, tmp_path, {"runs": [marked_fails],
                                   "when_env": {"PAYMENT_DOWN": run("failed", {"completes": "failed"}, exit_code=1)}},
                  "--repeats", "1", "--fault", "PAYMENT_DOWN=true")
    assert caught.code == 0, caught.stdout
    assert caught.data["fault"]["failed"] == [PLACES]

    # With the fault the marked test passes and the unmarked one fails: met (recorded, never judged).
    flipped = full(repo, tmp_path, {"runs": [marked_fails],
                                    "when_env": {"PAYMENT_DOWN": run("failed", {"completes": "passed"}, exit_code=1)}},
                   "--repeats", "1", "--fault", "PAYMENT_DOWN=true")
    assert flipped.code == 0, flipped.stdout
    assert entry_of(flipped, COMPLETES)["runs"] == [{"index": 1, "kind": "repeat", "failed": True},
                                                    {"index": 2, "kind": "fault", "failed": False}]
