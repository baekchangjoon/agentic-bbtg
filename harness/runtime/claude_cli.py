"""Runtime adapter for the claude command-line agent.

It exposes the harness tools through a per-session MCP configuration and passes nothing
else: no built-in tools, no user or project settings, no other MCP servers. It writes
nothing into the runtime's own configuration folders.
"""
from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

from evaluator import procgroup
from harness.limits import total_usage, remaining_wall_seconds
from harness.policy import load_policy
from harness.records import RecordStore
from harness.runtime.base import SessionResult, SessionSpec, Usage
from harness.runtime.mcp_server import SERVER_NAME
from harness.skills import list_skills
from harness.tools.specs import tool_specs

CODE_ROOT = Path(__file__).resolve().parents[2]
Runner = Callable[[list[str], dict, Path, str], tuple[int, str]]

# Tool calls can take long (a build, a delegated session), so the client-side limits are lifted.
PLUGIN_NAME = "bbtg"
LONG_TIMEOUT_MS = str(6 * 60 * 60 * 1000)


def _run(argv: list[str], env: dict, cwd: Path, stdin: str, timeout: float | None = None, *,
         outermost: bool = False) -> tuple[int, str]:
    """Runs the agent CLI and waits for it.

    The outermost CLI of a run (started by the process that owns the run) gets a session, and so a process group,
    of its own; everything the agent starts from there (its tool servers, the CLIs of delegated sessions and their
    tool servers) stays in that group, unless a process leaves it itself (a host command does: run_group). When the
    wait for the outermost CLI ends with an exception (the time limit, Terminated from SIGTERM or SIGHUP,
    KeyboardInterrupt), the whole group is ended (SIGTERM, then SIGKILL after procgroup.GRACE_S) and the exception
    goes on.

    Any other CLI (a delegated session's, started by a tool server) stays in the group it was started in. When its
    own wait ends with an exception, only that CLI is killed and reaped, never the group: the group holds the
    waiting tool server and the outer CLI. Its own tool server, its child, then reads the end of its input.
    """
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          env=env, cwd=str(cwd), start_new_session=outermost) as process:
        try:
            stdout, stderr = process.communicate(stdin, timeout=timeout)
        except BaseException:
            if outermost:
                procgroup.end_group(process)
            else:
                process.kill()
                process.wait()
            raise
    return process.returncode, stdout if stdout.strip() else stderr


class ClaudeCliRuntime:
    name = "claude"
    supports_native_skills = True
    cost_unit = "usd"

    def __init__(self, model: str | None = None, runner: Runner | None = None, *, outermost: bool = False):
        """outermost: this runtime starts the run's outermost agent CLI, in a session of its own (see _run). Only the
        process that owns the run says so; a delegated session's runtime is made without it and so never leads one.

        model: "auto" leaves the choice to the CLI, as no model does: it is given no --model."""
        self.model = None if model == "auto" else model
        self.outermost = outermost
        self.runner = runner or functools.partial(_run, outermost=outermost)

    def start_session(self, spec: SessionSpec) -> "ClaudeCliSession":
        return ClaudeCliSession(self, spec)


