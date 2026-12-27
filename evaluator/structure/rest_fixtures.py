"""`rest-db-fixture`, `rest-stub-fixture`: a file of REST tests that changes DB rows or registers WireMock
stubs also removes them in code that runs after the test.

Matching is on source with comments blanked out. What the file sets up is looked for in the file and the
evaluated methods it reaches (the same reach as `db-compare`) and in the files of its evaluated
superclasses. What removes it must be in code that runs after a test: a lifecycle method (`@AfterEach`,
`@AfterAll`, the `afterEach`/`afterAll` of an extension the file names) with the evaluated methods it
calls, a `finally` block with the evaluated methods it calls, or a lambda handed over in the reached code
when the file has such a lifecycle method (cleanup registered during setup and run after the test).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.findings import Finding
from evaluator.java_source import JavaFile, Method, TypeDecl
from evaluator.selection import Selection
from evaluator.structure.common import file_finding
from evaluator.structure.db_compare import MAX_DEPTH, _types_by_name, _with_superclasses, reached_text
from evaluator.structure.event_declared import has_rest

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

DB_RULE = "rest-db-fixture"
STUB_RULE = "rest-stub-fixture"
TABLE = r'[\w.$\\"`\[\]]+'
DB_WRITE = re.compile(rf"(?i)\b(insert\s+into|update\s+{TABLE}\s+set|merge\s+into)\b")
DB_CLEAN = re.compile(r"(?i)\b(delete\s+from|truncate\b)")
STUB_SET = re.compile(r"\b(stubFor|givenThat)\s*\(")
STUB_REGISTER = re.compile(r"\bregister\s*\(")
"""`register(` is a WireMock call only where the reached code names WireMock."""
WIREMOCK = re.compile(r"WireMock")
STUB_CLEAN = re.compile(r"\b(resetAll|reset|resetMappings|resetToDefault|resetToDefaultMappings|removeStub"
                        r"|removeStubMapping|removeStubsByMetadata|removeStubMappingsByMetadata|shutdown|stop)\s*\(")
AFTER_ANNOTATIONS = frozenset({"AfterEach", "AfterAll"})
AFTER_CALLBACKS = frozenset({"afterEach", "afterAll"})
FINALLY = re.compile(r"\bfinally\s*\{")
CALL = re.compile(r"\b([A-Za-z_$][\w$]*)\s*\(")
LAMBDA = re.compile(r"->[^;]*")


def check_db(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    return _check(selection, DB_RULE, lambda reached: bool(DB_WRITE.search(reached)), DB_CLEAN,
                  "DB에 행을 넣거나 바꾸는데 후처리가 없다. 지우는 SQL(delete, truncate)이 테스트 뒤에 도는 곳"
                  "(@AfterEach, @AfterAll, finally)에 있어야 한다.")


def check_stub(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    return _check(selection, STUB_RULE, _sets_stub, STUB_CLEAN,
                  "WireMock stub을 등록하는데 후처리가 없다. stub을 지우는 호출(reset, removeStub, stop 등)이 "
                  "테스트 뒤에 도는 곳(@AfterEach, @AfterAll, finally)에 있어야 한다.")


def _sets_stub(reached: str) -> bool:
    return bool(STUB_SET.search(reached)) or bool(STUB_REGISTER.search(reached) and WIREMOCK.search(reached))


def _check(selection: Selection, rule: str, sets, cleans: re.Pattern, message: str) -> list[Finding]:
    findings = []
    for java in selection.tests:
        if not has_rest(java):
            continue
        parents = _superclass_files(java, selection)
        reached = "\n".join([reached_text(java, selection.tests, selection.helpers),
                             *(parent.code for parent in parents)])
        if sets(reached) and not cleans.search(_after_test_code(java, parents, selection, reached)):
            findings.append(file_finding(rule, java, message))
    return findings


def _superclass_files(java: JavaFile, selection: Selection) -> list[JavaFile]:
    """The evaluated files that declare a superclass of the file's classes: a lifecycle method of a
    superclass runs for the test although the test never calls it."""
    others = [other for other in [*selection.tests, *selection.helpers] if other is not java]
    owner = {id(declaration): other for other in others for declaration in other.types}
    own = {id(declaration) for declaration in java.types}
    files = {id(owner[id(declaration)]): owner[id(declaration)]
             for declaration in _with_superclasses(list(java.types), _types_by_name(others))
             if id(declaration) not in own and id(declaration) in owner}
    return list(files.values())


def _after_test_code(java: JavaFile, parents: list[JavaFile], selection: Selection, reached: str) -> str:
    """The bodies of the lifecycle methods that run after a test, the `finally` blocks of the reached code,
    the evaluated methods those call (at most MAX_DEPTH calls away, joined by name), and, when there is
    such a lifecycle method, the lambdas of the reached code."""
    own = [declaration for source in [java, *parents] for declaration in source.types]
    names = {name for source in [java, *parents] for name in source.identifiers}
    named = [declaration for helper in selection.helpers if helper is not java and helper not in parents
             for declaration in helper.types if declaration.name in names]
    roots = [method for declaration in own for method in declaration.methods
             if AFTER_ANNOTATIONS.intersection(method.annotations)]
    roots += [method for declaration in [*own, *named] for method in declaration.methods
              if method.name in AFTER_CALLBACKS]
    blocks = _finally_blocks(reached)
    deferred = LAMBDA.findall(reached) if roots else []
    calls = {call for block in blocks for call in CALL.findall(block)}
    return "\n".join([*_bodies(roots, calls, [*own, *named]), *blocks, *deferred])


def _bodies(roots: list[Method], calls: set[str], classes: list[TypeDecl]) -> list[str]:
    followed = {id(method): method for method in roots}
    calls = calls | {call for method in roots for call in method.calls}
    for _depth in range(MAX_DEPTH):
        new_methods = [method for declaration in classes for method in declaration.methods
                       if method.name in calls and id(method) not in followed]
        if not new_methods:
            break
        for method in new_methods:
            followed[id(method)] = method
            calls.update(method.calls)
    return [method.body for method in followed.values()]


def _finally_blocks(code: str) -> list[str]:
    blocks = []
    for match in FINALLY.finditer(code):
        depth, position = 1, match.end()
        while position < len(code) and depth:
            depth += {"{": 1, "}": -1}.get(code[position], 0)
            position += 1
        blocks.append(code[match.end():position])
    return blocks
