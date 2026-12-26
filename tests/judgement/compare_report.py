"""Pairs the two configurations per target, tests the differences, and checks that nothing is missing.

Reads what compare_arms left (run.json per configuration and target) and what compare_tests kept
(work/compare/<target>/results.jsonl). No model. The committed manifests are read with git in a read-only container.

    uv run python -m tests.judgement.compare_report

The main measure is the share of the places put in that the committed tests caught. Its
denominator is the places that were put in and whose job ended in both configurations, so both
configurations are counted over the same places. A target is left out, with the reason, when a
configuration committed nothing, when its commit does not pass three times with nothing changed,
or when fewer than MIN_SHARED places are left. A job counts by its first row, and a run that did not
end by itself (a limit, a cut, an error) is left out even when it committed. The test is an exact sign-flip test over the
targets, two-sided; with fewer than MIN_PAIRS differences other than zero it is not made.
"""
from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path

from tests.judgement.compare_arms import ARMS, OUT as RUNS, RECORD
from tests.judgement.compare_tests import OUT as MEASURED, kept
from tests.judgement.defects import marked

MIN_SHARED, MIN_PAIRS = 20, 6
UNCHANGED = ("coverage", "plain-1", "plain-2")


def first_rows(rows: list[dict], arm: str) -> dict[str, dict]:
    """The rows of one configuration by job. A job counts by its first row: running it again changes nothing.

    Otherwise a job that did not end, or a commit that failed once with nothing changed, could be
    run again until it looked right, by someone who had seen the result.
    """
    out: dict[str, dict] = {}
    for row in rows:
        if row.get("arm") == arm:
            out.setdefault(row["job"], row)
    return out


def unsound(jobs: dict[str, dict]) -> str | None:
    """Why the commit cannot be used: its verify command must pass three times with nothing changed."""
    for name in UNCHANGED:
        row = jobs.get(name)
        if row is None or "error" in row or row.get("exit") is None:
            return f"{name} was not run to its end"
        if row["exit"] != 0:
            return f"the verify command failed with nothing changed ({name})"
    return None


def ended(jobs: dict[str, dict]) -> dict[str, dict]:
    return {name: row for name, row in jobs.items()
            if name.startswith("site-") and "error" not in row and row.get("exit") is not None}


def ratios(rows: list[dict]) -> dict | str:
    """The share caught by each configuration over the places usable in both, or why the target is left out."""
    jobs = {arm: first_rows(rows, arm) for arm in ARMS}
    for arm in ARMS:
        problem = unsound(jobs[arm])
        if problem:
            return f"{arm}: {problem}"
    usable = {arm: ended(jobs[arm]) for arm in ARMS}
    shared = sorted(set(usable["base"]) & set(usable["goal"]))
    other = [name for name in shared if usable["base"][name].get("defect") != usable["goal"][name].get("defect")]
    if other:   # the same job name must be the same place in both
        return f"the two configurations were measured over different places ({', '.join(other[:3])})"
    if len(shared) < MIN_SHARED:
        return f"{len(shared)} places usable in both configurations, fewer than {MIN_SHARED}"
    out = {"shared": len(shared)}
    for arm in ARMS:
        out[arm] = sum(1 for name in shared if usable[arm][name]["caught"]) / len(shared)
        out[f"{arm}_broke"] = sum(1 for name in shared if not usable[arm][name]["caught"] and usable[arm][name]["exit"] != 0)
    out["diff"] = out["goal"] - out["base"]
    return out


def pairs(names: list[str], measured: dict[str, list[dict]], runs: dict[str, dict]) -> dict:
    """Per target: both shares and their difference, or {"left_out": reason}. No missing value becomes a zero."""
    out = {}
    for name in names:
        reason = None
        for arm in ARMS:
            run = (runs.get(name) or {}).get(arm)
            if not run:
                reason = f"{arm}: no run"
            elif not run.get("committed"):
                reason = f"{arm}: nothing was committed (the run ended with {run.get('stop_reason')})"
            elif run.get("stop_reason") != "completed":   # a limit, a cut, an error: what it committed is not all it would have
                reason = f"{arm}: the run did not end by itself ({run.get('stop_reason')})"
            if reason:
                break
        if not reason:
            found = ratios(measured.get(name) or [])
            reason = found if isinstance(found, str) else None
        out[name] = {"left_out": reason} if reason else found
    return out


def sign_flip_p(diffs: list[float]) -> float | None:
    """Two-sided exact p of the mean difference under flipping each target's sign. None under MIN_PAIRS differences."""
    kept_diffs = [diff for diff in diffs if abs(diff) > 1e-12]
    if len(kept_diffs) < MIN_PAIRS:
        return None
    observed = abs(sum(kept_diffs))
    as_extreme = sum(1 for signs in itertools.product((1, -1), repeat=len(kept_diffs))
                     if abs(sum(sign * diff for sign, diff in zip(signs, kept_diffs))) >= observed - 1e-12)
    return as_extreme / 2 ** len(kept_diffs)


