"""A rule's finding: one place in one file that breaks one rule."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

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


IGNORE_COMMENT = re.compile(r"//\s*bbtg-eval:ignore\s+(\S+)\s+(\S.*)$")
"""`// bbtg-eval:ignore <rule id> <reason>` at the start of a line comment; without a reason it does not match."""
UNIGNORABLE_RULES = frozenset({"suspected-defect-reason"})
"""Rules whose findings no ignore comment removes: an ignored mark without a reason would hide a failing test."""


def apply_levels(findings: list[Finding], config: RuleConfig) -> list[Finding]:
    """Drops the findings of rules that are off and gives the others the level of the configuration."""
    leveled = []
    for finding in findings:
        level = config.level_of(finding.rule)
        if level != "off":
            leveled.append(replace(finding, level=level))
    return leveled


def apply_ignores(findings: list[Finding], line_comments: dict[str, dict[int, str]]) -> tuple[list[Finding], int]:
    """The findings that no ignore comment covers, and how many were ignored.

    `line_comments` maps a file to its `//` comments by line; only those count, so the same text in a
    string or a block comment does not. A comment covers a finding when it names the finding's rule,
    has a reason, and sits on the finding's line, the line above it, or (for a finding with an anchor)
    from the line above the anchor's first line through the anchor's last line. Findings of
    UNIGNORABLE_RULES are never covered.
    """
    remaining = [finding for finding in findings
                 if not _is_ignored(finding, line_comments.get(finding.file, {}))]
    return remaining, len(findings) - len(remaining)


def _is_ignored(finding: Finding, comments: dict[int, str]) -> bool:
    if finding.rule in UNIGNORABLE_RULES:
        return False
    candidates = {finding.line - 1, finding.line}
    if finding.anchor is not None:
        candidates.update(range(finding.anchor[0] - 1, finding.anchor[1] + 1))
    for number in candidates:
        match = IGNORE_COMMENT.match(comments.get(number, ""))
        if match and match.group(1) == finding.rule and match.group(2).strip():
            return True
    return False


def exit_code_for(findings: list[Finding]) -> int:
    """1 when a blocking finding remains, else 0."""
    return 1 if any(finding.level == "block" for finding in findings) else 0
