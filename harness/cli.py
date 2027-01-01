"""Command-line entry point. Parses arguments and starts a run; nothing more."""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path

from evaluator.procgroup import Terminated, sigterm_raises
from harness.context import RunContext
from harness.policy import Policy, load_policy

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNTIME = "claude"


def make_runtime(name: str, model: str | None, *, outermost: bool):
    """The one place that maps a runtime name to its adapter.

    outermost: the runtime starts the run's outermost agent session (the process that owns the run, main below);
    a delegated session's runtime (harness/runtime/mcp_server.py) is made with False. No default, so that every
    caller says which it is.
    """
    if name == "claude":
        from harness.runtime.claude_cli import ClaudeCliRuntime

        return ClaudeCliRuntime(model=model, outermost=outermost)
    if name == "kiro":
        from harness.runtime.kiro_cli import KiroCliRuntime

        return KiroCliRuntime(model=model, outermost=outermost)
    raise ValueError(f"unknown runtime: {name} (--runtime takes claude or kiro)")


class stop_signals_raise:
    """While active (main thread only), SIGTERM and SIGHUP raise Terminated instead of ending the process outright.

    SIGTERM through procgroup.sigterm_raises; SIGHUP (a terminal that hangs up) the same way, here, since the
    evaluator's module stays as it is. SIGINT raises KeyboardInterrupt already (Python's own handler). A signal the
    process was started ignoring (`nohup` ignores SIGHUP) is left ignored.
    """

    def __enter__(self):
        main_thread = threading.current_thread() is threading.main_thread()
        self.terminate = None
        if main_thread and signal.getsignal(signal.SIGTERM) is not signal.SIG_IGN:
            self.terminate = sigterm_raises().__enter__()
        self.hang_up = main_thread and signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN
        if self.hang_up:
            self.previous = signal.signal(signal.SIGHUP, self._raise)
        return self

    def __exit__(self, *details) -> None:
        if self.hang_up:
            signal.signal(signal.SIGHUP, self.previous if self.previous is not None else signal.SIG_DFL)
        if self.terminate is not None:
            self.terminate.__exit__(*details)

    @staticmethod
    def _raise(_signal_number, _frame) -> None:
        raise Terminated("SIGHUP")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="bbtg")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="요청 하나를 에이전트에게 넘겨 실행한다")
    run.add_argument("--workdir", required=True, type=Path, help="대상 저장소의 사본")
    request = run.add_mutually_exclusive_group(required=True)
    request.add_argument("--request", help="요청 본문")
    request.add_argument("--request-file", type=Path, help="요청 본문이 든 파일")
    run.add_argument("--trigger", default="manual", choices=["manual", "pr"], help="실행을 일으킨 것. 기본은 manual")
    run.add_argument("--base", help="기준 커밋")
    run.add_argument("--head", help="대상 커밋")
    run.add_argument("--pr", type=int, help="PR 번호")
    run.add_argument("--repo", help="저장소 (OWNER/NAME)")
    run.add_argument("--policy", type=Path, help="정책 파일. 기본은 <project-root>/policy/policy.yaml")
    run.add_argument("--project-root", type=Path, default=DEFAULT_PROJECT_ROOT,
                     help="agent/, skills/, policy/가 있는 폴더. 기본은 이 저장소")
    run.add_argument("--runtime", default=DEFAULT_RUNTIME, help="런타임 이름. claude(기본) 또는 kiro")
    run.add_argument("--model", help="런타임에 넘길 모델 이름")
    return parser.parse_args(argv)


def resolve_model(args: argparse.Namespace, policy: Policy) -> str:
    """The model of the run's sessions: --model, or else the policy's. A blank argument, an unset shell variable perhaps, is refused like a
    blank agent.model."""
    if args.model is None:
        return policy.model
    if not args.model.strip():
        raise ValueError(f"--model must be the name of a model or auto, got {args.model!r}")
    return args.model


def build_context(args: argparse.Namespace) -> RunContext:
    if args.request_file is not None:
        request = args.request_file.read_text(encoding="utf-8")
    else:
        request = args.request
    project_root = args.project_root.resolve()
    workdir = args.workdir.resolve()
    if not workdir.is_dir():
        raise ValueError(f"the working folder given with --workdir is not a folder: {workdir}")
    policy_path = (args.policy or project_root / "policy" / "policy.yaml").resolve()
    # The agent can write anything inside the working folder. If the policy, the harness code
    # or the run state lay inside it, the agent could rewrite them.
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    state_dir = project_root / ".run-state" / run_id
    code_root = Path(__file__).resolve().parents[1]
    for name, path in (("project root", project_root), ("policy file", policy_path),
                       ("harness code", code_root), ("run state", state_dir)):
        if path == workdir or workdir in path.parents:
            raise ValueError(f"the {name} ({path}) must lie outside the working folder ({workdir})")
    return RunContext(
        run_id=run_id,
        workdir=workdir,
        project_root=project_root,
        policy_path=policy_path,
        runtime_name=args.runtime,
        request=request,
        state_dir=state_dir,
        trigger={"kind": args.trigger, "base": args.base, "head": args.head, "pr": args.pr,
                 "repo": args.repo},
    )


