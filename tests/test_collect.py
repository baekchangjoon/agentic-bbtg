"""Deterministic context collector (Task 15).

Spec '동작 흐름' 2 (맥락 수집), table rows 71-84 and the scenario README
(tests/fixtures/scenarios/README.md): ``collect()`` returns the context.json dict
that ``rules.allowed_actions`` reads. Everything runs on a temporary git
repository; no build script, git hook, diff driver or fsmonitor ever runs.
"""

from __future__ import annotations

import copy
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_bbtg import schemas
from agentic_bbtg.collect import (PAID_ESTIMATES, CollectError, CollectInputs,
                                  classify_requester, collect, scan_inventory)
from agentic_bbtg.config.load import load_defaults
from agentic_bbtg.rules import allowed_actions, baseline_too_old

STARTED = "2026-12-18T01:00:00+09:00"
T_START = datetime.fromisoformat(STARTED)
ESTIMATE = {"triage": 0.3, "generate": 0.5, "augment": 0.3, "restore": 0.3, "plan": 0.1}
BUDGET = {"unit": "usd", "remaining": 5.0, "estimate": ESTIMATE}

OWNER_BASE = """\
package org.example.owner;

import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/owners")
public class OwnerController {

    @GetMapping
    public String list() {
        return "all"; // http://example.com/x
    }

    @GetMapping("/{id}")
    public String show(@PathVariable String id) {
        return id;
    }

    @PostMapping(value = "/{id}/pets", produces = "application/json")
    public String addPet(@PathVariable String id) {
        return id;
    }
}
"""
# Line 16 changed (covered by testShowOwner).
OWNER_LINE16 = OWNER_BASE.replace("        return id;\n    }\n\n    @PostMapping",
                                  "        return id.trim();\n    }\n\n    @PostMapping")
# Line 16 changed and a PUT endpoint inserted before the closing brace (new code).
OWNER_HEAD = OWNER_LINE16.replace("        return id;\n    }\n}\n", """\
        return id;
    }

    @PutMapping("/{id}")
    public String update(@PathVariable String id) {
        return id;
    }
}
""")

REPO_BASE = """\
package org.example.owner;

public class OwnerRepository {
    public String find(String id) {
        return id;
    }
    public int count() {
        return 0;
    }
}
"""

VET = """\
package org.example.vet;
import org.springframework.stereotype.Controller;
import org.springframework.web.bind.annotation.GetMapping;
@Controller
class VetController {
    /* @GetMapping("/fake") is in a comment */
    @GetMapping({"/vets", "/vets.html"})
    String vets() { return "@DeleteMapping(\\"/not\\")"; }
}
"""

LISTENER = """\
package org.example.msg;
import org.springframework.kafka.annotation.KafkaListener;
class Listener {
    @KafkaListener(topics = {"orders", "payments"}, groupId = "g")
    void on(String m) {}
    // @RabbitListener(queues = "commented")
    @RabbitListener(queues = "audit")
    void audit(String m) {}
}
"""

JOB = """\
package org.example.batch;
class Jobs {
    Job settle(JobRepository repo) {
        return new JobBuilder("settle", repo).start(step).build();
    }
}
"""

INDEX_TESTS = {
    "OwnerControllerTests#testList": {
        "src/main/java/org/example/owner/OwnerController.java": [10, 11]},
    "OwnerControllerTests#testShowOwner": {
        "src/main/java/org/example/owner/OwnerController.java": [15, 16]},
    "OwnerRepositoryTests#testFind": {
        "src/main/java/org/example/owner/OwnerRepository.java": [4, 5]},
    "VetControllerTests#testVets": {
        "src/main/java/org/example/vet/VetController.java": [8]},
}

