"""Reads sets of judgement runs back from their folders and sums each set up. No model is called.

A set is the folder `repeat` leaves behind: `<work>/<name>/01`, `02`, ... with each run's records,
and next to it `<work>/results/<name>.jsonl` with what the judging rule said of each run.

    uv run python -m tests.judgement.read_runs before=<work>/req105-roles after=<other work>/req105-roles

Prints, per set: how many runs passed, the means, which skills the runs loaded and how, and
every run on its own. Records written before 2026-12-24 name a skill with the argument `module`,
and their manifest names its list of marked tests `set_apart_for_defects`; both names are read.
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from harness import safe_fs
from tests.judgement.defects import marked

SUMMARY = re.compile(r"judge-tests: (\d+) guards, (\d+) does-not-guard, (\d+) untestable, (\d+) cannot-judge")
VERDICTS = ("guards", "does_not_guard", "untestable", "cannot_judge")
JUDGE = "judge-tests"
NAME = re.compile(r"[A-Za-z0-9_.-]+")
MANIFEST, MANIFEST_LIMIT = ".bbtg/manifest.json", 1_000_000
MEANS = ("cost_usd", "minutes", "sessions", "input_tokens", "output_tokens", "tool_calls", "tests", "test_lines",
         "body_checks", "stub_verified", "db_checked", "known_defects", "work_sessions", "judge_sessions",
         "refused_calls")


def skill_of(args: dict) -> str | None:
    """The skill a `delegate` call named, under the argument's present name or its earlier one."""
    name = args.get("skill") or args.get("module")
    return str(name) if name else None


def loads(rows: list[dict]) -> list[tuple[str, str, str]]:
    """(skill, how it was loaded, by whom) for every load of a skill's declaration in a run."""
    found = []
    for row in rows:
        if row.get("kind") != "tool_call":
            continue
        args, who = row.get("args") or {}, "main" if row.get("agent_id") == "main" else "work"
        if row.get("tool") == "delegate" and skill_of(args) and (row.get("result") or {}).get("ok"):
            found.append((skill_of(args), str(args.get("mode")), who))
        elif row.get("tool") == "Skill":   # the runtime's own skill feature
            found.append((str(args.get("skill") or args.get("name") or "?").split(":")[-1], "skill", who))
    return found


def _refused(row: dict) -> bool:
    return (row.get("result") or {}).get("ok") is False


def measure(folder: Path) -> dict | None:
    """One run, read back from its folder. None where the folder holds no finished run."""
    decisions = sorted((folder / "state" / "decisions").glob("*.jsonl"))
    runs = sorted((folder / "state" / "runs").glob("*.json"))
    if not decisions or not runs or not (folder / "observation.json").exists():
        return None
    obs = json.loads((folder / "observation.json").read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in decisions[0].read_text(encoding="utf-8").splitlines() if line.strip()]
    record = json.loads(runs[0].read_text(encoding="utf-8"))
    seconds = (datetime.fromisoformat(record["ended_at"]) - datetime.fromisoformat(record["started_at"])).total_seconds()
    lines = obs.get("test_lines_added") or []
    calls = [row for row in rows if row.get("kind") == "tool_call"]
    sessions = [row for row in rows if row.get("kind") == "session" and row.get("agent_id") != "main"]
    usage = [row.get("usage") or {} for row in rows if row.get("kind") == "session_end"]
    judged = None
    for row in calls:   # the first verdict of the run: what the tests were like before anything was repaired
        match = SUMMARY.search(str((row.get("result") or {}).get("output") or "")) if row.get("tool") == "run_command" else None
        if match and judged is None:
            judged = dict(zip(VERDICTS, map(int, match.groups())))
    try:   # the agent wrote this file: a link or a pipe in its place is not followed
        manifest = json.loads(safe_fs.read_text(folder / "repo", MANIFEST, limit=MANIFEST_LIMIT))
    except (OSError, ValueError):
        manifest = {}
    return {
        "folder": str(folder), "committed": obs.get("committed"), "cost_usd": obs.get("cost_usd"),
        "minutes": round(seconds / 60, 1), "sessions": obs.get("sessions"),
        "input_tokens": sum(int(item.get("input_tokens") or 0) for item in usage),
        "output_tokens": sum(int(item.get("output_tokens") or 0) for item in usage),
        "tool_calls": len(calls),
        "loads": loads(rows),
        "tests": sum(1 for line in lines if "@Test" in line or "@ParameterizedTest" in line),
        "test_lines": len(lines),
        "body_checks": sum(1 for line in lines if ".body(" in line),
        "stub_verified": sum(1 for line in lines if re.search(r"\bverify\(", line)),
        "db_checked": sum(1 for line in lines if re.search(r"(?i)\bselect\b", line)),
        "first_verdict": judged,
        "known_defects": len(marked(manifest)),
        "defect_requests": sum(1 for row in calls if row.get("tool") == "request_action"
                               and (row.get("args") or {}).get("kind") == "report_defect"),
        "main_writes": sum(1 for row in calls if row.get("agent_id") == "main" and row.get("tool") == "write_file"),
        "judge_sessions": sum(1 for row in sessions if row.get("role_hint") == JUDGE),
        "work_sessions": sum(1 for row in sessions if row.get("role_hint") != JUDGE),
        "refused_calls": sum(1 for row in calls if _refused(row)),
        "refusals": Counter(str((row.get("result") or {}).get("error"))[:70] for row in calls if _refused(row)).most_common(6),
        # calls that named a skill with the argument's earlier name
        "old_argument_used": sum(1 for row in calls if row.get("tool") == "delegate" and "module" in (row.get("args") or {})),
    }


def summarize(root: Path) -> dict:
    """One set of runs: the folder that holds 01, 02, ..."""
    runs = [measured for folder in sorted(root.glob("[0-9][0-9]")) if (measured := measure(folder))]
    results = root.parent / "results" / f"{root.name}.jsonl"
    judged = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines() if line.strip()] \
        if results.exists() else []
    per_skill, by_how = Counter(), Counter()
    for one in runs:
        for name in {name for name, _, _ in one["loads"]}:
            per_skill[name] += 1
        for _, how, who in one["loads"]:
            by_how[f"{how} by {who}"] += 1
    return {
        "runs": len(runs), "judged_runs": len(judged), "passed": sum(1 for row in judged if row.get("passed")),
        "problems": [row.get("problems") for row in judged if not row.get("passed")],
        "runs_that_loaded": dict(sorted(per_skill.items())), "loads_by_how": dict(by_how),
        "mean": {key: round(sum(one[key] or 0 for one in runs) / len(runs), 2) for key in MEANS} if runs else {},
        "each": runs,
    }


def named_folders(arguments: list[str]) -> dict[str, Path]:
    """`name=folder` arguments, in the order given. Each folder must hold runs (01, 02, ...)."""
    out = {}
    for argument in arguments:
        name, sep, folder = argument.partition("=")
        if not sep or not folder or not NAME.fullmatch(name):   # the name becomes part of file and container names
            raise SystemExit(f"expected name=folder with a name of letters, digits, '_', '.', '-': got {argument!r}")
        if name in out:
            raise SystemExit(f"the name {name!r} is given twice")
        root = Path(folder).expanduser()
        if not any(root.glob("[0-9][0-9]")):
            raise SystemExit(f"no runs (01, 02, ...) in {root}")
        out[name] = root
    return out


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    print(json.dumps({name: summarize(root) for name, root in named_folders(sys.argv[1:]).items()},
                     ensure_ascii=False, indent=1))
