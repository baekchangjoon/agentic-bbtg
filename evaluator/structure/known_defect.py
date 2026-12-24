"""`known-defect-reason` and the marked tests: tests failing because of a defect of the target.

A mark is JUnit's `@Tag("known-defect")` together with a line comment `// bbtg-eval:known-defect <reason>`
on the same declaration: on the line above it, or (when annotations precede it) above them or between
them. Only the files handed to the tool are read. A tag without a valid reason, a mark on an abstract class,
an interface or a method declared in one, and a method mark on a test name that two or more test methods of
the type share, are findings and never marks.

A mark never covers another test: the report gives only `<class>#<method>`, so a method mark on an overloaded
name, a class name declared in more than one evaluated file, and a superclass whose simple name matches more
than one selected type are no source of a mark.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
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
"""The rest of the line after the marker is the reason (see `_valid_reason`)."""
MAX_REASON_CHARS = 500
FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
"""Control, format and line- or paragraph-separating characters: a reason holding one is no reason (it would
split or hide lines wherever the reason is written)."""
CONCRETE_KINDS = ("class_declaration", "record_declaration", "enum_declaration")
NOT_CONCRETE = "표시는 구체 클래스와 그 메서드에만 단다"
NO_REASON = ("에 @Tag(\"known-defect\")가 있는데 그 선언 바로 위(애너테이션이 있으면 애너테이션들의 위나 사이)에 "
             f"이유 주석 `// bbtg-eval:known-defect <이유>`가 없거나, 이유가 비었거나, {MAX_REASON_CHARS}자를 넘거나, "
             "제어 문자나 줄을 나누는 문자를 담았다. 이유가 없는 표시는 표시가 아니다")
OVERLOADED = ("에 단 표시: 이 클래스에 같은 이름의 테스트 메서드가 둘 이상이라 결과 보고서에서 가릴 수 없어 "
              "메서드의 표시를 인정하지 않는다. 실패하는 경우만 이름이 다른 메서드로 떼어 표시한다")


def check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    findings = []
    for java in [*selection.tests, *selection.helpers]:
        for declaration in java.types:
            concrete = _is_concrete(declaration)
            if TAG in declaration.tags:
                findings.append(_finding(java, declaration, f"클래스 {declaration.name}", concrete))
            test_names = Counter(method.name for method in declaration.methods if method.is_test)
            for method in declaration.methods:
                if TAG in method.tags:
                    finding = _finding(java, method, f"메서드 {method.name}", concrete)
                    if finding is None and test_names[method.name] > 1:
                        finding = Finding(RULE, "block", java.path, method.line, f"메서드 {method.name}{OVERLOADED}",
                                          anchor=(method.first_line, method.line))
                    findings.append(finding)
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


def _valid_reason(raw: str) -> str | None:
    """The reason, or None when it is empty, longer than MAX_REASON_CHARS or holds a forbidden character. A
    carriage return ending the comment's line is the line break, not part of the reason."""
    text = raw.removesuffix("\r")
    if any(unicodedata.category(character) in FORBIDDEN_CATEGORIES for character in text):
        return None
    reason = text.strip()
    return reason if reason and len(reason) <= MAX_REASON_CHARS else None


def _reason(java: JavaFile, declaration: TypeDecl | Method) -> str | None:
    """The reason of the declaration's reason comment, or None when there is no valid one."""
    for number in range(declaration.first_line - 1, declaration.line + 1):
        match = REASON_COMMENT.match(java.line_comments.get(number, ""))
        if match and (reason := _valid_reason(match.group(1))) is not None:
            return reason
    return None


def _mark(java: JavaFile, declaration: TypeDecl | Method, concrete: bool) -> str | None:
    """The reason when the declaration carries a mark (the tag and a reason, on a concrete class or its method)."""
    if not concrete or TAG not in declaration.tags:
        return None
    return _reason(java, declaration)


@dataclass
class _Type:
    java: JavaFile
    declaration: TypeDecl
    methods: dict[str, list[Method]] = field(default_factory=dict)
    """The type's methods by name, built once."""

    def __post_init__(self) -> None:
        for method in self.declaration.methods:
            self.methods.setdefault(method.name, []).append(method)

    def tests_named(self, name: str) -> list[Method]:
        return [method for method in self.methods.get(name, ()) if method.is_test]


class Marks:
    """Which report test names `<binary class name>#<method>` are marked tests, and their reasons.

    The names come from report files the evaluated repository wrote: answers are kept per name, each class's
    ancestors are walked once, methods are looked up by name, and without any tag in the evaluated files nothing
    is walked at all.
    """

    def __init__(self, selection: Selection) -> None:
        chosen = [*selection.tests, *selection.helpers]
        found = [_Type(java, declaration) for java in chosen for declaration in java.types]
        counts = Counter(item.declaration.binary_name for item in found)
        self._twins = {name for name, count in counts.items() if count > 1}
        """Binary names declared more than once among the evaluated files: no test of theirs is marked."""
        self._by_binary_name = {item.declaration.binary_name: item for item in found}
        self._by_simple_name: dict[str, list[_Type]] = {}
        for item in found:
            self._by_simple_name.setdefault(item.declaration.name, []).append(item)
        self._any_tag = any(TAG in item.declaration.tags or any(TAG in method.tags for method in item.declaration.methods)
                            for item in found)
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
        if class_name in self._twins:
            return None
        reported = self._by_binary_name.get(class_name)
        if reported is None:
            return None
        lineage = self._lineage(reported)
        declaring = next((item for item in lineage if method_name in item.methods), None)
        candidates: list[tuple[_Type, TypeDecl | Method]] = []
        if declaring is not None:
            same_name = [method for item in lineage for method in item.tests_named(method_name)]
            if len(same_name) == 1:   # overloads share the report name: no method mark can tell them apart
                candidates += [(declaring, method) for method in declaring.tests_named(method_name)]
            candidates.append((declaring, declaring.declaration))
        candidates.append((reported, reported.declaration))
        candidates += [(outer, outer.declaration) for outer in self._enclosing(reported)]
        for item, marked in candidates:
            reason = _mark(item.java, marked, _is_concrete(item.declaration))
            if reason is not None:
                return reason
        return None

    def _lineage(self, reported: _Type) -> list[_Type]:
        """The type and its selected ancestors, nearest first. Ancestors are found by simple name, as the source
        gives no more; a name that matches more than one selected type (or a twin binary name) is not followed."""
        key = reported.declaration.binary_name
        if key not in self._lineages:
            seen = {key}
            lineage = [reported]
            for current in lineage:   # grows while it is walked: breadth first
                for parent in (current.declaration.superclass, *current.declaration.interfaces):
                    matches = self._by_simple_name.get((parent or "").rsplit(".", 1)[-1], [])
                    if len(matches) != 1 or matches[0].declaration.binary_name in self._twins:
                        continue
                    if matches[0].declaration.binary_name not in seen:
                        seen.add(matches[0].declaration.binary_name)
                        lineage.append(matches[0])
            self._lineages[key] = lineage
        return self._lineages[key]

    def _enclosing(self, reported: _Type) -> list[_Type]:
        """The classes around a `@Nested` class, nearest first (a static nested class is a test class of its own)."""
        found = []
        inner = reported.declaration
        while inner.nested and "$" in inner.binary_name:
            outer_name = inner.binary_name.rsplit("$", 1)[0]
            outer = self._by_binary_name.get(outer_name)
            if outer is None or outer_name in self._twins:
                break
            found.append(outer)
            inner = outer.declaration
        return found
