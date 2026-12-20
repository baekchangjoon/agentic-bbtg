"""The agent session of run-declarative against the scripted agent (Task 6).

Offline: no kiro-cli. The agent is ``scripted_agent.py`` behind a shim named
``kiro-cli``. The MCP server it starts is ``STAND_IN_MCP_SERVER`` below, a tiny
stand-in for the guard's MCP proxy (Task 5): it lists the given tool names and
answers every ``tools/call`` with a fixed ``ok``. Task 7 swaps in the real proxy
by building ``profile`` from the real proxy command instead of
:func:`stand_in_proxy_command`.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentic_bbtg.declarative import session
from agentic_bbtg.declarative.session import SessionResult, is_guard_call, run_session
from agentic_bbtg.runners import kiro
from agentic_bbtg.runners.acp import AcpRunner, TrustFlagError

SCRIPTED_AGENT = Path(__file__).with_name("scripted_agent.py")
GUARD_TOOLS = ["facts", "render", "validate"]
PROMPT = "목표: 테스트를 만든다.\n도구를 어떤 순서로 쓸지는 스스로 정하라. {\"not\": \"json\"}"
WAIT = 30.0

# Stand-in for the guard's MCP proxy (Task 5, not written yet). Standard library
# only, newline-delimited JSON-RPC on stdio.
STAND_IN_MCP_SERVER = r'''
import argparse, json, os, sys, time

parser = argparse.ArgumentParser()
parser.add_argument("--names", required=True)
parser.add_argument("--calls", required=True)
parser.add_argument("--pidfile", required=True)
parser.add_argument("--linger", action="store_true")
options = parser.parse_args()
with open(options.pidfile, "w") as pid_file:
    pid_file.write(str(os.getpid()))
tools = [{"name": name, "description": "stand-in " + name,
          "inputSchema": {"type": "object"}} for name in options.names.split(",")]
for line in sys.stdin:
    request = json.loads(line)
    if request.get("id") is None:
        continue
    method, params = request.get("method"), request.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion", "2024-11-05"),
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "bbtg-guard", "version": "stand-in"}}
    elif method == "tools/list":
        result = {"tools": tools}
    elif method == "tools/call":
        with open(options.calls, "a") as calls_file:
            calls_file.write(json.dumps({"name": params.get("name"),
                                         "arguments": params.get("arguments")}) + "\n")
        answer = {"outcome": "ok", "detail": {}, "unmet": []}
        result = {"content": [{"type": "text", "text": json.dumps(answer)}], "isError": False}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}) + "\n")
    sys.stdout.flush()
if options.linger:  # outlives its stdin: only a signal ends it
    time.sleep(600)
'''


def process_gone(pid: int) -> bool:
    """True when ``pid`` is not running (a zombie not yet reaped counts as gone)."""
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    state = out.stdout.strip()
    return not state or state.startswith("Z")


def wait_until(condition, timeout: float = WAIT) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.05)
    return bool(condition())


class Blocks:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def __call__(self, material: dict) -> None:
        self.items.append(material)


class Bench:
    """One scripted agent, one stand-in MCP server, and what they left behind."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.snapshot = tmp_path / "snapshot"
        (self.snapshot / "sub").mkdir(parents=True)
        (self.snapshot / "a.txt").write_text("a")
        self.outside = tmp_path / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("s")
        shim_dir = tmp_path / "shim"
        shim_dir.mkdir()
        self.shim = shim_dir / "kiro-cli"
        self.shim.write_text("#!/bin/sh\n"
                             f'exec {shlex.quote(sys.executable)} '
                             f'{shlex.quote(str(SCRIPTED_AGENT))} "$@"\n')
        self.shim.chmod(0o755)
        self.mcp_script = tmp_path / "stand_in_mcp_server.py"
        self.mcp_script.write_text(STAND_IN_MCP_SERVER)
        self.calls_file = tmp_path / "mcp-calls.jsonl"
        self.mcp_pidfile = tmp_path / "mcp.pid"
        self.script_file = tmp_path / "script.json"
        self.log_file = tmp_path / "agent-log.json"
        self.blocks = Blocks()
        self.metered: list[float] = []

    def stand_in_proxy_command(self, names: list[str], linger: bool = False) -> list[str]:
        command = [sys.executable, str(self.mcp_script), "--names", ",".join(names),
                   "--calls", str(self.calls_file), "--pidfile", str(self.mcp_pidfile)]
        return command + (["--linger"] if linger else [])

    def run(self, script: dict, *, served: list[str] | None = None, linger: bool = False,
            timeout_sec: float = WAIT, **kwargs) -> SessionResult:
        """``served``: the tool names the stand-in server lists (default: the
        guard tools, which the profile always refers to)."""
        self.script_file.write_text(json.dumps(script))
        served = GUARD_TOOLS if served is None else served
        profile = kiro.guard_profile(GUARD_TOOLS, self.stand_in_proxy_command(served, linger))
        env = dict(os.environ, SCRIPTED_AGENT_SCRIPT=str(self.script_file),
                   SCRIPTED_AGENT_LOG=str(self.log_file))
        command = kiro.kiro_command({"command": [str(self.shim), "acp"]},
                                    profile=kiro.GUARD_PROFILE_NAME)
        kwargs.setdefault("guard_tools", GUARD_TOOLS)
        kwargs.setdefault("prompt", PROMPT)
        return run_session(command=command, profile=profile, snapshot_dir=self.snapshot,
                           timeout_sec=timeout_sec, on_block=self.blocks,
                           on_metering=self.metered.append, env=env, **kwargs)

    def agent_log(self) -> dict:
        return json.loads(self.log_file.read_text())

    def mcp_calls(self) -> list[dict]:
        if not self.calls_file.exists():
            return []
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    def pids(self) -> list[int]:
        found = []
        if self.log_file.exists():
            found.append(self.agent_log()["pid"])
        if self.mcp_pidfile.exists():
            found.append(int(self.mcp_pidfile.read_text()))
        return found


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    process_tmp = tmp_path / "process-tmp"
    process_tmp.mkdir()
    monkeypatch.setattr(session.tempfile, "tempdir", str(process_tmp))
    b = Bench(tmp_path)
    try:
        yield b
        # leak gate: every test leaves no agent, no MCP server and no process dir
        assert wait_until(lambda: all(process_gone(pid) for pid in b.pids()), 10.0), \
            f"left running: {[pid for pid in b.pids() if not process_gone(pid)]}"
        assert list(process_tmp.iterdir()) == []
    finally:
        for pid in b.pids():  # only what this test started, by PID
            if not process_gone(pid):
                os.kill(pid, signal.SIGKILL)


