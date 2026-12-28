"""`event-declared`: every test method reaches a kind tag (an event tag or `rest-api`) through `@Tag`."""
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
REST_TAG = "rest-api"
KIND_TAGS = (*EVENT_TAGS, REST_TAG)
TAG_CHOICES = ", ".join(f'@Tag("{tag}")' for tag in KIND_TAGS)


def check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    findings = []
    for java in selection.tests:
        for _declaration, method, kinds in kinds_of_tests(java):
            if not kinds:
                findings.append(Finding(
                    RULE, "block", java.path, method.line,
                    f"테스트 메서드 {method.name}에 테스트 종류의 태그가 없다. 메서드나 감싼 클래스에 "
                    f"{TAG_CHOICES} 가운데 하나를 문자열로 단다. REST Assured API 테스트는 "
                    f'@Tag("{REST_TAG}"), 이벤트 기반 동작 테스트는 이벤트 종류의 태그다.',
                    anchor=(method.first_line, method.line)))
    return findings


def test_methods(java: JavaFile) -> Iterator[tuple[TypeDecl, Method, set[str]]]:
    for declaration, method, kinds in kinds_of_tests(java):
        yield declaration, method, kinds.intersection(EVENT_TAGS)


def rest_only(java: JavaFile) -> bool:
    """The file has test methods and each of them reaches `rest-api` and no event tag."""
    kinds = [found for _declaration, _method, found in kinds_of_tests(java)]
    return bool(kinds) and all(found == {REST_TAG} for found in kinds)


def has_rest(java: JavaFile) -> bool:
    """Some test method of the file reaches `rest-api`."""
    return any(REST_TAG in found for _declaration, _method, found in kinds_of_tests(java))


def kinds_of_tests(java: JavaFile) -> Iterator[tuple[TypeDecl, Method, set[str]]]:
    """Each JUnit 5 test method of the file with its type and the kind tags it reaches: its own, its
    class's, and those of the classes around a `@Nested` class (a static nested class is a test class
    of its own)."""
    class_tags = class_kind_tags(java)
    for declaration in java.types:
        for method in declaration.methods:
            if method.is_test:
                yield declaration, method, class_tags[id(declaration)] | set(method.tags).intersection(KIND_TAGS)


def class_kind_tags(java: JavaFile) -> dict[int, set[str]]:
    """For each type of the file (by `id`): the kind tags on it and on the classes around a `@Nested` class."""
    by_binary_name = {declaration.binary_name: declaration for declaration in java.types}
    found = {}
    for declaration in java.types:
        tags = set(declaration.tags)
        inner = declaration
        while inner.nested and "$" in inner.binary_name:
            outer = by_binary_name.get(inner.binary_name.rsplit("$", 1)[0])
            if outer is None:
                break
            tags.update(outer.tags)
            inner = outer
        found[id(declaration)] = tags.intersection(KIND_TAGS)
    return found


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
