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


def _run(args: argparse.Namespace) -> int:
    """``run``: one trigger end to end (see RUN_EPILOG for the exit codes)."""
    import json
    from pathlib import Path

    from agentic_bbtg import pipeline

    missing = [f"--{n.replace('_', '-')}" for n in ("repo", "trigger", "event", "org_policy",
                                                     "run_id")
               if getattr(args, n) is None]
    if missing:
        print(f"{PROG} run: missing {', '.join(missing)}", file=sys.stderr)
        return EXIT_USAGE
    try:
        event = json.loads(Path(args.event).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"{PROG} run: --event: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if not Path(args.org_policy).is_file():
        print(f"{PROG} run: --org-policy: no such file", file=sys.stderr)
        return EXIT_USAGE
    services = pipeline.Services(create_pr=bool(args.create_pr))
    try:
        result = pipeline.run_trigger(
            repo=args.repo, remote=args.remote, trigger=args.trigger, event=event,
            org_policy=args.org_policy, run_id=args.run_id, state_dir=args.state_dir,
            services=services, resume=args.resume)
    except pipeline.UsageError as exc:
        print(f"{PROG} run: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except Exception as exc:  # before the run started: workspace, lock, git
        print(f"{PROG} run: environment problem: {type(exc).__name__}: {exc}", file=sys.stderr)
        return pipeline.EXIT_ENVIRONMENT
    print(json.dumps({"run_id": result.run_id, "exit": result.exit_code,
                      "status": result.status, "head": result.head,
                      "work_branch": result.work_branch,
                      "pull_request": result.pull_request, "notes": result.notes},
                     ensure_ascii=False))
    return result.exit_code


def _add_run_arguments(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--repo", help="the checkout of the target repository (read only)")
    cmd.add_argument("--remote", help="the git remote holding the branches and record refs "
                                      "(default: the checkout's origin)")
    cmd.add_argument("--trigger", choices=("pr", "schedule", "release_tag", "manual"))
    cmd.add_argument("--event", help="the trigger event (JSON file)")
    cmd.add_argument("--org-policy", dest="org_policy", help="the organisation policy (YAML)")
    cmd.add_argument("--run-id", dest="run_id")
    cmd.add_argument("--resume", action="store_true",
                     help="no-op, kept for scripts: a run id on the same commit always "
                          "goes on from its progress")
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
        cmd = sub.add_parser(name, help=help_text, description=help_text,
                             epilog=RUN_EPILOG if name == "run" else None)
        if name == "run":
            _add_run_arguments(cmd)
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
