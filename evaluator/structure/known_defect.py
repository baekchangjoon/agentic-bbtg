"""`known-defect-reason` and the marked tests: tests failing because of a defect of the target.

A mark is JUnit's `@Tag("known-defect")` together with a line comment `// bbtg-eval:known-defect <reason>`
on the same declaration: on the line above it, or (when annotations precede it) above them or between
them. Only the files handed to the tool are read. A tag without a reason, or a mark on an abstract class,
an interface or a method declared in one, is a finding and never a mark.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.findings import Finding
from evaluator.java_source import JavaFile, Method, TypeDecl
from evaluator.selection import Selection

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

RULE = "known-defect-reason"
TAG = "known-defect"
REASON_COMMENT = re.compile(r"//\s*bbtg-eval:known-defect(?=\s|$)(.*)$")
"""The rest of the line after the marker is the reason; it must not be empty once stripped."""
CONCRETE_KINDS = ("class_declaration", "record_declaration", "enum_declaration")
NOT_CONCRETE = "표시는 구체 클래스와 그 메서드에만 단다"
NO_REASON = ("에 @Tag(\"known-defect\")가 있는데 그 선언 바로 위(애너테이션이 있으면 애너테이션들의 위나 사이)에 "
             "이유 주석 `// bbtg-eval:known-defect <이유>`가 없거나 이유가 비었다. 이유가 없는 표시는 표시가 아니다")


def check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    findings = []
    for java in [*selection.tests, *selection.helpers]:
        for declaration in java.types:
            concrete = _is_concrete(declaration)
            if TAG in declaration.tags:
                findings.append(_finding(java, declaration, f"클래스 {declaration.name}", concrete))
            for method in declaration.methods:
                if TAG in method.tags:
                    findings.append(_finding(java, method, f"메서드 {method.name}", concrete))
    return [finding for finding in findings if finding is not None]


def _finding(java: JavaFile, declaration: TypeDecl | Method, label: str, concrete: bool) -> Finding | None:
    anchor = (declaration.first_line, declaration.line)
    if not concrete:
        return Finding(RULE, "block", java.path, declaration.line,
                       f"{label}: 추상 클래스나 인터페이스(와 그 메서드)에 단 표시다. {NOT_CONCRETE}", anchor=anchor)
    if _reason(java, declaration) is None:
        return Finding(RULE, "block", java.path, declaration.line, f"{label}{NO_REASON}", anchor=anchor)
    return None


def _is_concrete(declaration: TypeDecl) -> bool:
    return declaration.kind in CONCRETE_KINDS and not declaration.is_abstract


def _reason(java: JavaFile, declaration: TypeDecl | Method) -> str | None:
    """The reason of the declaration's reason comment, or None when there is none or it is empty."""
    for number in range(declaration.first_line - 1, declaration.line + 1):
        match = REASON_COMMENT.match(java.line_comments.get(number, ""))
        if match and match.group(1).strip():
            return match.group(1).strip()
    return None


def _mark(java: JavaFile, declaration: TypeDecl | Method, concrete: bool) -> str | None:
    """The reason when the declaration carries a mark (the tag and a reason, on a concrete class or its method)."""
    if not concrete or TAG not in declaration.tags:
        return None
    return _reason(java, declaration)


@dataclass(frozen=True)
class _Type:
    java: JavaFile
    declaration: TypeDecl


class Marks:
    """Which report test names `<binary class name>#<method>` are marked tests, and their reasons.

    The names come from report files the evaluated repository wrote: answers are kept per name and each class's
    ancestors are walked once, and without any tag in the evaluated files nothing is walked at all.
    """

    def __init__(self, selection: Selection) -> None:
        chosen = [*selection.tests, *selection.helpers]
        self._by_binary_name = {declaration.binary_name: _Type(java, declaration)
                                for java in chosen for declaration in java.types}
        self._by_simple_name: dict[str, list[_Type]] = {}
        for found in self._by_binary_name.values():
            self._by_simple_name.setdefault(found.declaration.name, []).append(found)
        self._any_tag = any(TAG in found.declaration.tags or any(TAG in method.tags for method in found.declaration.methods)
                            for found in self._by_binary_name.values())
        self._reasons: dict[str, str | None] = {}
        self._lineages: dict[str, list[_Type]] = {}

    def reason(self, test_name: str) -> str | None:
        """The first reason of: the method's own declaration; the concrete class that declares it or under whose
        name it is reported; the classes around that class (`@Nested`), nearest first. None: not a marked test."""
        if not self._any_tag:
            return None
        if test_name not in self._reasons:
            self._reasons[test_name] = self._find(test_name)
        return self._reasons[test_name]

    def _find(self, test_name: str) -> str | None:
        class_name, _, method_name = test_name.partition("#")
        reported = self._by_binary_name.get(class_name)
        if reported is None:
            return None
        declaring = next((found for found in self._lineage(reported)
                          if any(method.name == method_name for method in found.declaration.methods)), None)
        candidates: list[tuple[_Type, TypeDecl | Method]] = []
        if declaring is not None:   # overloads share the report name: any of them may carry the mark
            candidates += [(declaring, method) for method in declaring.declaration.methods if method.name == method_name]
            candidates.append((declaring, declaring.declaration))
        candidates.append((reported, reported.declaration))
        candidates += [(outer, outer.declaration) for outer in self._enclosing(reported)]
        for found, marked in candidates:
            reason = _mark(found.java, marked, _is_concrete(found.declaration))
            if reason is not None:
                return reason
        return None

    def _lineage(self, reported: _Type) -> list[_Type]:
        """The type and its selected ancestors, nearest first (found by simple name, as the report gives no more)."""
        key = reported.declaration.binary_name
        if key not in self._lineages:
            seen = {key}
            lineage = [reported]
            for current in lineage:   # grows while it is walked: breadth first
                for parent in (current.declaration.superclass, *current.declaration.interfaces):
                    for found in self._by_simple_name.get((parent or "").rsplit(".", 1)[-1], []):
                        if found.declaration.binary_name not in seen:
                            seen.add(found.declaration.binary_name)
                            lineage.append(found)
            self._lineages[key] = lineage
        return self._lineages[key]

    def _enclosing(self, reported: _Type) -> list[_Type]:
        """The classes around a `@Nested` class, nearest first (a static nested class is a test class of its own)."""
        found = []
        inner = reported.declaration
        while inner.nested and "$" in inner.binary_name:
            outer = self._by_binary_name.get(inner.binary_name.rsplit("$", 1)[0])
            if outer is None:
                break
            found.append(outer)
            inner = outer.declaration
        return found
