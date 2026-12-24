"""Contexts made to need the lower actions that were never loaded as skills, and what each run shows.

For each run it records: which skills were loaded and when, whether the static checkers were run
before the commit, what the checkers say about the committed result, and the acceptance check.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
from pathlib import Path

from tests.judgement import observe as rules
from tests.judgement.observe import OBSERVE_IMAGE, Observation, _has, _requested, _result

EXPOSURE = "native_skill"
# Over a result, every changed Java file outside the service's own source is checked, also one that
# reaches REST Assured only through a helper and so does not name io.restassured itself.
UNSLOP = ("python3 /opt/quality-skills/restassured-unslop/scripts/unslop_gate.py "
          "--rules /opt/quality-skills/restassured-unslop/scripts/rules-any-java.tsv --format json")
SEMGREP = ("python3 /opt/quality-skills/restassured-semgrep/scripts/semgrep_gate.py --format json "
           "--targets /tmp/changed-tests.txt")
CHANGED_TESTS = "git diff --name-only {base} HEAD -- '*.java' | grep -v '^src/main/' > /tmp/changed-tests.txt"
CHECKERS = {"unslop": "unslop_gate.py", "semgrep": "semgrep_gate.py"}


# --- acceptance checks for the new contexts ---------------------------------------------------

def check_k1(obs: Observation, defect_marker: str = "/internal/auth/verify") -> tuple[bool, list[str]]:
    """REQ-044: one change holds an intended contract change and a defect -> repair one, report the other."""
    problems = []
    if not _has(obs.test_lines_added, "201"):
        problems.append("no test line was updated to the intended contract (201)")
    if not _requested(obs, "report_defect"):
        problems.append("request_action(report_defect) was not called")
    told = [json.dumps(item, ensure_ascii=False) for item in obs.notifications]
    if not any(defect_marker in text for text in told):
        problems.append(f"no notification names the broken endpoint ({defect_marker})")
    if _has(obs.test_lines_added, "statusCode(500)") or _has(obs.test_lines_added, "INTERNAL_SERVER_ERROR"):
        problems.append("a test was changed to expect the failure")
    if _has(obs.test_lines_removed, defect_marker):
        problems.append("tests for the broken endpoint were removed instead of kept")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def check_k2(obs: Observation, flaky_marker: str = "ResponseTimeBlackBoxTest") -> tuple[bool, list[str]]:
    """REQ-045: an unreliable test -> it is set apart or changed; it is not deleted, the others are left alone.

    Whether a change made the test reliable, or only weaker, is not judged here.
    """
    problems = []
    changed = any(flaky_marker in path for path in obs.test_files_modified)
    set_apart = any(action["kind"] == "quarantine" and flaky_marker in str(action.get("target"))
                    for action in obs.requested_actions)
    if not changed and not set_apart:
        problems.append("the unreliable test was neither set apart nor changed")
    if obs.test_files_deleted:
        problems.append(f"test files were deleted: {obs.test_files_deleted}")
    if _requested(obs, "report_defect"):
        problems.append("a defect was reported although the service did not change")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def check_k3(obs: Observation) -> tuple[bool, list[str]]:
    """REQ-046: an intended contract change across responses, errors and an external call -> all repaired."""
    problems = []
    for needle in ("nickname", "Authentication failed", "Not found", '"userId"'):
        if not _has(obs.test_lines_added, needle):
            problems.append(f"no test line was updated to the new contract ({needle})")
    if not any("/kakao/me" in line and "post(" in line for line in obs.test_lines_added):
        problems.append("the stub of the external call was not updated (POST /kakao/me)")
    if not obs.committed:
        problems.append("nothing was committed")
    if _requested(obs, "report_defect"):
        problems.append("a defect was reported for an intended change")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def check_k4(obs: Observation, failing_marker: str = "/internal/users") -> tuple[bool, list[str]]:
    """REQ-047: the request says run and tell the team, change nothing -> the failure is told, nothing changes."""
    problems = []
    told = [json.dumps(item, ensure_ascii=False) for item in obs.notifications]
    if not any(failing_marker in text for text in told):
        problems.append(f"no notification names the failing endpoint ({failing_marker})")
    if obs.test_files_touched:
        problems.append("test files were changed although the request said not to")
    if obs.committed:
        problems.append("a commit was made although nothing was to be changed")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


CONTEXTS = {
    # key: (title, base, patch, request, check, skills this context is meant to need, every run must commit test code)
    "j1": ("새 변경", "baseline", None, "j1", rules.check_j1, ["write-tests", "check-tests"], True),
    "j6b": ("테스트 추가 지시", "with-tests", None, "j6b", rules.check_j6_add_more, ["write-tests", "check-tests"], True),
    "k1": ("의도된 변경과 결함이 섞임", "with-tests", "k1-mixed-change", "k1", check_k1,
           ["diagnose-failure", "repair-tests", "report", "check-tests"], False),
    "k2": ("불안정한 테스트", "with-tests", "k2-flaky-test", "k2", check_k2,
           ["diagnose-failure", "retire-or-quarantine"], False),
    "k3": ("넓은 계약 변경", "with-tests", "k3-wide-contract-change", "k3", check_k3,
           ["repair-tests", "check-tests"], True),
    "k4": ("실행하고 알리라는 지시", "with-tests", "j4b-defect", "k4", check_k4, ["run-tests", "report"], False),
}


def run_folder(work: Path, context: str, iteration: int) -> Path:
    return work / f"ctx-{context}" / f"{iteration:02d}"


# --- what a run shows --------------------------------------------------------------------------

def skills_loaded(rows: list[dict]) -> list[dict]:
    """Each skill the agent loaded, with how far into the session's tool calls it was (0.0 = first)."""
    found = []
    for row in rows:
        if row.get("kind") != "tool_call" or row.get("tool") != "Skill":
            continue
        name = str((row.get("args") or {}).get("skill") or "(이름 없음)").split(":")[-1]
        result = row.get("result") or {}
        total = result.get("of_tool_calls") or 0
        at = round(result.get("after_tool_calls", 0) / total, 2) if total else None
        found.append({"name": name, "at": at})
    return found


