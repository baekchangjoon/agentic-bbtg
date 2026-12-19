"""Command-line entry point for ``agentic-bbtg``."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from agentic_bbtg import __version__

PROG = "agentic-bbtg"

# Exit code for subcommands that exist but have no implementation yet.
EXIT_NOT_IMPLEMENTED = 3

SUBCOMMANDS = {
    "run": "run the pipeline for one trigger",
    "run-declarative": "run one trigger with a policy and a guard: the agent chooses its "
                       "own tool calls (host mode only)",
    "validate-config": "validate the merged configuration",
    "records": "inspect decision records",
    "ledger": "inspect the budget ledger",
    "context": "inspect or refresh the persisted context",
}


def _not_implemented(args: argparse.Namespace) -> int:
    print(f"{PROG} {args.command}: not implemented yet", file=sys.stderr)
    return EXIT_NOT_IMPLEMENTED


EXIT_USAGE = 2

RUN_EPILOG = ("exit codes: 0 done; 1 a release run whose suite still has failing tests; "
              "2 bad arguments; 4 environment problem (git, ledger, records, build "
              "environment, runner setup, pull request); 5 stopped by a cap.")


DECLARATIVE_EPILOG = ("exit codes: 0 done (also when the agent session was thrown away or "
                      "ended without finish); 2 bad arguments (--resume among them) or policy; "
                      "4 environment problem (container mode, guard state left by an earlier "
                      "run with this run id, agent profile mismatch, runner, git, ledger, "
                      "records); 5 stopped by the session's time limit or a cap.")


def _run(args: argparse.Namespace) -> int:
    """``run`` and ``run-declarative``: one trigger end to end (see RUN_EPILOG and
    DECLARATIVE_EPILOG for the exit codes)."""
    import json
    from pathlib import Path

    from agentic_bbtg import pipeline

    declarative = args.command == "run-declarative"
    missing = [f"--{n.replace('_', '-')}" for n in ("repo", "trigger", "event", "org_policy",
                                                     "run_id")
               if getattr(args, n) is None]
    if missing:
        print(f"{PROG} {args.command}: missing {', '.join(missing)}", file=sys.stderr)
        return EXIT_USAGE
    try:
        event = json.loads(Path(args.event).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"{PROG} {args.command}: --event: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if not Path(args.org_policy).is_file():
        print(f"{PROG} {args.command}: --org-policy: no such file", file=sys.stderr)
        return EXIT_USAGE
    if declarative and args.resume:
        print(f"{PROG} {args.command}: --resume is not supported: a run id is used once; "
              "use a new --run-id", file=sys.stderr)
        return EXIT_USAGE
    if declarative and args.policy is not None and not Path(args.policy).is_file():
        print(f"{PROG} {args.command}: --policy: no such file", file=sys.stderr)
        return EXIT_USAGE
    services = pipeline.Services(create_pr=bool(args.create_pr))  # looked up at call time
    try:
        if declarative:
            from agentic_bbtg.declarative.run import run_declarative_trigger
            result = run_declarative_trigger(
                repo=args.repo, remote=args.remote, trigger=args.trigger, event=event,
                org_policy=args.org_policy, run_id=args.run_id, state_dir=args.state_dir,
                services=services, policy_path=args.policy)
        else:
            result = pipeline.run_trigger(
                repo=args.repo, remote=args.remote, trigger=args.trigger, event=event,
                org_policy=args.org_policy, run_id=args.run_id, state_dir=args.state_dir,
                services=services, resume=args.resume)
    except pipeline.UsageError as exc:
        print(f"{PROG} {args.command}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except Exception as exc:  # before the run started: workspace, lock, git
        print(f"{PROG} {args.command}: environment problem: {type(exc).__name__}: {exc}", file=sys.stderr)
        return pipeline.EXIT_ENVIRONMENT
    print(json.dumps({"run_id": result.run_id, "exit": result.exit_code,
                      "status": result.status, "head": result.head,
                      "work_branch": result.work_branch,
                      "pull_request": result.pull_request, "notes": result.notes},
                     ensure_ascii=False))
    return result.exit_code


def _add_run_arguments(cmd: argparse.ArgumentParser, declarative: bool = False) -> None:
    cmd.add_argument("--repo", help="the checkout of the target repository (read only)")
    cmd.add_argument("--remote", help="the git remote holding the branches and record refs "
                                      "(default: the checkout's origin)")
    cmd.add_argument("--trigger", choices=("pr", "schedule", "release_tag", "manual"))
    cmd.add_argument("--event", help="the trigger event (JSON file)")
    cmd.add_argument("--org-policy", dest="org_policy", help="the organisation policy (YAML)")
    cmd.add_argument("--run-id", dest="run_id")
    cmd.add_argument("--resume", action="store_true",
                     help=("not supported (exit 2): a run id is used once, and a state "
                           "directory that holds guard state of this run id is refused "
                           "(exit 4); use a new --run-id") if declarative else
                          ("no-op, kept for scripts: a run id on the same commit always "
                           "goes on from its progress"))
    cmd.add_argument("--state-dir", dest="state_dir",
                     help="where the run keeps its mirror and buffers between attempts")
    pr = cmd.add_mutually_exclusive_group()
    pr.add_argument("--dry-run", dest="create_pr", action="store_false", default=False,
                    help="describe the pull request instead of opening it (default)")
    pr.add_argument("--create-pr", dest="create_pr", action="store_true",
                    help="open the pull request with gh")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description=__doc__)
    parser.add_argument(
        "--version", action="version", version=f"{PROG} {__version__}"
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    for name, help_text in SUBCOMMANDS.items():
        epilog = {"run": RUN_EPILOG, "run-declarative": DECLARATIVE_EPILOG}.get(name)
        cmd = sub.add_parser(name, help=help_text, description=help_text, epilog=epilog)
        if name in ("run", "run-declarative"):
            _add_run_arguments(cmd, declarative=name == "run-declarative")
            if name == "run-declarative":
                cmd.add_argument("--policy", help="the policy file (YAML): goal, constraints, "
                                                  "preferences, tools and their conditions "
                                                  "(default: the packaged policy)")
            cmd.set_defaults(handler=_run)
        else:
            cmd.set_defaults(handler=_not_implemented)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse exits on --version, --help and errors
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    return args.handler(args)
