"""Generation gates and gates.json (spec stage 5 '검수와 목표 판정'; plan Task 22).

A generated test is accepted only when every gate passes, in this order:

1. ``paths``: the commit holding the generated files changes only module test
   directories and ``.agentic-bbtg/manifest/`` (:mod:`guardrails.paths`,
   against the orchestrator's starting commit ``base``).
2. ``static``: the generated Java has no dangerous code
   (:mod:`guardrails.static_check`; engine ``builtin`` until the semgrep rules
   are proven on a semgrep host).
3. ``compile``: ``mvn test-compile`` of the checked commit.
4. ``template``: the committed files are exactly what :func:`render.render`
   produced (byte for byte), carry the generator marker, and the template's
   contract is there (``@Tag("bbtg-generated")``, pjacoco extension and
   filter, setup/teardown files, isolation key, one ``@Test`` per case, a
   manifest naming the template version and digest).
5. ``green``: the generated class passes ``gates.green_runs`` (default 3)
   consecutive runs on the same commit. A failure after a pass is ``flaky``
   (불안정), a failure on the first run ``failing``; a skipped or missing case
   fails too (a test that did not run proves nothing).
6. ``coverage``: pjacoco's per-test coverage. Every test id must have its own
   ``<FQCN>#<case>.exec`` (a missing one, or one whose pjacoco sidecar is not
   ``complete``, fails: attribution broke and the test's coverage cannot be
   trusted), and each test id on its own must cover at least one line or
   branch that the base did not (the ids that do not are named in the detail,
   so the regenerate prompt can name them). The base coverage is a required
   argument: ``None`` fails the gate (``no-baseline``); a caller whose base
   really has no coverage yet passes :data:`EMPTY_COVERAGE`.

``mutation``, ``contract`` and ``unslop`` are recorded as ``skipped``
(``phase-1-scope``): the spec runs mutation on scheduled runs only and the
contract filter and unslop rules come in later phases.

All six gates always run for every template: a template's ``gates`` list
cannot switch one off (a template that leaves one out fails the ``template``
gate). A failing gate stops the later ones (they are ``not-run``), so nothing
is ever built after a path or static failure. A gate that crashes (any
``Exception``) is that gate's fail (``gate-crashed``, with the exception's
type and message, not regenerated), so gates.json is still complete and the
give-up path still runs; only stop signals propagate (``KeyboardInterrupt``,
``SystemExit``, a failed record or ledger write).

The target then goes back to generation: :func:`gate_target` calls the
injected ``regenerate(target, attempt, feedback)`` (Task 23 wires the LLM) and
checks the new files. The number of tries comes from config
``limits.regenerate_loop`` (default 3), read as the total number of attempts
per target, first try included: spec stage 5 says a target that does not pass
"정해진 횟수(3회) 안에" is given up, so 3 means at most three checked attempts
(the first one and two regenerations), and 0 is refused. Failures that new
slot values cannot fix are not regenerated: a path violation or a refused
write (the template decides where files go), a template mismatch, missing
per-test coverage or baseline, crashes, and environment problems (build
timeouts, missing reports, git or reader failures). A target that is given up
gets a decision record (:class:`GiveUpRecorder`, a required argument); a
failure to write it propagates (fail-closed).

Where builds happen. ``workdir`` is the build root, the build container's
only writable mount. Every build step (compile, each GREEN run) gets its own
fresh tree: a new, randomly named directory holding an export of the checked
commit (:func:`export_tree`, from git's object store, never a work tree), so a
build never runs in a tree that tests already wrote to, and a test cannot
plant files in the next tree. Build trees carry no symbolic links: the
repository's links are left out (and listed in the compile gate's detail), so
a build cannot follow one out of its tree. Coverage reports read class files
from the compile tree, where no test has run, not from the GREEN tree the
tests wrote to. The commit itself is made by
:class:`GitMaterializer` in a private scratch directory outside the build root:
an export of ``base``, :func:`render.write_generated` (which refuses files
render() did not make, so agent output is never written), then a commit object
built with a temporary index; no ref, branch or work tree of ``repo`` moves.

Reports the tests could have touched (surefire XML, JaCoCo XML) are read
through :func:`read_in_tree`: every path component is opened with
``O_NOFOLLOW`` from the build root, so a symbolic link planted by a test is
refused instead of followed, and sizes are capped. XML with a DTD subset or
entity declarations is refused.

Build commands go through an injectable :class:`BuildRunner` with the build
root as working directory: :class:`ContainerBuildRunner` (``docker exec`` in
the run's build container, :mod:`guardrails.containers`), :class:`LocalBuildRunner`
(local Maven, for development and the ``maven`` tests; it kills the build's
process group after every step, so nothing a test started in it outlives the
step), or a fake in tests. In the build container, processes a test leaves
behind survive ``docker exec`` (Task 23: stop them after each step or use a
fresh container per GREEN run).
"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

from agentic_bbtg import schemas
from agentic_bbtg.collect import GIT_SAFE, git_env
from agentic_bbtg.generate import render as render_mod
from agentic_bbtg.generate.render import (GeneratedFile, RenderError, Template, WriteError,
                                          generated_marker, output_places, write_generated)
from agentic_bbtg.guardrails import containers as containers_mod
from agentic_bbtg.guardrails import secrets as secret_scan
from agentic_bbtg.guardrails import static_check
from agentic_bbtg.guardrails.paths import DEFAULT_ALLOWED_GLOBS, PathCheckError, check_changed_paths
from agentic_bbtg.ledger import LedgerUnavailable
from agentic_bbtg.records import CODE, Body, DecisionRecord, EvidenceStats, RecordWriteError

GATE_NAMES = ("paths", "static", "compile", "template", "green", "coverage",
              "mutation", "contract", "unslop")
BUILD_GATES = GATE_NAMES[:6]
PHASE1_SKIPPED = GATE_NAMES[6:]
VALIDATE_GATES = BUILD_GATES[:4]  # run no test (validate_attempt)
RUN_GATES = BUILD_GATES[4:]  # run the tests (run_attempt)
MAX_REGENERATE_LOOP = 100  # sanity bound on limits.regenerate_loop (attempts per target)
DEFAULT_GREEN_RUNS = 3
MAX_GREEN_RUNS = 100
ACTIONS = ("generate", "augment", "regenerate")
STATIC_ENGINE = "builtin"  # semgrep rules not yet proven on a semgrep host (Task 18 ruling)

MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_CHARS = 4000
MAX_FAILURE_MESSAGE_CHARS = 1000  # of one failed case, in the green gate's detail
MAX_FAILURES = 50
# In place of a failed case's message (or name) the run's secret scanner objects to.
WITHHELD_MESSAGE = "[withheld: secret-like content]"
_FULL_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_TEST_ID = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*#[A-Za-z_$][A-Za-z0-9_$]*")
_IDENT = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_MODULE = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9._-]*/)*")
_TREE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*")
_STATUS_MISMATCH = re.compile(r"Expected status code <(\d{3})> but was <(\d{3})>")
_FAILURE_TAGS = ("failure", "error", "rerunFailure", "flakyFailure")
_MISSING_PACKAGE = re.compile(r"package ([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*) does not exist")
_JAVA_ERROR = re.compile(r"\[ERROR\][^\n]*\.java(?::\[\d+,\d+\]|:\d+)")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)


class GateError(Exception):
    """Bad arguments, or the gates cannot run at all (raised, never recorded)."""


class MaterializeError(GateError):
    """The generated files could not be written or committed."""


class RegenerationError(Exception):
    """``regenerate`` could not produce new files; the target is given up."""


class CoverageError(Exception):
    """Coverage could not be read (bad report, bad test id, reader failure)."""


class _EnvironmentProblem(Exception):
    """A build-side failure that new slot values cannot fix."""


# raised inside a gate, these stop the run instead of becoming the gate's fail
_STOP_SIGNALS = (RecordWriteError, LedgerUnavailable)


# ------------------------------------------------------------------ build runners


@dataclass(frozen=True)
class BuildResult:
    returncode: int
    output: str = ""
    seconds: float = 0.0
    timed_out: bool = False


class BuildRunner(Protocol):
    def run(self, command: Sequence[str], timeout: float) -> BuildResult:
        """Run ``command`` with the build root as working directory."""


def _tail(text: str) -> str:
    return text if len(text) <= MAX_OUTPUT_CHARS else "…" + text[-MAX_OUTPUT_CHARS:]


# Each build step runs as the leader of its own session (process group) in the
# build container; when it ends, whatever it left running in that group (a
# forked test JVM, a server a test started) is killed. The container's idle
# process sits in another group and is never touched. The group id goes to a
# file so that a step whose docker CLI timed out can be killed from outside.
STEP_PIDFILE = "/tmp/agentic-bbtg-step.pid"
STEP_SCRIPT = (f'setsid "$@" & pid=$!; echo "$pid" > {STEP_PIDFILE}; wait "$pid"; rc=$?; '
               f'kill -KILL "-$pid" 2>/dev/null; rm -f {STEP_PIDFILE}; exit "$rc"')
STEP_KILL_SCRIPT = (f'p=$(cat {STEP_PIDFILE} 2>/dev/null) && [ -n "$p" ] && '
                    f'kill -KILL "-$p" 2>/dev/null; rm -f {STEP_PIDFILE}; exit 0')
STEP_NAME = "agentic-bbtg-step"


class ContainerBuildRunner:
    """Runs build commands in the run's build container (``docker exec``).

    The container is started (:func:`containers.run`) and torn down by the
    caller. Every command runs as ``sh -c STEP_SCRIPT`` (``setsid``): its own
    process group, killed when the command ends, so no test process outlives
    its step and leaks into the next GREEN run. A timeout kills the docker CLI
    and then the step's group in the container (``STEP_KILL_SCRIPT``). The
    build image needs ``sh`` and ``setsid`` (util-linux or busybox).
    """

    def __init__(self, plan: containers_mod.ContainerPlan,
                 runner: containers_mod.Runner | None = None,
                 clock: Callable[[], float] = time.monotonic):
        if not isinstance(plan, containers_mod.ContainerPlan) or plan.role != "build":
            raise GateError("ContainerBuildRunner takes the build container's plan")
        self.plan = plan
        self.runner = runner or containers_mod.docker_runner
        self.clock = clock

    def run(self, command: Sequence[str], timeout: float) -> BuildResult:
        cmd = containers_mod._check_command(command, "build command")
        argv = self.plan.exec_argv(["sh", "-c", STEP_SCRIPT, STEP_NAME, *cmd])
        start = self.clock()
        try:
            res = self.runner(argv, timeout)
        except containers_mod.ContainerError as exc:
            timed_out = "timed out" in str(exc)
            self._kill_step()
            return BuildResult(-1, str(exc), self.clock() - start, timed_out)
        out = (res.stdout or "") + (res.stderr or "")
        return BuildResult(res.returncode, _tail(out), self.clock() - start)

    def _kill_step(self) -> None:
        """Kill the process group of a step whose docker CLI was stopped."""
        try:
            self.runner(self.plan.exec_argv(["sh", "-c", STEP_KILL_SCRIPT]), 60.0)
        except containers_mod.ContainerError:
            pass  # the teardown removes the container and everything in it


_LOCAL_ENV_KEEP = ("PATH", "HOME", "JAVA_HOME", "M2_HOME", "MAVEN_HOME", "MAVEN_OPTS",
                   "MAVEN_ARGS", "JAVA_TOOL_OPTIONS", "LANG", "LC_ALL", "TZ", "TMPDIR",
                   "USER", "LOGNAME")


class LocalBuildRunner:
    """Runs build commands on this machine (development and ``maven`` tests only:
    no isolation; real gates run in the build container)."""

    def __init__(self, root: Path | str, clock: Callable[[], float] = time.monotonic):
        self.root = Path(root)
        self.clock = clock

    def run(self, command: Sequence[str], timeout: float) -> BuildResult:
        env = {k: os.environ[k] for k in _LOCAL_ENV_KEEP if k in os.environ}
        start = self.clock()
        try:
            proc = subprocess.Popen(list(command), cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    errors="replace", start_new_session=True)
        except OSError as exc:
            return BuildResult(-1, f"cannot run {command[0]}: {exc.strerror}", 0.0)
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, _ = proc.communicate()
            return BuildResult(-1, _tail(out or ""), self.clock() - start, True)
        _kill_group(proc.pid)  # whatever the build left running in its session
        return BuildResult(proc.returncode, _tail(out or ""), self.clock() - start)


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


@dataclass(frozen=True)
class BuildCommands:
    """The Maven command lines the gates run (paths relative to the build root).

    ``-f <tree>/<module>pom.xml`` makes the module directory surefire's working
    directory (generated tests open their SQL and stub files relative to it).
    """

    maven: tuple[str, ...] = ("mvn",)
    maven_args: tuple[str, ...] = ("-B",)
    compile_timeout: float = 1800.0
    test_timeout: float = 1800.0
    reactor: bool = False  # build a module through the root pom (-pl <module> -am)

    def pom(self, tree: str, module: str) -> str:
        return f"{tree}/{module}pom.xml"

    def _project(self, tree: str, module: str) -> list[str]:
        if self.reactor and module:
            return ["-f", f"{tree}/pom.xml", "-pl", module.rstrip("/"), "-am"]
        return ["-f", self.pom(tree, module)]

    def compile(self, tree: str, module: str) -> list[str]:
        return [*self.maven, *self.maven_args, *self._project(tree, module), "test-compile"]

    def suite(self, tree: str) -> list[str]:
        """The whole suite of ``tree`` (base coverage): a failing test does not stop
        the build, so every module runs and leaves its coverage."""
        return [*self.maven, *self.maven_args, "-f", f"{tree}/pom.xml", "test",
                "-Dmaven.test.failure.ignore=true"]

    def test(self, tree: str, module: str, fqcn: str) -> list[str]:
        return [*self.maven, *self.maven_args, *self._project(tree, module), "test",
                f"-Dtest={fqcn}", "-Dsurefire.failIfNoSpecifiedTests=false", "-DfailIfNoTests=false"]


def classify_compile_failure(output: str) -> str:
    """Why ``test-compile`` failed: ``compile-error`` (the generated code; new slot
    values may fix it), ``missing-test-dependency`` (a package the skeleton
    imports is not on the module's test classpath; slots cannot add imports, so
    regenerating cannot help) or ``environment`` (no compiler error at all)."""
    if _MISSING_PACKAGE.search(output):
        return "missing-test-dependency"
    if "COMPILATION ERROR" in output or _JAVA_ERROR.search(output):
        return "compile-error"
    return "environment"


# ------------------------------------------------------------------ reading files the tests could touch


def read_in_tree(root: Path | str, rel: str, limit: int = MAX_REPORT_BYTES) -> bytes | None:
    """Read ``root/rel`` without following any symbolic link; None if it is absent.

    Raises ``OSError`` (``ELOOP`` for a link, ``EFBIG`` for a file over
    ``limit``, ``EINVAL`` for anything but a regular file).
    """
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise OSError(errno.EINVAL, f"bad relative path {rel!r}")
    fd = os.open(os.fspath(root), _DIR_FLAGS)
    try:
        for p in parts[:-1]:
            try:
                nxt = os.open(p, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                return None
            os.close(fd)
            fd = nxt
        try:
            ffd = os.open(parts[-1], _READ_FLAGS, dir_fd=fd)
        except FileNotFoundError:
            return None
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(errno.EINVAL, f"{rel} is not a regular file")
            if st.st_size > limit:
                raise OSError(errno.EFBIG, f"{rel} is larger than {limit} bytes")
            chunks, total = [], 0
            while True:
                b = os.read(ffd, 1 << 20)
                if not b:
                    break
                total += len(b)
                if total > limit:
                    raise OSError(errno.EFBIG, f"{rel} is larger than {limit} bytes")
                chunks.append(b)
            return b"".join(chunks)
        finally:
            os.close(ffd)
    finally:
        os.close(fd)


def _exists_in_tree(root: Path | str, rel: str) -> bool:
    """A regular file at ``rel``, reached without links (stat only)."""
    parts = rel.split("/")
    fd = os.open(os.fspath(root), _DIR_FLAGS)
    try:
        for p in parts[:-1]:
            try:
                nxt = os.open(p, _DIR_FLAGS, dir_fd=fd)
            except (FileNotFoundError, NotADirectoryError):
                return False
            os.close(fd)
            fd = nxt
        try:
            st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, f"{rel} is a symbolic link")
        return stat.S_ISREG(st.st_mode)
    finally:
        os.close(fd)


def _parse_xml(data: bytes, what: str, error: type[Exception],
               encoding: str | None = None) -> ET.Element:
    """``encoding`` overrides the document's own declaration (for text already decoded)."""
    head = data[:4096].upper()
    if b"<!ENTITY" in data.upper() or (b"<!DOCTYPE" in head and b"[" in head.split(b"<!DOCTYPE", 1)[1]
                                         .split(b">", 1)[0]):
        raise error(f"{what}: XML with a DTD subset or entity declarations is refused")
    try:
        return ET.fromstring(data, ET.XMLParser(encoding=encoding) if encoding else None)
    except ET.ParseError as exc:
        raise error(f"{what}: not well-formed XML ({exc})") from None


