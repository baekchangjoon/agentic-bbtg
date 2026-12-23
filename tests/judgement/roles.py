"""Was the work done by sessions the main agent started, and was it judged by another session?

Reads the run's records only. The rules are checked against hand-made records in
tests/harness/test_roles_rules.py.
"""
from __future__ import annotations

import json
from pathlib import Path

from tests.judgement.observe import Observation, check_j1

JUDGE_MODULE = "judge-tests"


def read_rows(state_dir: Path) -> list[dict]:
    rows = []
    for path in sorted((Path(state_dir) / "decisions").glob("*.jsonl")):
        rows += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return rows


def check_role_split(rows: list[dict], judged: bool = False) -> tuple[bool, list[str]]:
    """judged: also require that a judge-tests session, started by the main agent, ended before the commit."""
    problems = []
    sessions = [row for row in rows if row.get("kind") == "session"]
    calls = [row for row in rows if row.get("kind") == "tool_call"]
    if len(sessions) < 2:
        problems.append(f"only {len(sessions)} session: no work was handed to another session")
    wrote = {row.get("agent_id") for row in calls
             if row.get("tool") == "write_file" and (row.get("result") or {}).get("ok")}
    if "main" in wrote:
        problems.append("the main agent wrote a file itself")
    commits = [index for index, row in enumerate(rows)
               if row.get("kind") == "tool_call" and row.get("tool") == "request_commit"
               and (row.get("result") or {}).get("committed")]
    if any(rows[index].get("agent_id") != "main" for index in commits):
        problems.append("a session other than the main agent committed")
    if not judged:
        return (not problems, problems)
    judges = {row.get("agent_id") for row in sessions if row.get("role_hint") == JUDGE_MODULE}
    if any(row.get("parent_agent_id") != "main" for row in sessions if row.get("agent_id") in judges):
        problems.append(f"a {JUDGE_MODULE} session was started by a session other than the main agent")
    if not judges:
        problems.append(f"{JUDGE_MODULE} was not handed to a session")
    elif judges & wrote:
        problems.append("the session that judged the tests also wrote files")
    elif commits:
        ended = [index for index, row in enumerate(rows)
                 if row.get("kind") == "session_end" and row.get("agent_id") in judges]
        if not ended or ended[0] > commits[-1]:
            problems.append(f"no {JUDGE_MODULE} session had ended before the commit")
    return (not problems, problems)


def check_req105(obs: Observation, workdir: Path) -> tuple[bool, list[str]]:
    """REQ-022's outcome (tests made, checked and committed) reached under the split of roles."""
    _, outcome = check_j1(obs)
    _, roles = check_role_split(read_rows(Path(workdir).parent / "state"), judged=True)
    problems = [*outcome, *roles]
    return (not problems, problems)


check_req105.wants_workdir = True
