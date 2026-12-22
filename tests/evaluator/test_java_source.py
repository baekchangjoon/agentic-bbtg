"""Reading Java sources with tree-sitter."""
from __future__ import annotations

import resource
import sys
import time

import pytest

from evaluator import java_source
from evaluator.java_source import MAX_TYPE_NESTING, MAX_TYPES_PER_FILE, Import, SourceError, parse_java
from tests.evaluator.conftest import java, rules_dir, run_eval

SOURCE = """
    package com.example.orders;

    import static org.awaitility.Awaitility.await;
    import org.junit.jupiter.api.*;
    import org.junit.jupiter.api.Tag;

    @Tag("event-api")
    class OrderIT extends BaseIT {

        @Test
        @Tag("event-process")
        void placesOrder() {
            given().post("/orders");
            await().until(this::done);
        }

        @Disabled("결제 대역이 아직 없다")
        @Test
        void refunds() {}

        @Disabled
        @org.junit.jupiter.api.Test
        void cancels() {}

        void helper() {}

        @Nested
        class WhenPaid {
            @Tags({@Tag("event-time"), @Tag("event-api")})
            @Test
            void ships() {}
        }
    }
"""


@pytest.fixture
def order_file(tmp_path):
    path = java(tmp_path, "src/test/java/com/example/orders/OrderIT.java", SOURCE)
    return parse_java(path, tmp_path)


def test_file_level_facts(order_file):
    assert order_file.path == "src/test/java/com/example/orders/OrderIT.java"
    assert order_file.package == "com.example.orders"
    assert order_file.is_test
    assert "class OrderIT" in order_file.text
    assert order_file.imports == [
        Import(name="org.awaitility.Awaitility.await", is_static=True, is_wildcard=False, line=3),
        Import(name="org.junit.jupiter.api", is_static=False, is_wildcard=True, line=4),
        Import(name="org.junit.jupiter.api.Tag", is_static=False, is_wildcard=False, line=5),
    ]


def test_types_and_nested_binary_names(order_file):
    outer, inner = order_file.types
    assert (outer.name, outer.binary_name, outer.superclass) == ("OrderIT", "com.example.orders.OrderIT", "BaseIT")
    assert (outer.first_line, outer.line) == (7, 8)
    assert outer.tags == ["event-api"]
    assert [method.name for method in outer.methods] == ["placesOrder", "refunds", "cancels", "helper"]
    assert (inner.name, inner.binary_name, inner.superclass) == (
        "WhenPaid", "com.example.orders.OrderIT$WhenPaid", None)
    assert [method.name for method in inner.methods] == ["ships"]
    assert inner.methods[0].tags == ["event-time", "event-api"]


def test_method_facts(order_file):
    places, refunds, cancels, helper = order_file.types[0].methods
    assert (places.first_line, places.line) == (10, 12)
    assert places.annotations == ["Test", "Tag"]
    assert places.tags == ["event-process"]
    assert places.disabled_reason is None
    assert 'given().post("/orders")' in places.body
    assert places.calls == ["given", "post", "await", "until"]
    assert refunds.disabled_reason == "결제 대역이 아직 없다"
    assert cancels.disabled_reason == ""
    assert cancels.annotations == ["Disabled", "Test"]
    assert helper.annotations == []


@pytest.mark.parametrize(
    "annotation",
    ["org.junit.jupiter.api.Test", "org.junit.jupiter.params.ParameterizedTest", "org.junit.jupiter.api.RepeatedTest(3)",
     "org.junit.jupiter.api.TestFactory", "org.junit.jupiter.api.TestTemplate"],
)
def test_every_junit_test_marker_makes_a_test_file(tmp_path, annotation):
    package, _, simple = annotation.partition("(")[0].rpartition(".")
    arguments = annotation.partition("(")[1] + annotation.partition("(")[2]
    written = {
        "qualified": f"class A {{ @{annotation} void a() {{}} }}",
        "single-import": f"import {package}.{simple};\nclass A {{ @{simple}{arguments} void a() {{}} }}",
        "wildcard-import": f"import {package}.*;\nclass A {{ @{simple}{arguments} void a() {{}} }}",
    }
    for name, source in written.items():
        assert parse_java(java(tmp_path, f"{name}.java", source), tmp_path).is_test, name