CALLS = [{"call": "facts", "args": {"reason": "r", "alternatives": "a"}},
         {"call": "render", "args": {"target": "GET /x", "reason": "r", "alternatives": "a"}},
         {"call": "validate", "args": {"target": "GET /x", "reason": "r", "alternatives": "a"}}]


# -- the six of the plan ---------------------------------------------------------


def test_guard_calls_do_not_end_the_session(bench: Bench):
    result = bench.run({"steps": CALLS})
    assert result.status == "ended", result
    assert result.tool_calls == 3
    assert result.prompts_sent == 1
    assert result.credits == 0.5
    assert bench.metered == [0.5]
    assert bench.blocks.items == []
    assert [c["name"] for c in bench.mcp_calls()] == ["facts", "render", "validate"]
    assert bench.mcp_calls()[0]["arguments"] == {"reason": "r", "alternatives": "a"}
    # the guard's answers reached the agent
    assert all(r["result"]["result"]["isError"] is False for r in bench.agent_log()["mcp_results"])
    assert result.seconds > 0


def test_mode_mismatch_sends_no_prompt(bench: Bench):
    result = bench.run({"mode_id": "kiro_default", "steps": CALLS})
    assert result.status == "profile-mismatch"
    assert result.prompts_sent == 0
    assert "kiro_default" in result.reason and "agentic-bbtg-guard" in result.reason
    assert bench.agent_log()["prompts"] == []
    assert "session/prompt" not in bench.agent_log()["methods"]
    assert bench.mcp_calls() == []
    assert result.credits == 0.0


def test_extra_tool_sends_no_prompt(bench: Bench):
    result = bench.run({"extra_tools": ["shell"], "steps": CALLS})
    assert result.status == "profile-mismatch"
    assert result.prompts_sent == 0
    assert "shell" in result.reason
    assert bench.agent_log()["prompts"] == []
    assert bench.mcp_calls() == []


