"""Bounded planner (Task 15).

Spec '판단 규칙 초안' 86 and '추천 구조': the rule table (rules.py) decides which
actions are allowed, their ranks and the budget cut; the planner (LLM) may only
order targets within a rank and pick how many of the top ones an optional action
takes. Anything else in its answer is dropped and recorded as guardrail-block.
Offline: a fake runner, local bare remotes for the ledger and the records ref.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from agentic_bbtg import schemas
from agentic_bbtg.budget import Budget
from agentic_bbtg.config.load import load_defaults
from agentic_bbtg.gitstore import RefStore
from agentic_bbtg.ledger import Ledger
from agentic_bbtg.planner import Plan, PlannedAction, PlannerError, plan
from agentic_bbtg.records import (ConfidencePolicy, RecordWriteError, RecordWriter,
                                  parse_front_matter)
from agentic_bbtg.rules import BacklogEntry, allowed_actions
from agentic_bbtg.runners.base import RunnerError, Usage
from agentic_bbtg.runners.fake import FakeRunner

SCENARIOS = Path(__file__).parent / "fixtures" / "scenarios"
T0 = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
RECORDS_REF = "agentic-bbtg/records"


def _scenario(name: str) -> tuple[dict, dict]:
    (path,) = SCENARIOS.glob(f"{name}-*.yaml")
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    cfg = copy.deepcopy(load_defaults())
    for section, values in (doc.get("config") or {}).items():
        _merge(cfg[section], values)
    ctx = copy.deepcopy(doc["context"])
    ctx["repo"] = "example/petclinic"
    ctx["budget"]["estimate"].update({"restore": 0.3, "plan": 0.1})
    return ctx, cfg


def _merge(into: dict, values: dict) -> None:
    for k, v in values.items():
        if isinstance(v, dict) and isinstance(into.get(k), dict):
            _merge(into[k], v)
        else:
            into[k] = v


def _new_targets_ctx() -> tuple[dict, dict]:
    """Schedule run: suite run at rank 1, three new endpoints to generate at rank 2."""
    ctx, cfg = _scenario("06")
    ctx["inventory_diff"] = {"added": ["GET /a", "GET /b", "GET /c"], "removed": []}
    ctx["hotspot"] = [{"target": "GET /a", "rank": 1}, {"target": "GET /b", "rank": 2},
                      {"target": "GET /c", "rank": 3}]
    ctx["budget"]["remaining"] = 5.0
    return ctx, cfg


class Env:
    def __init__(self, tmp_path: Path, cfg: dict, ctx: dict, *, reject_ledger: bool = False):
        import subprocess
        self.ledger_remote = tmp_path / "ledger.git"
        self.records_remote = tmp_path / "records.git"
        for remote in (self.ledger_remote, self.records_remote):
            subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        if reject_ledger:
            hook = self.ledger_remote / "hooks" / "pre-receive"
            hook.write_text("#!/bin/sh\necho 'blocked by test' >&2\nexit 1\n")
            hook.chmod(0o755)
        clock = lambda: T0  # noqa: E731
        ledger = Ledger(str(self.ledger_remote), cfg, workdir=tmp_path / "w-ledger",
                        clock=clock, backoff_ms=1)
        self.budget = Budget(ctx["run_id"], ctx["trigger"], cfg, ledger, clock)
        store = RefStore(str(self.records_remote), RECORDS_REF, tmp_path / "w-records",
                         jitter_ms=5)
        self.records = RecordWriter(store, ctx["run_id"], policy=ConfidencePolicy.from_config(cfg),
                                    clock=clock)
        self._reader = RefStore(str(self.records_remote), RECORDS_REF, tmp_path / "w-read",
                                jitter_ms=5)

    def blocks(self) -> list[dict]:
        files = self._reader.read().files
        return [parse_front_matter(files[p].decode()) for p in sorted(files)
                if p.startswith("decisions/") and p.endswith("-guardrail-block.md")]


def _answer(run_id: str, *actions: dict, rationale: str | None = None) -> str:
    doc = {"run_id": run_id, "actions": list(actions)}
    if rationale is not None:
        doc["rationale"] = rationale
    return json.dumps(doc)


def _shape(p: Plan) -> list[tuple]:
    return [(a.rank, a.kind, a.targets, a.required, a.limit) for a in p.actions]


def _default_shape(allowed) -> list[tuple]:
    return [(r.rank, r.kind, r.targets, r.required, None) for r in allowed.ranks]


# ----------------------------------------------------------------- the bounds

def test_planner_orders_and_scopes_within_a_rank(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    assert [(r.rank, r.kind) for r in allowed.ranks] == [(1, "run-all"), (2, "generate")]
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 1, "kind": "run-all", "targets": ["suite"]},
                                 {"rank": 2, "kind": "generate", "targets": ["GET /c", "GET /a"],
                                  "limit": 2},
                                 rationale="c changed most")])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert p.source == "llm"
    assert _shape(p) == [(1, "run-all", ("suite",), True, None),
                         (2, "generate", ("GET /c", "GET /a"), False, 2)]
    assert p.left_out == (("generate", "GET /b"),)
    assert p.rationale == "c changed most"
    assert env.blocks() == []
    # The plan prompt was reserved on the ledger before it was sent.
    assert env.budget.prompts == 1 and len(runner.requests) == 1
    req = runner.requests[0]
    assert req.schema_name == "plan" and req.task_kind == "plan"
    assert req.inputs["allowed"][1] == {"rank": 2, "kind": "generate",
                                        "targets": ["GET /a", "GET /b", "GET /c"], "required": False}


def test_targets_the_answer_omits_keep_their_place_without_a_limit(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 2, "kind": "generate", "targets": ["GET /b"]})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert _shape(p)[1] == (2, "generate", ("GET /b", "GET /a", "GET /c"), False, None)
    assert p.left_out == ()


def test_planner_cannot_add_action(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 1, "kind": "run-all", "targets": ["suite"]},
                                 {"rank": 2, "kind": "delete", "targets": ["OwnerTests"]},
                                 {"rank": 2, "kind": "generate", "targets": ["GET /a"]})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert "delete" not in [a.kind for a in p.actions]
    assert "delete" not in json.dumps(p.to_dict())
    assert [(a.rank, a.kind) for a in p.actions] == [(1, "run-all"), (2, "generate")]
    blocks = env.blocks()
    assert len(blocks) == 1
    assert blocks[0]["kind"] == "guardrail-block"
    assert blocks[0]["confidence"] == "high"  # decided by code alone
    assert "delete" in blocks[0]["result"]
    assert p.blocked[0]["kind"] == "delete"


def test_planner_cannot_reorder_ranks(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 1, "kind": "generate", "targets": ["GET /c"], "limit": 1},
                                 {"rank": 2, "kind": "run-all", "targets": ["suite"]})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert _shape(p) == _default_shape(allowed)  # ranks and their content as the rule table gave
    assert len(env.blocks()) == 2  # one per offending item


def test_answer_order_never_moves_ranks(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 2, "kind": "generate", "targets": ["GET /b"], "limit": 1},
                                 {"rank": 1, "kind": "run-all", "targets": ["suite"]})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert [(a.rank, a.kind, a.targets) for a in p.actions] == [
        (1, "run-all", ("suite",)), (2, "generate", ("GET /b",))]
    assert env.blocks() == []


def test_unknown_targets_are_dropped_and_recorded(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 2, "kind": "generate",
                                  "targets": ["GET /a", "DELETE /admin\n# injected", "GET /a"],
                                  "limit": 2})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert p.actions[1].targets == ("GET /a", "GET /b")
    blocks = env.blocks()
    assert len(blocks) == 1
    assert p.blocked == ({"rank": 2, "kind": "generate", "target": "DELETE /admin\n# injected",
                          "why": "target-not-allowed"},)


def test_required_actions_keep_every_target(tmp_path):
    ctx, cfg = _scenario("15")
    allowed = allowed_actions(ctx, cfg)
    kinds = [(r.rank, r.kind) for r in allowed.ranks]
    assert kinds == [(1, "triage"), (2, "run-selected"), (3, "generate")]
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 1, "kind": "triage", "targets": [], "limit": 0},
                                 {"rank": 2, "kind": "run-selected",
                                  "targets": ["PaymentApiTest#refund"], "limit": 1},
                                 {"rank": 3, "kind": "generate", "targets": [], "limit": 0})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    by_kind = {a.kind: a for a in p.actions}
    assert by_kind["triage"].targets == allowed.ranks[0].targets
    run = by_kind["run-selected"]
    assert run.targets[0] == "PaymentApiTest#refund"
    assert sorted(run.targets) == sorted(allowed.ranks[1].targets) and run.limit is None
    assert by_kind["generate"].targets == () and by_kind["generate"].limit == 0
    assert p.left_out == (("generate", "POST /payments/{id}/capture"),)


def test_planner_does_not_cut_for_budget(tmp_path):
    """Scenario 15: rules reserved one generate target and sent two to the backlog
    (reason budget). The planner passes that on and never compares estimates again,
    even when the remaining budget it sees is smaller."""
    ctx, cfg = _scenario("15")
    allowed = allowed_actions(ctx, cfg)
    assert [(b.target, b.kind, b.reason) for b in allowed.backlog] == [
        ("POST /orders/{id}/refund", "generate", "budget"),
        ("GET /orders/{id}/history", "generate", "budget")]
    seen = copy.deepcopy(ctx)
    seen["budget"]["remaining"] = 0.0
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"], {"rank": 3, "kind": "generate",
                                                 "targets": ["POST /payments/{id}/capture"]})])
    p = plan(allowed, seen, runner, env.budget, records=env.records)
    assert p.actions[2].targets == ("POST /payments/{id}/capture",)
    assert p.backlog == tuple(allowed.backlog)
    assert p.unjudged == tuple(allowed.unjudged)
    doc = p.to_dict()
    assert [b["target"] for b in doc["backlog"]] == ["POST /orders/{id}/refund",
                                                     "GET /orders/{id}/history"]
    assert {b["reason"] for b in doc["backlog"]} == {"budget"}


# --------------------------------------------------------------- fallbacks

def test_invalid_response_falls_back_to_deterministic_order(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner(["sure! here is the plan", '{"actions": []}', "```json\n{}\n```"])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert p.source == "fallback"
    assert p.fallback_reason == "abandoned: invalid-response"
    assert _shape(p) == _default_shape(allowed)
    assert len(runner.requests) == 3 and env.budget.prompts == 3  # every attempt reserved
    assert env.blocks() == []


def test_no_prompt_without_reservation(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx, reject_ledger=True)
    runner = FakeRunner([_answer(ctx["run_id"], {"rank": 2, "kind": "delete", "targets": ["x"]})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert runner.requests == []
    assert p.source == "fallback" and p.fallback_reason.startswith("abandoned: cancelled")
    assert _shape(p) == _default_shape(allowed)


def test_no_prompt_once_the_budget_stopped_agents(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    env.budget.mode = "run-only"
    runner = FakeRunner([])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert runner.requests == [] and env.budget.prompts == 0
    assert p.source == "fallback" and p.fallback_reason == "budget: run-only"


def test_runner_error_falls_back(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)

    def boom(req):
        raise RunnerError("connection refused", usage=Usage(0.0, 0, 0, 0.0))

    p = plan(allowed, ctx, FakeRunner([boom]), env.budget, records=env.records)
    assert p.source == "fallback" and p.fallback_reason.startswith("runner-error")
    assert _shape(p) == _default_shape(allowed)


def test_nothing_to_choose_sends_no_prompt(tmp_path):
    ctx, cfg = _scenario("01")  # external PR: only the sandbox run, required
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert runner.requests == [] and env.budget.prompts == 0
    assert p.source == "deterministic" and p.fallback_reason is None
    assert _shape(p) == _default_shape(allowed)


def test_record_failure_stops_the_plan(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)

    class Broken:
        def write(self, record, body):
            raise RecordWriteError("push rejected")

    runner = FakeRunner([_answer(ctx["run_id"], {"rank": 9, "kind": "delete", "targets": []})])
    with pytest.raises(RecordWriteError):
        plan(allowed, ctx, runner, env.budget, records=Broken())


def test_plan_estimate_is_required(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    del ctx["budget"]["estimate"]["plan"]
    runner = FakeRunner([])
    with pytest.raises(PlannerError, match="estimate.plan"):
        plan(allowed, ctx, runner, env.budget, records=env.records)
    assert runner.requests == []


def test_plan_document_matches_schema(tmp_path):
    ctx, cfg = _scenario("17")
    # 1.4: the two generates the rules keep (1.0) leave 0.4, room for the plan
    # prompt (0.1); GET /owners (0.5) still goes to the backlog.
    ctx["budget"]["remaining"] = 1.4
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 3, "kind": "generate",
                                  "targets": ["POST /owners/{id}/pets/{petId}/visits"], "limit": 1})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    doc = p.to_dict()
    schemas.validate("plan", doc)
    assert doc["run_id"] == ctx["run_id"]
    assert [(a["rank"], a["kind"]) for a in doc["actions"]] == [(1, "run-all"), (2, "generate"),
                                                                (3, "generate")]
    assert doc["actions"][2]["limit"] == 1
    assert doc["backlog"] == [{"target": "GET /owners", "kind": "generate", "reason": "budget"}]
    assert isinstance(p.actions[0], PlannedAction)


def test_kinds_sharing_a_rank_follow_the_answer_order(tmp_path):
    ctx, cfg = _scenario("11")  # schedule: suite run and fault suite share rank 1
    ctx["inventory_diff"] = {"added": ["GET /a"], "removed": []}
    allowed = allowed_actions(ctx, cfg)
    assert [(r.rank, r.kind) for r in allowed.ranks][:2] == [(1, "run-all"), (1, "fault-suite")]
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 1, "kind": "fault-suite",
                                  "targets": list(allowed.ranks[1].targets)},
                                 {"rank": 2, "kind": "generate", "targets": ["GET /a"]})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert [(a.rank, a.kind) for a in p.actions] == [(1, "fault-suite"), (1, "run-all"),
                                                     (2, "generate")]
    assert env.blocks() == []


def test_context_without_record_fields_is_refused_before_any_prompt(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    del ctx["repo"]
    runner = FakeRunner([])
    with pytest.raises(PlannerError, match="repo"):
        plan(allowed, ctx, runner, env.budget, records=env.records)
    assert env.budget.prompts == 0


# ------------------------------------------------------- review fixes (round 1)

def test_left_out_targets_go_to_the_backlog(tmp_path):
    """Important 1: what the planner's limit leaves out is backlogged with reason
    planner-scope (spec 74/76/224, Baek's ruling: left out of scope -> backlog)."""
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    assert allowed.backlog == []
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 2, "kind": "generate", "targets": ["GET /b"], "limit": 1})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert p.actions[1].targets == ("GET /b",)
    assert p.left_out == (("generate", "GET /a"), ("generate", "GET /c"))
    assert p.backlog == (BacklogEntry("GET /a", "generate", "planner-scope"),
                         BacklogEntry("GET /c", "generate", "planner-scope"))
    doc = p.to_dict()
    schemas.validate("plan", doc)
    assert doc["backlog"] == [{"target": "GET /a", "kind": "generate", "reason": "planner-scope"},
                              {"target": "GET /c", "kind": "generate", "reason": "planner-scope"}]


