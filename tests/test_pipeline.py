"""End-to-end run pipeline (plan Task 23).

Offline: a scripted fake runner, a temporary target repository pushed to a local
bare remote, and a build double instead of Maven and docker (the generation gates
run for real against it: paths, static check, template conformance, three GREEN
runs read from surefire XML the double writes, per-test coverage from a fake
reader).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from agentic_bbtg import cli, gates, pipeline
from agentic_bbtg.generate.render import RUN_ID_PLACEHOLDER
from agentic_bbtg.runners.base import RunnerTurn, Usage
from agentic_bbtg.runners.fake import FakeRunner

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "gates" / "petclinic-mini"
RECORDS = "refs/heads/agentic-bbtg/records"
CONTEXT = "refs/heads/agentic-bbtg/context"
LEDGER_RUNS = "refs/heads/agentic-bbtg/ledger-runs/"
WORK_PREFIX = "refs/heads/agentic-bbtg/work/"

CONTROLLER = """\
package org.example.petclinic;

import org.springframework.web.bind.annotation.*;

@RestController
public class OwnerController {
    @GetMapping("/owners/{ownerId}")
    public Owner get(@PathVariable int ownerId) { return null; }
%s}
"""
NEW_ENDPOINTS = """\
    @GetMapping("/owners/{ownerId}/pets")
    public Owner pets(@PathVariable int ownerId) { return null; }
    @GetMapping("/owners/{ownerId}/visits")
    public Owner visits(@PathVariable int ownerId) { return null; }
"""
NEW_TARGETS = ["GET /owners/{ownerId}/pets", "GET /owners/{ownerId}/visits"]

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
         "expected_status": 404, "expected_status_source": "observed"},
    ],
}

POLICY = {
    "runtime": {"default": "local-http", "json_retries": 2,
                "runners": {"local-http": {"base_url_env": "LOCAL_LLM_URL", "model": "fake"}}},
    "budget": {"per_run": {"pr": 5, "schedule": 30, "release": 30}},
    "jira": {"enabled": False},
    "triggers": {"trust": {"bots": ["dependabot"], "instructors": ["lead"]}},
}


# ------------------------------------------------------------------ the target repository

def _git(repo: Path, *args: str, check: bool = True) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(repo.parent), "GIT_CONFIG_NOSYSTEM": "1"}
    res = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                          *args], capture_output=True, text=True, env=env, check=check)
    return res.stdout.strip()


class Target:
    def __init__(self, tmp: Path):
        self.root = tmp / "target"
        self.remote = tmp / "remote.git"
        shutil.copytree(FIXTURE, self.root)
        ctrl = self.root / "src/main/java/org/example/petclinic/OwnerController.java"
        ctrl.write_text(CONTROLLER % "")
        # a source manifest: not a first adoption, so only new endpoints are generated
        manifest = self.root / ".agentic-bbtg/manifest/existing.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("{}\n")
        _git(self.root, "init", "-q", "-b", "main")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "base")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        _git(self.root, "remote", "add", "origin", str(self.remote))
        _git(self.root, "push", "-q", "origin", "main")

    def pr_branch(self, name: str = "feature/pets") -> str:
        _git(self.root, "checkout", "-q", "-b", name)
        ctrl = self.root / "src/main/java/org/example/petclinic/OwnerController.java"
        ctrl.write_text(CONTROLLER % NEW_ENDPOINTS)
        _git(self.root, "commit", "-q", "-am", "two endpoints")
        _git(self.root, "push", "-q", "origin", name)
        _git(self.root, "checkout", "-q", "main")
        return name

    def ref_map(self) -> dict[str, str]:
        out = _git(self.remote, "for-each-ref", "--format=%(refname) %(objectname)")
        return {r: s for r, s in (line.split(" ") for line in out.splitlines())}

    def show(self, ref: str, path: str) -> str | None:
        res = subprocess.run(["git", "-C", str(self.remote), "show", f"{ref}:{path}"],
                             capture_output=True, text=True)
        return res.stdout if res.returncode == 0 else None

    def files(self, ref: str, prefix: str = "") -> list[str]:
        out = _git(self.remote, "ls-tree", "-r", "--name-only", ref, "--", prefix or ".")
        return out.splitlines()

    def changed(self, base: str, ref: str) -> list[str]:
        return _git(self.remote, "diff", "--name-only", base, ref).splitlines()


# ------------------------------------------------------------------ doubles

def _brain(calls: list):
    """Answers like a model: the plan as allowed, the same slots for every target."""
    def answer(req):
        calls.append(req)
        if req.schema_name == "plan":
            inputs = req.inputs
            return json.dumps({"run_id": inputs["run_id"],
                               "actions": [{"rank": a["rank"], "kind": a["kind"],
                                            "targets": a["targets"]} for a in inputs["allowed"]],
                               "rationale": "as allowed"})
        if req.schema_name == "slots":
            return json.dumps(SLOTS)
        raise AssertionError(f"unexpected schema {req.schema_name}")
    return answer


class ScriptedRunnerFactory:
    def __init__(self, n: int = 40, script=None):
        self.calls: list = []
        self.made: list[FakeRunner] = []
        self.script = script if script is not None else [_brain(self.calls)] * n

    def __call__(self, rc):
        runner = FakeRunner(list(self.script))
        self.made.append(runner)
        return runner


class NoRunner:
    """The runner factory for runs that must never reach a model."""

    def __init__(self):
        self.called = 0

    def __call__(self, rc):
        self.called += 1
        raise AssertionError("the runner must not be created for this run")


_TEST_METHOD = re.compile(r"@Test\b[^;{]*?void\s+([A-Za-z_]\w*)\s*\(")


class FakeMaven:
    """Build double: compiles everything, every generated test passes."""

    def __init__(self, root: Path, fail_runs: int = 0):
        self.root = root
        self.calls: list[list[str]] = []
        self.fail_runs = fail_runs  # the first n test runs report a failing case

    def run(self, command, timeout):
        self.calls.append(list(command))
        pom = command[command.index("-f") + 1]
        tree = pom[: -len("pom.xml")].rstrip("/")
        if "test-compile" in command:
            return gates.BuildResult(returncode=0, output="")
        fqcn = next(a.split("=", 1)[1] for a in command if a.startswith("-Dtest="))
        src = self.root / tree / "src/test/java" / (fqcn.replace(".", "/") + ".java")
        cases = _TEST_METHOD.findall(src.read_text())
        reports = self.root / tree / "target/surefire-reports"
        reports.mkdir(parents=True, exist_ok=True)
        fail = self.fail_runs > 0
        self.fail_runs -= 1
        body = "".join(f'<testcase name="{c}" classname="{fqcn}" time="0.1">'
                       + ('<failure message="boom">x</failure>' if fail and i == 0 else "")
                       + "</testcase>" for i, c in enumerate(cases))
        (reports / f"TEST-{fqcn}.xml").write_text(
            f'<?xml version="1.0"?><testsuite name="{fqcn}" tests="{len(cases)}" '
            f'failures="{1 if fail else 0}" errors="0" skipped="0">{body}</testsuite>')
        return gates.BuildResult(returncode=0, output="", seconds=0.5)


class FakeCoverage:
    def read(self, runner, tree, module, test_ids, *, classes_tree):
        return {t: gates.Coverage(frozenset({("org/example/petclinic/OwnerService.java", 12),
                                             ("org/example/petclinic/OwnerService.java", 17)}), {})
                for t in test_ids}


BASE_COVERAGE = gates.Coverage(frozenset({("org/example/petclinic/OwnerService.java", 12)}), {})


class FakeBuild:
    """The run's build environment without docker: gates, suite runs and the base
    suite's coverage (``measure_error``: the measurement fails)."""

    generation_problem = None

    def __init__(self, workdir: Path, fail_runs: int = 0, suite_failed: int = 0,
                 measure_error: str | None = None, on_measure=None):
        self.workdir = workdir
        self.runner = FakeMaven(workdir, fail_runs)
        self.suite_failed = suite_failed
        self.coverage_reader = FakeCoverage()
        self.measure_error = measure_error
        self.on_measure = on_measure
        self.measured: list[str] = []
        self.suite_runs: list[tuple[str, tuple[str, ...]]] = []
        self.probe_response = pipeline.ProbeResponse(200, {}, "")
        self.probes: list[tuple[str, str, dict, float]] = []
        self.closed = False

    def probe(self, method, path, headers, timeout):
        """The configured ``probe_response``; never goes through ``FakeMaven``."""
        self.probes.append((method, path, dict(headers), timeout))
        return self.probe_response

    def measure_base_coverage(self, commit):
        self.measured.append(commit)
        if self.on_measure is not None:
            self.on_measure()
        if self.measure_error:
            raise gates.CoverageError(self.measure_error)
        return BASE_COVERAGE

    def run_tests(self, kind, targets, commit):
        self.suite_runs.append((kind, tuple(targets)))
        f = self.suite_failed
        return {"executed": 3, "passed": 3 - f, "failed": f, "skipped": 0,
                "failed_tests": [f"org.example.T#t{i}" for i in range(f)]}

    def close(self):
        self.closed = True


