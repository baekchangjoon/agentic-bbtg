"""Tests that fail because of a defect of the target: marked with `@Tag("known-defect")` and a reason comment,
run with the others, and reported apart (REQ-131..REQ-133)."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from evaluator.java_source import parse_java
from evaluator.selection import Selection
from evaluator.structure.known_defect import Marks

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


OVERLOADED_MARKED = f"""
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;
    import org.junit.jupiter.params.ParameterizedTest;
    import org.junit.jupiter.params.provider.ValueSource;

    @Tag("event-process")
    class DefectIT {{
        // bbtg-eval:known-defect {REASON}
        @Tag("known-defect")
        @ParameterizedTest
        @ValueSource(ints = {{1, 2}})
        void completes(int game) {{}}

        @Test
        void completes() {{}}
    }}
"""
OTHER_BASE = """
    package com.other;

    import org.junit.jupiter.api.Test;

    abstract class Base {
        @Test
        void inherited() {}
    }
"""
OTHER_CHILD = """
    package com.other;

    import org.junit.jupiter.api.Test;

    class ChildIT extends Base {
        @Test
        void own() {}
    }
"""
MARKED_BASE = f"""
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    // bbtg-eval:known-defect {REASON}
    @Tag("known-defect")
    class Base {{
        @Test
        void inherited() {{}}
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

    # A marked test ending in a failure that is not an assertion failure (another exception's type, a timeout of a
    # wait, no type at all) is an ordinary failed test.
    for status in ("failed:java.lang.RuntimeException", "failed:org.awaitility.core.ConditionTimeoutException",
                   "failed-untyped"):
        other = full(repo, tmp_path, {"runs": [run(defect={"completes": status})]}, "--repeats", "1")
        assert other.code == 1, (status, other.stdout)
        assert other.data["runs"][0]["failed"] == [COMPLETES], status

    # A marked parameterized test and an unmarked test of the same name in one class, both failing: the report name
    # is the same, so the method mark is not accepted.
    overloaded = repo_with(tmp_path, OVERLOADED_MARKED, name="overloaded")
    collided = full(overloaded, tmp_path, {"runs": [{"reports": {
        ORDER_REPORT: cases((ORDER, "places", "passed")),
        DEFECT_REPORT: cases((DEFECT, "completes(int)[1]", "failed"), (DEFECT, "completes(int)[2]", "failed"),
                             (DEFECT, "completes()", "failed"))}}]}, "--repeats", "1")
    assert collided.code == 1, collided.stdout
    assert collided.data["runs"][0]["failed"] == [COMPLETES] and collided.data["known_defects"] == []

    # Two evaluated files declare the same class name, only one with a class mark: no test of that name is marked.
    twins = repo_with(tmp_path, METHOD_MARKED.replace(f"        // bbtg-eval:known-defect {REASON}\n", "")
                      .replace('        @Tag("known-defect")\n', ""), name="twins")
    java(twins, "other/src/test/java/com/example/DefectIT.java", CLASS_MARKED)
    twin = full(twins, tmp_path, {"runs": [run(defect={"completes": "failed", "totals": "failed"})]}, "--repeats", "1",
                files=(TEST_GLOB, "other/src/test/java/**/*.java"))
    assert twin.code == 1, twin.stdout
    assert twin.data["known_defects"] == [] and COMPLETES in twin.data["runs"][0]["failed"]

    # A test of another package inherits an abstract class whose simple name is that of a marked concrete class: the
    # ambiguous superclass is no source of a mark.
    ambiguous = repo_with(tmp_path, None, name="ambiguous")
    java(ambiguous, "src/test/java/com/example/Base.java", MARKED_BASE)
    java(ambiguous, "src/test/java/com/other/Base.java", OTHER_BASE)
    java(ambiguous, "src/test/java/com/other/ChildIT.java", OTHER_CHILD)
    inherited = full(ambiguous, tmp_path, {"runs": [{"reports": {
        ORDER_REPORT: cases((ORDER, "places", "passed")),
        "target/surefire-reports/TEST-com.example.Base.xml": cases(("com.example.Base", "inherited", "failed")),
        "target/surefire-reports/TEST-com.other.ChildIT.xml": cases(("com.other.ChildIT", "inherited", "failed"),
                                                                    ("com.other.ChildIT", "own", "passed"))}}]},
        "--repeats", "1")
    assert inherited.code == 1, inherited.stdout
    assert inherited.data["runs"][0]["failed"] == ["com.other.ChildIT#inherited"], inherited.stdout
    assert [item["test"] for item in inherited.data["known_defects"]] == ["com.example.Base#inherited"]

    # At most 200 marked tests are listed; the number of the rest is given.
    many = repo_with(tmp_path, CLASS_MARKED.replace("        @Test\n        void totals() {}\n", "").replace(
        "        @Test\n        void completes() {}\n",
        "".join(f"        @Test\n        void case{index}() {{}}\n" for index in range(201))), name="many")
    crowded = full(many, tmp_path, {"runs": [run(defect={f"case{index}": "failed" for index in range(201)})]},
                   "--repeats", "1")
    assert crowded.code == 0, crowded.stdout
    assert len(crowded.data["known_defects"]) == 200 and crowded.data["known_defects_more"] == 1
    assert "표시한 테스트 201개" in crowded.stdout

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
    empty_result = format_only(empty, tmp_path)
    assert empty_result.code == 1 and [finding["level"] for finding in mark_findings(empty_result)] == ["block"]

    # A reason longer than 500 characters, or holding a control or line-separating character: no reason, and the
    # reason is not written into the result.
    for bad_reason in ("x" * 501, "계약과 다르다\u2028숨긴 줄", "계약과 다르다\u0085숨긴 줄", "계약과\u200b다르다",
                       "계약과\t다르다"):
        bad = repo_with(tmp_path, METHOD_MARKED.replace(REASON, bad_reason), name="bad-reason")
        flagged = format_only(bad, tmp_path)
        assert flagged.code == 1 and [finding["level"] for finding in mark_findings(flagged)] == ["block"], bad_reason
        assert bad_reason not in json.dumps(flagged.data, ensure_ascii=False) and bad_reason not in flagged.stdout
        not_marked = full(bad, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "1")
        assert not_marked.code == 1 and not_marked.data["known_defects"] == [], bad_reason
        assert bad_reason not in json.dumps(not_marked.data, ensure_ascii=False)
        shutil.rmtree(bad)
    long_but_allowed = repo_with(tmp_path, METHOD_MARKED.replace(REASON, "x" * 500), name="long-reason")
    assert mark_findings(format_only(long_but_allowed, tmp_path)) == []

    # A mark on one of two overloaded test methods: the same rule's finding.
    overloaded = repo_with(tmp_path, OVERLOADED_MARKED, name="overloaded")
    [on_overload] = mark_findings(format_only(overloaded, tmp_path))
    assert on_overload["level"] == "block" and "같은 이름" in on_overload["message"]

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


def test_marks_stay_linear_on_a_hostile_number_of_methods_and_names(tmp_path):
    """20 000 test methods in one class and 20 000 report names: answered within a few seconds."""
    methods = "".join(f"    @Test\n    void m{index}() {{}}\n" for index in range(20_000))
    path = java(tmp_path, "src/test/java/com/example/HugeIT.java", f"""
package com.example;

import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

class HugeIT {{
    // bbtg-eval:known-defect {REASON}
    @Test
    @Tag("known-defect")
    void marked() {{}}
{methods}}}
""")
    selection = Selection([parse_java(path, tmp_path)], [])
    started = time.monotonic()
    marks = Marks(selection)
    reasons = [marks.reason(f"com.example.HugeIT#m{index}") for index in range(20_000)]
    assert time.monotonic() - started < 5
    assert set(reasons) == {None} and marks.reason("com.example.HugeIT#marked") == REASON
