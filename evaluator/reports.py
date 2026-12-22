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
PRUNED_FOLDERS = frozenset({".git", "node_modules", ".bbtg-eval"})
MAX_REPORT_BYTES = 50 * 1024 * 1024
MAX_REPORTS = 5000
"""More candidate report files than this in the working folder: the search gives up (not evaluated)."""
HASH_CHUNK = 1024 * 1024
STATUS_CHILDREN = {"failure": "failed", "rerunFailure": "failed", "flakyFailure": "failed",
                   "error": "error", "rerunError": "error", "flakyError": "error", "skipped": "skipped"}
"""Surefire's rerun and flaky elements count as failures: a test that needed a rerun to pass is not stable."""


class ReportError(Exception):
    """The reports cannot be searched (too many of them, or the folder cannot be walked)."""


@dataclass(frozen=True)
class Case:
    class_name: str
    method: str
    """The report's test name without the first `(` or `[` and what follows."""
    status: str
    """passed | failed | error | skipped"""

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
    """The test cases of the reports in report order, and each report that could not be read with the reason."""
    root = root.resolve()
    cases: list[Case] = []
    unreadable: list[tuple[Path, str]] = []
    for path in paths:
        label = _label(root, path)
        try:
            document = parse(read_bounded(root, path.relative_to(root), MAX_REPORT_BYTES), label)
        except (UnsafePath, ToolError, ValueError) as error:
            unreadable.append((path, str(error)))
            continue
        cases += [_case(element) for element in document.iter() if local_name(element.tag) == "testcase"]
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


def _case(element) -> Case:
    name = element.get("name", "")
    for marker in ("(", "["):
        name = name.split(marker, 1)[0]
    found = {STATUS_CHILDREN.get(local_name(child.tag)) for child in element}
    status = next((status for status in ("failed", "error", "skipped") if status in found), "passed")
    return Case(element.get("classname", ""), name, status)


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

    A report that is not a contained regular file, or is too large to be read, is fingerprinted from
    its own entry (lstat) and size; read_cases refuses it later if this run produced it.
    """
    path = root / relative
    try:
        entry = os.lstat(path)
        resolved = contained(root, relative)
        status = resolved.stat()
        if status.st_size > MAX_REPORT_BYTES:
            return status.st_mtime_ns, status.st_ino, f"size:{status.st_size}"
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
