"""What the structure rules share."""
from __future__ import annotations

from pathlib import Path

from evaluator.findings import Finding
from evaluator.java_source import JavaFile, SourceError, parse_java
from evaluator.selection import Selection

MAX_SUPERCLASS_FILES = 8
"""Superclass files read from the working folder for one test file when they are not among the evaluated files."""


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


def superclass_files(java: JavaFile, selection: Selection, cwd: Path) -> list[JavaFile]:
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
            parent = evaluated.get(simple) or read_superclass(child, name, cwd)
            if parent is not None and parent.path not in found and parent.path != java.path:
                found[parent.path] = parent
                pending.append(parent)
    return list(found.values())
