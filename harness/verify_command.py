"""What the verify command of a commit may not do to its own later evaluation (REQ-146)."""
from __future__ import annotations

import re

COVERAGE_VARIABLE = "BBTG_EVAL_COVERAGE_DIR"
"""The evaluation tool's name for the folder it gives each repetition (evaluator.runs.COVERAGE_VARIABLE)."""

_NAME = rf"(?<![\w$])(?<!\$\{{){COVERAGE_VARIABLE}(?!\w)"
# the value of an assignment that keeps what was given: the variable alone, or with a default for when it is not given
_REFERENCE = rf"\\?\$(?:{COVERAGE_VARIABLE}(?!\w)|\{{{COVERAGE_VARIABLE}\}})"
_KEPT = (rf'(?:\\?"{_REFERENCE}\\?"(?=["\'\s;&|)]|$)|{_REFERENCE}(?=["\'\\\s;&|)]|$)'
         rf'|\\?"?\\?\$\{{{COVERAGE_VARIABLE}:?[-=?])')
_ASSIGNED = re.compile(rf"{_NAME}(?:\+=|=(?!{_KEPT}))")
_REMOVED = re.compile(rf"\bunset\b[^;&|\n]*{_NAME}|\benv\b[^;&|\n]*\s(?:-u|--unset)[\s=]*{COVERAGE_VARIABLE}(?!\w)")
_LOOKED_AT_FIRST = re.compile(rf'-[nz]\s+"?\$\{{?{COVERAGE_VARIABLE}(?!\w)')
_COMMENT = re.compile(r"(?:^|(?<=\s))#.*", re.MULTILINE)


def changes_coverage_folder(command: str) -> bool:
    """True when the text of the command sets or removes the variable that names the coverage folder. The evaluation
    tool runs the committed command again and looks for the coverage files in the folder it gave. Handing the variable
    on, or giving a default for when it is not given, changes nothing; a command that asks whether it is given
    (`[ -n "$..." ]`) is taken to do the latter, whatever else it assigns.

    A look over the raw text, no shell parsing: a text that is only printed or searched for (`grep NAME=`) counts too.
    Not seen: a script the command calls that sets the variable, a folder put after the default (`"${NAME:-x}/sub"`),
    a name in quotes or on the next line, an assignment after a ` #` inside quotes, `env -i`, `export -n`."""
    text = _COMMENT.sub("", command)
    if _REMOVED.search(text):
        return True
    return _ASSIGNED.search(text) is not None and _LOOKED_AT_FIRST.search(text) is None