# ------------------------------------------------------------------ surefire


@dataclass(frozen=True)
class SurefireReport:
    passed: frozenset[str]
    failed: frozenset[str]
    skipped: frozenset[str]


def parse_surefire(data: bytes) -> SurefireReport:
    """Test case results of one surefire ``TEST-<class>.xml`` by method name."""
    root = _parse_xml(data, "surefire report", GateError)
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if not suites:
        raise GateError("surefire report: no testsuite element")
    passed, failed, skipped = set(), set(), set()
    for suite in suites:
        for case in suite.iter("testcase"):
            name = case.get("name") or ""
            if case.find("failure") is not None or case.find("error") is not None or \
                    case.find("rerunFailure") is not None or case.find("flakyFailure") is not None:
                failed.add(name)
            elif case.find("skipped") is not None:
                skipped.add(name)
            else:
                passed.add(name)
    # a case reported twice counts by its worst result
    return SurefireReport(frozenset(passed - failed - skipped), frozenset(failed),
                          frozenset(skipped - failed))


@dataclass(frozen=True)
class CaseFailure:
    """Why one test case failed, as its surefire report says."""

    case: str
    message: str
    expected_status: int | None  # both from RestAssured's "Expected status code <N> but was <M>",
    actual_status: int | None    # None when the message is not of that form


