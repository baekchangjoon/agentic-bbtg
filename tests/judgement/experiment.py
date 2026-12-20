"""Measures what changes when lower-action declarations reach the agent in a different way.

Variants (policy agent.module_exposure): delegate (baseline), skill_tool, native_skill, preload.
For each run it records: whether the acceptance check passed, how many declarations the agent
loaded and which, a few signs of test quality, cost and time.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from tests.judgement import observe as rules
from tests.judgement.observe import Observation

CONTEXTS = {
    # key: (title, baseline folder, base, patch, request, check)
    "j1": ("J1 새 변경", "req022-j1", "baseline", None, "j1", rules.check_j1),
    "j3": ("J3 대상 추가", "req024-j3", "with-tests", "j3-add-endpoint", "j3", rules.check_j3),
    "j4a": ("J4a 계약 변경", "req025-j4a", "with-tests", "j4a-contract-change", "j4a", rules.check_j4a),
    "j4b": ("J4b 서비스 결함", "req026-j4b", "with-tests", "j4b-defect", "j4b", rules.check_j4b),
    "j5": ("J5 대상 삭제", "req027-j5", "with-tests", "j5-remove-endpoint", "j5", rules.check_j5),
}
VARIANTS = {
    "delegate": "기준 (delegate 도구)",
    "skill_tool": "S2 (load_skill 도구)",
    "native_skill": "S1 (런타임 스킬)",
    "preload": "S3 (본문 미리 제공)",
}
LOAD_TOOLS = {"delegate": "delegate", "skill_tool": "load_skill", "native_skill": "Skill"}


def loaded(variant: str, rows: list[dict]) -> list[str]:
    """Names of the declarations the agent fetched in this run (not applicable to preload)."""
    tool = LOAD_TOOLS.get(variant)
    names = []
    for row in rows:
        if row.get("kind") != "tool_call" or row.get("tool") != tool:
            continue
        args = row.get("args") or {}
        name = args.get("module") or args.get("name") or args.get("skill") or "(이름 없음)"
        names.append(str(name).split(":")[-1])
    return names


def quality(obs: Observation) -> dict:
    """Signs in the added test lines of rules that only the declarations state."""
    lines = obs.test_lines_added
    return {
        "tests": sum(1 for line in lines if "@Test" in line),
        "body_checks": sum(1 for line in lines if ".body(" in line),
        "stub_verified": any(re.search(r"\bverify\(", line) for line in lines),
        "db_checked": any(re.search(r"(?i)\bselect\b", line) for line in lines),
    }


def measure(variant: str, context: str, folder: Path) -> dict | None:
    """One run's measurements, read back from its folder."""
    observation = folder / "observation.json"
    decisions = sorted((folder / "state" / "decisions").glob("*.jsonl"))
    runs = sorted((folder / "state" / "runs").glob("*.json"))
    if not observation.exists() or not decisions or not runs:
        return None
    obs = Observation(**json.loads(observation.read_text()))
    rows = [json.loads(line) for line in decisions[0].read_text().splitlines() if line.strip()]
    record = json.loads(runs[0].read_text())
    passed, problems = CONTEXTS[context][5](obs)
    seconds = None
    if record.get("started_at") and record.get("ended_at"):
        from datetime import datetime

        seconds = (datetime.fromisoformat(record["ended_at"]) - datetime.fromisoformat(record["started_at"])).total_seconds()
    return {
        "variant": variant, "context": context, "passed": passed, "problems": problems,
        "loaded": loaded(variant, rows), "sessions": obs.sessions,
        "lower_decisions": sum(1 for row in rows if row.get("kind") == "decision" and row.get("level") == "lower"),
        "tool_calls": sum(1 for row in rows if row.get("kind") == "tool_call"),
        "cost_usd": obs.cost_usd, "seconds": seconds, "stop_reason": obs.stop_reason, **quality(obs),
    }


def run_folder(work: Path, variant: str, context: str, iteration: int) -> Path:
    if variant == "delegate":   # the baseline was measured by the context tests
        return work / CONTEXTS[context][1] / f"{iteration:02d}"
    return work / f"exp-{variant}-{context}" / f"{iteration:02d}"


