"""`bbtg run --runtime claude` with stand-ins for the `claude` and `docker` commands: nothing real is run or paid for.

The stand-in `claude` writes down the arguments of each session. It tells the main session from a delegated one by
BBTG_AGENT in the MCP configuration it was given. With delegate=True the main one reaches the real tool server of that
configuration, hands a task to a session of its own, and then lists the files.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from tests.harness.conftest import REPO_ROOT
from tests.harness.kiro_standin import kill_recorded

SERVER_TIME_LIMIT_S = 60   # the stand-in's own: past it the tool server it started is ended
RUN_TIME_LIMIT_S = 120

# The processes are written down first, so that a run that hangs or loses its harness can be ended by what was
# recorded. The tool server is written down by the delegated session it started; before that it ends with its input.
STAND_IN_CLAUDE = r"""#!{python}
import json, os, pathlib, sys
sys.path.insert(0, {code_root!r})
from tests.harness.kiro_standin import note_pid

folder = pathlib.Path({processes!r}, str(os.getpid()))
folder.mkdir()
note_pid(folder, "claude", os.getpid())

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

argv = sys.argv[1:]
server = json.load(open(argv[argv.index("--mcp-config") + 1]))["mcpServers"]["bbtg"]
depth = json.loads(server["env"]["BBTG_AGENT"])["depth"]
if depth:
    note_pid(folder, "tool_server", os.getppid())
with open(os.path.join({sessions!r}, str(depth) + "-" + str(os.getpid()) + ".json"), "w") as handle:
    json.dump(argv, handle)


async def work():
    parameters = StdioServerParameters(command=server["command"], args=server["args"],
                                       env={{**os.environ, **server["env"]}})
    answers = []
    with anyio.fail_after({time_limit}):
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                for name, arguments in (("delegate", {{"mode": "session", "task": "task"}}),
                                        ("list_files", {{"path": "."}})):
                    result = await session.call_tool(name, arguments)
                    answers.append([name, result.content[0].text])
    with open({calls!r}, "w") as handle:
        json.dump(answers, handle)


if depth == 0 and {delegate!r}:
    anyio.run(work)
print(json.dumps({{"result": "ok", "is_error": False, "total_cost_usd": {total_cost_usd!r}, "usage": {{}}}}))
"""


@dataclass(frozen=True)
class StandInRun:
    exit_code: int
    stdout: str
    stderr: str
    record: dict | None                # the run record, None when no run started
    sessions: list[tuple[int, list]]   # (delegation depth, arguments of the claude command), by depth
    calls: list[list[str]]             # [tool, its answer] of the main session's calls, with delegate=True
    rows: list[dict]                   # the harness's record of decisions, tool calls and sessions


def run_bbtg_claude(tmp_path: Path, workdir: Path, project_root: Path, *args: str, delegate: bool = False,
                    total_cost_usd: float = 0.0) -> StandInRun:
    """Runs one request through the command line. args are added to the `bbtg run` arguments."""
    fake_bin, processes, sessions, temp = (
        tmp_path / name for name in ("fake-bin", "processes", "sessions", "temp"))
    for folder in (fake_bin, processes, sessions, temp):
        folder.mkdir()
    calls = tmp_path / "calls.json"
    claude = fake_bin / "claude"
    claude.write_text(STAND_IN_CLAUDE.format(
        python=sys.executable, code_root=str(REPO_ROOT), processes=str(processes), sessions=str(sessions),
        calls=str(calls), delegate=delegate, total_cost_usd=total_cost_usd, time_limit=SERVER_TIME_LIMIT_S))
    docker = fake_bin / "docker"
    docker.write_text("#!/bin/sh\nexit 0\n")
    for command in (claude, docker):
        command.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(temp),
           "PYTHONPATH": str(REPO_ROOT)}
    # never the real agent CLI (it would cost money) nor the real Docker
    for command in (claude, docker):
        assert shutil.which(command.name, path=env["PATH"]) == str(command)
    harness = subprocess.Popen(
        [sys.executable, "-m", "harness.cli", "run", "--workdir", str(workdir), "--request", "요청",
         "--project-root", str(project_root), "--runtime", "claude", *args],
        cwd=str(REPO_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        stdout, stderr = harness.communicate(timeout=RUN_TIME_LIMIT_S)
    finally:
        if harness.poll() is None:
            os.killpg(harness.pid, signal.SIGKILL)   # the group made here
            harness.wait()
        kill_recorded(processes)   # also when the harness is gone: nobody else would end them then
    records = list(project_root.glob(".run-state/*/runs/*.json"))
    assert len(records) <= 1, records
    return StandInRun(
        exit_code=harness.returncode,
        stdout=stdout,
        stderr=stderr,
        record=json.loads(records[0].read_text()) if records else None,
        sessions=sorted((int(path.name.split("-")[0]), json.loads(path.read_text())) for path in sessions.iterdir()),
        calls=json.loads(calls.read_text()) if calls.exists() else [],
        rows=[json.loads(line) for path in project_root.glob(".run-state/*/decisions/*.jsonl")
              for line in path.read_text(encoding="utf-8").splitlines()],
    )
