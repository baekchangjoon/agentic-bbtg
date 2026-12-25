"""The check a candidate target must pass before it is measured. The rules, without Docker."""
import json

import pytest

from tests.judgement import precheck_targets as precheck

CONTROLLER = """package com.one.web;

@RestController
public class Things {
    @GetMapping("/things")
    public List<Thing> all() { return things.all(); }

    @PostMapping("/things")
    public Thing add(@RequestBody Thing thing) { return things.add(thing); }
    // @DeleteMapping("/things/{id}") is not counted: it is a comment
}
"""
ROUTES = """package com.one.web;

public class Routes {
    RouterFunction<ServerResponse> routes(Handler handler) {
        return route().GET("/a", handler::a).POST("/b", handler::b).build();
    }
    RouteLocator gateway(RouteLocatorBuilder builder) {
        return builder.routes().route("orders", r -> r.path("/api/v1/orders/**").uri(uri)).build();
    }
}
"""


def test_endpoints_are_counted_from_annotations_and_router_functions(tmp_path):
    root = tmp_path / "src/main/java/com/one/web"
    root.mkdir(parents=True)
    (root / "Things.java").write_text(CONTROLLER, encoding="utf-8")
    assert precheck.endpoints(tmp_path, "src/main/java/com/one") == 2
    (root / "Routes.java").write_text(ROUTES, encoding="utf-8")
    assert precheck.endpoints(tmp_path, "src/main/java/com/one") == 5
    assert precheck.endpoints(tmp_path, "src/main/java/com/none") == 0


def test_a_target_passes_only_with_all_four():
    good = {"built": True, "answered": True, "endpoints": 3, "candidates": 30, "covered_classes": 1}
    assert precheck.verdict(good) == (True, [])
    for change, word in (({"built": False}, "build"), ({"answered": False}, "answer"), ({"endpoints": 0}, "endpoint"),
                         ({"candidates": 29}, "30"), ({"covered_classes": 0}, "coverage")):
        passed, reasons = precheck.verdict({**good, **change})
        assert not passed and len(reasons) == 1 and word in reasons[0], change
    passed, reasons = precheck.verdict({"built": False, "answered": False, "endpoints": 0, "candidates": 0, "covered_classes": 0})
    assert not passed and len(reasons) == 5


def test_req127_a_refused_description_does_not_stop_the_others(tmp_path):
    whole = {"name": "one", "source": {"repo": "one", "commit": "abc1234", "folder": None},
             "source_root": "src/main/java/com/one", "left_out": {}, "class_files": "target/classes",
             "coverage_includes": "com.one.*", "dependency_caches": ["/root/.m2"]}
    (tmp_path / "one.json").write_text(json.dumps(whole), encoding="utf-8")
    lacking = {key: value for key, value in whole.items() if key != "class_files"}
    (tmp_path / "two.json").write_text(json.dumps({**lacking, "name": "two"}), encoding="utf-8")
    read, refused = precheck.usable(["two", "one", "three"], tmp_path)
    assert [target.name for target in read] == ["one"]
    assert set(refused) == {"two", "three"} and "class_files" in refused["two"]


def test_the_script_builds_with_the_target_s_jdk_and_asks_the_probe_once():
    from tests.judgement.targets import Target
    target = Target(name="one", source={"repo": "one", "commit": "abc1234", "folder": None},
                    source_root="src/main/java/com/one", left_out={}, class_files="target/classes",
                    coverage_includes="com.one.*", dependency_caches=("/root/.m2",), jdk=17,
                    build="mvn -q package", start={"prepare": "redis-server --daemonize yes", "command": "java -jar target/one.jar",
                                                   "port": 8081, "probe": "/api/v1/me"})
    script = precheck.script(target)
    assert "/usr/lib/jvm/java-17-*" in script and "__NO_JDK__ 17" in script and "mvn -q package" in script and "redis-server" in script
    assert "http://localhost:8081/api/v1/me" in script and "includes=com.one.*" in script
    assert script.index("mvn -q package") < script.index("java -jar target/one.jar")


def test_the_first_thirty_places_that_build_are_kept_in_their_order():
    from tests.judgement import pick_sites

    every = [{"name": f"place {index}"} for index in range(50)]
    asked = []
    kept, dropped = pick_sites.choose(every, lambda site: (asked.append(site["name"]), int(site["name"][6:]) % 5 != 0)[1], 30)
    assert len(kept) == 30 and [site["name"] for site in kept][:4] == ["place 1", "place 2", "place 3", "place 4"]
    assert [one["name"] for one in dropped][:2] == ["place 0", "place 5"] and all(one["reason"] for one in dropped)
    assert len(asked) == 30 + len(dropped)        # nothing after the thirtieth is tried
    kept, dropped = pick_sites.choose(every[:10], lambda site: True, 30)
    assert len(kept) == 10 and dropped == []      # fewer candidates than wanted: all that build


def test_a_log_behind_a_link_is_not_copied_out(tmp_path, monkeypatch):
    """What the container left in the copy is read without following a link, as the code that keeps the logs does."""
    import os
    from harness import safe_fs

    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "build.log").write_text("host file", encoding="utf-8")
    copy = tmp_path / "copy"
    copy.mkdir()
    os.symlink(secret, copy / ".precheck")
    with pytest.raises((OSError, ValueError)):
        safe_fs.read_text(copy, ".precheck/build.log", limit=precheck.LOG_READ_LIMIT)
    import inspect
    assert "read_bytes" not in inspect.getsource(precheck.check) and "safe_fs.read_text" in inspect.getsource(precheck.check)
