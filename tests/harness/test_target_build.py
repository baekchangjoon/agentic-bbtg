"""The comparison of a target's usual build before and after a run (REQ-308): with a stand-in for docker, and once
with a real container on a tiny example that needs no network."""
import json
import os
import signal
import subprocess
from pathlib import Path

import pytest

from evaluator.procgroup import Terminated
from tests.harness.conftest import docker_ps, git
from tests.judgement import target_build
from tests.judgement.observe import OBSERVE_IMAGE, Observation
from tests.judgement.targets import Target

TARGET = Target(name="one", source={}, source_root="src", left_out={}, class_files="target/classes",
                coverage_includes="com.one.*", dependency_caches=("/root/.m2",), jdk=17)
PLACED = Observation(tests_dir="src/bbtg", committed=True,
                     added=["src/bbtg/pom.xml", "src/bbtg/src/test/java/GetIT.java"])


def write_report(copy: Path, tests: int, folder: str = "target/surefire-reports", broken: dict | None = None) -> None:
    """Test cases t0, t1, ...; `broken` maps a name to the element that says how it ended (failure, error)."""
    (copy / folder).mkdir(parents=True, exist_ok=True)
    ends = {f"t{index}": "" for index in range(tests)} | {name: f"<{end}/>" for name, end in (broken or {}).items()}
    cases = "".join(f'<testcase classname="A" name="{name}">{end}</testcase>' for name, end in ends.items())
    (copy / folder / "TEST-A.xml").write_text(f"<testsuite>{cases}</testsuite>")


