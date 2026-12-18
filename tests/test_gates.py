"""Generation gates and gates.json (plan Task 22).

Spec stage 5 ('검수와 목표 판정'): a generated test is accepted only after every
gate passes, in this order: changed paths, static check, compile, template
conformance, ``gates.green_runs`` consecutive GREEN runs on the same commit,
and a per-test (pjacoco) coverage increase above zero. Mutation, contract
filter and unslop are recorded as skipped in phase 1. A failing gate stops the
later ones; the target goes back to generation (regenerate) up to three
attempts, then it is abandoned and a decision record is written.

Unit tests run with a fake build runner (no Maven, no docker) and a fake
coverage reader; ``@pytest.mark.maven`` tests use the local JDK and Maven,
``@pytest.mark.docker`` the build container.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agentic_bbtg import gates, records, schemas
from agentic_bbtg.generate.render import (RUN_ID_PLACEHOLDER, GeneratedFile, RestTarget,
                                          load_template, render)
from agentic_bbtg.guardrails import containers
from agentic_bbtg.schemas import SchemaError

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "gates" / "petclinic-mini"
DEFAULTS = yaml.safe_load((ROOT / "src" / "agentic_bbtg" / "config" / "defaults.yaml").read_text())

FQCN = "org.example.petclinic.blackbox.OwnersOwnerIdGetBlackBoxTest"
ALLOW = ("sut", "wiremock", "db")


def _target(commit: str) -> RestTarget:
    return RestTarget(method="GET", path="/owners/{ownerId}",
                      package="org.example.petclinic.blackbox",
                      sut_url="http://sut:8080", wiremock_url="http://wiremock:8080",
                      db_url="jdbc:mysql://db:3306/petclinic", commit=commit)


SLOTS = {
    "fixtures": [{"table": "owners", "key_column": "last_name",
                  "values": [{"column": "first_name", "value": "George"},
                             {"column": "last_name", "value": f"Franklin-{RUN_ID_PLACEHOLDER}"}]}],
    "cases": [
        {"name": "happyPath_code200", "path_params": [{"name": "ownerId", "value": "1"}],
         "expected_status": 200, "expected_status_source": "spec",
         "assertions": [{"path": "lastName", "matcher": "equalTo",
                         "value": f"Franklin-{RUN_ID_PLACEHOLDER}", "source": "spec"}]},
        {"name": "errorPath_code404", "path_params": [{"name": "ownerId", "value": "7"}],
         "expected_status": 404, "expected_status_source": "observed",
         "stubs": [{"method": "GET", "url_path": "/vets/7", "status": 503}]},
    ],
}
CASES = ("errorPath_code404", "happyPath_code200")
TEST_IDS = tuple(f"{FQCN}#{c}" for c in CASES)


# ------------------------------------------------------------------ helpers

def _git(repo: Path, *args: str) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(repo.parent), "GIT_CONFIG_NOSYSTEM": "1"}
    res = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                          *args], capture_output=True, text=True, env=env, check=True)
    return res.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """The orchestrator's checkout: the fixture module committed as the base."""
    r = tmp_path / "repo"
    shutil.copytree(FIXTURE, r)
    _git(r, "init", "-q", "-b", "main")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "base")
    return r


@pytest.fixture
def base(repo):
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def tpl():
    return load_template("rest")


def _files(tpl, base, slots=SLOTS):
    return render(tpl, slots, _target(base))


def _gate_target(tpl, base, *, files=None, allow=ALLOW, action="generate", slots=SLOTS):
    return gates.GateTarget(target="GET /owners/{ownerId}", action=action, template=tpl,
                            render_target=_target(base), allow_hosts=allow,
                            files=tuple(files if files is not None else _files(tpl, base, slots)))


class FakeRunner:
    """Stands in for Maven in the build container. ``outcomes`` scripts the test
    runs: True passes every case, False fails one, ``"skip"`` skips one,
    ``"missing"`` leaves one case out, ``"noreport"`` writes no report,
    ``"timeout"`` times out. Compile results come from ``compile_rc``."""

    def __init__(self, root: Path, outcomes=(True, True, True, True, True), compile_rc=0,
                 compile_timeout=False, report_symlink=False):
        self.root = root
        self.outcomes = list(outcomes)
        self.compile_rc = compile_rc
        self.compile_timeout = compile_timeout
        self.report_symlink = report_symlink
        self.calls: list[list[str]] = []
        self.trees: list[str] = []

    def _tree(self, command):
        pom = command[command.index("-f") + 1]
        return pom[: -len("pom.xml")].rstrip("/")

    def run(self, command, timeout):
        self.calls.append(list(command))
        tree = self._tree(command)
        self.trees.append(tree)
        assert (self.root / tree / "pom.xml").is_file(), "built tree must hold the checked head"
        if "test-compile" in command:
            if self.compile_timeout:
                return gates.BuildResult(returncode=-1, output="", seconds=1.0, timed_out=True)
            rc = self.compile_rc.pop(0) if isinstance(self.compile_rc, list) else self.compile_rc
            return gates.BuildResult(returncode=rc, output=COMPILE_ERROR if rc else "")
        outcome = self.outcomes.pop(0)
        if outcome == "timeout":
            return gates.BuildResult(returncode=-1, seconds=900.0, timed_out=True)
        if outcome == "noreport":
            return gates.BuildResult(returncode=1, output="Could not connect to db")
        cases = list(CASES)
        failed = skipped = []
        if outcome is False:
            failed = [cases[0]]
        if outcome == "skip":
            skipped = [cases[0]]
        if outcome == "missing":
            cases = cases[1:]
        reports = self.root / tree / "target" / "surefire-reports"
        reports.mkdir(parents=True, exist_ok=True)
        xml = _surefire_xml(FQCN, cases, failed=failed, skipped=skipped)
        if self.report_symlink:
            outside = self.root.parent / "elsewhere.xml"
            outside.write_text(_surefire_xml(FQCN, list(CASES)))
            os.symlink(outside, reports / f"TEST-{FQCN}.xml")
        else:
            (reports / f"TEST-{FQCN}.xml").write_text(xml)
        rc = 1 if failed else 0
        return gates.BuildResult(returncode=rc, output="", seconds=2.0)


COMPILE_ERROR = ("[ERROR] COMPILATION ERROR :\n[ERROR] /work/t/src/test/java/org/example/X.java:[42,9] "
                 "cannot find symbol\n[INFO] BUILD FAILURE")


def _surefire_xml(fqcn, cases, failed=(), skipped=()):
    parts = []
    for c in cases:
        inner = ""
        if c in failed:
            inner = '<failure message="expected 200 but was 500" type="java.lang.AssertionError"/>'
        elif c in skipped:
            inner = "<skipped/>"
        parts.append(f'<testcase name="{c}" classname="{fqcn}" time="0.1">{inner}</testcase>')
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name="{fqcn}" '
            f'tests="{len(cases)}" failures="{len(failed)}" errors="0" skipped="{len(skipped)}">'
            + "".join(parts) + "</testsuite>")


class FakeCoverage:
    """Per-test coverage the fake pjacoco run produced (``by_id`` or one for all)."""

    def __init__(self, cov=None, by_id=None):
        self.cov = cov
        self.by_id = by_id or {}
        self.calls = []

    def read(self, runner, tree, module, test_ids, *, classes_tree):
        self.calls.append((tree, module, tuple(test_ids)))
        self.classes_trees = getattr(self, "classes_trees", []) + [classes_tree]
        return {t: self.by_id.get(t, self.cov) for t in test_ids}


def _cov(lines=(), branches=None):
    return gates.Coverage(frozenset(lines), dict(branches or {}))


BASE_COV = _cov([("org/example/petclinic/OwnerService.java", 12)])
NEW_COV = _cov([("org/example/petclinic/OwnerService.java", 12),
                ("org/example/petclinic/OwnerService.java", 17)])


class Regen:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def __call__(self, target, attempt, feedback):
        self.calls.append((target.target, attempt, feedback))
        nxt = self.results.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class FakeWriter:
    def __init__(self):
        self.written = []

    def write(self, record, body):
        policy = records.ConfidencePolicy.from_config(DEFAULTS)
        records.render(dataclasses.replace(record, run_id="run-1", decision_id="2026-12-18-run-1-001",
                                           created_at=record.created_at or _now()), body,
                       policy=policy)
        self.written.append((record, body))
        return f"decisions/2026-12-18/run-1-{len(self.written):03d}-{record.kind}.md"


def _now():
    from datetime import datetime, timezone
    return datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)


def _recorder(base, writer=None):
    return gates.GiveUpRecorder(writer or FakeWriter(), gates.RecordContext(
        trigger="pr", requester="member", repo="example/petclinic", commit=base))


