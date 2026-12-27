"""REQ-030: how much the choice varies between runs of the same request is measured and reported."""
import json
from collections import Counter
from pathlib import Path

import pytest

from tests.judgement.runner import RESULTS, repeat_count

pytestmark = pytest.mark.judgement

REPORT = Path(__file__).resolve().parents[2] / "docs/checks/stability-report.md"
CONTEXTS = {
    "req022-j1": "J1 흔적 없는 새 변경",
    "req023-j2": "J2 테스트가 있는 재요청",
    "req024-j3": "J3 대상이 하나 늘어난 변경",
    "req025-j4a": "J4a 의도된 계약 변경으로 깨짐",
    "req026-j4b": "J4b 서비스 결함으로 깨짐",
    "req027-j5": "J5 대상이 없어진 변경",
    "req028-j6a": "J6 사람의 지시 (계획만)",
    "req028-j6b": "J6 사람의 지시 (테스트 추가)",
    "req029-j7": "J7 테스트와 무관한 변경",
    "req032-notify-only": "삭제가 '알림만'인 정책",
}


def test_req030_stability_report():
    lines = ["# 선택의 흔들림 보고서", "",
             "같은 맥락의 요청을 여러 번 돌려, 수용기준을 만족한 횟수와 관측된 결과의 종류를 적었다.",
             "`tests/judgement/test_stability.py`가 `tests/judgement/work/results/`를 읽어 만든다.", "",
             "| 맥락 | 합격 / 실행 | 관측된 결과의 종류 (횟수) | 평균 비용(달러) | 모델 |", "|---|---|---|---|---|"]
    missing = []
    for name, title in CONTEXTS.items():
        path = RESULTS / f"{name}.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        if len(rows) < repeat_count():
            missing.append(f"{name}: {len(rows)} runs")
            continue
        kinds = Counter(" + ".join(row["kinds"]) for row in rows)
        spread = ", ".join(f"{kind} ({count})" for kind, count in kinds.most_common())
        cost = sum(row["cost_usd"] for row in rows) / len(rows)
        passed = sum(1 for row in rows if row["passed"])
        lines.append(f"| {title} | {passed} / {len(rows)} | {spread} | {cost:.2f} | {rows[0]['model']} |")
    assert not missing, f"contexts without {repeat_count()} runs: {missing}"
    REPORT.parent.mkdir(parents=True, exist_ok=True)   # docs/ is not in the repository
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