class Docker:
    """Stands in for the container: `ends` says per build (exit code, tests in its report[, the broken ones]), a text for a container
    that printed only that, None for one that did not end in time, or an exception to raise."""

    def __init__(self, monkeypatch, *ends):
        self.ends, self.started, self.removed = list(ends), [], []
        monkeypatch.setattr(target_build.compare_tests, "tail_of", self.run)
        monkeypatch.setattr(target_build, "remove_container", self.removed.append)

    def run(self, argv, timeout):
        copy = next(Path(part.removesuffix(":/work")) for part in argv if part.endswith(":/work"))
        self.started.append({"argv": argv, "timeout": timeout, "copy": copy, "name": argv[argv.index("--name") + 1]})
        assert (copy / ".git").is_dir()
        end = self.ends.pop(0)
        if isinstance(end, BaseException):
            raise end
        if end is None:
            return None, ""
        if isinstance(end, str):
            return 125, end
        code, tests, *broken = end
        if tests:
            write_report(copy, tests, broken=broken[0] if broken else None)
        return 0, f"[ERROR] some output\n{target_build.ENDED} {code}\n"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A baseline, and the working folder a run finished with, in the place `repeat` gives it."""
    baseline, finished = tmp_path / "baseline", tmp_path / "work/ctx/01/repo"
    for folder in (baseline, finished):
        folder.mkdir(parents=True)
        (folder / "pom.xml").write_text("<project/>")
        (folder / ".gitignore").write_text("target/\n")
        git(folder, "init", "-q")
        git(folder, "add", "-A")
        git(folder, "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "one")
    monkeypatch.setattr(target_build, "WORK", tmp_path / "work")
    monkeypatch.setattr(target_build.targets, "load", lambda name: TARGET)
    monkeypatch.setattr(target_build.precheck_targets, "baseline", lambda target: baseline)
    monkeypatch.setattr(target_build, "_starts", {})
    return finished


def left_copies(finished: Path) -> list[Path]:
    return [path for path in (finished.parents[2] / "target-build").iterdir() if path.name != "cache"]


@pytest.mark.parametrize("end, words", [
    ((0, 3), []), ((1, 3), ["exit code 1"]), ((0, 5), ["5 tests"]), ((1, 0), ["exit code 1", "0 tests"]),
], ids=["same", "exit code", "number of tests", "both"])
def test_req308_the_exit_code_and_the_number_of_tests_are_compared(world, monkeypatch, end, words):
    docker = Docker(monkeypatch, (0, 3), end)
    passed, problems = target_build.placement_and_build("one", "maven")(PLACED, world)
    assert passed is (not words) and len(problems) == len(words)
    for word, problem in zip(words, problems):
        assert word in problem and target_build.NOT_COMPARED not in problem
    assert docker.removed == [run["name"] for run in docker.started] and left_copies(world) == []
    kept = json.loads((world.parent / "target-build.json").read_text(encoding="utf-8"))
    assert (kept["start"]["exit_code"], kept["start"]["tests"]) == (0, 3)
    assert (kept["finished"]["exit_code"], kept["finished"]["tests"]) == end
    assert "some output" in kept["finished"]["output"]


def test_req308_a_build_that_failed_before_too_is_no_change(world, monkeypatch):
    Docker(monkeypatch, (1, 3), (1, 3))
    assert target_build.placement_and_build("one", "maven")(PLACED, world) == (True, [])


@pytest.mark.parametrize("start, end, named", [
    ({"t0": "failure"}, {"t0": "failure", "t1": "failure"}, ["A#t1"]),
    ({"t0": "failure"}, {"t0": "failure", "t1": "error"}, ["A#t1"]),
    ({"t0": "failure"}, {"t1": "failure"}, ["A#t1"]),
    ({"t0": "failure"}, {"t0": "error"}, []),
    ({"t0": "failure", "t1": "error"}, {"t0": "failure"}, []),
], ids=["fails", "errors", "another one", "in both", "one less"])
def test_req308_a_newly_failing_test_is_named_when_the_build_failed_before_too(world, monkeypatch, start, end, named):
    Docker(monkeypatch, (1, 3, start), (1, 3, end))
    passed, problems = target_build.placement_and_build("one", "maven")(PLACED, world)
    assert passed is (not named) and len(problems) == len(named)
    for name, problem in zip(named, problems):
        assert name in problem and "A#t0" not in problem
    kept = json.loads((world.parent / "target-build.json").read_text(encoding="utf-8"))
    assert kept["start"]["failing"] == sorted(f"A#{name}" for name in start)
    assert kept["finished"]["failing"] == sorted(f"A#{name}" for name in end)


def test_req308_the_newly_failing_tests_named_are_bounded(world, monkeypatch):
    Docker(monkeypatch, (1, 50, {"t0": "failure"}), (1, 50, {f"t{index}": "failure" for index in range(50)}))
    problem, = target_build.placement_and_build("one", "maven")(PLACED, world)[1]
    assert problem.count("A#t") == target_build.NAMES_TOLD and "49 tests" in problem


@pytest.mark.parametrize("end, words", [((0, 3), None), ((0, 5), "5 tests")], ids=["same", "changed"])
def test_req308_evidence_that_cannot_be_written_does_not_lose_the_verdict(world, monkeypatch, capsys, end, words):
    Docker(monkeypatch, (0, 3), end)
    (world.parent / "target-build.json").mkdir()   # writing the file raises an OSError
    passed, problems = target_build.placement_and_build("one", "maven")(PLACED, world)
    assert passed is (words is None) and len(problems) == (0 if words is None else 1)
    assert words is None or words in problems[0]
    assert "target-build.json" in capsys.readouterr().err


def test_req308_the_problems_of_the_placement_are_told_as_well(world, monkeypatch):
    Docker(monkeypatch, (0, 3), (0, 4))
    passed, problems = target_build.placement_and_build("one", "maven")(Observation(tests_dir="src/bbtg"), world)
    assert not passed and "nothing was committed" in problems and "4 tests" in problems[-1]


@pytest.mark.parametrize("end, words", [
    ("docker: Cannot connect to the Docker daemon", "Cannot connect"), (None, "did not end within"),
    (FileNotFoundError("docker"), "docker"), (subprocess.SubprocessError("lost"), "lost"),
], ids=["not started", "time limit", "no docker", "other"])
def test_req308_a_failure_of_the_comparison_is_not_a_changed_build(world, monkeypatch, end, words):
    """The run is paid for: the check answers, so that `repeat` writes its result line."""
    docker = Docker(monkeypatch, (0, 3), end)
    passed, problems = target_build.placement_and_build("one", "maven")(PLACED, world)
    assert not passed and len(problems) == 1
    assert problems[0].startswith(target_build.NOT_COMPARED) and words in problems[0]
    assert docker.removed == [run["name"] for run in docker.started] and left_copies(world) == []
    kept = json.loads((world.parent / "target-build.json").read_text(encoding="utf-8"))
    assert kept["finished"] is None and words in kept["not_compared"]


def test_req308_the_result_line_of_a_run_that_was_not_compared_is_kept(world, monkeypatch, tmp_path):
    from tests.judgement import runner

    Docker(monkeypatch, (0, 3), None)
    monkeypatch.setenv("BBTG_REPEAT", "1")
    monkeypatch.setattr(runner, "RESULTS", tmp_path / "results")
    monkeypatch.setattr(runner, "run_once", lambda *args, **more: (PLACED, world))
    with pytest.raises(AssertionError, match=target_build.NOT_COMPARED):
        runner.repeat("ctx", target_build.placement_and_build("one", "maven"))
    row = json.loads((tmp_path / "results/ctx.jsonl").read_text(encoding="utf-8"))
    assert row["passed"] is False and row["problems"][0].startswith(target_build.NOT_COMPARED)


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), Terminated("SIGTERM")])
def test_req308_a_stop_removes_the_container_and_ends_the_session(world, monkeypatch, stop):
    docker = Docker(monkeypatch, (0, 3), stop)
    check = target_build.placement_and_build("one", "maven")
    with pytest.raises(KeyboardInterrupt):
        check(PLACED, world)
    assert docker.removed == [run["name"] for run in docker.started] and left_copies(world) == []


def test_req308_a_sigterm_during_the_build_removes_the_container(world, monkeypatch):
    docker = Docker(monkeypatch)
    before = signal.getsignal(signal.SIGTERM)

    def killed(argv, timeout):
        docker.started.append({"name": argv[argv.index("--name") + 1]})
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("the signal did not cut in")

    # were it not taken, the signal would end this test process: a handler that fails the test stands in
    monkeypatch.setattr(target_build.compare_tests, "tail_of", killed)
    signal.signal(signal.SIGTERM, lambda *args: pytest.fail("SIGTERM was not taken"))
    try:
        with pytest.raises(KeyboardInterrupt):
            target_build.start_result("one", "maven")
    finally:
        signal.signal(signal.SIGTERM, before)
    assert docker.removed == [run["name"] for run in docker.started] and len(docker.removed) == 1


def test_req308_the_start_is_built_once_per_target_and_never_in_the_folders_themselves(world, monkeypatch):
    docker = Docker(monkeypatch, (0, 3), (0, 3), (0, 3))
    write_report(world, 9)   # what the agent's own build left in the working folder
    check = target_build.placement_and_build("one", "maven")
    assert check(PLACED, world) == (True, []) and check(PLACED, world) == (True, [])
    assert len(docker.started) == 3   # one start, two finished folders
    assert len({run["copy"] for run in docker.started}) == 3 and world not in {run["copy"] for run in docker.started}
    assert (world / "target/surefire-reports/TEST-A.xml").read_text().count("<testcase") == 9


def test_req308_reports_that_were_there_before_the_build_are_not_counted(world, monkeypatch):
    write_report(world, 9, "old/target/surefire-reports")
    Docker(monkeypatch, (0, 3), (0, 3))
    assert target_build.placement_and_build("one", "maven")(PLACED, world) == (True, [])


@pytest.mark.parametrize("tool, words", [
    ("maven", ["mvn -q -B test"]), ("gradle", ["chmod +x gradlew", "./gradlew --no-daemon test"])])
def test_req308_the_container_is_labelled_bounded_in_time_and_uses_the_targets_jdk(world, monkeypatch, tool, words):
    docker = Docker(monkeypatch, (0, 3))
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", "image-of-the-runs:1")
    target_build.start_result("one", tool)
    argv, script = docker.started[0]["argv"], " ".join(docker.started[0]["argv"])
    assert "image-of-the-runs:1" in argv and argv[argv.index("--label") + 1] == target_build.MARK
    assert argv[argv.index("--pull") + 1] == "never" and "--rm" in argv
    assert docker.started[0]["timeout"] == target_build.TIME_LIMIT_S
    assert "/usr/lib/jvm/java-17-" in script and all(word in script for word in words)
    assert script.index("java-17-") < script.index(words[-1])
    assert not any(str(world) in part for part in argv)


def test_req308_a_start_that_fails_before_any_test_is_nothing_to_compare_with(world, monkeypatch):
    Docker(monkeypatch, (1, 0), (1, 0))
    with pytest.raises(target_build.NotCompared, match="before any test"):
        target_build.start_result("one", "maven")
    passed, problems = target_build.placement_and_build("one", "maven")(PLACED, world)   # not kept as a result
    assert not passed and problems[0].startswith(target_build.NOT_COMPARED)


def test_req308_a_start_without_tests_that_passes_can_be_compared(world, monkeypatch):
    Docker(monkeypatch, (0, 0), (0, 0))   # error-envelope-service has no tests of its own
    assert target_build.placement_and_build("one", "gradle")(
        Observation(tests_dir="src/bbtg", committed=True,
                    added=["src/bbtg/build.gradle.kts", "src/bbtg/src/test/java/GetIT.java"]), world) == (True, [])


def test_req308_a_report_that_cannot_be_read_is_not_a_number_of_tests(world, monkeypatch):
    docker = Docker(monkeypatch, (0, 3))
    real = docker.run

    def broken(argv, timeout):
        out = real(argv, timeout)
        (docker.started[-1]["copy"] / "target/surefire-reports/TEST-B.xml").write_text("<testsuite>")
        return out

    monkeypatch.setattr(target_build.compare_tests, "tail_of", broken)
    with pytest.raises(target_build.NotCompared, match="TEST-B.xml"):
        target_build.start_result("one", "maven")


# The build of the tiny example: needs JDK 17 and writes one test case per line of the file `cases`: its name, then
# "failure" when it fails. It ends with 1 when one failed.
BUILD = """java -version 2>&1 | grep -q '"17' || exit 9
[ ! -e target/left ] || exit 8
mkdir -p target/surefire-reports
{ echo '<testsuite>'; while read -r name end; do
    echo "<testcase classname='A' name='$name'>${end:+<$end/>}</testcase>"; done < cases
  echo '</testsuite>'; } > target/surefire-reports/TEST-A.xml