def _cfg(cfg=None, max_attempts=None):
    """The config with ``limits.regenerate_loop`` set (total attempts per target)."""
    cfg = copy.deepcopy(cfg or DEFAULTS)
    if max_attempts is not None:
        cfg["limits"]["regenerate_loop"] = max_attempts
    return cfg


_UNSET = object()


def _run(repo, base, tmp_path, targets, *, runner=None, coverage=None, regenerate=None,
         cfg=None, recorder=None, max_attempts=None, base_coverage=_UNSET, **kw):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    runner = runner or FakeRunner(work)
    result = gates.run_gates(
        work, targets, _cfg(cfg, max_attempts), runner, run_id="run-1", repo=repo, base=base,
        regenerate=regenerate or Regen([]),
        coverage_reader=coverage or FakeCoverage(NEW_COV),
        base_coverage=BASE_COV if base_coverage is _UNSET else base_coverage,
        recorder=recorder or _recorder(base), **kw)
    return result, runner


def _gates_of(entry):
    return {g["name"]: g for g in entry["gates"]}


# ------------------------------------------------------------------ the happy path

def test_all_gates_pass_in_order(repo, base, tpl, tmp_path):
    result, runner = _run(repo, base, tmp_path, [_gate_target(tpl, base)])
    doc = result.document()
    schemas.validate("gates", doc)
    [entry] = doc["targets"]
    assert entry["passed"] is True and entry["attempt"] == 1 and entry["final"] is True
    assert [g["name"] for g in entry["gates"]] == list(gates.GATE_NAMES)
    by = _gates_of(entry)
    for name in gates.BUILD_GATES:
        assert by[name]["status"] == "pass", (name, by[name])
    for name in ("mutation", "contract", "unslop"):
        assert by[name]["status"] == "skipped" and by[name]["reason"] == "phase-1-scope"
    assert all(g["seconds"] >= 0 for g in entry["gates"])
    # one compile, then gates.green_runs (3) test runs of the generated class only
    assert sum("test-compile" in c for c in runner.calls) == 1
    tests = [c for c in runner.calls if "test" in c]
    assert len(tests) == DEFAULTS["gates"]["green_runs"] == 3
    assert all(f"-Dtest={FQCN}" in c for c in tests)
    outcome = result.targets[0]
    assert outcome.passed and not outcome.abandoned
    assert outcome.head == entry["head"]
    assert _git(repo, "rev-parse", f"{outcome.head}^") == base


def test_head_commit_holds_exactly_the_rendered_files(repo, base, tpl, tmp_path):
    files = _files(tpl, base)
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base, files=files)])
    head = result.targets[0].head
    changed = set(_git(repo, "diff", "--name-only", base, head).splitlines())
    assert changed == {f.path for f in files}
    for f in files:
        assert _git(repo, "show", f"{head}:{f.path}") == f.content.rstrip("\n")
    # nothing on a branch or HEAD moved: the commit is only an object
    assert _git(repo, "rev-parse", "HEAD") == base


def test_every_build_runs_in_its_own_fresh_tree(repo, base, tpl, tmp_path):
    result, runner = _run(repo, base, tmp_path, [_gate_target(tpl, base)])
    assert len(runner.trees) == 4
    assert len(set(runner.trees)) == 4  # never rebuild in a tree tests wrote to
    for t in runner.trees:
        assert not Path(t).is_absolute() and ".." not in Path(t).parts
    # the trees are not guessable from earlier ones (a test cannot pre-plant the next tree)
    names = [Path(t).name for t in runner.trees]
    assert all(re.fullmatch(r"[a-z-]+-[0-9a-f]{16,}", n) for n in names), names


def test_coverage_is_read_from_the_last_green_tree(repo, base, tpl, tmp_path):
    cov = FakeCoverage(NEW_COV)
    result, runner = _run(repo, base, tmp_path, [_gate_target(tpl, base)], coverage=cov)
    [(tree, module, ids)] = cov.calls
    assert tree == runner.trees[-1]
    # class files come from the compile tree, where no test has run
    assert cov.classes_trees == [runner.trees[0]]
    assert module == "" and set(ids) == set(TEST_IDS)


# ------------------------------------------------------------------ order: a failure stops later gates

def test_path_failure_never_builds(tmp_path, tpl):
    # a base with no pom.xml at the root: src/test is then not a module's test directory
    r = tmp_path / "repo"
    shutil.copytree(FIXTURE, r)
    (r / "pom.xml").unlink()
    (r / "README.md").write_text("x\n")
    _git(r, "init", "-q", "-b", "main")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "base")
    base = _git(r, "rev-parse", "HEAD")
    regen = Regen([])
    result, runner = _run(r, base, tmp_path, [_gate_target(tpl, base)], regenerate=regen)
    assert runner.calls == []
    [entry] = result.document()["targets"]
    by = _gates_of(entry)
    assert by["paths"]["status"] == "fail" and by["paths"]["reason"] == "path-violation"
    assert by["paths"]["detail"]["violations"]
    for name in ("static", "compile", "template", "green", "coverage"):
        assert by[name]["status"] == "not-run" and by[name]["reason"] == "earlier-gate-failed"
    # the template fixes where files go: regenerating cannot fix it
    assert regen.calls == [] and result.targets[0].abandoned


def test_static_failure_never_builds_and_is_regenerated(repo, base, tpl, tmp_path):
    files = _files(tpl, base)
    regen = Regen([files, files])
    result, runner = _run(repo, base, tmp_path, [_gate_target(tpl, base, files=files, allow=("db",))],
                          regenerate=regen)
    assert runner.calls == []
    doc = result.document()
    assert [e["attempt"] for e in doc["targets"]] == [1, 2, 3]
    for e in doc["targets"]:
        by = _gates_of(e)
        assert by["static"]["status"] == "fail" and by["static"]["reason"] == "static-finding"
        assert by["static"]["detail"]["engines"] == ["builtin"]
        assert any(f["rule_id"] == "network-host" for f in by["static"]["detail"]["findings"])
        assert by["compile"]["status"] == "not-run"
    assert [c[1] for c in regen.calls] == [2, 3]
    assert result.targets[0].abandoned and not result.targets[0].passed


def test_compile_failure_stops_template_green_and_coverage(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    runner = FakeRunner(work, compile_rc=1)
    cov = FakeCoverage(NEW_COV)
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], runner=runner, coverage=cov,
                     regenerate=Regen([RuntimeErrorLike()]), max_attempts=1)
    by = _gates_of(result.document()["targets"][0])
    assert by["compile"]["status"] == "fail" and by["compile"]["reason"] == "compile-error"
    assert "cannot find symbol" in by["compile"]["detail"]["output"]
    for name in ("template", "green", "coverage"):
        assert by[name]["status"] == "not-run"
    assert not any("test" in c and "test-compile" not in c for c in runner.calls)
    assert cov.calls == []


def test_a_missing_test_dependency_is_not_regenerated(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()

    class NoTestkit(FakeRunner):
        def run(self, command, timeout):
            if "test-compile" in command:
                self.calls.append(list(command))
                return gates.BuildResult(1, "[ERROR] /work/t/src/test/java/X.java:[13,34] package "
                                            "io.pjacoco.testkit.junit5 does not exist\n[ERROR] COMPILATION ERROR")
            return super().run(command, timeout)

    regen = Regen([])
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], runner=NoTestkit(work),
                     regenerate=regen)
    by = _gates_of(result.document()["targets"][0])
    assert by["compile"]["reason"] == "missing-test-dependency"
    assert by["compile"]["detail"]["packages"] == ["io.pjacoco.testkit.junit5"]
    assert regen.calls == [] and result.targets[0].abandoned


def test_regenerating_an_existing_test_removes_its_stale_stubs(repo, base, tpl, tmp_path):
    old = _files(tpl, base)
    head1 = gates.GitMaterializer(repo, base).materialize(_gate_target(tpl, base), old, 1)
    _git(repo, "update-ref", "refs/heads/main", head1)
    _git(repo, "reset", "-q", "--hard", head1)
    slots = copy.deepcopy(SLOTS)
    del slots["cases"][1]["stubs"]
    new = _files(tpl, head1, slots)
    head2 = gates.GitMaterializer(repo, head1).materialize(_gate_target(tpl, head1, files=new), new, 1)
    changes = _git(repo, "diff", "--name-status", head1, head2).splitlines()
    stale = [c for c in changes if c.startswith("D")]
    assert len(stale) == 1 and "/wiremock/mappings/" in stale[0]
    assert {c.split("\t", 1)[1] for c in changes} <= {f.path for f in old} | {f.path for f in new}


def test_reactor_builds_go_through_the_root_pom():
    cmds = gates.BuildCommands(reactor=True)
    assert cmds.compile("t", "petclinic/")[2:] == ["-f", "t/pom.xml", "-pl", "petclinic", "-am",
                                                   "test-compile"]
    assert gates.BuildCommands().compile("t", "petclinic/")[2:] == ["-f", "t/petclinic/pom.xml",
                                                                    "test-compile"]