INVENTORY_BASE = ["GET /owners", "GET /owners/{id}", "GET /vets", "GET /vets.html",
                  "JOB settle", "KAFKA orders", "KAFKA payments",
                  "POST /owners/{id}/pets", "RABBIT audit"]


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@localhost",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@localhost",
           "GIT_AUTHOR_DATE": "2026-12-01T00:00:00+00:00",
           "GIT_COMMITTER_DATE": "2026-12-01T00:00:00+00:00"}
    # The test's own git calls skip the traps the fixture plants for collect().
    safe = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    return subprocess.run(["git", *safe, "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def _write(repo: Path, files: dict[str, str | None]) -> None:
    for rel, text in files.items():
        path = repo / rel
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _commit(repo: Path, files: dict[str, str | None], msg: str = "c") -> str:
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def sentinel(tmp_path: Path) -> Path:
    return tmp_path / "BUILD-RAN"


@pytest.fixture
def repo(tmp_path: Path, sentinel: Path) -> Path:
    """Base commit of a small Spring app, plus traps that touch ``sentinel`` if run."""
    root = tmp_path / "shop"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    trap = f"#!/bin/sh\ntouch '{sentinel}'\n"
    _write(root, {
        "pom.xml": "<project><artifactId>shop</artifactId></project>\n",
        "mvnw": trap,
        "gradlew": trap,
        "build.sh": trap,
        ".gitattributes": "*.java diff=evil\n",
        "src/main/java/org/example/owner/OwnerController.java": OWNER_BASE,
        "src/main/java/org/example/owner/OwnerRepository.java": REPO_BASE,
        "src/main/java/org/example/vet/VetController.java": VET,
        "src/main/java/org/example/msg/Listener.java": LISTENER,
        "src/main/java/org/example/batch/Jobs.java": JOB,
        "src/main/resources/application.yml": "server:\n  port: 8080\n",
        "src/test/java/org/example/owner/OwnerControllerTests.java": "class OwnerControllerTests {}\n",
        "src/test/java/org/example/OwnersIdGetBlackBoxTest.java": "class OwnersIdGetBlackBoxTest {}\n",
        "src/test/java/org/example/VetsGetBlackBoxTest.java": "class VetsGetBlackBoxTest {}\n",
        "src/test/java/org/example/NoSuchPathGetBlackBoxTest.java": "class X {}\n",
    })
    for script in ("mvnw", "gradlew", "build.sh"):
        (root / script).chmod(0o755)
    _commit(root, {}, "base")
    hook = root / ".git" / "hooks"
    for name in ("post-checkout", "pre-commit", "post-commit", "reference-transaction"):
        (hook / name).write_text(trap)
        (hook / name).chmod(0o755)
    trap_cmd = root.parent / "trap.sh"
    trap_cmd.write_text(trap)
    trap_cmd.chmod(0o755)
    # Local config a hostile checkout could carry: none of it may run.
    _git(root, "config", "diff.evil.textconv", str(trap_cmd))
    _git(root, "config", "diff.external", str(trap_cmd))
    _git(root, "config", "core.fsmonitor", str(trap_cmd))
    return root


def _base(repo: Path) -> str:
    return _git(repo, "rev-list", "--max-parents=0", "HEAD")


def _branch(repo: Path, files: dict[str, str | None]) -> tuple[str, str]:
    """(base, head) of a PR branch changing ``files``."""
    base = _base(repo)
    _git(repo, "checkout", "-q", "-b", f"pr-{len(_git(repo, 'branch').split())}", base)
    head = _commit(repo, files, "pr")
    return base, head


def _event(base: str | None, head: str, **kw) -> dict:
    event = {
        "run_id": "run-1", "repo": "example/shop", "trigger": "pr", "started_at": STARTED,
        "base": base, "head": head, "actor": "member-a", "actor_permission": "write",
        "fork": False, "run_approved_by_writer": False, "tag": None, "instruction": None,
    }
    event.update(kw)
    return event


def _index(built_at: str | None = "2026-12-16T01:00:00+09:00", tests=None) -> dict:
    return {"commit": "0" * 40, "built_at": built_at,
            "tests": copy.deepcopy(INDEX_TESTS if tests is None else tests)}


def _inputs(**kw) -> CollectInputs:
    kw.setdefault("budget", copy.deepcopy(BUDGET))
    kw.setdefault("tia_baseline", _index())
    return CollectInputs(**kw)


def _cfg(**overrides) -> dict:
    cfg = copy.deepcopy(load_defaults())
    for key, value in overrides.items():
        node = cfg
        *path, last = key.split("__")
        for part in path:
            node = node[part]
        node[last] = value
    return cfg


# ------------------------------------------------------------------ diff and TIA

def test_pr_diff_selection_and_package_fallback(repo, sentinel):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_HEAD})
    ctx = collect(_event(base, head), repo, _cfg(), _inputs())
    schemas.validate("context", ctx)
    assert ctx["commit_sha"] == head
    assert ctx["changed_files"] == ["src/main/java/org/example/owner/OwnerController.java"]
    tia = ctx["tia"]
    assert tia["selected"] == ["OwnerControllerTests#testShowOwner"]
    # The inserted PUT method is new code no test covers: every test covering the
    # package is added (VetControllerTests is in another package).
    assert tia["fallback_added"] == ["OwnerControllerTests#testList", "OwnerRepositoryTests#testFind"]
    assert tia["run_all_reasons"] == []
    assert tia["baseline_built_at"] == "2026-12-16T01:00:00+09:00"
    assert tia["modules"] == ["shop"]
    assert tia["run_all"] is False
    assert not sentinel.exists()

    plan = allowed_actions(ctx, _cfg())
    assert [(r.kind, r.targets) for r in plan.ranks][0] == (
        "run-selected", ("OwnerControllerTests#testShowOwner", "OwnerControllerTests#testList",
                         "OwnerRepositoryTests#testFind"))


