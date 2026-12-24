"""Starts one run and closes it. Gathers the request and context; decides nothing."""
from __future__ import annotations

from dataclasses import replace

from evaluator.procgroup import Terminated
from harness.limits import read_stop, stop_path, total_usage
from harness.context import MAIN_AGENT, RunContext, build_first_message, build_system_prompt, effective_exposure
from harness.skills import check_skills, list_skills
from harness.policy import load_policy, refuse_unsafe_mounts
from harness.records import RecordStore, now_iso
from harness.runtime.base import Runtime, SessionSpec
from harness.sandbox import Sandbox, host_copy_registry, remove_host_copies_for_run


def run(ctx: RunContext, runtime: Runtime) -> dict:
    policy = load_policy(ctx.policy_path)
    exposure = {"policy": policy.skill_exposure, "used": effective_exposure(policy.skill_exposure, runtime)}
    policy = replace(policy, skill_exposure=exposure["used"])
    refuse_unsafe_mounts(policy, ctx)   # before any session starts, so that a refusal costs nothing
    check_skills(ctx.project_root)
    records = RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values())
    started_at = now_iso()
    final_text, error, usage, cleanup_error = "", None, None, None
    # Written now so that a commit made during the run carries the request as a trace.
    records.write_run({"request": ctx.request, "trigger": ctx.trigger, "runtime": ctx.runtime_name,
                       "started_at": started_at, "ended_at": None, "stop_reason": "in_progress",
                       "skill_exposure": exposure})
    records.append_session(MAIN_AGENT, "main", None)
    try:
        spec = SessionSpec(build_system_prompt(ctx, policy), ctx.workdir, MAIN_AGENT, ctx)
        message = build_first_message(ctx, policy, list_skills(ctx.project_root))
        result = runtime.start_session(spec).send(message)
        final_text, stop_reason, usage = result.final_text, result.stop_reason, result.usage.to_dict()
    except (KeyboardInterrupt, Terminated):
        stop_reason = "interrupted"
    except Exception as failure:
        stop_reason, error = "error", f"{type(failure).__name__}: {failure}"
    finally:
        # Two cleanups, each tried whatever the other does; a failure is written into the record, not raised.
        try:
            Sandbox.remove_for_run(ctx.run_id)
        except Exception as failure:
            cleanup_error = f"the run's containers could not be removed: {type(failure).__name__}: {failure}"
        # Copies on the host that a tool did not get to remove (its server killed): this process removes them.
        copies_left = remove_host_copies_for_run(ctx.run_id, host_copy_registry(ctx.state_dir))
    records.append_session_end(MAIN_AGENT, usage, stop_reason)
    limit_reason = read_stop(ctx.state_dir)
    if limit_reason:
        stop_reason = limit_reason
        stop_path(ctx.state_dir).unlink()
    record = {
        "request": ctx.request,
        "trigger": ctx.trigger,
        "runtime": ctx.runtime_name,
        "started_at": started_at,
        "ended_at": now_iso(),
        "stop_reason": stop_reason,
        "skill_exposure": exposure,
        "usage": total_usage(records.read_all()),
        "final_text": final_text,
        "error": error,
        "host_copies_left_behind": copies_left,
        "cleanup_error": cleanup_error,
    }
    records.write_run(record)
    # Publishing can be refused (for example when .bbtg was replaced by a link); say so.
    record["traces_published"] = records.publish(ctx.workdir)
    written = records.write_run(record)
    if record["traces_published"]:
        records.publish(ctx.workdir)
    return written