def surefire_failures(xml_text: str | bytes) -> list[CaseFailure]:
    """The failed cases of a surefire report, in report order, with their messages.

    A case counts when it has a ``failure`` or ``error`` (or a rerun or flaky
    one); the first such element speaks for it. ``message`` is its ``message``
    attribute, or its text (the stack trace) when there is none, cut to
    :data:`MAX_FAILURE_MESSAGE_CHARS`. A report that cannot be read (not
    well-formed, or with entity declarations) gives an empty list: this is
    feedback for the next attempt, the verdict stays :func:`parse_surefire`'s.

    A message can quote what the SUT answered, and it ends up in gates.json on
    the records ref, where every write is scanned for secrets and refused on a
    hit. So each message (whole, before it is cut) and each case name passes
    the run's scanner here (:func:`agentic_bbtg.guardrails.secrets.current`);
    one it objects to is replaced by :data:`WITHHELD_MESSAGE`. The case and the
    two status numbers stay. Outside a run no scanner is active and nothing is
    replaced.
    """
    scanner = secret_scan.current()
    try:
        if isinstance(xml_text, str):
            root = _parse_xml(xml_text.encode("utf-8"), "surefire report", GateError, "utf-8")
        else:
            root = _parse_xml(xml_text, "surefire report", GateError)
    except (GateError, ValueError, LookupError):
        return []
    failures = []
    for case in root.iter("testcase"):
        found = next((el for tag in _FAILURE_TAGS if (el := case.find(tag)) is not None), None)
        if found is None:
            continue
        attribute, text = found.get("message") or "", (found.text or "").strip()
        message = attribute or text
        status = _STATUS_MISMATCH.search(attribute) or _STATUS_MISMATCH.search(text)
        if _secret_like(scanner, message):
            message = WITHHELD_MESSAGE
        elif len(message) > MAX_FAILURE_MESSAGE_CHARS:
            message = message[:MAX_FAILURE_MESSAGE_CHARS] + "…"
        name = case.get("name") or ""
        if _secret_like(scanner, name):
            name = WITHHELD_MESSAGE
        failures.append(CaseFailure(name, message,
                                    int(status.group(1)) if status else None,
                                    int(status.group(2)) if status else None))
    return failures


def _secret_like(scanner: secret_scan.Scanner | None, text: str) -> bool:
    """Whether ``scanner`` objects to ``text`` as it is or as JSON writes it
    (the form a records write is scanned in). No scanner: never. A scanner
    that raises counts as a hit."""
    if scanner is None or not text:
        return False
    try:
        return any(scanner.find(form) is not None
                   for form in (text, json.dumps(text), json.dumps(text, ensure_ascii=False)))
    except Exception:  # noqa: BLE001 - when in doubt, withhold
        return True


def green_run(runner: BuildRunner, commands: BuildCommands, root: Path | str, tree: str,
              module: str, fqcn: str, cases: Sequence[str], timeout: float) -> dict:
    """One GREEN run of ``fqcn`` in ``tree``; ``result`` is ``pass`` or why not.

    Results: ``pass``, ``failing`` (a case failed), ``tests-skipped``,
    ``tests-missing`` (a case did not run), ``timeout``, ``unreadable-report``
    (a link, oversize or bad XML where the report should be), ``environment``
    (Maven failed without a report, or failed with every case passing).
    """
    res = runner.run(commands.test(tree, module, fqcn), timeout)
    run: dict[str, Any] = {"seconds": round(res.seconds, 3), "returncode": res.returncode}
    if res.timed_out:
        return {**run, "result": "timeout"}
    rel = f"{tree}/{module}target/surefire-reports/TEST-{fqcn}.xml"
    try:
        data = read_in_tree(root, rel)
        report = None if data is None else parse_surefire(data)
    except (OSError, GateError) as exc:
        return {**run, "result": "unreadable-report", "error": str(exc)[:300]}
    if report is None:
        return {**run, "result": "environment", "output": res.output[-1500:]}
    want = set(cases)
    run.update(passed=sorted(report.passed & want), failed=sorted(report.failed & want),
               skipped=sorted(report.skipped & want),
               missing=sorted(want - report.passed - report.failed - report.skipped))
    if run["failed"]:
        return {**run, "result": "failing"}
    if run["skipped"]:
        return {**run, "result": "tests-skipped"}
    if run["missing"]:
        return {**run, "result": "tests-missing"}
    if res.returncode != 0:
        return {**run, "result": "environment", "output": res.output[-1500:]}
    return {**run, "result": "pass"}


# ------------------------------------------------------------------ coverage


@dataclass(frozen=True)
class Coverage:
    """Covered lines ``(source, line)`` and covered-branch counts per line.

    ``source`` is ``<package path>/<source file>`` as in JaCoCo's XML report.
    JaCoCo reports branches per line only as counts, so a gain in branches is
    the sum over lines of how many more branches are covered than in the base.
    """

    lines: frozenset[tuple[str, int]]
    branches: Mapping[tuple[str, int], int] = field(default_factory=dict)

    def __eq__(self, other: object) -> bool:
        return (isinstance(other, Coverage) and self.lines == other.lines
                and {k: v for k, v in self.branches.items() if v}
                == {k: v for k, v in other.branches.items() if v})

    def __hash__(self) -> int:
        return hash(self.lines)

    @staticmethod
    def union(covs: Iterable["Coverage | None"]) -> "Coverage":
        lines: set = set()
        branches: dict = {}
        for c in covs:
            if c is None:
                continue
            lines |= c.lines
            for k, v in c.branches.items():
                branches[k] = max(branches.get(k, 0), v)
        return Coverage(frozenset(lines), branches)

    def gain_over(self, base: "Coverage") -> tuple[int, int]:
        """(new lines, new branches) compared with ``base``.

        ``base`` must be a :class:`Coverage`; a base with nothing covered is
        :data:`EMPTY_COVERAGE`, never ``None`` (a missing baseline must not
        turn into "everything counts")."""
        if not isinstance(base, Coverage):
            raise CoverageError("no baseline coverage to compare with")
        new_lines = len(self.lines - base.lines)
        new_branches = sum(max(0, v - base.branches.get(k, 0)) for k, v in self.branches.items())
        return new_lines, new_branches


EMPTY_COVERAGE = Coverage(frozenset(), {})
"""The base coverage of a base that has no coverage yet (an explicit choice)."""


def parse_jacoco_xml(data: bytes) -> Coverage:
    """Coverage from a JaCoCo XML report (``jacococli report --xml``)."""
    root = _parse_xml(data, "JaCoCo report", CoverageError)
    if root.tag != "report":
        raise CoverageError("JaCoCo report: root element is not <report>")
    lines: set = set()
    branches: dict = {}
    for pkg in root.iter("package"):
        pname = pkg.get("name") or ""
        for src in pkg.findall("sourcefile"):
            key = f"{pname}/{src.get('name') or ''}".lstrip("/")
            for line in src.findall("line"):
                try:
                    nr = int(line.get("nr", ""))
                    ci = int(line.get("ci", "0"))
                    cb = int(line.get("cb", "0"))
                except ValueError:
                    raise CoverageError(f"JaCoCo report: bad line entry in {key}") from None
                if ci > 0:
                    lines.add((key, nr))
                if cb > 0:
                    branches[(key, nr)] = cb
    return Coverage(frozenset(lines), branches)


class CoverageReader(Protocol):
    def read(self, runner: BuildRunner, tree: str, module: str, test_ids: Sequence[str], *,
             classes_tree: str) -> Mapping[str, Coverage | None]:
        """Per-test coverage of the exec files in ``tree`` (after a GREEN run), with the
        class files of ``classes_tree`` (the compile tree, where no test ran);
        None: no (complete) exec for that id."""


def check_test_id(test_id: Any) -> str:
    if not isinstance(test_id, str) or not _TEST_ID.fullmatch(test_id):
        raise CoverageError(f"bad test id {str(test_id)[:120]!r} (expected <FQCN>#<method>)")
    return test_id


class JacocoCliReader:
    """Reads pjacoco's per-test ``<exec_dir>/<test id>.exec`` with the JaCoCo CLI.

    For every test id with an exec file it runs, through the build runner,
    ``java -jar <cli_jar> report <exec> --classfiles
    <classes_tree>/<module>target/classes --xml
    <tree>/agentic-bbtg-coverage-<n>-<random>.xml`` and parses the XML. pjacoco
    2.0.0's Maven plugin writes per-test files to ``target/pjacoco`` by default
    (``destfile``), named ``<testId>.exec``, with a ``<testId>.json`` sidecar
    whose ``status`` is ``complete``, ``partial`` or ``flush-error``; an exec
    whose sidecar is there but not ``complete`` counts as missing (None). The
    class files come from ``classes_tree`` (the clean compile tree), not from
    the tree the tests wrote to. ``root`` is the build root on this machine
    (the runner's working directory).
    """

    def __init__(self, cli_jar: str, root: Path | str, *, exec_dir: str = "target/pjacoco",
                 classfiles: str = "target/classes", java: str = "java", timeout: float = 600.0,
                 exec_root: str | None = None):
        self.cli_jar = cli_jar
        self.root = Path(root)
        self.exec_dir = exec_dir.strip("/")
        # exec_root: a directory of the build root (relative) that holds every
        # <test id>.exec, whatever tree ran: the SUT's own coverage output
        # (REST black-box tests are measured in the SUT's JVM, not in surefire's).
        if exec_root is not None and (not isinstance(exec_root, str)
                                      or not _TREE.fullmatch(exec_root)):
            raise CoverageError(f"bad exec root {str(exec_root)[:120]!r}")
        self.exec_root = exec_root
        self.classfiles = classfiles.strip("/")
        self.java = java
        self.timeout = timeout

    def _complete(self, tid: str, sidecar_rel: str) -> bool:
        try:
            data = read_in_tree(self.root, sidecar_rel, limit=1 << 20)
        except OSError as exc:
            raise CoverageError(f"{tid}: {exc}") from None
        if data is None:
            return True  # no sidecar (plain JaCoCo agent): the exec stands alone
        try:
            meta = json.loads(data)
        except ValueError:
            return False
        return isinstance(meta, dict) and str(meta.get("status", "")).lower() == "complete"

    def read(self, runner, tree, module, test_ids, *, classes_tree):
        ids = [check_test_id(t) for t in test_ids]
        if not isinstance(classes_tree, str) or not _TREE.fullmatch(classes_tree):
            raise CoverageError(f"bad classes tree {str(classes_tree)[:120]!r}")
        out: dict[str, Coverage | None] = {}
        for n, tid in enumerate(ids, 1):
            where = self.exec_root or f"{tree}/{module}{self.exec_dir}"
            exec_rel = f"{where}/{tid}.exec"
            try:
                present = _exists_in_tree(self.root, exec_rel)
            except OSError as exc:
                raise CoverageError(f"{tid}: {exc}") from None
            if not present or not self._complete(tid, f"{where}/{tid}.json"):
                out[tid] = None
                continue
            # in the tree root: the CLI does not create directories; the name is
            # unguessable so a test cannot plant a report there beforehand
            xml_rel = f"{tree}/{new_tree_name(f'agentic-bbtg-coverage-{n}')}.xml"
            res = runner.run([self.java, "-jar", self.cli_jar, "report", exec_rel,
                              "--classfiles", f"{classes_tree}/{module}{self.classfiles}",
                              "--xml", xml_rel], self.timeout)
            if res.returncode != 0 or res.timed_out:
                raise CoverageError(f"{tid}: jacoco report failed: {res.output[-500:]}")
            try:
                data = read_in_tree(self.root, xml_rel)
            except OSError as exc:
                raise CoverageError(f"{tid}: {exc}") from None
            if data is None:
                raise CoverageError(f"{tid}: jacoco wrote no report")
            out[tid] = parse_jacoco_xml(data)
        return out


