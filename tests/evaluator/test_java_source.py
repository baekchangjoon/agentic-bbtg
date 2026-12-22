"""Reading Java sources with tree-sitter."""
from __future__ import annotations

import pytest

from evaluator.java_source import Import, parse_java
from tests.evaluator.conftest import java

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
