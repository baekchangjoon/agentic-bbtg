"""The rule `coverage-per-test`: every executed target test case has a usable JaCoCo file in its run's coverage folder.

The coverage folder was written by the evaluated repository's test command, so it is data. Files are
found by listing the folder (links and other non-regular entries are never opened) and comparing
entry names, as strings, with the names the rule expects: `<class>#<method>.exec` and
`<class>#<method>[<digits>].exec`. No path is ever built from a class or method name.
"""
from __future__ import annotations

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
from evaluator.structure.common import file_finding

if TYPE_CHECKING:
    from evaluator.config import RuleConfig
    from evaluator.runs import RunsResult

RULE = "coverage-per-test"
MAX_ENTRIES = 100_000
"""Entries of a coverage folder that are looked at; more than this and the folder is not understood."""
MAX_EXEC_BYTES = 200 * 1024 * 1024
MAX_SHOWN = 5
EXEC_SUFFIX = ".exec"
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


def prepare(config: RuleConfig, class_arguments: list[Path], root: Path) -> tuple[Jacoco, list[Path]]:
    """Run before the command: the class folders and JaCoCo must be usable. Raises ToolError naming the cause."""
    if config.options(RULE).get("mode", "record") == "threshold" and not class_arguments:
        raise ToolError(f"{RULE}: 방식이 threshold이면 --classes <클래스 폴더>...가 꼭 있어야 한다")
    classes = []
    for argument in class_arguments:
        folder = (root / argument).resolve()
        if not folder.is_dir():
            raise ToolError(f"--classes: 있는 폴더가 아니다: {argument}")
        require_mountable(folder)
        classes.append(folder)
    return Jacoco.prepare(root), classes


def check(runs: RunsResult, selection: Selection, config: RuleConfig, classes: list[Path],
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
    listing = list_coverage_folder(folder, root, set(target.executed))
    cases = sorted(target.executed)
    reasons: dict[str, list[str]] = {key: [] for key in cases}
    problems = []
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
        for listed in files:
            if UNPASSABLE in listed.name:
                reasons[key].append(f"이름에 줄바꿈이 있어 JaCoCo에 넘길 수 없는 결과 파일: {_shown(listed.name)}")
            elif listed.size == 0:
                reasons[key].append(f"실행 기록이 없는 결과 파일(0바이트): {_shown(listed.name)}")
            else:
                to_inspect.append(listed.name)
    positions = {name: position for position, name in enumerate(to_inspect)}
    case_positions = {key: [positions[listed.name] for listed in listing.files.get(key, [])
                            if listed.name in positions] for key in cases}
    jobs: list[list[int]] = []
    job_of: dict[str, int] = {}
    if classes and to_inspect:
        jobs.append(list(range(len(to_inspect))))
        for key in cases:
            if case_positions[key]:
                job_of[key] = len(jobs)
                jobs.append(case_positions[key])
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
            elif entries[position] == 0:
                reasons[key].append(f"실행 기록이 없는 결과 파일: {_shown(listed.name)}")
    for key in cases:
        counts = lines[job_of[key]] if key in job_of else None
        block["cases"][key] = {"present": not reasons[key], "files": len(listing.files.get(key, [])),
                               "line_pct": counts.percent if counts else None}
    findings = [_case_finding(selection, key, "; ".join(reasons[key])) for key in cases if reasons[key]]
    if classes and lines and lines[0] is not None:
        block["line_pct"] = lines[0].percent
    if mode == "threshold" and selection.tests:
        measured = block["line_pct"]
        if measured is None:
            findings.append(file_finding(
                RULE, selection.tests[0],
                f"합칠 수 있는 결과 파일이 없어 줄 커버리지를 구하지 못했다 (기준값 {threshold:g}%)"))
        elif measured < threshold:
            findings.append(file_finding(
                RULE, selection.tests[0],
                f"합친 줄 커버리지 {measured:g}%가 기준값 {threshold:g}%에 못 미친다 "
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
