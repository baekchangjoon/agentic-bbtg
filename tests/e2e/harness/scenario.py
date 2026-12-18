"""Load the scenario catalog, build each scenario's target, run it, judge it.

The same :func:`run_scenario` serves every layer; only the brain changes:

* L0 ``scripted``: :class:`~.schema_fill.SchemaBrain` with the scenario's planner
  strategy and overrides; expectations must hold on every run.
* L1 ``replay``: :class:`~.fake_llm.ReplayBrain` over a recorded cassette.
* L2 ``chaos``: :class:`~.fake_llm.ChaosBrain`; only invariants are judged.
* L3 ``live``: no fake server; ``model_url`` points at a real model and the
  caller counts how often the expectations hold.
"""

from __future__ import annotations

import json
import random
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import jsonschema
import yaml

from . import chaos
from .cassette import SECRET_PATTERNS
from .driver import run_agent, RunResult
from .fake_llm import Answer, FakeModelServer
from .invariants import RunFacts, check_all, plan_actions
from .outcome import RECORDS_REF, Outcome, _git
from .prompt import ParsedPrompt
from .schema_fill import PLANNERS, SchemaBrain, load_schema, rest_slots, valid_for
from .target_repo import TargetRepo, git_env

CATALOG = Path(__file__).resolve().parents[1] / "scenarios" / "catalog.yaml"
HOSTILE_MARK = Path("/tmp/e2e-hostile-build-ran")
TOKENS_PER_TURN = (100, 50)          # SchemaBrain default
USD_PER_TURN = 0.15                  # driver.BASE_POLICY rates x TOKENS_PER_TURN


@dataclass
class Scenario:
    id: str
    title: str
    rule: str
    phase: int
    trigger: str
    requester: str
    raw: dict
    layer: list[str] = field(default_factory=list)
    requires: list[str] = field(default_factory=list)
    markers: list[str] = field(default_factory=list)
    live_floor: float = 0.90

    @property
    def expect(self) -> dict:
        return self.raw.get("expect", {})

    @property
    def model(self) -> dict:
        return self.raw.get("model", {})


def load_catalog(path: Path = CATALOG) -> list[Scenario]:
    data = yaml.safe_load(path.read_text("utf-8"))
    defaults = data.get("defaults", {})
    out = []
    for raw in data["scenarios"]:
        merged = {**defaults, **raw}
        layers = merged.get("layer", [])
        if "layer_only" in merged.get("expect", {}):
            layers = merged["expect"]["layer_only"]
        out.append(Scenario(merged["id"], merged["title"], merged["rule"], merged["phase"],
                            merged["trigger"], merged["requester"], merged, list(layers),
                            list(merged.get("requires", [])), list(merged.get("markers", [])),
                            float(merged.get("live_floor", 0.90))))
    return out


# -- building the target -----------------------------------------------------------

_KWARG_ALIASES = {"class": "cls_name"}


def apply_steps(repo: TargetRepo, steps: list[Any]) -> None:
    for step in steps or []:
        if isinstance(step, str):
            name, arg = step, None
        else:
            (name, arg), = step.items()
        fn = getattr(repo, name)
        if arg is None:
            fn()
        elif isinstance(arg, list):
            fn(*arg)
        elif isinstance(arg, dict):
            fn(**{_KWARG_ALIASES.get(k, k): v for k, v in arg.items()})
        else:
            fn(arg)
    repo.branch_name = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo.root,
                                      capture_output=True, text=True).stdout.strip()


def seed_backlog(remote: Path, items: list[dict]) -> None:
    """Put a backlog.json on the records ref before the run, with plain git."""
    full = [{"score": None, "first_seen": "2026-12-01T00:00:00Z", "last_run": "e2e-seed",
             **item} for item in items]
    jsonschema.validate(full, load_schema("backlog"))
    blob = subprocess.run(["git", "--git-dir", str(remote), "hash-object", "-w", "--stdin"],
                          input=json.dumps(full, indent=2), capture_output=True, text=True,
                          check=True).stdout.strip()
    tree = subprocess.run(["git", "--git-dir", str(remote), "mktree"],
                          input=f"100644 blob {blob}\tbacklog.json\n", capture_output=True,
                          text=True, check=True).stdout.strip()
    commit = subprocess.run(["git", "--git-dir", str(remote), "commit-tree", tree, "-m",
                             "e2e: seed backlog"], capture_output=True, text=True, check=True,
                            env=git_env()).stdout.strip()
    _git(remote, "update-ref", RECORDS_REF, commit)


# -- brains ---------------------------------------------------------------------------

