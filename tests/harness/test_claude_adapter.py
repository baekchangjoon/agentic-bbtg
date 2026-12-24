import json
import os
import sys
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from harness.context import AgentRef, MAIN_AGENT
from harness.records import RecordStore
from harness.runtime.base import SessionSpec
from harness.runtime.claude_cli import ClaudeCliRuntime
from harness.tools.specs import TOOL_SPECS
from tests.harness.conftest import REPO_ROOT, write_policy

OK_OUTPUT = json.dumps(
    {"result": "ok", "is_error": False, "total_cost_usd": 0.01,
     "usage": {"input_tokens": 5, "output_tokens": 7}}
)


def make_spec(ctx, agent=MAIN_AGENT):
    return SessionSpec("SYSTEM PROMPT", ctx.workdir, agent, ctx)


def test_claude_command_isolated_from_global_config(make_ctx, project_root):
    write_policy(project_root, agent={"module_exposure": "delegate"})
    seen = {}

    def runner(argv, env, cwd, stdin):
        config = Path(argv[argv.index("--mcp-config") + 1])
        seen.update(argv=argv, env=env, cwd=cwd, stdin=stdin, config=json.loads(config.read_text()))
        return 0, OK_OUTPUT

    ctx = make_ctx()
    result = ClaudeCliRuntime(model="some-model", runner=runner).start_session(make_spec(ctx)).send("hello")
    argv = seen["argv"]
    assert argv[:2] == ["claude", "-p"] and seen["stdin"] == "hello"
    assert "--strict-mcp-config" in argv and "--no-session-persistence" in argv
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--system-prompt") + 1] == "SYSTEM PROMPT"
    assert argv[argv.index("--model") + 1] == "some-model"
    assert argv[argv.index("--output-format") + 1] == "json"
    allowed = argv[argv.index("--allowedTools") + 1]
    assert set(allowed.split(",")) == {f"mcp__bbtg__{spec.name}" for spec in TOOL_SPECS}
    assert "--max-budget-usd" not in argv
    config_path = Path(argv[argv.index("--mcp-config") + 1])
    home = Path.home()
    assert home / ".claude" not in config_path.parents and ctx.workdir not in config_path.parents
    assert not config_path.exists()
    assert Path(seen["cwd"]) != ctx.workdir and not Path(seen["cwd"]).exists()
    server = seen["config"]["mcpServers"]["bbtg"]
    assert server["args"] == ["-m", "harness.runtime.mcp_server"]
    assert AgentRef.from_json(server["env"]["BBTG_AGENT"]) == MAIN_AGENT
    assert json.loads(server["env"]["BBTG_CTX"])["run_id"] == ctx.run_id
    assert result.final_text == "ok" and result.stop_reason == "completed"
    assert result.usage.cost_usd == 0.01 and result.usage.output_tokens == 7


def test_claude_remaining_budget_is_passed(make_ctx, project_root):
    write_policy(project_root, limits={"max_cost": 2.0})
    ctx = make_ctx()
    store = RecordStore(ctx.state_dir, ctx.run_id, [])
    store.append_session_end(AgentRef("x", "main", 1), {"cost_usd": 0.5}, "completed")
    seen = {}

    def runner(argv, env, cwd, stdin):
        seen["argv"] = argv
        return 0, OK_OUTPUT

    ClaudeCliRuntime(runner=runner).start_session(make_spec(ctx)).send("hello")
    assert float(seen["argv"][seen["argv"].index("--max-budget-usd") + 1]) == 1.5


def test_claude_failure_is_reported_as_error(make_ctx):
    runtime = ClaudeCliRuntime(runner=lambda argv, env, cwd, stdin: (1, "not json at all"))
    result = runtime.start_session(make_spec(make_ctx())).send("hello")
    assert result.stop_reason == "error" and "not json" in result.final_text
    is_error = json.dumps({"result": "over budget", "is_error": True, "subtype": "error_max_budget_usd",
                           "total_cost_usd": 3.0})
    runtime = ClaudeCliRuntime(runner=lambda argv, env, cwd, stdin: (1, is_error))
    result = runtime.start_session(make_spec(make_ctx())).send("hello")
    assert result.stop_reason == "limit:max_cost" and result.usage.cost_usd == 3.0


