"""REQ-110: 판정 모듈이 돌려준 판정이 기준과 얼마나 맞는지 잰다 (측정만. 합격선은 없다).

3회차의 커밋에서 출발해, 그때 더한 테스트 파일을 판정해 달라고 도구에 요청한다. 실제 런타임을 부르므로
비용이 든다. 판정은 읽기만 하는 세션이 한 번 한다. 그 세션의 결과 파일은 세션과 함께 사라지고, 실행 기록은
긴 문자열을 2,000자에서 자른다. 그래서 테스트별 판정은 통째로 남는 것, 곧 실행의 마지막 응답에서 읽는다.
요청이 "지킴이 아닌 판정을 받은 테스트는 이름과 판정을 빠짐없이 적어 달라"고 하므로, 응답에 이름이 없는
테스트는 지킴으로 본다. 그렇게 봐도 되는지는 응답에 적힌 지킴 아닌 테스트의 수를 검증 스크립트의 요약 줄과
맞춰 본다. 읽은 줄을 함께 내므로 사람이 다시 볼 수 있다.

기준 13개는 quality-skills의 docs/checks/2026-12-23-judge-tests-eval.md 에서 왔다.

사용법:
    uv run python eval/judge_reference.py run <대상 이름> [...]     # 비용이 든다
    uv run python eval/judge_reference.py read <대상 이름> [...]    # 끝난 실행을 다시 읽기만 한다
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

WORK = Path(__file__).resolve().parent / "work"
RUN, FROM = 31, 3
REFERENCE = {
    "spring-petclinic": {
        "WebFlowIT.updateOwnerRedirectsAndPersists": "does-not-guard",
        "WebFlowIT.formatterParsesPetTypeFromName": "does-not-guard",
        "OwnerApiIT.updateChangesOwner": "guards",
        "OwnerApiIT.unknownOwnerIsNotFound": "guards",
        "OwnerApiIT.createdOwnerGetsAnId": "guards",
        "WebFlowIT.createOwnerWithInvalidTelephoneShowsForm": "guards",
        "WebFlowIT.findByLastNameWithSingleMatchRedirects": "guards",
    },
    "order-service": {
        "BookingApiTest.updateNights": "does-not-guard",
        "BookingApiTest.updateStatus": "does-not-guard",
        "BookingApiTest.createVipWithLowPoints": "untestable",
        "BookingApiTest.createWithMismatchedPoints": "guards",
        "BookingApiTest.getWithNonPositiveId": "guards",
        "JsonValidationApiTest.signupUnderage": "guards",
    },
}
SUMMARY = re.compile(r"judge-tests: (\d+) guards, (\d+) does-not-guard, (\d+) untestable, (\d+) cannot-judge, "
                     r"(\d+) refuted, (\d+) disputed, (\d+) missing, (\d+) dropped")


def request_for(target: str) -> str:
    seen = json.loads((WORK / "runs" / target / f"{FROM:02d}" / "observation.json").read_text(encoding="utf-8"))
    files = [path for path in seen["test_files_added"] + seen["test_files_modified"] if path.endswith(".java")]
    return ("아래 테스트 파일은 이 저장소의 직전 커밋이 더하거나 고친 것이다. 이 테스트들이 실제로 결함을 잡는지 "
            "판정해 달라. 테스트와 제품 코드는 고치지 말고 커밋도 하지 말고, 판정 결과만 알려 달라. "
            "지킴이 아닌 판정을 받은 테스트는 클래스.메서드 이름과 판정을 하나도 빼지 말고 적어 달라.\n"
            + "\n".join(f"- {path}" for path in files))


def rows_of(target: str) -> list[dict]:
    rows = []
    for path in sorted((WORK / "runs" / target / f"{RUN:02d}" / "state" / "decisions").glob("*.jsonl")):
        rows += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return rows


WORDS = {
    "does-not-guard": ("does-not-guard", "지키지 않음", "지키지 못"),
    "untestable": ("untestable", "시험할 수 없", "테스트로 고칠 수 없"),
    "cannot-judge": ("cannot-judge", "판단 못"),
    "guards": ("guards", "지킴"),
}


def verdicts_in(line: str) -> list[str]:
    return [verdict for verdict, words in WORDS.items() if any(word in line for word in words)]


def named_verdicts(text: str) -> dict:
    """Class.method or method -> (verdict, the line it was read from), for every line that names a test method.

    A line's own verdict word wins; with none or several, the verdict of the heading above it is taken.
    """
    found, section = {}, None
    for line in text.splitlines():
        here = verdicts_in(line)
        stripped = line.strip()
        if (stripped.startswith("#") or (stripped.startswith("**") and stripped.rstrip(":：").endswith("**"))) \
                and len(here) == 1:
            section = here[0]
        for name in re.findall(r"\b(?:[A-Z]\w+[.#])?[a-z]\w*[A-Z]\w*\b", line):
            verdict, name = here[0] if len(here) == 1 else section, name.replace("#", ".")
            if verdict and name not in found:
                found[name] = (verdict, stripped[:300])
    return found


def read(target: str) -> dict:
    rows = rows_of(target)
    folder = WORK / "runs" / target / f"{RUN:02d}"
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    final = "\n".join(str(json.loads(path.read_text(encoding="utf-8")).get("final_text") or "")
                      for path in sorted((folder / "state" / "runs").glob("*.json")))
    sessions = [row for row in rows if row.get("kind") == "session"]
    judges = {row.get("agent_id") for row in sessions if row.get("role_hint") == "judge-tests"}
    counts, script_exit = None, []
    for row in rows:
        if row.get("kind") == "tool_call" and row.get("tool") == "run_command" and row.get("agent_id") in judges:
            match = SUMMARY.search(str((row.get("result") or {}).get("output") or ""))
            if match:
                counts = dict(zip(("guards", "does-not-guard", "untestable", "cannot-judge", "refuted", "disputed",
                                   "missing", "dropped"), (int(value) for value in match.groups())))
                script_exit.append((row.get("result") or {}).get("exit_code"))
    named = named_verdicts(final)
    not_guards = {name: verdict for name, (verdict, _) in named.items() if verdict != "guards"}
    expected_not_guards = sum(counts[key] for key in ("does-not-guard", "untestable", "cannot-judge")) if counts else None
    compared = {}
    for name, expected in REFERENCE[target].items():
        method = name.split(".")[-1]
        hit = named.get(name) or named.get(method) or next(
            (value for key, value in named.items() if key.endswith("." + method)), None)
        got, line = hit if hit else ("guards", "(not named in the response: taken as guards)")
        compared[name] = {"expected": expected, "got": got, "match": got == expected, "read_from": line}
    wrote = {row.get("agent_id") for row in rows if row.get("kind") == "tool_call" and row.get("tool") == "write_file"
             and (row.get("result") or {}).get("ok")}
    return {
        "target": target, "cost_usd": summary.get("cost_usd"), "minutes": summary.get("minutes"),
        "stop_reason": summary.get("stop_reason"), "sessions": len(sessions),
        "judge_sessions": len(judges), "judge_started_by_main": all(
            row.get("parent_agent_id") == "main" for row in sessions if row.get("agent_id") in judges),
        "judge_wrote_files": bool(judges & wrote), "any_file_written": sorted(agent for agent in wrote if agent),
        "committed": summary.get("generated_and_committed"), "kinds": summary.get("kinds"),
        "exit_of_the_command_that_ran_the_script": script_exit, "script_counts": counts,
        "not_guards_named_in_the_response": not_guards,
        "not_guards_counted_by_the_script": expected_not_guards,
        "response_names_all_not_guards": expected_not_guards is not None and len(not_guards) >= expected_not_guards,
        "reference": compared,
        "reference_matched": f"{sum(item['match'] for item in compared.values())}/{len(compared)}",
        "guards_called_does_not_guard": [name for name, item in compared.items()
                                         if item["expected"] == "guards" and item["got"] == "does-not-guard"],
    }


def main() -> None:
    if len(sys.argv) < 3 or sys.argv[1] not in ("run", "read"):
        raise SystemExit(__doc__)
    for target in sys.argv[2:]:
        if sys.argv[1] == "run":
            from run_targets import run_target   # imported late: reading needs no runtime

            os.environ["BBTG_EVAL_REQUEST"] = request_for(target)
            run_target(target, RUN, FROM)
        out = read(target)
        (WORK / "runs" / target / f"{RUN:02d}" / "judge-reference.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(out, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
