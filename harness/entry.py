"""Starts one run and closes it. Gathers the request and context; decides nothing."""
from __future__ import annotations

from harness.context import MAIN_AGENT, RunContext, build_first_message, build_system_prompt
from harness.modules import list_modules
from harness.policy import load_policy
from harness.records import RecordStore, now_iso
from harness.runtime.base import Runtime, SessionSpec
from harness.sandbox import Sandbox


def run(ctx: RunContext, runtime: Runtime) -> dict:
    policy = load_policy(ctx.policy_path)
    records = RecordStore(ctx.workdir, ctx.run_id, policy.secret_values())
    started_at = now_iso()
    final_text, error, usage = "", None, None
    records.append_session(MAIN_AGENT, "main", None)
    try:
        spec = SessionSpec(build_system_prompt(ctx, policy), ctx.workdir, MAIN_AGENT, ctx)
        message = build_first_message(ctx, policy, list_modules(ctx.project_root))
        result = runtime.start_session(spec).send(message)
        final_text, stop_reason, usage = result.final_text, result.stop_reason, result.usage.to_dict()
    except KeyboardInterrupt:
        stop_reason = "interrupted"
    except Exception as failure:
        stop_reason, error = "error", f"{type(failure).__name__}: {failure}"
    finally:
        Sandbox.remove_for_run(ctx.run_id)
    record = {
        "request": ctx.request,
        "trigger": ctx.trigger,
        "runtime": ctx.runtime_name,
        "started_at": started_at,
        "ended_at": now_iso(),
        "stop_reason": stop_reason,
        "usage": usage,
        "final_text": final_text,
        "error": error,
    }
    return records.write_run(record)
