"""Tests that fail because of a defect of the target: their class is marked with `@Tag("suspected-defect")` and a
reason comment; they run with the others and are reported apart (REQ-131..REQ-133). Marks are class-level only."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from evaluator.java_source import parse_java
from evaluator.selection import Selection
from evaluator.structure.suspected_defect import Marks

from tests.evaluator.conftest import fake_command, format_off, java, run_eval

ORDER = "com.example.OrderIT"
DEFECT = "com.example.DefectIT"
PLACES = f"{ORDER}#places"
COMPLETES = f"{DEFECT}#completes"
TOTALS = f"{DEFECT}#totals"
ORDER_REPORT = "target/surefire-reports/TEST-com.example.OrderIT.xml"
DEFECT_REPORT = "target/surefire-reports/TEST-com.example.DefectIT.xml"
TEST_GLOB = "src/test/java/**/*.java"
DEFECT_FILE = "src/test/java/com/example/DefectIT.java"
REASON = "계약은 COMPLETES를 적재한다고 하는데 대상은 NULL로 남긴다"
REASON_LINE = f"// bbtg-eval:suspected-defect {REASON}\n"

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
MARKED = f"""
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    {REASON_LINE.strip()}
    @Tag("event-process")
    @Tag("suspected-defect")
    class DefectIT {{
        @Test
        void completes() {{}}
    }}
"""
"""A marked class with one test; the class name is on line 9."""
CLASS_MARKED = f"""
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Tags;
    import org.junit.jupiter.api.Test;

    {REASON_LINE.strip()}
    @Tags({{@Tag("event-process"), @Tag("suspected-defect")}})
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
    @Tag("suspected-defect")
    {REASON_LINE.strip()}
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

    {REASON_LINE.strip()}
    @Tag("event-process")
    @Tag("suspected-defect")
    class DefectIT {{
        @ParameterizedTest
        @ValueSource(ints = {{1, 2}})
        void completes(int game) {{}}
    }}
"""
METHOD_ONLY = f"""
    package com.example;

    import org.junit.jupiter.api.Tag;
    import org.junit.jupiter.api.Test;

    @Tag("event-process")
    class DefectIT {{
        {REASON_LINE.strip()}
        @Test
        @Tag("suspected-defect")
        void completes() {{}}
    }}
"""
"""A tag and a reason on a method only: no mark; the method name is on line 11."""
SUBCLASS = """
    package com.example;

    import org.junit.jupiter.api.Test;

    class SubIT extends DefectIT {
        @Test
        void own() {}
    }
"""
UNSELECTED_SUPER_OVERLOAD = f"""
    package p;

    import org.junit.jupiter.api.*;

    class C extends Base {{
        {REASON_LINE.strip()}
        @Test
        @Tag("suspected-defect")
        void totals() {{}}
    }}
"""
"""Break experiment 1g: a method mark, and an unmarked `totals(int)` in a superclass the tool is not given."""
WILDCARD_CHILD = """
    package p;

    import org.junit.jupiter.api.*;

    class C extends Base {
        @Test
        void own() {}
    }
"""
OTHER_PACKAGE_MARKED_BASE = f"""
    package q;

    import org.junit.jupiter.api.*;

    {REASON_LINE.strip()}
    @Tag("suspected-defect")
    class Base {{
        @Test
        void t() {{}}
    }}
"""
"""Break experiment 1h: `p.C extends Base` (p.Base not given) and a marked `q.Base` of the same simple name."""


DOLLAR_TOP_LEVEL = """
    package com.example;

    import org.junit.jupiter.api.Nested;
    import org.junit.jupiter.api.Test;

    @Nested
    class DefectIT$Inner {
        @Test
        void t() {}
    }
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
        java(folder, DEFECT_FILE, defect_source)
    return folder


def full(repo: Path, tmp_path: Path, plan: dict, *extra: str, files: tuple[str, ...] = (TEST_GLOB,),
         rules: Path | None = None):
    command = fake_command(tmp_path, plan)
    return run_eval(repo, "full", "--files", *files, "--rules", str(rules or format_off(tmp_path)),
                    "--command", command, *extra)


def format_only(repo: Path, tmp_path: Path, rules: Path | None = None):
    return run_eval(repo, "format", "--files", TEST_GLOB, "--rules",
                    str(rules or format_off(tmp_path, suspected_defect_reason="block")))


