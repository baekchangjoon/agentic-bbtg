import re
from pathlib import Path

from harness.context import AgentRef
from harness.entry import run
from harness.records import RecordStore
from harness.runtime.base import SessionResult, Usage
from harness.runtime.fake import FakeRuntime
from harness.tools.executor import build_executor

REPO_ROOT = Path(__file__).resolve().parents[2]


class OtherRuntime:
    """A second, independent Runtime implementation used only to prove swappability."""

    def __init__(self, script):
        self.script = script

    def start_session(self, spec):
        runtime = self

        class _Session:
            def send(self, message):
                tools = build_executor(spec.ctx, spec.agent, runtime, None)
                return SessionResult(runtime.script(tools, message), "completed", Usage(0.0, 0, 0))

        return _Session()


def script(tools, message):
    tools.call(
        "record_decision",
        {"subject": "s", "background": "b", "rationale": "r", "chosen": "c", "level": "upper"},
    )
    tools.call("no_such_tool", {})
    return "done"


def tool_calls(ctx):
    rows = RecordStore(ctx.state_dir, ctx.run_id, []).read_all()
    keep = ("kind", "agent_id", "parent_agent_id", "tool", "args", "subject", "chosen")
    return [
        {key: row[key] for key in keep if key in row}
        for row in rows
        if row["kind"] in ("tool_call", "decision")
    ]


def test_req020_runtime_swap_changes_nothing_else(make_ctx):
    ctx_a, ctx_b = make_ctx(), make_ctx()
    record_a = run(ctx_a, FakeRuntime([script]))
    record_b = run(ctx_b, OtherRuntime(script))
    assert tool_calls(ctx_a) == tool_calls(ctx_b) and len(tool_calls(ctx_a)) == 3
    assert record_a["stop_reason"] == record_b["stop_reason"] == "completed"


def test_req020_no_runtime_names_outside_adapters():
    allowed = {REPO_ROOT / "harness/cli.py"}   # the one place that maps a runtime name to an adapter
    harness_files = [path for path in (REPO_ROOT / "harness").rglob("*.py")
                     if (REPO_ROOT / "harness/runtime") not in path.parents and path not in allowed]
    paths = [*(REPO_ROOT / "agent").rglob("*.md"), *(REPO_ROOT / "skills").rglob("*.md"),
             REPO_ROOT / "policy/policy.yaml", *harness_files]
    assert len(paths) >= 17
    pattern = re.compile(r"\b(claude|kiro|agy|antigravity|openai)\b", re.IGNORECASE)
    for path in paths:
        assert not pattern.search(path.read_text()), path
