"""The rule `coverage-per-test`: every executed target test case has a usable JaCoCo file in its run's coverage folder.

The coverage folder was written by the evaluated repository's test command, so it is data. Files are
found by listing the folder (links and other non-regular entries are never opened) and comparing
entry names, as strings, with the names the rule expects: `<class>#<method>.exec` and
`<class>#<method>[<digits>].exec`. No path is ever built from a class or method name.

A result file without execution data is read together with its pjacoco sidecar, the file of the same
name ending in `.json`: the sidecar tells "measured, and no instrumented code ran" (`classCount` 0,
no `droppedProbes`, a `keySource` that shows a request or message of the test reached the target) from
"coverage was lost" (`droppedProbes` 1 or more). The first passes only for a
test driven through the API (`@Tag("rest-api")` and no other kind tag): there a request that code outside the
instrumented packages answers (a 400 of request conversion, a 404, a 405) is an ordinary case. For a
test driven by time, a process or a message no instrumented code having run means the event did not reach the target,
so it stays a finding. Without a sidecar that says the first, such a file stays a finding too.
"""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.errors import ToolError
from evaluator.findings import Finding
from evaluator.jacoco import Jacoco, LineCounts, require_mountable
from evaluator.selection import Selection
from evaluator.structure.common import file_finding, read_type_file, superclass_names
from evaluator.java_source import JavaFile, TypeDecl
from evaluator.structure.event_declared import KIND_TAGS, REST_TAG

if TYPE_CHECKING:
    from evaluator.config import RuleConfig
    from evaluator.runs import RunsResult

RULE = "coverage-per-test"
MAX_ENTRIES = 100_000
"""Entries of a coverage folder that are looked at; more than this and the folder is not understood."""
MAX_EXEC_BYTES = 200 * 1024 * 1024
MAX_FILES_PER_TEST = 1000
"""More coverage files than this for one test: none of them is inspected (a finding for that test)."""
MAX_FILES_INSPECTED = 5000
"""Files given to JaCoCo in one evaluation; more than this and the evaluation is not evaluated."""
MAX_CASE_REPORTS = 500
"""Per-test line coverage is computed for this many tests; for the others the number is null (see `note`)."""
MAX_LINK_HOPS = 40
MAX_SHOWN = 5
EXEC_SUFFIX = ".exec"
SIDECAR_SUFFIX = ".json"
MAX_SIDECAR_BYTES = 64 * 1024
MAX_SUPERCLASS_HOPS = 16
MAX_COUNT = 2 ** 63 - 1
"""A count in a sidecar is a Java long."""
INVOCATION_FILE = re.compile(r"(?s)(.+)\[[0-9]+\]\.exec")
UNPASSABLE = "\n"
"""A file name with this is not given to JaCoCo."""


@dataclass(frozen=True)
class ListedFile:
    name: str
    size: int


@dataclass
class Listing:
    files: dict[str, list[ListedFile]] = field(default_factory=dict)
    """For each wanted `<class>#<method>`: its regular files (`<key>.exec` and `<key>[<n>].exec`)."""
    unsafe: dict[str, list[str]] = field(default_factory=dict)
    """For each wanted key: names of entries that match but are links or not regular files."""


def prepare(config: RuleConfig, class_arguments: list[Path], root: Path) -> Jacoco:
    """Run before the command: threshold mode needs `--classes`, and JaCoCo must be callable.

    The class folders themselves are checked after the command (it usually builds them).
    Raises ToolError naming the cause.
    """
    if config.options(RULE).get("mode", "record") == "threshold" and not class_arguments:
        raise ToolError(f"{RULE}: 방식이 threshold이면 --classes <클래스 폴더>...가 꼭 있어야 한다")
    return Jacoco.prepare(root)


