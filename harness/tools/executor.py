"""Carries out the tools an agent calls, and enforces what the policy marks as forced.

Nothing here chooses an action or an order of actions.
"""
from __future__ import annotations

from harness.context import AgentRef, RunContext
from harness.policy import Policy, load_policy
from harness.records import RecordStore
from harness.tools.specs import validate_args


class ToolExecutor:
    def __init__(self, ctx: RunContext, agent: AgentRef, runtime, notifier, records: RecordStore,
                 policy: Policy):
        self.ctx = ctx
        self.agent = agent
        self.runtime = runtime
        self.notifier = notifier
        self.records = records
        self.policy = policy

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
        decision_id = self.records.append_decision(self.agent, dict(args))
        return {"ok": True, "decision_id": decision_id}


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
