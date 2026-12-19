"""``agentic-bbtg`` CLI with a build double, for e2e runs without docker.

The pipeline builds and runs generated tests in containers (``containers.build_image``,
``containers.sut``, ``sut.db``, ``sut.wiremock``). The e2e tests are about what the
agent decides and records, so by default they swap only that build place for
:class:`E2EBuild` and keep everything else production: the real argument parsing and
exit codes (:func:`agentic_bbtg.cli.main`), the real runner from the policy
(local-http to the fake model server, or kiro), the real rule table, planner, gates,
records and git. ``AGENTIC_BBTG_E2E_BUILD=real`` runs the plain CLI instead
(``driver.run_command``), which needs the organisation policy's container settings.

Knobs (environment, set by the scenario's ``build:`` key):

* ``AGENTIC_BBTG_E2E_FAIL_RUNS``: the first n generated-test runs report a failing case.
* ``AGENTIC_BBTG_E2E_SUITE_FAILED``: extra failing tests in every suite run.

A suite run (run-all, run-selected, the sandbox run) reads the test sources of the
commit from the run's mirror and fails the tests that :mod:`.target_repo` wrote to
fail (an ``assertEquals(200, 404`` or a socket to port 1), so failure-driven rules
(triage, environment stop) see what a real Maven run would report.
* ``AGENTIC_BBTG_E2E_BASE_COVERAGE_ERROR``: base coverage cannot be measured.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

_TEST_METHOD = re.compile(r"@Test\b[^;{]*?void\s+([A-Za-z_]\w*)\s*\(")
_PACKAGE = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.MULTILINE)
_FAILS = ('assertEquals(200, 404', 'new java.net.Socket("127.0.0.1", 1)')
SOURCE = "e2e/fixture/OwnerController.java"


def _int(name: str) -> int:
    try:
        return int(os.environ.get(name, "0"))
    except ValueError:
        return 0


class E2EMaven:
    """Compiles everything; a test run writes a surefire report for every @Test."""

    def __init__(self, root: Path, fail_runs: int):
        self.root = root
        self.fail_runs = fail_runs

    def run(self, command, timeout):
        from agentic_bbtg import gates
        pom = command[command.index("-f") + 1] if "-f" in command else "pom.xml"
        tree = pom[: -len("pom.xml")].rstrip("/")
        if "test-compile" in command:
            return gates.BuildResult(returncode=0, output="")
        tests = [a.split("=", 1)[1] for a in command if a.startswith("-Dtest=")]
        if not tests:
            return gates.BuildResult(returncode=0, output="")
        fqcn = tests[0].split("#")[0]
        src = self.root / tree / "src/test/java" / (fqcn.replace(".", "/") + ".java")
        cases = _TEST_METHOD.findall(src.read_text("utf-8")) if src.is_file() else []
        reports = self.root / tree / "target/surefire-reports"
        reports.mkdir(parents=True, exist_ok=True)
        fail = self.fail_runs > 0
        self.fail_runs -= 1
        body = "".join(f'<testcase name="{c}" classname="{fqcn}" time="0.1">'
                       + ('<failure message="e2e">x</failure>' if fail and i == 0 else "")
                       + "</testcase>" for i, c in enumerate(cases))
        (reports / f"TEST-{fqcn}.xml").write_text(
            f'<?xml version="1.0"?><testsuite name="{fqcn}" tests="{len(cases)}" '
            f'failures="{1 if fail else 0}" errors="0" skipped="0">{body}</testsuite>',
            "utf-8")
        return gates.BuildResult(returncode=0, output="", seconds=0.1)


class E2ECoverage:
    """Each test covers one line of its own, so every generated test adds coverage."""

    def read(self, runner, tree, module, test_ids, *, classes_tree):
        from agentic_bbtg import gates
        out = {}
        for t in test_ids:
            line = 100 + int(hashlib.sha256(t.encode()).hexdigest()[:6], 16) % 10_000
            out[t] = gates.Coverage(frozenset({(SOURCE, line)}), {})
        return out


def _git(mirror: Path, *args: str) -> str:
    return subprocess.run(["git", "--git-dir", str(mirror), *args], capture_output=True,
                          text=True, check=True).stdout


def suite_results(mirror: Path, commit: str) -> tuple[list[str], list[str]]:
    """(all test ids, failing test ids) of the Java tests in ``commit``."""
    every, failing = [], []
    names = _git(mirror, "ls-tree", "-r", "--name-only", commit).splitlines()
    for path in names:
        if "src/test/java/" not in path or not path.endswith(".java"):
            continue
        text = _git(mirror, "cat-file", "-p", f"{commit}:{path}")
        m = _PACKAGE.search(text)
        fqcn = ((m.group(1) + ".") if m else "") + Path(path).stem
        fails = any(f in text for f in _FAILS)
        for method in _TEST_METHOD.findall(text):
            every.append(f"{fqcn}#{method}")
            if fails:
                failing.append(f"{fqcn}#{method}")
    return every, failing


class E2EBuild:
    generation_problem = None

    def __init__(self, workdir: Path, mirror: Path | None = None):
        self.workdir = workdir
        self.mirror = mirror
        self.runner = E2EMaven(workdir, _int("AGENTIC_BBTG_E2E_FAIL_RUNS"))
        self.coverage_reader = E2ECoverage()
        self.suite_failed = _int("AGENTIC_BBTG_E2E_SUITE_FAILED")
        self.probe_response = None  # None: 200 with an empty body
        self.probes: list[tuple[str, str, dict, float]] = []

    def probe(self, method, path, headers, timeout):
        """The configured ``probe_response``; never goes through ``E2EMaven``."""
        from agentic_bbtg.pipeline import ProbeResponse
        self.probes.append((method, path, dict(headers), timeout))
        return self.probe_response or ProbeResponse(200, {}, "")

    def measure_base_coverage(self, commit):
        from agentic_bbtg import gates
        if os.environ.get("AGENTIC_BBTG_E2E_BASE_COVERAGE_ERROR"):
            raise gates.CoverageError("e2e: base coverage unavailable")
        return gates.Coverage(frozenset({(SOURCE, 1)}), {})

    def run_tests(self, kind, targets, commit):
        every, failing = suite_results(self.mirror, commit) if self.mirror else ([], [])
        extra = [f"e2e.fixture.OwnerControllerTest#t{i}" for i in range(self.suite_failed)]
        executed = len(every) + len(extra)
        failed = failing + extra
        return {"executed": executed, "passed": executed - len(failed), "failed": len(failed),
                "skipped": 0, "failed_tests": failed}

    def close(self):
        pass


def main(argv: list[str]) -> int:
    from agentic_bbtg import cli, pipeline

    real_services = pipeline.Services

    def services(**kw):
        kw.setdefault("build_factory", lambda rc: E2EBuild(rc.build_root, rc.mirror))
        return real_services(**kw)

    pipeline.Services = services  # cli._run looks it up at call time
    return cli.main(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