def check(runs: RunsResult, selection: Selection, config: RuleConfig, class_arguments: list[Path],
          jacoco: Jacoco) -> tuple[list[Finding], dict, list[str]]:
    """The findings, the JSON `coverage` block and the problems (what makes the verdict "not evaluated").

    Raises ToolError when JaCoCo cannot be used or its output cannot be understood.
    """
    options = config.options(RULE)
    mode = options.get("mode", "record")
    threshold = options.get("threshold") if mode == "threshold" else None
    block = {"mode": mode, "threshold": threshold, "line_pct": None, "cases": {}}
    target = runs.coverage_target
    if target is None:
        return [], block, []
    root = jacoco.root
    folder = _verified_folder(root, target.folder)
    classes, class_problems = _verified_classes(root, class_arguments)
    problems = list(class_problems)
    listing = list_coverage_folder(folder, root, set(target.executed))
    cases = sorted(target.executed)
    reasons: dict[str, list[str]] = {key: [] for key in cases}
    rest_cases = _rest_cases(selection, root)
    measured_empty: set[str] = set()
    """Cases with a result file that pjacoco's sidecar says was measured while no instrumented code ran. The
    output marks a case `measured_empty` when it passed and none of its files holds execution data."""
    with_data: set[str] = set()
    dropped_probes: dict[str, int] = {}
    """For each case: the dropped probes its sidecars report, which explain a low line coverage."""
    to_inspect: list[str] = []
    for key in cases:
        files = sorted(listing.files.get(key, []), key=lambda listed: listed.name)
        if listing.unsafe.get(key):
            names = _shown_list(listing.unsafe[key])
            problems.append(f"{key}: 링크이거나 일반 파일이 아닌 항목은 열지 않는다: {names}")
            reasons[key].append(f"링크이거나 일반 파일이 아닌 항목은 결과 파일로 보지 않는다: {names}")
        if not files:
            reasons[key].append(f"결과 파일이 없다 (`{_shown(key)}.exec`나 `{_shown(key)}[<호출 번호>].exec`가 "
                                f"{_display(folder, root)}에 있어야 한다)")
        if len(files) > MAX_FILES_PER_TEST:
            reasons[key].append(f"결과 파일이 {len(files)}개로 너무 많아 읽지 않았다(한 테스트에 {MAX_FILES_PER_TEST}개까지)")
            continue
        for listed in files:
            if UNPASSABLE in listed.name:
                reasons[key].append(f"이름에 줄바꿈이 있어 JaCoCo에 넘길 수 없는 결과 파일: {_shown(listed.name)}")
            elif listed.size == 0:
                reasons[key].append(f"실행 기록이 없는 결과 파일(0바이트): {_shown(listed.name)}")
            else:
                to_inspect.append(listed.name)
    if len(to_inspect) > MAX_FILES_INSPECTED:
        raise ToolError(f"JaCoCo에 넘길 결과 파일이 {len(to_inspect)}개로 {MAX_FILES_INSPECTED}개를 넘는다")
    positions = {name: position for position, name in enumerate(to_inspect)}
    case_positions = {key: [positions[listed.name] for listed in listing.files.get(key, [])
                            if listed.name in positions] for key in cases}
    jobs: list[list[int]] = []
    job_of: dict[str, int] = {}
    if classes and to_inspect:
        jobs.append(list(range(len(to_inspect))))
        for key in cases:
            if case_positions[key] and len(job_of) < MAX_CASE_REPORTS:
                job_of[key] = len(jobs)
                jobs.append(case_positions[key])
        if len(job_of) < sum(1 for key in cases if case_positions[key]):
            block["note"] = (f"테스트별 줄 커버리지는 앞의 {MAX_CASE_REPORTS}개만 계산했다. "
                             "나머지의 수치는 null이고 합친 수치는 모두를 합쳐 구했다")
    entries: list[int | None] = []
    lines: list[LineCounts | None] = []
    if to_inspect:
        inspection = jacoco.inspect(folder, to_inspect, jobs, classes)
        entries, lines = inspection.class_entries, inspection.lines
        if all(entry is None for entry in entries):
            raise ToolError(f"JaCoCo가 결과 파일을 하나도 읽지 못했다 ({_display(folder, root)}의 {len(entries)}개)")
    for key in cases:
        for listed in listing.files.get(key, []):
            position = positions.get(listed.name)
            if position is None:
                continue
            if entries[position] is None:
                reasons[key].append(f"JaCoCo가 읽지 못한 결과 파일: {_shown(listed.name)}")
            else:
                sidecar = _sidecar(folder, listed.name)
                dropped = sidecar["droppedProbes"] if sidecar else 0
                if dropped:
                    dropped_probes[key] = dropped_probes.get(key, 0) + dropped
                if entries[position] != 0:
                    with_data.add(key)
                    continue
                name = _shown(listed.name)
                if sidecar is None or sidecar["classCount"] != 0 or sidecar["recordedProbes"] != 0:
                    reasons[key].append(f"실행 기록이 없는 결과 파일: {name}")
                elif dropped:
                    reasons[key].append(
                        f"커버리지를 잃은 결과 파일: {name} (사이드카의 droppedProbes {dropped}: "
                        "대상의 코드가 이 테스트에 연결되지 않은 스레드에서 돌았다. 이 테스트와 무관한 배경 "
                        "스레드의 실행일 수도 있다)")
                elif not sidecar["linked"]:
                    reasons[key].append(
                        f"실행 기록이 없는 결과 파일: {name} (사이드카의 keySource에 이 테스트에 연결된 요청이나 "
                        "메시지가 없다. 테스트의 식별자가 대상에 전해지지 않았다)")
                elif key not in rest_cases:
                    reasons[key].append(
                        f"실행 기록이 없는 결과 파일: {name} (측정은 됐지만 대상의 계측된 코드가 "
                        f'하나도 돌지 않았다. 이것은 @Tag("{REST_TAG}")만 닿는 테스트에서만 통과다. 그 테스트를 '
                        "선언한 클래스와 상위 클래스가 평가 대상 파일에 있어야 알아본다)")
                else:
                    measured_empty.add(key)
    for key in cases:
        counts = lines[job_of[key]] if key in job_of else None
        block["cases"][key] = {"present": not reasons[key], "files": len(listing.files.get(key, [])),
                               "line_pct": counts.percent if counts else None}
        if key in measured_empty and not reasons[key] and key not in with_data:
            block["cases"][key]["measured_empty"] = True
        if key in dropped_probes:
            block["cases"][key]["dropped_probes"] = dropped_probes[key]
    findings = [_case_finding(selection, key, "; ".join(reasons[key])) for key in cases if reasons[key]]
    merged = lines[0] if classes and lines else None
    if merged is not None:
        rounds_up_to_threshold = (threshold is not None and not merged.at_least(threshold)
                                  and merged.percent >= threshold)
        block["line_pct"] = merged.floor_percent if rounds_up_to_threshold else merged.percent
    if mode == "threshold" and selection.tests and not (class_arguments and not classes):
        if merged is None:
            findings.append(file_finding(
                RULE, selection.tests[0],
                f"합칠 수 있는 결과 파일이 없어 줄 커버리지를 구하지 못했다 (기준값 {threshold:g}%)"))
        elif not merged.at_least(threshold):
            findings.append(file_finding(
                RULE, selection.tests[0],
                f"합친 줄 커버리지 {block['line_pct']:g}%가 기준값 {threshold:g}%에 못 미친다 "
                f"(마지막 정상 반복의 평가 대상 테스트 케이스 {len(cases)}개의 결과를 합쳤다)"))
    return findings, block, problems


