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
                                   status: passed | failed | error | skipped | failed-untyped | failed:<type>
                                   (failed is an assertion failure as Surefire writes it: typed
                                   org.opentest4j.AssertionFailedError; failed:<type> gives another type)
      "raw": {"<path>": "<text written as is>"},
      "shell": "<bash snippet>",   run first, with the runner's environment (so with $BBTG_EVAL_RUN_ID and
                                   $COMPOSE_PROJECT_NAME), in the working folder; a non-zero status ends
                                   the runner with exit code 96
      "print_bytes": 0,            filler bytes written to standard output
      "coverage": ["<class>#<method>.exec", ...],
                                   files created in $BBTG_EVAL_COVERAGE_DIR (the run fails with exit code 97
                                   when the variable is missing)
      "coverage_source": {"<name>": "<path of a fixture file>"},
                                   a listed name gets that file's bytes; otherwise COVERAGE_PLACEHOLDER
      "coverage_empty": ["<name>", ...],
                                   listed names are created with zero bytes
      "symlink": {"<path>": "<target>"}
                                   after the reports, the path (file or folder) is replaced by a link to target
    }

Next to the plan the runner keeps `count` (how many times it ran) and writes `env-<n>.json` with the
variables it received whose names start with BBTG_EVAL_, COMPOSE_PROJECT_NAME, and those named in
`when_env` or `watch_env`. That file is also the trace that the n-th run happened.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from xml.sax.saxutils import quoteattr

CHUNK = b"x" * (1024 * 1024 - 1) + b"\n"
COVERAGE_PLACEHOLDER = b"fake coverage\n"
NO_COVERAGE_DIR = 97
SHELL_FAILED = 96
ASSERTION_TYPE = "org.opentest4j.AssertionFailedError"
STATUS_ELEMENTS = {"failed": f'<failure message="planned" type="{ASSERTION_TYPE}"/>',
                   "failed-untyped": '<failure message="planned"/>',
                   "error": '<error message="planned" type="java.lang.IllegalStateException"/>',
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
    if run.get("shell") and subprocess.run(["bash", "-c", run["shell"]]).returncode != 0:
        return SHELL_FAILED
    for relative, cases in run.get("reports", {}).items():
        write(Path(relative), report_xml(cases))
    for relative, text in run.get("raw", {}).items():
        write(Path(relative), text)
    if run.get("coverage"):
        folder = os.environ.get("BBTG_EVAL_COVERAGE_DIR")
        if not folder:
            return NO_COVERAGE_DIR
        write_coverage(Path(folder), run)
    for relative, target in run.get("symlink", {}).items():
        replace_with_link(Path(relative), target)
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
                     f"{status_element(status)}</testcase>")
    lines.append("</testsuite>")
    return "\n".join(lines) + "\n"


def status_element(status: str) -> str:
    if status.startswith("failed:"):
        return f'<failure message="planned" type={quoteattr(status.split(":", 1)[1])}/>'
    return STATUS_ELEMENTS[status]


def write_coverage(folder: Path, run: dict) -> None:
    sources = run.get("coverage_source", {})
    empty = set(run.get("coverage_empty", []))
    for name in run["coverage"]:
        if name in empty:
            content = b""
        elif name in sources:
            content = Path(sources[name]).read_bytes()
        else:
            content = COVERAGE_PLACEHOLDER
        (folder / name).write_bytes(content)


def replace_with_link(path: Path, target: str) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