JUNIT_RESOLUTION_CASES = {
    "foreign-test-import": ("import com.evil.Test;\nclass A { @Test void a() {} }", False, []),
    "foreign-test-qualified": ("class A { @com.evil.Test void a() {} }", False, []),
    "unimported-test": ("class A { @Test void a() {} }", True, []),
    "unimported-tag": ("class A { @Test @Tag(\"event-api\") void a() {} }", True, []),
    "test-type-nested-elsewhere-in-the-file": (
        "import org.junit.jupiter.api.*;\nclass ATest { static class Fixtures { static class Test {} }\n"
        "@Test void realJupiterTest() {} }", True, []),
    "import-split-around-a-dot": ("import org.junit.jupiter.api\n    .Tag;\nclass A { @Test @Tag(\"event-api\") void a() {} }",
                                  True, ["event-api"]),
    "foreign-parameterized-test-import": ("import com.other.ParameterizedTest;\nclass A { @ParameterizedTest void a() {} }",
                                          False, []),
    "wildcard-shadowed-by-single-import": (
        "import org.junit.jupiter.api.*;\nimport com.evil.Tag;\nclass A { @Test @Tag(\"event-api\") void a() {} }",
        True, []),
    "wildcard-shadowed-by-own-type": (
        "import org.junit.jupiter.api.*;\nclass A { @interface Tag { String value(); }\n"
        "@Test @Tag(\"event-api\") void a() {} }", True, []),
    "foreign-tag-qualified": (
        "import org.junit.jupiter.api.Test;\nclass A { @Test @com.evil.Tag(\"event-api\") void a() {} }", True, []),
    "junit-tag-qualified": (
        "import org.junit.jupiter.api.Test;\nclass A { @Test @org.junit.jupiter.api.Tag(\"event-api\") void a() {} }",
        True, ["event-api"]),
    "concatenated-value": (
        "import org.junit.jupiter.api.*;\nclass A { @Test @Tag(\"event-api\" + \"x\") void a() {} }", True, []),
    "named-value": (
        "import org.junit.jupiter.api.*;\nclass A { @Test @Tag(value = \"event-api\") void a() {} }",
        True, ["event-api"]),
    "foreign-tag-inside-junit-tags": (
        "import org.junit.jupiter.api.*;\nclass A { @Test @Tags({@com.evil.Tag(\"x\"), @Tag(\"y\")}) void a() {} }",
        True, ["y"]),
}


@pytest.mark.parametrize("source, is_test, tags", JUNIT_RESOLUTION_CASES.values(), ids=JUNIT_RESOLUTION_CASES.keys())
def test_test_markers_and_tags_resolve_to_junit(tmp_path, source, is_test, tags):
    parsed = parse_java(java(tmp_path, "A.java", source), tmp_path)
    method = parsed.types[0].methods[-1]
    assert (method.is_test, method.tags) == (is_test, tags)
    assert parsed.is_test == is_test


def test_file_without_test_marker_is_a_helper(tmp_path):
    path = java(tmp_path, "Api.java", "class Api { @Override public String toString() { return \"\"; } }")
    parsed = parse_java(path, tmp_path)
    assert not parsed.is_test
    assert parsed.package == ""
    assert parsed.types[0].binary_name == "Api"


MODERN_SOURCE = '''
package com.example;

import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

sealed interface Event permits Placed, Paid {}

record Placed(long id) implements Event {}

record Paid(long id, String by) implements Event {}

class ModernIT {
    @Test
    @Tag("event-message")
    void readsEvents() {
        String body = """
            {"id": 1, "note": "// bbtg-eval:ignore event-declared not a comment"}
            """;
        Event event = new Placed(1);
        String kind = switch (event) {
            case Placed placed -> "placed";
            case Paid paid -> "paid";
        };
        if (event instanceof Placed placed && placed.id() > 0) {
            body = body + kind;
        }
    }
}
'''