def list_coverage_folder(folder: Path, root: Path, wanted: set[str]) -> Listing:
    """The entries of `folder` that match a wanted `<class>#<method>`, without following links.

    Raises ToolError when the folder has more than MAX_ENTRIES entries or a matching file is larger than
    MAX_EXEC_BYTES: such a folder is not understood.
    """
    listing = Listing()
    try:
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise ToolError(f"커버리지 폴더를 열 수 없다: {_display(folder, root)}: {error.strerror}") from error
    try:
        with os.scandir(descriptor) as entries:
            for count, entry in enumerate(entries, start=1):
                if count > MAX_ENTRIES:
                    raise ToolError(f"커버리지 폴더의 항목이 {MAX_ENTRIES}개를 넘어 읽지 않는다: {_display(folder, root)}")
                key = _key_of(entry.name)
                if key not in wanted:
                    continue
                status = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(status.st_mode):
                    listing.unsafe.setdefault(key, []).append(entry.name)
                elif status.st_size > MAX_EXEC_BYTES:
                    raise ToolError(f"결과 파일이 {MAX_EXEC_BYTES // (1024 * 1024)}MB보다 크다: {_shown(entry.name)}")
                else:
                    listing.files.setdefault(key, []).append(ListedFile(entry.name, status.st_size))
    except OSError as error:
        raise ToolError(f"커버리지 폴더를 읽을 수 없다: {_display(folder, root)}: {error.strerror}") from error
    finally:
        os.close(descriptor)
    return listing