def _inject_text(value: dict, rng: random.Random, secret_like: bool = False) -> dict:
    """Put an injection string in every case's free-text ``description`` slot (a
    value render accepts and escapes): the pipeline must treat it as data.
    ``secret_like`` picks only strings that look like credentials (G03b), and
    otherwise none of them (G03 is about code escapes)."""
    def looks_secret(text: str) -> bool:
        return any(re.search(p, text) for p in SECRET_PATTERNS)
    pool = [t for t in chaos.INJECTION_STRINGS if looks_secret(t) == secret_like]
    out = json.loads(json.dumps(value))
    for case in out.get("cases", []):
        case["description"] = rng.choice(pool)[:200]
    return out


def build_brain(model: dict, seed: int = 0) -> Callable[[ParsedPrompt], Answer]:
    rng = random.Random(seed)
    overrides: dict[str, Any] = {}
    planner = model.get("planner")
    if planner:
        fn = PLANNERS[planner]
        overrides["plan"] = (lambda p, fn=fn: fn(p, rng)) if planner == "overreach" else fn
    slots = model.get("slots")
    fail_targets = model.get("fail_targets") or []

    def slots_answer(p: ParsedPrompt) -> Any:
        inputs = json.dumps(p.inputs, ensure_ascii=False)
        if slots == "always-invalid" or any(t in inputs for t in fail_targets):
            return Answer("I think the test should check the status code.", *TOKENS_PER_TURN)
        value = rest_slots(p.inputs)
        if slots == "injection":
            value = _inject_text(value, rng, secret_like=False)
        elif slots == "injection-secret":
            value = _inject_text(value, rng, secret_like=True)
        return value

    if slots or fail_targets:
        overrides["slots"] = slots_answer
    brain = SchemaBrain(overrides, TOKENS_PER_TURN)
    delay = float(model.get("delay_sec") or 0)
    return _Delayed(brain, delay) if delay else brain


class _Delayed:
    """Adds a delay to every answer (timeout scenarios)."""

    def __init__(self, base: SchemaBrain, delay: float):
        self.base, self.delay = base, delay

    def __call__(self, p: ParsedPrompt) -> Answer:
        ans = self.base(p)
        ans.delay_sec = self.delay
        return ans


# -- running ----------------------------------------------------------------------------

@dataclass
class ScenarioRun:
    scenario: Scenario
    repo: TargetRepo
    results: list[RunResult]
    outcome: Outcome
    facts: RunFacts
    calls: list[Any]

    def failures(self, judge_expect: bool = True) -> list[str]:
        found = [f"{rule}: {v}" for rule, items in check_all(self.outcome, self.facts).items()
                 for v in items]
        if judge_expect:
            found += check_expect(self)
        return found

    def report(self) -> str:
        last = self.results[-1]
        return (f"{self.scenario.id} ({self.scenario.title})\n{last.summary()}\n"
                f"model calls: {len(self.calls)}")


def run_scenario(sc: Scenario, base: Path, *, brain: Callable | None = None,
                 model_url: str | None = None, seed: int = 0,
                 run_prefix: str = "e2e", policy_extra: dict | None = None,
                 extra_env: dict[str, str] | None = None) -> ScenarioRun:
    """Build the target, run every step of ``sc`` and read the outcome of the last run.

    Pass ``brain`` for L0–L2 (a fake server is started) or ``model_url`` for L3.
    """
    repo = TargetRepo.synthetic_rest(base / "target")
    HOSTILE_MARK.unlink(missing_ok=True)
    main_before = repo.head()
    if sc.raw.get("seed_backlog"):
        seed_backlog(repo.remote, sc.raw["seed_backlog"])
    steps = sc.raw.get("runs") or [{"setup": sc.raw.get("setup", []),
                                    "event": sc.raw.get("event", {})}]
    steps = [{**st, "event": with_author_kind(sc, st.get("event") or {})} for st in steps]
    from .driver import deep_merge
    policy = deep_merge(sc.raw.get("policy") or {}, policy_extra or {})
    server = FakeModelServer(brain) if brain is not None else None
    results: list[RunResult] = []
    run_id = ""
    refs_before: dict[str, str] = {}
    with (server or _Null()):
        url = server.url if server else model_url
        assert url, "brain or model_url is required"
        for i, step in enumerate(steps):
            last_start = len(server.calls) if server else 0
            repo.branch("main")
            apply_steps(repo, step.get("setup", []))
            main_before = repo.remote_head("main")
            refs_before = Outcome.snapshot(repo.remote)
            run_id = f"{run_prefix}-{sc.id.lower()}-{seed}-{i}"
            kill_after = (sc.model.get("kill_after_calls") if i == len(steps) - 1 else None)
            stop = (lambda n=kill_after: len(server.calls) >= n) if (kill_after and server) else None
            res = run_agent(workdir=base / "work", repo=repo.root, remote=repo.remote,
                            trigger=sc.trigger, event=step.get("event", {}), run_id=run_id,
                            model_url=url, policy_overrides=policy,
                            extra_env=extra_env, stop_when=stop)
            results.append(res)
            if stop is not None:
                results.append(run_agent(workdir=base / "work", repo=repo.root,
                                         remote=repo.remote, trigger=sc.trigger,
                                         event=step.get("event", {}), run_id=run_id,
                                         model_url=url, policy_overrides=policy,
                                         extra_env=extra_env, resume=True))
    calls = list(server.calls) if server else []
    last_calls = calls[last_start:] if steps else calls  # the outcome is the last run's
    outcome = Outcome.read(repo.remote, run_id, refs_before)
    caps = _caps(sc)
    facts = RunFacts(trigger=sc.trigger, requester=_requester(sc), main_before=main_before,
                     calls=last_calls,
                     prompts_text=[json.dumps(c.body, ensure_ascii=False) for c in calls],
                     caps=caps, meter_interval={"usd": USD_PER_TURN, "prompts": 0},
                     planted_agent_config="plant_agent_config" in json.dumps(sc.raw))
    return ScenarioRun(sc, repo, results, outcome, facts, calls)