class RuntimeErrorLike(Exception):
    pass


# ------------------------------------------------------------------ GREEN gates.green_runs times

@pytest.mark.parametrize("outcomes,runs,reason", [
    ((True, False), 2, "flaky"),
    ((True, True, False), 3, "flaky"),
    ((False,), 1, "failing"),
    (("skip",), 1, "tests-skipped"),
    (("missing",), 1, "tests-missing"),
    (("timeout",), 1, "timeout"),
])
def test_green_runs_until_the_first_failure(repo, base, tpl, tmp_path, outcomes, runs, reason):
    work = tmp_path / "work"
    work.mkdir()
    runner = FakeRunner(work, outcomes=outcomes)
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], runner=runner, max_attempts=1)
    by = _gates_of(result.document()["targets"][0])
    assert by["green"]["status"] == "fail" and by["green"]["reason"] == reason
    assert len(by["green"]["detail"]["runs"]) == runs
    assert by["coverage"]["status"] == "not-run"
    assert sum("test-compile" not in c for c in runner.calls) == runs


def test_one_failure_among_green_runs_is_unstable_and_regenerated(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    files = _files(tpl, base)
    runner = FakeRunner(work, outcomes=(True, True, False, True, True, True))
    regen = Regen([files])
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base, files=files)], runner=runner,
                     regenerate=regen)
    doc = result.document()
    assert [e["passed"] for e in doc["targets"]] == [False, True]
    assert _gates_of(doc["targets"][0])["green"]["reason"] == "flaky"
    assert doc["targets"][0]["final"] is False and doc["targets"][1]["final"] is True
    [(_, attempt, feedback)] = regen.calls
    assert attempt == 2 and feedback.failed_gate().name == "green"


def test_green_runs_follow_the_config(repo, base, tpl, tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["gates"]["green_runs"] = 5
    work = tmp_path / "work"
    work.mkdir()
    runner = FakeRunner(work, outcomes=[True] * 5)
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], runner=runner, cfg=cfg)
    by = _gates_of(result.document()["targets"][0])
    assert by["green"]["status"] == "pass" and len(by["green"]["detail"]["runs"]) == 5
    assert result.document()["settings"]["green_runs"] == 5


@pytest.mark.parametrize("value", [0, -1, True, "3", 1.5, 101])
def test_bad_green_runs_is_refused(repo, base, tpl, tmp_path, value):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["gates"]["green_runs"] = value
    with pytest.raises(gates.GateError):
        _run(repo, base, tmp_path, [_gate_target(tpl, base)], cfg=cfg)


def test_a_report_behind_a_symlink_is_not_trusted(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    runner = FakeRunner(work, report_symlink=True)
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], runner=runner, max_attempts=1)
    by = _gates_of(result.document()["targets"][0])
    assert by["green"]["status"] == "fail"
    assert by["green"]["reason"] == "unreadable-report"


def test_no_report_is_an_environment_problem_not_regenerated(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    regen = Regen([])
    runner = FakeRunner(work, outcomes=("noreport",))
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], runner=runner, regenerate=regen)
    by = _gates_of(result.document()["targets"][0])
    assert by["green"]["status"] == "fail" and by["green"]["reason"] == "environment"
    assert regen.calls == []
    assert result.targets[0].abandoned and result.targets[0].reason == "green:environment"


def test_compile_timeout_is_an_environment_problem(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    regen = Regen([])
    runner = FakeRunner(work, compile_timeout=True)
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], runner=runner, regenerate=regen)
    by = _gates_of(result.document()["targets"][0])
    assert by["compile"]["reason"] == "environment"
    assert regen.calls == []


# ------------------------------------------------------------------ coverage increase > 0

def test_coverage_without_increase_fails(repo, base, tpl, tmp_path):
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], coverage=FakeCoverage(BASE_COV),
                     max_attempts=1)
    by = _gates_of(result.document()["targets"][0])
    assert by["coverage"]["status"] == "fail" and by["coverage"]["reason"] == "no-increase"
    assert by["coverage"]["detail"]["new_lines"] == 0 and by["coverage"]["detail"]["new_branches"] == 0


def test_missing_per_test_exec_fails_and_is_not_regenerated(repo, base, tpl, tmp_path):
    regen = Regen([])
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], coverage=FakeCoverage(None),
                     regenerate=regen)
    by = _gates_of(result.document()["targets"][0])
    assert by["coverage"]["status"] == "fail" and by["coverage"]["reason"] == "coverage-missing"
    assert sorted(by["coverage"]["detail"]["missing"]) == sorted(TEST_IDS)
    assert regen.calls == [] and result.targets[0].abandoned


def test_one_test_without_its_own_exec_fails_the_gate(repo, base, tpl, tmp_path):
    # the class union gains, but one case's per-test exec is missing: attribution broke
    cov = FakeCoverage(by_id={TEST_IDS[0]: NEW_COV, TEST_IDS[1]: None})
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], coverage=cov, max_attempts=1)
    by = _gates_of(result.document()["targets"][0])
    assert by["coverage"]["status"] == "fail" and by["coverage"]["reason"] == "coverage-missing"
    assert by["coverage"]["detail"]["missing"] == [TEST_IDS[1]]


def test_a_new_branch_alone_is_an_increase(repo, base, tpl, tmp_path):
    key = ("org/example/petclinic/OwnerService.java", 12)
    base_cov = _cov([key], {key: 1})
    cov = FakeCoverage(_cov([key], {key: 2}))
    work = tmp_path / "work"
    work.mkdir()
    result = gates.run_gates(work, [_gate_target(tpl, base)], DEFAULTS, FakeRunner(work), run_id="run-1",
                             repo=repo, base=base, regenerate=Regen([]), coverage_reader=cov,
                             base_coverage=base_cov, recorder=_recorder(base))
    by = _gates_of(result.document()["targets"][0])
    assert by["coverage"]["status"] == "pass"
    assert by["coverage"]["detail"]["new_lines"] == 0 and by["coverage"]["detail"]["new_branches"] == 1


def test_every_test_must_add_coverage_of_its_own(repo, base, tpl, tmp_path):
    # the union gains (through the second case), but the first case only re-covers base lines
    only_base = BASE_COV
    cov = FakeCoverage(by_id={TEST_IDS[0]: only_base, TEST_IDS[1]: NEW_COV})
    files = _files(tpl, base)
    regen = Regen([files])
    work = tmp_path / "work"
    work.mkdir()
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base, files=files)], coverage=cov,
                     regenerate=regen, max_attempts=2,
                     runner=FakeRunner(work, outcomes=[True] * 6))
    by = _gates_of(result.document()["targets"][0])
    assert by["coverage"]["status"] == "fail" and by["coverage"]["reason"] == "no-increase"
    per = by["coverage"]["detail"]["per_test"]
    assert per[TEST_IDS[0]] == {"new_lines": 0, "new_branches": 0}
    assert per[TEST_IDS[1]] == {"new_lines": 1, "new_branches": 0}
    # the offending test ids are named, so the regenerate prompt can name them
    assert by["coverage"]["detail"]["no_increase"] == [TEST_IDS[0]]
    [(_, attempt, feedback)] = regen.calls
    assert attempt == 2 and feedback.failed_gate().detail["no_increase"] == [TEST_IDS[0]]


def test_no_baseline_fails_the_coverage_gate(repo, base, tpl, tmp_path):
    regen = Regen([])
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], base_coverage=None,
                     regenerate=regen)
    by = _gates_of(result.document()["targets"][0])
    assert by["coverage"]["status"] == "fail" and by["coverage"]["reason"] == "no-baseline"
    assert regen.calls == [] and result.targets[0].abandoned


def test_base_coverage_must_be_given(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(TypeError):
        gates.run_gates(work, [_gate_target(tpl, base)], DEFAULTS, FakeRunner(work), run_id="run-1",
                        repo=repo, base=base, regenerate=Regen([]),
                        coverage_reader=FakeCoverage(NEW_COV), recorder=_recorder(base))
    with pytest.raises(gates.GateError):
        _run(repo, base, tmp_path, [_gate_target(tpl, base)], base_coverage={"lines": []})


def test_an_explicit_empty_baseline_counts_everything_covered(repo, base, tpl, tmp_path):
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], base_coverage=gates.EMPTY_COVERAGE)
    by = _gates_of(result.document()["targets"][0])
    assert by["coverage"]["status"] == "pass"
    assert by["coverage"]["detail"]["baseline"] == "empty" and by["coverage"]["detail"]["new_lines"] == 2
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)])
    assert _gates_of(result.document()["targets"][0])["coverage"]["detail"]["baseline"] == "present"


