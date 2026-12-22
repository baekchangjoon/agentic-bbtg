"""`event-declared`: every test method reaches one of the event tags through `@Tag`."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.findings import Finding
from evaluator.java_source import JavaFile, Method, TypeDecl
from evaluator.selection import Selection

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

RULE = "event-declared"
EVENT_TAGS = ("event-time", "event-api", "event-process", "event-message")
TAG_CHOICES = ", ".join(f'@Tag("{tag}")' for tag in EVENT_TAGS)


def check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    findings = []
    for java in selection.tests:
        for _declaration, method, events in test_methods(java):
            if not events:
                findings.append(Finding(
                    RULE, "block", java.path, method.line,
                    f"테스트 메서드 {method.name}에 이벤트 종류의 태그가 없다. 메서드나 감싼 클래스에 "
                    f"{TAG_CHOICES} 가운데 하나를 문자열로 단다.",
                    anchor=(method.first_line, method.line)))
    return findings


def test_methods(java: JavaFile) -> Iterator[tuple[TypeDecl, Method, set[str]]]:
    """Each JUnit 5 test method of the file with its type and the event tags it reaches: its own, its
    class's, and those of the classes around a `@Nested` class (a static nested class is a test class
    of its own)."""
    by_binary_name = {declaration.binary_name: declaration for declaration in java.types}
    for declaration in java.types:
        class_tags = set(declaration.tags)
        inner = declaration
        while inner.nested and "$" in inner.binary_name:
            outer = by_binary_name.get(inner.binary_name.rsplit("$", 1)[0])
            if outer is None:
                break
            class_tags.update(outer.tags)
            inner = outer
        for method in declaration.methods:
            if method.is_test:
                yield declaration, method, (class_tags | set(method.tags)).intersection(EVENT_TAGS)


def declared_events(selection: Selection | None) -> dict[str, int]:
    """For each event tag, how many test methods reach it."""
    counts = dict.fromkeys(EVENT_TAGS, 0)
    for java in selection.tests if selection else []:
        for _declaration, _method, events in test_methods(java):
            for event in events:
                counts[event] += 1
    return counts


def events_by_test(selection: Selection) -> dict[str, set[str]]:
    """The event tags each test method reaches, by test name `<binary name>#<method>`."""
    return {f"{declaration.binary_name}#{method.name}": events
            for java in selection.tests for declaration, method, events in test_methods(java)}
