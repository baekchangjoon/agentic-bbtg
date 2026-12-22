"""Reading Java sources with tree-sitter."""
from __future__ import annotations

import pytest

from evaluator.java_source import Import, parse_java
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


@pytest.mark.parametrize("annotation", ["Test", "ParameterizedTest", "RepeatedTest(3)", "TestFactory", "TestTemplate"])
def test_every_junit_test_marker_makes_a_test_file(tmp_path, annotation):
    path = java(tmp_path, "A.java", f"class A {{ @{annotation} void a() {{}} }}")
    assert parse_java(path, tmp_path).is_test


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
    assert "select" not in parsed.bare_code
    assert "bbtg-eval" not in parsed.bare_code
    assert parsed.identifiers["quote"] == 4


def test_syntax_error_does_not_crash(tmp_path):
    java(tmp_path, "src/test/java/com/example/BrokenIT.java", """
        package com.example;

        class BrokenIT {
            @Test
            void a( {
                int x = ;
            }
        }}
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
    assert result.code in (1, 2), result.stdout
    on_other_file = {finding["rule"] for finding in result.data["findings"]
                     if finding["file"] == "src/test/java/com/example/OrderIT.java"}
    assert {"no-fixed-wait", "event-declared"} <= on_other_file
    if result.code == 2:
        assert result.data["problems"]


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
