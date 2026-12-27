"""`rest-db-fixture`, `rest-stub-fixture`: a file of REST tests that changes DB rows or registers WireMock
stubs also reaches code that removes them.

Matching is on source with comments blanked out, over the file and the
evaluated methods it reaches (the same reach as `db-compare`).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.findings import Finding
from evaluator.selection import Selection
from evaluator.structure.common import file_finding
from evaluator.structure.db_compare import _types_by_name, _with_superclasses, reached_text
from evaluator.structure.event_declared import has_rest

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

DB_RULE = "rest-db-fixture"
STUB_RULE = "rest-stub-fixture"
DB_WRITE = re.compile(r'(?i)"\s*(insert\s+into|update\s+\w+\s+set|merge\s+into)\b')
DB_CLEAN = re.compile(r'(?i)"\s*(delete\s+from|truncate\b)')
STUB_SET = re.compile(r"\b(stubFor|givenThat|register)\s*\(")
STUB_CLEAN = re.compile(r"\b(resetAll|reset|resetMappings|resetToDefault|resetToDefaultMappings|removeStub"
                        r"|removeStubMapping|removeStubsByMetadata|removeStubMappingsByMetadata|shutdown|stop)\s*\(")
TEARDOWN = re.compile(r"@(?:[\w.]+\.)?(AfterEach|AfterAll)\b|\bfinally\b|\bafterEach\s*\(|\bafterAll\s*\(")


def check_db(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    return _check(selection, DB_RULE, DB_WRITE, DB_CLEAN,
                  "DB에 행을 넣거나 바꾸는데 후처리가 없다 (지우는 SQL {clean}, 테스트 뒤에 도는 곳 {teardown}). "
                  "테스트가 넣은 행은 테스트가 끝난 뒤(@AfterEach, @AfterAll, finally)에 지운다.")


def check_stub(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    return _check(selection, STUB_RULE, STUB_SET, STUB_CLEAN,
                  "WireMock stub을 등록하는데 후처리가 없다 (stub을 지우는 호출 {clean}, 테스트 뒤에 도는 곳 {teardown}). "
                  "테스트가 등록한 stub은 테스트가 끝난 뒤(@AfterEach, @AfterAll, finally)에 지운다.")


def _superclass_code(java, selection: Selection) -> str:
    """The source of the evaluated files that declare a superclass of the file's classes: a lifecycle
    method of a superclass (`@AfterEach`) runs for the test although the test never calls it."""
    others = [other for other in [*selection.tests, *selection.helpers] if other is not java]
    owner = {id(declaration): other for other in others for declaration in other.types}
    own = {id(declaration) for declaration in java.types}
    files = {id(owner[id(declaration)]): owner[id(declaration)]
             for declaration in _with_superclasses(list(java.types), _types_by_name(others))
             if id(declaration) not in own and id(declaration) in owner}
    return "\n".join(other.code for other in files.values())


def _check(selection: Selection, rule: str, sets: re.Pattern, cleans: re.Pattern, message: str) -> list[Finding]:
    findings = []
    for java in selection.tests:
        if not has_rest(java):
            continue
        reached = reached_text(java, selection.tests, selection.helpers) + "\n" + _superclass_code(java, selection)
        if not sets.search(reached):
            continue
        clean, teardown = bool(cleans.search(reached)), bool(TEARDOWN.search(reached))
        if not (clean and teardown):
            findings.append(file_finding(rule, java, message.format(
                clean="있음" if clean else "없음", teardown="있음" if teardown else "없음")))
    return findings