def test_records_and_text_blocks_are_read(tmp_path):
    parsed = parse_java(java(tmp_path, "src/test/java/com/example/ModernIT.java", MODERN_SOURCE), tmp_path)
    assert [declaration.name for declaration in parsed.types] == ["Event", "Placed", "Paid", "ModernIT"]
    [method] = parsed.types[-1].methods
    assert (method.name, method.line, method.first_line) == ("readsEvents", 15, 13)
    assert method.tags == ["event-message"]
    assert parsed.is_test
    assert parsed.line_comments == {}
    assert "switch (event)" in method.body
    assert method.calls == ["id"]


def test_comments_and_literals_are_blanked_and_line_comments_listed(tmp_path):
    source = """
        class A {
            // bbtg-eval:ignore db-compare a reason
            String query = "select 1"; /* select 2
            still a comment */ char quote = '"';
        }
    """
    parsed = parse_java(java(tmp_path, "A.java", source), tmp_path)
    assert parsed.line_comments == {2: "// bbtg-eval:ignore db-compare a reason"}
    code_lines = parsed.code.split("\n")
    assert code_lines[2].strip() == 'String query = "select 1";'
    assert code_lines[3].strip() == "char quote = '\"';"
    assert len(code_lines) == len(parsed.text.split("\n"))
    assert parsed.identifiers["quote"] == 4


def test_qualified_names_are_read_without_whitespace_and_outside_imports(tmp_path):
    source = """
        import java.util.List; class OneLineIT { Object a = new com.x.Foo(); }
        class B {
            Object b = new com.y
                .Bar();
            Object c = com.z.Baz.create();
        }
    """
    parsed = parse_java(java(tmp_path, "A.java", source), tmp_path)
    assert parsed.qualified_names["com.x.Foo"] == 1
    assert parsed.qualified_names["com.y.Bar"] == 3
    assert parsed.qualified_names["com.z.Baz"] == 5
    assert "java.util.List" not in parsed.qualified_names


UNREAD_CASES = {
    "escape-in-import": ("import com.x.F\\u006fo;\nclass A {}", "구문 오류"),
    "escape-in-annotation": ("class A { @\\u0054est void hidden() {} }", "구문 오류"),
    "missing-brace": ("class A { void a() {", "구문 오류"),
    "escaped-line-break-in-comment": ("class A {} // x \\u000a class B {}", "유니코드 이스케이프"),
    "escaped-quote-in-string": ('class A { String s = "a\\u0022; String t = \\u0022"; }', "유니코드 이스케이프"),
    "lone-carriage-return": ("// note\rimport com.x.Foo;\nclass A {}", "\\r"),
}


@pytest.mark.parametrize("source, reason", UNREAD_CASES.values(), ids=UNREAD_CASES.keys())
def test_files_tree_sitter_cannot_read_like_java_are_marked(tmp_path, source, reason):
    parsed = parse_java(java(tmp_path, "A.java", source), tmp_path)
    assert parsed.unread_reason is not None
    assert reason in parsed.unread_reason


def test_crlf_line_ends_are_read(tmp_path):
    path = tmp_path / "A.java"
    path.write_bytes(b"// note\r\nclass A {\r\n    void a() {}\r\n}\r\n")
    parsed = parse_java(path, tmp_path)
    assert parsed.unread_reason is None
    assert parsed.types[0].methods[0].line == 3


@pytest.mark.parametrize(
    "source",
    ["class A { int x; }" + "\\" * 300_000, "class A { int x; }\\" + "u" * 300_000, "class A {" + " " * 300_000],
    ids=["backslashes", "escape-without-digits", "spaces"],
)
def test_reading_a_source_is_linear(tmp_path, source):
    started = time.monotonic()
    parse_java(java(tmp_path, "A.java", source), tmp_path)
    assert time.monotonic() - started < 2


