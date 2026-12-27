"""Helpers for the context-store E2E tests: a stand-in `claude` on PATH and a harness run started out of process.

The stand-in reads the MCP configuration the harness hands it, starts the real tool server
(harness/runtime/mcp_server.py) as its child and makes the calls its script names, then prints one line of JSON in the
shape `claude -p --output-format json` prints (read by harness/runtime/claude_cli.py::_parse). A delegated session
comes to exist the real way: the main stand-in calls `delegate`, the real tool server starts the same stand-in again
through the real ClaudeCliRuntime, and that one plays the script of depth 1. The real `claude` is never started.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import yaml

from tests.harness.conftest import REPO_ROOT, git, write_policy
from tests.harness.test_cli import STAND_IN_HEAD, _gone_within

# Follows STAND_IN_HEAD (which writes this process's group into BBTG_FAKE_PIDS/<pid> before any import that could
# fail). Not passed through str.format: the paths it needs come from the environment.
FAKE_CLAUDE_BODY = r'''
import traceback

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from harness.context import AgentRef

# The tool server is started through this shim so that its PID and group are written down as well: the MCP client
# starts it in a session of its own, out of reach of the group the stand-in sits in.
SHIM = (
    "import os, sys\n"
    "with open(os.path.join(os.environ['BBTG_FAKE_PIDS'], str(os.getpid())), 'w') as handle:\n"
    "    handle.write(str(os.getpgrp()))\n"
    "os.execv(sys.argv[1], sys.argv[1:])\n"
)
CALL_LIMIT_S = 100

argv = sys.argv[1:]
server = json.load(open(argv[argv.index("--mcp-config") + 1]))["mcpServers"]["bbtg"]
server_env = server["env"]
# From the server's environment, not this process's own: a delegated stand-in is started by its parent's tool server
# and so inherits the parent's BBTG_AGENT.
depth = AgentRef.from_json(server_env["BBTG_AGENT"]).depth
calls = json.load(open(os.environ["BBTG_FAKE_SCRIPTS"])).get(str(depth), [])
seen = {
    "depth": depth,
    "system_prompt": argv[argv.index("--system-prompt") + 1] if "--system-prompt" in argv else "",
    "message": sys.stdin.read(),
    "answers": [],
}


async def play():
    params = StdioServerParameters(command=sys.executable, args=["-c", SHIM, server["command"], *server["args"]],
                                   env={**os.environ, **server_env})
    with anyio.fail_after(CALL_LIMIT_S):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                for call in calls:
                    result = await session.call_tool(call["tool"], call.get("args") or {})
                    text = "".join(getattr(item, "text", "") or "" for item in result.content)
                    seen["answers"].append({"tool": call["tool"], "text": text})


def save_seen():
    path = os.path.join(os.environ["BBTG_FAKE_SEEN"], f"{depth}-{os.getpid()}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(seen, handle, ensure_ascii=False)


try:
    anyio.run(play)
except BaseException as failure:
    traceback.print_exc()
    save_seen()
    print(json.dumps({"result": f"fake claude failed: {type(failure).__name__}: {failure}", "is_error": True,
                      "total_cost_usd": 0.0, "usage": {}}))
    sys.exit(1)
save_seen()
# What the agent was told by the tools is its final text, so that the run's standard output carries it.
print(json.dumps({"result": json.dumps(seen["answers"], ensure_ascii=False), "is_error": False,
                  "total_cost_usd": 0.0, "usage": {}}))
'''


def fake_claude_env(tmp_path: Path, scripts: dict[int, list[dict]]) -> dict:
    """An environment whose PATH starts with the stand-in `claude`. scripts: depth -> [{"tool": ..., "args": ...}]."""
    fake_bin, pids, seen = tmp_path / "fake-bin", tmp_path / "fake-pids", tmp_path / "fake-seen"
    for folder in (fake_bin, pids, seen):
        folder.mkdir()
    scripts_file = tmp_path / "fake-scripts.json"
    scripts_file.write_text(json.dumps({str(depth): calls for depth, calls in scripts.items()}, ensure_ascii=False),
                            encoding="utf-8")
    claude = fake_bin / "claude"
    head = STAND_IN_HEAD.format(python=sys.executable, code_root=str(REPO_ROOT), groups=str(pids), pids=str(pids))
    claude.write_text(head + FAKE_CLAUDE_BODY, encoding="utf-8")
    claude.chmod(0o755)
    return {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(REPO_ROOT),
        "BBTG_FAKE_CLAUDE": str(claude),
        "BBTG_FAKE_PIDS": str(pids),
        "BBTG_FAKE_SCRIPTS": str(scripts_file),
        "BBTG_FAKE_SEEN": str(seen),
    }


def _recorded(pids: Path) -> dict[int, int]:
    """PID -> process group, as the stand-ins and their tool servers wrote them down."""
    found = {}
    for path in pids.iterdir():
        if not path.name.isdigit():
            continue
        try:
            found[int(path.name)] = int(path.read_text())
        except ValueError:   # a writer that died before it wrote: its PID alone
            found[int(path.name)] = 0
    return found


def _alive(probe) -> bool:
    try:
        probe()
    except ProcessLookupError:
        return False
    return True


def _end_what_the_fakes_left(pids: Path) -> list[str]:
    """Ends every recorded process and group still there, then returns what is still there after 10 s."""
    recorded = _recorded(pids)
    groups = {group for group in recorded.values() if group > 0}
    for group in groups:
        if _alive(lambda: os.killpg(group, 0)):
            os.killpg(group, signal.SIGKILL)
    for pid in recorded:
        if _alive(lambda: os.kill(pid, 0)):
            os.kill(pid, signal.SIGKILL)
    left = [f"process {pid}" for pid in recorded if not _gone_within(10, lambda: os.kill(pid, 0))]
    left += [f"process group {group}" for group in groups if not _gone_within(10, lambda: os.killpg(group, 0))]
    return left


def run_bbtg(env: dict, workdir: Path, project_root: Path, request: str = "확인",
             timeout: float = 120) -> subprocess.CompletedProcess:
    """Runs `bbtg run --runtime claude` with the stand-in. Whatever the outcome (done, failed, timed out), the harness's
    group and every process the stand-ins wrote down are ended, and it is checked that none of them is left."""
    # never the real agent CLI: it would cost money
    assert shutil.which("claude", path=env["PATH"]) == env["BBTG_FAKE_CLAUDE"]
    argv = [sys.executable, "-m", "harness.cli", "run", "--workdir", str(workdir), "--request", request,
            "--project-root", str(project_root), "--runtime", "claude"]
    harness = subprocess.Popen(argv, cwd=str(REPO_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True)
    try:
        out, err = harness.communicate(timeout=timeout)
        return subprocess.CompletedProcess(argv, harness.returncode, out, err)
    finally:
        if harness.poll() is None:
            os.killpg(harness.pid, signal.SIGKILL)   # the group this helper itself created
            harness.wait()
        left = _end_what_the_fakes_left(Path(env["BBTG_FAKE_PIDS"]))
        assert not left, f"left running after the run: {left}"


def run_id_of(done: subprocess.CompletedProcess) -> str:
    """The run id from the first line `bbtg run` prints."""
    assert done.returncode == 0, (done.returncode, done.stdout, done.stderr)
    return json.loads(done.stdout.splitlines()[0])["run_id"]


def seen_by_fakes(env: dict) -> list[dict]:
    """What each stand-in was given (system prompt, first message) and the answers it got, one entry per stand-in."""
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(Path(env["BBTG_FAKE_SEEN"]).iterdir())]


def decision_rows(workdir: Path) -> list[dict]:
    """Every row of the decision records the run committed or published into <workdir>/.bbtg/decisions/."""
    rows = []
    for path in sorted((workdir / ".bbtg" / "decisions").glob("*.jsonl")):
        rows += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return rows


def tool_calls(workdir: Path, tool: str) -> list[dict]:
    """The tool_call rows of that tool, in the order they were written."""
    return [row for row in decision_rows(workdir) if row.get("kind") == "tool_call" and row.get("tool") == tool]


def bare_repo(tmp_path: Path) -> Path:
    """A bare repository with one commit on main, standing in for a shared context repository. No network."""
    bare = tmp_path / "shared-context.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "shared-context-seed"
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True, capture_output=True)
    git(seed, "config", "user.email", "test@example.invalid")
    git(seed, "config", "user.name", "test")
    (seed / "README.md").write_text("# shared context\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "init")
    git(seed, "push", "-q", "origin", "HEAD:main")
    shutil.rmtree(seed)
    return bare


def commit_count(bare: Path) -> int:
    return int(subprocess.run(["git", "--git-dir", str(bare), "rev-list", "--count", "main"], check=True,
                              capture_output=True, text=True).stdout.strip())


def write_context_policy(project_root: Path, context: dict, **overrides) -> None:
    """Puts the `context` item into the policy and the main role back to the default (judge_only, delegate), which the
    project_root fixture had set to judge_and_work: the E2E tests walk the default path, where the main agent hands the
    work over and the delegated session writes."""
    path = project_root / "policy/policy.yaml"
    data = yaml.safe_load(path.read_text())
    data["agent"] = {**(data.get("agent") or {}), "main_role": "judge_only", "skill_exposure": "delegate"}
    data["context"] = context
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    if overrides:
        write_policy(project_root, **overrides)
