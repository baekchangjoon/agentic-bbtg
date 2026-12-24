"""JUnit XML reports: finding the ones a run wrote, and reading their test cases.

The reports are written by the evaluated repository's build, so they are data: a report is read only
when it is a regular file inside the working folder once links are followed, no larger than
MAX_REPORT_BYTES, and without a document type declaration. Names in it are never used as paths.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from evaluator.errors import ToolError
from evaluator.repo_files import UnsafePath, contained, read_bounded
from evaluator.safe_xml import local_name, parse

REPORT_NAME = "TEST-*.xml"
REPORT_PATTERNS = ("**/target/surefire-reports/TEST-*.xml", "**/target/failsafe-reports/TEST-*.xml",
                   "**/build/test-results/**/TEST-*.xml")
"""Where the reports are searched (see _candidates); named to the caller when a run left none."""
PRUNED_FOLDERS = frozenset({".git", "node_modules", ".bbtg-eval"})
MAX_REPORT_BYTES = 50 * 1024 * 1024
MAX_TOTAL_REPORT_BYTES = 200 * 1024 * 1024
"""All of one run's reports together; beyond this the remaining reports are not understood."""
MAX_TOTAL_CASES = 500_000
MAX_NAME_CHARS = 4096
"""A testcase's `classname` or `name` longer than this makes its report not understood: names are
copied into per-test keys, so long ones would multiply memory."""
MAX_REPORTS = 5000
"""More candidate report files than this in the working folder: the search gives up (not evaluated)."""
HASH_CHUNK = 1024 * 1024
STATUS_CHILDREN = {"failure": "failed", "rerunFailure": "failed", "flakyFailure": "failed",
                   "error": "error", "rerunError": "error", "flakyError": "error", "skipped": "skipped"}
"""Surefire's rerun and flaky elements count as failures: a test that needed a rerun to pass is not stable."""
ERROR_CHILDREN = frozenset({"error", "rerunError", "flakyError"})
FAILURE_CHILDREN = frozenset({"failure", "rerunFailure"})
ASSERTION_TYPES = ("AssertionError", "AssertionFailedError", "MultipleFailuresError", "ComparisonFailure")
"""A failure whose `type` has a simple name ending in one of these is an assertion failure. Gradle writes other
exceptions as `failure` too, so the element name alone does not tell."""
FLAKY_CHILDREN = frozenset({"flakyFailure", "flakyError"})
"""Surefire writes these on a test case that passed on a rerun; the others mean it did not pass in the end."""
FINAL_CHILDREN = frozenset({"failure", "error", "rerunFailure", "rerunError", "skipped"})
MARKED_EXPECTED = "expected"
"""A marked test whose every invocation ended in an assertion failure."""
MARKED_ERROR = "error"
"""A marked test with an invocation that ended in anything but an assertion failure: an ordinary failed test."""
MARKED_PASSING = "passing"
"""A marked test with an invocation that passed, also on a rerun."""
MARKED_NOT_RUN = "not_run"
"""A marked test with skipped invocations and none that passed or errored."""


class ReportError(Exception):
    """The reports cannot be searched (too many of them, or the folder cannot be walked)."""


@dataclass(frozen=True)
class Case:
    class_name: str
    method: str
    """The report's test name without the first `(` or `[` and what follows."""
    status: str
    """passed | failed | error | skipped"""
    errored: bool = False
    """The case ended at least once in something other than an assertion failure: an error element (also a rerun's
    or a flaky one), or a failure (or rerun failure) whose type is missing or not an assertion error."""
    passed_on_rerun: bool = False
    """Only flaky elements are in the case: it failed first and passed on a rerun."""
    report: str = ""
    """The report file the case was read from, relative to the working folder."""

    @property
    def name(self) -> str:
        return f"{self.class_name}#{self.method}"


def snapshot(cwd: Path) -> dict[Path, tuple]:
    """Each report file under `cwd` (relative path) mapped to its (mtime_ns, inode, content hash)."""
    root = cwd.resolve()
    return {relative: _fingerprint(root, relative) for relative in _candidates(root)}


def new_reports(cwd: Path, before: dict) -> list[Path]:
    """The report files (absolute, unresolved) that are new or differ in any way from `before`."""
    root = cwd.resolve()
    return [root / relative for relative in _candidates(root)
            if before.get(relative) != _fingerprint(root, relative)]


def read_cases(paths: list[Path], *, root: Path) -> tuple[list[Case], list[tuple[Path, str]]]:
    """The test cases of the reports in report order, and each report that could not be read with the reason.

    Once the reports read so far exceed MAX_TOTAL_REPORT_BYTES or MAX_TOTAL_CASES, that report and
    every later one count as not understood.
    """
    root = root.resolve()
    cases: list[Case] = []
    unreadable: list[tuple[Path, str]] = []
    total_bytes = 0
    over_budget: str | None = None
    for path in paths:
        label = _label(root, path)
        if over_budget is not None:
            unreadable.append((path, f"{label}: {over_budget}"))
            continue
        try:
            content = read_bounded(root, path.relative_to(root), MAX_REPORT_BYTES)
            total_bytes += len(content)
            if total_bytes > MAX_TOTAL_REPORT_BYTES:
                over_budget = f"이번 실행의 결과 보고서가 모두 합쳐 {MAX_TOTAL_REPORT_BYTES // (1024 * 1024)}MB를 넘어 더 읽지 않는다"
                unreadable.append((path, f"{label}: {over_budget}"))
                continue
            document = parse(content, label)
            found = [_case(element, label) for element in document.iter() if local_name(element.tag) == "testcase"]
        except (UnsafePath, ToolError, ValueError) as error:
            unreadable.append((path, str(error)))
            continue
        if len(cases) + len(found) > MAX_TOTAL_CASES:
            over_budget = f"이번 실행의 테스트 케이스가 모두 합쳐 {MAX_TOTAL_CASES}개를 넘어 더 읽지 않는다"
            unreadable.append((path, f"{label}: {over_budget}"))
            continue
        cases += found
    return cases, unreadable


