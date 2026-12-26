"""REQ-033: a real-runtime run changes no global runtime configuration and leaves no container."""
import hashlib
import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from harness.context import RunContext
from tests.judgement import budget
from tests.judgement.runner import WORK, run_or_stop
from harness.records import RecordStore
from harness.runtime.claude_cli import ClaudeCliRuntime

REPO_ROOT = Path(__file__).resolve().parents[2]
GLOBAL_FILES = ["settings.json", "settings.local.json", "CLAUDE.md"]


def _fingerprint() -> dict:
    home = Path.home()
    prints = {}
    for name in GLOBAL_FILES:
        path = home / ".claude" / name
        prints[name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
    config = home / ".claude.json"
    if config.exists():
        servers = json.loads(config.read_text()).get("mcpServers")
        prints["mcpServers"] = hashlib.sha256(json.dumps(servers, sort_keys=True).encode()).hexdigest()
    return prints


def _containers(run_id: str) -> list[str]:
    out = subprocess.run(["docker", "ps", "-aq", "--filter", f"label=bbtg-run={run_id}"],
                         capture_output=True, text=True, check=True)
    return out.stdout.split()


@pytest.mark.judgement
def test_req033_no_global_change_no_leak(tmp_path):
    workdir = tmp_path / "repo"
    workdir.mkdir()
    (workdir / "README.md").write_text("# 샘플 서비스\n\n주문을 받아 저장하는 작은 REST 서비스다.\n")
    subprocess.run(["git", "init", "-q", str(workdir)], check=True)
    # A minimal project: this test checks the connection, not the agent declarations.
    project = tmp_path / "project"
    (project / "agent/context").mkdir(parents=True)
    (project / "agent/main.md").write_text("요청받은 일을 주어진 도구로 수행한다. 판단은 record_decision으로 남긴다.\n")
    (project / "agent/context/test-definition.md").write_text(
        (REPO_ROOT / "agent/context/test-definition.md").read_text())
    (project / "agent/context/goal.md").write_text((REPO_ROOT / "agent/context/goal.md").read_text())
    policy = tmp_path / "policy.yaml"
    policy.write_text((REPO_ROOT / "policy/policy.yaml").read_text().replace("max_cost: null", "max_cost: 1.0"))
    run_id = "smoke-" + uuid.uuid4().hex[:6]
    ctx = RunContext(
        run_id=run_id, workdir=workdir, project_root=project, policy_path=policy,
        runtime_name="claude", state_dir=tmp_path / "state" / run_id,
        request=("연결 확인용 요청이다. README.md를 읽고 한 줄로 요약하라. 컨테이너에서 `echo hello`를 "
                 "한 번 실행하라. 그리고 무엇을 했는지 판단을 하나 기록하라. 그 밖의 일은 하지 마라."),
        trigger={"kind": "manual", "base": None, "head": None, "pr": None, "repo": None},
    )
    before = _fingerprint()
    # a paid run like the others: entered in the ledger, refused without BBTG_BUDGET, one at a time
    entry = budget.start(WORK, "req033-hygiene", budget.from_env(), per_run_cap=1.0)
    try:
        record = run_or_stop(ctx, ClaudeCliRuntime(model=os.environ.get("BBTG_MODEL") or None, outermost=True))
        budget.finish(WORK, entry, (record.get("usage") or {}).get("cost_usd"), record.get("stop_reason"))
    finally:
        budget.release(WORK)
    print(json.dumps(record, ensure_ascii=False, indent=2))
    rows = RecordStore(ctx.state_dir, run_id, []).read_all()
    tools = [row["tool"] for row in rows if row["kind"] == "tool_call"]
    print("tools:", tools)
    assert record["stop_reason"] == "completed", record
    assert "read_file" in tools and "run_command" in tools and "record_decision" in tools
    assert any(row["kind"] == "decision" for row in rows)
    assert _fingerprint() == before
    assert _containers(run_id) == []
