"""`rest-db-fixture`, `rest-stub-fixture`: a file of REST tests that changes DB rows or registers WireMock
stubs also undoes it in code that runs after the test.

Matching is on source with comments blanked out. What the file sets up is looked for in the file, the
evaluated methods it reaches (the same reach as `db-compare`) and the files of its superclasses. What
undoes it must be in code that runs after a test:

- a lifecycle method (`@AfterEach`, `@AfterAll`, the `afterEach`/`afterAll` of an extension the file
  names) with the evaluated methods it calls,
- a `finally` block with the evaluated methods it calls,
- a lambda of the reached code, when the file has such a lifecycle method (cleanup registered during
  setup and run after the test),
- a string constant such code names.

Known limits, shared with `db-compare`: classes and methods are joined by simple name, calls are followed
MAX_DEPTH deep, and any string that reads like SQL counts as SQL.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.findings import Finding
from evaluator.java_source import JavaFile, Method, SourceError, TypeDecl, parse_java
from evaluator.selection import Selection
from evaluator.structure.common import file_finding
from evaluator.structure.db_compare import MAX_DEPTH, reached_text
from evaluator.structure.event_declared import has_rest

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

DB_RULE = "rest-db-fixture"
STUB_RULE = "rest-stub-fixture"
TABLE = r'[\w.$\\"`\[\]]+'
UPDATE = rf"update\s+{TABLE}(?:\s+(?:as\s+)?\w+)?\s+set"
DB_WRITE = re.compile(rf"(?i)\b(insert\s+into|replace\s+into|merge\s+into|{UPDATE})\b")
DB_CLEAN = re.compile(rf"(?i)\b(delete\s+from|truncate\b|{UPDATE}\b)")
"""An `update` after the test counts: a test that changed a row it did not make puts the old value back."""
ADMIN_MAPPINGS = r'__admin/mappings/?"'
STUB_SET = re.compile(rf"\b(stubFor|givenThat)\s*\(|(?i:\bpost\b[^;]{{0,300}}{ADMIN_MAPPINGS}|{ADMIN_MAPPINGS}[^;]{{0,300}}\bpost\b)")
STUB_REGISTER = re.compile(r"\bregister\s*\(")
"""`register(` is a WireMock call only where the reached code names WireMock."""
WIREMOCK = re.compile(r"WireMock")
STUB_SELF_CLEANING = re.compile(r"\bWireMockExtension\b|@WireMockTest\b")
"""WireMock's own JUnit 5 extension resets the stubs before each test and stops the server at the end."""
STUB_DOUBLE = r"\w*(?i:wire|mock|stub|wm)\w*"
STUB_CLEAN = re.compile(
    r"\b(resetAll|resetMappings|resetToDefault|resetToDefaultMappings|removeStub|removeStubMapping"
    r"|removeStubsByMetadata|removeStubMappingsByMetadata|removeAllMappings)\s*\("
    rf"|\b{STUB_DOUBLE}\s*\.\s*(reset|stop|shutdown|shutdownServer)\s*\("
    r"|(?<![.\w$])reset\s*\("
    r"|(?i:\bdelete\b[^;]{0,300}__admin/mappings|__admin/mappings[^;]{0,300}\bdelete\b)"
    r"|__admin/(?:mappings/)?reset")