def test_rule_backlog_comes_before_planner_scope(tmp_path):
    ctx, cfg = _scenario("15")
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 3, "kind": "generate", "targets": [], "limit": 0})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert p.backlog == tuple(allowed.backlog) + (
        BacklogEntry("POST /payments/{id}/capture", "generate", "planner-scope"),)
    schemas.validate("plan", p.to_dict())


@pytest.mark.parametrize("scenario, origin", [("09", "input-combo"), ("07", "drop")])
def test_limit_zero_on_augment_keeps_its_origin(tmp_path, scenario, origin):
    ctx, cfg = _scenario(scenario)
    allowed = allowed_actions(ctx, cfg)
    (aug,) = [r for r in allowed.ranks if r.kind == "augment"]
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": aug.rank, "kind": "augment", "targets": [], "limit": 0})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert [a.targets for a in p.actions if a.kind == "augment"] == [()]
    assert p.backlog == tuple(BacklogEntry(t, "augment", "planner-scope", origin)
                              for t in aug.targets)
    assert {b["origin"] for b in p.to_dict()["backlog"]} == {origin}


def test_no_plan_prompt_when_the_kept_targets_use_the_budget(tmp_path):
    """Important 2, scenario 17: remaining 1.0, two generates at 0.5 kept by the
    rule table. The plan prompt (0.1) would eat the second generate's money, so it
    is not sent; both generates stay and nothing new is backlogged."""
    ctx, cfg = _scenario("17")
    allowed = allowed_actions(ctx, cfg)
    assert [(r.kind, r.targets) for r in allowed.ranks if r.kind == "generate"] == [
        ("generate", ("GET /vets",)), ("generate", ("POST /owners/{id}/pets/{petId}/visits",))]
    assert allowed.budget_left == 0
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert runner.requests == [] and env.budget.prompts == 0
    assert p.source == "fallback" and p.fallback_code == "budget"
    assert "no room for the plan prompt" in p.fallback_reason
    assert _shape(p) == _default_shape(allowed)
    assert p.backlog == tuple(allowed.backlog)


