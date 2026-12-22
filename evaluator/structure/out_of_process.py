"""`out-of-process`: tests and helpers do not use the product classes of the repository.

Product classes come from the paths under every `src/main/java` and `src/main/kotlin`: the folder is
the package and the file name is the class. Product files are never read and links are never followed;
a link that could hide product code is refused. Qualified names come from tree-sitter nodes.
"""
from __future__ import annotations

import os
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
BUILD_AND_TOOL_FOLDERS = frozenset({".git", "target", "build", "node_modules", ".gradle", ".idea", ".bbtg",
                                    ".bbtg-eval"})
"""Not walked (outside product source trees), so an unreadable one does not stop the evaluation."""


def check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    classes = product_classes(cwd.resolve())
    by_package: dict[str, set[str]] = {}
    for qualified_name in classes:
        package, _, name = qualified_name.rpartition(".")
        by_package.setdefault(package, set()).add(name)
    findings = []
    for java in [*selection.tests, *selection.helpers]:
        for qualified_name, line in sorted(product_uses(java, classes, by_package).items(),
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
        start = _package_start(parts)
        if start is None:
            folder_names[:] = [name for name in folder_names if name not in BUILD_AND_TOOL_FOLDERS]
        for name in folder_names:
            if os.path.islink(os.path.join(folder, name)) and _may_hide_product_code(root, parts + (name,)):
                raise ToolError(f"제품 코드를 가릴 수 있는 폴더 링크라 따라가지 않고, 제품 클래스를 다 알 수 없다: "
                                f"{Path(*parts, name).as_posix()}")
        if start is None or not all(part.isidentifier() for part in parts[start:]):
            continue
        package = ".".join(parts[start:])
        for file_name in file_names:
            stem, suffix = os.path.splitext(file_name)
            if suffix in SOURCE_SUFFIXES and stem.isidentifier():
                classes.add(f"{package}.{stem}" if package else stem)
    return classes


def _may_hide_product_code(root: Path, parts: tuple[str, ...]) -> bool:
    """A folder link named `src`, ending in `src/main[/java|/kotlin]`, inside a product tree, or leading out."""
    if parts[-1] == "src" or parts[-2:] == ("src", "main") or _package_start(parts) is not None:
        return True
    try:
        return not root.joinpath(*parts).resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return True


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


def product_uses(java: JavaFile, classes: set[str], by_package: dict[str, set[str]]) -> dict[str, int]:
    """Each product class the file uses, mapped to the first line that shows it."""
    uses: dict[str, int] = {}

    def use(qualified_name: str, line: int) -> None:
        uses[qualified_name] = min(line, uses.get(qualified_name, line))

    hidden = ({declaration.name for declaration in java.types}
              | {item.name.rsplit(".", 1)[-1] for item in java.imports if not item.is_wildcard and not item.is_static})

    def used_names(package: str) -> list[str]:
        return [name for name in by_package.get(package, ()) if name in java.identifiers and name not in hidden]

    longest = max((product.count(".") + 1 for product in classes), default=0)
    for item in java.imports:
        product = _product_prefix(item.name, classes, longest)
        if product is not None:
            use(product, item.line)
        elif item.is_wildcard and not item.is_static:
            for name in used_names(item.name):
                use(f"{item.name}.{name}", item.line)
    for name in used_names(java.package):
        use(f"{java.package}.{name}" if java.package else name, java.identifiers[name])
    for written, line in java.qualified_names.items():
        product = _product_prefix(written, classes, longest, qualified_only=True)
        if product is not None:
            use(product, line)
    return uses


def _product_prefix(name: str, classes: set[str], longest: int, qualified_only: bool = False) -> str | None:
    """The product class that the dotted name is or lies inside of; `longest` is the most parts a
    product class name has, so a long chain is not split further.

    With `qualified_only`, a class of the default package does not count (`order.id` is a variable).
    """
    parts = name.split(".", longest)
    for end in range(2 if qualified_only else 1, min(len(parts), longest) + 1):
        candidate = ".".join(parts[:end])
        if candidate in classes:
            return candidate
    return None
