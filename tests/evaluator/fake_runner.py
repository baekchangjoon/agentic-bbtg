"""A stand-in for a project's test command: writes JUnit XML reports from a plan file.

Usage: python3 fake_runner.py <plan.json>  (standard library only; the working folder is the repository)

Plan format:

    {
      "runs": [RUN, ...],          the n-th invocation uses runs[n-1]; the last entry repeats after that
      "when_env": {"NAME": RUN},   used instead of runs[...] whenever the variable NAME is set (fault runs)
      "watch_env": ["NAME", ...]   extra variables recorded in env-<n>.json besides the evaluator's own
    }
    RUN = {
      "exit_code": 0,
      "reports": {"<path relative to the working folder>": [["<classname>", "<name>", "<status>"], ...]},
                                   status: passed | failed | error | skipped
      "raw": {"<path>": "<text written as is>"},
      "print_bytes": 0             filler bytes written to standard output
    }

Next to the plan the runner keeps `count` (how many times it ran) and writes `env-<n>.json` with the
variables it received whose names start with BBTG_EVAL_, COMPOSE_PROJECT_NAME, and those named in
`when_env` or `watch_env`. That file is also the trace that the n-th run happened.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from xml.sax.saxutils import quoteattr

CHUNK = b"x" * (1024 * 1024 - 1) + b"\n"
STATUS_ELEMENTS = {"failed": '<failure message="planned"/>', "error": '<error message="planned"/>',
                   "skipped": "<skipped/>", "passed": ""}


def main(plan_path: Path) -> int:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    count_path = plan_path.parent / "count"
    number = int(count_path.read_text()) + 1 if count_path.exists() else 1
    count_path.write_text(str(number))
    recorded = {name: value for name, value in os.environ.items()
                if name.startswith("BBTG_EVAL_") or name == "COMPOSE_PROJECT_NAME"
                or name in plan.get("when_env", {}) or name in plan.get("watch_env", [])}
    (plan_path.parent / f"env-{number}.json").write_text(json.dumps(recorded, indent=2))

    run = next((run for name, run in plan.get("when_env", {}).items() if name in os.environ), None)
    if run is None:
        runs = plan["runs"]
        run = runs[min(number, len(runs)) - 1]
    for relative, cases in run.get("reports", {}).items():
        write(Path(relative), report_xml(cases))
    for relative, text in run.get("raw", {}).items():
        write(Path(relative), text)
    remaining = run.get("print_bytes", 0)
    while remaining > 0:
        piece = CHUNK[:remaining]
        sys.stdout.buffer.write(piece)
        remaining -= len(piece)
    sys.stdout.flush()
    return run.get("exit_code", 0)


def report_xml(cases: list[list[str]]) -> str:
    lines = [f'<testsuite name="fake" tests="{len(cases)}" timestamp="{time.time_ns()}">']
    for class_name, name, status in cases:
        lines.append(f"  <testcase classname={quoteattr(class_name)} name={quoteattr(name)}>"
                     f"{STATUS_ELEMENTS[status]}</testcase>")
    lines.append("</testsuite>")
    return "\n".join(lines) + "\n"


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