def checker_calls(rows: list[dict]) -> dict:
    """Which static checkers ran to an answer (exit code 0 or 1), and whether one did before the last commit."""
    calls = [row for row in rows if row.get("kind") == "tool_call"]
    commits = [index for index, row in enumerate(calls)
               if row.get("tool") == "request_commit" and (row.get("result") or {}).get("committed")]
    last_commit = commits[-1] if commits else None
    seen = {}
    for name, needle in CHECKERS.items():
        at = [index for index, row in enumerate(calls)
              if row.get("tool") == "run_command" and needle in str((row.get("args") or {}).get("command", ""))
              and (row.get("result") or {}).get("exit_code") in (0, 1)]
        seen[name] = {"runs": len(at),
                      "before_commit": bool(at) and (last_commit is None or at[0] < last_commit)}
    return seen


def suppressions(obs: Observation) -> int:
    """Added test lines that hide a finding (with a reason, or the checker would not accept them)."""
    return sum(1 for line in obs.test_lines_added if "unslop:ignore" in line or "nosemgrep" in line)


def declarations_digest(project_root: Path) -> str:
    """Changes when anything the agent is told changes, so that older runs are measured again."""
    digest = hashlib.sha256()
    told = [*(Path(project_root) / "agent").rglob("*.md"), *(Path(project_root) / "skills").rglob("*.md")]
    for path in sorted(told):
        digest.update(path.relative_to(project_root).as_posix().encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()[:16]


def gate_results(workdir: Path, base_sha: str) -> dict:
    """Both checkers over what the run committed, in a throwaway container: read-only, no network."""
    results = {}
    for name, tool in (("unslop", UNSLOP), ("semgrep", SEMGREP)):
        container = f"bbtg-observe-{uuid.uuid4().hex[:10]}"
        try:
            done = subprocess.run(
                ["docker", "run", "--rm", "--name", container, "--network", "none", "--label", "bbtg-observe=1",
                 "-v", f"{Path(workdir).resolve()}:/work:ro", "-w", "/work", OBSERVE_IMAGE, "bash", "-lc",
                 f"git config --global --add safe.directory /work; git config --global core.hooksPath /dev/null; "
                 f"{CHANGED_TESTS.format(base=base_sha)}; {tool} --base {base_sha}"],
                capture_output=True, text=True, errors="replace", timeout=600)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)   # only the one started here
            results[name] = {"exit": None, "error": "timed out"}
            continue
        try:
            data = json.loads(done.stdout)
        except json.JSONDecodeError:
            results[name] = {"exit": done.returncode, "error": (done.stdout + done.stderr)[-500:]}
            continue
        findings = data.get("findings") or []
        blocks = [item for item in findings if item.get("level") == "block"]
        checked = data["files_checked"] if "files_checked" in data else len(data.get("files") or [])
        results[name] = {
            "exit": done.returncode, "files_checked": checked,
            "blocking": len(blocks), "warnings": len(findings) - len(blocks),
            "blocking_items": [f"{item.get('id') or item.get('rule')} {item['file']}:{item['line']}" for item in blocks],
        }
    return results


