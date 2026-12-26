"""The validity half of `full`: the caller's command run repeatedly, judged from the JUnit reports each run wrote."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from evaluator import leftovers
from evaluator.environment import in_container
from evaluator.procgroup import run_group
from evaluator.reports import (MARKED_ERROR, MARKED_EXPECTED, MARKED_NOT_RUN, MARKED_PASSING, REPORT_PATTERNS,
                               ReportError, fold, fold_marked, new_reports, read_cases, snapshot)
from evaluator.selection import Selection
from evaluator.structure.event_declared import EVENT_TAGS, events_by_test
from evaluator.structure.suspected_defect import Marks

RUN_ID_PREFIX = "bbtg-eval-"
RUN_ID_VARIABLE = "BBTG_EVAL_RUN_ID"
COMPOSE_VARIABLE = "COMPOSE_PROJECT_NAME"
COVERAGE_VARIABLE = "BBTG_EVAL_COVERAGE_DIR"
TOOL_FOLDER = ".bbtg-eval"
"""The tool's own folder in the working folder; it holds a `.gitignore` of `*` (owned_folder)."""
OUTPUT_FOLDER = Path(TOOL_FOLDER) / "output"
TAIL_CHARACTERS = 20_000
MAX_LOG_BYTES = 1024 * 1024 * 1024
"""A run whose output grows beyond this is ended and not evaluated (the disk is not filled without bound)."""
MAX_NAMED = 10
MAX_SUSPECTED_DEFECTS = 200
"""At most this many marked tests are listed in the result; the number of the rest is given."""
CONCRETE_KINDS = ("class_declaration", "record_declaration")
METHOD_MARKERS = frozenset({"Test", "ParameterizedTest", "RepeatedTest"})
"""Markers whose cases the report names after the method itself."""
DOCKER_CHECK = "docker-leftovers"
PROCESS_CHECK = "process-leftovers"
FAULT_SKIPPED = "앞선 반복이 모두 통과하지 않아 결함을 켠 실행을 돌리지 않았다"


class UnsafeFolder(Exception):
    """A folder the evaluator writes into would go through a link or is not a folder."""


@dataclass(frozen=True)
class CoverageTarget:
    """What the coverage rule inspects: the last repeat that could be evaluated."""
    folder: Path
    """Its coverage folder, as the evaluator made it (the command may have replaced it since)."""
    executed: frozenset[str]
    """`<class>#<method>` of the target tests that ran in it."""


@dataclass
class RunsResult:
    runs: list[dict]
    flaky: list[str]
    set_mismatch: list[str]
    fault: dict
    executed_events: dict[str, int]
    """For each event tag, the tagged tests the last repeat without problems executed."""
    unmet: list[str] = field(default_factory=list)
    """Validity checks that failed: exit code 1 unless something is not evaluated."""
    not_evaluated: list[str] = field(default_factory=list)
    """Why the tool cannot be sure: exit code 2."""
    skipped_checks: list[str] = field(default_factory=list)
    """Checks that could not be made (Docker unusable): reported, never a verdict by themselves."""
    coverage_target: CoverageTarget | None = None
    """None when the coverage rule is off or no repeat could be evaluated."""
    in_container: bool = False
    """Decided once, before any command ran: a command running as root can remove the file the answer rests on."""
    suspected_defects: list[dict] = field(default_factory=list)
    """Marked tests seen in a report (at most MAX_SUSPECTED_DEFECTS, by name): name, reason, and per run (repeats and the
    fault run) whether it failed."""
    suspected_defects_more: int = 0
    """How many more marked tests there were than are listed."""


@dataclass
class _DockerWatch:
    """Whether Docker has been seen usable in this evaluation. "Skipped" is only for Docker that was never
    usable: once it worked, a listing that fails later leaves the run's leftovers unknown (not evaluated)."""
    seen_usable: bool = False