class ClaudeCliSession:
    def __init__(self, runtime: ClaudeCliRuntime, spec: SessionSpec):
        self.runtime = runtime
        self.spec = spec

    def _mcp_config(self) -> dict:
        policy = load_policy(self.spec.ctx.policy_path, self.spec.ctx)
        env = {
            "BBTG_CTX": self.spec.ctx.to_json(),
            "BBTG_AGENT": self.spec.agent.to_json(),
            "BBTG_RUNTIME": self.runtime.name,
            "BBTG_MODEL": self.runtime.model or "",
            "PYTHONPATH": str(CODE_ROOT),
            # The policy is read by the entry point and, apart from it, by each session's tool server.
            # the folders as they were checked (resolved): nothing is resolved a second time from a path the agent may re-point
            "BBTG_CONTEXT_ADAPTER_PATHS": os.pathsep.join(str(folder) for folder in policy.context.adapter_folders),
            # Names only, never values: the server refuses to start if it cannot see one of
            # these, because it could then not mask that secret in records and notifications.
            "BBTG_SECRET_NAMES": ",".join(
                name for name in policy.secret_env_names if os.environ.get(name)),
        }
        server = {"command": sys.executable, "args": ["-m", "harness.runtime.mcp_server"], "env": env}
        return {"mcpServers": {SERVER_NAME: server}}

    def _remaining_budget(self) -> float | None:
        ctx = self.spec.ctx
        max_cost = load_policy(ctx.policy_path, ctx).limits.max_cost
        if max_cost is None:
            return None
        spent = total_usage(RecordStore(ctx.state_dir, ctx.run_id, []).read_all())["cost_usd"]
        return max(max_cost - spent, 0.01)

    def _native_skills(self) -> bool:
        """Skills go to the main session only, through the runtime's own skill feature."""
        policy = load_policy(self.spec.ctx.policy_path, self.spec.ctx)
        return policy.skill_exposure == "native_skill" and self.spec.agent.depth == 0

    def _write_skill_plugin(self, scratch: Path) -> Path:
        """A throwaway plugin holding the project's skills. Nothing is installed anywhere."""
        plugin = scratch / "bbtg-skills"
        (plugin / ".claude-plugin").mkdir(parents=True)
        manifest = {"name": PLUGIN_NAME, "version": "0.0.1", "description": "lower-action declarations"}
        (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        for skill in list_skills(self.spec.ctx.project_root):
            if skill.own_session:   # never carried out in the session that holds the other skills
                continue
            # handed over as it is kept: its folder, with whatever files it holds. The folder is the
            # project's own, trusted as the harness code is; the working folder is never copied from.
            shutil.copytree(skill.folder, plugin / "skills" / skill.name)
        return plugin

    def _argv(self, config_path: Path, plugin: Path | None = None) -> list[str]:
        policy = load_policy(self.spec.ctx.policy_path, self.spec.ctx)
        names = [f"mcp__{SERVER_NAME}__{tool.name}" for tool in tool_specs(policy, self.spec.agent)]
        if plugin is not None:
            names.append("Skill")
        allowed = ",".join(names)
        argv = [
            "claude", "-p",
            "--system-prompt", self.spec.system_prompt,
            *(["--output-format", "stream-json", "--verbose", "--plugin-dir", str(plugin)]
              if plugin is not None else ["--output-format", "json"]),
            "--tools", "Skill" if plugin is not None else "",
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

    def _record_skill_use(self, output: str) -> str:
        """The runtime's skill tool does not pass through the tool executor; record its use here."""
        result, uses = _split_stream(output)
        ctx = self.spec.ctx
        records = RecordStore(ctx.state_dir, ctx.run_id, load_policy(ctx.policy_path, ctx).secret_values())
        for used, earlier, total in uses:
            # The record is written after the session, so its place among the other tool calls is kept here.
            records.append_tool_call(self.spec.agent, "Skill", used,
                                     {"ok": True, "after_tool_calls": earlier, "of_tool_calls": total})
        return result

    def send(self, message: str) -> SessionResult:
        # The session runs from an empty scratch folder: not the target repository, so that
        # nothing in it is picked up as the runtime's own project configuration.
        scratch = Path(tempfile.mkdtemp(prefix="bbtg-session-"))
        try:
            config_path = scratch / "mcp.json"
            config_path.write_text(json.dumps(self._mcp_config(), ensure_ascii=False), encoding="utf-8")
            env = {**os.environ, "MCP_TOOL_TIMEOUT": LONG_TIMEOUT_MS, "MCP_TIMEOUT": "60000"}
            ctx = self.spec.ctx
            left = remaining_wall_seconds(load_policy(ctx.policy_path, ctx), RecordStore(ctx.state_dir, ctx.run_id, []))
            extra = {} if left is None else {"timeout": max(1.0, left)}
            plugin = self._write_skill_plugin(scratch) if self._native_skills() else None
            code, output = self.runtime.runner(self._argv(config_path, plugin), env, scratch, message, **extra)
            if plugin is not None:
                output = self._record_skill_use(output)
        except subprocess.TimeoutExpired:
            return SessionResult("", "limit:max_wall_minutes", Usage())
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        return _parse(code, output)


def _split_stream(output: str) -> tuple[str, list[tuple[dict, int, int]]]:
    """From a stream of events: the final result (as the plain JSON output) and the skill uses.

    Each skill use comes with how many tool calls the session had made before it and how many
    it made in all, so that it can be told when in the work the skill was loaded.
    """
    result, uses, seen = output, [], 0
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            result = line
        for item in ((event.get("message") or {}).get("content") or []) if event.get("type") == "assistant" else []:
            if not isinstance(item, dict) or item.get("type") != "tool_use":
                continue
            if item.get("name") == "Skill":
                uses.append((item.get("input") or {}, seen))
            seen += 1
    return result, [(used, earlier, seen) for used, earlier in uses]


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