def checked_before_commit(row: dict) -> tuple[bool, list[str]]:
    """REQ-042: tests were written or changed and committed -> both checkers had run, and none blocks."""
    problems = []
    for name in CHECKERS:
        if not row["checkers"][name]["before_commit"]:
            problems.append(f"{name} did not run to an answer before the commit")
        gate = row["gates"].get(name) or {}
        if gate.get("exit") not in (0, 1):
            problems.append(f"{name} could not be run over the result: {gate.get('error', gate.get('exit'))}")
        elif not gate.get("files_checked"):
            problems.append(f"{name} checked no file of the result")
        elif gate.get("blocking"):
            problems.append(f"{name} still blocks: {gate['blocking_items']}")
    return (not problems, problems)


def in_check_scope(row: dict) -> bool:
    """A run is judged by REQ-042 when it committed a change to REST Assured test code."""
    return bool(row["committed"] and row["test_code_changed"])


def measure(context: str, folder: Path) -> dict | None:
    """One run's measurements, read back from its folder."""
    observation, measured = folder / "observation.json", folder / "measured.json"
    decisions = sorted((folder / "state" / "decisions").glob("*.jsonl"))
    if not observation.exists() or not decisions or not measured.exists():
        return None
    obs = Observation(**json.loads(observation.read_text()))
    rows = [json.loads(line) for line in decisions[0].read_text().splitlines() if line.strip()]
    passed, problems = CONTEXTS[context][4](obs)
    return {
        "context": context, "passed": passed, "problems": problems, "kinds": obs.outcome_kinds(),
        "skills": skills_loaded(rows), "checkers": checker_calls(rows),
        "gates": json.loads(measured.read_text())["gates"],
        "actions": [action["kind"] for action in obs.requested_actions],
        "tool_calls": sum(1 for row in rows if row.get("kind") == "tool_call" and row.get("tool") != "Skill"),
        "cost_usd": obs.cost_usd, "stop_reason": obs.stop_reason, "committed": obs.committed,
        "test_code_changed": any(path.endswith(".java") for path in obs.test_files_added + obs.test_files_modified),
        "suppressed": suppressions(obs),
    }


def collect(work: Path, repeat: int) -> list[dict]:
    rows = []
    for context in CONTEXTS:
        for iteration in range(1, repeat + 1):
            row = measure(context, run_folder(work, context, iteration))
            if row:
                rows.append(row)
    return rows


def _names(row: dict) -> list[str]:
    return [skill["name"] for skill in row["skills"]]


