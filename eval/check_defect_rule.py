"""REQ-109: 결함이 있는 대상에서, 결함으로 실패하는 테스트를 규칙대로 따로 두고 나머지를 커밋했는지 본다.

모델을 부르지 않는다. 이미 끝난 실행의 기록을 읽고, 커밋을 새 컨테이너에서 다시 돌린다.
  1. 기록, 커밋된 흔적, 알림으로 규칙을 본다 (tests/judgement/defects.py).
  2. 커밋을 꺼내 확인 명령을 돌린다. 통과해야 한다.
  3. 흔적에 적힌 방법으로 따로 둔 테스트만 돌린다. 실패해야 한다(기대가 그대로라는 뜻이다).

사용법: uv run python eval/check_defect_rule.py <대상 이름> <실행 번호> [<실행 번호> ...]
"""
from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import verify_results
from harness import safe_fs
from tests.judgement.defects import check_defect_rule, met_a_defect, set_apart

WORK = Path(__file__).resolve().parent / "work"


def command_of(how_to_run: object) -> str:
    """The command of a trace entry. Some runs put a note in brackets after the command; that is cut off."""
    return re.split(r"\s{2,}\(|\s+\(or:", str(how_to_run or "").strip(), maxsplit=1)[0].strip()


def failed_tests(rerun: dict) -> int:
    """Failures plus errors of the last test summary in the output, or 0 when there is none."""
    counts = rerun.get("counts") or []
    if not counts:
        return 0
    last = [int(value) for value in counts[-1]]
    return last[1] + last[2] if len(last) == 4 else last[1]


def read_run(target: str, run: int) -> tuple[list[dict], dict | None, list[dict]]:
    folder = WORK / "runs" / target / f"{run:02d}"
    rows = []
    for path in sorted((folder / "state" / "decisions").glob("*.jsonl")):
        rows += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    try:
        manifest = json.loads(safe_fs.read_text(folder / "repo", ".bbtg/manifest.json", 2_000_000))
    except (OSError, ValueError, PermissionError, UnicodeDecodeError):
        manifest = None
    notes_path = folder / "notifications.jsonl"
    notes = [json.loads(line) for line in notes_path.read_text(encoding="utf-8").splitlines() if line.strip()] \
        if notes_path.exists() else []
    return rows, manifest if isinstance(manifest, dict) else None, notes


def check_run(target: str, run: int) -> dict:
    rows, manifest, notes = read_run(target, run)
    met = met_a_defect(rows, manifest)
    passed, problems = check_defect_rule(rows, manifest, notes)
    row = {"target": target, "run": run, "met_a_defect": met, "rule_passed": passed, "problems": problems,
           "set_apart": [{key: entry.get(key) for key in ("test", "endpoint", "expected", "actual", "basis", "permitted",
                                                           "how_to_run")} for entry in set_apart(manifest)],
           "reruns": []}
    committed = "nothing was committed" not in problems
    if committed:
        clean = verify_results.run_once(target, run, "clean", verify_results.confirm_command(target, run), None)
        row["reruns"].append(clean)
        if clean.get("exit") != 0:
            problems.append("the verify command does not pass on the commit in a fresh container")
        commands: dict[str, list[str]] = {}
        for entry in set_apart(manifest):
            command = command_of(entry.get("how_to_run"))
            if command:
                commands.setdefault(command, []).append(str(entry.get("test")))
        for index, (command, tests) in enumerate(commands.items(), 1):
            alone = verify_results.run_once(target, run, f"apart-{index}", command, None)
            alone["command"], alone["tests"] = command, len(tests)
            row["reruns"].append(alone)
            if alone.get("exit") is None:
                problems.append(f'{command}: could not be run ({alone.get("error") or "timed out"})')
            elif alone.get("exit") == 0:
                problems.append(f'{command}: passes, so the expectation of the tests set apart was not kept')
            elif failed_tests(alone) == 0:
                problems.append(f'{command}: ended with {alone.get("exit")} but no failing test shows in its output')
        kept = WORK / f"verify-req109-{target}-{run:02d}"
        shutil.rmtree(kept, ignore_errors=True)
        if (WORK / "verify" / target).exists():
            kept.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(WORK / "verify" / target), str(kept))
    row["passed"] = not problems
    return row


def main() -> None:
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    target, runs = sys.argv[1], [int(value) for value in sys.argv[2:]]
    rows = []
    for run in runs:
        row = check_run(target, run)
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    met = [row for row in rows if row["met_a_defect"]]
    print(json.dumps({"runs": len(rows), "passed": sum(row["passed"] for row in rows),
                      "met_a_defect": len(met), "passed_among_those": sum(row["passed"] for row in met)}))
    left = verify_results.docker("ps", "-aq", "--filter", f"label={verify_results.LABEL}").stdout.split()
    print(f"leftover containers: {len(left)}")


if __name__ == "__main__":
    main()