def test_covered_change_needs_no_fallback(repo):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_LINE16})
    tia = collect(_event(base, head), repo, _cfg(), _inputs())["tia"]
    assert tia["selected"] == ["OwnerControllerTests#testShowOwner"]
    assert tia["fallback_added"] == []


def test_uncovered_modified_line_triggers_package_fallback(repo):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerRepository.java":
                                REPO_BASE.replace("return 0;", "return 1;")})
    tia = collect(_event(base, head), repo, _cfg(), _inputs())["tia"]
    assert tia["selected"] == []
    assert tia["fallback_added"] == ["OwnerControllerTests#testList",
                                     "OwnerControllerTests#testShowOwner",
                                     "OwnerRepositoryTests#testFind"]


@pytest.mark.parametrize("mode, expected", [
    ("off", []),
    ("package", ["OwnerControllerTests#testList", "OwnerRepositoryTests#testFind"]),
    ("module", ["OwnerControllerTests#testList", "OwnerRepositoryTests#testFind",
                "VetControllerTests#testVets"]),
])
def test_fallback_scope_follows_config(repo, mode, expected):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_HEAD})
    cfg = _cfg(tia__uncovered_change_fallback=mode)
    assert collect(_event(base, head), repo, cfg, _inputs())["tia"]["fallback_added"] == expected


def test_changed_test_file_selects_its_tests(repo):
    base, head = _branch(repo, {"src/test/java/org/example/owner/OwnerControllerTests.java":
                                "class OwnerControllerTests { }\n"})
    tia = collect(_event(base, head), repo, _cfg(), _inputs())["tia"]
    assert tia["selected"] == ["OwnerControllerTests#testList", "OwnerControllerTests#testShowOwner"]
    assert tia["fallback_added"] == []