AFTER_ANNOTATIONS = frozenset({"AfterEach", "AfterAll"})
AFTER_CALLBACKS = frozenset({"afterEach", "afterAll"})
MAX_SUPERCLASS_FILES = 8
"""Superclass files read from the working folder for one test file when they are not among the evaluated files."""
MAX_AFTER_CODE_CHARS = 4 * 1024 * 1024
TOKEN = re.compile(r'"""(?:[^\\]|\\.)*?"""|"(?:[^"\\\n]|\\.)*+"|\'(?:[^\'\\\n]|\\.)*+\'|\bfinally\b|[{}]', re.DOTALL)
"""A literal (skipped whole), `finally`, or a brace: one pass over the code finds the `finally` blocks."""
CALL = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*+)\s*+\(")
LAMBDA = re.compile(r"->[^;]*+")
CONSTANT = re.compile(r'(?<![\w$])([A-Za-z_$][\w$]*+)\s*+=\s*+("(?:[^"\\\n]|\\.)*+")')
NAME = re.compile(r"[A-Za-z_$][\w$]*+")


def check_db(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    return _check(selection, cwd, DB_RULE, lambda reached: bool(DB_WRITE.search(reached)), DB_CLEAN,
                  "DB에 행을 넣거나 바꾸는데 후처리가 없다. 지우거나 되돌리는 SQL(delete, truncate, update)이 "
                  "테스트 뒤에 도는 곳(@AfterEach, @AfterAll, finally)에 있어야 한다.")


def check_stub(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    return _check(selection, cwd, STUB_RULE, _sets_stub, STUB_CLEAN,
                  "WireMock stub을 등록하는데 후처리가 없다. stub을 지우는 호출(resetAll, removeStub, WireMock의 "
                  "reset이나 stop, 관리 API의 삭제 등)이 테스트 뒤에 도는 곳(@AfterEach, @AfterAll, finally)에 "
                  "있어야 한다.")


def _sets_stub(reached: str) -> bool:
    if STUB_SELF_CLEANING.search(reached):
        return False
    return bool(STUB_SET.search(reached)) or bool(STUB_REGISTER.search(reached) and WIREMOCK.search(reached))


def _check(selection: Selection, cwd: Path, rule: str, sets, cleans: re.Pattern, message: str) -> list[Finding]:
    findings = []
    for java in selection.tests:
        if not has_rest(java):
            continue
        parents = _superclass_files(java, selection, cwd)
        reached = "\n".join([reached_text(java, selection.tests, selection.helpers),
                             *(parent.code for parent in parents)])
        if sets(reached) and not cleans.search(_after_test_code(java, parents, selection, reached)):
            findings.append(file_finding(rule, java, message))
    return findings


def _superclass_files(java: JavaFile, selection: Selection, cwd: Path) -> list[JavaFile]:
    """The files that declare a superclass of the file's classes: a lifecycle method of a superclass runs
    for the test although the test never calls it. A superclass that is not among the evaluated files
    (`--base` chooses changed files only) is read from the working folder, where its import or the
    package of the file that extends it says it is."""
    others = [other for other in [*selection.tests, *selection.helpers] if other is not java]
    evaluated = {declaration.name: other for other in others for declaration in other.types}
    found: dict[str, JavaFile] = {}
    pending = [java]
    while pending and len(found) < MAX_SUPERCLASS_FILES:
        child = pending.pop()
        declared = {declaration.name for declaration in child.types}
        for name in {declaration.superclass for declaration in child.types} - {None}:
            simple = name.split("<")[0].split(".")[-1].strip()
            if simple in declared:
                continue
            parent = evaluated.get(simple) or _read_superclass(child, simple, cwd)
            if parent is not None and parent.path not in found and parent.path != java.path:
                found[parent.path] = parent
                pending.append(parent)
    return list(found.values())


def _read_superclass(child: JavaFile, name: str, cwd: Path) -> JavaFile | None:
    folder = Path(child.path).parent
    candidates = [folder / f"{name}.java"]
    package_parts = child.package.split(".") if child.package else []
    if package_parts and list(folder.parts[-len(package_parts):]) == package_parts:
        root = Path(*folder.parts[:len(folder.parts) - len(package_parts)])
        for imported in child.imports:
            if imported.is_static:
                continue
            if imported.is_wildcard:
                candidates.append(root / Path(*imported.name.split(".")) / f"{name}.java")
            elif imported.name.endswith(f".{name}"):
                candidates.append(root / Path(*imported.name.split(".")).with_suffix(".java"))
    for candidate in candidates:
        if (cwd / candidate).is_file():
            try:
                return parse_java(cwd / candidate, cwd)
            except (SourceError, OSError):
                return None
    return None


def _after_test_code(java: JavaFile, parents: list[JavaFile], selection: Selection, reached: str) -> str:
    sources = [java, *parents]
    own = [declaration for source in sources for declaration in source.types]
    names = {name for source in sources for name in source.identifiers}
    helpers = [helper for helper in selection.helpers
               if all(helper.path != source.path for source in sources)
               and any(declaration.name in names for declaration in helper.types)]
    named = [declaration for helper in helpers for declaration in helper.types if declaration.name in names]
    roots = [method for declaration in own for method in declaration.methods
             if AFTER_ANNOTATIONS.intersection(method.annotations)]
    roots += [method for declaration in [*own, *named] for method in declaration.methods
              if method.name in AFTER_CALLBACKS]
    blocks = _finally_blocks(reached)
    deferred = LAMBDA.findall(reached) if roots else []
    calls = {call for block in blocks for call in CALL.findall(block)}
    after = "\n".join([*_bodies(roots, calls, [*own, *named]), *blocks, *deferred])[:MAX_AFTER_CODE_CHARS]
    used = set(NAME.findall(after))
    constants = [literal for source in [*sources, *helpers] for name, literal in CONSTANT.findall(source.code)
                 if name in used]
    return "\n".join([after, *constants])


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
    """The outermost `finally` blocks, found in one pass; braces inside literals are not counted."""
    blocks = []
    depth = 0
    start: int | None = None
    start_depth = 0
    expect_block = False
    for match in TOKEN.finditer(code):
        token = match.group()
        if token == "finally":
            expect_block = start is None
        elif token == "{":
            if expect_block:
                start, start_depth, expect_block = match.end(), depth, False
            depth += 1
        elif token == "}":
            depth -= 1
            if start is not None and depth == start_depth:
                blocks.append(code[start:match.start()])
                start = None
        else:
            expect_block = False
    return blocks
