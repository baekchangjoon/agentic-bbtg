"""What the structure rules share."""
from __future__ import annotations

from pathlib import Path

from evaluator.findings import Finding
from evaluator.java_source import JavaFile, SourceError, parse_java


def file_finding(rule: str, java: JavaFile, message: str) -> Finding:
    """A finding on a whole file, placed on its first top-level class so that an ignore comment above it applies.

    The level is a placeholder; the rule configuration sets it.
    """
    if not java.types:
        return Finding(rule, "block", java.path, 1, message)
    first = java.types[0]
    return Finding(rule, "block", java.path, first.line, message, anchor=(first.first_line, first.line))


def read_superclass(child: JavaFile, name: str, cwd: Path) -> JavaFile | None:
    """The file of the working folder that declares the superclass `name` of a type of `child`: next to
    `child`, or where an import of `child` says it is. None when there is none or it cannot be read."""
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