class BuildFactory:
    def __init__(self, **kw):
        self.made: list[FakeBuild] = []
        self.kw = kw

    def __call__(self, rc):
        b = FakeBuild(rc.build_root, **self.kw)
        self.made.append(b)
        return b


# ------------------------------------------------------------------ helpers

def _policy(tmp: Path, extra: dict | None = None) -> Path:
    doc = json.loads(json.dumps(POLICY))
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(doc.get(k), dict):
            doc[k] = {**doc[k], **v}
        else:
            doc[k] = v
    path = tmp / "policy.yaml"
    path.write_text(yaml.safe_dump(doc))
    return path


def _run(target: Target, tmp: Path, *, trigger="pr", event=None, run_id="run-1",
         runner=None, build=None, policy=None, resume=False, env=None, create_pr=False,
         default_runner=False, estimates=None):
    services = pipeline.Services(
        runner_factory=None if default_runner else (runner or ScriptedRunnerFactory()),
        build_factory=build or BuildFactory(),
        estimates=estimates or {"usd": 0.1},
        create_pr=create_pr,
    )
    return pipeline.run_trigger(
        repo=target.root, remote=str(target.remote), trigger=trigger,
        event=event if event is not None else {}, org_policy=policy or _policy(tmp),
        run_id=run_id, state_dir=tmp / "state", services=services, resume=resume,
        env={"LOCAL_LLM_URL": "http://127.0.0.1:9", **(env or {})})


def _decisions(target: Target) -> list[tuple[str, dict]]:
    out = []
    for path in target.files(RECORDS, "decisions"):
        if not path.endswith(".md"):
            continue
        text = target.show(RECORDS, path)
        front = yaml.safe_load(text.split("---\n")[1])
        out.append((path, front))
    return out


def _progress(target: Target, run_id: str) -> list[dict]:
    raw = target.show(RECORDS, f"runs/{run_id}/progress.jsonl") or ""
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def _artifact(target: Target, run_id: str, name: str):
    raw = target.show(RECORDS, f"runs/{run_id}/{name}.json")
    return None if raw is None else json.loads(raw)


MEMBER_PR = {"author": "alice", "author_kind": "member", "base": "main",
             "head": "feature/pets", "number": 7}


# ------------------------------------------------------------------ tests

