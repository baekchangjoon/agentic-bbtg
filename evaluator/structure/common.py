"""What the structure rules share."""
from __future__ import annotations

from evaluator.findings import Finding
from evaluator.java_source import JavaFile


def file_finding(rule: str, java: JavaFile, message: str) -> Finding:
    """A finding on a whole file, placed on its first top-level class so that an ignore comment above it applies.

    The level is a placeholder; the rule configuration sets it.
    """
    if not java.types:
        return Finding(rule, "block", java.path, 1, message)
    first = java.types[0]
    return Finding(rule, "block", java.path, first.line, message, anchor=(first.first_line, first.line))
