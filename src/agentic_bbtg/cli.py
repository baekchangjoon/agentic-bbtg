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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description=__doc__)
    parser.add_argument(
        "--version", action="version", version=f"{PROG} {__version__}"
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    for name, help_text in SUBCOMMANDS.items():
        cmd = sub.add_parser(name, help=help_text, description=help_text)
        cmd.set_defaults(handler=_not_implemented)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse exits on --version, --help and errors
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    return args.handler(args)