@pytest.mark.parametrize("files, reason", [
    ({"pom.xml": "<project><artifactId>shop</artifactId><x/></project>\n"}, "dependency"),
    ({"src/main/resources/application.yml": "server:\n  port: 9090\n"}, "config"),
    ({"src/main/resources/db/schema.sql": "create table t(i int);\n"}, "sql"),
    ({"src/main/resources/kafka-topics.yml": "topics: [a]\n"}, "messaging"),
    ({"src/main/resources/batch-jobs.properties": "x=1\n"}, "batch"),
    ({"src/main/java/org/example/owner/NewThing.java": "package org.example.owner;\nclass NewThing {}\n"},
     "new-class"),
])
def test_run_all_reasons(repo, files, reason):
    base, head = _branch(repo, files)
    ctx = collect(_event(base, head), repo, _cfg(), _inputs())
    assert ctx["tia"]["run_all_reasons"] == [reason]
    assert ctx["tia"]["run_all"] is True
    assert allowed_actions(ctx, _cfg()).ranks[0].kind == "run-all"
    assert allowed_actions(ctx, _cfg()).ranks[0].targets == ("module:shop",)


def test_modules_of_changed_files(repo):
    _commit(repo, {"batch/pom.xml": "<project/>\n",
                   "batch/src/main/java/b/Job.java": "package b;\nclass Job {\n  int x = 1;\n}\n"})
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "pr-mod")
    head = _commit(repo, {"batch/src/main/java/b/Job.java": "package b;\nclass Job {\n  int x = 2;\n}\n",
                          "README.md": "docs\n"})
    tia = collect(_event(base, head), repo, _cfg(), _inputs())["tia"]
    assert tia["modules"] == ["batch"]


# ---------------------------------------------------------------- baseline age

def _at(delta: timedelta) -> str:
    return (T_START - delta).isoformat()


@pytest.mark.parametrize("age, run_all, kind", [
    (timedelta(days=7), False, "run-selected"),             # exactly 7 days is not too old
    (timedelta(days=7, seconds=1), True, "run-all"),
    (timedelta(days=8), True, "run-all"),
    (timedelta(days=1), False, "run-selected"),
])
def test_baseline_age_matches_rules(repo, age, run_all, kind):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_LINE16})
    ctx = collect(_event(base, head), repo, _cfg(), _inputs(tia_baseline=_index(_at(age))))
    assert ctx["tia"]["run_all"] is run_all
    assert ctx["tia"]["run_all_reasons"] == []  # age is not a reason: rules.py compares the times
    assert baseline_too_old(ctx["started_at"], ctx["tia"]["baseline_built_at"], _cfg()) is run_all
    ranks = allowed_actions(ctx, _cfg()).ranks
    assert ranks[0].kind == kind
    if run_all:
        assert ranks[0].targets == ("module:shop",)


def test_baseline_age_across_time_zones(repo):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_LINE16})
    built = (T_START - timedelta(days=7)).astimezone(timezone.utc).isoformat()  # same instant, UTC
    ctx = collect(_event(base, head), repo, _cfg(), _inputs(tia_baseline=_index(built)))
    assert ctx["tia"]["run_all"] is False


def test_no_baseline_means_run_all(repo):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_LINE16})
    ctx = collect(_event(base, head), repo, _cfg(), _inputs(tia_baseline=None))
    tia = ctx["tia"]
    assert tia["baseline_built_at"] is None
    assert tia["run_all"] is True
    assert tia["selected"] == [] and tia["fallback_added"] == []
    assert allowed_actions(ctx, _cfg()).ranks[0].kind == "run-all"


def test_baseline_with_naive_time_is_refused(repo):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_LINE16})
    with pytest.raises(CollectError, match="time zone"):
        collect(_event(base, head), repo, _cfg(), _inputs(tia_baseline=_index("2026-12-16T01:00:00")))


def test_naive_started_at_is_refused(repo):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_LINE16})
    with pytest.raises(CollectError, match="time zone"):
        collect(_event(base, head, started_at="2026-12-18T01:00:00"), repo, _cfg(), _inputs())


