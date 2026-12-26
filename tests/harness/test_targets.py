"""A target's description: what the measuring tools need to know about one service (REQ-127)."""
import json

import pytest

from tests.judgement import targets

MAVEN = {"name": "one", "source": {"repo": "one", "commit": "abc1234", "folder": None},
         "source_root": "src/main/java/com/one", "left_out": {"config/Clients.java": "builds HTTP clients"},
         "class_files": "target/classes", "coverage_includes": "com.one.*", "dependency_caches": ["/root/.m2"]}
GRADLE = {**MAVEN, "name": "two", "source_root": "src/main/java/io/two", "class_files": "build/classes/java/main",
          "coverage_includes": "io.two.*", "dependency_caches": ["/root/.gradle"]}


def write(folder, description, name=None):
    (folder / f"{name or description['name']}.json").write_text(json.dumps(description), encoding="utf-8")


def test_req127_a_description_is_read_with_its_own_class_files_and_caches(tmp_path):
    write(tmp_path, MAVEN)
    write(tmp_path, GRADLE)
    one, two = targets.load("one", tmp_path), targets.load("two", tmp_path)
    assert (one.class_files, one.dependency_caches) == ("target/classes", ("/root/.m2",))
    assert (two.class_files, two.dependency_caches) == ("build/classes/java/main", ("/root/.gradle",))
    assert one.coverage_includes == "com.one.*" and two.source_root == "src/main/java/io/two"
    assert one.left_out == {"config/Clients.java": "builds HTTP clients"}
    assert targets.names(tmp_path) == ["one", "two"]


def test_req127_a_description_missing_required_entries_is_refused_by_name(tmp_path):
    lacking = {key: value for key, value in MAVEN.items() if key not in ("source_root", "class_files")}
    write(tmp_path, lacking)
    with pytest.raises(targets.TargetError) as refused:
        targets.load("one", tmp_path)
    assert "one" in str(refused.value) and "source_root" in str(refused.value) and "class_files" in str(refused.value)


@pytest.mark.parametrize("change", [
    {"source_root": "../x"}, {"source_root": "/etc"}, {"source_root": ""}, {"class_files": "a/../../b"},
    {"dependency_caches": ["root/.m2"]}, {"dependency_caches": []}, {"dependency_caches": ["/root/../etc"]},
    {"left_out": {"../Secret.java": "no"}}, {"left_out": ["A.java"]}, {"coverage_includes": "com.one.*,destfile=/x"},
    {"source": {"repo": "one"}}, {"source": {"repo": "a/b", "commit": "abc1234", "folder": None}},
    {"source": {"repo": "one", "commit": "abc1234", "folder": "../x"}},
    {"jdk": "17"}, {"jdk": True}, {"start": {"command": "java -jar a.jar", "port": 8080, "probe": "/x?a=1&b=2"}},
    {"start": {"command": "java -jar a.jar", "port": "8080"}}, {"start": {"command": "java -jar a.jar", "port": 8080, "probe": "x"}},
])
def test_req127_paths_that_leave_the_copy_are_refused(tmp_path, change):
    write(tmp_path, {**MAVEN, **change})
    with pytest.raises(targets.TargetError):
        targets.load("one", tmp_path)


def test_req127_a_name_is_a_file_name_and_nothing_else(tmp_path):
    write(tmp_path, MAVEN)
    for name in ("../one", "one/../one", "", "one.json"):
        with pytest.raises(targets.TargetError):
            targets.load(name, tmp_path)
    write(tmp_path, MAVEN, name="other")   # the file says another name than the one asked for
    with pytest.raises(targets.TargetError):
        targets.load("other", tmp_path)
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    with pytest.raises(targets.TargetError):
        targets.load("broken", tmp_path)


def test_req127_every_shipped_description_loads():
    assert targets.names(), "no target is described"
    for name in targets.names():
        assert targets.load(name).name == name