# ------------------------------------------------------------------ git: export and materialize


def _git(repo: Path, *args: str, data: bytes | None = None, env: Mapping[str, str] | None = None,
         prefix: Sequence[str] | None = None) -> bytes:
    run_env = {**git_env(), "GIT_NO_REPLACE_OBJECTS": "1", **(env or {})}
    argv = ["git", "--no-replace-objects", *GIT_SAFE, "-c", "core.autocrlf=false",
            "-c", "core.safecrlf=false"]
    argv += list(prefix) if prefix is not None else ["-C", str(repo)]
    try:
        res = subprocess.run([*argv, *args], input=data, capture_output=True, env=run_env)
    except OSError as exc:
        raise GateError(f"git {args[0]}: {exc.strerror}") from None
    if res.returncode != 0:
        raise GateError(f"git {args[0]} failed: {res.stderr.decode(errors='replace').strip()[:500]}")
    return res.stdout


def _full_commit(repo: Path, rev: Any, what: str) -> str:
    if not isinstance(rev, str) or not _FULL_ID.fullmatch(rev):
        raise GateError(f"{what} must be a full commit id, not {str(rev)[:60]!r}")
    got = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode().strip()
    if got != rev:
        raise GateError(f"{what} {rev} is not a commit")
    return rev


def _cat_blobs(repo: Path, oids: Sequence[str]) -> dict[str, bytes]:
    if not oids:
        return {}
    env = {**git_env(), "GIT_NO_REPLACE_OBJECTS": "1"}
    proc = subprocess.Popen(["git", "--no-replace-objects", *GIT_SAFE, "-C", str(repo),
                             "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env)
    feed = b"".join(o.encode() + b"\n" for o in oids)
    writer = threading.Thread(target=lambda: (proc.stdin.write(feed), proc.stdin.close()), daemon=True)
    writer.start()
    out: dict[str, bytes] = {}
    try:
        for oid in oids:
            header = proc.stdout.readline().decode(errors="replace").split()
            if len(header) != 3 or header[0] != oid or header[1] != "blob":
                raise GateError(f"git cat-file: unexpected answer for {oid}: {' '.join(header)}")
            size = int(header[2])
            data = proc.stdout.read(size)
            proc.stdout.read(1)
            if len(data) != size:
                raise GateError(f"git cat-file: short read for {oid}")
            out[oid] = data
    finally:
        writer.join(timeout=60)
        proc.stdout.close()
        proc.wait()
        proc.stderr.close()
    if proc.returncode != 0:
        raise GateError("git cat-file failed")
    return out


def export_tree(repo: Path | str, commit: str, dest: Path | str, *, links: str = "skip") -> list[str]:
    """Write ``commit``'s tree into the new directory ``dest`` exactly as stored.

    ``links``: ``skip`` (default) leaves the commit's symbolic links out, so a
    build in ``dest`` cannot follow one out of the tree; ``keep`` recreates
    them (only for the materializer's private scratch tree, where nothing is
    built). Returns the paths of the links left out, sorted.

    Reads git's object store (``ls-tree`` and ``cat-file``), not a work tree,
    an index or ``git archive`` (whose ``export-ignore``/``export-subst``
    attributes could change what is written). ``dest`` must not exist; every
    write goes through directory descriptors with ``O_NOFOLLOW`` and
    ``O_EXCL``. Submodules become empty directories.
    """
    if links not in ("skip", "keep"):
        raise GateError(f"links must be 'skip' or 'keep', not {links!r}")
    repo = Path(repo)
    sha = _full_commit(repo, commit, "commit")
    raw = _git(repo, "ls-tree", "-r", "-z", "--full-tree", sha)
    entries = []
    for rec in raw.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        mode, kind, oid = meta.decode().split()
        name = os.fsdecode(path)
        parts = name.split("/")
        if any(p in ("", ".", "..") or p.casefold() == ".git" for p in parts):
            raise GateError(f"commit {sha} holds an unsafe path {name!r}")
        entries.append((parts, mode, kind, oid))
    skipped = sorted("/".join(parts) for parts, mode, _, _ in entries if mode == "120000")
    if links == "skip":
        entries = [e for e in entries if e[1] != "120000"]
    blobs = _cat_blobs(repo, [oid for _, mode, kind, oid in entries if kind == "blob"])
    dest = Path(dest)
    try:
        os.mkdir(dest, 0o755)
    except FileExistsError:
        raise GateError(f"{dest} already exists; trees are always fresh") from None
    except OSError as exc:
        raise GateError(f"cannot create {dest}: {exc.strerror}") from None
    root = os.open(dest, _DIR_FLAGS)
    try:
        for parts, mode, kind, oid in sorted(entries):
            dfd = root
            opened = []
            try:
                for p in parts[:-1]:
                    try:
                        os.mkdir(p, 0o755, dir_fd=dfd)
                    except FileExistsError:
                        pass
                    dfd = os.open(p, _DIR_FLAGS, dir_fd=dfd)
                    opened.append(dfd)
                last = parts[-1]
                if kind == "commit":
                    os.mkdir(last, 0o755, dir_fd=dfd)
                elif mode == "120000":
                    os.symlink(os.fsdecode(blobs[oid]), last, dir_fd=dfd)
                elif mode in ("100644", "100755"):
                    perm = 0o755 if mode == "100755" else 0o644
                    fd = os.open(last, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                                 | getattr(os, "O_CLOEXEC", 0), perm, dir_fd=dfd)
                    try:
                        view = memoryview(blobs[oid])
                        while view:
                            view = view[os.write(fd, view):]
                        os.fchmod(fd, perm)
                    finally:
                        os.close(fd)
                else:
                    raise GateError(f"unexpected mode {mode} for {'/'.join(parts)}")
            finally:
                for fd in reversed(opened):
                    os.close(fd)
    except OSError as exc:
        raise GateError(f"exporting {sha}: {exc.strerror or exc}") from None
    finally:
        os.close(root)
    return skipped if links == "skip" else []


class Materializer(Protocol):
    def materialize(self, target: "GateTarget", files: Sequence[GeneratedFile], attempt: int) -> str:
        """Commit ``files`` on top of base; return the new commit's full id."""


class GitMaterializer:
    """Commits generated files on top of ``base`` in ``repo``'s object store.

    In a private scratch directory (outside the build root): export ``base``,
    :func:`render.write_generated` the files into it (only render()'s files,
    only into the template's output places, never over a hand-written file),
    then ``git add -A -f`` of the written files and the per-item output
    directories (where stale stubs were removed), with a temporary index read
    from ``base``, and ``commit-tree``. Only objects are written to ``repo``: no ref, index or
    work tree of it changes. The scratch directory is removed afterwards.
    """

    AUTHOR = ("agentic-bbtg", "agentic-bbtg@localhost")

    def __init__(self, repo: Path | str, base: str, *, scratch_root: Path | str | None = None):
        self.repo = Path(repo)
        self.base = _full_commit(self.repo, base, "base")
        self.scratch_root = scratch_root
        self.git_dir = _git(self.repo, "rev-parse", "--absolute-git-dir").decode().strip()

    def materialize(self, target: "GateTarget", files: Sequence[GeneratedFile], attempt: int) -> str:
        scratch = Path(tempfile.mkdtemp(prefix="agentic-bbtg-gen-", dir=self.scratch_root))
        try:
            tree = scratch / "tree"
            export_tree(self.repo, self.base, tree, links="keep")
            try:
                places = output_places(target.template, target.render_target)
                written = write_generated(files, tree, places)
            except (WriteError, RenderError) as exc:
                raise MaterializeError(f"write refused: {exc}") from None
            # only the written files and the per-item places (stale stubs removed
            # there) are staged; the rest of the tree stays base's index entries
            sweeps = sorted({p.sweep_dir for p in places if p.sweep_dir
                             and os.path.lexists(tree / p.sweep_dir)})
            env = {"GIT_INDEX_FILE": str(scratch / "index")}
            prefix = ["--git-dir", self.git_dir, "--work-tree", str(tree), "-C", str(tree)]
            _git(self.repo, "read-tree", self.base, env=env, prefix=prefix)
            _git(self.repo, "add", "-A", "-f", "--", *written, *sweeps, env=env, prefix=prefix)
            tree_id = _git(self.repo, "write-tree", env=env, prefix=prefix).decode().strip()
            name, email = self.AUTHOR
            ident = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                     "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
            msg = f"agentic-bbtg: {target.action} {target.target} (attempt {attempt})\n"
            head = _git(self.repo, "commit-tree", tree_id, "-p", self.base, env=ident,
                        data=msg.encode()).decode().strip()
            return head
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


# ------------------------------------------------------------------ targets and results


@dataclass(frozen=True)
class GateTarget:
    """One plan target and its generated files (attempt 1).

    ``render_target`` is what :func:`render.render` took (e.g. a ``RestTarget``);
    ``allow_hosts`` the static check's network allow list for it.
    """

    target: str
    action: str
    template: Template
    render_target: Any
    allow_hosts: tuple[str, ...]
    files: tuple[GeneratedFile, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.target, str) or not self.target:
            raise GateError("target must be a non-empty string")
        if self.action not in ACTIONS:
            raise GateError(f"action must be one of {ACTIONS}, not {self.action!r}")
        if not isinstance(self.template, Template):
            raise GateError("template must come from load_template")


@dataclass(frozen=True)
class GateResult:
    name: str
    status: str  # pass | fail | skipped | not-run
    reason: str = ""
    detail: Any = None
    seconds: float = 0.0
    retryable: bool = True

    def to_json(self) -> dict:
        out: dict[str, Any] = {"name": self.name, "status": self.status}
        if self.reason:
            out["reason"] = self.reason
        if self.detail is not None:
            out["detail"] = self.detail
        out["seconds"] = round(max(self.seconds, 0.0), 3)
        return out


@dataclass(frozen=True)
class AttemptResult:
    target: str
    attempt: int
    gates: tuple[GateResult, ...]
    head: str | None
    files: tuple[GeneratedFile, ...]
    started_at: str
    seconds: float

    @property
    def passed(self) -> bool:
        return all(g.status in ("pass", "skipped") for g in self.gates)

    def failed_gate(self) -> GateResult | None:
        return next((g for g in self.gates if g.status == "fail"), None)

    @property
    def retryable(self) -> bool:
        g = self.failed_gate()
        return g is not None and g.retryable

    @property
    def reason(self) -> str:
        g = self.failed_gate()
        return f"{g.name}:{g.reason}" if g else ""


@dataclass
class TargetOutcome:
    target: GateTarget
    attempts: list[AttemptResult]
    max_attempts: int = 1  # the attempt limit this target ran with (limits.regenerate_loop)
    passed: bool = False
    abandoned: bool = False
    reason: str = ""
    record: str | None = None
    error: str = ""  # what regenerate said when it failed

    @property
    def head(self) -> str | None:
        return self.attempts[-1].head if self.passed else None

    @property
    def files(self) -> tuple[GeneratedFile, ...]:
        return self.attempts[-1].files if self.passed else ()


@dataclass
class GatesResult:
    run_id: str
    targets: list[TargetOutcome]
    green_runs: int
    max_attempts: int
    static_engine: str

    def document(self) -> dict:
        """gates.json (schema ``gates``): one entry per attempt, in run order."""
        entries = []
        for t in self.targets:
            for i, a in enumerate(t.attempts):
                final = i == len(t.attempts) - 1
                e: dict[str, Any] = {"target": t.target.target, "attempt": a.attempt,
                                     "passed": a.passed, "final": final}
                if final:
                    e["abandoned"] = t.abandoned
                    if t.record:
                        e["record"] = t.record
                reason = t.reason if final and t.reason else a.reason
                if reason:
                    e["reason"] = reason
                if a.head:
                    e["head"] = a.head
                e["started_at"] = a.started_at
                e["seconds"] = round(max(a.seconds, 0.0), 3)
                e["gates"] = [g.to_json() for g in a.gates]
                entries.append(e)
        doc = {"run_id": self.run_id,
               "settings": {"green_runs": self.green_runs, "max_attempts": self.max_attempts,
                            "static_engine": self.static_engine},
               "targets": entries}
        schemas.validate("gates", doc)
        return doc

    @property
    def passed_targets(self) -> list[TargetOutcome]:
        return [t for t in self.targets if t.passed]


# ------------------------------------------------------------------ give-up record


@dataclass(frozen=True)
class RecordContext:
    trigger: str
    requester: str
    repo: str
    commit: str
    approval: str = "auto"
    service: str | None = None


class GiveUpRecorder:
    """Writes the decision record of a target given up (spec stage 5: 정해진 횟수
    안에 통과하지 못하면 그 대상은 이번 실행에서 포기하고 판단 기록을 남긴다).

    ``writer`` is a :class:`records.RecordWriter` (or anything with its
    ``write(record, body) -> path``). Write failures propagate.
    """

    def __init__(self, writer: Any, context: RecordContext):
        self.writer = writer
        self.context = context

    def __call__(self, outcome: TargetOutcome) -> str:
        t = outcome.target
        last = outcome.attempts[-1]
        lines = []
        for a in outcome.attempts:
            g = a.failed_gate()
            lines.append(f"attempt {a.attempt}: " + (f"{g.name} {g.status} ({g.reason}): "
                                                    f"{_summary(g.detail)}" if g else "passed"))
        c = self.context
        record = DecisionRecord(
            trigger=c.trigger, requester=c.requester, repo=c.repo, commit=c.commit,
            kind=t.action, service=c.service,
            result=f"abandoned: {t.target} after {len(outcome.attempts)} attempt(s), "
                   f"{outcome.reason}"[:300],
            approval=c.approval, iterations=len(outcome.attempts),
            evidence_stats=EvidenceStats(basis=frozenset({CODE}), candidates=1))
        body = Body(
            background=f"Generated tests for {t.target} ({t.template.kind} template "
                       f"{t.template.version}) did not pass the generation gates.",
            context=f"Base commit {c.commit}. Gates in order: {', '.join(BUILD_GATES)}; "
                    f"mutation, contract and unslop are skipped in phase 1. Last attempt "
                    f"{last.attempt}" + (f" at {last.head}." if last.head else " made no commit."),
            evidence="\n".join(f"- {line}" for line in lines),
            outcome=f"The target is given up in this run ({outcome.reason}). Nothing of it is "
                    "committed to the work branch.",
            rejected="Keeping a test that failed a gate: the spec accepts a generated test only "
                     "when every gate passes. Trying again: " + _why_not_again(outcome))
        return self.writer.write(record, body)


def _why_not_again(outcome: TargetOutcome) -> str:
    if outcome.reason == "regenerate-failed":
        return "regeneration failed (" + (outcome.error or "no detail") + ")."
    if outcome.attempts and outcome.attempts[-1].retryable:
        n = outcome.max_attempts
        return (f"the attempt limit ({n}) was reached: limits.regenerate_loop counts every "
                f"attempt, the first one included ({n} in all).")
    return "new slot values cannot fix this failure."


def _summary(detail: Any) -> str:
    if detail is None:
        return "no detail"
    text = json.dumps(detail, ensure_ascii=False, sort_keys=True) if not isinstance(detail, str) else detail
    text = " ".join(text.split())
    return text if len(text) <= 400 else text[:400] + "…"


# ------------------------------------------------------------------ the gates


def new_tree_name(prefix: str) -> str:
    """A fresh, unguessable directory name under the build root."""
    return f"{prefix}-{secrets.token_hex(8)}"


def _manifest(files: Sequence[GeneratedFile]) -> tuple[str, str, list[str]]:
    """(FQCN, module, test ids) from the generated manifest."""
    mans = [f for f in files if f.role == "manifest"]
    if len(mans) != 1:
        raise GateError("generated files must hold exactly one manifest")
    try:
        m = json.loads(mans[0].content)
        fqcn, module = m["test"], m.get("module", "")
        ids = [c["test_id"] for c in m["cases"]]
    except (ValueError, KeyError, TypeError):
        raise GateError("generated manifest is not readable") from None
    if not isinstance(module, str) or not _MODULE.fullmatch(module):
        raise GateError(f"manifest module {module!r} is not a module directory")
    for tid in ids:
        if not isinstance(tid, str) or not _TEST_ID.fullmatch(tid) or not tid.startswith(fqcn + "#"):
            raise GateError(f"manifest test id {str(tid)[:120]!r} is not <FQCN>#<method>")
    return fqcn, module, ids


_TEST_METHOD = re.compile(r"@Test\n(?:\s*@DisplayName\([^\n]*\)\n)?\s*void ([A-Za-z_$][A-Za-z0-9_$]*)\(")


def check_template(template: Template, files: Sequence[GeneratedFile], tree: Path | str) -> GateResult:
    """Template conformance of the files in ``tree`` (an export of the checked commit).

    The committed bytes must equal what render() produced and carry the
    generator marker; the contract checks below read the committed bytes too.
    """
    problems: list[str] = []
    desc = template.descriptor
    listed_gates = desc.get("gates")
    listed_gates = list(listed_gates) if isinstance(listed_gates, (list, tuple)) else []
    for g in BUILD_GATES:
        if g not in listed_gates:
            problems.append(f"template does not list the required gate {g!r} "
                            "(no template can switch a gate off)")
    by_role: dict[str, list[GeneratedFile]] = {}
    committed: dict[str, str] = {}
    for f in files:
        by_role.setdefault(f.role, []).append(f)
        try:
            data = read_in_tree(tree, f.path)
        except OSError as exc:
            problems.append(f"{f.path}: {exc}")
            continue
        if data is None:
            problems.append(f"{f.path}: missing from the commit")
            continue
        committed[f.path] = data.decode("utf-8", errors="replace")
        if data != f.content.encode("utf-8"):
            problems.append(f"{f.path}: differs from what the template rendered")
        if f.path.endswith((".java", ".sql", ".json")):
            mark = generated_marker(f.path, data)
            if mark is None or mark[0] != f.origin_id or (f.case_id and mark[1] != f.case_id):
                problems.append(f"{f.path}: generator marker missing or of another origin")
    # setup/teardown outputs the template declares (per-item outputs may be empty)
    for out in template.outputs:
        if out.get("skeleton") in list(desc.get("setup") or []) + list(desc.get("teardown") or []) \
                and not out.get("each") and out["role"] not in by_role:
            problems.append(f"{out['role']} file ({out['skeleton']}) is missing")
    tests = by_role.get("test") or []
    if len(tests) != 1:
        problems.append(f"expected one test class, found {len(tests)}")
    mans = by_role.get("manifest") or []
    fqcn, ids = "", []
    if len(mans) != 1 or mans[0].path not in committed:
        problems.append("the manifest is missing")
    else:
        try:
            man = json.loads(committed[mans[0].path])
            fqcn, _module, ids = _manifest([GeneratedFile(mans[0].path, committed[mans[0].path],
                                                          "manifest")])
        except (ValueError, GateError) as exc:
            problems.append(f"manifest: {exc}")
            man = {}
        tm = man.get("template") or {}
        if tm.get("kind") != template.kind:
            problems.append(f"manifest template kind {tm.get('kind')!r} is not {template.kind!r}")
        if tm.get("version") != template.version:
            problems.append(f"manifest template version {tm.get('version')!r} is not "
                            f"{template.version!r}")
        if tm.get("digest") != template.digest:
            problems.append("manifest template digest does not match the template")
        if man and man.get("isolation_key") != desc.get("isolation_key"):
            problems.append("manifest isolation key does not match the template")
        listed = sorted(man.get("files") or []) if man else []
        actual = sorted(f.path for f in files if f.role != "manifest")
        if man and listed != actual:
            problems.append("manifest files do not match the generated files")
    if len(tests) == 1 and tests[0].path in committed:
        path, java = tests[0].path, committed[tests[0].path]
        cls = fqcn.rsplit(".", 1)[-1] if fqcn else ""
        if not re.search(r'^@Tag\("bbtg-generated"\)$', java, re.M):
            problems.append(f'{path}: @Tag("bbtg-generated") is missing')
        link = str(desc.get("coverage_link") or "")
        if link.startswith("pjacoco") and not re.search(r"^@ExtendWith\(PjacocoExtension\.class\)$",
                                                        java, re.M):
            problems.append(f"{path}: pjacoco extension (per-test coverage) is missing")
        if "restassured" in link and ".addFilter(PjacocoRestAssured.baggageFilter())" not in java:
            problems.append(f"{path}: pjacoco RestAssured baggage filter is missing")
        if desc.get("isolation_key") == "RUN_ID" and f'"{render_mod.RUN_ID_PLACEHOLDER}"' not in java:
            problems.append(f"{path}: RUN_ID isolation key is missing")
        if cls and not re.search(rf"^class {re.escape(cls)} \{{$", java, re.M):
            problems.append(f"{path}: class {cls} is not declared")
        methods = _TEST_METHOD.findall(java)
        wanted = [tid.split("#", 1)[1] for tid in ids]
        for m in wanted:
            if m not in methods:
                problems.append(f"{path}: case {m} is not a @Test method")
        for m in methods:
            if m not in wanted:
                problems.append(f"{path}: @Test method {m} is not a case of the manifest")
    if problems:
        return GateResult("template", "fail", "template-mismatch", {"problems": problems},
                          retryable=False)
    return GateResult("template", "pass")


@dataclass
class _Ctx:
    root: Path
    repo: Path
    base: str
    runner: BuildRunner
    commands: BuildCommands
    coverage_reader: CoverageReader
    base_coverage: Coverage | None  # None: no baseline, the coverage gate fails
    green_runs: int
    static_engine: str
    allowed_globs: tuple[str, ...]
    materializer: Materializer
    clock: Callable[[], float]
    now: Callable[[], datetime]


def _timed(ctx: _Ctx, fn: Callable[[], GateResult]) -> GateResult:
    start = ctx.clock()
    res = fn()
    return GateResult(res.name, res.status, res.reason, res.detail, ctx.clock() - start, res.retryable)


def _fresh_tree(ctx: _Ctx, target_dir: str, step: str, head: str,
                skipped_links: list[str] | None = None) -> str:
    try:
        os.mkdir(ctx.root / target_dir, 0o755)
    except FileExistsError:
        st = os.lstat(ctx.root / target_dir)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise GateError(f"{target_dir} in the build root is not this run's directory") from None
    except OSError as exc:
        raise GateError(f"cannot create {target_dir}: {exc.strerror}") from None
    rel = f"{target_dir}/{new_tree_name(step)}"
    skipped = export_tree(ctx.repo, head, ctx.root / rel, links="skip")
    if skipped_links is not None:
        skipped_links[:] = skipped
    return rel


@dataclass
class ValidatedAttempt:
    """What :func:`validate_attempt` found, and what :func:`run_attempt` goes on with.

    ``gates`` holds the results of :data:`VALIDATE_GATES` in order (``not-run``
    after a failure). The rest is what the earlier gates worked out: the commit
    holding the files (``head``), the test class, its module and test ids, the
    build root directory of this attempt's trees (``target_dir``) and the
    source and compile trees in it. :func:`run_attempt` reads these and changes
    nothing here.
    """

    target: GateTarget
    files: tuple[GeneratedFile, ...]
    attempt: int
    target_dir: str
    started_at: str
    clock_start: float  # ctx.clock() when validation began
    gates: list[GateResult] = field(default_factory=list)
    head: str | None = None
    fqcn: str = ""
    module: str = ""
    ids: list[str] = field(default_factory=list)
    source: str = ""
    compile_tree: str = ""
    seconds: float = 0.0  # what validation took

    @property
    def ok(self) -> bool:
        """Every validation gate passed: the tests may run."""
        return len(self.gates) == len(VALIDATE_GATES) and all(g.status == "pass" for g in self.gates)


def _run_steps(ctx: _Ctx, steps: Mapping[str, Callable[[], GateResult]],
               results: list[GateResult]) -> None:
    """Run ``steps`` in order onto ``results``; nothing runs after a failure there."""
    failed = any(r.status == "fail" for r in results)
    for name, step in steps.items():
        if failed:
            results.append(GateResult(name, "not-run", "earlier-gate-failed"))
            continue
        start = ctx.clock()
        try:
            res = _timed(ctx, step)
        except GateError as exc:  # export or git failure while building trees
            res = GateResult(name, "fail", "environment", str(exc)[:500], ctx.clock() - start,
                             retryable=False)
        except _STOP_SIGNALS:
            raise
        # a crashing gate is a fail, never a pass or an abort of the whole run
        except Exception as exc:  # noqa: BLE001
            res = GateResult(name, "fail", "gate-crashed", f"{type(exc).__name__}: {exc}"[:500],
                             ctx.clock() - start, retryable=False)
        results.append(res)
        failed = res.status == "fail"


def validate_attempt(target: GateTarget, files: Sequence[GeneratedFile], attempt: int,
                     ctx: _Ctx) -> ValidatedAttempt:
    """The gates that run no test (:data:`VALIDATE_GATES`), in order, for ``files``.

    Stops at the first failure. Commits the files (``head``) and leaves the
    source and compile trees in the build root for :func:`run_attempt`.
    """
    v = ValidatedAttempt(target=target, files=tuple(files), attempt=attempt,
                         target_dir=new_tree_name("target"),
                         started_at=ctx.now().isoformat(timespec="seconds").replace("+00:00", "Z"),
                         clock_start=ctx.clock())
    files = v.files

    def paths() -> GateResult:
        try:
            v.fqcn, v.module, v.ids = _manifest(files)
        except GateError as exc:
            return GateResult("paths", "fail", "write-refused", str(exc), retryable=False)
        try:
            v.head = ctx.materializer.materialize(target, files, attempt)
        except MaterializeError as exc:
            return GateResult("paths", "fail", "write-refused", str(exc), retryable=False)
        try:
            check = check_changed_paths(ctx.repo, ctx.base, v.head, ctx.allowed_globs)
        except PathCheckError as exc:
            return GateResult("paths", "fail", "environment", str(exc), retryable=False)
        if not check.ok:
            return GateResult("paths", "fail", "path-violation", {"violations": [
                {"path": bad.path, "reason": bad.reason, "status": bad.status, "detail": bad.detail}
                for bad in check.violations]}, retryable=False)
        return GateResult("paths", "pass", detail={"head": v.head})

    def static() -> GateResult:
        src = _fresh_tree(ctx, v.target_dir, "source", v.head)
        v.source = src
        java = [str(ctx.root / src / f.path) for f in files if f.path.endswith(".java")]
        findings = static_check.scan(java, target.allow_hosts, engine=ctx.static_engine)
        detail = {"engines": list(findings.engines), "files": len(java)}
        if findings:
            root = str(ctx.root / src) + "/"
            detail["findings"] = [{**f.to_dict(), "path": f.path.removeprefix(root)} for f in findings]
            return GateResult("static", "fail", "static-finding", detail)
        return GateResult("static", "pass", detail=detail)

    def compile_() -> GateResult:
        links: list[str] = []
        tree = _fresh_tree(ctx, v.target_dir, "compile", v.head, links)
        v.compile_tree = tree
        res = ctx.runner.run(ctx.commands.compile(tree, v.module), ctx.commands.compile_timeout)
        detail = {"tree": tree, "returncode": res.returncode, "output": res.output[-2000:]}
        if links:
            detail["skipped_links"] = links[:50]
        if res.timed_out:
            return GateResult("compile", "fail", "environment", {**detail, "timed_out": True},
                              retryable=False)
        if res.returncode != 0:
            reason = classify_compile_failure(res.output)
            if reason == "missing-test-dependency":
                detail["packages"] = sorted(set(_MISSING_PACKAGE.findall(res.output)))
            return GateResult("compile", "fail", reason, detail, retryable=reason == "compile-error")
        ok = {"tree": tree}
        if links:
            ok["skipped_links"] = detail["skipped_links"]
        return GateResult("compile", "pass", detail=ok)

    def template() -> GateResult:
        return check_template(target.template, files, ctx.root / v.source)

    # always all of them: a template cannot switch one off
    _run_steps(ctx, {"paths": paths, "static": static, "compile": compile_, "template": template},
               v.gates)
    v.seconds = ctx.clock() - v.clock_start
    return v


def _green_failures(ctx: _Ctx, tree: str, v: ValidatedAttempt) -> list[dict]:
    """The failed cases of the GREEN run in ``tree`` (see :func:`surefire_failures`)."""
    try:
        data = read_in_tree(ctx.root, f"{tree}/{v.module}target/surefire-reports/TEST-{v.fqcn}.xml")
    except (OSError, GateError):
        return []
    return [vars(f) for f in surefire_failures(data or b"")[:MAX_FAILURES]]


def _run_gates_of(v: ValidatedAttempt, ctx: _Ctx, since: float, before: float) -> AttemptResult:
    """Green and coverage after ``v``; the attempt took ``before`` plus the time since ``since``."""
    results = list(v.gates)
    last_tree = ""

    def green() -> GateResult:
        nonlocal last_tree
        runs = []
        passes = 0
        for _ in range(ctx.green_runs):
            tree = _fresh_tree(ctx, v.target_dir, "green", v.head)
            run = green_run(ctx.runner, ctx.commands, ctx.root, tree, v.module, v.fqcn,
                            [i.split("#", 1)[1] for i in v.ids], ctx.commands.test_timeout)
            run["tree"] = tree
            runs.append(run)
            last_tree = tree
            if run["result"] != "pass":
                result = run["result"]
                if result == "failing" and passes:
                    result = "flaky"  # 3회 연속 GREEN 중 한 번 실패: 불안정
                retryable = result not in ("environment",)
                detail = {"runs": runs, "failures": _green_failures(ctx, tree, v)}
                return GateResult("green", "fail", result, detail, retryable=retryable)
            passes += 1
        return GateResult("green", "pass", detail={"runs": runs})

    def coverage() -> GateResult:
        base_cov = ctx.base_coverage
        if base_cov is None:
            return GateResult("coverage", "fail", "no-baseline",
                              "no base coverage to compare with (pass EMPTY_COVERAGE when the "
                              "base has no coverage yet)", retryable=False)
        try:
            got = ctx.coverage_reader.read(ctx.runner, last_tree, v.module, v.ids,
                                           classes_tree=v.compile_tree)
            covs = {tid: got.get(tid) for tid in v.ids}
        except CoverageError as exc:
            return GateResult("coverage", "fail", "environment", str(exc)[:500], retryable=False)
        for tid, c in covs.items():
            if c is not None and not isinstance(c, Coverage):
                raise CoverageError(f"{tid}: the reader returned {type(c).__name__}, not Coverage")
        missing = sorted(t for t, c in covs.items() if c is None)
        total = Coverage.union(covs.values())
        new_lines, new_branches = total.gain_over(base_cov)
        per_test = {}
        for tid, c in covs.items():
            nl, nb = (c.gain_over(base_cov) if c is not None else (0, 0))
            per_test[tid] = {"new_lines": nl, "new_branches": nb}
        no_increase = sorted(t for t, c in covs.items()
                             if c is not None and sum(per_test[t].values()) <= 0)
        detail = {"new_lines": new_lines, "new_branches": new_branches,
                  "baseline": "present" if base_cov.lines or any(base_cov.branches.values())
                  else "empty",
                  "per_test": per_test, "missing": missing, "no_increase": no_increase}
        if missing:  # a test ran but pjacoco did not see it: its coverage cannot be trusted
            return GateResult("coverage", "fail", "coverage-missing", detail, retryable=False)
        if no_increase:  # every test must add a line or branch of its own
            return GateResult("coverage", "fail", "no-increase", detail)
        return GateResult("coverage", "pass", detail=detail)

    _run_steps(ctx, {"green": green, "coverage": coverage}, results)
    for name in PHASE1_SKIPPED:
        results.append(GateResult(name, "skipped", "phase-1-scope"))
    return AttemptResult(v.target.target, v.attempt, tuple(results), v.head, v.files, v.started_at,
                         before + ctx.clock() - since)


def run_attempt(validated: ValidatedAttempt, ctx: _Ctx) -> AttemptResult:
    """The gates that run the tests (:data:`RUN_GATES`) on what validation left.

    The result holds the validation gates too. After a failed validation
    nothing runs (green and coverage are ``not-run``). ``validated`` is not
    changed, so the tests can be run again on it; the compile tree it names
    must still be in the build root. ``seconds`` is validation plus this call,
    without the time between the two.
    """
    return _run_gates_of(validated, ctx, ctx.clock(), validated.seconds)


def check_attempt(target: GateTarget, files: Sequence[GeneratedFile], attempt: int,
                  ctx: _Ctx) -> AttemptResult:
    """Run the gates once, in order, for ``files``; stop at the first failure."""
    validated = validate_attempt(target, files, attempt, ctx)
    return _run_gates_of(validated, ctx, validated.clock_start, 0.0)


def gate_target(target: GateTarget, ctx: _Ctx, *, regenerate: Callable[..., Sequence[GeneratedFile]],
                recorder: Callable[[TargetOutcome], str], max_attempts: int) -> TargetOutcome:
    """Gate ``target``; regenerate and re-check, ``max_attempts`` attempts in all
    (``limits.regenerate_loop``), then give up and record."""
    if type(max_attempts) is not int or max_attempts < 1:
        raise GateError("max_attempts must be a positive integer")
    if not callable(recorder):
        raise GateError("a give-up recorder is required")
    outcome = TargetOutcome(target, [], max_attempts=max_attempts)
    files: Sequence[GeneratedFile] = target.files
    attempt = 1
    while True:
        res = check_attempt(target, files, attempt, ctx)
        outcome.attempts.append(res)
        if res.passed:
            outcome.passed = True
            return outcome
        outcome.reason = res.reason
        if not res.retryable or attempt >= max_attempts:
            break
        try:
            files = regenerate(target, attempt + 1, res)
        except (RegenerationError, RenderError) as exc:
            outcome.reason = "regenerate-failed"
            outcome.error = str(exc)[:500]
            break
        attempt += 1
    outcome.abandoned = True
    outcome.record = recorder(outcome)
    return outcome


def _green_runs(cfg: Mapping[str, Any]) -> int:
    value = ((cfg or {}).get("gates") or {}).get("green_runs", DEFAULT_GREEN_RUNS)
    if type(value) is not int or not 1 <= value <= MAX_GREEN_RUNS:
        raise GateError(f"gates.green_runs must be an integer from 1 to {MAX_GREEN_RUNS}, "
                        f"not {value!r}")
    return value


def _max_attempts(cfg: Mapping[str, Any]) -> int:
    """Attempts per target, first try included: ``limits.regenerate_loop`` (required)."""
    limits = (cfg or {}).get("limits")
    if not isinstance(limits, Mapping) or "regenerate_loop" not in limits:
        raise GateError("limits.regenerate_loop is missing from the config")
    value = limits["regenerate_loop"]
    if type(value) is not int or not 1 <= value <= MAX_REGENERATE_LOOP:
        raise GateError("limits.regenerate_loop (attempts per target, first try included) must be "
                        f"an integer from 1 to {MAX_REGENERATE_LOOP}, not {value!r}")
    return value


def _inside(a: Path, b: Path) -> bool:
    return a == b or b in a.parents


def make_gate_context(workdir: Path | str, cfg: Mapping[str, Any],
                      containers: BuildRunner | containers_mod.ContainerPlan, *,
                      repo: Path | str, base: str, coverage_reader: CoverageReader,
                      base_coverage: Coverage | None, materializer: Materializer | None = None,
                      static_engine: str = STATIC_ENGINE, commands: BuildCommands | None = None,
                      allowed_globs: Iterable[str] = DEFAULT_ALLOWED_GLOBS,
                      clock: Callable[[], float] = time.monotonic,
                      now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> _Ctx:
    """What :func:`validate_attempt`, :func:`run_attempt` and :func:`check_attempt` run with.

    The arguments are :func:`run_gates`'s and are checked the same way.
    """
    if isinstance(containers, containers_mod.ContainerPlan):
        runner: BuildRunner = ContainerBuildRunner(containers)
    elif callable(getattr(containers, "run", None)):
        runner = containers
    else:
        raise GateError("containers must be a build runner or the build container's plan")
    if static_engine not in static_check.ENGINES:
        raise GateError(f"unknown static engine {static_engine!r}")
    if base_coverage is not None and not isinstance(base_coverage, Coverage):
        raise GateError("base_coverage must be a Coverage (EMPTY_COVERAGE for none) or None")
    if coverage_reader is None or not callable(getattr(coverage_reader, "read", None)):
        raise GateError("a coverage reader is required")
    green_runs = _green_runs(cfg)
    root = Path(workdir).resolve()
    if not root.is_dir() or Path(workdir).is_symlink():
        raise GateError(f"build root {workdir} must be an existing directory, not a link")
    repo_p = Path(repo).resolve()
    if _inside(repo_p, root) or _inside(root, repo_p):
        raise GateError("the build root and the repository must not contain each other")
    base = _full_commit(repo_p, base, "base")
    return _Ctx(root=root, repo=repo_p, base=base, runner=runner, commands=commands or BuildCommands(),
                coverage_reader=coverage_reader, base_coverage=base_coverage, green_runs=green_runs,
                static_engine=static_engine, allowed_globs=tuple(allowed_globs),
                materializer=materializer or GitMaterializer(repo_p, base), clock=clock, now=now)


def run_gates(workdir: Path | str, generated: Sequence[GateTarget], cfg: Mapping[str, Any],
              containers: BuildRunner | containers_mod.ContainerPlan, *, run_id: str,
              repo: Path | str, base: str, regenerate: Callable[..., Sequence[GeneratedFile]],
              coverage_reader: CoverageReader, base_coverage: Coverage | None,
              recorder: Callable[[TargetOutcome], str],
              materializer: Materializer | None = None, static_engine: str = STATIC_ENGINE,
              commands: BuildCommands | None = None,
              allowed_globs: Iterable[str] = DEFAULT_ALLOWED_GLOBS,
              clock: Callable[[], float] = time.monotonic,
              now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> GatesResult:
    """Gate every target in ``generated`` (in order) and return the results.

    ``workdir`` is the build root (the build container's ``/work``);
    ``containers`` the build runner, or the build container's plan (wrapped
    in :class:`ContainerBuildRunner`). ``repo`` is the orchestrator's checkout
    and ``base`` the full id of the commit the orchestrator started from.
    ``regenerate(target, attempt, feedback)`` returns new rendered files for
    the next attempt or raises :class:`RegenerationError`. ``base_coverage``
    is the base run's suite coverage and must be given: :data:`EMPTY_COVERAGE`
    when the base has no coverage yet; ``None`` (no baseline could be read)
    fails every target's coverage gate. ``recorder`` writes the decision
    record of a target given up (:class:`GiveUpRecorder`). The attempts per
    target come from ``cfg["limits"]["regenerate_loop"]`` (total tries, see
    the module docstring). gates.json is ``result.document()``.
    """
    if not isinstance(run_id, str) or not run_id:
        raise GateError("run_id must be a non-empty string")
    if not callable(recorder):
        raise GateError("a give-up recorder is required (a target given up needs a decision record)")
    max_attempts = _max_attempts(cfg)
    ctx = make_gate_context(workdir, cfg, containers, repo=repo, base=base,
                            coverage_reader=coverage_reader, base_coverage=base_coverage,
                            materializer=materializer, static_engine=static_engine, commands=commands,
                            allowed_globs=allowed_globs, clock=clock, now=now)
    for t in generated:
        if not isinstance(t, GateTarget):
            raise GateError("generated must hold GateTarget entries")
    outcomes = [gate_target(t, ctx, regenerate=regenerate, recorder=recorder, max_attempts=max_attempts)
                for t in generated]
    return GatesResult(run_id, outcomes, ctx.green_runs, max_attempts, static_engine)


# ------------------------------------------------------------------ base (suite) coverage

TEST_SOURCE_GLOBS = ("**/src/test/**/*.java", "**/src/test/**/*.kt", "**/src/test/**/*.groovy",
                     "**/src/test/**/*.scala")
SUITE_REPORT_CHUNK = 400  # exec files per JaCoCo CLI call (argv size)


def existing_test_sources(repo: Path | str, commit: str) -> list[str]:
    """Test source files of ``commit`` (``src/test`` code of any module), sorted.

    An empty list means the base has no tests, so its coverage is
    :data:`EMPTY_COVERAGE` without a build."""
    from agentic_bbtg.context.digest import glob_matches
    repo = Path(repo)
    sha = _full_commit(repo, commit, "commit")
    raw = _git(repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", sha)
    paths = [os.fsdecode(p) for p in raw.split(b"\0") if p]
    return sorted(p for p in paths if any(glob_matches(g, p) for g in TEST_SOURCE_GLOBS))


def _walk_rel(root: Path, tree: str):
    """(directory relative to the build root, file names) under ``tree``, never
    following a link; names of links and non-regular files are left out."""
    base = root / tree
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        rel = Path(dirpath).relative_to(root).as_posix()
        regular = []
        for name in filenames:
            if any(ord(c) < 0x20 or ord(c) == 0x7f for c in name):
                continue
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                regular.append(name)
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        yield rel, dirnames, sorted(regular)


def _ends_with(rel: str, suffix: str) -> bool:
    return rel == suffix or rel.endswith("/" + suffix)


def measure_suite_coverage(runner: BuildRunner, root: Path | str, repo: Path | str, commit: str, *,
                           cli_jar: str, exec_root: str | None = None,
                           commands: BuildCommands | None = None,
                           exec_dir: str = "target/pjacoco", classfiles: str = "target/classes",
                           java: str = "java", timeout: float = 600.0) -> Coverage:
    """Suite coverage of the existing tests of ``commit`` (the gates' base coverage).

    The same path as the gates: a fresh export of ``commit`` is compiled
    (``test-compile``; its class files are the report's classes), the whole suite
    runs in another fresh export (``mvn test`` with
    ``-Dmaven.test.failure.ignore=true``: a failing test still has coverage), and
    every exec file it left (pjacoco's ``<module>/<exec_dir>/*.exec`` and, with
    ``exec_root``, the SUT's) goes into one JaCoCo CLI report. Links and other
    non-regular files a test planted are left out.

    Raises :class:`CoverageError` whenever the coverage cannot be measured (the
    build breaks or times out, no exec file at all, no class files, the report
    fails): a base whose suite cannot be measured never becomes an empty
    baseline. :class:`GateError` comes from exporting the commit.
    """
    commands = commands or BuildCommands()
    root = Path(root)
    repo = Path(repo)
    if exec_root is not None and (not isinstance(exec_root, str) or not _TREE.fullmatch(exec_root)):
        raise CoverageError(f"bad exec root {str(exec_root)[:120]!r}")
    exec_dir = exec_dir.strip("/")
    classfiles = classfiles.strip("/")
    holder = new_tree_name("baseline")
    try:
        os.mkdir(root / holder, 0o755)
    except OSError as exc:
        raise CoverageError(f"cannot create {holder}: {exc.strerror}") from None
    ctree = f"{holder}/{new_tree_name('compile')}"
    export_tree(repo, commit, root / ctree, links="skip")
    res = runner.run(commands.compile(ctree, ""), commands.compile_timeout)
    if res.timed_out or res.returncode != 0:
        why = "timed out" if res.timed_out else f"exit {res.returncode}"
        raise CoverageError(f"base test-compile failed ({why}): {res.output[-500:]}")
    stree = f"{holder}/{new_tree_name('suite')}"
    export_tree(repo, commit, root / stree, links="skip")
    res = runner.run(commands.suite(stree), commands.test_timeout)
    if res.timed_out:
        raise CoverageError("the base suite run timed out")
    execs: list[str] = []
    for rel, _, names in _walk_rel(root, stree):
        if _ends_with(rel, exec_dir):
            execs += [f"{rel}/{n}" for n in names if n.endswith(".exec")]
    if exec_root is not None and (root / exec_root).is_dir() and not (root / exec_root).is_symlink():
        for rel, dirnames, names in _walk_rel(root, exec_root):
            dirnames[:] = []
            execs += [f"{rel}/{n}" for n in names if n.endswith(".exec")]
    if res.returncode != 0:
        raise CoverageError(f"the base suite build failed (exit {res.returncode}, with "
                            f"{len(execs)} exec file(s)): {res.output[-500:]}")
    if not execs:
        raise CoverageError("the base suite left no coverage (exec) files: is pjacoco set up "
                            "in the build, and does the SUT write its exec files?")
    classes: list[str] = []
    for rel, dirnames, _ in _walk_rel(root, ctree):
        if _ends_with(rel, classfiles):
            classes.append(rel)
            dirnames[:] = []
    if not classes:
        raise CoverageError(f"the base compile tree has no {classfiles} directory")
    cls_args = [a for c in sorted(classes) for a in ("--classfiles", c)]
    execs.sort()
    if len(execs) > SUITE_REPORT_CHUNK:  # merge first: one command line holds a few hundred
        merged = []
        for n in range(0, len(execs), SUITE_REPORT_CHUNK):
            dest = f"{holder}/{new_tree_name(f'merged-{n // SUITE_REPORT_CHUNK}')}.exec"
            r = runner.run([java, "-jar", cli_jar, "merge", *execs[n:n + SUITE_REPORT_CHUNK],
                            "--destfile", dest], timeout)
            if r.returncode != 0 or r.timed_out:
                raise CoverageError(f"jacoco merge failed: {r.output[-500:]}")
            merged.append(dest)
        execs = merged
    xml_rel = f"{holder}/{new_tree_name('suite-coverage')}.xml"
    r = runner.run([java, "-jar", cli_jar, "report", *execs, *cls_args, "--xml", xml_rel], timeout)
    if r.returncode != 0 or r.timed_out:
        raise CoverageError(f"jacoco report of the base suite failed: {r.output[-500:]}")
    try:
        data = read_in_tree(root, xml_rel)
    except OSError as exc:
        raise CoverageError(f"base suite report: {exc}") from None
    if data is None:
        raise CoverageError("jacoco wrote no report for the base suite")
    return parse_jacoco_xml(data)


def coverage_to_json(cov: Coverage) -> dict:
    """A JSON form of ``cov`` (sorted, so equal coverage gives equal text)."""
    return {"lines": [[s, n] for s, n in sorted(cov.lines)],
            "branches": [[s, n, c] for (s, n), c in sorted(cov.branches.items()) if c]}


def coverage_from_json(doc: Any) -> Coverage:
    """The inverse of :func:`coverage_to_json`; CoverageError for anything else."""
    def bad() -> CoverageError:
        return CoverageError("saved coverage is malformed")
    if not isinstance(doc, Mapping):
        raise bad()
    lines, branches = doc.get("lines"), doc.get("branches")
    if not isinstance(lines, list) or not isinstance(branches, list):
        raise bad()
    out_lines = set()
    for e in lines:
        if not (isinstance(e, list) and len(e) == 2 and isinstance(e[0], str)
                and type(e[1]) is int):
            raise bad()
        out_lines.add((e[0], e[1]))
    out_branches = {}
    for e in branches:
        if not (isinstance(e, list) and len(e) == 3 and isinstance(e[0], str)
                and type(e[1]) is int and type(e[2]) is int and e[2] > 0):
            raise bad()
        out_branches[(e[0], e[1])] = e[2]
    return Coverage(frozenset(out_lines), out_branches)