def main(argv: list[str] | None = None) -> int:
    """Runs one request and prints its summary. Exit 0 only for a completed run that left nothing behind; 1 for any
    other run, also a completed one whose containers or host copies could not all be removed, or during whose
    cleanup a stop signal arrived (each told on stderr in a `bbtg:` line); 2 for a request refused before any session.
    A cost limit found reached or uncountable only after the run had ended is told in a `bbtg:` line too and leaves
    the exit code as it is. The reason of a run that ended in an error without a final text is told in such a line.

    SIGTERM, SIGHUP and SIGINT to this process while the run lasts end it as interrupted: the agent's processes (the
    outer agent CLI, its tool servers, the CLIs of delegated sessions) are ended, the run's containers and host
    copies are removed and its record is written (harness/runtime/, harness/entry.py). How they are ended is up to the
    adapter: those of claude are all in one process group, which is ended; kiro starts groups of its own, so its
    adapter finds the descendants of its CLI and ends each of them (harness/runtime/proctree.py). A signal sent to
    this process's group reaches this process and is handled the same way (the outer agent CLI, in a session of its
    own, does not get it directly). A signal this process was started ignoring (`nohup`) stays ignored. Not covered:
    this process killed with no chance to run (SIGKILL to it or to its group, power loss: the agent's processes are
    then orphaned); a signal before the run exists or after it ended.
    """
    from harness.entry import run

    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        ctx = build_context(args)
        model = resolve_model(args, load_policy(ctx.policy_path, ctx))
        runtime = make_runtime(args.runtime, model, outermost=True)
    except (ValueError, FileNotFoundError) as problem:
        print(f"bbtg: {problem}", file=sys.stderr)
        return 2
    stopped_by = None
    try:
        # On the main thread of the process that owns the run: SIGTERM and SIGHUP become Terminated, SIGINT is
        # KeyboardInterrupt; the run ends as interrupted, writes its record, and removes its containers and host
        # copies (harness/entry.py).
        with stop_signals_raise():
            record = run(ctx, runtime)
    except (ValueError, FileNotFoundError) as problem:   # a policy the run refuses, or no goal file: before any session
        print(f"bbtg: {problem}", file=sys.stderr)
        return 2
    except (Terminated, KeyboardInterrupt) as stop:
        # entry.run delivers a signal held back during its cleanup once the record is written: read it from there.
        stopped_by = stop
        record = _written_record(ctx)
        if record is None:
            where = f"left no final record in {ctx.state_dir}" if ctx.state_dir.exists() \
                else "left no final record: it was stopped before it began"
            print(f"bbtg: the run was stopped ({type(stop).__name__}) and {where}", file=sys.stderr)
            return 1
    print(json.dumps({"run_id": ctx.run_id, "stop_reason": record["stop_reason"],
                      "usage": record["usage"]}, ensure_ascii=False))
    print(record["final_text"])
    if record["stop_reason"] == "error" and not record["final_text"].strip():   # or else the text tells it
        reason = " ".join((record.get("error") or "the run ended in an error, and no reason was told").split())
        print(f"bbtg: {reason}", file=sys.stderr)
    problems = _problems_of(record)
    if stopped_by is not None and not record.get("signals_held_back"):
        problems.append(f"the run was stopped after its record was written ({type(stopped_by).__name__})")
    for problem in problems:
        print(f"bbtg: {problem}", file=sys.stderr)
    if record.get("cost_limit_after_end"):   # told only: the work was done, so the exit code stays
        print(f"bbtg: the cost limit was checked again after the run had ended: {record['cost_limit_after_end']}",
              file=sys.stderr)
    return 0 if record["stop_reason"] == "completed" and not problems and stopped_by is None else 1


def _written_record(ctx: RunContext) -> dict | None:
    """The run's final record as written, or None when there is none (the run was stopped before it got there)."""
    from harness.records import RecordStore

    try:
        record = json.loads(RecordStore(ctx.state_dir, ctx.run_id, []).run_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if record.get("stop_reason") not in (None, "in_progress") else None


def _problems_of(record: dict) -> list[str]:
    problems = []
    if record.get("cleanup_error"):
        problems.append(record["cleanup_error"])
    for left in record.get("host_copies_left_behind") or []:
        problems.append(f"a clean copy on the host was left behind: {left}")
    if record.get("signals_held_back"):
        problems.append(f"{', '.join(record['signals_held_back'])} arrived while the run cleaned up; the cleanup was "
                        "finished and the record written first")
    return problems


if __name__ == "__main__":
    raise SystemExit(main())