def entry_of(result, test: str) -> dict:
    return next(item for item in result.data["suspected_defects"] if item["test"] == test)


def mark_findings(result) -> list[dict]:
    return [finding for finding in result.data["findings"] if finding["rule"] == "suspected-defect-reason"]


def test_req131_marked_failures_are_reported_apart(tmp_path):
    repo = repo_with(tmp_path, MARKED)

    # A test of a marked class ending in an assertion failure, an unmarked test passing, exit code 0, two repeats.
    met = full(repo, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "2")
    assert met.code == 0, met.stdout
    assert met.data["suspected_defects"] == [{"test": COMPLETES, "reason": REASON, "runs": [
        {"index": 1, "kind": "repeat", "failed": True}, {"index": 2, "kind": "repeat", "failed": True}]}]
    assert [entry["failed"] for entry in met.data["runs"]] == [[], []]
    assert met.data["flaky"] == []
    assert "표시한 테스트 1개" in met.stdout and "마지막 반복 실행에서 실패한 것 1개" in met.stdout

    # A marked and an unmarked test both fail: unmet, and only the unmarked one is a failed test.
    both = full(repo, tmp_path, {"runs": [run("failed", {"completes": "failed"}, exit_code=0)]}, "--repeats", "1")
    assert both.code == 1, both.stdout
    assert both.data["runs"][0]["failed"] == [PLACES]

    # Every evaluated test is marked and fails: unmet, no unmarked test was executed.
    only_marked = repo_with(tmp_path, MARKED, order=False, name="only-marked")
    alone = full(only_marked, tmp_path, {"runs": [{"reports": {DEFECT_REPORT: cases((DEFECT, "completes", "failed"))}}]},
                 "--repeats", "1")
    assert alone.code == 1, alone.stdout
    assert any("표시하지 않은 테스트가 하나도 실행되지 않았다" in problem for problem in alone.data["problems"])

    # A marked test ending in an exception (error) is an ordinary failed test.
    errored = full(repo, tmp_path, {"runs": [run(defect={"completes": "error"})]}, "--repeats", "1")
    assert errored.code == 1, errored.stdout
    assert errored.data["runs"][0]["failed"] == [COMPLETES]
    assert any("단언의 실패로 끝나야 한다" in problem for problem in errored.data["problems"])

    # A failure that is not an assertion failure (another exception's type, a timeout of a wait, no type at all).
    for status in ("failed:java.lang.RuntimeException", "failed:org.awaitility.core.ConditionTimeoutException",
                   "failed-untyped"):
        other = full(repo, tmp_path, {"runs": [run(defect={"completes": status})]}, "--repeats", "1")
        assert other.code == 1, (status, other.stdout)
        assert other.data["runs"][0]["failed"] == [COMPLETES], status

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

    # The class's mark covers both of its methods, with the class's reason.
    class_marked = repo_with(tmp_path, CLASS_MARKED, name="class-marked")
    by_class = full(class_marked, tmp_path, {"runs": [run(defect={"completes": "failed", "totals": "failed"})]},
                    "--repeats", "1")
    assert by_class.code == 0, by_class.stdout
    assert {item["test"]: item["reason"] for item in by_class.data["suspected_defects"]} == {COMPLETES: REASON,
                                                                                       TOTALS: REASON}

    # The mark on the class around a @Nested class covers the nested class's method.
    nested = repo_with(tmp_path, NESTED_MARKED, name="nested")
    inner = f"{DEFECT}$Inner"
    by_outer = full(nested, tmp_path, {"runs": [{"reports": {
        ORDER_REPORT: cases((ORDER, "places", "passed")),
        "target/surefire-reports/TEST-com.example.DefectIT$Inner.xml": cases((inner, "completes", "failed"))}}]},
        "--repeats", "1")
    assert by_outer.code == 0, by_outer.stdout
    assert [item["test"] for item in by_outer.data["suspected_defects"]] == [f"{inner}#completes"]
    assert entry_of(by_outer, f"{inner}#completes")["reason"] == REASON

    # A tag and a reason on a method only (the class has none): not marked, the failure counts.
    method_only = repo_with(tmp_path, METHOD_ONLY, name="method-only")
    on_method = full(method_only, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "1")
    assert on_method.code == 1, on_method.stdout
    assert on_method.data["runs"][0]["failed"] == [COMPLETES] and on_method.data["suspected_defects"] == []

    # A subclass (unmarked) of a marked class: the superclass's mark is not inherited.
    subclassed = repo_with(tmp_path, MARKED, name="subclassed")
    java(subclassed, "src/test/java/com/example/SubIT.java", SUBCLASS)
    sub = "com.example.SubIT"
    inherited = full(subclassed, tmp_path, {"runs": [{"reports": {
        ORDER_REPORT: cases((ORDER, "places", "passed")),
        DEFECT_REPORT: cases((DEFECT, "completes", "failed")),
        "target/surefire-reports/TEST-com.example.SubIT.xml": cases((sub, "completes", "failed"),
                                                                    (sub, "own", "passed"))}}]}, "--repeats", "1")
    assert inherited.code == 1, inherited.stdout
    assert inherited.data["runs"][0]["failed"] == [f"{sub}#completes"]
    assert [item["test"] for item in inherited.data["suspected_defects"]] == [COMPLETES]

    # Two evaluated files declare the same class name, only one with a class mark: no test of that name is marked.
    twins = repo_with(tmp_path, ORDER_SOURCE.replace("OrderIT", "DefectIT").replace("places", "completes"),
                      name="twins")
    java(twins, "src/test/java/com/example/OrderIT.java", ORDER_SOURCE)
    java(twins, "other/src/test/java/com/example/DefectIT.java", CLASS_MARKED)
    twin = full(twins, tmp_path, {"runs": [run(defect={"completes": "failed", "totals": "failed"})]}, "--repeats", "1",
                files=(TEST_GLOB, "other/src/test/java/**/*.java"))
    assert twin.code == 1, twin.stdout
    assert twin.data["suspected_defects"] == [] and COMPLETES in twin.data["runs"][0]["failed"]
    assert (f"표시한 클래스 {DEFECT}: 평가 대상 파일 둘 이상에 같은 이름의 클래스가 있어 표시로 보지 않았다"
            in twin.data["problems"])

    # Two report files of one run hold cases of the marked class's name (another module's class of the same name,
    # not handed over): not marked. A collision in one repeat unmarks the class in every run.
    other_module = "other-module/target/surefire-reports/TEST-com.example.DefectIT.xml"
    collision = {"reports": {ORDER_REPORT: cases((ORDER, "places", "passed")),
                             DEFECT_REPORT: cases((DEFECT, "completes", "failed")),
                             other_module: cases((DEFECT, "completes", "failed"))}}
    collided = full(repo, tmp_path, {"runs": [collision, run(defect={"completes": "failed"})]}, "--repeats", "2")
    assert collided.code == 1, collided.stdout
    assert [entry["failed"] for entry in collided.data["runs"]] == [[COMPLETES], [COMPLETES]]
    assert collided.data["suspected_defects"] == []
    assert (f"표시한 클래스 {DEFECT}의 테스트가 한 실행의 결과 보고서 파일 둘 이상에 있어 표시로 보지 않았다"
            in collided.data["problems"])

    # The marked class's tests always fail and only the fault run writes a second report file of its name: the
    # marked class still counts for nothing in the fault decision.
    marked_fails = run(defect={"completes": "failed"})
    fault_collision = {"exit_code": 1, "reports": {**collision["reports"]}}
    fault_only = full(repo, tmp_path, {"runs": [marked_fails], "when_env": {"PAYMENT_DOWN": fault_collision}},
                      "--repeats", "1", "--fault", "PAYMENT_DOWN=true")
    assert fault_only.code == 1, fault_only.stdout
    assert fault_only.data["fault"]["failed"] == []
    assert any("결함을 켠 실행에서 실패한 평가 대상 테스트가 없다" in problem for problem in fault_only.data["problems"])

    # A top-level class literally named `DefectIT$Inner` in another file, carrying `@Nested`: the class `DefectIT`'s
    # mark does not reach it (it is not declared inside that class).
    dollar = repo_with(tmp_path, CLASS_MARKED, name="dollar")
    java(dollar, "src/test/java/com/example/DefectIT$Inner.java", DOLLAR_TOP_LEVEL)
    dollar_name = f"{DEFECT}$Inner"
    impostor = full(dollar, tmp_path, {"runs": [{"reports": {
        ORDER_REPORT: cases((ORDER, "places", "passed")),
        DEFECT_REPORT: cases((DEFECT, "completes", "failed"), (DEFECT, "totals", "failed")),
        "target/surefire-reports/TEST-com.example.DefectIT$Inner.xml": cases((dollar_name, "t", "failed"))}}]},
        "--repeats", "1")
    assert impostor.code == 1, impostor.stdout
    assert impostor.data["runs"][0]["failed"] == [f"{dollar_name}#t"]

    # A marked class in a file not handed to the tool: its failure is a failure outside the evaluated tests.
    outside = full(repo, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "1",
                   files=("src/test/java/com/example/OrderIT.java",))
    assert outside.code == 1, outside.stdout
    assert outside.data["runs"][0]["failed_outside"] == [COMPLETES]
    assert outside.data["suspected_defects"] == []

    # At most 200 marked tests are listed; the number of the rest is given.
    many = repo_with(tmp_path, CLASS_MARKED.replace("        @Test\n        void totals() {}\n", "").replace(
        "        @Test\n        void completes() {}\n",
        "".join(f"        @Test\n        void case{index}() {{}}\n" for index in range(201))), name="many")
    crowded = full(many, tmp_path, {"runs": [run(defect={f"case{index}": "failed" for index in range(201)})]},
                   "--repeats", "1")
    assert crowded.code == 0, crowded.stdout
    assert len(crowded.data["suspected_defects"]) == 200 and crowded.data["suspected_defects_more"] == 1
    assert "표시한 테스트 201개" in crowded.stdout

    # The event of a context whose tagged tests are all marked: executed 0.
    events = met.data["events"]
    assert events["event-process"] == {"declared": 1, "executed": 0}
    assert events["event-api"]["executed"] == 1


