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
from evaluator.structure.common import file_finding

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
    pool = [*selection.tests, *selection.helpers]
    findings = []
    for java in selection.tests:
        reached = reached_text(java, pool)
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


def reached_text(test_file: JavaFile, pool: list[JavaFile]) -> str:
    """The test file and the bodies of the evaluated methods it reaches, at most MAX_DEPTH calls away.

    A called method is followed when it is declared in a superclass of a reached class, or in a class
    whose name the reached code uses, among the evaluated files.
    """
    types_by_name: dict[str, list[TypeDecl]] = defaultdict(list)
    for java in pool:
        if java is not test_file:
            for declaration in java.types:
                types_by_name[declaration.name].append(declaration)
    texts = [test_file.code]
    calls = {call for declaration in test_file.types for method in declaration.methods for call in method.calls}
    names = set(test_file.identifiers) | _superclass_names(test_file.types)
    followed: set[int] = set()
    for _depth in range(MAX_DEPTH):
        names |= _superclass_names([declaration for name in names for declaration in types_by_name.get(name, [])])
        classes = [declaration for name in names for declaration in types_by_name.get(name, [])]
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


def _superclass_names(declarations: list[TypeDecl]) -> set[str]:
    return {declaration.superclass.rsplit(".", 1)[-1] for declaration in declarations if declaration.superclass}