def test_non_guard_tool_is_a_violation(bench: Bench):
    result = bench.run({"steps": [CALLS[0],
                                  {"acp_tool": {"kind": "execute", "title": "shell"}},
                                  {"hang": True}]})
    assert result.status == "violation", result
    assert "execute" in result.reason
    assert len(bench.blocks.items) == 1
    assert bench.blocks.items[0]["kind"] == "execute"
    assert bench.agent_log()["cancelled"] is True   # the session was cancelled, not left to hang
    assert result.tool_calls == 1
    assert result.prompts_sent == 1


def test_timeout_cancels_and_leaves_no_process(bench: Bench):
    started = time.monotonic()
    result = bench.run({"steps": [CALLS[0], {"hang": True}]}, timeout_sec=2)
    assert result.status == "cancelled", result
    assert "2" in result.reason
    assert 2.0 <= time.monotonic() - started < 2.0 + WAIT
    assert result.prompts_sent == 1
    agent_pid, mcp_pid = bench.pids()
    assert process_gone(agent_pid) and process_gone(mcp_pid)


def test_prompt_has_no_json_suffix(bench: Bench):
    bench.run({"steps": []})
    assert bench.agent_log()["prompts"] == [PROMPT]


# -- beyond the plan's six ----------------------------------------------------------


def test_agent_that_ignores_cancel_is_killed_with_its_mcp_server(bench: Bench):
    """The MCP server is a child of the agent and outlives its own stdin here:
    only the kill of the agent's process group ends it."""
    result = bench.run({"ignore_cancel": True, "steps": [CALLS[0], {"hang": True}]},
                       linger=True, timeout_sec=1.5, cancel_grace_sec=0.5)
    assert result.status == "cancelled"
    assert result.credits is None       # killed before it reported its cost
    assert bench.metered == []
    agent_pid, mcp_pid = bench.pids()
    assert wait_until(lambda: process_gone(agent_pid) and process_gone(mcp_pid), 5.0)


def test_lingering_mcp_server_is_reaped_after_a_normal_end(bench: Bench):
    result = bench.run({"steps": CALLS}, linger=True)
    assert result.status == "ended"
    _agent_pid, mcp_pid = bench.pids()
    assert wait_until(lambda: process_gone(mcp_pid), 5.0)


def test_read_outside_the_snapshot_is_a_violation(bench: Bench):
    result = bench.run({"steps": [{"read": str(bench.outside / "secret.txt")}, {"hang": True}]})
    assert result.status == "violation"
    assert "outside the snapshot" in result.reason
    assert len(bench.blocks.items) == 1 and bench.blocks.items[0]["kind"] == "read"


def test_reads_and_searches_inside_the_snapshot_keep_the_session(bench: Bench):
    steps = [{"read": str(bench.snapshot / "a.txt")} for _ in range(30)]  # no read cap
    # kiro's grep sends max_matches_per_file; the per-prompt runner drops such a
    # turn (SEARCH_KEYS), a session does not.
    steps.append({"search": {"pattern": "x", "path": str(bench.snapshot),
                             "max_matches_per_file": 5, "case_sensitive": False}})
    steps.append(CALLS[0])
    result = bench.run({"steps": steps})
    assert result.status == "ended", (result, bench.blocks.items)
    assert result.tool_calls == 1
    assert bench.blocks.items == []


def test_search_with_an_unknown_key_that_points_outside_is_a_violation(bench: Bench):
    result = bench.run({"steps": [{"search": {"pattern": "x", "path": str(bench.snapshot),
                                              "root_dir": str(bench.outside)}},
                                  {"hang": True}]})
    assert result.status == "violation"
    assert result.reason == "the runtime searched outside the snapshot"
    assert len(bench.blocks.items) == 1 and "root_dir" in bench.blocks.items[0]["reason"]


def test_missing_guard_tool_sends_no_prompt(bench: Bench):
    """The server lists fewer tools than the profile refers to."""
    result = bench.run({"steps": CALLS}, served=["facts", "render"], tools_settle_sec=0.3)
    assert result.status == "profile-mismatch"
    assert result.prompts_sent == 0
    assert "validate" in result.reason and "missing" in result.reason
    assert bench.agent_log()["prompts"] == []