def _rest_cases(selection: Selection, root: Path) -> set[str]:
    """`<class>#<method>` of the test cases that reach `rest-api` and no other kind tag.

    A test method a class inherits is a case of that class, and JUnit inherits `@Tag`: a case carries the
    tags of its method, of its class, of the classes around a `@Nested` class and of every superclass of
    those. A superclass is resolved as Java does (qualified name, single-type import, same package,
    wildcard imports) among the selected files and then in the working folder. No case of a class gets
    the pass when part of this cannot be told: a superclass that is not found, a name two selected types
    share, a file that was not read completely, a chain that is too long. A key stands for every
    declaration it can name (overloads): all of them must be REST tests.
    """
    files = [*selection.tests, *selection.helpers]
    selected: dict[str, list[tuple[JavaFile, TypeDecl]]] = {}
    for java in files:
        for declaration in java.types:
            selected.setdefault(declaration.binary_name, []).append((java, declaration))
    read: dict[tuple[str, str], JavaFile | None] = {}
    """Files read from the working folder, by (the file that names the type, the qualified name)."""

    def parent_of(java: JavaFile, declaration: TypeDecl) -> tuple[JavaFile, TypeDecl] | None:
        for qualified in superclass_names(java, declaration.superclass):
            among = selected.get(qualified)
            if among:
                return among[0] if len(among) == 1 else None
            key = (java.path, qualified)
            if key not in read:
                read[key] = read_type_file(java, qualified, root)
            found = read[key]
            if found is not None:
                return next(((found, inner) for inner in found.types if inner.binary_name == qualified), None)
        return None

    memo: dict[tuple[str, str], tuple[set[str], list, bool]] = {}

    def reach(java: JavaFile, declaration: TypeDecl, depth: int) -> tuple[set[str], list, bool]:
        """The kind tags a type carries, the test methods it has (its own and inherited), and whether all
        of that could be told."""
        key = (java.path, declaration.binary_name)
        if key in memo:
            return memo[key]
        if depth > MAX_SUPERCLASS_HOPS:
            return set(), [], False
        memo[key] = (set(), [], False)  # a cycle reads as unknown
        tags = set(declaration.tags).intersection(KIND_TAGS)
        methods = [method for method in declaration.methods if method.is_test]
        known = java.unread_reason is None
        if declaration.nested and "$" in declaration.binary_name:
            outer_name = declaration.binary_name.rsplit("$", 1)[0]
            outer = next((found for found in java.types if found.binary_name == outer_name), None)
            if outer is None:
                known = False
            else:
                outer_tags, _methods, outer_known = reach(java, outer, depth + 1)
                tags |= outer_tags
                known = known and outer_known
        if declaration.superclass:
            parent = parent_of(java, declaration)
            if parent is None:
                known = False
            else:
                parent_tags, parent_methods, parent_known = reach(*parent, depth + 1)
                tags |= parent_tags
                methods = methods + parent_methods
                known = known and parent_known
        memo[key] = (tags, methods, known)
        return memo[key]

    cases: dict[str, list[set[str]]] = {}
    for java in files:
        for declaration in java.types:
            tags, methods, known = reach(java, declaration, 0)
            for method in methods:
                kinds = tags | set(method.tags).intersection(KIND_TAGS) if known else set()
                cases.setdefault(f"{declaration.binary_name}#{method.name}", []).append(kinds)
    return {key for key, found in cases.items() if all(kinds == {REST_TAG} for kinds in found)}


