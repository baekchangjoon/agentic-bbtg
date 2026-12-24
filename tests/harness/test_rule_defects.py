"""Places of a service to change by rule, made from its source alone (REQ-128)."""
import os

import pytest

from tests.judgement import rule_defects

ROOT = "src/main/java/com/sample"
SERVICE = """package com.sample;

import java.util.List;

/** Looks an order up. */
public class OrderService {
    private final Orders orders;

    public OrderService(Orders orders) {
        this.orders = orders;
    }

    public Order find(long id, String owner) {
        if (id <= 0) {
            throw new IllegalArgumentException("id must be positive");
        }
        Order order = orders.byId(id);
        if (order == null || !order.owner().equals(owner)) {
            return null;
        }
        boolean archived = false;
        orders.touch(id);
        int limit = 30;
        return new Order(order.id(), owner, archived, limit);
    }
}
"""
CONFIG = """package com.sample.config;

import org.springframework.context.annotation.Configuration;

@Configuration
public class Clients {
    public int timeout() {
        if (System.getenv("SLOW") != null) {
            return 60;
        }
        return 5;
    }
}
"""
START = """package com.sample;

import org.springframework.boot.autoconfigure.SpringBootApplication;

@SpringBootApplication
public class SampleApplication {
    public static void main(String[] args) {
        org.springframework.boot.SpringApplication.run(SampleApplication.class, args);
    }
}
"""


@pytest.fixture
def copy(tmp_path):
    root = tmp_path / ROOT
    (root / "config").mkdir(parents=True)
    (root / "OrderService.java").write_text(SERVICE, encoding="utf-8")
    (root / "config/Clients.java").write_text(CONFIG, encoding="utf-8")
    (root / "SampleApplication.java").write_text(START, encoding="utf-8")
    return tmp_path


def test_req128_every_rule_finds_a_place_and_configuration_and_start_classes_find_none(copy):
    found = rule_defects.candidates(copy, ROOT)
    assert len(rule_defects.RULES) == 8
    assert {one["rule"] for one in found} == {name for name, _ in rule_defects.RULES}
    assert {one["file"] for one in found} == {"OrderService.java"}
    for one in found:
        assert one["line"] > 0 and one["before"] != one["after"] and one["name"]
        assert SERVICE.splitlines()[one["line"] - 1] == one["before"]


def test_req128_files_the_description_leaves_out_find_none(copy):
    assert rule_defects.candidates(copy, ROOT, left_out=["OrderService.java"]) == []


def test_req128_the_same_seed_gives_the_same_places_in_the_same_order(copy):
    found = rule_defects.candidates(copy, ROOT)
    first, again = rule_defects.ordered(found, 7, "sample"), rule_defects.ordered(found, 7, "sample")
    assert first == again and sorted(map(str, first)) == sorted(map(str, found))
    assert rule_defects.ordered(found, 8, "sample") != first
    assert rule_defects.ordered(found, 7, "another") != first
    assert found == rule_defects.candidates(copy, ROOT)   # the list itself is not shuffled in place


def test_req128_a_place_put_in_changes_exactly_one_line(copy):
    path = copy / ROOT / "OrderService.java"
    for one in rule_defects.candidates(copy, ROOT):
        path.write_text(SERVICE, encoding="utf-8")
        assert rule_defects.apply(copy, ROOT, one) is None
        before, after = SERVICE.splitlines(), path.read_text(encoding="utf-8").splitlines()
        changed = [index for index, (old, new) in enumerate(zip(before, after)) if old != new]
        assert len(before) == len(after) and changed == [one["line"] - 1], one["name"]
        assert after[one["line"] - 1] == one["after"]
        assert path.read_text(encoding="utf-8").endswith("\n")


def test_req128_a_place_whose_line_is_gone_is_told_apart(copy):
    one = rule_defects.candidates(copy, ROOT)[0]
    path = copy / ROOT / "OrderService.java"
    without = SERVICE.replace(one["before"] + "\n", "", 1)
    path.write_text(without, encoding="utf-8")
    assert "not" in rule_defects.apply(copy, ROOT, one)
    assert path.read_text(encoding="utf-8") == without
    path.write_text(SERVICE + one["before"] + "\n", encoding="utf-8")   # twice: which one is meant cannot be told
    assert rule_defects.apply(copy, ROOT, one)


def test_req128_a_source_file_that_is_a_link_is_not_followed(copy, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "OrderService.java"
    outside.write_text(SERVICE, encoding="utf-8")
    one = rule_defects.candidates(copy, ROOT)[0]
    path = copy / ROOT / "OrderService.java"
    path.unlink()
    os.symlink(outside, path)
    assert rule_defects.apply(copy, ROOT, one)
    assert outside.read_text(encoding="utf-8") == SERVICE
    assert rule_defects.candidates(copy, ROOT) == []   # nor read when the places are made


def test_req128_no_rule_fires_inside_a_text_or_a_comment(copy):
    path = copy / ROOT / "OrderService.java"
    path.write_text('package com.sample;\n\npublic class OrderService {\n    // if (a == b) { true }\n'
                    '    String rule() {\n        return "a == b && true";\n    }\n}\n', encoding="utf-8")
    found = rule_defects.candidates(copy, ROOT)
    assert [one["rule"] for one in found] == ["글자를 바꿈"]


def test_a_file_with_windows_line_ends_keeps_them(copy):
    path = copy / ROOT / "OrderService.java"
    path.write_bytes(SERVICE.replace("\n", "\r\n").encode("utf-8"))
    found = rule_defects.candidates(copy, ROOT)
    assert found and all(not one["before"].endswith("\r") for one in found)
    one = found[0]
    assert rule_defects.apply(copy, ROOT, one) is None
    after = path.read_bytes().decode("utf-8")
    assert after.count("\r\n") == SERVICE.count("\n") and "\n\n" not in after.replace("\r\n", "\n").replace("\n\n", "\n")
    assert after.split("\r\n")[one["line"] - 1] == one["after"]


def test_a_file_that_cannot_be_written_back_as_read_is_left_alone(copy, monkeypatch):
    path = copy / ROOT / "OrderService.java"
    one = rule_defects.candidates(copy, ROOT)[0]
    latin = SERVICE.replace("Looks an order up.", "Looks an order up. caf\xe9").encode("latin-1")   # no UTF-8
    path.write_bytes(latin)
    assert rule_defects.candidates(copy, ROOT) == []
    assert rule_defects.apply(copy, ROOT, one) and path.read_bytes() == latin
    path.write_text(SERVICE, encoding="utf-8")
    monkeypatch.setattr(rule_defects, "SOURCE_LIMIT", len(SERVICE.encode("utf-8")) - 1)          # longer than is read
    assert rule_defects.candidates(copy, ROOT) == []
    assert rule_defects.apply(copy, ROOT, one) and path.read_text(encoding="utf-8") == SERVICE