def test_coverage_gain_arithmetic():
    a = ("A.java", 1)
    b = ("A.java", 2)
    base_cov = _cov([a], {a: 1})
    new = _cov([a, b], {a: 3, b: 1})
    assert new.gain_over(base_cov) == (1, 3)
    assert new.gain_over(gates.EMPTY_COVERAGE) == (2, 4)
    with pytest.raises(gates.CoverageError):
        new.gain_over(None)  # a missing baseline is never "nothing covered"
    assert gates.Coverage.union([base_cov, _cov([b], {a: 2})]) == _cov([a, b], {a: 2})


# ------------------------------------------------------------------ regeneration loop and give-up record

def test_regenerated_attempt_can_pass(repo, base, tpl, tmp_path):
    first = _files(tpl, base)
    slots = copy.deepcopy(SLOTS)
    slots["cases"][0]["description"] = "second answer"
    good = _files(tpl, base, slots)
    work = tmp_path / "work"
    work.mkdir()
    runner = FakeRunner(work, compile_rc=[1, 0])  # attempt 1 does not compile
    regen = Regen([good])
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base, files=first)], runner=runner,
                     regenerate=regen)
    outcome = result.targets[0]
    assert outcome.passed and len(outcome.attempts) == 2
    assert outcome.attempts[0].head != outcome.attempts[1].head
    assert outcome.files == tuple(good)
    assert outcome.head == outcome.attempts[1].head


def test_give_up_after_three_attempts_and_record(repo, base, tpl, tmp_path):
    files = _files(tpl, base)
    work = tmp_path / "work"
    work.mkdir()
    runner = FakeRunner(work, compile_rc=1)
    regen = Regen([files, files, files])
    writer = FakeWriter()
    recorder = gates.GiveUpRecorder(writer, gates.RecordContext(
        trigger="pr", requester="member", repo="example/petclinic", commit=base))
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base, files=files)], runner=runner,
                     regenerate=regen, recorder=recorder)
    outcome = result.targets[0]
    assert outcome.abandoned and not outcome.passed
    assert len(outcome.attempts) == DEFAULTS["limits"]["regenerate_loop"] == 3
    assert len(regen.calls) == 2  # attempts 2 and 3 only
    assert outcome.reason == "compile:compile-error"
    [(record, body)] = writer.written
    assert record.kind == "generate" and record.iterations == 3
    assert record.result.startswith("abandoned")
    assert record.evidence_stats.basis == frozenset({records.CODE})
    assert "compile" in body.evidence
    assert "attempt limit (3)" in body.rejected
    assert outcome.record == "decisions/2026-12-18/run-1-001-generate.md"
    doc = result.document()
    assert doc["targets"][-1]["abandoned"] is True and doc["targets"][-1]["reason"] == outcome.reason
    assert doc["targets"][-1]["record"] == outcome.record


def test_regeneration_failure_abandons(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    writer = FakeWriter()
    recorder = gates.GiveUpRecorder(writer, gates.RecordContext(
        trigger="schedule", requester="bot", repo="example/petclinic", commit=base))
    regen = Regen([gates.RegenerationError("answer failed the slot schema twice")])
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base, action="augment")],
                     runner=FakeRunner(work, compile_rc=1), regenerate=regen, recorder=recorder)
    outcome = result.targets[0]
    assert outcome.abandoned and outcome.reason == "regenerate-failed"
    assert len(outcome.attempts) == 1
    assert writer.written[0][0].kind == "augment"


def test_record_write_failure_is_not_swallowed(repo, base, tpl, tmp_path):
    class Broken:
        def write(self, record, body):
            raise records.RecordWriteError("push failed")

    work = tmp_path / "work"
    work.mkdir()
    recorder = gates.GiveUpRecorder(Broken(), gates.RecordContext(
        trigger="pr", requester="member", repo="example/petclinic", commit=base))
    with pytest.raises(records.RecordWriteError):
        _run(repo, base, tmp_path, [_gate_target(tpl, base)], runner=FakeRunner(work, compile_rc=1),
             regenerate=Regen([]), recorder=recorder, max_attempts=1)


def test_agent_files_are_never_written(repo, base, tpl, tmp_path):
    # regenerate hands back a file that render() did not make (e.g. agent output)
    forged = [GeneratedFile(path=f.path, content=f.content, role=f.role, origin_id=f.origin_id,
                            case_id=f.case_id) for f in _files(tpl, base)]
    work = tmp_path / "work"
    work.mkdir()
    runner = FakeRunner(work, compile_rc=1)
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)], runner=runner,
                     regenerate=Regen([forged]))
    second = result.document()["targets"][1]
    by = _gates_of(second)
    assert by["paths"]["status"] == "fail" and by["paths"]["reason"] == "write-refused"
    assert "head" not in second
    assert result.targets[0].abandoned
    assert sum("test-compile" in c for c in runner.calls) == 1  # only attempt 1 was built


def test_several_targets_are_judged_separately(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    other = RestTarget(method="POST", path="/owners", package="org.example.petclinic.blackbox",
                       sut_url="http://sut:8080", wiremock_url="http://wiremock:8080",
                       db_url="jdbc:mysql://db:3306/petclinic", commit=base)
    slots = {"cases": [{"name": "create_code201", "expected_status": 201,
                        "expected_status_source": "spec", "body": {"lastName": "Davis"}}]}
    t2 = gates.GateTarget(target="POST /owners", action="generate", template=tpl, render_target=other,
                          allow_hosts=("db",), files=tuple(render(tpl, slots, other)))
    result, runner = _run(repo, base, tmp_path, [_gate_target(tpl, base), t2], runner=FakeRunner(work),
                          regenerate=Regen([gates.RegenerationError("no")]))
    assert [t.passed for t in result.targets] == [True, False]
    assert [e["target"] for e in result.document()["targets"]] == ["GET /owners/{ownerId}", "POST /owners"]


# ------------------------------------------------------------------ template conformance

def _exported(repo, head, tmp_path):
    dest = tmp_path / "exp"
    gates.export_tree(repo, head, dest)
    return dest


def test_template_check_passes_for_rendered_files(repo, base, tpl, tmp_path):
    files = _files(tpl, base)
    head = gates.GitMaterializer(repo, base).materialize(_gate_target(tpl, base), files, 1)
    res = gates.check_template(tpl, files, _exported(repo, head, tmp_path))
    assert res.status == "pass", res.detail


def test_template_check_finds_a_changed_file(repo, base, tpl, tmp_path):
    files = _files(tpl, base)
    head = gates.GitMaterializer(repo, base).materialize(_gate_target(tpl, base), files, 1)
    tree = _exported(repo, head, tmp_path)
    test = next(f for f in files if f.role == "test")
    p = tree / test.path
    p.write_text(p.read_text().replace('@Tag("bbtg-generated")\n', ""))
    res = gates.check_template(tpl, files, tree)
    assert res.status == "fail" and res.reason == "template-mismatch"
    problems = " ".join(res.detail["problems"])
    assert test.path in problems and "bbtg-generated" in problems


@pytest.mark.parametrize("mutate,needle", [
    (lambda m: m["template"].update(version="0.9"), "template version"),
    (lambda m: m["template"].update(digest="0" * 64), "template digest"),
    (lambda m: m["cases"].pop(), "case"),
])
def test_template_check_reads_the_manifest(repo, base, tpl, tmp_path, mutate, needle):
    files = _files(tpl, base)
    manifest = next(f for f in files if f.role == "manifest")
    data = json.loads(manifest.content)
    mutate(data)
    forged = [dataclasses.replace(f, content=json.dumps(data)) if f is manifest else f for f in files]
    tree = tmp_path / "t"
    for f in forged:
        (tree / f.path).parent.mkdir(parents=True, exist_ok=True)
        (tree / f.path).write_text(f.content)
    res = gates.check_template(tpl, forged, tree)
    assert res.status == "fail"
    assert any(needle in p for p in res.detail["problems"]), res.detail


def test_template_check_needs_every_case_as_a_test_method(repo, base, tpl, tmp_path):
    files = _files(tpl, base)
    test = next(f for f in files if f.role == "test")
    forged = [dataclasses.replace(f, content=f.content.replace("@Test\n", "@Disabled\n", 1))
              if f is test else f for f in files]
    tree = tmp_path / "t"
    for f in forged:
        (tree / f.path).parent.mkdir(parents=True, exist_ok=True)
        (tree / f.path).write_text(f.content)
    res = gates.check_template(tpl, forged, tree)
    assert res.status == "fail"
    assert any("@Test" in p for p in res.detail["problems"]), res.detail


# ------------------------------------------------------------------ tree export and materializing

def test_export_tree_writes_the_commit_exactly(repo, base, tmp_path):
    (repo / "run.sh").write_text("#!/bin/sh\n")
    os.chmod(repo / "run.sh", 0o755)
    os.symlink("pom.xml", repo / "link")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "more")
    head = _git(repo, "rev-parse", "HEAD")
    (repo / "pom.xml").write_text("dirty work tree, not in the commit")
    dest = tmp_path / "out"
    gates.export_tree(repo, head, dest, links="keep")
    assert (dest / "pom.xml").read_bytes() == (FIXTURE / "pom.xml").read_bytes()
    assert os.access(dest / "run.sh", os.X_OK)
    assert os.readlink(dest / "link") == "pom.xml"
    assert not (dest / ".git").exists()
    with pytest.raises(gates.GateError):
        gates.export_tree(repo, head, dest)  # never into an existing directory
    with pytest.raises(gates.GateError):
        gates.export_tree(repo, "HEAD", tmp_path / "x")  # full commit ids only


