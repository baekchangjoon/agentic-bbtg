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


def superclass_names(child: JavaFile, written: str) -> list[str]:
    """The package-qualified names a superclass written in `child` can stand for, in Java's order: a
    qualified name as written; else the single-type import of that name, and nothing else when there is
    one; else the same package, then the wildcard imports."""
    name = written.split("<")[0].strip()
    if "." in name:
        return [name]
    for imported in child.imports:
        if not imported.is_static and not imported.is_wildcard and imported.name.rsplit(".", 1)[-1] == name:
            return [imported.name]
    names = [f"{child.package}.{name}" if child.package else name]
    names += [f"{imported.name}.{name}" for imported in child.imports
              if imported.is_wildcard and not imported.is_static]
    return names


def read_type_file(child: JavaFile, qualified: str, cwd: Path) -> JavaFile | None:
    """The file `<source root of child>/<qualified name as a path>.java` of the working folder, parsed.
    None when the source root cannot be told from `child`'s package, the file is not there, or it cannot
    be read."""
    folder = Path(child.path).parent
    package, _dot, name = qualified.rpartition(".")
    if package == child.package:
        candidate = folder / f"{name}.java"
    else:
        parts = child.package.split(".") if child.package else []
        if parts and list(folder.parts[-len(parts):]) != parts:
            return None
        root = Path(*folder.parts[:len(folder.parts) - len(parts)]) if parts else folder
        candidate = root / Path(*qualified.split(".")).with_suffix(".java")
    if not (cwd / candidate).is_file():
        return None
    try:
        return parse_java(cwd / candidate, cwd)
    except (SourceError, OSError):
        return None


def read_superclass(child: JavaFile, written: str, cwd: Path) -> JavaFile | None:
    """The file of the working folder that declares the superclass written in `child`, or None."""
    for qualified in superclass_names(child, written):
        found = read_type_file(child, qualified, cwd)
        if found is not None:
            return found
    return None
