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

    def __init__(self, root: Path):
        self.root = root
        self.calls: list[list[str]] = []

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
        body = "".join(f'<testcase name="{c}" classname="{fqcn}" time="0.1"/>' for c in cases)
        (reports / f"TEST-{fqcn}.xml").write_text(
            f'<?xml version="1.0"?><testsuite name="{fqcn}" tests="{len(cases)}" failures="0" '
            f'errors="0" skipped="0">{body}</testsuite>')
        return gates.BuildResult(returncode=0, output="", seconds=0.5)


class FakeCoverage:
    def read(self, runner, tree, module, test_ids):
        return {t: gates.Coverage(frozenset({("org/example/petclinic/OwnerService.java", 12),
                                             ("org/example/petclinic/OwnerService.java", 17)}), {})
                for t in test_ids}


class FakeBuild:
    """The run's build environment without docker: gates and suite runs."""

    def __init__(self, workdir: Path):
        self.workdir = workdir
        self.runner = FakeMaven(workdir)
        self.coverage_reader = FakeCoverage()
        self.base_coverage = gates.Coverage(
            frozenset({("org/example/petclinic/OwnerService.java", 12)}), {})
        self.suite_runs: list[tuple[str, tuple[str, ...]]] = []
        self.closed = False

    def run_tests(self, kind, targets, commit):
        self.suite_runs.append((kind, tuple(targets)))
        return {"executed": 3, "passed": 3, "failed": 0, "skipped": 0, "failed_tests": []}

    def close(self):
        self.closed = True


class BuildFactory:
    def __init__(self):
        self.made: list[FakeBuild] = []

    def __call__(self, rc):
        b = FakeBuild(rc.build_root)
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
         runner=None, build=None, policy=None, resume=False):
    services = pipeline.Services(
        runner_factory=runner or ScriptedRunnerFactory(),
        build_factory=build or BuildFactory(),
        estimates={"usd": 0.1},
    )
    return pipeline.run_trigger(
        repo=target.root, remote=str(target.remote), trigger=trigger,
        event=event if event is not None else {}, org_policy=policy or _policy(tmp),
        run_id=run_id, state_dir=tmp / "state", services=services, resume=resume,
        env={"LOCAL_LLM_URL": "http://127.0.0.1:9"})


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


def test_rerun_of_the_same_commit_resumes_from_progress(tmp_path):
    t = Target(tmp_path)
    t.pr_branch()
    pr_before = t.ref_map()["refs/heads/feature/pets"]
    policy = _policy(tmp_path, {"limits": {"prompts_per_run": 2}})
    first_runner = ScriptedRunnerFactory()
    first = _run(t, tmp_path, event=MEMBER_PR, runner=first_runner, policy=policy)
    assert first.exit_code == 5
    done_target = first_runner.calls[1].inputs["target"]
    left = next(x for x in NEW_TARGETS if x != done_target)

    second_runner = ScriptedRunnerFactory()
    build = BuildFactory()
    second = _run(t, tmp_path, event=MEMBER_PR, runner=second_runner, policy=policy,
                  build=build, resume=True)

    assert second.exit_code == 0, second.summary()
    # nothing done is asked again: no plan prompt, only the target left over
    assert [(r.schema_name, r.inputs.get("target")) for r in second_runner.calls] == \
        [("slots", left)]
    assert build.made[0].suite_runs == []  # the suite run was done in the first attempt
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
