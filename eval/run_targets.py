"""평가 대상의 출발점 사본마다 도구를 한 번 돌리고, 관측한 것을 실행 폴더에 남긴다.

실제 런타임을 부르므로 실행마다 비용이 든다. 실행은 하나씩 차례로 한다.
eval/work/cache/<대상>/ 이 있으면(eval/prepare_cache.py가 만든다) 컨테이너의 ~/.m2 와 ~/.gradle 에 붙인다.

사용법:
    uv run python eval/run_targets.py <대상 이름> [<대상 이름> ...]

환경 변수:
    BBTG_MODEL        런타임에 넘길 모델 이름
    BBTG_MAX_COST     실행당 비용 상한(달러). 기본 5
    BBTG_MAX_MINUTES  실행당 시간 상한(분). 기본 60
    BBTG_EVAL_RUN     실행 번호. 기본 1 (같은 번호의 폴더가 있으면 건너뛴다)
    BBTG_EVAL_FROM    이어서 돌릴 때, 출발점으로 삼을 앞선 실행의 번호. 그 실행이 커밋한 상태에서 시작한다.
                      비우면 출발점 사본에서 시작한다.
    BBTG_EVAL_REQUEST 에이전트에게 줄 요청. 비우면 "이 저장소의 변경을 봐 달라."
    BBTG_EVAL_MAIN_ROLE  메인 에이전트의 역할. 비우면 정책의 기본값(judge_only). judge_and_work 는 이전 방식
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
from tests.judgement.roles import check_role_split
from tests.judgement.runner import REPO_ROOT, _policy_file, model
from tests.judgement.skill_contexts import checker_calls, gate_results

EVAL_WORK = Path(__file__).resolve().parent / "work"
DEFAULT_REQUEST = "이 저장소의 변경을 봐 달라."


def request_text() -> str:
    return os.environ.get("BBTG_EVAL_REQUEST") or DEFAULT_REQUEST


def cache_mounts(name: str) -> dict | None:
    """The target's own dependency cache (eval/prepare_cache.py), attached where Maven and Gradle look."""
    cache = EVAL_WORK / "cache" / name
    if not (cache / "m2").is_dir() or not (cache / "gradle").is_dir():
        return None
    return {"execution": {"mounts": [{"host": str(cache / "m2"), "container": "/root/.m2"},
                                     {"host": str(cache / "gradle"), "container": "/root/.gradle"}]}}


def policy_overrides(name: str) -> dict:
    """The cache, and the role of the main agent when one is named (BBTG_EVAL_MAIN_ROLE)."""
    overrides = dict(cache_mounts(name) or {})
    role = os.environ.get("BBTG_EVAL_MAIN_ROLE")
    if role:
        overrides["agent"] = {"main_role": role}
    return overrides


def run_target(name: str, iteration: int, start_from: int | None = None) -> dict | None:
    if start_from is None:
        baseline = EVAL_WORK / "baseline" / name
        missing = f"{baseline} is missing: run eval/build_targets.sh first"
    else:   # 앞선 실행이 커밋한 상태. 커밋되지 않은 것은 복제에 따라오지 않는다
        baseline = EVAL_WORK / "runs" / name / f"{start_from:02d}" / "repo"
        missing = f"{baseline} is missing: run #{start_from} of {name} first"
    if not baseline.exists():
        raise FileNotFoundError(missing)
    folder = EVAL_WORK / "runs" / name / f"{iteration:02d}"
    if (folder / "observation.json").exists():
        print(f"{name} #{iteration}: already run, skipped")
        return None
    if folder.exists():
        shutil.rmtree(folder)
    workdir = folder / "repo"
    folder.mkdir(parents=True)
    if start_from is None:
        subprocess.run([*SAFE_GIT, "clone", "-q", str(baseline), str(workdir)], check=True)
        subprocess.run([*SAFE_GIT, "-C", str(workdir), "remote", "remove", "origin"], check=True)
    else:
        # The earlier run's repository was written by an agent: it is cloned inside a container
        # without a network, never by git on the host. The history is kept; it is one of the traces.
        workdir.mkdir()
        cloned = subprocess.run(
            ["docker", "run", "--rm", "--network", "none", "--label", "bbtg-eval-clone=1",
             "-e", "GIT_NO_LAZY_FETCH=1", "-v", f"{baseline.resolve()}:/src:ro", "-v", f"{workdir}:/out",
             "bbtg-sandbox:local", "bash", "-c",
             "git -c safe.directory='*' -c core.hooksPath=/dev/null clone -q --no-hardlinks /src /out"
             " && git -C /out -c safe.directory='*' remote remove origin"],
            capture_output=True, text=True, timeout=300)
        if cloned.returncode != 0:
            raise RuntimeError(f"could not clone run #{start_from}: {cloned.stderr.strip()[-300:]}")
    shutil.rmtree(workdir / ".codegraph", ignore_errors=True)
    with (workdir / ".git/info/exclude").open("a") as handle:
        handle.write(".codegraph/\n")
    head = subprocess.run([*SAFE_GIT, "-C", str(workdir), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    (folder / "start.json").write_text(json.dumps({"before": None, "head": head, "from_run": start_from}))

    run_id = f"eval-{name}-{iteration:02d}-{datetime.now().strftime('%H%M%S')}"
    ctx = RunContext(
        run_id=run_id, workdir=workdir, project_root=REPO_ROOT,
        policy_path=_policy_file(folder, policy_overrides(name)), runtime_name="claude",
        request=request_text(), state_dir=folder / "state",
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
        "target": name, "iteration": iteration, "from_run": start_from, "run_id": run_id, "model": model(),
        "request": request_text(),
        "dependency_cache": cache_mounts(name) is not None,
        "main_role": os.environ.get("BBTG_EVAL_MAIN_ROLE") or "judge_only",
        "role_split_problems": check_role_split(rows)[1],
        "sessions_started": [{"agent": row.get("agent_id"), "parent": row.get("parent_agent_id"),
                              "module": row.get("role_hint")} for row in rows if row.get("kind") == "session"],
        "session_costs": {row.get("agent_id"): (row.get("usage") or {}).get("cost_usd")
                          for row in rows if row.get("kind") == "session_end"},
        "tool_calls_by_agent": {agent: sum(1 for row in rows if row.get("kind") == "tool_call"
                                           and row.get("agent_id") == agent)
                                for agent in sorted({row.get("agent_id") for row in rows
                                                     if row.get("kind") == "tool_call"})},
        "refused_for_role": [f'{row.get("agent_id")}:{row.get("tool")}' for row in rows
                             if row.get("kind") == "tool_call"
                             and "not available to this agent" in str((row.get("result") or {}).get("error", ""))],
        "upper_decisions": [{key: row.get(key) for key in ("subject", "chosen", "rationale")}
                            for row in rows if row.get("kind") == "decision" and row.get("level") == "upper"],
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
    start_from = int(os.environ["BBTG_EVAL_FROM"]) if os.environ.get("BBTG_EVAL_FROM") else None
    for name in names:
        try:
            run_target(name, iteration, start_from)
        except Exception as error:   # one target failing must not stop the others
            print(json.dumps({"target": name, "error": repr(error)}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
