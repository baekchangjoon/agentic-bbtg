"""`suspected-defect-reason` and the marked tests: tests failing because of a defect of the target.

A mark is on a class only: JUnit's `@Tag("suspected-defect")` on a concrete class together with a line comment
`// bbtg-eval:suspected-defect <reason>` on the line above the class declaration, or (when annotations precede
it) above them or between them. Every test reported under that class's name, or under the name of a `@Nested`
class inside it, is a marked test. Only the files handed to the tool are read.

The report gives only `<class>#<method>`, so nothing narrower than a class can be told apart: a tag on a method,
on an abstract class or on an interface is a finding and marks nothing, and a supertype's mark is not inherited.
A class name declared in more than one evaluated file is never marked (the caller also unmarks a class name whose
cases come from more than one report file in a run).
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.findings import Finding
from evaluator.java_source import JavaFile, Method, TypeDecl
from evaluator.selection import Selection

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

RULE = "suspected-defect-reason"
TAG = "suspected-defect"
REASON_COMMENT = re.compile(r"//\s*bbtg-eval:suspected-defect(?=\s|$)(.*)$")
"""The rest of the line after the marker is the reason (see `_valid_reason`)."""
MAX_REASON_CHARS = 500
FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
"""Control, format and line- or paragraph-separating characters: a reason holding one is no reason (it would
split or hide lines wherever the reason is written)."""
CONCRETE_KINDS = ("class_declaration", "record_declaration", "enum_declaration")
NOT_CONCRETE = ("추상 클래스나 인터페이스에 단 표시다. 표시는 표시할 테스트들만 든 구체 클래스에 달고, "
                "상위 타입의 표시는 물려받지 않는다")
ON_METHOD = ("에 단 @Tag(\"suspected-defect\")는 표시가 아니다. 결과 보고서의 테스트 이름은 메서드 이름만 담아 같은 이름의 "
             "다른 테스트와 가릴 수 없다. 표시할 테스트들만 든 구체 클래스를 따로 두고 그 클래스에 단다")
NO_REASON = ("에 @Tag(\"suspected-defect\")가 있는데 그 클래스 선언 바로 위(애너테이션이 있으면 애너테이션들의 위나 사이)에 "
             f"이유 주석 `// bbtg-eval:suspected-defect <이유>`가 없거나, 이유가 비었거나, {MAX_REASON_CHARS}자를 넘거나, "
             "제어 문자나 줄을 나누는 문자를 담았다. 이유가 없는 표시는 표시가 아니다")


def check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    findings = []
    for java in [*selection.tests, *selection.helpers]:
        for declaration in java.types:
            anchor = (declaration.first_line, declaration.line)
            if TAG in declaration.tags:
                if not _is_concrete(declaration):
                    findings.append(Finding(RULE, "block", java.path, declaration.line,
                                            f"클래스 {declaration.name}: {NOT_CONCRETE}", anchor=anchor))
                elif _reason(java, declaration) is None:
                    findings.append(Finding(RULE, "block", java.path, declaration.line,
                                            f"클래스 {declaration.name}{NO_REASON}", anchor=anchor))
            for method in declaration.methods:
                if TAG in method.tags:
                    findings.append(Finding(RULE, "block", java.path, method.line, f"메서드 {method.name}{ON_METHOD}",
                                            anchor=(method.first_line, method.line)))
    return findings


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


@dataclass(frozen=True)
class _Type:
    java: JavaFile
    declaration: TypeDecl

    def mark(self) -> str | None:
        """The reason when this class carries a mark: the tag and a valid reason on a concrete class."""
        if TAG not in self.declaration.tags or not _is_concrete(self.declaration):
            return None
        return _reason(self.java, self.declaration)


class Marks:
    """Which report test names `<binary class name>#<method>` are marked tests, and their reasons.

    The answer depends on the class name only and is kept per class name: the names come from report files the
    evaluated repository wrote.
    """

    def __init__(self, selection: Selection) -> None:
        found = [_Type(java, declaration) for java in [*selection.tests, *selection.helpers]
                 for declaration in java.types]
        counts = Counter(item.declaration.binary_name for item in found)
        self._twins = {name for name, count in counts.items() if count > 1}
        """Binary names declared more than once among the evaluated files: no test of theirs is marked."""
        self._by_binary_name = {item.declaration.binary_name: item for item in found}
        self._reasons: dict[str, str | None] = {}
        self.marked_twins = sorted({item.declaration.binary_name for item in found
                                    if item.declaration.binary_name in self._twins and item.mark() is not None})
        """Twin binary names one of whose declarations carries a mark: reported, as the mark is not taken."""

    def reason(self, test_name: str) -> str | None:
        """The reason of the reported class's own mark, else of the nearest class around it (`@Nested`) that carries
        one. None: not a marked test."""
        class_name = test_name.partition("#")[0]
        if class_name not in self._reasons:
            self._reasons[class_name] = self._class_reason(class_name)
        return self._reasons[class_name]

    def _class_reason(self, class_name: str) -> str | None:
        current = self._by_binary_name.get(class_name)
        name = class_name
        while current is not None and name not in self._twins:
            reason = current.mark()
            if reason is not None:
                return reason
            current, name = self._enclosing(current, name)
        return None

    def _enclosing(self, inner: _Type, name: str) -> tuple[_Type | None, str]:
        """The class `inner` is declared in, when `inner` is a `@Nested` class: a type of the same file whose binary
        name is `name` without `$<inner's simple name>`. A top-level class whose name holds a `$` has none."""
        suffix = "$" + inner.declaration.name
        if not inner.declaration.nested or not name.endswith(suffix):
            return None, name
        outer_name = name[:-len(suffix)]
        outer = self._by_binary_name.get(outer_name)
        if outer is None or outer.java is not inner.java:
            return None, outer_name
        return outer, outer_name