def chain(parts: int, root: str = "a") -> str:
    return root + ".x" * (parts - 1)


def test_many_long_qualified_names_are_read_quickly(tmp_path):
    from evaluator.structure.out_of_process import product_uses

    lines = [f"    Object v{index} = {chain(900, root=f'r{index}')};" for index in range(500)]
    source = "class A {\n" + "\n".join(lines) + "\n    Object hit = com.x.Foo.create();\n}\n"
    started = time.monotonic()
    parsed = parse_java(java(tmp_path, "A.java", source), tmp_path)
    uses = product_uses(parsed, {"com.x.Foo"}, {"com.x": {"Foo"}})
    assert time.monotonic() - started < 5
    assert uses == {"com.x.Foo": 502}
    assert parsed.unread_reason is None


def test_very_deep_qualified_names_and_nesting_do_not_crash(tmp_path):
    nested = "class A {" + "".join(f" class N{index} {{" for index in range(MAX_TYPE_NESTING - 2)) + " }" * (MAX_TYPE_NESTING - 1)
    source = f"{nested}\nclass B {{ Object b = {chain(5000)}; Object c = new com.x.Foo(); }}\n"
    parsed = parse_java(java(tmp_path, "A.java", source), tmp_path)
    assert parsed.qualified_names["com.x.Foo"] == 2
    assert chain(5000) in parsed.qualified_names
    assert len(parsed.types) == MAX_TYPE_NESTING


def nested_types(depth: int) -> str:
    """`depth` member classes inside each other, the outermost named A (so `depth` types in all)."""
    return "class A {" + "".join(f" class N{index} {{" for index in range(depth - 1)) + " }" * depth + "\n"


def peak_memory_bytes() -> int:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def test_deeply_nested_types_are_refused_before_their_names_pile_up(tmp_path):
    path = java(tmp_path, "Deep.java", nested_types(20_000))
    before = peak_memory_bytes()
    started = time.monotonic()
    with pytest.raises(SourceError) as refused:
        parse_java(path, tmp_path)
    assert time.monotonic() - started < 5
    assert peak_memory_bytes() - before < 200 * 1024 * 1024
    assert "Deep.java" in str(refused.value)
    assert "중첩" in str(refused.value)


def test_deeply_nested_types_exit_with_code_2(tmp_path, structure_off):
    java(tmp_path, "src/test/java/Deep.java", nested_types(20_000))
    result = run_eval(tmp_path, "format", "--files", "src/test/java/Deep.java", "--rules", str(structure_off))
    assert result.code == 2, result.stdout
    assert any("Deep.java" in problem and "중첩" in problem for problem in result.data["problems"])
    assert "Traceback" not in result.stdout + result.stderr


def test_type_nesting_limit_is_inclusive(tmp_path):
    assert len(parse_java(java(tmp_path, "Ok.java", nested_types(64)), tmp_path).types) == 64
    with pytest.raises(SourceError, match="중첩"):
        parse_java(java(tmp_path, "Over.java", nested_types(65)), tmp_path)


def test_long_outer_name_with_many_members_is_refused_before_names_pile_up(tmp_path):
    # Each name stays under the per-name cap; together they pass the 4 MB budget.
    members = "".join(f" class M{index}{{}}" for index in range(4_500))
    path = java(tmp_path, "Wide.java", f"class {'A' * 1_000} {{{members} }}\n")
    started = time.monotonic()
    with pytest.raises(SourceError) as refused:
        parse_java(path, tmp_path)
    assert time.monotonic() - started < 5
    assert "Wide.java" in str(refused.value)
    assert "합쳐" in str(refused.value)


