"""`db-compare`: a test file reaches both a database query and an assertion.

Matching is done on source with comments blanked out, so a commented-out query does not count.
Methods are joined by name only: overloads are not told apart.
"""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.findings import Finding
from evaluator.java_source import JavaFile, TypeDecl
from evaluator.selection import Selection
from evaluator.structure.common import file_finding, superclass_files

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

RULE = "db-compare"
DEFAULT_QUERY_PATTERNS = (r'(?i)"\s*(select|with)\b', r"\bexecuteQuery\s*\(")
DEFAULT_ASSERT_PATTERNS = (r"\bassert\w*\s*\(", r"\bthen\s*\(")
"""Used when the configuration names none; the bundled `config.yaml` holds the same values."""
MAX_DEPTH = 3
NAME = re.compile(r"[A-Za-z_$][\w$]*")


def check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    options = config.options(RULE)
    queries = [re.compile(pattern) for pattern in options.get("query_patterns", DEFAULT_QUERY_PATTERNS)]
    assertions = [re.compile(pattern) for pattern in options.get("assert_patterns", DEFAULT_ASSERT_PATTERNS)]
    findings = []
    for java in selection.tests:
        chosen = {other.path for other in [*selection.tests, *selection.helpers]}
        parents = [parent for parent in superclass_files(java, selection, cwd) if parent.path not in chosen]
        reached = reached_text(java, [*selection.tests, *parents], selection.helpers)
        has_query = any(pattern.search(reached) for pattern in queries)
        has_assertion = any(pattern.search(reached) for pattern in assertions)
        if not (has_query and has_assertion):
            findings.append(file_finding(
                RULE, java,
                f"DB를 조회한 값을 단언하는 곳이 없다 (조회 {_found(has_query)}, 단언 {_found(has_assertion)}). "
                "테스트 파일이나 그것이 부르는 평가 대상의 도우미에서 DB를 조회해 기대값과 견준다."))
    return findings


def _found(present: bool) -> str:
    return "있음" if present else "없음"


def reached_text(test_file: JavaFile, tests: list[JavaFile], helpers: list[JavaFile]) -> str:
    """The test file and the bodies of the evaluated methods it reaches, at most MAX_DEPTH calls away.

    A called method is followed when it is declared in a superclass of a reached class (among all the
    evaluated files), or in a helper class whose name the reached code uses.
    """
    helper_types = _types_by_name(helpers)
    any_types = _types_by_name([java for java in [*tests, *helpers] if java is not test_file])
    texts = [test_file.code]
    calls = {call for declaration in test_file.types for method in declaration.methods for call in method.calls}
    names = set(test_file.identifiers)
    followed = {id(method) for declaration in test_file.types for method in declaration.methods}
    for _depth in range(MAX_DEPTH):
        named = [declaration for name in names for declaration in helper_types.get(name, [])]
        classes = _with_superclasses([*test_file.types, *named], any_types)
        new_methods = [method for declaration in classes for method in declaration.methods
                       if method.name in calls and id(method) not in followed]
        if not new_methods:
            break
        for method in new_methods:
            followed.add(id(method))
            texts.append(method.body)
            calls.update(method.calls)
            names.update(NAME.findall(method.body))
    return "\n".join(texts)


def _types_by_name(files: list[JavaFile]) -> dict[str, list[TypeDecl]]:
    types: dict[str, list[TypeDecl]] = defaultdict(list)
    for java in files:
        for declaration in java.types:
            types[declaration.name].append(declaration)
    return types


def _with_superclasses(classes: list[TypeDecl], types: dict[str, list[TypeDecl]]) -> list[TypeDecl]:
    """The classes and, transitively, their superclasses found among the types (by simple name)."""
    result = list(classes)
    seen = {id(declaration) for declaration in classes}
    pending = list(classes)
    while pending:
        declaration = pending.pop()
        if declaration.superclass is None:
            continue
        for superclass in types.get(declaration.superclass.rsplit(".", 1)[-1], []):
            if id(superclass) not in seen:
                seen.add(id(superclass))
                result.append(superclass)
                pending.append(superclass)
    return result
