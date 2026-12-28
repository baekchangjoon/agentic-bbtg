"""Does a target's usual build end as it did before a run (REQ-308)?

The build is run in a container of its own on a copy: once for the commit the runs of a target start from (kept for
the session), and once for each finished working folder. The exit code, the number of tests and the failing tests in
the reports that build wrote are compared. The copy is taken as git sees the folder: what the repository ignores (build output, also
that of the agent's own builds) is removed from it first.

A failure of the comparison itself (no container, the time limit) is NotCompared, never a changed build. What both
builds ended with, and the tail of their output, is kept in target-build.json beside the working folder.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from evaluator import reports
from evaluator.procgroup import Terminated
from harness.cli import stop_signals_raise
from tests.judgement import compare_tests, precheck_targets, targets
from tests.judgement.observe import OBSERVE_IMAGE, Observation, check_placement, remove_container
from tests.judgement.targets import Target

WORK = Path(__file__).resolve().parent / "work"
COMMANDS = {"maven": "mvn -q -B test", "gradle": "chmod +x gradlew; ./gradlew --no-daemon test"}
TIME_LIMIT_S = 1800
MARK = f"bbtg-target-build={os.getpid()}"   # the label of this process's containers
ENDED = "__BUILD_ENDED__"
NOT_COMPARED = "the target's usual build was not compared"
OUTPUT_KEPT = 20_000
NAMES_TOLD, NAME_CHARS = 10, 200   # of newly failing tests in a problem; target-build.json holds them all


class NotCompared(RuntimeError):
    """The comparison could not be made. It says nothing about the target's build."""


@dataclass(frozen=True)
class BuildResult:
    exit_code: int
    tests: int     # test cases in the reports the build wrote
    failing: tuple[str, ...]   # the names of the tests that failed or errored, sorted
    output: str    # its tail


_starts: dict[tuple[str, str], BuildResult] = {}   # by target and build tool, for this process


def _script(target: Target, command: str) -> str:
    return (precheck_targets.java_home(target.jdk)
            + "git -c safe.directory=/work -c core.hooksPath=/dev/null clean -ffdXq || exit 92\n"
            f'( {command} )\ncode=$?\necho; echo "{ENDED} $code"\n')


def _build(source: Path, target: Target, build_tool: str, cache: Path, own_cache: bool) -> BuildResult:
    """Runs the usual build on a copy of `source`. `cache` holds the target's dependency folders; with `own_cache` the
    build is given a copy of it, so that what a finished working folder does to it reaches no other build."""
    if not (source / ".git").is_dir():
        raise NotCompared(f"no repository at {source}")
    folder = WORK / "target-build"
    folder.mkdir(parents=True, exist_ok=True)
    # a new path each time: a folder made again at the same path can be shown to a container as the old one
    place = Path(tempfile.mkdtemp(prefix=f"{target.name}-", dir=folder))
    copy, container = place / "repo", f"bbtg-target-build-{uuid.uuid4().hex[:10]}"
    started = False
    try:
        compare_tests.clone(source, copy)
        if own_cache:
            compare_tests.clone(cache, place / "cache")
            cache = place / "cache"
        for path in target.dependency_caches:
            (cache / compare_tests.cache_name(path)).mkdir(parents=True, exist_ok=True)
        before = reports.snapshot(copy)
        image = os.environ.get("BBTG_SANDBOX_IMAGE") or OBSERVE_IMAGE
        started = True
        code, text = compare_tests.tail_of(
            ["docker", "run", "--rm", "--pull", "never", "--name", container, "--label", MARK,
             *compare_tests.RESTRICT, *compare_tests.mounts(target, cache), "-v", f"{copy}:/work", "-w", "/work",
             image, *compare_tests.bounded(_script(target, COMMANDS[build_tool]))], timeout=TIME_LIMIT_S)
        if code is None:
            raise NotCompared(f"the build did not end within {TIME_LIMIT_S} s")
        ended = re.findall(rf"^{ENDED} (\d+)$", text, re.MULTILINE)
        if code != 0 or not ended:   # docker's own failure, or the script stopped before or during the build
            raise NotCompared(f"the container ended with {code} and not with the build's result: {text.strip()[-500:]}")
        cases, unreadable = reports.read_cases(reports.new_reports(copy, before), root=copy)
        if unreadable:
            raise NotCompared(f"a test report could not be read: {unreadable[0][1]}")
        failing = sorted(name for name, status in reports.fold(cases).items() if status in ("failed", "error"))
        return BuildResult(int(ended[-1]), len(cases), tuple(failing), text[-OUTPUT_KEPT:])
    finally:
        warning = remove_container(container) if started else None
        if warning:
            print(warning, file=sys.stderr)
        shutil.rmtree(place, ignore_errors=True)