def test_req131_a_collision_of_a_marked_class_name_is_unmet_in_itself(tmp_path):
    """Regression of review round 3: a collision of a class name that carries a mark ended met (exit 0)."""
    # The marked class's tests pass and a second report file of the same class name is in the run: unmet, and the
    # collision is among the problems (not a side note).
    repo = repo_with(tmp_path, MARKED)
    other_module = "other-module/target/surefire-reports/TEST-com.example.DefectIT.xml"
    passing = {"reports": {ORDER_REPORT: cases((ORDER, "places", "passed")),
                           DEFECT_REPORT: cases((DEFECT, "completes", "passed")),
                           other_module: cases((DEFECT, "x", "passed"))}}
    collided = full(repo, tmp_path, {"runs": [passing]}, "--repeats", "1")
    assert collided.code == 1, collided.stdout
    assert collided.data["verdict"] == "unmet"
    assert (f"표시한 클래스 {DEFECT}의 테스트가 한 실행의 결과 보고서 파일 둘 이상에 있어 표시로 보지 않았다"
            in collided.data["problems"])


def test_req131_a_marked_twin_failing_only_in_the_fault_run_is_unmet(tmp_path):
    """Regression of review round 3: a marked twin among the evaluated files whose tests pass in the repeats and fail
    only in the fault run ended met, the twin's failures taken as the fault caught."""
    twins = repo_with(tmp_path, ORDER_SOURCE.replace("OrderIT", "DefectIT").replace("places", "completes"),
                      name="twins")
    java(twins, "src/test/java/com/example/OrderIT.java", ORDER_SOURCE)
    java(twins, "other/src/test/java/com/example/DefectIT.java", CLASS_MARKED)
    in_repeats = run(defect={"completes": "passed", "totals": "passed"})
    in_fault = {**run(defect={"completes": "failed", "totals": "failed"}), "exit_code": 1}
    twin_fault = full(twins, tmp_path, {"runs": [in_repeats], "when_env": {"PAYMENT_DOWN": in_fault}},
                      "--repeats", "1", "--fault", "PAYMENT_DOWN=true",
                      files=(TEST_GLOB, "other/src/test/java/**/*.java"))
    assert twin_fault.code == 1, twin_fault.stdout
    assert twin_fault.data["verdict"] == "unmet"
    assert twin_fault.data["fault"]["failed"] == []
    assert (f"표시한 클래스 {DEFECT}: 평가 대상 파일 둘 이상에 같은 이름의 클래스가 있어 표시로 보지 않았다"
            in twin_fault.data["problems"])


