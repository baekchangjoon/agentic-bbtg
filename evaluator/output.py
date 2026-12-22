"""The evaluation result: its JSON frame, the human summary, and the verdict for an exit code."""
from __future__ import annotations

import json
from pathlib import Path

from evaluator.config import RuleConfig
from evaluator.findings import Finding
from evaluator.selection import Selection
from evaluator.structure.event_declared import declared_events

COVERAGE_RULE = "coverage-per-test"
VERDICTS = {0: "met", 1: "unmet", 2: "not_evaluated"}
VERDICT_WORDS = {"met": "충족", "unmet": "미충족", "not_evaluated": "평가하지 못함"}


def build_result(
    *,
    mode: str,
    exit_code: int,
    environment: dict,
    selection: Selection | None,
    config: RuleConfig | None,
    findings: list[Finding],
    problems: list[str],
    ignored: int = 0,
) -> dict:
    tests = [java.path for java in selection.tests] if selection else []
    helpers = [java.path for java in selection.helpers] if selection else []
    return {
        "verdict": VERDICTS[exit_code],
        "exit_code": exit_code,
        "mode": mode,
        "environment": environment,
        "files": {"tests": tests, "helpers": helpers},
        "findings": [finding.to_json() for finding in findings],
        "ignored": ignored,
        "events": {event: {"declared": declared, "executed": 0}
                   for event, declared in declared_events(selection).items()},
        "runs": [],
        "flaky": [],
        "set_mismatch": [],
        "fault": {"ran": False, "reason": "", "failed": []},
        "coverage": _coverage(config),
        "problems": problems,
    }


def _coverage(config: RuleConfig | None) -> dict:
    options = config.options(COVERAGE_RULE) if config else {}
    mode = options.get("mode", "record")
    threshold = options.get("threshold") if mode == "threshold" else None
    return {"mode": mode, "threshold": threshold, "line_pct": None, "cases": {}}


def render_summary(result: dict) -> str:
    verdict = result["verdict"]
    lines = [
        f"판정: {VERDICT_WORDS[verdict]} ({verdict}), 종료 코드 {result['exit_code']}, 방식 {result['mode']}",
        f"테스트 파일 {len(result['files']['tests'])}개, 도우미 파일 {len(result['files']['helpers'])}개",
    ]
    for finding in result["findings"]:
        lines.append(f"[{finding['level']}] {finding['rule']} {finding['file']}:{finding['line']} "
                     f"{finding['message']}")
    for problem in result["problems"]:
        lines.append(f"문제: {problem}")
    return "\n".join(lines)


def write_json(path: Path, result: dict) -> None:
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