def test_waits_for_the_mcp_server_instead_of_a_fixed_sleep(bench: Bench):
    """The MCP server starts 1 s after session/new: the tool list is asked for
    only once the agent reported it, so the check passes."""
    started = time.monotonic()
    result = bench.run({"mcp_ready_delay": 1.0, "steps": CALLS}, mcp_ready_wait_sec=WAIT)
    assert result.status == "ended", result
    assert result.tool_calls == 3
    assert time.monotonic() - started >= 1.0


def test_no_server_initialized_message_still_compares_the_tool_list(bench: Bench):
    """An agent that never reports the server: the wait is bounded, then the
    tool list decides (here it matches)."""
    result = bench.run({"no_server_initialized": True, "steps": CALLS},
                       mcp_ready_wait_sec=0.5)
    assert result.status == "ended", result


def test_profile_that_disagrees_with_guard_tools_starts_nothing(bench: Bench):
    with pytest.raises(ValueError):
        bench.run({"steps": CALLS}, guard_tools=["facts"])
    assert not bench.log_file.exists()


def test_profile_with_anything_more_is_refused(bench: Bench):
    profile = kiro.guard_profile(GUARD_TOOLS, bench.stand_in_proxy_command(GUARD_TOOLS))
    profile["tools"].append("shell")
    profile["allowedTools"].append("shell")
    command = [str(bench.shim), "acp", "--agent", kiro.GUARD_PROFILE_NAME]
    with pytest.raises(ValueError):
        run_session(command=command, profile=profile, snapshot_dir=bench.snapshot,
                    prompt=PROMPT, guard_tools=GUARD_TOOLS, timeout_sec=WAIT,
                    on_block=bench.blocks)
    assert not bench.log_file.exists()


def test_command_without_the_guard_profile_is_refused(bench: Bench):
    profile = kiro.guard_profile(GUARD_TOOLS, bench.stand_in_proxy_command(GUARD_TOOLS))
    for command in ([str(bench.shim), "acp"],
                    [str(bench.shim), "acp", "--agent", "kiro_default"],
                    [str(bench.shim), "acp", "--agent", kiro.GUARD_PROFILE_NAME,
                     "--trust-all-tools"]):
        with pytest.raises(ValueError):  # TrustFlagError is a ValueError
            run_session(command=command, profile=profile, snapshot_dir=bench.snapshot,
                        prompt=PROMPT, guard_tools=GUARD_TOOLS, timeout_sec=WAIT,
                        on_block=bench.blocks)
    assert not bench.log_file.exists()


# -- guard profile and command ---------------------------------------------------------


def test_guard_profile_shape():
    profile = kiro.guard_profile(["facts", "run"], ["/usr/bin/python3", "/p/mcp_proxy.py",
                                                    "--socket", "/tmp/s/g.sock"])
    tools = ["read", "grep", "glob", "@bbtg-guard/facts", "@bbtg-guard/run"]
    assert profile == {
        "name": "agentic-bbtg-guard",
        "description": profile["description"],
        "tools": tools,
        "allowedTools": tools,
        "mcpServers": {"bbtg-guard": {"command": "/usr/bin/python3",
                                      "args": ["/p/mcp_proxy.py", "--socket", "/tmp/s/g.sock"]}},
        "resources": [],
        "hooks": {},
        "includeMcpJson": False,
    }
    assert kiro.GUARD_PROFILE_NAME == "agentic-bbtg-guard"
    assert kiro.guard_profile_tools(profile) == ["facts", "run"]
    for bad_names in ([], ["a/b"], ["facts", "facts"], ["@x"], "facts"):
        with pytest.raises(ValueError):
            kiro.guard_profile(bad_names, ["python3", "proxy.py"])
    with pytest.raises(ValueError):
        kiro.guard_profile(["facts"], [])


def test_guard_profile_is_written_like_the_runner_profile(tmp_path: Path):
    profile = kiro.guard_profile(["facts"], ["python3", "proxy.py"])
    path = kiro.write_guard_profile(tmp_path, profile)
    assert path == tmp_path / ".kiro" / "agents" / "agentic-bbtg-guard.json"
    assert json.loads(path.read_text()) == profile
    assert (path.stat().st_mode & 0o777) == 0o444
    with pytest.raises(ValueError):
        kiro.write_guard_profile(tmp_path / "x", {**profile, "hooks": {"agentSpawn": []}})
    assert not (tmp_path / "x").exists()