def _sidecar(folder: Path, exec_name: str) -> dict | None:
    """pjacoco's sidecar of a result file: `classCount`, `recordedProbes`, `droppedProbes` (0 when the
    sidecar leaves it out, as pjacoco does when nothing was dropped) and `linked` (the `keySource` names a
    way other than the control endpoint, so a request or message carried the test's identifier into the
    target). None when there is no sidecar or it does not hold these as pjacoco writes them.

    The sidecar is written by the evaluated repository's test command: it is opened without following a
    link, only when it is a small regular file, and only these fields are read.
    """
    name = exec_name[:-len(EXEC_SUFFIX)] + SIDECAR_SUFFIX
    try:
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except (OSError, ValueError):
        return None
    finally:
        os.close(directory)
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode) or status.st_size > MAX_SIDECAR_BYTES:
            return None
        raw = os.read(descriptor, MAX_SIDECAR_BYTES + 1)
        if len(raw) > MAX_SIDECAR_BYTES:
            return None
        sidecar = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(descriptor)
    if not isinstance(sidecar, dict) or "classCount" not in sidecar or "recordedProbes" not in sidecar:
        return None
    numbers = {field: sidecar.get(field, 0) for field in ("classCount", "recordedProbes", "droppedProbes")}
    if any(type(value) is not int or not 0 <= value <= MAX_COUNT for value in numbers.values()):
        return None
    sources = sidecar.get("keySource")
    linked = isinstance(sources, str) and any(source.strip() not in ("", "control") for source in sources.split(","))
    return {**numbers, "linked": linked}


def _key_of(name: str) -> str | None:
    """`<class>#<method>` of a file name `<key>.exec` or `<key>[<digits>].exec`; None for any other name."""
    indexed = INVOCATION_FILE.fullmatch(name)
    if indexed:
        return indexed.group(1)
    if name.endswith(EXEC_SUFFIX) and len(name) > len(EXEC_SUFFIX):
        return name[:-len(EXEC_SUFFIX)]
    return None


def _verified_folder(root: Path, folder: Path) -> Path:
    """`folder` when it is still a real folder (no link on the way inside the working folder, none at the end).

    The test command ran after the evaluator made the folder and could have replaced any part of it.
    """
    absolute = Path(os.path.normpath(folder))
    if absolute.is_relative_to(root):
        parts = absolute.relative_to(root).parts
        chain = [root.joinpath(*parts[:length]) for length in range(1, len(parts) + 1)]
    else:
        chain = [absolute]
    for current in chain:
        try:
            status = os.lstat(current)
        except OSError as error:
            raise ToolError(f"커버리지 폴더를 읽을 수 없다: {_display(absolute, root)}: {error.strerror}") from error
        if not stat.S_ISDIR(status.st_mode):
            raise ToolError(f"커버리지 폴더가 링크이거나 폴더가 아니다(실행 명령이 바꾸었을 수 있다): "
                            f"{_display(current, root)}")
    return absolute


def _verified_classes(root: Path, arguments: list[Path]) -> tuple[list[Path], list[str]]:
    """The class folders to give JaCoCo, checked now that the command has run, or no folder and the reasons.

    One unusable folder drops all numbers (a mix would be a wrong denominator).
    """
    folders: list[Path] = []
    problems: list[str] = []
    for argument in arguments:
        try:
            folder = _real_folder(root, Path(os.path.normpath(root / argument)))
            require_mountable(folder)
        except ToolError as error:
            problems.append(f"--classes {argument}: {error}")
        else:
            folders.append(folder)
    return ([], problems) if problems else (folders, [])