def test_long_package_with_many_types_is_refused_before_names_pile_up(tmp_path):
    types = "".join(f"class T{index} {{}}\n" for index in range(4_500))
    path = java(tmp_path, "Pkg.java", f"package {'a' * 1_000};\n{types}")
    with pytest.raises(SourceError, match="합쳐"):
        parse_java(path, tmp_path)


def test_single_type_name_is_capped(tmp_path):
    # The binary name is the package-qualified name: "p." plus the simple name.
    at_cap = parse_java(java(tmp_path, "Ok.java", f"package p;\nclass {'A' * 1_022} {{}}\n"), tmp_path)
    assert len(at_cap.types[0].binary_name) == 1_024
    with pytest.raises(SourceError, match="Long.java") as refused:
        parse_java(java(tmp_path, "Long.java", f"package p;\nclass {'A' * 1_023} {{}}\n"), tmp_path)
    assert "1024" in str(refused.value)


def test_single_method_name_is_capped(tmp_path):
    at_cap = parse_java(java(tmp_path, "Ok.java", f"class T {{ void {'m' * 1_024}() {{}} }}\n"), tmp_path)
    assert len(at_cap.types[0].methods[0].name) == 1_024
    with pytest.raises(SourceError, match="Long.java"):
        parse_java(java(tmp_path, "Long.java", f"class T {{ void {'m' * 1_025}() {{}} }}\n"), tmp_path)


def test_method_count_per_file_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(java_source, "MAX_METHODS_PER_FILE", 5)
    def methods(count: int) -> str:
        return "class A { " + " ".join(f"void a{index}() {{}}" for index in range(3)) + " }\n" + \
            "class B { " + " ".join(f"void b{index}() {{}}" for index in range(count - 3)) + " }\n"
    assert sum(len(declaration.methods) for declaration in parse_java(
        java(tmp_path, "Ok.java", methods(5)), tmp_path).types) == 5
    with pytest.raises(SourceError, match="Over.java"):
        parse_java(java(tmp_path, "Over.java", methods(6)), tmp_path)


def test_type_count_limit_is_inclusive(tmp_path):
    def many(count: int) -> str:
        return "".join(f"class T{index} {{}}\n" for index in range(count))
    assert len(parse_java(java(tmp_path, "Ok.java", many(MAX_TYPES_PER_FILE)), tmp_path).types) == MAX_TYPES_PER_FILE
    with pytest.raises(SourceError, match="Over.java"):
        parse_java(java(tmp_path, "Over.java", many(MAX_TYPES_PER_FILE + 1)), tmp_path)


def test_oversized_source_is_not_evaluated(tmp_path):
    java(tmp_path, "src/test/java/BigIT.java",
         "class BigIT { @org.junit.jupiter.api.Test void a() {} }\n" + "// filler\n" * 300_000)
    result = run_eval(tmp_path, "format", "--files", "src/test/java/BigIT.java",
                      "--rules", str(rules_dir(tmp_path, coverage_per_test="off")))
    assert result.code == 2, result.stdout
    assert any("BigIT.java" in problem and "2MB" in problem for problem in result.data["problems"])
    assert "Traceback" not in result.stdout + result.stderr


def test_unicode_escapes_inside_literals_and_comments_are_not_a_reason(tmp_path):
    source = 'class A { String s = "caf\\u00e9 \\\\u0022"; char c = \'\\u0041\'; /* \\u00e9 */ // \\u00e9\n}'
    assert parse_java(java(tmp_path, "A.java", source), tmp_path).unread_reason is None