@dataclass
class _Run:
    record: dict
    executed: set[str]
    """Target tests that ran (not skipped)."""
    failed: set[str]
    """Every test that failed or errored, target or not, except the marked tests set aside (see _set_aside)."""
    unmet: list[str]
    not_evaluated: list[str]
    skipped_checks: list[str] = field(default_factory=list)
    coverage_folder: Path | None = None
    marked: dict[str, str] = field(default_factory=dict)
    """The marked target tests in this run's reports and how each ended (`fold_marked`); set by `_settle`."""
    pending: _Pending | None = None
    """What `_settle` needs to judge the run's tests once it is known which classes are unmarked; None when the
    run has no cases to judge."""
    collided: set[str] = field(default_factory=set)
    """Class names whose cases came from more than one report file in this run."""


@dataclass
class _Pending:
    kind: str
    label: str
    cases: list
    statuses: dict[str, str]
    target_names: set[str]
    outcome: object
    timeout_s: float


def evaluate_runs(selection: Selection, cwd: Path, command: str, repeats: int, timeout_s: float,
                  faults: dict[str, str], coverage_root: Path | None) -> RunsResult:
    root = cwd.resolve()
    targets = _targets(selection)
    result = RunsResult([], [], [], {"ran": False, "reason": "", "failed": []}, dict.fromkeys(EVENT_TAGS, 0))
    repeated: list[_Run] = []
    docker = _DockerWatch()
    result.in_container = container = in_container()
    try:
        for index in range(1, repeats + 1):
            repeated.append(_run(index, "repeat", root, command, timeout_s, faults, targets, coverage_root, docker,
                                 container))
    except UnsafeFolder as error:
        result.not_evaluated.append(str(error))
    # A class name with cases from two report files in any repeat is unmarked in every run of the evaluation.
    unmarked = {name for run in repeated for name in run.collided}
    for run in repeated:
        _settle(run, targets.marks, unmarked)
    result.suspected_defects, result.suspected_defects_more = _suspected_defects(repeated, targets.marks)
    result.runs = [run.record for run in repeated]
    result.skipped_checks = sorted({check for run in repeated for check in run.skipped_checks})
    result.flaky = _flaky(repeated)
    result.set_mismatch = _set_mismatch(repeated)
    result.executed_events = _executed_events(selection, repeated)
    result.coverage_target = _coverage_target(repeated)
    result.unmet += [problem for run in repeated for problem in run.unmet]
    # A collision of a class name that carries a mark is unmet in itself (and so the fault run does not run).
    result.unmet += _mark_collisions(unmarked, targets.marks)
    result.not_evaluated += [problem for run in repeated for problem in run.not_evaluated]
    if result.set_mismatch:
        result.unmet.append(f"반복 사이에 실행된 평가 대상 테스트의 집합이 다르다: {_names(result.set_mismatch)}")
    if faults:
        if result.unmet or result.not_evaluated:
            result.fault = {"ran": False, "reason": FAULT_SKIPPED, "failed": []}
        else:
            try:
                fault_run = _run(repeats + 1, "fault", root, command, timeout_s, faults, targets, coverage_root,
                                  docker, container)
            except UnsafeFolder as error:
                result.not_evaluated.append(str(error))
                return result
            _settle(fault_run, targets.marks, set())   # a marked class never counts for the fault decision
            result.runs.append(fault_run.record)
            result.suspected_defects, result.suspected_defects_more = _suspected_defects([*repeated, fault_run], targets.marks)
            result.skipped_checks = sorted({*result.skipped_checks, *fault_run.skipped_checks})
            result.fault = {"ran": True, "reason": "", "failed": fault_run.record["failed"]}
            result.unmet += fault_run.unmet
            result.not_evaluated += fault_run.not_evaluated
    return result


