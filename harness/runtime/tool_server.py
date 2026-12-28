"""How an adapter has its agent CLI start the harness's tool server (harness/runtime/mcp_server.py)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from harness.context import AgentRef, RunContext
from harness.policy import load_policy

CODE_ROOT = Path(__file__).resolve().parents[2]


def command() -> tuple[str, list[str]]:
    return sys.executable, ["-m", "harness.runtime.mcp_server"]


def environment(ctx: RunContext, agent: AgentRef, runtime_name: str, model: str | None) -> dict[str, str]:
    """What the server is told besides what it inherits: which run and session it serves, and the runtime and
    model for the sessions it starts itself."""
    policy = load_policy(ctx.policy_path, ctx)
    return {
        "BBTG_CTX": ctx.to_json(),
        "BBTG_AGENT": agent.to_json(),
        "BBTG_RUNTIME": runtime_name,
        "BBTG_MODEL": model or "",
        "PYTHONPATH": str(CODE_ROOT),
        # The policy is read by the entry point and, apart from it, by each session's tool server.
        # the folders as they were checked (resolved): nothing is resolved a second time from a path the agent may re-point
        "BBTG_CONTEXT_ADAPTER_PATHS": os.pathsep.join(str(folder) for folder in policy.context.adapter_folders),
        # Names only, never values: the server refuses to start if it cannot see one of
        # these, because it could then not mask that secret in records and notifications.
        "BBTG_SECRET_NAMES": ",".join(
            name for name in policy.secret_env_names if os.environ.get(name)),
    }
