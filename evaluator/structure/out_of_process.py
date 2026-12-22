"""`out-of-process`: tests and helpers do not use the product classes of the repository.

Product classes come from the paths under every `src/main/java` and `src/main/kotlin`: the folder is
the package and the file name is the class. Product files are never read and links are never followed.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.errors import ToolError
from evaluator.findings import Finding
from evaluator.java_source import JavaFile
from evaluator.selection import Selection

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

RULE = "out-of-process"
PRODUCT_ROOTS = (("src", "main", "java"), ("src", "main", "kotlin"))
SOURCE_SUFFIXES = (".java", ".kt")
SKIPPED_FOLDERS = (".git",)


def check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    classes = product_classes(cwd.resolve())
    by_package: dict[str, set[str]] = {}
    for qualified_name in classes:
        package, _, name = qualified_name.rpartition(".")
        by_package.setdefault(package, set()).add(name)
    qualified = _qualified_name_pattern(classes)
    findings = []
    for java in [*selection.tests, *selection.helpers]:
        for qualified_name, line in sorted(product_uses(java, classes, by_package, qualified).items(),
                                           key=lambda use: (use[1], use[0])):
            findings.append(Finding(
                RULE, "block", java.path, line,
                f"제품 클래스 {qualified_name}를 쓴다. 대상은 HTTP, 메시지, 파일, DB처럼 대상이 실제로 받는 "
                "통로로 프로세스 밖에서 부른다."))
    return findings


def product_classes(root: Path) -> set[str]:
    """Qualified names of the product classes, from paths only."""
    classes = set()

    def unreadable(error: OSError) -> None:
        raise ToolError(f"폴더를 읽을 수 없어 제품 클래스를 다 알 수 없다: {_relative(root, error.filename)}: "
                        f"{error.strerror}")

    for folder, folder_names, file_names in os.walk(root, onerror=unreadable):
        parts = Path(folder).relative_to(root).parts
        folder_names[:] = [name for name in folder_names if name not in SKIPPED_FOLDERS]
        for name in folder_names:
            if _package_start(parts + (name,)) is not None and os.path.islink(os.path.join(folder, name)):
                raise ToolError(f"제품 코드의 폴더가 링크라 따라가지 않고, 제품 클래스를 다 알 수 없다: "
                                f"{Path(*parts, name).as_posix()}")
        start = _package_start(parts)
        if start is None or not all(part.isidentifier() for part in parts[start:]):
            continue
        package = ".".join(parts[start:])
        for file_name in file_names:
            stem, suffix = os.path.splitext(file_name)
            if suffix in SOURCE_SUFFIXES and stem.isidentifier():
                classes.add(f"{package}.{stem}" if package else stem)
    return classes


def _package_start(parts: tuple[str, ...]) -> int | None:
    """The index of the first package folder when the path lies in a product source root."""
    for index in range(len(parts) - 2):
        if parts[index:index + 3] in PRODUCT_ROOTS:
            return index + 3
    return None


def _relative(root: Path, path: object) -> str:
    try:
        return Path(str(path)).relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _qualified_name_pattern(classes: set[str]) -> re.Pattern | None:
    names = sorted((name for name in classes if "." in name), key=len, reverse=True)
    if not names:
        return None
    return re.compile(r"(?<![\w$.])(?:" + "|".join(re.escape(name) for name in names) + r")(?![\w$])")


def product_uses(java: JavaFile, classes: set[str], by_package: dict[str, set[str]],
                 qualified: re.Pattern | None) -> dict[str, int]:
    """Each product class the file uses, mapped to the first line that shows it."""
    uses: dict[str, int] = {}

    def use(qualified_name: str, line: int) -> None:
        uses[qualified_name] = min(line, uses.get(qualified_name, line))

    own_names = {declaration.name for declaration in java.types}
    single_imports = {item.name.rsplit(".", 1)[-1] for item in java.imports if not item.is_wildcard}
    hidden = own_names | single_imports

    def used_names(package: str) -> list[str]:
        return [name for name in by_package.get(package, ()) if name in java.identifiers and name not in hidden]

    for item in java.imports:
        product = _product_prefix(item.name, classes)
        if product is not None:
            use(product, item.line)
        elif item.is_wildcard and not item.is_static:
            for name in used_names(item.name):
                use(f"{item.name}.{name}", item.line)
    for name in used_names(java.package):
        use(f"{java.package}.{name}" if java.package else name, java.identifiers[name])
    if qualified is not None:
        import_lines = {item.line for item in java.imports}
        for match in qualified.finditer(java.bare_code):
            line = java.bare_code.count("\n", 0, match.start()) + 1
            if line not in import_lines:
                use(match.group(0), line)
    return uses


def _product_prefix(name: str, classes: set[str]) -> str | None:
    """The product class that the dotted name is or lies inside of."""
    parts = name.split(".")
    for end in range(1, len(parts) + 1):
        candidate = ".".join(parts[:end])
        if candidate in classes:
            return candidate
    return None