@dataclass(frozen=True)
class _Targets:
    classes: set[str]
    """Every type of the selected test files: their report cases are the evaluated ones."""
    expected_classes: set[str]
    """Concrete classes that run tests (their own or an inherited type's): each must be in the report."""
    expected_tests: set[str]
    """`<binary name>#<method>` of each @Test, @ParameterizedTest or @RepeatedTest method of a concrete
    class: each must be in the report. Abstract classes and interfaces report their methods under the
    concrete subclass, and @TestFactory / @TestTemplate cases carry other names: those are checked by
    class only."""
    uncarried: dict[str, _Uncarried]
    """Abstract classes and interfaces with test methods that no selected concrete class extends or
    implements, by binary name: each run's report must hold all their required method names under
    one eligible class, or nothing ran them."""
    marks: Marks
    """Which report test names are marked tests (suspected defects of the target)."""


@dataclass(frozen=True)
class _Uncarried:
    method_names: frozenset[str]
    """Names of the @Test, @ParameterizedTest and @RepeatedTest methods. Empty: only a selected concrete
    subclass can carry the type, so it never counts as carried."""
    selected_classes: frozenset[str]
    """Binary names of every selected type; one of them is eligible only if it inherits from the type."""
    inheritors: frozenset[str]
    """Binary names of the selected types that inherit from the type."""


def _targets(selection: Selection) -> _Targets:
    declarations = [declaration for java in selection.tests for declaration in java.types]
    with_tests = {declaration.name for declaration in declarations
                  if any(method.is_test for method in declaration.methods)}
    parents: dict[str, set[str]] = {}
    for declaration in declarations:
        written = [declaration.superclass, *declaration.interfaces] if declaration.superclass else declaration.interfaces
        parents.setdefault(declaration.name, set()).update(name.rsplit(".", 1)[-1] for name in written)
    concrete = [declaration for declaration in declarations
                if declaration.kind in CONCRETE_KINDS and not declaration.is_abstract]
    concrete_ids = {id(declaration) for declaration in concrete}
    carried: set[str] = set()
    expected_classes = set()
    for declaration in concrete:
        ancestors = _ancestors(declaration.name, parents)
        carried |= ancestors
        if declaration.name in with_tests or ancestors & with_tests:
            expected_classes.add(declaration.binary_name)
    expected_tests = {f"{declaration.binary_name}#{method.name}" for declaration in concrete
                      for method in declaration.methods
                      if method.is_test and METHOD_MARKERS.intersection(method.annotations)}
    selected = frozenset(declaration.binary_name for declaration in declarations)
    uncarried = {declaration.binary_name: _Uncarried(
                     frozenset(method.name for method in declaration.methods
                               if method.is_test and METHOD_MARKERS.intersection(method.annotations)),
                     selected,
                     frozenset(other.binary_name for other in declarations
                               if declaration.name in _ancestors(other.name, parents)))
                 for declaration in declarations
                 if id(declaration) not in concrete_ids and declaration.name in with_tests
                 and declaration.name not in carried}
    return _Targets({declaration.binary_name for declaration in declarations}, expected_classes, expected_tests,
                    uncarried, Marks(selection))


def _ancestors(name: str, parents: dict[str, set[str]]) -> set[str]:
    """Simple names of the selected types `name` extends or implements, directly or through others."""
    found: set[str] = set()
    pending = list(parents.get(name, ()))
    while pending:
        parent = pending.pop()
        if parent not in found:
            found.add(parent)
            pending.extend(parents.get(parent, ()))
    return found