def test_pr_needs_a_base(repo):
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(CollectError, match="base"):
        collect(_event(None, head), repo, _cfg(), _inputs())


# ------------------------------------------------------------------- inventory

def test_inventory_scan_reads_annotations_not_comments_or_strings(repo):
    assert scan_inventory(repo, _base(repo)) == INVENTORY_BASE


def test_pr_inventory_diff_against_base(repo):
    base, head = _branch(repo, {
        "src/main/java/org/example/owner/OwnerController.java": OWNER_HEAD,
        "src/main/java/org/example/batch/Jobs.java": None,
        ".agentic-bbtg/manifest/OwnersIdGetBlackBoxTest.json": "{}\n",  # not a first adoption
    })
    ctx = collect(_event(base, head), repo, _cfg(), _inputs())
    assert ctx["inventory_diff"] == {"added": ["PUT /owners/{id}"], "removed": ["JOB settle"]}
    assert "PUT /owners/{id}" in ctx["inventory"]
    plan = allowed_actions(ctx, _cfg())
    assert ("generate", ("PUT /owners/{id}",)) in [(r.kind, r.targets) for r in plan.ranks]


def test_schedule_inventory_diff_against_last_run(repo):
    head = _git(repo, "rev-parse", "HEAD")
    last = {"inventory": [t for t in INVENTORY_BASE if t != "GET /vets"] + ["DELETE /gone"],
            "gaps": []}
    ctx = collect(_event(None, head, trigger="schedule", actor="schedule"), repo, _cfg(),
                  _inputs(tia_baseline=None, last_run=last))
    assert ctx["inventory_diff"] == {"added": ["GET /vets"], "removed": ["DELETE /gone"]}
    assert ctx["changed_files"] == []
    assert ctx["tia"] == {}


def test_schedule_without_last_run_has_no_diff(repo):
    head = _git(repo, "rev-parse", "HEAD")
    ctx = collect(_event(None, head, trigger="schedule"), repo, _cfg(), _inputs(tia_baseline=None))
    assert ctx["inventory_diff"] is None
    assert ctx["inventory"] == INVENTORY_BASE


def test_name_rule_tests_and_manifest(repo):
    head = _git(repo, "rev-parse", "HEAD")
    ctx = collect(_event(None, head, trigger="schedule"), repo, _cfg(), _inputs(tia_baseline=None))
    assert ctx["manifest_present"] is False
    assert ctx["existing_name_rule_tests"] == [
        {"test": "OwnersIdGetBlackBoxTest", "target": "GET /owners/{id}"},
        {"test": "VetsGetBlackBoxTest", "target": "GET /vets"},
    ]
    kinds = [r.kind for r in allowed_actions(ctx, _cfg()).ranks]
    assert "manifest-backfill" in kinds
    head = _commit(repo, {".agentic-bbtg/manifest/OwnersIdGetBlackBoxTest.json": "{}\n"})
    ctx = collect(_event(None, head, trigger="schedule"), repo, _cfg(), _inputs(tia_baseline=None))
    assert ctx["manifest_present"] is True


# ------------------------------------------------------------------- requester

@pytest.mark.parametrize("event, requester", [
    ({"actor": "member-a", "actor_permission": "write"}, "member"),
    ({"actor": "member-a", "actor_permission": "admin"}, "member"),
    ({"actor": "member-a", "actor_permission": "maintain"}, "member"),
    ({"actor": "member-a", "actor_permission": "read"}, "external"),
    ({"actor": "member-a", "actor_permission": "triage"}, "external"),
    ({"actor": "member-a"}, "external"),                                  # unknown: fail closed
    ({"actor": "member-a", "actor_permission": "write", "fork": True}, "external"),
    ({"actor": "dependabot[bot]", "actor_permission": "write"}, "bot"),
    ({"actor": "renovate", "actor_permission": "none"}, "bot"),
    ({"actor": "dependabot[bot]", "actor_permission": "write", "fork": True}, "external"),
    ({"trigger": "schedule", "actor": None}, "member"),
    ({"trigger": "manual", "actor": "instructor-a", "actor_permission": "write",
      "instruction": {"author": "instructor-a", "text": "x", "request": None,
                      "exceeds_limits": False}}, "instructor"),
    ({"trigger": "manual", "actor": "member-a", "actor_permission": "write",
      "instruction": {"author": "member-a", "text": "x", "request": None,
                      "exceeds_limits": False}}, "member"),
])
def test_classify_requester(event, requester):
    cfg = _cfg(triggers__trust__instructors=["instructor-a"])
    full = {"trigger": "pr", "fork": False, **event}
    assert classify_requester(full, cfg) == requester


