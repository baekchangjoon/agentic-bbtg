"""``agentic-bbtg`` CLI with a scripted build double, for the run-declarative e2e tests.

The same idea as ``tests/e2e/harness/entry.py``: everything is production (argument
parsing, exit codes, configuration, rule table, guard, MCP proxy, session, gates,
records, git) except the place generated tests are built and run, which needs
containers. Here that place is :class:`DeclarativeBuild`, whose outcomes come from
a JSON file a test writes (``AGENTIC_BBTG_DECL_BUILD``). The file is read by this
process only; it is never put in the snapshot.

The plan file (every key optional)::

    {"sut": {"<case id>": 404},
     "compile_errors": ["<case id>"],
     "probe": {"status": 404, "headers": {"Content-Type": "application/json"},
               "body": "{}"}}

* ``sut``: the status code the SUT double answers a case with. A test run reads the
  generated class as it is in the tree being built and fails every ``@Test`` whose
  ``response.then().statusCode(N)`` differs from the SUT's answer, with RestAssured's
  message (``Expected status code <N> but was <M>``). A case that is not listed gets
  the status its test expects, so it passes. The outcome follows the spec the agent
  wrote, not the number of Maven calls: a corrected spec passes, an unchanged one
  fails again.
* ``compile_errors``: ``test-compile`` fails while a generated test in the tree has
  a case with one of these ids.
* ``probe``: what ``probe`` answers (default: 200 with an empty body).

Usage: ``python tests/declarative/e2e_entry.py run-declarative <arguments of run>``.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from xml.sax.saxutils import quoteattr

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from e2e.harness.entry import E2EBuild  # noqa: E402

BUILD_PLAN_ENV = "AGENTIC_BBTG_DECL_BUILD"
GENERATED_MARK = "agentic-bbtg-generated"
_CASE = re.compile(r"@Test\b.*?\bvoid\s+([A-Za-z_]\w*)\s*\(.*?"
                   r"response\.then\(\)\.statusCode\((\d+)\)", re.DOTALL)


def load_build_plan() -> dict:
    path = os.environ.get(BUILD_PLAN_ENV)
    if not path:
        return {}
    plan = json.loads(Path(path).read_text("utf-8"))
    if not isinstance(plan, dict):
        raise ValueError(f"{BUILD_PLAN_ENV}: the build plan must be an object")
    return plan


def cases_of(source: str) -> list[tuple[str, int]]:
    """(case id, expected status) of every generated ``@Test`` in ``source``."""
    return [(name, int(status)) for name, status in _CASE.findall(source)]


class ScriptedMaven:
    """Maven double: compiles unless told not to; a test run writes the surefire
    report a real run against the SUT double would leave."""

    def __init__(self, root: Path, plan: dict):
        self.root = Path(root)
        self.sut = {str(k): int(v) for k, v in (plan.get("sut") or {}).items()}
        self.compile_errors = set(plan.get("compile_errors") or [])
        self.commands: list[list[str]] = []

    def run(self, command, timeout):
        from agentic_bbtg import gates
        self.commands.append(list(command))
        pom = command[command.index("-f") + 1] if "-f" in command else "pom.xml"
        tree = pom[: -len("pom.xml")].rstrip("/")
        if "test-compile" in command:
            broken = self._broken_case(self.root / tree)
            if broken:
                return gates.BuildResult(
                    returncode=1, seconds=0.1,
                    output="[ERROR] COMPILATION ERROR :\n"
                           f"[ERROR] {broken[0]}:[1,1] error: e2e double: case {broken[1]} "
                           "does not compile\n")
            return gates.BuildResult(returncode=0, output="", seconds=0.1)
        tests = [a.split("=", 1)[1] for a in command if a.startswith("-Dtest=")]
        if not tests:
            return gates.BuildResult(returncode=0, output="", seconds=0.1)
        fqcn = tests[0].split("#")[0]
        source = self.root / tree / "src/test/java" / (fqcn.replace(".", "/") + ".java")
        cases = cases_of(source.read_text("utf-8")) if source.is_file() else []
        body, failures = [], 0
        for name, expected in cases:
            actual = self.sut.get(name, expected)
            failure = ""
            if actual != expected:
                failures += 1
                message = ("1 expectation failed.\n"
                           f"Expected status code <{expected}> but was <{actual}>.\n")
                failure = (f"<failure message={quoteattr(message)} "
                           'type="java.lang.AssertionError">java.lang.AssertionError</failure>')
            body.append(f'<testcase name="{name}" classname="{fqcn}" time="0.1">'
                        f"{failure}</testcase>")
        reports = self.root / tree / "target/surefire-reports"
        reports.mkdir(parents=True, exist_ok=True)
        (reports / f"TEST-{fqcn}.xml").write_text(
            f'<?xml version="1.0"?><testsuite name="{fqcn}" tests="{len(cases)}" '
            f'failures="{failures}" errors="0" skipped="0">{"".join(body)}</testsuite>',
            "utf-8")
        return gates.BuildResult(returncode=1 if failures else 0, output="", seconds=0.1)

    def _broken_case(self, tree: Path) -> tuple[str, str] | None:
        tests = tree / "src/test/java"
        if not self.compile_errors or not tests.is_dir():
            return None
        for path in sorted(tests.rglob("*.java")):
            text = path.read_text("utf-8", errors="replace")
            if GENERATED_MARK not in text:
                continue
            for name, _status in cases_of(text):
                if name in self.compile_errors:
                    return str(path.relative_to(tree)), name
        return None


class DeclarativeBuild(E2EBuild):
    """The e2e build double with a scripted Maven and a scripted ``probe``."""

    def __init__(self, workdir: Path, mirror: Path | None = None, plan: dict | None = None):
        super().__init__(workdir, mirror)
        plan = load_build_plan() if plan is None else plan
        self.runner = ScriptedMaven(workdir, plan)
        probe = plan.get("probe")
        if probe is not None:
            from agentic_bbtg.pipeline import ProbeResponse
            self.probe_response = ProbeResponse(int(probe.get("status", 200)),
                                                dict(probe.get("headers") or {}),
                                                str(probe.get("body", "")))


def main(argv: list[str]) -> int:
    from agentic_bbtg import cli, pipeline

    plan = load_build_plan()
    real_services = pipeline.Services

    def services(**kw):
        kw.setdefault("build_factory",
                      lambda rc: DeclarativeBuild(rc.build_root, rc.mirror, plan))
        return real_services(**kw)

    pipeline.Services = services  # the CLI looks it up at call time
    return cli.main(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
