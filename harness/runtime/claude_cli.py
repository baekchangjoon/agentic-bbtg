"""Runtime adapter for the claude command-line agent.

It exposes the harness tools through a per-session MCP configuration and passes nothing
else: no built-in tools, no user or project settings, no other MCP servers. It writes
nothing into the runtime's own configuration folders.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

from harness.limits import total_usage, remaining_wall_seconds
from harness.policy import load_policy
from harness.records import RecordStore
from harness.runtime.base import SessionResult, SessionSpec, Usage
from harness.runtime.mcp_server import SERVER_NAME
from harness.tools.specs import TOOL_SPECS

CODE_ROOT = Path(__file__).resolve().parents[2]
Runner = Callable[[list[str], dict, Path, str], tuple[int, str]]

# Tool calls can take long (a build, a delegated session), so the client-side limits are lifted.
LONG_TIMEOUT_MS = str(6 * 60 * 60 * 1000)


def _run(argv: list[str], env: dict, cwd: Path, stdin: str, timeout: float | None = None) -> tuple[int, str]:
    done = subprocess.run(argv, input=stdin, capture_output=True, text=True, env=env, cwd=str(cwd),
                          timeout=timeout)
    return done.returncode, done.stdout if done.stdout.strip() else done.stderr


class ClaudeCliRuntime:
    name = "claude"

    def __init__(self, model: str | None = None, runner: Runner | None = None):
        self.model = model
        self.runner = runner or _run

    def start_session(self, spec: SessionSpec) -> "ClaudeCliSession":
        return ClaudeCliSession(self, spec)


class ClaudeCliSession:
    def __init__(self, runtime: ClaudeCliRuntime, spec: SessionSpec):
        self.runtime = runtime
        self.spec = spec

    def _mcp_config(self) -> dict:
        env = {
            "BBTG_CTX": self.spec.ctx.to_json(),
            "BBTG_AGENT": self.spec.agent.to_json(),
            "BBTG_RUNTIME": self.runtime.name,
            "BBTG_MODEL": self.runtime.model or "",
            "PYTHONPATH": str(CODE_ROOT),
            # Names only, never values: the server refuses to start if it cannot see one of
            # these, because it could then not mask that secret in records and notifications.
            "BBTG_SECRET_NAMES": ",".join(
                name for name in load_policy(self.spec.ctx.policy_path).secret_env_names if os.environ.get(name)),
        }
        server = {"command": sys.executable, "args": ["-m", "harness.runtime.mcp_server"], "env": env}
        return {"mcpServers": {SERVER_NAME: server}}

    def _remaining_budget(self) -> float | None:
        ctx = self.spec.ctx
        max_cost = load_policy(ctx.policy_path).limits.max_cost
        if max_cost is None:
            return None
        spent = total_usage(RecordStore(ctx.state_dir, ctx.run_id, []).read_all())["cost_usd"]
        return max(max_cost - spent, 0.01)

    def _argv(self, config_path: Path) -> list[str]:
        allowed = ",".join(f"mcp__{SERVER_NAME}__{tool.name}" for tool in TOOL_SPECS)
        argv = [
            "claude", "-p",
            "--system-prompt", self.spec.system_prompt,
            "--output-format", "json",
            "--tools", "",
            "--mcp-config", str(config_path),
            "--strict-mcp-config",
            "--setting-sources", "",
            "--allowedTools", allowed,
            "--no-session-persistence",
        ]
        if self.runtime.model:
            argv += ["--model", self.runtime.model]
        budget = self._remaining_budget()
        if budget is not None:
            argv += ["--max-budget-usd", f"{budget:.2f}"]
        return argv

    def send(self, message: str) -> SessionResult:
        # The session runs from an empty scratch folder: not the target repository, so that
        # nothing in it is picked up as the runtime's own project configuration.
        scratch = Path(tempfile.mkdtemp(prefix="bbtg-session-"))
        try:
            config_path = scratch / "mcp.json"
            config_path.write_text(json.dumps(self._mcp_config(), ensure_ascii=False), encoding="utf-8")
            env = {**os.environ, "MCP_TOOL_TIMEOUT": LONG_TIMEOUT_MS, "MCP_TIMEOUT": "60000"}
            ctx = self.spec.ctx
            left = remaining_wall_seconds(load_policy(ctx.policy_path), RecordStore(ctx.state_dir, ctx.run_id, []))
            extra = {} if left is None else {"timeout": max(1.0, left)}
            code, output = self.runtime.runner(self._argv(config_path), env, scratch, message, **extra)
        except subprocess.TimeoutExpired:
            return SessionResult("", "limit:max_wall_minutes", Usage())
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        return _parse(code, output)


def _parse(code: int, output: str) -> SessionResult:
    try:
        data = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return SessionResult(f"runtime produced no result (exit {code}): {output[-2000:]}", "error", Usage())
    usage = data.get("usage") or {}
    spent = Usage(
        cost_usd=float(data.get("total_cost_usd") or 0.0),
        input_tokens=int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0)
        + int(usage.get("cache_creation_input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
    )
    text = str(data.get("result") or "")
    if "max_budget" in str(data.get("subtype") or ""):
        return SessionResult(text, "limit:max_cost", spent)
    if data.get("is_error") or code != 0:
        return SessionResult(text or f"runtime failed (exit {code})", "error", spent)
    return SessionResult(text, "completed", spent)