def test_external_and_bot_runs_never_run_build_steps(repo, sentinel):
    calls = []

    def bbtg_scan(path: Path) -> dict:
        calls.append(path)
        return {"endpoints": 3}

    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_HEAD})
    for actor, perm, fork in (("outside", "read", True), ("dependabot[bot]", "write", False)):
        ctx = collect(_event(base, head, actor=actor, actor_permission=perm, fork=fork), repo,
                      _cfg(), _inputs(build_steps={"bbtg-scan": bbtg_scan}))
        assert ctx["requester"] in ("external", "bot")
        assert ctx["build_steps"] == {"ran": [], "skipped": ["bbtg-scan"],
                                      "skip_reason": f"{ctx['requester']} pull request"}
        assert "analysis" not in ctx
    assert calls == []
    ctx = collect(_event(base, head), repo, _cfg(), _inputs(build_steps={"bbtg-scan": bbtg_scan}))
    assert calls == [repo]
    assert ctx["analysis"] == {"bbtg-scan": {"endpoints": 3}}
    assert ctx["build_steps"]["ran"] == ["bbtg-scan"]
    assert not sentinel.exists()  # no build script, hook, diff driver or fsmonitor ran


def test_approved_external_pr_still_runs_no_build_step(repo):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_HEAD})
    ran = []
    ctx = collect(_event(base, head, actor="outside", actor_permission="read", fork=True,
                         run_approved_by_writer=True), repo, _cfg(),
                  _inputs(build_steps={"s": lambda p: ran.append(p) or {}}))
    assert ctx["run_approved_by_writer"] is True
    assert ran == []


# ------------------------------------------------------- results, gaps, budget

def test_failure_ratio_is_exact(repo):
    head = _git(repo, "rev-parse", "HEAD")
    results = {"executed": 10, "failed": 3, "failed_tests": ["a", "b", "c"]}
    ctx = collect(_event(None, head, trigger="schedule"), repo, _cfg(),
                  _inputs(tia_baseline=None, test_results=results))
    assert ctx["test_results"] == {**results, "failure_ratio": "3/10"}
    none = collect(_event(None, head, trigger="schedule"), repo, _cfg(), _inputs(tia_baseline=None))
    assert none["test_results"] == {"executed": 0, "failed": 0, "failed_tests": [],
                                    "failure_ratio": None}


@pytest.mark.parametrize("results", [
    {"executed": 2, "failed": 3, "failed_tests": ["a", "b", "c"]},
    {"executed": 5, "failed": 2, "failed_tests": ["a"]},
    {"executed": -1, "failed": 0, "failed_tests": []},
    {"executed": 5.0, "failed": 0, "failed_tests": []},
    {"executed": True, "failed": 0, "failed_tests": []},
])
def test_inconsistent_test_results_are_refused(repo, results):
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(CollectError, match="test_results"):
        collect(_event(None, head, trigger="schedule"), repo, _cfg(),
                _inputs(tia_baseline=None, test_results=results))


