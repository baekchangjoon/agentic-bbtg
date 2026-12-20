"""Carries out the tools an agent calls, and enforces what the policy marks as forced.

Nothing here chooses an action or an order of actions.
"""
from __future__ import annotations

import uuid
from pathlib import Path

from harness.context import AgentRef, RunContext, build_sub_prompt
from harness.limits import check_limits, read_stop, write_stop
from harness.modules import get_module, list_modules
from harness.notify.base import get_notifier
from harness.policy import Policy, load_policy
from harness.records import RecordStore
from harness.runtime.base import SessionSpec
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
        reason = read_stop(self.ctx.workdir, self.ctx.run_id) or check_limits(self.policy, self.records)
        if reason:
            return self._stopped(reason)
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return {"ok": False, "error": f"tool {name} is not available"}
        return handler(args)

    def _stopped(self, reason: str) -> dict:
        write_stop(self.ctx.workdir, self.ctx.run_id, reason)
        return {"ok": False, "stopped": True, "error": f"run stopped: {reason}"}

    # --- delegation --------------------------------------------------------------

    def _tool_delegate(self, args: dict) -> dict:
        module = None
        if args.get("module"):
            module = get_module(self.ctx.project_root, args["module"])
            if module is None:
                names = ", ".join(m.name for m in list_modules(self.ctx.project_root))
                return {"ok": False, "error": f"no such module: {args['module']}. available: {names}"}
        if args["mode"] == "inline":
            if module is None:
                return {"ok": False, "error": "inline delegation needs a module"}
            return {"ok": True, "mode": "inline", "module": module.name, "body": module.body}
        if not args.get("task"):
            return {"ok": False, "error": "session delegation needs a task"}
        child = AgentRef(uuid.uuid4().hex[:8], self.agent.agent_id, self.agent.depth + 1)
        reason = check_limits(self.policy, self.records, new_session_depth=child.depth)
        if reason:
            return self._stopped(reason)
        self.records.append_session(child, module.name if module else None, None)
        prompt = build_sub_prompt(self.ctx, self.policy, module.body if module else None)
        spec = SessionSpec(prompt, self.ctx.workdir, child, self.ctx)
        try:
            result = self.runtime.start_session(spec).send(args["task"])
        except Exception as failure:
            self.records.append_session_end(child, None, "error")
            return {"ok": False, "agent_id": child.agent_id,
                    "error": f"delegated session failed: {type(failure).__name__}: {failure}"}
        self.records.append_session_end(child, result.usage.to_dict(), result.stop_reason)
        return {"ok": True, "mode": "session", "agent_id": child.agent_id,
                "final_text": result.final_text, "stop_reason": result.stop_reason}

    # --- irreversible actions and notifications ----------------------------------

    def _notify(self, title: str, body: str) -> tuple[bool, str]:
        try:
            notifier = self.notifier or get_notifier(self.policy)
            result = notifier.send(title, body, {**(self.ctx.trigger or {}), "run_id": self.ctx.run_id})
            return result.ok, result.detail
        except Exception as failure:  # a failed notification must not change what is permitted
            return False, f"{type(failure).__name__}: {failure}"

    def _tool_request_action(self, args: dict) -> dict:
        if self.policy.action_mode(args["kind"]) == "execute":
            return {"ok": True, "permitted": True}
        title = f"[알림만] {args['kind']} 행위를 실행하지 않고 알립니다"
        body = f"- 행위: {args['kind']}\n- 대상: {args['target']}\n- 이유: {args['reason']}"
        notified, detail = self._notify(title, body)
        return {"ok": True, "permitted": False, "notified": notified, "detail": detail}

    def _tool_notify(self, args: dict) -> dict:
        ok, detail = self._notify(args["title"], args["body"])
        return {"ok": ok, "detail": detail}

    # --- records -----------------------------------------------------------------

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