def _run(index: int, kind: str, root: Path, command: str, timeout_s: float, faults: dict[str, str],
         targets: _Targets, coverage_root: Path | None, docker: _DockerWatch, container: bool) -> _Run:
    """One run of the command. Raises UnsafeFolder, before running anything, when a folder the
    evaluator writes into is now a link (the previous run may have planted one)."""
    run_id = RUN_ID_PREFIX + secrets.token_hex(6)
    output_folder = owned_folder(root, OUTPUT_FOLDER)
    run_coverage = _coverage_folder(root, coverage_root / run_id) if coverage_root is not None else None
    label = f"실행 {index}" if kind == "repeat" else "결함을 켠 실행"
    environment = {name: value for name, value in os.environ.items()
                   if name not in faults and name != COVERAGE_VARIABLE}
    environment[RUN_ID_VARIABLE] = run_id
    environment[COMPOSE_VARIABLE] = run_id
    if kind == "fault":
        environment.update(faults)
    record = {"index": index, "kind": kind, "run_id": run_id, "exit_code": None, "timed_out": False,
              "tests": 0, "skipped": 0, "failed": [], "failed_outside": [], "missing_classes": [],
              "not_carried": [], "missing_tests": [], "coverage_dir": "",
              "leftovers": {"containers": [], "networks": [], "volumes": [], "processes": [], "unmarked": [],
                            "omitted": {}, "container_processes": [], "unreadable_processes": 0},
              "log": (OUTPUT_FOLDER / f"{run_id}.log").as_posix(),
              "reports": 0, "unreadable_reports": [], "output_tail": ""}
    if run_coverage is not None:
        environment[COVERAGE_VARIABLE] = str(run_coverage)
        record["coverage_dir"] = str(run_coverage)
    try:
        before = snapshot(root)
    except ReportError as error:
        return _Run(record, set(), set(), [], [f"{label}: {error}"])
    log = output_folder / f"{run_id}.log"
    docker_before = _docker_ids_before(docker)
    processes_before, processes_unreadable = _processes_before(container)
    # Held from before the run: the tail is read through this descriptor, which stays bound to the
    # file the run writes whatever the command does to the name (a link, a FIFO, a removal).
    reader = os.open(log, os.O_RDONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        outcome = run_group(command, root, environment, timeout_s, log, max_output_bytes=MAX_LOG_BYTES)
        record.update(exit_code=outcome.exit_code, timed_out=outcome.timed_out, output_tail=_tail(reader))
    finally:
        os.close(reader)
    record["leftovers"]["processes"] = list(outcome.survivors)
    processes_lost = _record_container_processes(record, processes_before)
    skipped_checks, docker_lost = _record_docker_leftovers(record, run_id, docker_before, docker)
    if not container:
        skipped_checks = [PROCESS_CHECK, *skipped_checks]
    leftover_unmet = _leftover_problems(label, record)
    not_evaluated = [f"{label}: {reason}" for reason in (docker_lost, processes_unreadable, processes_lost) if reason]
    if outcome.output_limit_hit:
        not_evaluated.append(f"{label}: 출력이 {MAX_LOG_BYTES // 1024 ** 3}GB를 넘어 묶음을 끝냈다: {record['log']}")
    try:
        paths = new_reports(root, before)
    except ReportError as error:
        return _Run(record, set(), set(), leftover_unmet, [*not_evaluated, f"{label}: {error}"], skipped_checks)
    cases, unreadable = read_cases(paths, root=root)
    record["reports"] = len(paths)
    record["unreadable_reports"] = [path.relative_to(root).as_posix() for path, _reason in unreadable]
    not_evaluated += [f"{label}: 결과 보고서를 읽지 못했다: {reason}" for _path, reason in unreadable]

    statuses = fold(cases)
    target_names = {case.name for case in cases if case.class_name in targets.classes}
    executed = {name for name in target_names if statuses[name] != "skipped"}
    reports_by_class: dict[str, set[str]] = {}
    for case in cases:
        reports_by_class.setdefault(case.class_name, set()).add(case.report)
    present_classes = {case.class_name for case in cases}
    methods_by_class: dict[str, set[str]] = {}
    for case in cases:
        methods_by_class.setdefault(case.class_name, set()).add(case.method)
    not_carried = sorted(name for name, type_info in targets.uncarried.items()
                         if not _carried_by_report(type_info, methods_by_class))
    record.update(tests=len(target_names), skipped=len(target_names - executed),
                  missing_classes=sorted((targets.expected_classes - present_classes) | set(not_carried)),
                  not_carried=not_carried,
                  missing_tests=sorted(targets.expected_tests - set(statuses)))
    if not executed:
        searched = f"; 찾아본 곳: {', '.join(REPORT_PATTERNS)}" if not paths else ""
        not_evaluated.append(f"{label}: 평가 대상인 테스트 가운데 실행된 것이 0개다 "
                             f"(이번 실행의 결과 보고서 {len(paths)}개, {_ending(outcome, timeout_s)}{searched})")
    return _Run(record, executed, set(), leftover_unmet, not_evaluated, skipped_checks, run_coverage,
                pending=_Pending(kind, label, cases, statuses, target_names, outcome, timeout_s),
                collided={name for name, reports in reports_by_class.items() if len(reports) > 1})


def _mark_collisions(collided: set[str], marks: Marks) -> list[str]:
    """One unmet problem per marked class the evaluation did not take as marked: a twin among the evaluated files, or
    a class name whose cases came from two report files in a repeat. Unmet whether its tests fail, pass or are
    absent: a mark is not left hidden behind a collision."""
    problems = [f"표시한 클래스 {name}: 평가 대상 파일 둘 이상에 같은 이름의 클래스가 있어 표시로 보지 않았다"
                for name in marks.marked_twins]
    problems += [f"표시한 클래스 {name}의 테스트가 한 실행의 결과 보고서 파일 둘 이상에 있어 표시로 보지 않았다"
                 for name in sorted(collided) if marks.reason(f"{name}#") is not None]
    return problems


def _settle(run: _Run, marks: Marks, unmarked: set[str]) -> None:
    """Judges the run's failed tests and marked tests, a class name in `unmarked` counting as not marked (the fault
    run is given none: there unmarking would count a marked class's failures); adds the run's failed tests to its
    record and its validity problems to `run.unmet`. A run without cases is left as is."""
    pending = run.pending
    if pending is None:
        return
    record = run.record
    marked_names = {name for name in pending.target_names
                    if name.partition("#")[0] not in unmarked and marks.reason(name) is not None}
    run.marked = fold_marked(pending.cases, marked_names)
    run.failed = ({name for name, status in pending.statuses.items() if status in ("failed", "error")}
                  - _set_aside(pending.kind, run.marked))
    record.update(failed=sorted(run.failed & pending.target_names),
                  failed_outside=sorted(run.failed - pending.target_names))
    marked_unmet = _marked_problems(pending.label, run.marked, run.executed) if pending.kind == "repeat" else []
    run.unmet = [*_unmet(pending.label, pending.kind, record, pending.outcome, pending.timeout_s), *marked_unmet,
                 *run.unmet]
    run.pending = None


def _set_aside(kind: str, marked: dict[str, str]) -> set[str]:
    """The marked tests that are not failed tests of the run: in a repeat every one except those that ended in an
    error; in the fault run every one (its decision rests on unmarked tests only)."""
    return {name for name, ending in marked.items() if kind == "fault" or ending != MARKED_ERROR}


def _marked_problems(label: str, marked: dict[str, str], executed: set[str]) -> list[str]:
    """What makes a repeat unmet about the marked tests (the fault run never judges them)."""
    problems = []
    passing = sorted(name for name, ending in marked.items() if ending == MARKED_PASSING)
    if passing:
        problems.append(f"{label}: 표시한 테스트가 통과하거나 통과하는 호출이 있다. 결함이 고쳐졌거나 표시가 틀렸으니 "
                        f"표시를 떼야 한다(그 테스트를 표시한 클래스에서 빼고, 실패하는 경우만 표시한 클래스에 둔다): "
                        f"{_names(passing)}")
    not_run = sorted(name for name, ending in marked.items() if ending == MARKED_NOT_RUN)
    if not_run:
        problems.append(f"{label}: 표시한 테스트가 실행되지 않았다(건너뜀): {_names(not_run)}")
    errored = sorted(name for name, ending in marked.items() if ending == MARKED_ERROR)
    if errored:
        problems.append(f"{label}: 표시한 테스트는 단언의 실패로 끝나야 한다. 예외나 단언 오류가 아닌 failure로 끝나 "
                        f"실패로 센다: {_names(errored)}")
    if executed and not executed - set(marked):
        problems.append(f"{label}: 표시하지 않은 테스트가 하나도 실행되지 않았다")
    return problems


def _suspected_defects(runs: list[_Run], marks: Marks) -> tuple[list[dict], int]:
    """The first MAX_SUSPECTED_DEFECTS marked tests of the runs in name order, each with its reason and, per run it was
    reported in, the run's index and kind and whether it failed (an assertion failure in every invocation, or
    another ending); and how many more there were."""
    seen: dict[str, list[dict]] = {}
    for run in runs:
        for name, ending in run.marked.items():
            seen.setdefault(name, []).append({"index": run.record["index"], "kind": run.record["kind"],
                                              "failed": ending in (MARKED_EXPECTED, MARKED_ERROR)})
    listed = [{"test": name, "reason": marks.reason(name), "runs": entries}
              for name, entries in sorted(seen.items())[:MAX_SUSPECTED_DEFECTS]]
    return listed, max(0, len(seen) - MAX_SUSPECTED_DEFECTS)


def _processes_before(container: bool) -> tuple[leftovers.Scan | None, str]:
    """The processes present before a run, and the reason they could not be read. The snapshot is None
    outside a container (the container-wide check is not made there) and when /proc cannot be read."""
    if not container:
        return None, ""
    try:
        return leftovers.scan(), ""
    except OSError as error:
        return None, f"컨테이너의 프로세스 목록을 읽지 못했다: 이 실행이 남긴 것을 알 수 없다 ({error.strerror})"


def _record_container_processes(record: dict, before: leftovers.Scan | None) -> str:
    """Adds the processes that appeared during the run and are still alive to `record["leftovers"]`; returns
    the reason the run cannot be evaluated, or an empty string. Without a snapshot nothing is compared."""
    if before is None:
        return ""
    try:
        appeared = leftovers.new_processes(before)
    except OSError as error:
        return f"실행 뒤에 컨테이너의 프로세스 목록을 읽지 못했다: 이 실행이 남긴 것을 알 수 없다 ({error.strerror})"
    found = record["leftovers"]
    known = {entry.split(" ", 1)[0] for entry in found["processes"]}
    found["container_processes"] = [entry for entry in appeared.names if entry.split(" ", 1)[0] not in known]
    if appeared.omitted:
        found["omitted"]["container_processes"] = appeared.omitted
    found["unreadable_processes"] = appeared.unreadable
    if appeared.unreadable:
        return (f"실행 뒤 컨테이너에 읽을 수 없는 새 프로세스가 {appeared.unreadable}개 있다: "
                "남은 프로세스인지 알 수 없다")
    return ""


def _docker_ids_before(docker: _DockerWatch) -> set[tuple[str, str]] | None:
    """None when Docker cannot be listed. Until Docker has worked, that skips the check for this run;
    afterwards it is reported by _record_docker_leftovers as a run that cannot be evaluated."""
    try:
        before = leftovers.docker_ids()
    except leftovers.DockerUnavailable:
        return None
    docker.seen_usable = True
    return before


def _record_docker_leftovers(record: dict, run_id: str, before: set[tuple[str, str]] | None,
                             docker: _DockerWatch) -> tuple[list[str], str]:
    """Fills `record["leftovers"]`; returns the checks skipped and, when Docker worked earlier but not
    now, the reason the run cannot be evaluated."""
    if before is None:
        if docker.seen_usable:
            return [], "Docker를 쓸 수 있었는데 이 실행 전에는 목록을 읽지 못했다: 이 실행이 남긴 것을 알 수 없다"
        return [DOCKER_CHECK], ""
    try:
        after = leftovers.after_run(run_id, before)
    except leftovers.DockerUnavailable as error:
        return [], f"실행 전에는 Docker의 목록을 읽었는데 실행 뒤에는 읽지 못했다: 이 실행이 남긴 것을 알 수 없다 ({error})"
    record["leftovers"].update(after.marked)
    record["leftovers"]["unmarked"] = after.unmarked
    record["leftovers"]["omitted"].update(after.omitted)
    return [], ""


def _leftover_problems(label: str, record: dict) -> list[str]:
    found = record["leftovers"]
    problems = []
    if found["processes"]:
        problems.append(f"{label}: 실행 명령이 끝난 뒤에도 그 프로세스 묶음에 프로세스가 남아 있어 묶음을 끝냈다: "
                        f"{_names(found['processes'])}")
    if found["container_processes"]:
        count = len(found["container_processes"]) + found["omitted"].get("container_processes", 0)
        problems.append(f"{label}: 실행 중에 생겨 묶음을 떠난 채 컨테이너에 살아 있는 프로세스 {count}개 "
                        f"({_names(found['container_processes'])}). 끝내지 않았다. 누가 띄웠는지는 가릴 수 없다"
                        "(같은 컨테이너의 다른 `docker exec`도 여기 든다)")
    parts = [f"{word} {len(found[kind]) + found['omitted'].get(kind, 0)}개 ({_names(found[kind])})"
             for kind, word in (("containers", "컨테이너"), ("networks", "네트워크"), ("volumes", "볼륨"))
             if found[kind]]
    if parts:
        problems.append(f"{label}: 이 실행의 표식을 단 Docker 자원이 남았다: {', '.join(parts)}")
    return problems


def _carried_by_report(type_info: _Uncarried, methods_by_class: dict[str, set[str]]) -> bool:
    """One reported class holds every required method name and is not a selected class unrelated to the type."""
    if not type_info.method_names:
        return False
    return any(type_info.method_names <= reported for class_name, reported in methods_by_class.items()
               if class_name not in type_info.selected_classes or class_name in type_info.inheritors)


def _unmet(label: str, kind: str, record: dict, outcome, timeout_s: float) -> list[str]:
    if kind == "fault":
        if record["tests"] - record["skipped"] and not record["failed"]:
            return [f"{label}에서 실패한 평가 대상 테스트가 없다: 검증력이 없다"]
        return []
    unmet = []
    if outcome.exit_code != 0 and not outcome.output_limit_hit:
        unmet.append(f"{label}: {_ending(outcome, timeout_s)}")
    if record["failed"]:
        unmet.append(f"{label}: 실패한 평가 대상 테스트 {len(record['failed'])}개: {_names(record['failed'])}")
    if record["failed_outside"]:
        unmet.append(f"{label}: 실패한 평가 대상 밖의 테스트 {len(record['failed_outside'])}개: "
                     f"{_names(record['failed_outside'])}")
    missing_concrete = sorted(set(record["missing_classes"]) - set(record["not_carried"]))
    if missing_concrete and record["tests"]:
        unmet.append(f"{label}: 결과 보고서에 없는 평가 대상 클래스: {_names(missing_concrete)}")
    if record["not_carried"] and record["tests"]:
        unmet.append(f"{label}: 실행된 어느 클래스도 이 추상 클래스나 인터페이스의 테스트를 싣지 않았다: "
                     f"{_names(record['not_carried'])}")
    if record["missing_tests"] and record["tests"]:
        unmet.append(f"{label}: 결과 보고서에 없는 평가 대상 테스트 메서드: {_names(record['missing_tests'])}")
    return unmet


def _ending(outcome, timeout_s: float) -> str:
    if outcome.timed_out:
        return f"시간 상한 {timeout_s:g}초를 넘어 묶음을 끝냈다"
    if outcome.exit_code is None:
        return "묶음을 끝냈다"
    return f"실행 명령의 종료 코드 {outcome.exit_code}"


def _flaky(runs: list[_Run]) -> list[str]:
    """Tests that failed in some repeats but not in all of them."""
    failed_counts: dict[str, int] = {}
    for run in runs:
        for name in run.failed:
            failed_counts[name] = failed_counts.get(name, 0) + 1
    return sorted(name for name, count in failed_counts.items() if count < len(runs))


def _set_mismatch(runs: list[_Run]) -> list[str]:
    """Target tests executed in some repeats but not in others, among repeats that could be evaluated."""
    sets = [run.executed for run in runs if not run.not_evaluated]
    if len(sets) < 2:
        return []
    return sorted(set.union(*sets) - set.intersection(*sets))


def _coverage_target(runs: list[_Run]) -> CoverageTarget | None:
    last_good = next((run for run in reversed(runs) if not run.not_evaluated), None)
    if last_good is None or last_good.coverage_folder is None:
        return None
    return CoverageTarget(last_good.coverage_folder, frozenset(last_good.executed))


def _executed_events(selection: Selection, runs: list[_Run]) -> dict[str, int]:
    counts = dict.fromkeys(EVENT_TAGS, 0)
    last_good = next((run for run in reversed(runs) if not run.not_evaluated), None)
    if last_good is None:
        return counts
    for name, events in events_by_test(selection).items():
        if name in last_good.executed and name not in last_good.marked:
            for event in events:
                counts[event] += 1
    return counts


def owned_folder(root: Path, relative: Path) -> Path:
    """`root / relative`, made folder by folder; refuses a part that is a link or not a folder."""
    current = root
    for part in relative.parts:
        current = current / part
        shown = current.relative_to(root).as_posix()
        if current.is_symlink():
            raise UnsafeFolder(f"링크라서 그 아래에 쓰지 않는다: {shown}")
        if not current.exists():
            try:
                os.mkdir(current)
            except OSError as error:
                raise UnsafeFolder(f"폴더를 만들 수 없다: {shown}: {error.strerror}") from error
        elif not current.is_dir():
            raise UnsafeFolder(f"폴더가 아니라 그 아래에 쓰지 않는다: {shown}")
        if shown == TOOL_FOLDER:
            _ignore_everything_in(current, shown)
    return current


def _ignore_everything_in(folder: Path, shown: str) -> None:
    """Puts a `.gitignore` holding `*` into the tool's own folder, so that git leaves the folder out of a commit
    without a change to the target's own ignore rules. Made without following a link; one already there (also a
    link) is left as it is."""
    try:
        descriptor = os.open(folder / ".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except FileExistsError:
        return
    except OSError as error:
        raise UnsafeFolder(f"무시 파일을 만들 수 없다: {shown}/.gitignore: {error.strerror}") from error
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write("*\n")


def _coverage_folder(root: Path, coverage_root: Path) -> Path:
    """Inside the working folder the folder is made without following links; elsewhere it is the caller's."""
    absolute = Path(os.path.normpath(root / coverage_root))
    if absolute.is_relative_to(root):
        return owned_folder(root, absolute.relative_to(root))
    try:
        absolute.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise UnsafeFolder(f"커버리지 폴더를 만들 수 없다: {absolute}: {error.strerror}") from error
    return absolute


def _tail(descriptor: int) -> str:
    """The last TAIL_CHARACTERS characters of the log behind the descriptor, decoded with replacement.

    Reads at most TAIL_CHARACTERS * 4 bytes from the end, whatever the file has grown to: processes the
    shell left behind may still be appending to it.
    """
    size = os.fstat(descriptor).st_size
    window = min(size, TAIL_CHARACTERS * 4)
    os.lseek(descriptor, size - window, os.SEEK_SET)
    data = b""
    while len(data) < window:
        chunk = os.read(descriptor, window - len(data))
        if not chunk:
            break
        data += chunk
    return data.decode("utf-8", errors="replace")[-TAIL_CHARACTERS:]


def _names(names: list[str]) -> str:
    shown = ", ".join(names[:MAX_NAMED])
    return shown + (f" 외 {len(names) - MAX_NAMED}개" if len(names) > MAX_NAMED else "")