def test_suspected_defect_break_experiments_1g_and_1h_end_unmet(tmp_path):
    """Regression of the re-review's experiments: neither a method mark nor a mark found through a superclass's
    simple name covers a failing test."""
    unselected_super = tmp_path / "1g"
    java(unselected_super, "src/test/java/p/C.java", UNSELECTED_SUPER_OVERLOAD)
    one_g = full(unselected_super, tmp_path, {"runs": [{"reports": {
        "target/surefire-reports/TEST-p.C.xml": cases(("p.C", "totals()", "failed"), ("p.C", "totals(int)[1]", "failed"))}}]},
        "--repeats", "1")
    assert one_g.code == 1, one_g.stdout
    assert one_g.data["runs"][0]["failed"] == ["p.C#totals"] and one_g.data["suspected_defects"] == []

    misresolved = tmp_path / "1h"
    java(misresolved, "src/test/java/p/C.java", WILDCARD_CHILD)
    java(misresolved, "src/test/java/q/Base.java", OTHER_PACKAGE_MARKED_BASE)
    one_h = full(misresolved, tmp_path, {"runs": [{"reports": {
        "target/surefire-reports/TEST-p.C.xml": cases(("p.C", "t", "failed"), ("p.C", "own", "passed")),
        "target/surefire-reports/TEST-q.Base.xml": cases(("q.Base", "t", "failed"))}}]}, "--repeats", "1")
    assert one_h.code == 1, one_h.stdout
    assert one_h.data["runs"][0]["failed"] == ["p.C#t"]
    assert [item["test"] for item in one_h.data["suspected_defects"]] == ["q.Base#t"]


