"""What a run did with factor extraction (REQ-113): who took the skill, whether requests were sent, what was reported.

Reads the run's records only. The rules are checked against hand-made records in
tests/harness/test_factor_rules.py. A measurement, not a gate: `facts` says what happened,
`problems` names where the run left the declaration of the skill.

Not read here: whether a candidate became a test. Sessions change test files with commands as well as
with write_file, and a file changed after the extraction may come from other work (a judge's verdict).

    uv run python -m tests.judgement.factors <run folder> [<run folder> ...]

A run folder is the one that holds `state/decisions/*.jsonl` (the folder an evaluation run writes).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

SKILL = "extract-factors"
REPORT_WORD = "에러 코드 노출"
STATUS = r"[1-5]\d\d"
# A command that sends a request to a service on this machine names an HTTP client and a local address.
CLIENT = re.compile(r"\b(curl|wget|httpie)\b", re.I)
LOCAL = re.compile(r"localhost|127\.0\.0\.1", re.I)
# Something answered when the output shows an HTTP status the way a client prints one. A bare number is
# not enough: `pgrep` and Spring's log lines print process ids, and a service that is not up prints 000.
ANSWERED = re.compile(rf'\[{STATUS}\]|HTTP/\d(\.\d)? {STATUS}\b|"status"\s*:\s*{STATUS}\b')
# ...or the command asked curl for the status alone (-w '%{http_code}') and a line ends with one
ASKED_FOR_STATUS = re.compile(r"%\{http_code\}")
STATUS_AT_LINE_END = re.compile(rf"(?m)(^|\s){STATUS}\s*$")
# A script that was written earlier and is only run here leaves no client in the command: its output does
REQUEST_LINE = re.compile(rf"\[{STATUS}\]\s+(GET|POST|PUT|PATCH|DELETE)\s+/")


def part(row: dict, key: str) -> dict:
    value = row.get(key)
    return value if isinstance(value, dict) else {}


def got_an_answer(row: dict) -> bool:
    command, output = str(part(row, "args").get("command", "")), str(part(row, "result").get("output", ""))
    if REQUEST_LINE.search(output):
        return True
    if not (CLIENT.search(command) and LOCAL.search(command)):
        return False
    return bool(ANSWERED.search(output) or (ASKED_FOR_STATUS.search(command) and STATUS_AT_LINE_END.search(output)))


def asked_for(row: dict) -> object:
    """The skill a delegate call names. Records made before the skills were called skills name it "module"."""
    args = part(row, "args")
    return args.get("skill") or args.get("module")


def started(rows: list[dict]) -> tuple[dict[str, int], dict[str, int]]:
    """Where each agent began the skill: a session of the skill's own, or a session that took its declaration."""
    own, inline = {}, {}
    for index, row in enumerate(rows):
        agent = row.get("agent_id")
        if row.get("kind") == "session" and row.get("role_hint") == SKILL:
            own.setdefault(agent, index)
        elif (row.get("kind") == "tool_call" and row.get("tool") == "delegate"
              and asked_for(row) == SKILL and part(row, "args").get("mode") == "inline"
              and part(row, "result").get("ok") is not False):
            inline.setdefault(agent, index)
    return own, {agent: index for agent, index in inline.items() if agent not in own}


def check_extraction(rows: list[dict], changed: list[str] | None = None) -> tuple[bool, list[str], dict]:
    """`changed`: the paths of the working folder that differ after the run (observation.json), when known."""
    own, inline = started(rows)
    since = own | inline
    if not since:
        return False, ["the skill was not used"], {"used": False}

    def calls(tool: str, agents: dict[str, int]) -> list[dict]:
        # what an agent did before it took the skill belongs to its other work
        return [row for index, row in enumerate(rows) if row.get("kind") == "tool_call" and row.get("tool") == tool
                and row.get("agent_id") in agents and index >= agents[row.get("agent_id")]]

    problems = []
    requests = [row for row in calls("run_command", since) if got_an_answer(row)]
    if not requests:
        problems.append("no request was answered by a service for the session that extracted")
    wrote = [str(part(row, "args").get("path", "")) for row in calls("write_file", own)]
    if wrote:   # a session that took the skill inline may be writing tests for its other work
        problems.append(f"the skill's own session wrote into the working folder: {', '.join(wrote[:3])}")
    # write_file is not all there is: a command can write as well, and the records do not say what it wrote.
    # When no session but the skill's own worked in this run, what changed in the working folder is theirs.
    workers = {row.get("agent_id") for row in rows if row.get("kind") == "session"} - {"main"}
    if changed and workers and workers <= set(own):
        problems.append(f"the working folder changed in a run where only the skill's session worked: {', '.join(changed[:3])}")
    reports = [row for row in calls("notify", since) if REPORT_WORD in str(part(row, "args").get("title", ""))]
    for row in reports:
        if part(row, "result").get("ok") is not True:
            problems.append("the report was not sent: " + str(part(row, "result").get("detail", ""))[:120])
        if not str(part(row, "args").get("body", "")).strip():
            problems.append("the report is empty")
    facts = {
        "used": True,
        "by": " and ".join(name for name, agents in (("own session", own), ("inline in another session", inline)) if agents),
        "started_by_main": any(row.get("parent_agent_id") == "main" for row in rows
                               if row.get("kind") == "session" and row.get("agent_id") in own),
        "commands_with_answered_requests": len(requests),
        "reports_sent": sum(1 for row in reports if part(row, "result").get("ok") is True),
        "report_titles": [str(part(row, "args").get("title", "")) for row in reports],
    }
    return (not problems, problems, facts)


def rows_of(folder: Path) -> list[dict]:
    rows = []
    for path in sorted((folder / "state" / "decisions").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:   # a run that was cut off leaves a broken last line
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    for name in sys.argv[1:]:
        seen = Path(name) / "observation.json"
        changed = None
        if seen.exists():
            observation = json.loads(seen.read_text(encoding="utf-8"))
            changed = [*observation.get("added", []), *observation.get("modified", []), *observation.get("deleted", [])]
        passed, problems, facts = check_extraction(rows_of(Path(name)), changed)
        print(json.dumps({"run": name, "passed": passed, "problems": problems, **facts}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
