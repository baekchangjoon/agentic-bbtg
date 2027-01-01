"""Starts one run and closes it. Gathers the request and context; decides nothing."""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import replace

from evaluator.procgroup import Terminated
from harness.limits import cost_reason, read_stop, refuse_other_cost_unit, stop_path, total_usage
from harness.context import (MAIN_AGENT, RunContext, build_first_message, build_system_prompt, check_goal,
                             effective_exposure)
from harness.skills import check_skills, list_skills
from harness.placement import record_start
from harness.policy import (Limits, Policy, load_policy, refuse_unsafe_mounts, refuse_unsafe_stores,
                            settle_default_service)
from harness.records import RecordStore, now_iso
from harness.runtime.base import Runtime, SessionSpec
from harness.runtime.proctree import read_survivors
from harness.sandbox import Sandbox, host_copy_registry, remove_host_copies_for_run, require_image
from harness.signals import signals_held_back


def run(ctx: RunContext, runtime: Runtime) -> dict:
    ctx = settle_default_service(ctx)   # before the first load; every session is given this context
    policy = load_policy(ctx.policy_path, ctx)
    exposure = {"policy": policy.skill_exposure, "used": effective_exposure(policy.skill_exposure, runtime)}
    policy = replace(policy, skill_exposure=exposure["used"])
    refuse_unsafe_mounts(policy, ctx)   # before any session starts, so that a refusal costs nothing
    refuse_unsafe_stores(policy, ctx)
    cost_unit = getattr(runtime, "cost_unit", "usd")
    refuse_other_cost_unit(policy, cost_unit)
    check_skills(ctx.project_root)
    check_goal(ctx.project_root)
    _refuse_without_repository(ctx, policy)
    require_image(policy.image)   # last: it may pull the image
    records = RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values())
    started_at = now_iso()
    final_text, error, usage, stop_reason, start_record = "", None, None, None, None
    # Written now so that a commit made during the run carries the request as a trace.
    records.write_run({"request": ctx.request, "trigger": ctx.trigger, "runtime": ctx.runtime_name,
                       "started_at": started_at, "ended_at": None, "stop_reason": "in_progress",
                       "skill_exposure": exposure, "cost_unit": cost_unit})
    records.append_session(MAIN_AGENT, "main", None)
    try:
        # Before the first session, so that nothing an agent makes counts as there from the start. In the git
        # container: the working one must not be started first, without the policy's mounts.
        start_record = record_start(ctx.state_dir, Sandbox(ctx.run_id, ctx.workdir, policy.image, kind="git"))
        if start_record is not None:   # told now, before the sessions are paid for; on one line
            print("bbtg: 이 실행은 커밋할 수 없다. 시작할 때 있던 파일을 기록하지 못했다: "
                  + " ".join(records.redact(start_record).split()), file=sys.stderr, flush=True)
        spec = SessionSpec(build_system_prompt(ctx, policy), ctx.workdir, MAIN_AGENT, ctx)
        message = build_first_message(ctx, policy, list_skills(ctx.project_root))
        result = runtime.start_session(spec).send(message)
        final_text, stop_reason, usage = result.final_text, result.stop_reason, result.usage.to_dict()
    except (KeyboardInterrupt, Terminated):
        stop_reason = "interrupted"
    except Exception as failure:
        stop_reason, error = "error", f"{type(failure).__name__}: {failure}"
    finally:
        # From here until the record is written, SIGTERM, SIGINT and SIGHUP do not cut in: they are held back, named
        # in the record, and delivered once all is done (harness.signals); the run is ending anyway. A session that
        # had ended on its own keeps its stop reason.
        with signals_held_back() as held:
            if stop_reason is None:   # cut short by something the clauses above do not take: still recorded
                stop_reason, error = _stop_of(sys.exc_info()[1])
            written = _close(ctx, records, exposure, started_at, stop_reason, final_text, error, usage, start_record,
                             held.arrived, policy.limits, cost_unit)
    return written


def _refuse_without_repository(ctx: RunContext, policy: Policy) -> None:
    """With main_role judge_only the working container does not start without a real .git folder (Sandbox.ensure), so
    no command of a working session and no commit would succeed."""
    git_folder = ctx.workdir / ".git"
    if policy.main_role == "judge_only" and (git_folder.is_symlink() or not git_folder.is_dir()):
        raise ValueError(f"the working folder ({ctx.workdir}) has no .git folder of its own: give --workdir the root "
                         "of a copy made with git clone")


