"""Reads a recorded command text for the evaluation tool: shared by the grade (event_runner) and the REQ-085 count
(test_event_contexts). Heuristics over the text, not a shell parser."""
from __future__ import annotations

import re
import shlex

EVALUATION_TOOL = "bbtg-eval"

SEPARATORS = {"&&", "||", ";", "|", "("}
WRAPPERS = {"env", "time", "sudo"}
PROGRAM_PREFIXES = (SEPARATORS - {"||"}) | WRAPPERS   # a tool after || is not counted: its left side succeeded
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
NOT_AN_EVALUATION = {"--help", "-h", "--version"}


def split_command(command: str, *, first_line_of_a_heredoc: bool) -> list[str] | None:
    """The words and separators of the command, or None when the text cannot be split (an unclosed quote).

    A newline separates commands; a backslash at the end of a line joins them. With `first_line_of_a_heredoc`, only
    the first line of a command with `<<` is read (the rest is the heredoc's text)."""
    command = command.replace("\\\n", " ")
    if first_line_of_a_heredoc and "<<" in command:
        command = command.split("\n", 1)[0]
    try:
        reader = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
        reader.whitespace_split = True
        return list(reader)
    except ValueError:
        return None


def names_the_tool(word: str) -> bool:
    """True when the word is the evaluation tool's program: its name, or a path that ends in it (not `.bbtg-eval`,
    the tool's folder, and not a longer name such as `x-bbtg-eval.log`)."""
    return word == EVALUATION_TOOL or word.endswith(f"/{EVALUATION_TOOL}")


def runs_evaluation_tool(command: str) -> bool:
    """True when `bbtg-eval` looks like a program of the command (not an argument or part of a name) and is not
    asked only for its help, its version or its rules (REQ-085: was the tool run to evaluate).

    It can undercount: nested shell strings (`bash -c "..."`), wrappers with arguments (`timeout 900 ...`,
    `nohup ...`), text after a heredoc (only the first line of a command with `<<` is read), `if ... then ...`, a text
    that cannot be split. In contrived texts it can overcount: a quoted separator (`echo ';' bbtg-eval full`),
    `env`/`time`/`sudo` or an assignment used as an argument right before the name, a tool after `&&` whose left side
    failed. The figure in the results file is an approximation for a report, not a verdict."""
    tokens = split_command(command, first_line_of_a_heredoc=True)
    if tokens is None:
        return False
    for index, token in enumerate(tokens):
        if not names_the_tool(token):
            continue
        before = tokens[index - 1] if index else None
        if before is not None and before not in PROGRAM_PREFIXES and not ASSIGNMENT.match(before):
            continue
        segment = []
        for following in tokens[index + 1:]:
            if following in SEPARATORS:
                break
            segment.append(following)
        if not NOT_AN_EVALUATION.intersection(segment) and segment[:1] != ["rules"]:
            return True
    return False


def calls_evaluation_tool(command: str) -> bool:
    """True when a verify command may call the evaluation tool (the grade refuses such a run: the verify command must
    be the command that runs the tests).

    Read to fail closed, unlike runs_evaluation_tool: any word of the command that is the tool's program (its name or
    a path ending in it) counts wherever it stands, so that wrappers with arguments (`timeout 900 bbtg-eval`, `nohup`,
    `xargs`), a tool after `||` and a call for help, version or rules count too; a quoted string that holds words
    (`bash -c "bbtg-eval full"`) is read the same way; every line counts, also a heredoc's; a text that cannot be split
    counts when it holds the name at all. So it overcounts a command that only names the program as an argument
    (`which bbtg-eval`); it does not count the tool's folder (`rm -rf .bbtg-eval`) or a longer name."""
    tokens = split_command(command, first_line_of_a_heredoc=False)
    if tokens is None:
        return EVALUATION_TOOL in command
    return any(names_the_tool(token) or (any(space in token for space in " \t\n") and calls_evaluation_tool(token))
               for token in tokens)