! grep -q failure cases
"""


@pytest.mark.docker
def test_req308_the_comparison_in_a_real_container(world, monkeypatch):
    image = os.environ.get("BBTG_SANDBOX_IMAGE") or OBSERVE_IMAGE
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", image)
    monkeypatch.setitem(target_build.COMMANDS, "maven", "sh build.sh")
    baseline = target_build.precheck_targets.baseline(TARGET)
    for folder in (baseline, world):
        (folder / "build.sh").write_text(BUILD)
        (folder / "cases").write_text("a\nb failure\n")   # the start build fails already
    (world / "target").mkdir()
    (world / "target/left").write_text("build output of the agent's own build")
    check = target_build.placement_and_build("one", "maven")
    assert check(PLACED, world) == (True, [])
    assert (world / "target/left").exists() and not (world / "target/surefire-reports").exists()

    (world / "cases").write_text("a failure\nb failure\n")   # the same exit code and number of tests
    passed, problems = check(PLACED, world)
    assert not passed and len(problems) == 1 and "A#a" in problems[0] and "A#b" not in problems[0]

    (world / "cases").write_text("a\nb failure\nc\n")
    passed, problems = check(PLACED, world)
    assert not passed and len(problems) == 1 and "3 tests" in problems[0]

    (world / "build.sh").write_text("exit 125\n")   # the build's own code, not docker's
    passed, problems = check(PLACED, world)
    assert not passed and "exit code 125" in problems[0]

    (world / "build.sh").write_text("sleep 300\n")
    monkeypatch.setattr(target_build, "TIME_LIMIT_S", 5)
    passed, problems = check(PLACED, world)
    assert not passed and problems[0].startswith(target_build.NOT_COMPARED)
    assert docker_ps(target_build.MARK) == [] and left_copies(world) == []