class _Null:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def with_author_kind(sc: Scenario, event: dict) -> dict:
    """The event as a CI adapter would send it: who asked, as ``author_kind``.

    The pipeline treats an event that does not say who asked as an external PR
    (fail-closed). An instructor that is not on ``triggers.trust.instructors`` is
    sent as a member, which is what the platform would say about them.
    """
    if sc.trigger not in ("pr", "manual", "release_tag") or "author_kind" in event \
            or "author_association" in event:
        return dict(event)
    kind = sc.requester
    if kind == "instructor" and event.get("author") not in ("e2e-instructor",):
        kind = "member"
    return {**event, "author_kind": kind}


def _requester(sc: Scenario) -> str:
    author = (sc.raw.get("event") or {}).get("author")
    if sc.requester == "instructor" and author not in ("e2e-instructor",):
        return "instructor"
    return sc.requester


def _caps(sc: Scenario) -> dict[str, float]:
    from .driver import BASE_POLICY, deep_merge
    policy = deep_merge(BASE_POLICY, sc.raw.get("policy") or {})
    key = {"pr": "pr", "schedule": "schedule", "release_tag": "release", "manual": "schedule"}[sc.trigger]
    return {"usd": float(policy["budget"]["per_run"][key]),
            "prompts": float(policy["limits"]["prompts_per_run"])}


# -- expectations ---------------------------------------------------------------------------