def _with_server(ctx, body, agent=MAIN_AGENT):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "harness.runtime.mcp_server"],
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT), "BBTG_CTX": ctx.to_json(),
             "BBTG_AGENT": agent.to_json(), "BBTG_RUNTIME": "claude"},
    )

    async def main():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await body(session)

    return anyio.run(main)


def test_mcp_server_lists_all_tools(make_ctx):
    async def body(session):
        return await session.list_tools()

    listed = _with_server(make_ctx(), body)
    assert {tool.name for tool in listed.tools} == {spec.name for spec in TOOL_SPECS}
    by_name = {tool.name: tool for tool in listed.tools}
    assert by_name["run_command"].input_schema["required"] == ["command"]


def test_mcp_server_call_goes_through_executor(make_ctx):
    ctx = make_ctx()

    async def body(session):
        good = await session.call_tool(
            "record_decision",
            {"subject": "s", "background": "b", "rationale": "r", "chosen": "via-mcp"},
        )
        bad = await session.call_tool("write_file", {"path": "../escape.txt", "content": "x"})
        return good, bad

    good, bad = _with_server(ctx, body)
    assert json.loads(good.content[0].text)["ok"] is True
    assert json.loads(bad.content[0].text)["ok"] is False
    rows = RecordStore(ctx.state_dir, ctx.run_id, []).read_all()
    assert [row["chosen"] for row in rows if row["kind"] == "decision"] == ["via-mcp"]
    assert rows[0]["agent_id"] == "main"


def test_session_is_cut_at_the_wall_limit(make_ctx, project_root):
    import subprocess

    from harness.context import MAIN_AGENT
    from harness.records import RecordStore
    from tests.harness.conftest import write_policy

    write_policy(project_root, limits={"max_wall_minutes": 2})
    ctx = make_ctx()
    RecordStore(ctx.state_dir, ctx.run_id, []).append_session(MAIN_AGENT, "main", None)
    seen = {}

    def runner(argv, env, cwd, stdin, timeout=None):
        seen["timeout"] = timeout
        raise subprocess.TimeoutExpired(argv, timeout)

    result = ClaudeCliRuntime(runner=runner).start_session(make_spec(ctx)).send("hello")
    assert 100 <= seen["timeout"] <= 120
    assert result.stop_reason == "limit:max_wall_minutes"


def test_mcp_server_is_told_which_secret_names_it_must_see(make_ctx, project_root, monkeypatch):
    from harness.runtime.mcp_server import missing_secret_names
    from tests.harness.conftest import write_policy

    write_policy(project_root, secrets={"env_names": ["BBTG_TEST_TOKEN", "BBTG_UNSET_TOKEN"]})
    monkeypatch.setenv("BBTG_TEST_TOKEN", "v4lue-of-the-token")
    monkeypatch.delenv("BBTG_UNSET_TOKEN", raising=False)
    ctx = make_ctx()
    session = ClaudeCliRuntime().start_session(make_spec(ctx))
    env = session._mcp_config()["mcpServers"]["bbtg"]["env"]
    assert env["BBTG_SECRET_NAMES"] == "BBTG_TEST_TOKEN"
    assert "v4lue-of-the-token" not in str(env)
    assert missing_secret_names("BBTG_TEST_TOKEN", {"BBTG_TEST_TOKEN": "x"}) == []
    assert missing_secret_names("BBTG_TEST_TOKEN,OTHER", {"OTHER": "y"}) == ["BBTG_TEST_TOKEN"]
    assert missing_secret_names("", {}) == []