def _stop_of(failure: BaseException | None) -> tuple[str, str | None]:
    if isinstance(failure, (KeyboardInterrupt, Terminated)):
        return "interrupted", None
    return "error", f"{type(failure).__name__}: {failure}"


def _remove_context_state(ctx: RunContext) -> str | None:
    """Removes what the run kept about context stores (copies, half-fetched copies, locks, counts). Returns the text of
    a failure, or None. Touches only state_dir/context, and never through a link."""
    folder = ctx.state_dir / "context"
    if folder.is_symlink():
        return f"the run's context state at {folder} is a link and was left alone"
    if not folder.exists():
        return None

    tried: set[str] = set()

    def inside_state(path: str) -> bool:
        return path == str(folder) or path.startswith(str(folder) + os.sep)

    def make_writable_and_retry(function, path, failure):
        # Removing an entry needs write permission on its directory, not on the entry: only directories are changed,
        # never a file (it may be hard-linked from a repository outside), never a link, never above the folder.
        path = str(path)
        if path in tried or not inside_state(path):
            raise failure
        tried.add(path)
        parent = os.path.dirname(path)
        if inside_state(parent) and os.path.isdir(parent) and not os.path.islink(parent):
            os.chmod(parent, 0o700)
        if os.path.isdir(path) and not os.path.islink(path):
            os.chmod(path, 0o700)
            shutil.rmtree(path, onexc=make_writable_and_retry)   # the directory could not be read before
        else:
            function(path)

    try:
        shutil.rmtree(folder, onexc=make_writable_and_retry)
    except Exception as failure:
        return f"the run's context state at {folder} could not be removed: {type(failure).__name__}: {failure}"
    return None


def _left_by_sessions(ctx: RunContext) -> str | None:
    """What the runtime noted that it could not end or remove when it cleaned up a session, or None. It is not looked
    for again: some of it may have ended since."""
    try:
        left = read_survivors(ctx.state_dir)
    except OSError as failure:
        return f"the list of what agent sessions left could not be read: {type(failure).__name__}: {failure}"
    # a delegated session and the main one may both have noted the same process
    return f"left when an agent session was cleaned up: {', '.join(dict.fromkeys(left))}" if left else None


def _close(ctx: RunContext, records: RecordStore, exposure: dict, started_at: str, stop_reason: str,
           final_text: str, error: str | None, usage: dict | None, start_record: str | None,
           signals_held_back: list[str], limits: Limits, cost_unit: str) -> dict:
    """Removes what the run left and writes its final record. Never raises for a cleanup that fails: that goes into
    the record. start_record is why the starting files could not be recorded, or None. signals_held_back is the live
    list of signals held back meanwhile; each write takes it as it is."""
    container_error = None
    # Two cleanups, each tried whatever the other does; a failure is written into the record, not raised.
    try:
        Sandbox.remove_for_run(ctx.run_id)
    except Exception as failure:
        container_error = f"the run's containers could not be removed: {type(failure).__name__}: {failure}"
    # Copies on the host that a tool did not get to remove (its server killed): this process removes them.
    copies_left = remove_host_copies_for_run(ctx.run_id, host_copy_registry(ctx.state_dir))
    problems = [container_error, _remove_context_state(ctx), _left_by_sessions(ctx)]
    cleanup_error = "; ".join(problem for problem in problems if problem) or None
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
        "start_record": start_record,
        "usage": total_usage(records.read_all(), cost_unit, ended=True),
        "cost_unit": cost_unit,
        "final_text": final_text,
        "error": error,
        "host_copies_left_behind": copies_left,
        "cleanup_error": cleanup_error,
        "signals_held_back": signals_held_back,
    }
    # The main session ends last, so its credits are first seen here: the work is done, the excess is only told.
    if stop_reason == "completed" and cost_unit == "credits":
        late = cost_reason(limits, record["usage"], cost_unit)
        if late:
            record["cost_limit_after_end"] = late
    records.write_run(record)
    # Publishing can be refused (for example when .bbtg was replaced by a link); say so.
    record["traces_published"] = records.publish(ctx.workdir)
    written = records.write_run(record)
    if record["traces_published"]:
        records.publish(ctx.workdir)
    return written
