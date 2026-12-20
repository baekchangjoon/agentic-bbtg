"""Carries out the tools an agent calls, and enforces what the policy marks as forced.

Nothing here chooses an action or an order of actions.
"""
from __future__ import annotations

from pathlib import Path

from harness.context import AgentRef, RunContext
from harness.policy import Policy, load_policy
from harness.records import RecordStore
from harness.sandbox import Sandbox, run_on_host
from harness.tools.specs import SPEC_BY_NAME, validate_args

READ_LIMIT = 200_000
LIST_LIMIT = 2000


class ToolExecutor:
    def __init__(self, ctx: RunContext, agent: AgentRef, runtime, notifier, records: RecordStore,
                 policy: Policy):
        self.ctx = ctx
        self.agent = agent
        self.runtime = runtime
        self.notifier = notifier
        self.records = records
        self.policy = policy
        self.sandbox = Sandbox(ctx.run_id, ctx.workdir, policy.image)

    def call(self, name: str, args: dict) -> dict:
        """Runs one tool. Always returns a dict with "ok"; never raises."""
        try:
            result = self._dispatch(name, args)
        except Exception as error:  # a tool failure is a result for the agent, not a crash
            result = {"ok": False, "error": f"{type(error).__name__}: {error}"}
        logged_args = args if isinstance(args, dict) else {"_raw": repr(args)}
        self.records.append_tool_call(self.agent, str(name), logged_args, _brief(result))
        return result

    def _dispatch(self, name: str, args: dict) -> dict:
        problem = validate_args(name, args)
        if problem:
            return {"ok": False, "error": problem}
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return {"ok": False, "error": f"tool {name} is not available"}
        return handler(args)

    def _tool_record_decision(self, args: dict) -> dict:
        allowed = SPEC_BY_NAME["record_decision"].input_schema["properties"]
        fields = {key: value for key, value in args.items() if key in allowed}
        decision_id = self.records.append_decision(self.agent, fields)
        return {"ok": True, "decision_id": decision_id}


    # --- files -------------------------------------------------------------------

    def _inside(self, path: str) -> Path:
        """Resolves a path and refuses anything that ends up outside the working folder."""
        root = self.ctx.workdir.resolve()
        resolved = (root / path).resolve()
        if resolved != root and root not in resolved.parents:
            raise PermissionError(f"path is outside the working folder: {path}")
        return resolved

    def _tool_read_file(self, args: dict) -> dict:
        target = self._inside(args["path"])
        if not target.is_file():
            return {"ok": False, "error": f"no such file: {args['path']}"}
        text = target.read_text(encoding="utf-8", errors="replace")
        return {"ok": True, "content": text[:READ_LIMIT], "truncated": len(text) > READ_LIMIT}

    def _tool_write_file(self, args: dict) -> dict:
        target = self._inside(args["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args["content"], encoding="utf-8")
        return {"ok": True, "path": args["path"], "bytes": len(args["content"].encode("utf-8"))}

    def _tool_list_files(self, args: dict) -> dict:
        folder = self._inside(args["path"])
        if not folder.is_dir():
            return {"ok": False, "error": f"no such folder: {args['path']}"}
        root = self.ctx.workdir.resolve()
        pattern = args.get("pattern") or "*"
        found = []
        for item in sorted(folder.glob(pattern)):
            relative = item.relative_to(root)
            if ".git" in relative.parts:
                continue
            found.append(str(relative) + ("/" if item.is_dir() else ""))
        return {"ok": True, "files": found[:LIST_LIMIT], "truncated": len(found) > LIST_LIMIT}

    # --- commands ----------------------------------------------------------------

    def _run(self, command: str, timeout_s: int, where: str) -> dict:
        if where == "host":
            if not self.policy.host_commands:
                return {"ok": False, "error": "running commands on the host is not allowed by "
                                              "policy (execution.host_commands is false)"}
            done = run_on_host(command, self.ctx.workdir, timeout_s)
        else:
            done = self.sandbox.exec(command, timeout_s)
        return {"ok": True, "exit_code": done.exit_code, "output": done.output,
                "timed_out": done.timed_out, "truncated": done.truncated}

    def _tool_run_command(self, args: dict) -> dict:
        return self._run(args["command"], args.get("timeout_s") or 600, args.get("where") or "container")


def _brief(result: dict, limit: int = 2000) -> dict:
    """Keeps tool-call records small: long strings are cut, with their length noted."""
    brief = {}
    for key, value in result.items():
        if isinstance(value, str) and len(value) > limit:
            brief[key] = value[:limit] + f"... [{len(value)} chars]"
        else:
            brief[key] = value
    return brief


def build_executor(ctx: RunContext, agent: AgentRef, runtime, notifier=None) -> ToolExecutor:
    policy = load_policy(ctx.policy_path)
    records = RecordStore(ctx.workdir, ctx.run_id, policy.secret_values())
    return ToolExecutor(ctx, agent, runtime, notifier, records, policy)
