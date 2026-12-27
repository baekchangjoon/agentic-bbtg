import json
import os
import sys
from pathlib import Path

import anyio
import pytest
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
    write_policy(project_root, agent={"skill_exposure": "delegate"})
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


# --- fix round 4 of 16c-3: a delegated CLI shares the agent's process group; its own time limit ends only itself ---

DELEGATED_CLI = r'''
import os, subprocess, sys, time
with open(os.path.join(sys.argv[1], str(os.getpid())), "w") as handle:   # its group, before anything else
    handle.write(str(os.getpgrp()))
# its tool server: a child reading a pipe from the CLI, as the real tool server reads the CLI's requests
server = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read(); open(sys.argv[1], 'w').write('eof')",
                           os.path.join(sys.argv[2], "eof")], stdin=subprocess.PIPE)
with open(os.path.join(sys.argv[2], "delegated.tmp"), "w") as handle:
    handle.write(f"{os.getpid()} {server.pid}")
os.rename(os.path.join(sys.argv[2], "delegated.tmp"), os.path.join(sys.argv[2], "delegated"))
time.sleep(300)
'''

# Stands in for the tool server that starts a delegated session: in the agent's group (the test makes that group),
# beside a stand-in for the outer CLI; runs the delegated CLI with the runner a delegated runtime gets, past its time
# limit, then reports whether it and the outer stand-in are still there.
TOOL_SERVER = r'''
import json, os, subprocess, sys
with open(os.path.join(sys.argv[1], str(os.getpid())), "w") as handle:
    handle.write(str(os.getpgrp()))
sys.path.insert(0, sys.argv[3])
from harness.runtime import mcp_server
outer = subprocess.Popen(["sleep", "300"])   # stands in for the outer CLI, in the same group
runtime = mcp_server.make_runtime("claude")
try:
    runtime.runner([sys.executable, sys.argv[4], sys.argv[1], sys.argv[2]], dict(os.environ), sys.argv[2], "",
                   timeout=3.0)
    outcome = "returned"
except subprocess.TimeoutExpired:
    outcome = "timed out"
os.kill(outer.pid, 0)   # raises if the outer stand-in was ended
with open(os.path.join(sys.argv[2], "report.tmp"), "w") as handle:
    json.dump({"outcome": outcome, "outer": outer.pid, "pgid": os.getpgrp()}, handle)
os.rename(os.path.join(sys.argv[2], "report.tmp"), os.path.join(sys.argv[2], "report"))
outer.wait()
'''