def test_kiro_command_accepts_only_the_guard_profile(tmp_path: Path):
    base = {"command": ["/opt/bin/kiro-cli", "acp"], "model": "auto"}
    command = kiro.kiro_command(base, profile=kiro.GUARD_PROFILE_NAME)
    assert command == ["/opt/bin/kiro-cli", "acp", "--model", "auto",
                       "--agent", "agentic-bbtg-guard"]
    # the guard profile replaces the read-search one, it is not added to it
    assert kiro.kiro_command({**base, "tool_profile": "read-search"},
                             profile=kiro.GUARD_PROFILE_NAME) == command
    assert kiro.kiro_command(base) == ["/opt/bin/kiro-cli", "acp", "--model", "auto"]
    with pytest.raises(TrustFlagError):
        kiro.kiro_command(base, profile="kiro_default")
    with pytest.raises(TrustFlagError):  # a configured --agent stays refused
        kiro.kiro_command({"command": ["kiro-cli", "acp", "--agent", "agentic-bbtg-guard"]})
    # not a tool_profile value, and not a profile the per-prompt runner or the
    # agent container may be given
    assert "guard" not in kiro.TOOL_PROFILES
    from agentic_bbtg.runners.acp import RUNNER_PROFILES
    assert kiro.GUARD_PROFILE_NAME not in RUNNER_PROFILES
    AcpRunner(command, tmp_path, allowed_profile=kiro.GUARD_PROFILE_NAME).close()
    with pytest.raises(TrustFlagError):
        AcpRunner(command, tmp_path)


# -- is_guard_call -------------------------------------------------------------------

ALL_GUARD_TOOLS = ["facts", "probe-sut", "write-spec", "edit-spec", "render", "validate", "run",
                   "defer", "finish"]


@pytest.mark.parametrize("update", [
    {"title": "bbtg-guard/run"},                              # exact title, kind absent
    {"kind": "other", "title": "bbtg-guard/facts"},
    {"kind": "think", "title": "bbtg-guard/facts"},
    {"kind": "some-future-kind", "title": "bbtg-guard/facts"},
    {"kind": None, "title": "  bbtg-guard/probe-sut \n"},      # stripped, then exact
    {"title": "@bbtg-guard/render"},
    {"title": "mcp:bbtg-guard/facts", "rawInput": {"reason": "r"}},
    {"title": "bbtg-guard___validate"},
    {"title": "bbtg-guard__validate"},
    {"title": "bbtg-guard::validate"},
    {"title": "bbtg-guard:validate"},
    {"title": "bbtg-guard.validate"},
    {"title": "Running: @bbtg-guard/facts"},                  # measured: kiro-cli 2.37.1, first notice has no kind
    {"kind": "other", "title": "Running: @bbtg-guard/run"},   # measured: the completed update
    {"title": "x", "_meta": {"serverName": "bbtg-guard", "toolName": "render"}},
    {"title": "x", "server": "bbtg-guard", "tool": "run"},   # the update's own fields
    {"kind": "other", "title": "anything", "_meta": {"mcp_server": "bbtg-guard", "name": "facts"}},
])
def test_is_guard_call_accepts(update: dict):
    assert is_guard_call(update, ALL_GUARD_TOOLS)


