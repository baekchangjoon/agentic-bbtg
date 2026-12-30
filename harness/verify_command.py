"""What the verify command of a commit may not do to its own later evaluation (REQ-146)."""
from __future__ import annotations

import re

COVERAGE_VARIABLE = "BBTG_EVAL_COVERAGE_DIR"
"""The evaluation tool's name for the folder it gives each repetition (evaluator.runs.COVERAGE_VARIABLE)."""

_NAME = rf"(?<![\w$]){COVERAGE_VARIABLE}(?!\w)"
_CHANGES = re.compile(
    # an assignment, unless its value is the variable itself with a default for when it is not given
    rf'{_NAME}\+?=(?!"?\$\{{{COVERAGE_VARIABLE}:?-)'
    rf"|\bunset\b[^;&|\n]*{_NAME}"
    rf"|(?:^|\s)(?:-u|--unset)[\s=]*{COVERAGE_VARIABLE}(?!\w)")


def changes_coverage_folder(command: str) -> bool:
    """True when the text of the command sets or removes the variable that names the coverage folder. The evaluation
    tool runs the committed command again and looks for the coverage files in the folder it gave.

    One look over the raw text, no shell parsing: a comment or a quoted text that holds such an assignment counts
    too. Not seen: a script the command calls that sets the variable, a name put together from parts, `env -i`."""
    return _CHANGES.search(command) is not None