def test_req138_a_delegated_cli_shares_the_agent_group_and_its_time_limit_ends_only_its_own_child(tmp_path):
    import signal
    import subprocess
    import time

    groups, out = tmp_path / "groups", tmp_path / "out"
    groups.mkdir()
    out.mkdir()
    delegated_cli = tmp_path / "delegated_cli.py"
    delegated_cli.write_text(DELEGATED_CLI)
    tool_server = tmp_path / "tool_server.py"
    tool_server.write_text(TOOL_SERVER)
    # a session of its own: the test made this group and ends it at the end, whatever happened
    server = subprocess.Popen([sys.executable, str(tool_server), str(groups), str(out), str(REPO_ROOT),
                               str(delegated_cli)], start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while not (out / "report").exists():
            assert server.poll() is None, f"the stand-in tool server ended: {server.returncode}"
            assert time.monotonic() < deadline, "no report from the stand-in tool server"
            time.sleep(0.1)
        report = json.loads((out / "report").read_text())
        delegated, delegated_server = map(int, (out / "delegated").read_text().split())
        groups_seen = {int(path.read_text()) for path in groups.iterdir()}
        assert report["outcome"] == "timed out"
        # the delegated CLI was not given a session of its own: one group, the one the test made
        assert groups_seen == {server.pid} == {report["pgid"]}
        # the delegated CLI is gone; its tool server read the end of its input and ended
        for pid in (delegated, delegated_server):
            deadline = time.monotonic() + 10
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                assert time.monotonic() < deadline, f"process {pid} is still running"
                time.sleep(0.1)
        assert (out / "eof").read_text() == "eof"
        assert server.poll() is None   # the waiting tool server and the outer stand-in were not ended
    finally:
        try:
            os.killpg(server.pid, signal.SIGKILL)   # the group this test created: the stand-ins never left it
        except ProcessLookupError:
            pass
        server.wait()


def test_req138_only_the_owner_of_the_run_gives_the_agent_cli_a_session_of_its_own():
    from harness import cli
    from harness.runtime import claude_cli, mcp_server

    assert cli.make_runtime("claude", None, outermost=True).outermost is True
    assert cli.make_runtime("claude", None, outermost=False).outermost is False
    assert mcp_server.make_runtime("claude").outermost is False
    assert claude_cli.ClaudeCliRuntime().outermost is False   # a runtime made without saying so never leads a session


def _runtime_calls(source: str) -> list[tuple[int, bool]]:
    """Every call of ClaudeCliRuntime in the source, by its bare name or as an attribute (claude_cli.ClaudeCliRuntime),
    with whether it says outermost=True in a way that can be read. **options or a value that is not the constant True
    cannot be read, and counts as not saying it."""
    import ast

    calls = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
        if name != "ClaudeCliRuntime":
            continue
        said = [keyword.value for keyword in node.keywords if keyword.arg == "outermost"]
        unreadable = any(keyword.arg is None for keyword in node.keywords)
        calls.append((node.lineno, not unreadable and len(said) == 1 and isinstance(said[0], ast.Constant)
                      and said[0].value is True))
    return calls


@pytest.mark.parametrize("source, expected", [
    ("ClaudeCliRuntime(model=m, outermost=True)", [(1, True)]),
    ("claude_cli.ClaudeCliRuntime(model=m, outermost=True)", [(1, True)]),
    ("claude_cli.ClaudeCliRuntime(model=m)", [(1, False)]),
    ("ClaudeCliRuntime(**options)", [(1, False)]),
    ("ClaudeCliRuntime(outermost=True, **options)", [(1, False)]),
    ("ClaudeCliRuntime(outermost=flag)", [(1, False)]),
])
def test_the_check_of_the_runners_sees_every_call_and_reads_outermost_or_fails(source, expected):
    assert _runtime_calls(source) == expected


def test_the_judgement_runners_that_own_a_run_start_its_outermost_agent_cli():
    """tests/judgement/*.py call harness.entry.run in their own process: they own the run, as harness.cli.main does,
    and must give its agent CLI the session of its own that ending the agent's group relies on (read, not run)."""
    calls = [(path.name, line, ok) for path in sorted((REPO_ROOT / "tests/judgement").glob("*.py"))
             for line, ok in _runtime_calls(path.read_text(encoding="utf-8"))]
    assert {name for name, _line, _ok in calls} >= {"event_runner.py", "runner.py"}
    assert all(ok for _name, _line, ok in calls), calls


def test_req197_the_checked_adapter_folders_reach_the_tool_server_resolved(make_ctx, tmp_path, monkeypatch):
    (tmp_path / "adapters-a").mkdir()
    (tmp_path / "adapters-b").mkdir()
    (tmp_path / "link-b").symlink_to(tmp_path / "adapters-b")
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", f"{tmp_path / 'adapters-a'}:{tmp_path / 'link-b'}")
    session = ClaudeCliRuntime().start_session(make_spec(make_ctx()))
    env = session._mcp_config()["mcpServers"]["bbtg"]["env"]
    assert env["BBTG_CONTEXT_ADAPTER_PATHS"] == f"{(tmp_path / 'adapters-a').resolve()}:{(tmp_path / 'adapters-b').resolve()}"
    monkeypatch.delenv("BBTG_CONTEXT_ADAPTER_PATHS")
    env = ClaudeCliRuntime().start_session(make_spec(make_ctx()))._mcp_config()["mcpServers"]["bbtg"]["env"]
    assert env["BBTG_CONTEXT_ADAPTER_PATHS"] == ""
