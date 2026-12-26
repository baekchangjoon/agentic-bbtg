"""The evaluation result: its JSON frame, the human summary, and the verdict for an exit code."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from evaluator.config import RuleConfig
from evaluator.findings import Finding
from evaluator.runs import RunsResult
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
    runs: RunsResult | None = None,
    coverage: dict | None = None,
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
        "events": {event: {"declared": declared, "executed": runs.executed_events.get(event, 0) if runs else 0}
                   for event, declared in declared_events(selection).items()},
        "runs": runs.runs if runs else [],
        "flaky": runs.flaky if runs else [],
        "set_mismatch": runs.set_mismatch if runs else [],
        "fault": runs.fault if runs else {"ran": False, "reason": "", "failed": []},
        "suspected_defects": runs.suspected_defects if runs else [],
        "suspected_defects_more": runs.suspected_defects_more if runs else 0,
        "coverage": coverage or _coverage(config),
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
    for run in result["runs"]:
        lines.append(f"실행 {run['index']} ({run['kind']}, {run['run_id']}): 종료 코드 {run['exit_code']}, "
                     f"평가 대상 테스트 {run['tests']}개, 건너뜀 {run['skipped']}개, 실패 {len(run['failed'])}개, "
                     f"출력 {run['log']}")
    if result["suspected_defects"]:
        lines.append(_suspected_defects_line(result))
    if result["coverage"]["line_pct"] is not None:
        lines.append(f"줄 커버리지: {result['coverage']['line_pct']:g}% (방식 {result['coverage']['mode']})")
    if result["environment"]["skipped_checks"]:
        lines.append(f"건너뛴 검사: {', '.join(result['environment']['skipped_checks'])}")
    if result["flaky"]:
        lines.append(f"불안정한 테스트: {', '.join(result['flaky'])}")
    if result["fault"]["reason"]:
        lines.append(f"결함 실행: {result['fault']['reason']}")
    for problem in result["problems"]:
        lines.append(f"문제: {problem}")
    return "\n".join(lines)


def _suspected_defects_line(result: dict) -> str:
    """How many marked tests there are and how many of the listed ones failed in the last repeat."""
    repeats = [run["index"] for run in result["runs"] if run["kind"] == "repeat"]
    last = repeats[-1] if repeats else None
    failed_last = sum(1 for item in result["suspected_defects"]
                      if any(run["index"] == last and run["failed"] for run in item["runs"]))
    total = len(result["suspected_defects"]) + result["suspected_defects_more"]
    among = f"목록에 적힌 {len(result['suspected_defects'])}개 가운데 " if result["suspected_defects_more"] else ""
    return (f"표시한 테스트 {total}개(suspected-defect, 실패를 실패로 세지 않고 따로 보고), "
            f"{among}마지막 반복 실행에서 실패한 것 {failed_last}개")


STANDARD_OUTPUT = Path("-")
"""`--json -`: the JSON document goes to standard output, the only thing there; the summary goes to standard error."""


def write_json(path: Path, result: dict) -> None:
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if path == STANDARD_OUTPUT:
        sys.stdout.write(text)
        sys.stdout.flush()
        return
    path.write_text(text, encoding="utf-8")


def print_summary(result: dict, json_path: Path | None) -> None:
    print(render_summary(result), file=sys.stderr if json_path == STANDARD_OUTPUT else sys.stdout)
