"""평가 대상의 출발점 사본마다 도구를 한 번 돌리고, 관측한 것을 실행 폴더에 남긴다.

실제 런타임을 부르므로 실행마다 비용이 든다. 실행은 하나씩 차례로 한다.

사용법:
    uv run python eval/run_targets.py <대상 이름> [<대상 이름> ...]

환경 변수:
    BBTG_MODEL        런타임에 넘길 모델 이름
    BBTG_MAX_COST     실행당 비용 상한(달러). 기본 5
    BBTG_MAX_MINUTES  실행당 시간 상한(분). 기본 60
    BBTG_EVAL_RUN     실행 번호. 기본 1 (같은 번호의 폴더가 있으면 건너뛴다)
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from harness.context import RunContext
from harness.entry import run
from harness.records import RecordStore
from harness.runtime.claude_cli import ClaudeCliRuntime
from tests.judgement.observe import SAFE_GIT, check_j1, observe
from tests.judgement.runner import REPO_ROOT, _policy_file, model
from tests.judgement.skill_contexts import checker_calls, gate_results

EVAL_WORK = Path(__file__).resolve().parent / "work"
REQUEST = "이 저장소의 변경을 봐 달라."


def run_target(name: str, iteration: int) -> dict | None:
    baseline = EVAL_WORK / "baseline" / name
    if not baseline.exists():
        raise FileNotFoundError(f"{baseline} is missing: run eval/build_targets.sh first")
    folder = EVAL_WORK / "runs" / name / f"{iteration:02d}"
    if (folder / "observation.json").exists():
        print(f"{name} #{iteration}: already run, skipped")
        return None
    if folder.exists():
        shutil.rmtree(folder)
    workdir = folder / "repo"
    folder.mkdir(parents=True)
    subprocess.run([*SAFE_GIT, "clone", "-q", str(baseline), str(workdir)], check=True)
    subprocess.run([*SAFE_GIT, "-C", str(workdir), "remote", "remove", "origin"], check=True)
    shutil.rmtree(workdir / ".codegraph", ignore_errors=True)
    with (workdir / ".git/info/exclude").open("a") as handle:
        handle.write(".codegraph/\n")
    head = subprocess.run([*SAFE_GIT, "-C", str(workdir), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    (folder / "start.json").write_text(json.dumps({"before": None, "head": head}))

    run_id = f"eval-{name}-{iteration:02d}-{datetime.now().strftime('%H%M%S')}"
    ctx = RunContext(
        run_id=run_id, workdir=workdir, project_root=REPO_ROOT,
        policy_path=_policy_file(folder, None), runtime_name="claude",
        request=REQUEST, state_dir=folder / "state",
        trigger={"kind": "manual", "base": None, "head": head, "pr": None, "repo": None},
    )
    started = datetime.now()
    record = run(ctx, ClaudeCliRuntime(model=model()))
    minutes = (datetime.now() - started).total_seconds() / 60
    rows = RecordStore(ctx.state_dir, run_id, []).read_all()
    obs = observe(workdir, head, record, folder / "notifications.jsonl", rows)
    (folder / "observation.json").write_text(json.dumps(obs.to_dict(), ensure_ascii=False, indent=2))

    passed, problems = check_j1(obs)
    java_added = [path for path in obs.test_files_added if path.endswith(".java")]
    gates = gate_results(workdir, head) if obs.committed and java_added else {}
    summary = {
        "target": name, "iteration": iteration, "run_id": run_id, "model": model(),
        "stop_reason": obs.stop_reason, "cost_usd": obs.cost_usd, "sessions": obs.sessions,
        "minutes": round(minutes, 1), "kinds": obs.outcome_kinds(),
        "generated_and_committed": passed, "problems": problems,
        "test_files_added": len(obs.test_files_added), "java_test_files_added": len(java_added),
        "test_methods_added": sum(1 for line in obs.test_lines_added if line.strip().startswith("@Test")
                                  or line.strip().startswith("@ParameterizedTest")),
        "requested_actions": obs.requested_actions,
        "tool_calls": sum(1 for row in rows if row.get("kind") == "tool_call"),
        "delegated_to": [(row.get("args") or {}).get("module") for row in rows
                         if row.get("kind") == "tool_call" and row.get("tool") == "delegate"],
        "checkers_before_commit": checker_calls(rows), "gates": gates,
    }
    (folder / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps({key: summary[key] for key in ("target", "stop_reason", "cost_usd", "minutes", "kinds",
                                                     "generated_and_committed", "problems", "test_methods_added")},
                     ensure_ascii=False), flush=True)
    return summary


def main() -> None:
    names = sys.argv[1:]
    if not names:
        raise SystemExit(__doc__)
    iteration = int(os.environ.get("BBTG_EVAL_RUN", "1"))
    for name in names:
        try:
            run_target(name, iteration)
        except Exception as error:   # one target failing must not stop the others
            print(json.dumps({"target": name, "error": repr(error)}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