def collect(work: Path, repeat: int, baseline_repeat: int = 5) -> list[dict]:
    rows = []
    for variant in VARIANTS:
        for context in CONTEXTS:
            for iteration in range(1, (baseline_repeat if variant == "delegate" else repeat) + 1):
                row = measure(variant, context, run_folder(work, variant, context, iteration))
                if row:
                    rows.append(row)
    return rows


def _mean(values: list) -> float:
    values = [value for value in values if value is not None]
    return sum(values) / len(values) if values else 0.0


def report(rows: list[dict]) -> str:
    lines = ["# 하위 행위 선언을 주는 방식 비교", "",
             "`tests/judgement/experiment.py`가 실행 폴더를 읽어 만든다.", "",
             "## 변형별 합계", "",
             "| 변형 | 실행 | 합격 | 선언을 불러온 실행 | 실행당 불러온 수 | 하위 판단 | 평균 비용(달러) | 평균 시간(초) |",
             "|---|---|---|---|---|---|---|---|"]
    for variant, title in VARIANTS.items():
        mine = [row for row in rows if row["variant"] == variant]
        if not mine:
            continue
        if variant == "preload":
            used, per_run = "해당 없음", "해당 없음"
        else:
            used = f"{sum(1 for row in mine if row['loaded'])} / {len(mine)}"
            per_run = f"{_mean([len(row['loaded']) for row in mine]):.1f}"
        lines.append(f"| {title} | {len(mine)} | {sum(1 for row in mine if row['passed'])} | {used} | {per_run} | "
                     f"{sum(row['lower_decisions'] for row in mine)} | {_mean([row['cost_usd'] for row in mine]):.2f} | "
                     f"{_mean([row['seconds'] for row in mine]):.0f} |")
    lines += ["", "## 맥락별", "",
              "| 맥락 | 변형 | 합격 / 실행 | 불러온 선언 (횟수) | 평균 비용(달러) |", "|---|---|---|---|---|"]
    for context, spec in CONTEXTS.items():
        for variant, title in VARIANTS.items():
            mine = [row for row in rows if row["variant"] == variant and row["context"] == context]
            if not mine:
                continue
            counts: dict[str, int] = {}
            for row in mine:
                for name in row["loaded"]:
                    counts[name] = counts.get(name, 0) + 1
            names = ", ".join(f"{name} ({count})" for name, count in sorted(counts.items(), key=lambda kv: -kv[1]))
            names = "해당 없음" if variant == "preload" else (names or "없음")
            lines.append(f"| {spec[0]} | {title} | {sum(1 for row in mine if row['passed'])} / {len(mine)} | {names} | "
                         f"{_mean([row['cost_usd'] for row in mine]):.2f} |")
    lines += ["", "## 만든 테스트의 모습 (J1 새 변경)", "",
              "| 변형 | 실행 | 평균 테스트 수 | 평균 응답 내용 검증 줄 수 | 대역 호출을 검증한 실행 | DB 결과를 조회한 실행 |",
              "|---|---|---|---|---|---|"]
    for variant, title in VARIANTS.items():
        mine = [row for row in rows if row["variant"] == variant and row["context"] == "j1"]
        if not mine:
            continue
        lines.append(f"| {title} | {len(mine)} | {_mean([row['tests'] for row in mine]):.1f} | "
                     f"{_mean([row['body_checks'] for row in mine]):.1f} | "
                     f"{sum(1 for row in mine if row['stub_verified'])} / {len(mine)} | "
                     f"{sum(1 for row in mine if row['db_checked'])} / {len(mine)} |")
    failures = [row for row in rows if not row["passed"]]
    if failures:
        lines += ["", "## 불합격한 실행", ""]
        lines += [f"- {VARIANTS[row['variant']]}, {CONTEXTS[row['context']][0]}: {'; '.join(row['problems'])} "
                  f"(종료 사유 {row['stop_reason']})" for row in failures]
    return "\n".join(lines) + "\n"