def test_last_run_gaps_backlog_hotspot_coverage_pass_through(repo):
    head = _git(repo, "rev-parse", "HEAD")
    gaps = [{"kind": "branch", "target": "OwnerController", "detail": "L16", "rank": 1, "reason": ""}]
    backlog = [{"target": "GET /vets", "kind": "generate", "reason": "budget", "score": 2,
                "first_seen": "2026-12-10T00:00:00+00:00", "attempts": 0, "last_run": "r0"}]
    hotspot = [{"target": "GET /vets", "rank": 2}]
    ctx = collect(_event(None, head, trigger="schedule"), repo, _cfg(), _inputs(
        tia_baseline=None, last_run={"inventory": INVENTORY_BASE, "gaps": gaps},
        backlog=backlog, hotspot=hotspot, fault_infra=["postgres"],
        coverage={"branch": 0.83, "drop_targets": [], "drop_cause": "none"},
        baseline_coverage={"branch": 0.85}))
    assert ctx["gaps"] == gaps
    assert ctx["backlog"] == backlog
    assert ctx["hotspot"] == hotspot
    assert ctx["fault_infra"] == ["postgres"]
    assert ctx["coverage"]["branch"] == 0.83 and ctx["baseline_coverage"] == {"branch": 0.85}
    schemas.validate("context", ctx)
    allowed_actions(ctx, _cfg())  # the rule table accepts the collected context


def test_bad_backlog_and_gaps_are_refused(repo):
    head = _git(repo, "rev-parse", "HEAD")
    ev = _event(None, head, trigger="schedule")
    with pytest.raises(CollectError, match="backlog"):
        collect(ev, repo, _cfg(), _inputs(tia_baseline=None, backlog=[{"target": "x"}]))
    with pytest.raises(CollectError, match="context"):
        collect(ev, repo, _cfg(), _inputs(tia_baseline=None,
                                          last_run={"gaps": [{"kind": "branch"}]}))


def test_estimates_cover_every_paid_kind(repo):
    head = _git(repo, "rev-parse", "HEAD")
    ctx = collect(_event(None, head, trigger="schedule"), repo, _cfg(), _inputs(tia_baseline=None))
    assert set(PAID_ESTIMATES) == {"triage", "generate", "augment", "restore", "plan"}
    assert set(ctx["budget"]["estimate"]) >= set(PAID_ESTIMATES)
    assert ctx["budget"]["unit"] == "usd" and ctx["budget"]["remaining"] == 5.0


@pytest.mark.parametrize("kind", sorted({"triage", "generate", "augment", "restore", "plan"}))
def test_missing_estimate_is_refused(repo, kind):
    head = _git(repo, "rev-parse", "HEAD")
    budget = copy.deepcopy(BUDGET)
    del budget["estimate"][kind]
    with pytest.raises(CollectError, match=f"estimate.{kind}"):
        collect(_event(None, head, trigger="schedule"), repo, _cfg(),
                _inputs(tia_baseline=None, budget=budget))


@pytest.mark.parametrize("budget", [
    {"unit": "usd", "remaining": -1, "estimate": ESTIMATE},
    {"unit": "usd", "remaining": float("nan"), "estimate": ESTIMATE},
    {"unit": "eur", "remaining": 1, "estimate": ESTIMATE},
    {"unit": "usd", "remaining": 1, "estimate": {**ESTIMATE, "generate": -0.1}},
    {"unit": "usd", "remaining": 1, "estimate": {**ESTIMATE, "generate": float("inf")}},
    {"unit": "usd", "remaining": 1, "estimate": {**ESTIMATE, "generate": True}},
])
def test_bad_budget_is_refused(repo, budget):
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(CollectError, match="budget"):
        collect(_event(None, head, trigger="schedule"), repo, _cfg(),
                _inputs(tia_baseline=None, budget=budget))