def test_req132_mark_needs_a_reason_and_a_failing_test(tmp_path):
    # A class tag without a reason comment: a blocking finding on the class's line, exit code 1, in format mode.
    no_reason = repo_with(tmp_path, MARKED.replace(REASON_LINE.strip(), ""), name="no-reason")
    bare = format_only(no_reason, tmp_path)
    assert bare.code == 1, bare.stdout
    [finding] = mark_findings(bare)
    assert finding["level"] == "block" and finding["file"] == DEFECT_FILE
    assert finding["line"] == 9   # the line of `class DefectIT`

    # An empty reason: the same finding, exit code 1.
    empty = repo_with(tmp_path, MARKED.replace(REASON, "  "), name="empty-reason")
    empty_result = format_only(empty, tmp_path)
    assert empty_result.code == 1 and [finding["level"] for finding in mark_findings(empty_result)] == ["block"]

    # A reason longer than 500 characters, or holding a control or line-separating character: no reason, and the
    # reason is not written into the result.
    for bad_reason in ("x" * 501, "계약과 다르다\u2028숨긴 줄", "계약과 다르다\u0085숨긴 줄", "계약과\u200b다르다",
                       "계약과\t다르다", "계약과\u202e다르다"):
        bad = repo_with(tmp_path, MARKED.replace(REASON, bad_reason), name="bad-reason")
        flagged = format_only(bad, tmp_path)
        assert flagged.code == 1 and [finding["level"] for finding in mark_findings(flagged)] == ["block"], bad_reason
        assert bad_reason not in json.dumps(flagged.data, ensure_ascii=False) and bad_reason not in flagged.stdout
        not_marked = full(bad, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "1")
        assert not_marked.code == 1 and not_marked.data["suspected_defects"] == [], bad_reason
        assert bad_reason not in json.dumps(not_marked.data, ensure_ascii=False)
        shutil.rmtree(bad)
    long_but_allowed = repo_with(tmp_path, MARKED.replace(REASON, "x" * 500), name="long-reason")
    assert mark_findings(format_only(long_but_allowed, tmp_path)) == []

    # A tag on a method, with or without a reason comment: the rule's finding on the method's line.
    for name, source in (("method-with-reason", METHOD_ONLY),
                         ("method-without-reason", METHOD_ONLY.replace(REASON_LINE.strip(), ""))):
        on_method = format_only(repo_with(tmp_path, source, name=name), tmp_path)
        [method_finding] = mark_findings(on_method)
        assert on_method.code == 1 and method_finding["level"] == "block", name
        assert method_finding["line"] == 11, name   # the line of `void completes()`

    # A mark on an abstract class or on an interface: the same rule's finding.
    abstract = repo_with(tmp_path, MARKED.replace("class DefectIT", "abstract class DefectIT"), name="abstract")
    [on_abstract] = mark_findings(format_only(abstract, tmp_path))
    assert "추상 클래스나 인터페이스" in on_abstract["message"]
    interface = repo_with(tmp_path, MARKED.replace("class DefectIT", "interface DefectIT")
                          .replace("void completes()", "default void completes()"), name="interface")
    [on_interface] = mark_findings(format_only(interface, tmp_path))
    assert on_interface["level"] == "block" and "추상 클래스나 인터페이스" in on_interface["message"]

    # An ignore comment does not remove the finding.
    ignored = repo_with(tmp_path, MARKED.replace(
        REASON_LINE.strip(), "// bbtg-eval:ignore suspected-defect-reason 이유는 보고서에 있다"), name="ignored")
    kept = format_only(ignored, tmp_path)
    assert kept.code == 1 and len(mark_findings(kept)) == 1 and kept.data["ignored"] == 0

    # The rule switched off: no finding, and the tag without a reason is still not a mark.
    off = format_off(tmp_path, suspected_defect_reason="off")
    assert mark_findings(format_only(no_reason, tmp_path, off)) == []
    unmarked = full(no_reason, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "1", rules=off)
    assert unmarked.code == 1 and unmarked.data["runs"][0]["failed"] == [COMPLETES]

    # A reason comment on a class without the tag: not marked, its failure counts.
    untagged = repo_with(tmp_path, MARKED.replace('    @Tag("suspected-defect")\n', ""), name="untagged")
    counted = full(untagged, tmp_path, {"runs": [run(defect={"completes": "failed"})]}, "--repeats", "1")
    assert counted.code == 1 and counted.data["runs"][0]["failed"] == [COMPLETES]
    assert counted.data["suspected_defects"] == []

    repo = repo_with(tmp_path, MARKED)
    # A test of a marked class that passes: unmet, it must leave the marked class.
    passing = full(repo, tmp_path, {"runs": [run(defect={"completes": "passed"})]}, "--repeats", "1")
    assert passing.code == 1, passing.stdout
    assert any("표시한 클래스에서 빼" in problem and COMPLETES in problem for problem in passing.data["problems"])
    assert entry_of(passing, COMPLETES)["runs"] == [{"index": 1, "kind": "repeat", "failed": False}]

    # Failing in the first run and passing in the second: unmet.
    once = full(repo, tmp_path, {"runs": [run(defect={"completes": "failed"}), run(defect={"completes": "passed"})]},
                "--repeats", "2")
    assert once.code == 1, once.stdout
    assert once.data["flaky"] == []

    # A parameterized test of a marked class with one of two invocations failing: unmet, a passing invocation.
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
    row = next(line for line in listed.stdout.splitlines() if line.startswith("suspected-defect-reason\t"))
    _rule, kind, level, description = row.split("\t")
    assert (kind, level) == ("structure", "block")
    assert '@Tag("suspected-defect")' in description and "// bbtg-eval:suspected-defect <이유>" in description
    assert "클래스" in description