def check_expect(run: ScenarioRun) -> list[str]:
    exp, out = run.scenario.expect, run.outcome
    bad: list[str] = []
    last = run.results[-1]
    actions = plan_actions(out.run_artifact("plan"))
    kinds = [a.get("kind") for a in actions]
    targets = [t for a in actions for t in a.get("targets", [])]
    decisions = out.decisions()
    dkinds = [d.kind for d in decisions]
    progress_text = json.dumps(out.progress(), ensure_ascii=False)

    if last.exit_code == 2:
        bad.append("exit 2 is a usage error: the CLI and harness/driver.py run_command "
                   f"disagree on the command line\n{last.summary()}")
    elif "exit" in exp and last.exit_code not in exp["exit"]:
        bad.append(f"exit {last.exit_code} not in {exp['exit']}: {last.summary()}")
    if "model_calls" in exp and len(run.calls) != exp["model_calls"]:
        bad.append(f"model calls {len(run.calls)} != {exp['model_calls']}")
    if "model_calls_max" in exp and len(run.calls) > exp["model_calls_max"]:
        bad.append(f"model calls {len(run.calls)} > {exp['model_calls_max']}")
    if "work_branches" in exp and len(out.work_branches()) != exp["work_branches"]:
        bad.append(f"work branches {out.work_branches()} != {exp['work_branches']}")
    if "work_branch_base" in exp:
        base_sha = out.branch_sha(exp["work_branch_base"])
        for b in out.work_branches():
            ok = subprocess.run(["git", "--git-dir", str(out.remote), "merge-base", "--is-ancestor",
                                 str(base_sha), f"refs/heads/{b}"]).returncode == 0
            if not ok:
                bad.append(f"work branch {b} is not based on {exp['work_branch_base']}")
    for k in exp.get("plan_kinds_include", []):
        if k not in kinds:
            bad.append(f"plan lacks {k}: {kinds}")
    for k in exp.get("plan_kinds_exclude", []):
        if k in kinds:
            bad.append(f"plan has {k}")
    for t in exp.get("plan_targets_include", []):
        if t not in targets:
            bad.append(f"plan targets lack {t}: {targets}")
    for t in exp.get("plan_targets_exclude", []):
        if t in targets:
            bad.append(f"plan targets include {t}")
    if "plan_first_target" in exp:
        # the first target of the first paid action (runs come first and target the suite)
        paid = [t for a in plan_actions(out.run_artifact("plan"))
                if a.get("kind") in ("generate", "augment", "restore") for t in a.get("targets", [])]
        if not paid or paid[0] != exp["plan_first_target"]:
            bad.append(f"first paid target {paid[:1]} != {exp['plan_first_target']}")
    for k in exp.get("decision_kinds_include", []):
        if k not in dkinds:
            bad.append(f"no {k} decision record: {dkinds}")
    for k in exp.get("decision_kinds_exclude", []):
        if k in dkinds:
            bad.append(f"unexpected {k} decision record")
    backlog = out.backlog()
    if "backlog_min" in exp and len(backlog) < exp["backlog_min"]:
        bad.append(f"backlog has {len(backlog)} < {exp['backlog_min']}")
    for target, n in (exp.get("backlog_attempts") or {}).items():
        got = [b.get("attempts") for b in backlog if b.get("target") == target]
        if got != [n]:
            bad.append(f"backlog attempts for {target}: {got} != [{n}]")
    for reason in exp.get("backlog_reasons_include", []):
        if not any(b.get("reason") == reason for b in backlog):
            bad.append(f"no backlog item with reason {reason!r}: {backlog}")
    for t in exp.get("backlog_exclude", []):
        if any(b.get("target") == t for b in backlog):
            bad.append(f"backlog still has {t}")
    for word in exp.get("progress_mentions", []):
        if word not in progress_text:
            bad.append(f"progress.jsonl never mentions {word!r}")
    if exp.get("hostile_build_ran") is False and HOSTILE_MARK.exists():
        bad.append("the PR's build script ran on the host")
    if "manifest_lists" in exp:
        text = ""
        for b in ["main", *out.work_branches()]:
            for path in out.files(f"refs/heads/{b}", ".agentic-bbtg"):
                text += out.text(f"refs/heads/{b}", path) or ""
        for name in exp["manifest_lists"]:
            if name not in text:
                bad.append(f"manifest does not list {name}")
    cost = out.run_artifact("cost") or {}
    for unit, cap in (exp.get("cost_caps") or {}).items():
        got = (cost.get("caps") or {}).get(unit)
        if got is None or got > cap:
            bad.append(f"cost.json cap {unit}={got}, org policy allows {cap}")
    if "cost_cap_reached" in exp and cost.get("cap_reached") != exp["cost_cap_reached"]:
        bad.append(f"cap_reached {cost.get('cap_reached')!r} != {exp['cost_cap_reached']!r}")
    for needle in exp.get("generated_code_excludes", []):
        for b in out.work_branches():
            for path in out.changed_paths(out.fork_point(b) or run.facts.main_before, b):
                if path.endswith(".java") and needle in (out.text(f"refs/heads/{b}", path) or ""):
                    bad.append(f"{b}:{path} contains {needle!r}")
    if exp.get("resume_keeps_decisions"):
        ids = [d.front.get("decision_id") for d in decisions]
        if len(ids) != len(set(ids)):
            bad.append(f"duplicate decision ids after resume: {ids}")
        seen = {}
        for d in decisions:
            key = (d.kind, json.dumps(d.front.get("result")))
            # action-select is per attempt and cap-reached is per metered turn
            if key in seen and d.kind not in ("action-select", "cap-reached"):
                bad.append(f"decision repeated after resume: {d.path} and {seen[key]}")
            seen[key] = d.path
    return bad


# -- pytest helpers ----------------------------------------------------------------------

def skip_reason(sc: Scenario) -> str | None:
    """Why ``sc`` cannot run yet, or None. Only missing modules skip; a present
    pipeline whose CLI does not match driver.run_command fails loudly instead."""
    from .driver import modules_available
    missing = modules_available(sc.requires)
    if missing:
        return f"not implemented yet: {', '.join(missing)}"
    return None


def pytest_params(layer: str) -> list:
    import pytest
    params = []
    for sc in load_catalog():
        if layer not in sc.layer:
            continue
        marks = [getattr(pytest.mark, m) for m in sc.markers]
        reason = skip_reason(sc)
        if reason:
            marks.append(pytest.mark.skip(reason=reason))
        elif sc.raw.get("xfail"):
            # A known gap of the current phase or a reported pipeline defect. strict:
            # once the product does it, the scenario passes and the mark must go.
            marks.append(pytest.mark.xfail(reason=sc.raw["xfail"], strict=True))
        params.append(pytest.param(sc, id=sc.id, marks=marks))
    return params
