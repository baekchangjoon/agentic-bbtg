"""A target's description: what the measuring tools need to know about one service (REQ-127)."""
import json
import subprocess

import pytest

from tests.judgement import precheck_targets, runner, targets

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


# --- the working folder of a run made from a described target or from a fixture folder (REQ-308, REQ-309) ------------

def _git(folder, *args) -> str:
    return subprocess.run([*runner.SAFE_GIT, "-C", str(folder), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def test_req308_a_run_starts_from_the_baseline_of_a_described_target(tmp_path, monkeypatch):
    source = tmp_path / "baseline"
    source.mkdir()
    (source / "build.gradle.kts").write_text("plugins { java }\n")
    _git(source, "init", "-q")
    _git(source, "add", "-A")
    _git(source, *runner.IDENTITY, "commit", "-q", "-m", "baseline")
    asked = []
    monkeypatch.setattr(precheck_targets, "baseline", lambda target: asked.append(target) or source)
    dest = tmp_path / "run/repo"
    before, head = runner.prepare(dest, "target", target="error-envelope-service")
    assert asked == [targets.load("error-envelope-service")]
    assert asked[0].source["folder"] == "error-envelope-service"   # one folder of the repository is the target
    assert (dest / "build.gradle.kts").is_file()
    assert before is None and head == _git(source, "rev-parse", "HEAD") == _git(dest, "rev-parse", "HEAD")
    assert _git(dest, "remote") == "" and _git(dest, "status", "--porcelain") == ""


def test_req309_a_run_starts_from_a_copy_of_a_fixture_folder_with_one_commit(tmp_path):
    fixture = tmp_path / "fixture"
    (fixture / "src/com/example").mkdir(parents=True)
    (fixture / "src/com/example/Main.java").write_text("class Main {}\n")
    (fixture / "build.xml").write_text("<project/>\n")
    (fixture / ".codegraph").mkdir()   # what a tool on this machine may leave: not part of the target
    (fixture / ".codegraph/index").write_text("x")
    dest = tmp_path / "run/repo"
    for _ in range(2):   # the second time over what the first left
        before, head = runner.prepare(dest, "fixture", fixture=fixture)
        assert before is None and head == _git(dest, "rev-parse", "HEAD")
        assert _git(dest, "rev-list", "--count", "HEAD") == "1"
        assert _git(dest, "ls-files").splitlines() == ["build.xml", "src/com/example/Main.java"]
        assert _git(dest, "status", "--porcelain") == "" and not (dest / ".codegraph").exists()
        (dest / "left.txt").write_text("x")
    assert not (fixture / ".git").exists()


@pytest.mark.parametrize("base, missing", [("fixture", "fixture"), ("target", "target")])
def test_req308_a_base_without_its_source_is_refused(tmp_path, base, missing):
    with pytest.raises(ValueError, match=missing):
        runner.prepare(tmp_path / "repo", base)


def test_req309_the_ant_example_builds_all_of_src_and_has_no_test():
    example = runner.FIXTURES / "ant-src-root"
    build = (example / "build.xml").read_text(encoding="utf-8")
    assert '<javac srcdir="src"' in build and "excludes" not in build
    files = sorted(path.relative_to(example).as_posix() for path in example.rglob("*") if path.is_file())
    assert files == [".gitignore", "build.xml", "src/com/example/Main.java"]