def fold(cases: list[Case]) -> dict[str, str]:
    """One status per test name: failed or error if any invocation was, skipped only if all were."""
    statuses: dict[str, list[str]] = {}
    for case in cases:
        statuses.setdefault(case.name, []).append(case.status)
    folded = {}
    for name, seen in statuses.items():
        if "failed" in seen:
            folded[name] = "failed"
        elif "error" in seen:
            folded[name] = "error"
        elif all(status == "skipped" for status in seen):
            folded[name] = "skipped"
        else:
            folded[name] = "passed"
    return folded


def fold_marked(cases: list[Case], names: set[str]) -> dict[str, str]:
    """For each of `names` in the cases, how the marked test ended over all its invocations: MARKED_ERROR if any
    ended in an error or a failure that is not an assertion failure (ASSERTION_TYPES), else MARKED_PASSING if any
    passed (a rerun counts), else MARKED_EXPECTED if every one ended in an assertion failure, else MARKED_NOT_RUN."""
    seen: dict[str, list[Case]] = {}
    for case in cases:
        if case.name in names:
            seen.setdefault(case.name, []).append(case)
    folded = {}
    for name, invocations in seen.items():
        if any(case.errored for case in invocations):
            folded[name] = MARKED_ERROR
        elif any(case.status == "passed" or case.passed_on_rerun for case in invocations):
            folded[name] = MARKED_PASSING
        elif all(case.status == "failed" for case in invocations):
            folded[name] = MARKED_EXPECTED
        else:
            folded[name] = MARKED_NOT_RUN
    return folded


def _case(element, label: str) -> Case:
    name = element.get("name", "")
    class_name = element.get("classname", "")
    if len(name) > MAX_NAME_CHARS or len(class_name) > MAX_NAME_CHARS:
        raise ToolError(f"{label}: 테스트 케이스의 이름이 {MAX_NAME_CHARS}자보다 길어 읽지 않는다")
    for marker in ("(", "["):
        name = name.split(marker, 1)[0]
    children = {local_name(child.tag) for child in element}
    found = {STATUS_CHILDREN.get(child) for child in children}
    status = next((status for status in ("failed", "error", "skipped") if status in found), "passed")
    other_failure = any(local_name(child.tag) in FAILURE_CHILDREN and not _is_assertion(child.get("type"))
                        for child in element)
    return Case(class_name, name, status, errored=bool(children & ERROR_CHILDREN) or other_failure,
                passed_on_rerun=bool(children & FLAKY_CHILDREN) and not children & FINAL_CHILDREN, report=label)


def _is_assertion(exception_type: str | None) -> bool:
    simple = (exception_type or "").strip().rsplit(".", 1)[-1]
    return simple.endswith(ASSERTION_TYPES)


def _candidates(root: Path) -> list[Path]:
    """Report files by the patterns `**/target/surefire-reports/TEST-*.xml`,
    `**/target/failsafe-reports/TEST-*.xml` and `**/build/test-results/**/TEST-*.xml`, without
    entering linked folders, `.git`, `node_modules` or the evaluator's own `.bbtg-eval`."""
    found = []

    def give_up(error: OSError) -> None:
        raise ReportError(f"결과 보고서를 찾다가 폴더를 읽지 못했다: {error}")

    for folder, subfolders, names in os.walk(root, onerror=give_up, followlinks=False):
        subfolders[:] = sorted(name for name in subfolders if name not in PRUNED_FOLDERS)
        parts = Path(folder).relative_to(root).parts
        if not _is_report_folder(parts):
            continue
        for name in sorted(names):
            if fnmatchcase(name, REPORT_NAME):
                found.append(Path(*parts, name))
                if len(found) > MAX_REPORTS:
                    raise ReportError(f"결과 보고서 후보가 {MAX_REPORTS}개보다 많아 찾기를 그만둔다")
    return found


def _is_report_folder(parts: tuple[str, ...]) -> bool:
    if len(parts) >= 2 and parts[-2] == "target" and parts[-1] in ("surefire-reports", "failsafe-reports"):
        return True
    return any(parts[index:index + 2] == ("build", "test-results") for index in range(len(parts) - 1))


def _fingerprint(root: Path, relative: Path) -> tuple:
    """(mtime_ns, inode, content hash) of the file, never reading anything outside the working folder.

    A report that is not a contained regular file, or is larger than MAX_REPORT_BYTES, is never read:
    it is fingerprinted from its own entry (lstat) and marked; read_cases refuses it later if this run
    produced it.
    """
    path = root / relative
    try:
        entry = os.lstat(path)
        resolved = contained(root, relative)
        status = resolved.stat()
        if status.st_size > MAX_REPORT_BYTES:
            return entry.st_mtime_ns, entry.st_ino, f"size:{entry.st_size}:{status.st_size}"
        digest = hashlib.sha256()
        with resolved.open("rb") as handle:
            while chunk := handle.read(HASH_CHUNK):
                digest.update(chunk)
        return status.st_mtime_ns, status.st_ino, digest.hexdigest()
    except UnsafePath:
        return entry.st_mtime_ns, entry.st_ino, f"unsafe:{entry.st_size}"
    except OSError as error:
        return "unreadable", str(relative), error.strerror


def _label(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)
