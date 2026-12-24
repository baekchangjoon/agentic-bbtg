"""Command-line entry point. Parses arguments and starts a run; nothing more."""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime
from pathlib import Path

from evaluator.procgroup import sigterm_raises
from harness.context import RunContext

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNTIME = "claude"


def make_runtime(name: str, model: str | None):
    """The one place that maps a runtime name to its adapter."""
    if name == "claude":
        from harness.runtime.claude_cli import ClaudeCliRuntime

        return ClaudeCliRuntime(model=model)
    raise SystemExit(f"unknown runtime: {name}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="bbtg")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="요청 하나를 에이전트에게 넘겨 실행한다")
    run.add_argument("--workdir", required=True, type=Path, help="대상 저장소의 사본")
    request = run.add_mutually_exclusive_group(required=True)
    request.add_argument("--request", help="요청 본문")
    request.add_argument("--request-file", type=Path, help="요청 본문이 든 파일")
    run.add_argument("--trigger", default="manual", choices=["manual", "pr"])
    run.add_argument("--base", help="기준 커밋")
    run.add_argument("--head", help="대상 커밋")
    run.add_argument("--pr", type=int, help="PR 번호")
    run.add_argument("--repo", help="저장소 (OWNER/NAME)")
    run.add_argument("--policy", type=Path, help="정책 파일. 기본은 <project-root>/policy/policy.yaml")
    run.add_argument("--project-root", type=Path, default=DEFAULT_PROJECT_ROOT)
    run.add_argument("--runtime", default=DEFAULT_RUNTIME)
    run.add_argument("--model", help="런타임에 넘길 모델 이름")
    return parser.parse_args(argv)


def build_context(args: argparse.Namespace) -> RunContext:
    if args.request_file is not None:
        request = args.request_file.read_text(encoding="utf-8")
    else:
        request = args.request
    project_root = args.project_root.resolve()
    workdir = args.workdir.resolve()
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
    from harness.entry import run

    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        ctx = build_context(args)
    except ValueError as problem:
        print(f"bbtg: {problem}", file=sys.stderr)
        return 2
    runtime = make_runtime(args.runtime, args.model)
    try:
        # SIGTERM becomes Terminated here, on the main thread of the process that owns the run: the run ends as
        # interrupted, writes its record, and removes its containers and host copies (harness/entry.py).
        with sigterm_raises():
            record = run(ctx, runtime)
    except ValueError as problem:   # a policy the run refuses before any session starts
        print(f"bbtg: {problem}", file=sys.stderr)
        return 2
    print(json.dumps({"run_id": ctx.run_id, "stop_reason": record["stop_reason"],
                      "usage": record["usage"]}, ensure_ascii=False))
    print(record["final_text"])
    return 0 if record["stop_reason"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