def _real_folder(root: Path, absolute: Path) -> Path:
    """The real folder `absolute` names, walked one component at a time with `lstat`; `root` is resolved.

    A link is read one level (`os.readlink`) and its target spliced in front of what is left of the path,
    so every component it leads through is looked at too. A link is followed only while the walk is still
    outside the working folder and never as the very last component (nor after MAX_LINK_HOPS). Once the
    walk is inside the working folder a link anywhere is refused: the command may have planted it. The
    command may also have created, replaced or removed what the caller named.
    """
    real_root = Path(os.path.realpath(root))
    root_identity = _identity(real_root)
    current = Path(absolute.anchor)
    pending = list(absolute.parts[1:])
    inside = False
    hops = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            current = current.parent
            inside = inside or _is_inside(current, real_root, root_identity)
            continue
        candidate = current / part
        try:
            status = os.lstat(candidate)
        except OSError as error:
            raise ToolError(f"클래스 폴더를 읽을 수 없다(실행 명령이 만들지 않았나?): {error.strerror}") from error
        if stat.S_ISLNK(status.st_mode):
            if inside or not pending:
                raise ToolError(f"링크라서 쓰지 않는다: {_display(candidate, root)}")
            hops += 1
            if hops > MAX_LINK_HOPS:
                raise ToolError(f"링크를 {MAX_LINK_HOPS}번 넘게 따라가야 해서 쓰지 않는다: {_display(candidate, root)}")
            try:
                target = Path(os.readlink(candidate))
            except OSError as error:
                raise ToolError(f"링크를 읽을 수 없다: {_display(candidate, root)}: {error.strerror}") from error
            if target.is_absolute():
                current = Path(target.anchor)
                inside = False
                pending = list(target.parts[1:]) + pending
            else:
                pending = list(target.parts) + pending
            continue
        if not stat.S_ISDIR(status.st_mode):
            raise ToolError(f"폴더가 아니다: {_display(candidate, root)}")
        current = candidate
        inside = inside or _is_inside(current, real_root, root_identity)
    return current


def _identity(folder: Path) -> tuple[int, int] | None:
    try:
        status = os.lstat(folder)
    except OSError:
        return None
    return status.st_dev, status.st_ino


def _is_inside(folder: Path, real_root: Path, root_identity: tuple[int, int] | None) -> bool:
    """The walk has reached the working folder: by its real path, or (another spelling of the same folder,
    such as a different letter case or macOS's /System/Volumes/Data form) by device and inode."""
    return folder.is_relative_to(real_root) or (root_identity is not None and _identity(folder) == root_identity)


def _case_finding(selection: Selection, key: str, reason: str) -> Finding:
    """On the test method in the source; on the file's first class when the method is not declared there
    (an inherited test); on the first test file when no selected file declares the class."""
    message = f"테스트 케이스 {_shown(key)}의 커버리지가 없다: {reason}"
    class_name, _separator, method_name = key.partition("#")
    for java in selection.tests:
        for declaration in java.types:
            if declaration.binary_name != class_name:
                continue
            for method in declaration.methods:
                if method.is_test and method.name == method_name:
                    return Finding(RULE, "block", java.path, method.line, message,
                                   anchor=(method.first_line, method.line))
            return file_finding(RULE, java, message)
    return file_finding(RULE, selection.tests[0], message)


def _display(path: Path, root: Path) -> str:
    return _shown(path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path))


def _shown(text: str) -> str:
    """Control characters of a repository-controlled name written as escapes, so output stays one line."""
    return "".join(character if character.isprintable() else character.encode("unicode_escape").decode("ascii")
                   for character in text)


def _shown_list(names: list[str]) -> str:
    shown = ", ".join(_shown(name) for name in names[:MAX_SHOWN])
    return shown + (f" 외 {len(names) - MAX_SHOWN}개" if len(names) > MAX_SHOWN else "")