def completeness(fixed: dict, measured: dict[str, list[dict]], runs: dict[str, dict]) -> list[str]:
    """What is missing against the record fixed beforehand. Empty when nothing is."""
    problems = []
    heads = {arm: {run.get("checkout_head") for per_target in runs.values() for one, run in per_target.items() if one == arm}
             for arm in ARMS}
    for arm in ARMS:   # each configuration is one commit, and the base one is the commit fixed beforehand
        if len(heads[arm]) > 1:
            problems.append(f"{arm}: its runs were made from more than one commit ({', '.join(sorted(map(str, heads[arm])))})")
    if fixed.get("base_commit") and any(not str(head).startswith(fixed["base_commit"]) for head in heads["base"]):
        problems.append(f"base: not run from the commit fixed beforehand ({fixed['base_commit']})")
    if heads["base"] & heads["goal"]:
        problems.append("the two configurations were run from the same commit")
    for name in fixed["targets"]:
        wanted = fixed["site_names"][name]
        for arm in ARMS:
            run = (runs.get(name) or {}).get(arm)
            if not run:
                problems.append(f"{name}/{arm}: no run and no reason")
                continue
            if run.get("cost_usd") is None and run.get("stop_reason") != "cut":
                problems.append(f"{name}/{arm}: the run has no cost")
            if fixed.get("image") and run.get("image") != fixed["image"]:
                problems.append(f"{name}/{arm}: ran on another image than the one fixed beforehand")
            if not run.get("committed"):
                continue   # nothing to measure: the pair says why it is left out
            jobs = first_rows(measured.get(name) or [], arm)
            used = [jobs.get(f"site-{index:02d}", {}).get("defect") for index in range(1, len(wanted) + 1)]
            if used != wanted:
                lacking = [f"site-{index:02d}" for index, (got, want) in enumerate(zip(used, wanted), 1) if got != want]
                problems.append(f"{name}/{arm}: places differ from the ones fixed beforehand ({', '.join(lacking[:5])}"
                                f"{' ...' if len(lacking) > 5 else ''})")
            if any(job.startswith("site-") and int(job[5:]) > len(wanted) for job in jobs):
                problems.append(f"{name}/{arm}: more places than were fixed beforehand")
            for job in UNCHANGED:
                if job not in jobs:
                    problems.append(f"{name}/{arm}: {job} was not run")
    return problems


def values(run: dict, rows: list[dict], decisions: list[dict], manifest: object) -> dict:
    """What is written down next to the main measure for one run. None where there is nothing to read."""
    jobs = first_rows(rows, run["arm"])
    coverage = (jobs.get("coverage") or {}).get("coverage") or {}
    branch = coverage.get("branch")
    protection = manifest.get("protection") if isinstance(manifest, dict) else None
    apart = marked(manifest)   # the suspected defects that name a test; known_defects or set_apart_for_defects in records made before
    return {
        "branch_coverage": round(branch["covered"] / branch["total"], 4) if branch and branch.get("total") else None,
        "defect_reports": sum(1 for row in decisions if row.get("kind") == "tool_call" and row.get("tool") == "request_action"
                              and (row.get("args") or {}).get("kind") == "report_defect"),
        "set_apart": len(apart),
        "says_why_it_stopped": bool(isinstance(protection, dict) and protection.get("stopped_because")),
        "final_text_chars": run.get("final_text_chars"), "cost_usd": run.get("cost_usd"), "seconds": run.get("seconds"),
        "sessions": sum(1 for row in decisions if row.get("kind") == "session"),
        "tests_run": (jobs.get("coverage") or {}).get("tests_run"),
    }


def read_values(fixed: dict, measured: dict, runs: dict) -> dict:
    """values() for every run there is. Reads each committed manifest with git in a read-only container."""
    from tests.judgement.expectations import committed_manifest

    out = {}
    for name in fixed["targets"]:
        for arm, run in (runs.get(name) or {}).items():
            folder = RUNS / arm / name / "01"
            decisions = []
            for path in sorted((folder / "state" / "decisions").glob("*.jsonl")):
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        decisions.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
            manifest = committed_manifest(folder / "repo", bool(run.get("committed")))
            out.setdefault(name, {})[arm] = values(run, measured.get(name) or [], decisions, manifest)
    return out


def read(fixed: dict) -> tuple[dict, dict]:
    measured, runs = {}, {}
    for name in fixed["targets"]:
        measured[name] = kept(MEASURED / name / "results.jsonl")
        runs[name] = {}
        for arm in ARMS:
            path = RUNS / arm / name / "01" / "run.json"
            if path.is_file():
                runs[name][arm] = json.loads(path.read_text(encoding="utf-8"))
    return measured, runs


def main() -> None:
    fixed = json.loads(RECORD.read_text(encoding="utf-8"))
    measured, runs = read(fixed)
    paired = pairs(fixed["targets"], measured, runs)
    diffs = [row["diff"] for row in paired.values() if "diff" in row]
    print(json.dumps({"pairs": paired, "differences_other_than_zero": sum(1 for diff in diffs if abs(diff) > 1e-12),
                      "median_difference": sorted(diffs)[len(diffs) // 2] if len(diffs) % 2 else
                      (sum(sorted(diffs)[len(diffs) // 2 - 1:len(diffs) // 2 + 1]) / 2 if diffs else None),
                      "p": sign_flip_p(diffs), "missing": completeness(fixed, measured, runs),
                      "values": read_values(fixed, measured, runs)},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