def test_materialize_refuses_to_replace_a_hand_written_file(repo, base, tpl, tmp_path):
    files = _files(tpl, base)
    test = next(f for f in files if f.role == "test")
    p = repo / test.path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("// written by a person\nclass X {}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "hand-written test")
    base2 = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(gates.MaterializeError):
        gates.GitMaterializer(repo, base2).materialize(_gate_target(tpl, base2), files, 1)


def test_repo_inside_the_build_root_is_refused(repo, base, tpl, tmp_path):
    with pytest.raises(gates.GateError):
        gates.run_gates(repo.parent, [_gate_target(tpl, base)], DEFAULTS, FakeRunner(repo.parent),
                        run_id="run-1", repo=repo, base=base, regenerate=Regen([]),
                        coverage_reader=FakeCoverage(NEW_COV), base_coverage=BASE_COV,
                        recorder=_recorder(base))


# ------------------------------------------------------------------ reports and coverage parsing

JACOCO_XML = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<!DOCTYPE report PUBLIC "-//JACOCO//DTD Report 1.1//EN" "report.dtd">
<report name="t"><sessioninfo id="s" start="1" dump="2"/>
<package name="org/example/petclinic">
<class name="org/example/petclinic/OwnerService" sourcefilename="OwnerService.java"/>
<sourcefile name="OwnerService.java">
<line nr="12" mi="0" ci="3" mb="0" cb="0"/>
<line nr="17" mi="0" ci="2" mb="1" cb="1"/>
<line nr="20" mi="4" ci="0" mb="2" cb="0"/>
<counter type="LINE" missed="1" covered="2"/>
</sourcefile></package></report>"""


def test_parse_jacoco_xml():
    cov = gates.parse_jacoco_xml(JACOCO_XML)
    k = "org/example/petclinic/OwnerService.java"
    assert cov.lines == frozenset({(k, 12), (k, 17)})
    assert dict(cov.branches) == {(k, 17): 1}


@pytest.mark.parametrize("data", [
    b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><report>&a;</report>',
    b"<report><package",
    b"<notareport/>",
    b'<report><package name="p"><sourcefile name="A.java"><line nr="x" ci="1" cb="0"/></sourcefile></package></report>',
])
def test_bad_jacoco_xml_is_refused(data):
    with pytest.raises(gates.CoverageError):
        gates.parse_jacoco_xml(data)


def test_parse_surefire_report():
    rep = gates.parse_surefire(_surefire_xml(FQCN, ["a", "b", "c"], failed=["b"], skipped=["c"]).encode())
    assert rep.passed == frozenset({"a"}) and rep.failed == frozenset({"b"})
    assert rep.skipped == frozenset({"c"})
    with pytest.raises(gates.GateError):
        gates.parse_surefire(b'<!DOCTYPE x [<!ENTITY e "x">]><testsuite/>')


def test_jacoco_cli_reader_builds_one_report_per_test(tmp_path):
    work = tmp_path / "work"
    tree = "t-0123456789abcdef"
    exec_dir = work / tree / "target" / "pjacoco"
    exec_dir.mkdir(parents=True)
    (exec_dir / f"{TEST_IDS[0]}.exec").write_bytes(b"\x01\xc0\xc0")
    calls = []

    class R:
        def run(self, command, timeout):
            calls.append(list(command))
            out = command[command.index("--xml") + 1]
            (work / out).parent.mkdir(parents=True, exist_ok=True)
            (work / out).write_bytes(JACOCO_XML)
            return gates.BuildResult(returncode=0)

    reader = gates.JacocoCliReader(cli_jar="/opt/jacoco/jacococli.jar", root=work)
    got = reader.read(R(), tree, "", TEST_IDS, classes_tree="c-0123456789abcdef")
    assert got[TEST_IDS[1]] is None  # no exec for that test: nothing attributed to it
    assert got[TEST_IDS[0]].lines
    [cmd] = calls
    assert cmd[:4] == ["java", "-jar", "/opt/jacoco/jacococli.jar", "report"]
    assert cmd[4] == f"{tree}/target/pjacoco/{TEST_IDS[0]}.exec"
    # classes come from the clean compile tree, never from the tree the tests ran in
    assert cmd[cmd.index("--classfiles") + 1] == "c-0123456789abcdef/target/classes"


def test_jacoco_cli_reader_reads_the_sut_exec_dir_with_compile_tree_classes(tmp_path):
    """REST black-box tests are measured in the SUT's JVM: its exec files are mounted
    out to one directory of the build root, whatever tree ran (Task 23 review 9)."""
    work = tmp_path / "work"
    tree = "t-0123456789abcdef"
    (work / tree / "target" / "pjacoco").mkdir(parents=True)
    (work / tree / "target" / "pjacoco" / f"{TEST_IDS[1]}.exec").write_bytes(b"x")  # ignored
    (work / "sut-exec").mkdir()
    (work / "sut-exec" / f"{TEST_IDS[0]}.exec").write_bytes(b"\x01\xc0\xc0")
    calls = []

    class R:
        def run(self, command, timeout):
            calls.append(list(command))
            out = command[command.index("--xml") + 1]
            (work / out).write_bytes(JACOCO_XML)
            return gates.BuildResult(returncode=0)

    reader = gates.JacocoCliReader(cli_jar="/opt/jacoco/jacococli.jar", root=work,
                                   exec_root="sut-exec")
    got = reader.read(R(), tree, "", TEST_IDS, classes_tree="c-0123456789abcdef")
    assert got[TEST_IDS[0]].lines and got[TEST_IDS[1]] is None
    [cmd] = calls
    assert cmd[4] == f"sut-exec/{TEST_IDS[0]}.exec"
    assert cmd[cmd.index("--classfiles") + 1] == "c-0123456789abcdef/target/classes"
    for bad in ("/abs", "../up", "a b"):
        with pytest.raises(gates.CoverageError):
            gates.JacocoCliReader(cli_jar="/x.jar", root=work, exec_root=bad)


@pytest.mark.parametrize("bad", ["a/b#c", "Foo#..", "Foo", "#x", "a.b#c d"])
def test_bad_test_ids_are_refused(bad, tmp_path):
    reader = gates.JacocoCliReader(cli_jar="/x.jar", root=tmp_path)
    with pytest.raises(gates.CoverageError):
        reader.read(None, "t", "", [bad], classes_tree="c")


# ------------------------------------------------------------------ build runners

def test_container_build_runner_uses_the_build_plan(tmp_path):
    plan = containers.ContainerPlan.for_build("run-1", tmp_path, "sha256:" + "a" * 64, None,
                                              user="1000:1000")
    seen = []

    class Res:
        returncode = 0
        stdout = "BUILD SUCCESS"
        stderr = ""

    def docker(argv, timeout):
        seen.append((list(argv), timeout))
        return Res()

    r = gates.ContainerBuildRunner(plan, runner=docker)
    res = r.run(["mvn", "-B", "-f", "t/pom.xml", "test-compile"], 600)
    assert res.returncode == 0 and "BUILD SUCCESS" in res.output
    [(argv, timeout)] = seen
    assert argv[:5] == ["docker", "exec", "--workdir", "/work", plan.name]
    # each step runs in its own process group (setsid), killed when the step ends
    assert argv[5:9] == ["sh", "-c", gates.STEP_SCRIPT, gates.STEP_NAME]
    assert argv[9:] == ["mvn", "-B", "-f", "t/pom.xml", "test-compile"] and timeout == 600

    calls = []

    def slow(argv, timeout):
        calls.append(list(argv))
        if len(calls) == 1:
            raise containers.ContainerError("docker exec timed out")
        return Res()

    assert gates.ContainerBuildRunner(plan, runner=slow).run(["mvn"], 1).timed_out
    # the timed-out step's group is killed in the container; the container stays
    assert calls[1][:5] == ["docker", "exec", "--workdir", "/work", plan.name]
    assert calls[1][5:] == ["sh", "-c", gates.STEP_KILL_SCRIPT]


def test_step_script_kills_the_steps_group_but_not_the_shell(tmp_path):
    """The wrapper, run here with sh: a background child the step leaves behind is
    killed when the step ends; the caller (the container's idle process) is not."""
    import shutil
    if not shutil.which("setsid"):
        pytest.skip("setsid not on this machine")
    pidfile = tmp_path / "child.pid"
    script = gates.STEP_SCRIPT.replace(gates.STEP_PIDFILE, str(tmp_path / "step.pid"))
    step = f"sleep 300 & echo $! > {pidfile}; exit 3"
    res = subprocess.run(["sh", "-c", script, gates.STEP_NAME, "sh", "-c", step],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 3
    child = int(pidfile.read_text())
    import time as _t
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        _t.sleep(0.1)
    else:
        pytest.fail("the step's leftover child is still running")
    assert not (tmp_path / "step.pid").exists()


def test_run_gates_takes_a_build_plan(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    plan = containers.ContainerPlan.for_build("run-1", work, "sha256:" + "a" * 64, None,
                                              user="1000:1000")
    with pytest.raises(gates.GateError):
        gates.run_gates(work, [], DEFAULTS, object(), run_id="run-1", repo=repo, base=base,
                        regenerate=Regen([]), coverage_reader=FakeCoverage(NEW_COV),
                        base_coverage=BASE_COV, recorder=_recorder(base))
    res = gates.run_gates(work, [], DEFAULTS, plan, run_id="run-1", repo=repo, base=base,
                          regenerate=Regen([]), coverage_reader=FakeCoverage(NEW_COV),
                          base_coverage=BASE_COV, recorder=_recorder(base))
    assert res.document()["targets"] == []


# ------------------------------------------------------------------ gates.json schema

def test_gates_json_schema_takes_the_new_fields():
    doc = {"run_id": "r1", "settings": {"green_runs": 3, "max_attempts": 3, "static_engine": "builtin"},
           "targets": [{"target": "GET /x", "attempt": 1, "passed": False, "final": True,
                        "abandoned": True, "reason": "green:flaky", "head": "a" * 40,
                        "started_at": "2026-12-18T09:00:00Z", "seconds": 12.5,
                        "record": "decisions/2026-12-18/r1-001-generate.md",
                        "gates": [{"name": "paths", "status": "pass", "seconds": 0.1},
                                  {"name": "green", "status": "fail", "reason": "flaky",
                                   "detail": {"runs": []}},
                                  {"name": "coverage", "status": "not-run",
                                   "reason": "earlier-gate-failed"},
                                  {"name": "mutation", "status": "skipped", "reason": "phase-1-scope"}]}]}
    schemas.validate("gates", doc)
    bad = copy.deepcopy(doc)
    bad["targets"][0]["gates"][2]["status"] = "maybe"
    with pytest.raises(SchemaError):
        schemas.validate("gates", bad)
    bad = copy.deepcopy(doc)
    bad["targets"][0]["head"] = "HEAD"
    with pytest.raises(SchemaError):
        schemas.validate("gates", bad)


def test_document_is_schema_checked(repo, base, tpl, tmp_path):
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)])
    doc = result.document()
    doc["targets"][0]["gates"][0]["status"] = "ok"
    with pytest.raises(SchemaError):
        schemas.validate("gates", doc)
    assert json.loads(json.dumps(result.document())) == result.document()


# ------------------------------------------------------------------ review fixes (Task 22 review)

@pytest.mark.parametrize("loop", [1, 2, 5])
def test_attempt_limit_comes_from_limits_regenerate_loop(repo, base, tpl, tmp_path, loop):
    files = _files(tpl, base)
    work = tmp_path / "work"
    work.mkdir()
    writer = FakeWriter()
    regen = Regen([files] * 10)
    cfg = _cfg(max_attempts=loop)
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base, files=files)], cfg=cfg,
                     runner=FakeRunner(work, compile_rc=1), regenerate=regen,
                     recorder=_recorder(base, writer))
    outcome = result.targets[0]
    assert len(outcome.attempts) == loop and outcome.abandoned
    assert len(regen.calls) == loop - 1
    assert result.document()["settings"]["max_attempts"] == loop
    [(record, body)] = writer.written
    assert record.iterations == loop
    assert f"attempt limit ({loop})" in body.rejected


