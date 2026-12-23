"""measure2.py 와 실행 요약이 남긴 것을 커밋 12개에 대해 한 표로 모은다. 모델을 부르지 않는다.

사용법: python3 summarize2.py [--defects]
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SETS = [("1차 대조군", "armA"), ("1차 비교군", "armB"), ("2차 대조군", "r2/armA"), ("2차 비교군", "r2/armB")]
TARGETS = ["error-envelope-service", "spring-petclinic", "order-service"]


def read(path: Path):
    return json.loads(path.read_text()) if path.exists() else None


def caught(row: dict, flaky: set[str]) -> str:
    """A defect is caught when the check fails and a test that does not fail on its own failed."""
    if row.get("error"):
        return "error"
    if row.get("exit") == 0:
        return "missed"
    failed = set(row.get("failed_tests") or [])
    if not failed:
        return "unclear"          # the check failed and no failed test could be read from the output
    return "caught" if failed - flaky else "flaky-only"


def main() -> None:
    detail = "--defects" in sys.argv
    table = []
    by_defect: dict[tuple[str, str], dict[str, str]] = {}
    for label, arm in SETS:
        for target in TARGETS:
            base = ROOT / arm / "eval" / "work"
            summary = read(base / "runs" / target / "01" / "summary.json") or {}
            static = read(base / "m2" / "static" / f"{target}.json") or {}
            cover = read(base / "m2" / "coverage" / f"{target}.json") or {}
            valid = read(base / "m2" / "validity" / f"{target}.json") or {}
            rows = valid.get("rows") or []
            clean = [row for row in rows if row["run"].startswith("clean")]
            flaky = {name for row in clean for name in (row.get("failed_tests") or [])}
            defects = [row for row in rows if not row["run"].startswith("clean")]
            verdicts = Counter(caught(row, flaky) for row in defects)
            for row in defects:
                by_defect.setdefault((target, f'{row["run"]} {row.get("change")}'), {})[label] = caught(row, flaky)
            counted = static.get("counted") or {}
            tools = {name: Counter(item["level"] for item in (static.get(name) or {}).get("findings", []))
                     for name in ("unslop", "semgrep")}
            rules = Counter(f'{name}:{item["rule"]}' for name in ("unslop", "semgrep")
                            for item in (static.get(name) or {}).get("findings", []))
            table.append({
                "set": label, "target": target, "cost": round(summary.get("cost_usd") or 0, 2), "minutes": summary.get("minutes"),
                "methods": counted.get("test_methods"),
                "branch": (cover.get("branch") or {}).get("percent"), "branch_n": cover.get("branch"),
                "line": (cover.get("line") or {}).get("percent"),
                "clean_pass": f'{sum(1 for row in clean if row.get("exit") == 0)}/{len(clean)}' if clean else None,
                "flaky": sorted(flaky),
                "defects": dict(verdicts), "defects_n": len(defects),
                "status_alone": counted.get("methods_checking_status_alone"),
                "checks_per_method": round((counted.get("response_body_or_header_checks", 0) + counted.get("junit_or_assertj_asserts", 0))
                                           / counted["test_methods"], 2) if counted.get("test_methods") else None,
                "no_check": counted.get("methods_with_no_check_of_their_own"),
                "e1": sum(1 for item in (static.get("unslop") or {}).get("findings", []) if item["rule"] == "E1"),
                "ra_status_only": sum(1 for item in (static.get("semgrep") or {}).get("findings", []) if item["rule"] == "ra-status-only"),
                "block": sum(tools[name]["block"] for name in tools), "warn": sum(tools[name]["warn"] for name in tools),
                "top_rules": rules.most_common(5),
            })
    for row in table:
        print(json.dumps(row, ensure_ascii=False))
    if detail:
        for (target, name), marks in sorted(by_defect.items()):
            print(target, "|", name, "|", " ".join(f"{label}={marks.get(label, '-')}" for label, _ in SETS))


if __name__ == "__main__":
    main()