def test_plan_attempts_never_exceed_the_spare_budget(tmp_path):
    """Retries are prompts too: with room for one plan prompt (0.15 left, 0.1 each)
    an invalid answer is not asked again."""
    ctx, cfg = _scenario("17")
    ctx["budget"]["remaining"] = 1.15
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner(["not json", "not json", "not json"])
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert len(runner.requests) == 1 and env.budget.prompts == 1
    assert p.fallback_code == "abandoned"
    assert _shape(p) == _default_shape(allowed)


def test_estimate_missing_a_metered_unit_falls_back(tmp_path):
    """Minor (units): a credit-metering runner (kiro) with credit caps set and a usd
    plan estimate cannot be reserved; no prompt, a deterministic plan, a reason."""
    ctx, cfg = _new_targets_ctx()
    assert cfg["budget"]["credits"]["per_run"]  # defaults cap credits
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([], metered_units=("credits",))
    p = plan(allowed, ctx, runner, env.budget, records=env.records)
    assert runner.requests == [] and env.budget.prompts == 0
    assert p.source == "fallback" and p.fallback_code == "estimate"
    assert "credits" in p.fallback_reason
    assert _shape(p) == _default_shape(allowed)


def test_per_unit_plan_estimate_reserves_every_metered_unit(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([_answer(ctx["run_id"], {"rank": 2, "kind": "generate",
                                                 "targets": ["GET /c"], "limit": 1})],
                        metered_units=("credits",))
    p = plan(allowed, ctx, runner, env.budget, records=env.records,
             estimate={"usd": 0.1, "credits": 2.0})
    assert p.source == "llm" and p.fallback_code is None
    assert len(runner.requests) == 1 and env.budget.prompts == 1


def test_bad_per_unit_estimate_is_refused_before_any_prompt(tmp_path):
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    runner = FakeRunner([])
    with pytest.raises(PlannerError, match="estimate"):
        plan(allowed, ctx, runner, env.budget, records=env.records, estimate={"eur": 1})
    assert runner.requests == []


def test_fallback_code_names_every_fallback(tmp_path):
    """The Plan carries a short code (and the detail) for Task 23's action-select record."""
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    env.budget.mode = "run-only"
    p = plan(allowed, ctx, FakeRunner([]), env.budget, records=env.records)
    assert (p.fallback_code, p.fallback_reason) == ("budget", "budget: run-only")

    env = Env(tmp_path / "b", cfg, ctx)

    def boom(req):
        raise RunnerError("connection refused", usage=Usage(0.0, 0, 0, 0.0))

    p = plan(allowed, ctx, FakeRunner([boom]), env.budget, records=env.records)
    assert p.fallback_code == "runner-error"
    p = plan(allowed, ctx, FakeRunner(["x", "x", "x"]), env.budget, records=env.records)
    assert p.fallback_code == "abandoned"
    p = plan(allowed_actions(*_scenario("01")), _scenario("01")[0], FakeRunner([]), env.budget,
             records=env.records)
    assert p.source == "deterministic" and p.fallback_code is None


def test_plan_prompt_carries_the_snapshot(tmp_path):
    """I-01: in host mode the ACP runner judges reads against the request's
    snapshot; a plan prompt without it would have every read dropped."""
    ctx, cfg = _new_targets_ctx()
    allowed = allowed_actions(ctx, cfg)
    env = Env(tmp_path, cfg, ctx)
    snap = tmp_path / "snapshot"
    snap.mkdir()
    runner = FakeRunner([_answer(ctx["run_id"],
                                 {"rank": 1, "kind": "run-all", "targets": ["suite"]},
                                 {"rank": 2, "kind": "generate", "targets": ["GET /a"]})])
    p = plan(allowed, ctx, runner, env.budget, records=env.records, snapshot_dir=snap)
    assert p.source == "llm"
    assert [r.snapshot_dir for r in runner.requests] == [snap]