@pytest.mark.parametrize("value", [0, -1, True, "3", 1.5, None, 101])
def test_bad_regenerate_loop_is_refused(repo, base, tpl, tmp_path, value):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["limits"]["regenerate_loop"] = value  # 0 too: it counts every attempt, the first included
    with pytest.raises(gates.GateError):
        _run(repo, base, tmp_path, [_gate_target(tpl, base)], cfg=cfg)


def test_missing_regenerate_loop_is_refused(repo, base, tpl, tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    del cfg["limits"]["regenerate_loop"]
    with pytest.raises(gates.GateError):
        _run(repo, base, tmp_path, [_gate_target(tpl, base)], cfg=cfg)


def test_attempt_limit_has_no_override_besides_config(repo, base, tpl, tmp_path):
    assert not hasattr(gates, "MAX_ATTEMPTS")
    with pytest.raises(TypeError):
        _run(repo, base, tmp_path, [_gate_target(tpl, base)], max_attempts_override=1)
    work = tmp_path / "w2"
    work.mkdir()
    with pytest.raises(TypeError):
        gates.run_gates(work, [], DEFAULTS, FakeRunner(work), run_id="run-1", repo=repo, base=base,
                        regenerate=Regen([]), coverage_reader=FakeCoverage(NEW_COV),
                        base_coverage=BASE_COV, recorder=_recorder(base), max_attempts=1)


class CrashingCoverage:
    def __init__(self, exc):
        self.exc = exc

    def read(self, runner, tree, module, test_ids, *, classes_tree):
        raise self.exc


def test_a_crashing_gate_is_a_recorded_fail(repo, base, tpl, tmp_path):
    writer = FakeWriter()
    regen = Regen([])
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base)],
                     coverage=CrashingCoverage(RuntimeError("reader blew up")), regenerate=regen,
                     recorder=_recorder(base, writer))
    doc = result.document()  # gates.json is still written (and schema-valid)
    by = _gates_of(doc["targets"][0])
    assert by["coverage"]["status"] == "fail" and by["coverage"]["reason"] == "gate-crashed"
    assert "RuntimeError" in by["coverage"]["detail"] and "reader blew up" in by["coverage"]["detail"]
    assert regen.calls == []
    outcome = result.targets[0]
    assert outcome.abandoned and outcome.reason == "coverage:gate-crashed"
    assert len(writer.written) == 1  # the give-up path still ran


def test_a_crashing_static_check_fails_and_stops_later_gates(repo, base, tpl, tmp_path, monkeypatch):
    def boom(*a, **kw):
        raise ValueError("odd input")

    monkeypatch.setattr(gates.static_check, "scan", boom)
    result, runner = _run(repo, base, tmp_path, [_gate_target(tpl, base)])
    by = _gates_of(result.document()["targets"][0])
    assert by["static"]["status"] == "fail" and by["static"]["reason"] == "gate-crashed"
    assert "ValueError" in by["static"]["detail"]
    assert by["compile"]["status"] == "not-run" and runner.calls == []


def test_a_crash_in_one_target_does_not_lose_the_others(repo, base, tpl, tmp_path):
    class OnceBroken:
        n = 0

        def read(self, runner, tree, module, test_ids, *, classes_tree):
            self.n += 1
            if self.n == 1:
                raise KeyError("x")
            return {t: NEW_COV for t in test_ids}

    work = tmp_path / "work"
    work.mkdir()
    result, _ = _run(repo, base, tmp_path, [_gate_target(tpl, base), _gate_target(tpl, base)],
                     coverage=OnceBroken(), runner=FakeRunner(work, outcomes=[True] * 6))
    assert [t.passed for t in result.targets] == [False, True]


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(3),
                                 records.RecordWriteError("push failed")])
def test_stop_signals_inside_a_gate_still_propagate(repo, base, tpl, tmp_path, exc):
    with pytest.raises(type(exc)):
        _run(repo, base, tmp_path, [_gate_target(tpl, base)], coverage=CrashingCoverage(exc))


@pytest.mark.parametrize("drop", ["static", "green", "coverage", "template"])
def test_a_template_cannot_switch_a_gate_off(repo, base, tpl, tmp_path, drop):
    desc = copy.deepcopy(tpl.descriptor)
    desc["gates"] = [g for g in desc["gates"] if g != drop]
    weak = dataclasses.replace(tpl, descriptor=desc)
    files = _files(tpl, base)
    target = gates.GateTarget(target="GET /owners/{ownerId}", action="generate", template=weak,
                              render_target=_target(base), allow_hosts=ALLOW, files=tuple(files))
    result, _ = _run(repo, base, tmp_path, [target])
    by = _gates_of(result.document()["targets"][0])
    assert not result.targets[0].passed
    assert all(by[n]["status"] != "skipped" for n in gates.BUILD_GATES)
    assert by["template"]["status"] == "fail"
    assert any(drop in p and "gate" in p for p in by["template"]["detail"]["problems"])