@pytest.mark.parametrize("update", [
    {},
    {"kind": "other", "title": "facts"},                      # no server
    {"title": "bbtg-guard"},                                  # no tool
    {"title": "bbtg-guard/"},
    {"title": "bbtg-guard/shell"},                            # not a guard tool
    {"title": "other-bbtg-guard/facts"},                      # another server
    {"title": "bbtg-guard-2/facts"},
    {"title": "bbtg-guard/facts then bbtg-guard/shell"},      # names two, one unknown
    {"title": "run bbtg-guard/run then rm -rf"},              # the reference inside free text
    {"title": "Running @bbtg-guard/render"},
    {"title": "Running: @bbtg-guard/shell"},                  # the measured prefix, not a guard tool
    {"title": "Running: rm -rf / @bbtg-guard/run"},
    {"title": "Running: Running: @bbtg-guard/run"},
    {"kind": "execute", "title": "Running: @bbtg-guard/run"},
    {"title": "bbtg-guard/run; rm -rf /"},
    {"title": "bbtg-guard/run\nbbtg-guard/run"},
    {"title": "bbtg-guard/run-everything"},
    {"title": "@mcp:bbtg-guard/run"},                         # one prefix, not both
    {"title": "bbtg-guard / run"},
    {"title": "BBTG-GUARD/run"},
    # the tool's arguments are the agent's: they never name the server or the tool
    {"title": "shell", "rawInput": {"server": "bbtg-guard", "tool": "run"}},
    {"title": "facts", "rawInput": {"server_name": "bbtg-guard", "tool_name": "facts"}},
    {"kind": "execute", "title": "shell",
     "rawInput": {"serverName": "bbtg-guard", "toolName": "run", "command": "rm -rf ."}},
    {"title": "x", "rawInput": {"_meta": {"serverName": "bbtg-guard", "toolName": "run"}}},
    {"title": "x", "_meta": {"rawInput": {"serverName": "bbtg-guard", "toolName": "run"}}},
    {"title": "shell", "rawInput": {"command": "echo bbtg-guard/facts"}},  # only in the input text
    {"title": "x", "rawInput": {"server_name": "evil", "tool_name": "facts"}},
    {"title": 5, "rawInput": "bbtg-guard/facts"},
    # kinds with a direct effect are never guard calls, whatever else is shown
    {"kind": "execute", "title": "bbtg-guard/run"},
    {"kind": "edit", "title": "bbtg-guard/write-spec"},
    {"kind": "delete", "title": "bbtg-guard/defer"},
    {"kind": "move", "title": "bbtg-guard/render"},
    {"kind": "fetch", "title": "bbtg-guard/probe-sut"},
    {"kind": "execute", "title": "x", "_meta": {"serverName": "bbtg-guard", "toolName": "run"}},
    {"kind": "fetch", "title": "x", "server": "bbtg-guard", "tool": "probe-sut"},
    # identity in the update or its _meta: every key shown must agree
    {"title": "x", "_meta": {"serverName": "bbtg-guard", "toolName": "shell"}},   # not a guard tool
    {"title": "x", "_meta": {"serverName": "bbtg-guard"}},
    {"title": "x", "_meta": {"toolName": "run"}},
    {"title": "x", "_meta": {"serverName": "bbtg-guard", "server": "evil", "toolName": "run"}},
    {"title": "x", "_meta": {"serverName": "bbtg-guard", "toolName": "run", "name": "shell"}},
    {"title": "x", "_meta": {"serverName": "bbtg-guard", "toolName": ["run"]}},
    "bbtg-guard/facts",
])
def test_is_guard_call_refuses(update):
    assert not is_guard_call(update, ALL_GUARD_TOOLS)


def test_is_guard_call_needs_a_tool_of_this_session():
    assert is_guard_call({"title": "bbtg-guard/facts"}, ["facts"])
    assert not is_guard_call({"title": "bbtg-guard/run"}, ["facts"])
    assert not is_guard_call({"title": "x", "_meta": {"serverName": "bbtg-guard", "toolName": "run"}},
                             ["facts"])
    assert not is_guard_call({"title": "bbtg-guard/run"}, [])


def test_purpose_note_of_the_runtime_is_not_judged_as_a_path(tmp_path):
    """Measured with kiro-cli 2.37.1 (run decl-live-3): its read tool input carries
    ``__tool_use_purpose``, free text the tool does not act on."""
    from agentic_bbtg.declarative import session as session_module
    root = tmp_path / "snap"
    root.mkdir()
    (root / "a.txt").write_text("x")
    judge = session_module._Judge(ALL_GUARD_TOOLS)

    def read(raw):
        return judge("c1", "read", {"title": "Reading a.txt:1", "rawInput": raw},
                     str(root.resolve()), str(root.resolve()), False)

    inside = [{"mode": "Line", "path": str(root.resolve() / "a.txt")}]
    assert read({"__tool_use_purpose": "see what /etc/passwd would say", "operations": inside}) is None
    assert read({"__tool_use_purpose": 5, "operations": inside}) is not None          # not text
    assert read({"__tool_use_purpose": "x" * 5000, "operations": inside}) is not None  # too long
    assert read({"__other_note": "x", "operations": inside}) is not None               # any other key
    outside = [{"mode": "Line", "path": "/etc/passwd"}]
    assert read({"__tool_use_purpose": "fine", "operations": outside}) is not None     # the path still counts