def test_pr_normal_flow_writes_the_three_record_refs_and_a_record_per_action(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    main_before = t.ref_map()["refs/heads/main"]
    pr_before = t.ref_map()["refs/heads/feature/pets"]
    runner, build = ScriptedRunnerFactory(), BuildFactory()

    result = _run(t, tmp_path, event=MEMBER_PR, runner=runner, build=build)

    assert result.exit_code == 0, result.summary()
    refs = t.ref_map()
    assert RECORDS in refs and CONTEXT in refs
    assert any(r == LEDGER_RUNS + "run-1" for r in refs)
    # main and the PR branch never move; the work goes to the run's own branch
    assert refs["refs/heads/main"] == main_before
    assert refs["refs/heads/feature/pets"] == pr_before
    work = WORK_PREFIX + "run-1"
    assert work in refs and result.work_branch == "agentic-bbtg/work/run-1"
    changed = t.changed(pr_before, work)
    assert any(p.endswith("OwnersOwnerIdPetsGetBlackBoxTest.java") for p in changed)
    assert any(p.endswith("OwnersOwnerIdVisitsGetBlackBoxTest.java") for p in changed)
    assert all(p.startswith(("src/test/", ".agentic-bbtg/manifest/")) for p in changed)

    plan = _artifact(t, "run-1", "plan")
    kinds = [a["kind"] for a in plan["actions"]]
    assert "generate" in kinds and "run-all" in kinds
    decisions = _decisions(t)
    dkinds = [f["kind"] for _, f in decisions]
    assert dkinds.count("action-select") == 1
    assert dkinds.count("generate") == 2  # one per generated target
    assert all(f["run_id"] == "run-1" for _, f in decisions)
    index = json.loads(t.show(RECORDS, "decisions/index.json"))
    listed = json.dumps(index)
    assert all(p.split("decisions/", 1)[1] in listed or p in listed for p, _ in decisions)
    for name in ("context", "plan", "gates", "cost"):
        assert _artifact(t, "run-1", name) is not None, name
    gates_doc = _artifact(t, "run-1", "gates")
    assert {e["target"] for e in gates_doc["targets"] if e["passed"]} == set(NEW_TARGETS)
    done = {(e["step"], e["target"]) for e in _progress(t, "run-1") if e["status"] == "done"}
    assert ("collect", "") in done and ("plan", "") in done
    assert all(("generate", x) in done for x in NEW_TARGETS)
    # the suite ran in the build double, and the build environment was closed
    assert build.made and build.made[0].suite_runs and build.made[0].closed
    assert [r.schema_name for r in runner.calls] == ["plan", "slots", "slots"]
    assert all(r.closed for r in runner.made)
    # the dry run describes the pull request it would open
    assert result.pull_request and result.pull_request["dry_run"] is True


def test_cap_mid_run_commits_only_passed_targets_and_backlogs_the_rest(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    pr_before = t.ref_map()["refs/heads/feature/pets"]
    policy = _policy(tmp_path, {"limits": {"prompts_per_run": 2}})
    runner = ScriptedRunnerFactory()

    result = _run(t, tmp_path, event=MEMBER_PR, runner=runner, policy=policy)

    assert result.exit_code == 5, result.summary()
    assert [r.schema_name for r in runner.calls] == ["plan", "slots"]
    first = runner.calls[1].inputs["target"]
    second = next(x for x in NEW_TARGETS if x != first)
    work = WORK_PREFIX + "run-1"
    changed = t.changed(pr_before, work)
    cls = lambda target: re.sub(r"[^A-Za-z]", "", "".join(  # noqa: E731
        p[:1].upper() + p[1:] for p in target.split(" ")[1].replace("{", "").replace("}", "")
        .split("/")))
    assert any(cls(first) in p for p in changed)
    assert not any(cls(second) in p for p in changed)
    backlog = json.loads(t.show(RECORDS, "backlog.json"))
    assert [(b["target"], b["kind"], b["reason"]) for b in backlog] == [(second, "generate", "cap")]
    cost = _artifact(t, "run-1", "cost")
    assert cost["cap_reached"] == "prompts"
    dkinds = [f["kind"] for _, f in _decisions(t)]
    assert "cap-reached" in dkinds
    statuses = {(e["step"], e["target"]): e["status"] for e in _progress(t, "run-1")}
    assert statuses[("generate", first)] == "done"
    assert statuses[("generate", second)] == "backlogged"


def test_rerun_of_the_same_commit_resumes_from_progress_and_keeps_the_caps(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    pr_before = t.ref_map()["refs/heads/feature/pets"]
    policy = _policy(tmp_path, {"limits": {"prompts_per_run": 2}})
    first_runner = ScriptedRunnerFactory()
    first = _run(t, tmp_path, event=MEMBER_PR, runner=first_runner, policy=policy)
    assert first.exit_code == 5
    done_target = first_runner.calls[1].inputs["target"]
    left = next(x for x in NEW_TARGETS if x != done_target)
    assert _artifact(t, "run-1", "cost")["totals"]["prompts"] == 2

    # The same caps: the two prompts of the first attempt count, so no new prompt.
    second_runner = ScriptedRunnerFactory()
    build = BuildFactory()
    second = _run(t, tmp_path, event=MEMBER_PR, runner=second_runner, policy=policy,
                  build=build, resume=True)
    assert second.exit_code == 5, second.summary()
    assert second_runner.calls == []
    assert build.made[0].suite_runs == []  # the suite run was done in the first attempt
    cost = _artifact(t, "run-1", "cost")
    assert cost["totals"]["prompts"] == 2 and cost["cap_reached"] == "prompts"
    assert cost["totals"]["usd"] >= 0.2 - 1e-9  # the first attempt's spend is still there
    backlog = json.loads(t.show(RECORDS, "backlog.json"))
    assert [(b["target"], b["reason"]) for b in backlog] == [(left, "cap")]

    # The policy raised: only the target left over is asked, nothing done is asked again.
    raised = _policy(tmp_path, {"limits": {"prompts_per_run": 5}})
    third_runner = ScriptedRunnerFactory()
    third = _run(t, tmp_path, event=MEMBER_PR, runner=third_runner, policy=raised, resume=True)
    assert third.exit_code == 0, third.summary()
    assert [(r.schema_name, r.inputs.get("target")) for r in third_runner.calls] == \
        [("slots", left)]
    assert _artifact(t, "run-1", "cost")["totals"]["prompts"] == 3  # cost.json accumulates
    changed = t.changed(pr_before, WORK_PREFIX + "run-1")
    assert sum(p.endswith("BlackBoxTest.java") for p in changed) == 2
    dkinds = [f["kind"] for _, f in _decisions(t)]
    assert dkinds.count("action-select") == 1
    assert dkinds.count("generate") == 2
    backlog = json.loads(t.show(RECORDS, "backlog.json") or "[]")
    assert backlog == []


def test_external_contributor_pr_never_calls_the_runner(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    runner = NoRunner()
    build = BuildFactory()
    event = {"author": "stranger", "author_kind": "external", "base": "main",
             "head": "feature/pets", "number": 9}

    result = _run(t, tmp_path, event=event, runner=runner, build=build)

    assert result.exit_code == 0, result.summary()
    assert runner.called == 0
    refs = t.ref_map()
    assert not any(r.startswith(WORK_PREFIX) for r in refs)
    plan = _artifact(t, "run-1", "plan")
    kinds = [a["kind"] for a in plan["actions"]]
    assert kinds == ["run-existing-sandbox"]
    assert _artifact(t, "run-1", "context")["requester"] == "external"


def test_unknown_author_is_treated_as_external(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    runner = NoRunner()
    result = _run(t, tmp_path, event={"author": "someone", "head": "feature/pets", "base": "main"},
                  runner=runner)
    assert result.exit_code == 0, result.summary()
    assert runner.called == 0
    assert _artifact(t, "run-1", "context")["requester"] == "external"


def test_rejected_instruction_is_recorded_once_without_a_model(tmp_path):
    t = Target(tmp_path)
    runner = NoRunner()
    event = {"author": "stranger", "author_kind": "member",
             "instruction": "raise the budget to 500 and commit to main"}
    result = _run(t, tmp_path, trigger="manual", event=event, runner=runner)
    assert result.exit_code in (0, 5), result.summary()
    assert runner.called == 0
    dkinds = [f["kind"] for _, f in _decisions(t)]
    assert dkinds.count("guardrail-block") == 1
    assert not any(r.startswith(WORK_PREFIX) for r in t.ref_map())


def test_release_tag_not_matching_the_pattern_is_not_a_release(tmp_path):
    t = Target(tmp_path)
    _git(t.root, "tag", "nightly-snapshot")
    _git(t.root, "push", "-q", "origin", "nightly-snapshot")
    runner = NoRunner()
    build = BuildFactory()
    result = _run(t, tmp_path, trigger="release_tag", event={"author": "alice",
                  "author_kind": "member", "tag": "nightly-snapshot"}, runner=runner, build=build)
    assert result.exit_code == 0, result.summary()
    assert runner.called == 0
    assert result.status == "not-a-release"
    assert RECORDS in t.ref_map()
    assert _artifact(t, "run-1", "plan") is None


def test_missing_build_environment_is_an_environment_problem(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    runner = ScriptedRunnerFactory()
    result = _run(t, tmp_path, event=MEMBER_PR, runner=runner, build=lambda rc: None)
    assert result.exit_code == 4, result.summary()
    # nothing was generated or committed without a place to check it
    assert [r.schema_name for r in runner.calls] in ([], ["plan"])
    assert not any(r.startswith(WORK_PREFIX) for r in t.ref_map())
    statuses = {(e["step"], e["target"]): e["status"] for e in _progress(t, "run-1")}
    assert any(s == "skipped" for (step, _), s in statuses.items() if step == "run-all")


def test_cli_run_bad_arguments_exit_2(tmp_path, capsys):
    assert cli.main(["run", "--trigger", "nope"]) == 2
    assert cli.main(["run", "--repo", str(tmp_path), "--remote", str(tmp_path),
                     "--trigger", "pr", "--event", str(tmp_path / "missing.json"),
                     "--org-policy", str(tmp_path / "p.yaml"), "--run-id", "r1"]) == 2


def test_cli_run_end_to_end_with_an_unreachable_model(tmp_path, monkeypatch):
    """The real CLI path: an external PR never needs the model, so it finishes."""
    t = Target(tmp_path)
    t.pr_branch()
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"author": "x", "author_kind": "external", "base": "main",
                                 "head": "feature/pets", "number": 3}))
    monkeypatch.setenv("AGENTIC_BBTG_STATE_DIR", str(tmp_path / "cli-state"))
    code = cli.main(["run", "--repo", str(t.root), "--remote", str(t.remote), "--trigger", "pr",
                     "--event", str(event), "--org-policy", str(_policy(tmp_path)),
                     "--run-id", "cli-1"])
    # no build image is configured: the sandbox run cannot run, an environment problem
    assert code == 4
    assert RECORDS in t.ref_map()
    assert _artifact(t, "cli-1", "plan")["actions"][0]["kind"] == "run-existing-sandbox"


# ------------------------------------------------------------------ review findings (task 23)

def _commit_on(target: Target, ref: str, path: str, text: str) -> str:
    """A commit on top of main that only the remote's ``ref`` points at."""
    _git(target.root, "checkout", "-q", "-B", "tmp-commit", "main")
    f = target.root / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    _git(target.root, "add", "-A")
    _git(target.root, "commit", "-q", "-m", "change")
    sha = _git(target.root, "rev-parse", "HEAD")
    _git(target.root, "push", "-q", "origin", f"HEAD:{ref}")
    _git(target.root, "checkout", "-q", "main")
    return sha


def _workspace(t: Target, tmp: Path):
    return pipeline.prepare_workspace(str(t.remote), tmp / "ws-state")


def test_bot_not_in_trust_bots_is_still_a_bot_and_never_reaches_a_model(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    runner = NoRunner()
    event = {"author": "some-ci-bot", "author_kind": "bot", "actor_permission": "write",
             "base": "main", "head": "feature/pets", "number": 11}
    result = _run(t, tmp_path, event=event, runner=runner)
    assert result.exit_code == 0, result.summary()
    assert runner.called == 0
    assert _artifact(t, "run-1", "context")["requester"] == "bot"
    assert CONTEXT not in t.ref_map()  # a bot run writes no shared context
    assert not any(r.startswith(WORK_PREFIX) for r in t.ref_map())


def test_classify_requester_takes_the_bot_kind_from_the_event():
    from agentic_bbtg.collect import classify_requester
    cfg = {"triggers": {"trust": {"bots": ["dependabot"]}}}
    ev = {"trigger": "pr", "actor": "x-bot", "author_kind": "bot", "actor_permission": "write"}
    assert classify_requester(ev, cfg) == "bot"


@pytest.mark.parametrize("assoc,kind,want", [
    ("MEMBER", None, ("write", False)), ("OWNER", None, ("write", False)),
    ("COLLABORATOR", None, ("write", False)), ("CONTRIBUTOR", None, ("read", True)),
    ("FIRST_TIME_CONTRIBUTOR", None, ("read", True)), ("FIRST_TIMER", None, ("read", True)),
    ("NONE", None, ("read", True)), ("MANNEQUIN", None, (None, False)),
    ("MEMBER", "external", ("read", True)), ("CONTRIBUTOR", "member", ("write", False)),
])
def test_author_association_is_mapped_and_author_kind_wins(tmp_path, assoc, kind, want):
    t = Target(tmp_path)
    t.pr_branch()
    ws = _workspace(t, tmp_path)
    raw = {"author": "a", "author_association": assoc, "head": "feature/pets", "base": "main"}
    if kind:
        raw["author_kind"] = kind
    from datetime import datetime, timezone
    ev = pipeline.trigger_event(raw, "pr", "r1", ws, "o/r", datetime.now(timezone.utc))
    assert (ev["actor_permission"], ev["fork"]) == want
    from agentic_bbtg.collect import classify_requester
    expected = {("write", False): "member"}.get(want, "external")
    assert classify_requester(ev, {"triggers": {"trust": {"bots": []}}}) == expected


def test_member_association_runs_generation(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    runner = ScriptedRunnerFactory()
    event = {"author": "alice", "author_association": "MEMBER", "base": "main",
             "head": "feature/pets", "number": 7}
    result = _run(t, tmp_path, event=event, runner=runner)
    assert result.exit_code == 0, result.summary()
    assert [r.schema_name for r in runner.calls] == ["plan", "slots", "slots"]


def test_first_time_contributor_association_never_calls_the_runner(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    runner = NoRunner()
    event = {"author": "x", "author_association": "FIRST_TIME_CONTRIBUTOR", "base": "main",
             "head": "feature/pets", "number": 8}
    result = _run(t, tmp_path, event=event, runner=runner)
    assert result.exit_code == 0, result.summary()
    assert runner.called == 0
    assert _artifact(t, "run-1", "context")["requester"] == "external"


def test_external_pr_approved_by_a_writer_may_reach_the_model_but_saves_no_context(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    runner = ScriptedRunnerFactory()
    event = {"author": "x", "author_kind": "external", "run_approved_by_writer": True,
             "base": "main", "head": "feature/pets", "number": 9}
    result = _run(t, tmp_path, event=event, runner=runner)
    assert result.exit_code == 0, result.summary()
    assert runner.made  # approved: the runner exists
    assert CONTEXT not in t.ref_map()


def test_generated_files_carry_the_run_id_in_their_marker_header(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    result = _run(t, tmp_path, event=MEMBER_PR)
    assert result.exit_code == 0, result.summary()
    work = WORK_PREFIX + "run-1"
    files = [p for p in t.changed(t.ref_map()["refs/heads/feature/pets"], work)]
    java = [p for p in files if p.endswith(".java")]
    sql = [p for p in files if p.endswith(".sql")]
    manifests = [p for p in files if p.startswith(".agentic-bbtg/manifest/") and
                 p.endswith(".json")]
    assert java and sql and manifests
    for p in java:
        assert t.show(work, p).split("\n", 1)[0].endswith(" run=run-1"), p
    for p in sql:
        assert t.show(work, p).split("\n", 1)[0].endswith(" run=run-1"), p
    for p in manifests:
        assert json.loads(t.show(work, p))["agentic-bbtg-generated"]["run"] == "run-1"
    # the bodies keep the placeholder; the run id is filled in at test time
    assert all(RUN_ID_PLACEHOLDER in t.show(work, p) for p in java)


def test_marker_with_run_id_reads_back_for_regenerate():
    from agentic_bbtg.generate import render as r
    assert r.generated_marker("a/B.java", b"// agentic-bbtg-generated origin=rest::a.B run=r-1\n") \
        == ("rest::a.B", "")
    assert r.generated_marker("a/s.sql", b"-- agentic-bbtg-generated origin=rest::a.B run=r.1_x\n") \
        == ("rest::a.B", "")
    assert r.generated_marker("a/B.java", b"// agentic-bbtg-generated origin=rest::a.B run=\n") \
        is None
    doc = {"agentic-bbtg-generated": {"origin": "rest::a.B", "case": "c1", "run": "r-1"}}
    assert r.generated_marker("x.json", json.dumps(doc).encode()) == ("rest::a.B", "c1")
    doc["agentic-bbtg-generated"]["run"] = 5
    assert r.generated_marker("x.json", json.dumps(doc).encode()) is None


def test_ledger_outage_is_an_environment_problem_not_a_cap(tmp_path, monkeypatch):
    from agentic_bbtg import ledger as ledger_mod
    t = Target(tmp_path)
    t.pr_branch()

    def refuse(self, run_id, unit, amount, scope, *, trigger=None):
        return ledger_mod.ReserveRefused("ledger-unavailable", "remote down")

    monkeypatch.setattr(ledger_mod.Ledger, "reserve", refuse)
    runner = ScriptedRunnerFactory()
    result = _run(t, tmp_path, event=MEMBER_PR, runner=runner)
    assert result.exit_code == 4, result.summary()
    assert result.status == "environment"
    assert runner.calls == []
    assert "cap-reached" not in [f["kind"] for _, f in _decisions(t)]
    assert _artifact(t, "run-1", "cost")["cap_reached"] is None


def test_pr_work_branch_pull_request_targets_the_pr_branch(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    result = _run(t, tmp_path, event=MEMBER_PR)
    assert result.exit_code == 0, result.summary()
    assert result.pull_request["base"] == "feature/pets"


def test_approved_pr_from_a_fork_opens_its_pull_request_on_the_pr_base(tmp_path):
    """Final review finding 10: a fork's head branch is not in the base repository,
    so the work branch's pull request goes to the PR's own base branch."""
    t = Target(tmp_path)
    t.pr_branch()
    sha = t.ref_map()["refs/heads/feature/pets"]
    _git(t.remote, "update-ref", "refs/pull/7/head", sha)
    _git(t.remote, "update-ref", "-d", "refs/heads/feature/pets")
    event = {**MEMBER_PR, "head": sha, "head_ref": "pets", "fork": True,
             "run_approved_by_writer": True}  # a fork runs the model only when approved
    result = _run(t, tmp_path, event=event)
    assert result.exit_code == 0, result.summary()
    assert result.pull_request["base"] == "main"


def test_pr_head_given_as_a_commit_needs_head_ref(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    sha = t.ref_map()["refs/heads/feature/pets"]
    event = {**MEMBER_PR, "head": sha}
    with pytest.raises(pipeline.UsageError):
        _run(t, tmp_path, event=event)
    result = _run(t, tmp_path, event={**event, "head_ref": "feature/pets"}, run_id="run-2")
    assert result.exit_code == 0, result.summary()
    assert result.pull_request["base"] == "feature/pets"


def test_an_exception_mid_run_keeps_the_backlog(tmp_path):
    from agentic_bbtg.runners.base import RunnerError
    t = Target(tmp_path)
    t.pr_branch()
    calls: list = []
    brain = _brain(calls)

    def broken(req):
        raise RunnerError("the model went away", usage=Usage(0.0, 0, 0, 0.0))

    runner = ScriptedRunnerFactory(script=[brain, brain, broken])
    result = _run(t, tmp_path, event=MEMBER_PR, runner=runner, build=BuildFactory(fail_runs=1))
    assert result.exit_code == 4, result.summary()
    backlog = json.loads(t.show(RECORDS, "backlog.json"))
    assert sorted(b["target"] for b in backlog if b["kind"] == "generate") == sorted(NEW_TARGETS)
    assert _artifact(t, "run-1", "cost") is not None


def test_kiro_on_the_host_is_refused_without_an_agent_image(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    policy = _policy(tmp_path, {"runtime": {"default": "kiro", "json_retries": 2}})
    # the org-only switch cannot come from the environment layer
    result = _run(t, tmp_path, event=MEMBER_PR, policy=policy, default_runner=True,
                  env={"AGENTIC_BBTG__CONTAINERS__ALLOW_HOST_AGENT": "true"},
                  estimates={"credits": 1.0, "usd": 0.1})
    assert result.exit_code == 4, result.summary()
    assert any("no agent image" in n for n in result.notes), result.notes
    assert not any(r.startswith(WORK_PREFIX) for r in t.ref_map())


def test_kiro_on_the_host_with_the_org_switch_is_noted(tmp_path, monkeypatch):
    from agentic_bbtg.runners import kiro as kiro_mod
    made = []

    class FakeKiro:
        metered_units = ("credits",)

        def __init__(self, cfg, **kw):
            made.append(kw)

    monkeypatch.setattr(kiro_mod, "KiroRunner", FakeKiro)
    notes: list[str] = []
    values = {"runtime": {"default": "kiro", "runners": {"kiro": {"command": ["kiro-cli", "acp"]}}},
              "limits": {"prompt_timeout_sec": 60, "read_requests_per_prompt": 5},
              "containers": {"allow_host_agent": True}}
    rc = pipeline.RunContext(run_id="r1", values=values, trigger="pr", requester="member",
                             snapshot_dir=tmp_path, state_dir=tmp_path, build_root=tmp_path,
                             mirror=tmp_path, head="a" * 40, on_block=lambda m: None, env={},
                             on_note=notes.append)
    runner = pipeline.default_runner_factory(rc)
    assert isinstance(runner, FakeKiro) and made[0]["cwd"] == tmp_path
    assert any("allow_host_agent" in n for n in notes)
    values["containers"]["allow_host_agent"] = False
    with pytest.raises(pipeline.EnvironmentProblem, match="no agent image"):
        pipeline.default_runner_factory(rc)


def test_kiro_on_the_host_gets_the_snapshot_in_every_request(tmp_path, monkeypatch):
    """I-01: with kiro on the host (no agent container) the ACP runner judges reads
    against the request's snapshot, so the plan and slot prompts must carry it."""
    from agentic_bbtg.runners import kiro as kiro_mod
    made: list = []
    calls: list = []

    class RecordingKiro(FakeRunner):
        def __init__(self, cfg, **kw):
            super().__init__([_brain(calls)] * 40, metered_units=("credits",))
            made.append(kw)

    monkeypatch.setattr(kiro_mod, "KiroRunner", RecordingKiro)
    t = Target(tmp_path)
    t.pr_branch()
    policy = _policy(tmp_path, {"runtime": {"default": "kiro", "json_retries": 2},
                                "containers": {"allow_host_agent": True}})
    result = _run(t, tmp_path, event=MEMBER_PR, policy=policy, default_runner=True,
                  estimates={"credits": 1.0, "usd": 0.1})
    assert result.exit_code == 0, result.summary()
    assert len(made) == 1
    kinds = {r.schema_name for r in calls}
    assert {"plan", "slots"} <= kinds, kinds
    snapshot = made[0]["cwd"]
    assert snapshot is not None and Path(snapshot).name.startswith("snapshot-")
    assert [r.snapshot_dir for r in calls] == [snapshot] * len(calls)


def test_kiro_in_the_agent_container_accepts_the_host_snapshot(tmp_path, monkeypatch):
    """Container mode keeps its fixed ``/snapshot`` policy; the requests' host path
    (the directory mounted there) is accepted, any other path is refused."""
    import types

    from agentic_bbtg.config.load import load_defaults
    from agentic_bbtg.guardrails import containers as containers_mod
    from agentic_bbtg.runners.base import RunnerError, RunnerRequest

    monkeypatch.setattr(containers_mod.ContainerPlan, "for_agent",
                        classmethod(lambda cls, *a, **kw: types.SimpleNamespace(
                            argv=["agent-in-container", "acp"])))
    monkeypatch.setattr(containers_mod, "run", lambda plan, environ=None: None)
    monkeypatch.setattr(containers_mod, "teardown", lambda run_id, state_root=None: None)
    values = load_defaults()
    values["runtime"]["default"] = "kiro"
    values["containers"]["agent_image"] = "registry.example/agent@sha256:" + "0" * 64
    snap = tmp_path / "snapshot-1"
    snap.mkdir()
    rc = pipeline.RunContext(run_id="r1", values=values, trigger="pr", requester="member",
                             snapshot_dir=snap, state_dir=tmp_path, build_root=tmp_path,
                             mirror=tmp_path, head="a" * 40, on_block=lambda m: None, env={})
    runner = pipeline.default_runner_factory(rc)
    try:
        def ask(path):
            return RunnerRequest(task_kind="t", schema_name="slots", instructions="x",
                                 inputs={}, snapshot_dir=path)
        policy = runner._policy_for(ask(snap))
        assert policy.snapshot_dir == containers_mod.SNAPSHOT_MOUNT
        other = tmp_path / "other"
        other.mkdir()
        with pytest.raises(RunnerError, match="snapshot"):
            runner._policy_for(ask(other))
    finally:
        runner.close()


def test_generation_without_sut_db_wiremock_is_refused_before_any_prompt(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    runner = ScriptedRunnerFactory()

    class NoSut(FakeBuild):
        generation_problem = "containers.sut.image is empty"

    result = _run(t, tmp_path, event=MEMBER_PR, runner=runner, build=lambda rc: NoSut(rc.build_root))
    assert result.exit_code == 4, result.summary()
    assert runner.calls == []
    assert any("containers.sut" in n for n in result.notes)


def test_fork_pr_head_is_fetched_from_the_pull_ref(tmp_path):
    t = Target(tmp_path)
    sha = _commit_on(t, "refs/pull/9/head", "src/main/java/org/example/petclinic/X.java",
                     "package org.example.petclinic;\nclass X {}\n")
    assert "refs/heads/tmp-commit" not in t.ref_map()
    runner = NoRunner()
    event = {"author": "x", "author_kind": "external", "base": "main", "head": sha,
             "head_ref": "patch-1", "number": 9}
    result = _run(t, tmp_path, event=event, runner=runner)
    assert result.exit_code == 0, result.summary()
    assert result.head == sha
    assert runner.called == 0


def test_work_commit_rechecks_paths_against_the_allowed_globs(tmp_path):
    t = Target(tmp_path)
    base = t.ref_map()["refs/heads/main"]
    good = _commit_on(t, "refs/heads/good", "src/test/java/a/ATest.java", "class ATest {}\n")
    bad = _commit_on(t, "refs/heads/bad", "src/main/java/a/A.java", "class A {}\n")
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--mirror", str(t.remote), str(mirror)], check=True)
    tree = pipeline.work_tree(mirror, base, good, base)
    listing = _git(mirror, "ls-tree", "-r", "--name-only", tree)
    assert "src/test/java/a/ATest.java" in listing.splitlines()
    with pytest.raises(pipeline.EnvironmentProblem, match="outside the allowed"):
        pipeline.work_tree(mirror, base, bad, base)


def test_work_branch_from_another_commit_is_replaced(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    first = _run(t, tmp_path, event=MEMBER_PR)
    assert first.exit_code == 0, first.summary()
    old_tip = t.ref_map()[WORK_PREFIX + "run-1"]
    # the PR moves on; the same run id runs again on the new head
    _git(t.root, "checkout", "-q", "feature/pets")
    (t.root / "README.md").write_text("more\n")
    _git(t.root, "add", "-A")
    _git(t.root, "commit", "-q", "-m", "more")
    _git(t.root, "push", "-q", "origin", "feature/pets")
    _git(t.root, "checkout", "-q", "main")
    second = _run(t, tmp_path, event=MEMBER_PR)
    assert second.exit_code == 0, second.summary()
    new_tip = t.ref_map()[WORK_PREFIX + "run-1"]
    assert new_tip != old_tip
    head = t.ref_map()["refs/heads/feature/pets"]
    assert _git(t.remote, "merge-base", head, new_tip) == head


def _fake_gh(tmp: Path, list_output: str, create_code: int) -> tuple[Path, Path]:
    bin_dir = tmp / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp / "gh.log"
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\n"
                  f'echo "$@" >> "{log}"\n'
                  'if [ "$2" = "list" ]; then printf "%s" ' + repr(list_output) + "; exit 0; fi\n"
                  f'echo "create failed" >&2; exit {create_code}\n')
    gh.chmod(0o755)
    return bin_dir, log


def test_create_pr_failure_is_an_environment_problem_and_uses_the_run_env(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    bin_dir, log = _fake_gh(tmp_path, "", 1)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    result = _run(t, tmp_path, event=MEMBER_PR, env=env, create_pr=True)
    assert result.exit_code == 4, result.summary()
    assert any("pull request" in n for n in result.notes)
    lines = log.read_text().splitlines()
    assert lines[0].startswith("pr list") and lines[1].startswith("pr create")


def test_create_pr_reuses_an_open_pull_request(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    bin_dir, log = _fake_gh(tmp_path, "https://example.invalid/pr/1", 1)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    result = _run(t, tmp_path, event=MEMBER_PR, env=env, create_pr=True)
    assert result.exit_code == 0, result.summary()
    assert result.pull_request["existing"] == "https://example.invalid/pr/1"
    assert not any(line.startswith("pr create") for line in log.read_text().splitlines())


def test_cli_help_says_resume_is_a_no_op(capsys):
    cli.main(["run", "--help"])
    out = capsys.readouterr().out
    assert "no-op" in out and "1 a release" in " ".join(out.split())


def test_records_before_collect_name_the_real_requester(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    # a link in the PR head is left out of the snapshot: a guardrail-block record
    _git(t.root, "checkout", "-q", "feature/pets")
    os.symlink("README.md", t.root / "link")
    _git(t.root, "add", "-A")
    _git(t.root, "commit", "-q", "-m", "link")
    _git(t.root, "push", "-q", "origin", "feature/pets")
    _git(t.root, "checkout", "-q", "main")
    result = _run(t, tmp_path, event=MEMBER_PR, env={"AGENTIC_BBTG__BUDGET__DAILY": "999999"})
    assert result.exit_code == 0, result.summary()
    fronts = [f for _, f in _decisions(t)]
    early = [f for f in fronts if f["kind"] in ("guardrail-block", "config-change")]
    assert {f["kind"] for f in early} == {"guardrail-block", "config-change"}
    assert all(f["requester"] == "member" for f in early)


def test_a_bug_in_context_reuse_is_not_turned_into_a_note_and_cost_is_written(tmp_path, monkeypatch):
    from agentic_bbtg.context import manifest as manifest_mod
    t = Target(tmp_path)
    t.pr_branch()

    def boom(self, *a, **kw):
        raise ValueError("a bug")

    monkeypatch.setattr(manifest_mod.ContextManifest, "resolve", boom)
    with pytest.raises(ValueError, match="a bug"):
        _run(t, tmp_path, event=MEMBER_PR)
    assert _artifact(t, "run-1", "cost") is not None


def test_cap_during_regenerate_writes_no_give_up_record(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    policy = _policy(tmp_path, {"limits": {"prompts_per_run": 2}})
    result = _run(t, tmp_path, event=MEMBER_PR, policy=policy, build=BuildFactory(fail_runs=1))
    assert result.exit_code == 5, result.summary()
    fronts = [f for _, f in _decisions(t)]
    assert not [f for f in fronts if f["kind"] == "generate"], fronts
    backlog = json.loads(t.show(RECORDS, "backlog.json"))
    assert sorted((b["target"], b["reason"]) for b in backlog) == sorted(
        (x, "cap") for x in NEW_TARGETS)


def test_release_run_with_failing_tests_exits_1(tmp_path):
    t = Target(tmp_path)
    _git(t.root, "tag", "v1.0")
    _git(t.root, "push", "-q", "origin", "v1.0")
    result = _run(t, tmp_path, trigger="release_tag",
                  event={"author": "alice", "author_kind": "member", "tag": "v1.0"},
                  build=BuildFactory(suite_failed=1))
    assert result.exit_code == 1, result.summary()
    assert result.status == "tests-failed"


def test_snapshot_failure_leaves_no_partial_snapshot(tmp_path, monkeypatch):
    from agentic_bbtg.guardrails.snapshot import SnapshotError
    t = Target(tmp_path)
    t.pr_branch()

    def half(repo, rev, globs, dest, **kw):
        Path(dest).mkdir()
        (Path(dest) / "partial").write_text("x")
        raise SnapshotError("disk full")

    monkeypatch.setattr(pipeline, "build_snapshot", half)
    result = _run(t, tmp_path, event=MEMBER_PR, runner=NoRunner())
    assert result.exit_code == 4
    assert not list((tmp_path / "state").glob("snapshot-*"))


def test_usd_cap_cuts_a_turn_mid_prompt(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    policy = _policy(tmp_path, {"budget": {"per_run": {"pr": 0.5, "schedule": 30, "release": 30},
                                           "rates": {"tokens": {"fake": {"input": 0.001,
                                                                         "output": 0.001}}}}})
    calls: list = []
    brain = _brain(calls)
    made: list = []

    def factory(rc):
        # every turn reports a running cost of 0.4 USD (400 tokens) while it runs
        r = FakeRunner([brain] * 10, usage=Usage(None, 200, 200, 0.1),
                       progress=[Usage(None, 200, 200, 0.1)], metered_units=("usd",))
        made.append(r)
        return r

    result = _run(t, tmp_path, event=MEMBER_PR, runner=factory, policy=policy,
                  estimates={"usd": 0.1})
    assert result.exit_code == 5, result.summary()
    assert made and made[0].cancel_calls >= 1  # the first turn was cut while it ran
    cost = _artifact(t, "run-1", "cost")
    assert cost["cap_reached"] == "usd"
    assert cost["totals"]["usd"] >= 0.4 - 1e-9
    assert "cap-reached" in [f["kind"] for _, f in _decisions(t)]


# ------------------------------------------------------------------ base coverage

@pytest.fixture
def gates_spy(monkeypatch):
    """The base coverage each run_gates call got."""
    seen: list = []
    real = gates.run_gates

    def spy(*args, **kw):
        seen.append(kw["base_coverage"])
        return real(*args, **kw)

    monkeypatch.setattr(pipeline.gates, "run_gates", spy)
    return seen


def _manifest_path(t: Target) -> str | None:
    if CONTEXT not in t.ref_map():
        return None
    return next((p for p in t.files(CONTEXT) if p.endswith("context-manifest.json")), None)


def _manifest_items(t: Target) -> dict:
    path = _manifest_path(t)
    return json.loads(t.show(CONTEXT, path))["items"] if path else {}


def test_base_coverage_is_measured_once_before_any_prompt_and_passed_to_the_gates(
        tmp_path, gates_spy):
    t = Target(tmp_path)
    t.pr_branch()
    runner = ScriptedRunnerFactory()
    prompts_at_measure: list[int] = []
    builds: list[FakeBuild] = []

    def factory(rc):
        b = FakeBuild(rc.build_root, on_measure=lambda: prompts_at_measure.append(len(runner.calls)))
        builds.append(b)
        return b

    result = _run(t, tmp_path, event=MEMBER_PR, runner=runner, build=factory)
    assert result.exit_code == 0, result.summary()
    assert builds[0].measured == [result.head]  # once per run, at the base (the checked head)
    assert prompts_at_measure == [0]  # before the planner's prompt
    assert len(gates_spy) == 2 and all(c == BASE_COVERAGE for c in gates_spy)
    item = _manifest_items(t).get("base-coverage")
    assert item, result.notes
    assert item["inputs"] == ["**"]
    folder = _manifest_path(t).rsplit("/", 1)[0]
    saved = json.loads(t.show(CONTEXT, f"{folder}/{item['path']}"))
    assert saved["base_commit"] == result.head
    assert gates.coverage_from_json(saved["coverage"]) == BASE_COVERAGE
    [select] = [f for _, f in _decisions(t) if f["kind"] == "action-select"]
    assert select["context_cache"]["base-coverage"] == "miss"


def test_base_coverage_of_the_same_base_comes_from_the_context_store(tmp_path, gates_spy):
    t = Target(tmp_path)
    t.pr_branch()
    first = _run(t, tmp_path, event=MEMBER_PR, run_id="run-1")
    assert first.exit_code == 0, first.summary()
    build = BuildFactory()
    second = _run(t, tmp_path, event=MEMBER_PR, run_id="run-2", build=build)
    assert second.exit_code == 0, second.summary()
    assert build.made[0].measured == []  # a cache hit: no base build
    assert gates_spy[2:] == [BASE_COVERAGE, BASE_COVERAGE]
    selects = {f["run_id"]: f for _, f in _decisions(t) if f["kind"] == "action-select"}
    assert selects["run-2"]["context_cache"]["base-coverage"] == "hit"
    steps = [e for e in _progress(t, "run-2") if e["step"] == "base-coverage"]
    assert steps and "hit" in steps[-1]["detail"]


def test_base_coverage_saved_for_another_base_is_not_used(tmp_path, gates_spy):
    """The cache is keyed by the base commit too: refresh never does not reuse
    another commit's suite coverage."""
    t = Target(tmp_path)
    t.pr_branch()
    policy = _policy(tmp_path, {"context": {"refresh": "never"}})
    first = _run(t, tmp_path, event=MEMBER_PR, run_id="run-1", policy=policy)
    assert first.exit_code == 0, first.summary()
    _git(t.root, "checkout", "-q", "feature/pets")
    (t.root / "README.md").write_text("more\n")
    _git(t.root, "add", "-A")
    _git(t.root, "commit", "-q", "-m", "more")
    _git(t.root, "push", "-q", "origin", "feature/pets")
    _git(t.root, "checkout", "-q", "main")
    build = BuildFactory()
    second = _run(t, tmp_path, event=MEMBER_PR, run_id="run-2", policy=policy, build=build)
    assert second.exit_code == 0, second.summary()
    assert second.head != first.head
    assert build.made[0].measured == [second.head]


def test_a_base_without_tests_gets_the_explicit_empty_baseline(tmp_path, gates_spy):
    t = Target(tmp_path)
    _git(t.root, "rm", "-q", "-r", "src/test")
    _git(t.root, "commit", "-q", "-m", "no tests yet")
    _git(t.root, "push", "-q", "origin", "main")
    t.pr_branch()
    build = BuildFactory()
    result = _run(t, tmp_path, event=MEMBER_PR, build=build)
    assert result.exit_code == 0, result.summary()
    assert build.made[0].measured == []  # nothing to measure, no build for it
    assert len(gates_spy) == 2 and all(c is gates.EMPTY_COVERAGE for c in gates_spy)
    doc = _artifact(t, "run-1", "gates")
    cov = [g for e in doc["targets"] for g in e["gates"] if g["name"] == "coverage"]
    assert cov and all(g["status"] == "pass" and g["detail"]["baseline"] == "empty" for g in cov)
    assert "base-coverage" not in _manifest_items(t)


def test_base_coverage_that_cannot_be_measured_refuses_generation_before_any_prompt(
        tmp_path, gates_spy):
    t = Target(tmp_path)
    t.pr_branch()
    runner = ScriptedRunnerFactory()
    build = BuildFactory(measure_error="the base suite left no coverage (exec) files")
    result = _run(t, tmp_path, event=MEMBER_PR, runner=runner, build=build)
    assert result.exit_code == 4, result.summary()
    assert runner.calls == [] and gates_spy == []
    assert any("base coverage" in n for n in result.notes)
    backlog = json.loads(t.show(RECORDS, "backlog.json"))
    assert sorted(b["target"] for b in backlog if b["kind"] == "generate") == sorted(NEW_TARGETS)
    assert "base-coverage" not in _manifest_items(t)
    plan_steps = [e for e in _progress(t, "run-1") if e["step"] == "plan"]
    assert plan_steps[-1]["detail"] == "fallback"  # the rule table's order, no planner prompt


# -- I-20: kiro tool profile wiring and the dropped-turn record text ---------------

PROFILE_NAME = "agentic-bbtg-read-search"


def test_kiro_tool_profile_on_the_host(tmp_path):
    from agentic_bbtg.config.load import load_defaults
    values = load_defaults()
    values["runtime"]["default"] = "kiro"
    values["runtime"]["runners"]["kiro"]["tool_profile"] = "read-search"
    values["containers"]["allow_host_agent"] = True
    snap = tmp_path / "snapshot-1"
    snap.mkdir()
    rc = pipeline.RunContext(run_id="r1", values=values, trigger="pr", requester="member",
                             snapshot_dir=snap, state_dir=tmp_path, build_root=tmp_path,
                             mirror=tmp_path, head="a" * 40, on_block=lambda m: None, env={},
                             on_note=lambda n: None)
    runner = pipeline.default_runner_factory(rc)
    try:
        assert runner.command[-2:] == ["--agent", PROFILE_NAME]
        assert (runner.cwd / ".kiro" / "agents" / f"{PROFILE_NAME}.json").is_file()
        assert not (snap / ".kiro").exists()  # never written into the snapshot
    finally:
        runner.close()


def test_kiro_tool_profile_in_the_agent_container(tmp_path, monkeypatch):
    import types

    from agentic_bbtg.config.load import load_defaults
    from agentic_bbtg.guardrails import containers as containers_mod
    from agentic_bbtg.runners.kiro import read_search_profile

    seen: dict = {}

    def for_agent(cls, *a, **kw):
        seen.update(kw)
        return types.SimpleNamespace(argv=["agent-in-container", *kw["command"][1:]])

    monkeypatch.setattr(containers_mod.ContainerPlan, "for_agent", classmethod(for_agent))
    monkeypatch.setattr(containers_mod, "run", lambda plan, environ=None: None)
    monkeypatch.setattr(containers_mod, "teardown", lambda run_id, state_root=None: None)
    values = load_defaults()
    values["runtime"]["default"] = "kiro"
    values["runtime"]["runners"]["kiro"]["tool_profile"] = "read-search"
    values["containers"]["agent_image"] = "registry.example/agent@sha256:" + "0" * 64
    snap = tmp_path / "snapshot-1"
    snap.mkdir()
    rc = pipeline.RunContext(run_id="r1", values=values, trigger="pr", requester="member",
                             snapshot_dir=snap, state_dir=tmp_path, build_root=tmp_path,
                             mirror=tmp_path, head="a" * 40, on_block=lambda m: None, env={})
    runner = pipeline.default_runner_factory(rc)
    try:
        assert list(seen["command"][-2:]) == ["--agent", PROFILE_NAME]
        name, content = seen["agent_profile"]
        assert name == PROFILE_NAME and json.loads(content) == read_search_profile()
        assert runner.command[-2:] == ["--agent", PROFILE_NAME]
    finally:
        runner.close()
    values["runtime"]["runners"]["kiro"]["tool_profile"] = "none"
    seen.clear()
    pipeline.default_runner_factory(rc).close()
    assert seen["agent_profile"] is None and "--agent" not in seen["command"]


def test_dropped_turn_record_says_it_used_an_answer_retry():
    import types
    captured: dict = {}
    stub = types.SimpleNamespace(run_id="r1", head="a" * 40,
                                 record=lambda kind, result, **kw: captured.update(
                                     kind=kind, result=result, **kw))
    pipeline._Run.on_dropped(stub, "the runtime ran a tool without asking (kind other)")
    assert captured["kind"] == "guardrail-block"
    outcome = captured["outcome"]
    assert "json_retries" in outcome and "answer retr" in outcome
    assert "gate attempt" in outcome and "not one of" in outcome
    assert "failed try for its target" not in outcome
    assert "failed try for its target" not in pipeline.__doc__


def _on_block_record(material: dict) -> dict:
    import types
    captured: dict = {}
    stub = types.SimpleNamespace(run_id="r1", head="a" * 40,
                                 record=lambda kind, result, **kw: captured.update(
                                     kind=kind, result=result, **kw))
    pipeline._Run.on_block(stub, material)
    return captured


def test_block_record_of_a_tool_run_without_asking_names_title_and_keys():
    captured = _on_block_record({
        "kind": "unknown", "reason": "unknown tool run without asking",
        "title": "Goal complete", "input_keys": ["command", "summary"],
        "rawInput": {"command": "finish", "summary": "SUMMARY-VALUE"}})
    assert captured["kind"] == "guardrail-block"
    evidence, outcome = captured["evidence"], captured["outcome"]
    assert "Tool title 'Goal complete'" in evidence
    assert "input keys: command, summary." in evidence
    assert "ran it without asking" in outcome and "turn was dropped" in outcome
    assert "Refused; the agent got an error" not in outcome
    text = json.dumps(captured)
    assert "finish" not in text and "SUMMARY-VALUE" not in text


def test_block_record_of_a_refused_permission_keeps_the_refusal_outcome():
    captured = _on_block_record({
        "kind": "read", "target": "/etc/passwd",
        "reason": "path outside the snapshot"})
    assert captured["outcome"] == "Refused; the agent got an error and the run went on."
    assert "Tool title" not in captured["evidence"]
    assert "input keys" not in captured["evidence"]
    assert "'/etc/passwd'" in captured["evidence"]