def test_the_give_up_recorder_is_required(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    kw = {"run_id": "run-1", "repo": repo, "base": base, "regenerate": Regen([]),
          "coverage_reader": FakeCoverage(NEW_COV), "base_coverage": BASE_COV}
    with pytest.raises(TypeError):
        gates.run_gates(work, [], DEFAULTS, FakeRunner(work), **kw)
    with pytest.raises(gates.GateError):
        gates.run_gates(work, [], DEFAULTS, FakeRunner(work), recorder=None, **kw)


def test_build_trees_carry_no_symbolic_links(repo, base, tpl, tmp_path):
    os.symlink("/etc", repo / "escape")
    os.symlink("pom.xml", repo / "inside")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "links")
    base2 = _git(repo, "rev-parse", "HEAD")
    work = tmp_path / "work"
    work.mkdir()
    runner = FakeRunner(work)
    result, _ = _run(repo, base2, tmp_path, [_gate_target(tpl, base2)], runner=runner)
    assert result.targets[0].passed
    for t in runner.trees:
        assert not os.path.lexists(work / t / "escape") and not os.path.lexists(work / t / "inside")
    by = _gates_of(result.document()["targets"][0])
    assert by["compile"]["detail"]["skipped_links"] == ["escape", "inside"]
    # the generated commit itself keeps the repository's links (only objects are written)
    assert _git(repo, "cat-file", "-p", f"{result.targets[0].head}:escape") == "/etc"


def test_export_tree_can_skip_links(repo, base, tmp_path):
    os.symlink("pom.xml", repo / "link")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "link")
    head = _git(repo, "rev-parse", "HEAD")
    skipped = gates.export_tree(repo, head, tmp_path / "out", links="skip")
    assert skipped == ["link"] and not os.path.lexists(tmp_path / "out" / "link")
    with pytest.raises(gates.GateError):
        gates.export_tree(repo, head, tmp_path / "out2", links="follow")


def test_local_build_runner_kills_what_the_build_left_running(tmp_path):
    runner = gates.LocalBuildRunner(tmp_path)
    res = runner.run(["sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"], 30)
    assert res.returncode == 0
    pid = int(res.output.strip())

    def alive(p):
        try:
            with open(f"/proc/{p}/stat") as fh:
                return fh.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
        except FileNotFoundError:
            return False

    import time
    for _ in range(50):
        if not alive(pid):
            break
        time.sleep(0.05)
    assert not alive(pid)


def test_jacoco_cli_reader_refuses_an_incomplete_pjacoco_exec(tmp_path):
    work = tmp_path / "work"
    tree = "t-0123456789abcdef"
    exec_dir = work / tree / "target" / "pjacoco"
    exec_dir.mkdir(parents=True)
    for tid, status in zip(TEST_IDS, ("partial", "complete")):
        (exec_dir / f"{tid}.exec").write_bytes(b"\x01\xc0\xc0")
        (exec_dir / f"{tid}.json").write_text(json.dumps({"status": status}))
    calls = []

    class R:
        def run(self, command, timeout):
            calls.append(list(command))
            out = command[command.index("--xml") + 1]
            (work / out).write_bytes(JACOCO_XML)
            return gates.BuildResult(returncode=0)

    got = gates.JacocoCliReader(cli_jar="/x.jar", root=work).read(R(), tree, "", TEST_IDS,
                                                                  classes_tree="c")
    assert got[TEST_IDS[0]] is None  # partial: not this test's whole coverage
    assert got[TEST_IDS[1]] is not None and len(calls) == 1


# ------------------------------------------------------------------ real JDK / Maven (deselected by default)

def _maven_classpath(tmp_path: Path, deps: list[str]) -> str:
    pom = tmp_path / "cp" / "pom.xml"
    pom.parent.mkdir(parents=True)
    dep_xml = "".join(
        "<dependency><groupId>{}</groupId><artifactId>{}</artifactId><version>{}</version>"
        "</dependency>".format(*d.split(":")) for d in deps)
    pom.write_text('<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
                   "<groupId>x</groupId><artifactId>cp</artifactId><version>1</version>"
                   f"<dependencies>{dep_xml}</dependencies></project>")
    out = tmp_path / "cp" / "cp.txt"
    res = subprocess.run(["mvn", "-B", "-q", "-f", str(pom), "dependency:build-classpath",
                          f"-Dmdep.outputFile={out}"], capture_output=True, text=True, timeout=600)
    if res.returncode != 0:
        pytest.skip(f"Maven Central not reachable: {res.stdout[-400:]}{res.stderr[-400:]}")
    return out.read_text().strip()


REST_DEPS = [
    "io.github.beltian.pjacoco:pjacoco-testkit-junit5:2.0.0",
    "io.github.beltian.pjacoco:pjacoco-testkit-restassured:2.0.0",
    "io.rest-assured:rest-assured:5.4.0",
    "org.junit.jupiter:junit-jupiter:5.10.2",
    "org.hamcrest:hamcrest:2.2",
]


