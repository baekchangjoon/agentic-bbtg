"""A rule's finding: one place in one file that breaks one rule."""
from __future__ import annotations

from dataclasses import dataclass

LEVELS = ("block", "warn")


@dataclass(frozen=True)
class Finding:
    rule: str
    level: str
    file: str
    """Relative to the working folder."""
    line: int
    message: str
    anchor: tuple[int, int] | None = None
    """For a finding on a declaration: (its first annotation line, the declaration line)."""

    def __post_init__(self) -> None:
        if self.level not in LEVELS:
            raise ValueError(f"unknown finding level: {self.level}")

    def to_json(self) -> dict:
        return {"rule": self.rule, "level": self.level, "file": self.file,
                "line": self.line, "message": self.message}