def test_req133_fault_run_ignores_marked_tests(tmp_path):
    repo = repo_with(tmp_path, MARKED)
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
    """20 000 test methods in a marked class and 20 000 report names: answered within a few seconds."""
    methods = "".join(f"    @Test\n    void m{index}() {{}}\n" for index in range(20_000))
    path = java(tmp_path, "src/test/java/com/example/HugeIT.java", f"""
package com.example;

import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

{REASON_LINE}@Tag("suspected-defect")
class HugeIT {{
{methods}}}
""")
    selection = Selection([parse_java(path, tmp_path)], [])
    started = time.monotonic()
    marks = Marks(selection)
    reasons = [marks.reason(f"com.example.HugeIT#m{index}") for index in range(20_000)]
    assert time.monotonic() - started < 5
    assert set(reasons) == {REASON} and marks.reason("com.example.Other#m1") is None


def test_req141_the_name_before_is_no_mark(tmp_path):
    """The tag was `known-defect` until 2026-12-26. A class that still carries it is not a marked class: its failures
    are failures, so a run that meets one marks it anew or reports it."""
    path = tmp_path / "src/test/java/com/example/OldIT.java"
    path.parent.mkdir(parents=True)
    path.write_text(f"""package com.example;

import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

// bbtg-eval:known-defect {REASON}
@Tag("known-defect")
class OldIT {{
    @Test
    void completes() {{}}
}}
""")
    marks = Marks(Selection([parse_java(path, tmp_path)], []))
    assert marks.reason("com.example.OldIT#completes") is None