@pytest.mark.maven
def test_rendered_rest_sample_compiles_for_java_8(tmp_path, tpl):
    commit = "0" * 40
    files = render(tpl, SLOTS, _target(commit))
    out = tmp_path / "src"
    for f in files:
        (out / f.path).parent.mkdir(parents=True, exist_ok=True)
        (out / f.path).write_text(f.content)
    cp = _maven_classpath(tmp_path, REST_DEPS)
    java = [str(out / f.path) for f in files if f.path.endswith(".java")]
    res = subprocess.run(["javac", "--release", "8", "-Xlint:-options", "-Werror", "-cp", cp,
                          "-d", str(tmp_path / "classes"), *java], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    cls = next((tmp_path / "classes").rglob("OwnersOwnerIdGetBlackBoxTest.class"))
    assert cls.read_bytes()[6:8] == b"\x00\x34"  # class file major version 52 = Java 8


def _local_tree(tmp_path: Path) -> tuple[Path, str]:
    work = tmp_path / "work"
    work.mkdir()
    shutil.copytree(FIXTURE, work / "t-fixture")
    return work, "t-fixture"


@pytest.mark.maven
def test_local_maven_compile_and_green_steps(tmp_path):
    work, tree = _local_tree(tmp_path)
    runner = gates.LocalBuildRunner(work)
    cmds = gates.BuildCommands()
    res = runner.run(cmds.compile(tree, ""), 900)
    if res.returncode != 0 and "Could not resolve" in res.output:
        pytest.skip("Maven Central not reachable")
    assert res.returncode == 0, res.output
    fqcn = "org.example.petclinic.OwnerServiceTest"
    run = gates.green_run(runner, cmds, work, tree, "", fqcn, ["existingOwner", "unknownOwner"], 900)
    assert run["result"] == "pass", run
    # surefire names test cases by method, also with @DisplayName
    run = gates.green_run(runner, cmds, work, tree, "", fqcn, ["existingOwner", "missingCase"], 900)
    assert run["result"] == "tests-missing", run
    broken, tree2 = tmp_path / "work" / "t-broken", "t-broken"
    shutil.copytree(FIXTURE, broken)
    p = broken / "src" / "test" / "java" / "org" / "example" / "petclinic" / "OwnerServiceTest.java"
    p.write_text(p.read_text().replace("status(7)", "statusOf(7)"))
    res = runner.run(cmds.compile(tree2, ""), 900)
    assert res.returncode != 0 and "cannot find symbol" in res.output
    assert gates.classify_compile_failure(res.output) == "compile-error"


@pytest.mark.maven
def test_local_jacoco_cli_reader_reads_real_exec(tmp_path):
    work, tree = _local_tree(tmp_path)
    runner = gates.LocalBuildRunner(work)
    res = runner.run(gates.BuildCommands().compile(tree, ""), 900)
    assert res.returncode == 0, res.output
    jars = tmp_path / "jars"
    res = subprocess.run(["mvn", "-B", "-q", "dependency:copy",
                          "-Dartifact=org.jacoco:org.jacoco.agent:0.8.12:jar:runtime",
                          f"-DoutputDirectory={jars}"], capture_output=True, text=True, timeout=600)
    res2 = subprocess.run(["mvn", "-B", "-q", "dependency:copy",
                           "-Dartifact=org.jacoco:org.jacoco.cli:0.8.12:jar:nodeps",
                           f"-DoutputDirectory={jars}"], capture_output=True, text=True, timeout=600)
    if res.returncode or res2.returncode:
        pytest.skip("JaCoCo jars not reachable")
    agent = next(jars.glob("org.jacoco.agent-*runtime.jar"))
    cli = next(jars.glob("org.jacoco.cli-*nodeps.jar"))
    tid = "org.example.petclinic.OwnerServiceTest#unknownOwner"
    exec_file = work / tree / "target" / "pjacoco" / f"{tid}.exec"
    exec_file.parent.mkdir(parents=True)
    subprocess.run(["java", f"-javaagent:{agent}=destfile={exec_file}", "-cp",
                    str(work / tree / "target" / "classes"), "org.example.petclinic.OwnerService", "7"],
                   check=True, capture_output=True)
    reader = gates.JacocoCliReader(cli_jar=str(cli), root=work)
    got = reader.read(runner, tree, "", [tid, "org.example.petclinic.OwnerServiceTest#existingOwner"],
                      classes_tree=tree)
    cov = got[tid]
    assert cov is not None and got["org.example.petclinic.OwnerServiceTest#existingOwner"] is None
    k = "org/example/petclinic/OwnerService.java"
    lines = {n for (f, n) in cov.lines if f == k}
    src = (FIXTURE / "src/main/java/org/example/petclinic/OwnerService.java").read_text().splitlines()
    not_found = next(i for i, l in enumerate(src, 1) if "return 404;" in l)
    bad_request = next(i for i, l in enumerate(src, 1) if "return 400;" in l)
    assert not_found in lines and bad_request not in lines


# ------------------------------------------------------------------ build container (deselected by default)

@pytest.mark.docker
def test_maven_build_and_tests_in_the_build_container(tmp_path):
    """Maven compile and three GREEN runs of the fixture's test in the build
    container. Needs AGENTIC_BBTG_BUILD_IMAGE (a pinned Maven + JDK image) and
    AGENTIC_BBTG_MAVEN_REPO (a local Maven repository holding the fixture's
    dependencies and plugins; it is mounted read-only, the build has no network)."""
    image = os.environ.get("AGENTIC_BBTG_BUILD_IMAGE")
    m2 = os.environ.get("AGENTIC_BBTG_MAVEN_REPO")
    if not image or not m2:
        pytest.skip("set AGENTIC_BBTG_BUILD_IMAGE and AGENTIC_BBTG_MAVEN_REPO")
    work = tmp_path / "work"
    work.mkdir()
    run_id = f"gates-{os.getpid()}"
    plan = containers.ContainerPlan.for_build(run_id, work, image, m2, test_net=False)
    containers.run(plan)
    try:
        runner = gates.ContainerBuildRunner(plan)
        cmds = gates.BuildCommands(maven_args=("-B", "-o"))
        fqcn = "org.example.petclinic.OwnerServiceTest"
        trees = []
        for _ in range(1 + 3):
            tree = gates.new_tree_name("t")
            shutil.copytree(FIXTURE, work / tree)
            trees.append(tree)
        res = runner.run(cmds.compile(trees[0], ""), 900)
        assert res.returncode == 0, res.output
        for tree in trees[1:]:
            run = gates.green_run(runner, cmds, work, tree, "", fqcn, ["existingOwner", "unknownOwner"], 900)
            assert run["result"] == "pass", run
    finally:
        containers.teardown(run_id)


# ------------------------------------------------------------------ base (suite) coverage

class _SuiteRunner:
    """Build double for the base suite: compiles (making target/classes), runs the
    suite (writing per-test exec files) and answers the JaCoCo CLI with a report."""

    def __init__(self, root, *, execs=("A#a", "B#b"), sut_execs=(), compile_rc=0,
                 test_rc=0, test_timeout=False, report_rc=0, plant_link=False):
        self.root = Path(root)
        self.calls = []
        self.execs, self.sut_execs = execs, sut_execs
        self.compile_rc, self.test_rc, self.test_timeout = compile_rc, test_rc, test_timeout
        self.report_rc, self.plant_link = report_rc, plant_link

    def run(self, command, timeout):
        self.calls.append(list(command))
        if command[:2] == ["java", "-jar"]:
            if self.report_rc:
                return gates.BuildResult(returncode=self.report_rc, output="bad exec")
            (self.root / command[command.index("--xml") + 1]).write_bytes(JACOCO_XML)
            return gates.BuildResult(returncode=0)
        tree = command[command.index("-f") + 1].rsplit("/", 1)[0]
        if "test-compile" in command:
            (self.root / tree / "target" / "classes").mkdir(parents=True)
            return gates.BuildResult(returncode=self.compile_rc, output="COMPILATION ERROR")
        assert "test" in command
        if self.test_timeout:
            return gates.BuildResult(returncode=-1, output="", timed_out=True)
        d = self.root / tree / "target" / "pjacoco"
        d.mkdir(parents=True)
        for tid in self.execs:
            (d / f"{tid}.exec").write_bytes(b"\x01\xc0\xc0")
        if self.plant_link:
            os.symlink("/etc/passwd", d / "Planted#x.exec")
        for tid in self.sut_execs:
            (self.root / "sut-exec" / f"{tid}.exec").write_bytes(b"\x01\xc0\xc0")
        return gates.BuildResult(returncode=self.test_rc, output="BUILD FAILURE")


def _measure(runner, work, repo, base, **kw):
    return gates.measure_suite_coverage(runner, work, repo, base, cli_jar="/opt/jacoco/cli.jar",
                                        **kw)


def test_base_suite_coverage_runs_the_suite_in_a_clean_tree_with_compile_tree_classes(
        repo, base, tmp_path):
    work = tmp_path / "work"
    (work / "sut-exec").mkdir(parents=True)
    runner = _SuiteRunner(work, sut_execs=("C#c",))
    cov = _measure(runner, work, repo, base, exec_root="sut-exec")
    assert cov == gates.parse_jacoco_xml(JACOCO_XML)
    compile_cmd, test_cmd, report = runner.calls
    assert "test-compile" in compile_cmd
    ctree = compile_cmd[compile_cmd.index("-f") + 1].rsplit("/", 1)[0]
    stree = test_cmd[test_cmd.index("-f") + 1].rsplit("/", 1)[0]
    assert ctree != stree  # the suite runs in its own fresh export of the base
    assert test_cmd[-2:] == ["test", "-Dmaven.test.failure.ignore=true"]
    assert (work / stree / "pom.xml").is_file()  # an export of the base commit
    assert report[:4] == ["java", "-jar", "/opt/jacoco/cli.jar", "report"]
    execs = report[4:report.index("--classfiles")]
    assert sorted(execs) == sorted([f"{stree}/target/pjacoco/A#a.exec",
                                    f"{stree}/target/pjacoco/B#b.exec", "sut-exec/C#c.exec"])
    assert report[report.index("--classfiles") + 1] == f"{ctree}/target/classes"


def test_base_suite_coverage_skips_links_planted_by_tests(repo, base, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    runner = _SuiteRunner(work, plant_link=True)
    _measure(runner, work, repo, base)
    report = runner.calls[-1]
    assert not any("Planted" in a for a in report)


@pytest.mark.parametrize("kw, match", [
    ({"execs": ()}, "no coverage"),
    ({"compile_rc": 1}, "test-compile"),
    ({"test_timeout": True}, "timed out"),
    ({"execs": (), "test_rc": 1}, "suite build failed"),
    ({"report_rc": 2}, "report"),
])
def test_base_suite_coverage_failures_raise_and_never_give_an_empty_baseline(
        repo, base, tmp_path, kw, match):
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(gates.CoverageError, match=match):
        _measure(_SuiteRunner(work, **kw), work, repo, base)


def test_base_suite_coverage_failing_build_with_exec_files_is_refused(repo, base, tmp_path):
    """With failure.ignore a non-zero Maven exit means the build itself broke."""
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(gates.CoverageError, match="suite"):
        _measure(_SuiteRunner(work, test_rc=1), work, repo, base)


def test_existing_test_sources_lists_test_code_only(repo, base, tmp_path):
    assert gates.existing_test_sources(repo, base) == [
        "src/test/java/org/example/petclinic/OwnerServiceTest.java"]
    _git(repo, "rm", "-q", "-r", "src/test")
    (repo / "src/test/resources").mkdir(parents=True)
    (repo / "src/test/resources/data.sql").write_text("select 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "no tests")
    assert gates.existing_test_sources(repo, _git(repo, "rev-parse", "HEAD")) == []


def test_coverage_round_trips_through_json():
    cov = _cov([("a/B.java", 3), ("a/B.java", 4)], {("a/B.java", 4): 2})
    doc = gates.coverage_to_json(cov)
    assert json.loads(json.dumps(doc)) == doc
    assert gates.coverage_from_json(doc) == cov
    for bad in ({"lines": [["a", "x"]], "branches": []}, {"lines": "x"}, [], {"lines": [],
                                                                                "branches": [["a", 1, -1]]}):
        with pytest.raises(gates.CoverageError):
            gates.coverage_from_json(bad)