def test_restore_drop_has_an_estimate_for_rules(repo):
    """A coverage drop from deleted tests needs the restore estimate (rules raise without it)."""
    head = _git(repo, "rev-parse", "HEAD")
    ctx = collect(_event(None, head, trigger="schedule"), repo, _cfg(), _inputs(
        tia_baseline=None, last_run={"inventory": INVENTORY_BASE, "gaps": []},
        coverage={"branch": 0.70, "drop_targets": ["OwnerController"], "drop_cause": "test-deleted"},
        baseline_coverage={"branch": 0.90}))
    ranks = allowed_actions(ctx, _cfg()).ranks
    assert ("restore", ("OwnerController",)) in [(r.kind, r.targets) for r in ranks]


def test_instruction_and_tag_carried(repo):
    head = _commit(repo, {".agentic-bbtg/manifest/OwnersIdGetBlackBoxTest.json": "{}\n"})
    instr = {"author": "instructor-a", "text": "pets only",
             "request": {"kind": "generate", "targets": ["POST /owners/{id}/pets"]},
             "exceeds_limits": False}
    cfg = _cfg(triggers__trust__instructors=["instructor-a"])
    ctx = collect(_event(None, head, trigger="manual", actor="instructor-a", instruction=instr),
                  repo, cfg, _inputs(tia_baseline=None))
    assert ctx["requester"] == "instructor" and ctx["author"] == "instructor-a"
    assert ctx["instruction"] == instr
    plan = allowed_actions(ctx, cfg)
    assert [(r.kind, r.targets) for r in plan.ranks] == [("generate", ("POST /owners/{id}/pets",))]
    tag = collect(_event(None, head, trigger="release_tag", tag="v1.2.0"), repo, _cfg(),
                  _inputs(tia_baseline=None))
    assert tag["tag"] == "v1.2.0"


def test_collect_does_not_modify_inputs(repo):
    base, head = _branch(repo, {"src/main/java/org/example/owner/OwnerController.java": OWNER_HEAD})
    inputs = _inputs(hotspot=[{"target": "x", "rank": 1}])
    before = copy.deepcopy(inputs)
    ctx = collect(_event(base, head), repo, _cfg(), inputs)
    ctx["hotspot"].append({"target": "y", "rank": 2})
    ctx["budget"]["estimate"]["generate"] = 99
    assert inputs == before


# ------------------------------------------------------------ git environment

def test_git_environment_is_an_allowlist(repo, tmp_path, monkeypatch):
    """Review fix: every GIT_* variable of the orchestrator is dropped (not only a
    known list) and only a few plain variables reach git; the three GIT_* values
    the collector wants are set by the collector itself."""
    from agentic_bbtg import collect as collect_mod
    head = _git(repo, "rev-parse", "HEAD")
    bad_config = tmp_path / "bad.gitconfig"
    bad_config.write_text("this is [not a config\n")
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(tmp_path / "no-objects"))
    monkeypatch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(tmp_path / "no-alt"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(tmp_path / "no-common"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(bad_config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(bad_config))
    monkeypatch.setenv("GIT_ATTR_SOURCE", "deadbeef")
    monkeypatch.setenv("GIT_NAMESPACE", "elsewhere")
    monkeypatch.setenv("GIT_EXEC_PATH", str(tmp_path / "no-exec"))
    monkeypatch.setenv("GIT_SOMETHING_NEW", "1")
    monkeypatch.setenv("AGENTIC_BBTG_TEST_SECRET", "s3cret")
    env = collect_mod._git_env()
    assert {k for k in env if k.startswith("GIT_")} == {
        "GIT_OPTIONAL_LOCKS", "GIT_LITERAL_PATHSPECS", "GIT_TERMINAL_PROMPT"}
    assert "AGENTIC_BBTG_TEST_SECRET" not in env
    assert env.get("PATH") == os.environ["PATH"]
    ctx = collect(_event(None, head, trigger="schedule"), repo, _cfg(), _inputs(tia_baseline=None))
    assert ctx["commit_sha"] == head and ctx["inventory"] == INVENTORY_BASE