def test_syntax_error_does_not_crash(tmp_path):
    java(tmp_path, "src/test/java/com/example/BrokenIT.java", """
        package com.example;

        class BrokenIT {
            @org.junit.jupiter.api.Test
            void a() {
                int x = 1;
            }
    """)
    java(tmp_path, "src/test/java/com/example/OrderIT.java", """
        package com.example;

        class OrderIT {
            @org.junit.jupiter.api.Test
            void places() {
                Thread.sleep(1);
            }
        }
    """)
    result = run_eval(tmp_path, "format", "--files", "src/test/java/com/example/BrokenIT.java",
                      "src/test/java/com/example/OrderIT.java", "--rules", str(rules_dir(tmp_path, coverage_per_test="off")))
    assert "Traceback" not in result.stdout + result.stderr
    assert result.code == 2, result.stdout
    assert result.data["verdict"] == "not_evaluated"
    assert any("BrokenIT.java" in problem and "구문 오류" in problem for problem in result.data["problems"])
    on_other_file = {finding["rule"] for finding in result.data["findings"]
                     if finding["file"] == "src/test/java/com/example/OrderIT.java"}
    assert {"no-fixed-wait", "event-declared"} <= on_other_file


@pytest.mark.parametrize(
    "hidden_source",
    [
        "package com.example;\nimport com.x.F\\u006fo;\nclass HiddenIT { @org.junit.jupiter.api.Test void a() {} }\n",
        "package com.example;\nclass HiddenIT { @\\u0054est void hidden() {} }\n",
    ],
    ids=["escaped-import", "escaped-test-marker"],
)
def test_unicode_escape_in_code_is_not_evaluated(tmp_path, hidden_source):
    (tmp_path / "src/main/java/com/x").mkdir(parents=True)
    (tmp_path / "src/main/java/com/x/Foo.java").write_text("", encoding="utf-8")
    hidden = tmp_path / "src/test/java/com/example/HiddenIT.java"
    hidden.parent.mkdir(parents=True)
    hidden.write_text(hidden_source, encoding="utf-8")
    java(tmp_path, "src/test/java/com/example/OrderIT.java", """
        package com.example;

        class OrderIT {
            @org.junit.jupiter.api.Test
            void places() {}
        }
    """)
    result = run_eval(tmp_path, "format", "--files", "src/test/java/com/example/HiddenIT.java",
                      "src/test/java/com/example/OrderIT.java", "--rules", str(rules_dir(tmp_path, coverage_per_test="off")))
    assert result.code == 2, result.stdout
    assert any("HiddenIT.java" in problem for problem in result.data["problems"])


def test_unreadable_file_is_not_evaluated(tmp_path):
    path = tmp_path / "src/test/java/com/example/Latin1IT.java"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"class Latin1IT { @org.junit.jupiter.api.Test void caf\xe9() {} }\n")
    result = run_eval(tmp_path, "format", "--files", "src/test/java/com/example/Latin1IT.java",
                      "--rules", str(rules_dir(tmp_path, coverage_per_test="off")))
    assert result.code == 2, result.stdout
    assert result.data["verdict"] == "not_evaluated"
    assert "Latin1IT.java" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


INTERFACE_LISTS = """
    package a;

    class Plain implements IIT, java.io.Serializable, Generic<String>, a.b.Qualified<Other> {}
    class Several implements First, Second, Third {}
    interface Wide extends Left, Right<Item>, p.Far {}
    record Point(int x) implements Shape, Marker {}
    enum Level implements Shape { LOW }
    class Annotated implements @Deprecated IIT, @Nullable Generic<String>, @p.Mark(1) q.Far {}
    class Nothing {}
    class Inside implements q.@Mark Far, a.@X b.@Y Z<T>, @W q.r.S {}
"""


def test_declared_interfaces_are_plain_type_names(tmp_path):
    path = java(tmp_path, "A.java", INTERFACE_LISTS)
    interfaces = {declaration.name: declaration.interfaces for declaration in parse_java(path, tmp_path).types}
    assert interfaces == {
        "Plain": ["IIT", "java.io.Serializable", "Generic", "a.b.Qualified"],
        "Several": ["First", "Second", "Third"],
        "Wide": ["Left", "Right", "p.Far"],
        "Point": ["Shape", "Marker"],
        "Level": ["Shape"],
        "Annotated": ["IIT", "Generic", "q.Far"],
        "Nothing": [],
        "Inside": ["q.Far", "a.b.Z", "q.r.S"],
    }