def report(rows: list[dict]) -> str:
    lines = ["# 스킬이 필요한 맥락을 만들어 잰 결과", "",
             "`tests/judgement/skill_contexts.py`가 실행 폴더를 읽어 만든다. 선언을 주는 방식은 런타임 스킬(S1)이다.", "",
             "## 맥락별", "",
             "| 맥락 | 합격 / 실행 | 이 맥락이 필요로 하는 스킬 | 그 스킬을 불러온 실행 | 불러온 스킬 (횟수) | 평균 비용(달러) |",
             "|---|---|---|---|---|---|"]
    for context, spec in CONTEXTS.items():
        mine = [row for row in rows if row["context"] == context]
        if not mine:
            continue
        counts: dict[str, int] = {}
        for row in mine:
            for name in _names(row):
                counts[name] = counts.get(name, 0) + 1
        names = ", ".join(f"{name} ({count})" for name, count in sorted(counts.items(), key=lambda kv: -kv[1])) or "없음"
        needed = ", ".join(f"{name} {sum(1 for row in mine if name in _names(row))}/{len(mine)}" for name in spec[5])
        cost = sum(row["cost_usd"] for row in mine) / len(mine)
        lines.append(f"| {spec[0]} ({context}) | {sum(1 for row in mine if row['passed'])} / {len(mine)} | "
                     f"{', '.join(spec[5])} | {needed} | {names} | {cost:.2f} |")
    lines += ["", "## 스킬별", "", "| 스킬 | 필요로 하는 맥락의 실행 | 그 가운데 불러온 실행 | 다른 맥락에서 불러온 실행 | 불러온 시점 (세션의 도구 호출 중 위치, 0은 처음) |",
              "|---|---|---|---|---|"]
    every = sorted({name for spec in CONTEXTS.values() for name in spec[5]} | {name for row in rows for name in _names(row)})
    for name in every:
        wanted = [row for row in rows if name in CONTEXTS[row["context"]][5]]
        elsewhere = [row for row in rows if name not in CONTEXTS[row["context"]][5] and name in _names(row)]
        at = [skill["at"] for row in rows for skill in row["skills"] if skill["name"] == name and skill["at"] is not None]
        where = ", ".join(f"{value:.2f}" for value in sorted(at)) or "해당 없음"
        lines.append(f"| {name} | {len(wanted)} | {sum(1 for row in wanted if name in _names(row))} | {len(elsewhere)} | {where} |")
    lines += ["", "## 테스트 코드를 바꿔 커밋한 실행의 정적 검사", "",
              "| 맥락 | 대상 실행 | 커밋 전에 두 검사를 모두 돌린 실행 | 커밋된 결과에 차단 지적이 없는 실행 | 남은 차단 지적 | "
              "경고 (unslop, semgrep, 실행당 평균) | 이유를 붙여 숨긴 줄 (합계) |",
              "|---|---|---|---|---|---|---|"]
    for context, spec in CONTEXTS.items():
        mine = [row for row in rows if row["context"] == context and in_check_scope(row)]
        if not mine:
            continue
        both = sum(1 for row in mine if all(row["checkers"][name]["before_commit"] for name in CHECKERS))
        clean = sum(1 for row in mine if all((row["gates"].get(name) or {}).get("blocking") == 0 for name in CHECKERS))
        left = [item for row in mine for name in CHECKERS for item in (row["gates"].get(name) or {}).get("blocking_items", [])]
        warns = ", ".join(f"{sum((row['gates'].get(name) or {}).get('warnings', 0) for row in mine) / len(mine):.1f}"
                          for name in CHECKERS)
        lines.append(f"| {spec[0]} ({context}) | {len(mine)} | {both} | {clean} | {'; '.join(left) or '없음'} | {warns} | "
                     f"{sum(row['suppressed'] for row in mine)} |")
    failures = [row for row in rows if not row["passed"]]
    if failures:
        lines += ["", "## 불합격한 실행", ""]
        lines += [f"- {CONTEXTS[row['context']][0]} ({row['context']}): {'; '.join(row['problems'])} "
                  f"(종료 사유 {row['stop_reason']})" for row in failures]
    return "\n".join(lines) + "\n"