def _stopped_ends_the_session(build: Callable[[], BuildResult]) -> BuildResult:
    """A stop from outside removes the container and leaves as KeyboardInterrupt (as runner.run_or_stop has it): pytest
    then ends the session instead of going on to the next paid run."""
    try:
        with stop_signals_raise():
            return build()
    except Terminated as stop:
        raise KeyboardInterrupt(f"the build of a target was stopped ({stop})") from stop


def start_result(name: str, build_tool: str) -> BuildResult:
    """What the usual build of the target `name` ends with at the commit its runs start from; built once per process.
    NotCompared when it fails before any test: every broken build would look the same."""
    key = (name, build_tool)
    if key not in _starts:
        target = targets.load(name)
        cache = WORK / "target-build/cache" / name
        result = _stopped_ends_the_session(
            lambda: _build(precheck_targets.baseline(target), target, build_tool, cache, own_cache=False))
        if result.exit_code != 0 and result.tests == 0:
            raise NotCompared(f"the build of the start commit ended with {result.exit_code} before any test: "
                              f"{result.output.strip()[-500:]}")
        _starts[key] = result
    return _starts[key]


def finished_result(name: str, build_tool: str, workdir: Path) -> BuildResult:
    """What the same build ends with in a finished working folder (a copy of it)."""
    target = targets.load(name)
    cache = WORK / "target-build/cache" / name
    return _stopped_ends_the_session(lambda: _build(Path(workdir), target, build_tool, cache, own_cache=True))


def compare(name: str, build_tool: str, workdir: Path) -> list[str]:
    """What is wrong with the target's usual build in a finished working folder; nothing when it ends as before. A test
    that failed at the start too is no problem.

    A stop during the finished build (KeyboardInterrupt) leaves no result line for a run that is paid for. The run's
    observation.json and its working folder are there by then: they allow judging it again without a model.
    """
    start = finished = failure = None
    try:
        start = start_result(name, build_tool)
        finished = finished_result(name, build_tool, workdir)
    except Exception as problem:   # the run is paid for: its result line is kept
        failure = str(problem) if isinstance(problem, NotCompared) else f"{type(problem).__name__}: {problem}"
    evidence = {"command": COMMANDS[build_tool], "start": start and asdict(start),
                "finished": finished and asdict(finished), "not_compared": failure}
    kept = Path(workdir).parent / "target-build.json"
    try:
        kept.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as unwritten:   # the verdict does not depend on it
        print(f"{kept} could not be written: {unwritten}", file=sys.stderr)
    if failure is not None:
        return [f"{NOT_COMPARED}: {failure}"]
    problems = []
    if finished.exit_code != start.exit_code:
        problems.append(f"the target's usual build ends with exit code {finished.exit_code}, "
                        f"before the run with {start.exit_code}")
    if finished.tests != start.tests:
        problems.append(f"the target's usual build runs {finished.tests} tests, before the run {start.tests}")
    newly = [name for name in finished.failing if name not in start.failing]
    if newly:
        told = ", ".join(name[:NAME_CHARS] for name in newly[:NAMES_TOLD])
        more = f" and {len(newly) - NAMES_TOLD} more" if len(newly) > NAMES_TOLD else ""
        problems.append(f"{len(newly)} tests of the target fail that did not before the run: {told}{more}")
    return problems


def placement_and_build(name: str, build_tool: str) -> Callable[[Observation, Path], tuple[bool, list[str]]]:
    """REQ-308 in the shape `repeat` calls: the tests are where they belong, and the usual build ends as before."""
    def judged(obs: Observation, workdir: Path) -> tuple[bool, list[str]]:
        problems = [*check_placement(obs, build_tool)[1], *compare(name, build_tool, workdir)]
        return not problems, problems
    judged.wants_workdir = True
    return judged
