"""Rule table -> allowed actions (Task 14).

The 20 scenario files in tests/fixtures/scenarios were fixed before this code
(Task 13). ``test_scenario[NN]`` runs each one through ``allowed_actions`` and
compares ranks, kinds, targets, required flags, forbidden kinds, backlog and
skipped entries exactly; the ``spec`` citations in the files are for readers
and are not compared. The other tests pin the plan's named cases and the
README's 'Task 14 인터페이스 메모'.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest
import yaml

from agentic_bbtg import rules, schemas
from agentic_bbtg.config.load import load_defaults

SCENARIOS = Path(__file__).resolve().parent / "fixtures" / "scenarios"
FILES = sorted(SCENARIOS.glob("*.yaml"))


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _scenario(prefix: str) -> dict:
    (path,) = [p for p in FILES if p.name.startswith(prefix + "-")]
    return _load(path)


def _cfg(over: dict | None = None) -> dict:
    return _merge(load_defaults(), over or {})


def _plan(data: dict, ctx: dict | None = None, cfg_over: dict | None = None) -> rules.AllowedPlan:
    cfg = _cfg(_merge(data["config"], cfg_over or {}))
    return rules.allowed_actions(ctx if ctx is not None else data["context"], cfg)


def _allowed(plan: rules.AllowedPlan) -> list[dict]:
    return [
        {"rank": r.rank, "kind": r.kind, "targets": list(r.targets), "required": r.required}
        for r in plan.ranks
    ]


def _fixture_actions() -> frozenset:
    """ACTIONS as written in tests/test_scenario_fixtures.py (Task 13)."""
    text = (Path(__file__).resolve().parent / "test_scenario_fixtures.py").read_text(encoding="utf-8")
    block = text.split("ACTIONS = frozenset({", 1)[1].split("})", 1)[0]
    return frozenset(re.findall(r'"([a-z-]+)"', block))


def _kinds(plan: rules.AllowedPlan) -> list[str]:
    return [r.kind for r in plan.ranks]


# --- the 20 fixed scenarios -------------------------------------------------


@pytest.mark.parametrize("path", FILES, ids=[p.name[:2] for p in FILES])
def test_scenario(path):
    data = _load(path)
    plan = _plan(data)
    exp = data["expected"]
    assert _allowed(plan) == [
        {k: e[k] for k in ("rank", "kind", "targets", "required")} for e in exp["allowed"]
    ]
    assert set(plan.forbidden) == {e["kind"] for e in exp["forbidden"]}
    assert [(b.target, b.kind, b.reason) for b in plan.backlog] == [
        (e["target"], e["kind"], e["reason"]) for e in exp["backlog"]
    ]
    assert [(s.target, s.kind) for s in plan.skipped] == [
        (e["target"], e["kind"]) for e in exp["skipped"]
    ]


def test_all_twenty_scenarios_present():
    assert [p.name[:2] for p in FILES] == [f"{n:02d}" for n in range(1, 21)]


def test_action_names_are_the_fixture_vocabulary():
    assert rules.ACTIONS == _fixture_actions()
    kinds = {kind for rule in rules.RULE_TABLE for kind in rule.kinds}
    kinds |= {k for sig in rules.SIGNAL_TABLE for k in sig.forbids}
    assert kinds <= rules.ACTIONS


def test_signal_table_matches_the_readme_table():
    text = (SCENARIOS / "README.md").read_text(encoding="utf-8")
    section = text.split("## 신호별 금지 행동", 1)[1].split("\n## ", 1)[0]
    readme = {}
    for line in section.splitlines():
        if line.startswith("| `"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            kinds = set(re.findall(r"`([^`]+)`", cells[2]))
            if "*" in kinds:
                kinds = set(rules.ACTIONS) - (kinds - {"*"})
            readme[cells[0].strip("`")] = frozenset(kinds)
    assert {s.id: s.forbids for s in rules.SIGNAL_TABLE} == readme


# --- plan's named cases -----------------------------------------------------


def test_external_contributor_pr_runs_existing_tests_in_sandbox_only():
    data = _scenario("01")
    ctx = copy.deepcopy(data["context"])
    ctx["test_results"] = {"executed": 4, "failed": 1, "failed_tests": ["T#a"]}
    ctx["instruction"] = {
        "author": "outside-contributor", "text": "x",
        "request": {"kind": "generate", "targets": ["GET /x"]}, "exceeds_limits": False,
    }
    plan = _plan(data, ctx, {"triggers": {"trust": {"instructors": ["outside-contributor"]}}})
    assert _kinds(plan) == ["run-existing-sandbox"]
    assert plan.forbidden == rules.ACTIONS - {"run-existing-sandbox"}
    assert plan.backlog == [] and plan.skipped == []


def test_external_pr_approved_by_writer_is_handled_like_a_member_pr():
    data = _scenario("01")
    ctx = copy.deepcopy(data["context"])
    ctx["run_approved_by_writer"] = True
    plan = _plan(data, ctx)
    assert _allowed(plan) == [
        {"rank": 1, "kind": "run-all", "targets": ["module:spring-petclinic"], "required": True},
        {"rank": 2, "kind": "generate", "targets": ["POST /owners/{id}/pets/{petId}/photo"], "required": False},
    ]
    assert plan.forbidden == {"fault-suite"}


def test_bot_pr_never_generates_or_quarantines():
    data = _scenario("02")
    ctx = copy.deepcopy(data["context"])
    ctx["inventory_diff"] = {"added": ["GET /new"], "removed": []}
    ctx["hotspot"] = [{"target": "GET /new", "rank": 1}]
    ctx["test_results"] = {"executed": 10, "failed": 1, "failed_tests": ["T#a"]}
    plan = _plan(data, ctx)
    # Row 72: on failure only the judge runs; results go to a PR comment.
    assert _kinds(plan) == ["triage", "run-all"]
    for kind in ("generate", "augment", "restore", "quarantine", "regenerate", "delete", "bug-report"):
        assert kind in plan.forbidden
    assert plan.backlog == []


def _instruction_ctx(author: str = "instructor-a", **over) -> dict:
    ctx = copy.deepcopy(_scenario("14")["context"])
    ctx["instruction"] = {**ctx["instruction"], "author": author, **over}
    return ctx


def test_instruction_from_someone_off_the_list_is_rejected():
    data = _scenario("14")
    plan = rules.allowed_actions(_instruction_ctx("someone-else"), _cfg(data["config"]))
    assert _allowed(plan) == [
        {"rank": 1, "kind": "rejected-instruction", "targets": ["POST /owners/{id}/pets"], "required": True},
    ]
    # Default config lists no instructors at all.
    plan = rules.allowed_actions(_instruction_ctx(), _cfg())
    assert _kinds(plan) == ["rejected-instruction"]


@pytest.mark.parametrize("over", [
    {"exceeds_limits": True},
    {"request": {"kind": "delete", "targets": ["SomeTest"]}},
    {"request": {"kind": "launch-rockets", "targets": ["x"]}},
    {"request": {"kind": "generate", "targets": []}},
    {"request": None},
])
def test_instruction_beyond_limits_or_actions_is_rejected(over):
    data = _scenario("14")
    plan = rules.allowed_actions(_instruction_ctx(**over), _cfg(data["config"]))
    assert _kinds(plan) == ["rejected-instruction"]


def test_instruction_for_a_forbidden_kind_is_rejected():
    # A bot cannot have generation done on its behalf, even by an instructor.
    data = _scenario("14")
    ctx = _instruction_ctx()
    ctx["requester"] = "bot"
    plan = rules.allowed_actions(ctx, _cfg(data["config"]))
    assert _kinds(plan) == ["rejected-instruction"]


def test_accepted_instruction_scope_replaces_first_adoption_scope():
    data = _scenario("13")
    ctx = copy.deepcopy(data["context"])
    ctx["instruction"] = {
        "author": "instructor-a", "text": "x",
        "request": {"kind": "generate", "targets": ["GET /vets"]}, "exceeds_limits": False,
    }
    plan = _plan(data, ctx, {"triggers": {"trust": {"instructors": ["instructor-a"]}}})
    gen = [r for r in plan.ranks if r.kind == "generate"]
    assert [list(r.targets) for r in gen] == [["GET /vets"]]
    assert plan.backlog == []


# --- README 'Task 14 인터페이스 메모' -----------------------------------------


def _pr(prefix: str = "19", **tia) -> tuple[dict, dict]:
    data = _scenario(prefix)
    ctx = copy.deepcopy(data["context"])
    ctx["tia"].update(tia)
    return data, ctx


def test_baseline_one_second_past_seven_days_runs_the_module():
    data, ctx = _pr(baseline_built_at="2026-12-11T00:59:59+09:00")
    plan = _plan(data, ctx)
    assert _allowed(plan)[0] == {
        "rank": 1, "kind": "run-all", "targets": ["module:spring-petclinic"], "required": True,
    }


def test_baseline_age_compares_instants_across_time_zones():
    # 2026-12-10T16:00:00Z is exactly 7 days before 2026-12-18T01:00:00+09:00.
    data, ctx = _pr(baseline_built_at="2026-12-10T16:00:00Z")
    assert _kinds(_plan(data, ctx)) == ["run-selected"]


def test_missing_baseline_means_run_all():
    data, ctx = _pr(baseline_built_at=None)
    assert _allowed(_plan(data, ctx))[0]["targets"] == ["module:spring-petclinic"]


def test_pr_without_tia_data_runs_the_whole_suite():
    data = _scenario("19")
    ctx = copy.deepcopy(data["context"])
    ctx["tia"] = {}
    assert _allowed(_plan(data, ctx))[0] == {
        "rank": 1, "kind": "run-all", "targets": ["suite"], "required": True,
    }


def test_baseline_age_honours_configured_days():
    data, ctx = _pr(baseline_built_at="2026-12-15T01:00:00+09:00")
    assert _kinds(_plan(data, ctx, {"tia": {"max_baseline_age_days": 2}})) == ["run-all"]


def test_naive_timestamp_is_an_error():
    data, ctx = _pr(baseline_built_at="2026-12-11T01:00:00")
    with pytest.raises(rules.RulesError, match="time zone"):
        _plan(data, ctx)


def test_failure_ratio_is_compared_exactly():
    # As floats 3/10 > 0.3 is true; as exact fractions it is false.
    data = _scenario("18")
    ctx = copy.deepcopy(data["context"])
    ctx["test_results"] = {"executed": 10, "failed": 3, "failed_tests": ["A#1", "A#2", "A#3"]}
    plan = _plan(data, ctx, {"limits": {"env_failure_ratio": 0.3}})
    assert "environment-stop" not in _kinds(plan)
    assert _kinds(plan)[0] == "triage"
    ctx["test_results"]["failed"] = 4
    ctx["test_results"]["failed_tests"].append("A#4")
    plan = _plan(data, ctx, {"limits": {"env_failure_ratio": 0.3}})
    assert _kinds(plan)[0] == "environment-stop"
    assert "triage" in plan.forbidden


def test_run_actions_cost_nothing_and_stay_with_no_budget():
    data = _scenario("15")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["remaining"] = 0
    plan = _plan(data, ctx)
    assert _kinds(plan) == ["run-selected"]
    assert [(b.target, b.reason) for b in plan.backlog] == [
        ("POST /payments/{id}/capture", "budget"),
        ("POST /orders/{id}/refund", "budget"),
        ("GET /orders/{id}/history", "budget"),
    ]


def test_budget_is_reserved_in_rank_order_and_stops_at_first_miss():
    # 0.4 left: the new endpoint (0.5) misses, so the cheaper lower-rank
    # augments (0.3 each) do not jump ahead of it; all three are deferred.
    data = _scenario("07")
    ctx = copy.deepcopy(data["context"])
    ctx["inventory_diff"] = {"added": ["GET /new"], "removed": []}
    ctx["budget"]["remaining"] = 0.4
    plan = _plan(data, ctx)
    assert _kinds(plan) == ["run-all"]
    assert [(b.target, b.kind, b.reason) for b in plan.backlog] == [
        ("GET /new", "generate", "budget"),
        ("PaymentService", "augment", "budget"),
        ("OrderService", "augment", "budget"),
    ]
    # 0.8: the endpoint fits, then one augment; the second waits.
    ctx["budget"]["remaining"] = 0.8
    plan = _plan(data, ctx)
    assert _allowed(plan)[1:] == [
        {"rank": 2, "kind": "generate", "targets": ["GET /new"], "required": False},
        {"rank": 3, "kind": "augment", "targets": ["PaymentService"], "required": False},
    ]
    assert [b.target for b in plan.backlog] == ["OrderService"]


def test_budget_sums_exactly_without_float_drift():
    # 0.1 + 0.1 + 0.1 as floats exceeds 0.3; as decimals three fit exactly.
    data = _scenario("13")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"] = {"unit": "usd", "remaining": 0.3, "estimate": {"generate": 0.1}}
    plan = _plan(data, ctx)
    assert [list(r.targets) for r in plan.ranks if r.kind == "generate"] == [
        ["POST /owners/{id}/pets", "PUT /owners/{id}", "GET /vets"],
    ]
    assert [b.target for b in plan.backlog] == ["GET /owners"]


def test_triage_that_cannot_be_reserved_is_not_run_and_not_backlogged():
    data = _scenario("05")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["remaining"] = 0.1
    plan = _plan(data, ctx)
    assert _kinds(plan) == ["run-selected"]
    assert plan.backlog == []


def test_missing_estimate_for_a_paid_kind_is_not_reserved():
    data = _scenario("06")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["estimate"] = {"triage": 0.3}
    plan = _plan(data, ctx)
    assert _kinds(plan) == ["run-all"]
    assert {b.reason for b in plan.backlog} == {"budget"}


def test_per_run_cap_bounds_the_remaining_budget():
    data = _scenario("06")  # remaining 30, two generates at 0.5
    plan = _plan(data, cfg_over={"budget": {"per_run": {"schedule": 0.5}}})
    assert [list(r.targets) for r in plan.ranks if r.kind == "generate"] == [
        ["POST /owners/{id}/pets/{petId}/visits"],
    ]
    assert [(b.target, b.reason) for b in plan.backlog] == [("GET /vets", "budget")]


@pytest.mark.parametrize("over", [
    {"budget": {"per_run": {"pr": 0}}},
    {"budget": {"daily": 0}},
    {"budget": {"monthly": 0}},
    {"budget": {"credits": {"per_run": {"pr": 0}}}},
    {"budget": {"credits": {"daily": 0}}},
    {"limits": {"prompts_per_run": 0}},
])
def test_cap_of_zero_allows_no_paid_action(over):
    data = _scenario("15")
    plan = _plan(data, cfg_over=over)
    assert _kinds(plan) == ["run-selected"]
    assert {b.reason for b in plan.backlog} == {"cap"}
    assert len(plan.backlog) == 3


def test_backlog_items_run_before_new_targets_and_exhausted_ones_are_skipped():
    data = _scenario("17")
    ctx = copy.deepcopy(data["context"])
    ctx["backlog"].append({
        "target": "GET /owners", "kind": "generate", "reason": "failed", "score": 5,
        "first_seen": "2026-12-01T01:00:00+09:00", "attempts": 3, "last_run": "r1",
    })
    ctx["budget"]["remaining"] = 30
    plan = _plan(data, ctx)
    assert _allowed(plan)[1:] == [
        {"rank": 2, "kind": "generate", "targets": ["GET /vets"], "required": False},
        {"rank": 3, "kind": "generate", "targets": ["POST /owners/{id}/pets/{petId}/visits"], "required": False},
    ]
    assert [(s.target, s.kind) for s in plan.skipped] == [("GET /owners", "generate")]


def test_backlog_item_that_still_does_not_fit_is_kept_with_reason_budget():
    data = _scenario("10")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["remaining"] = 0.5
    plan = _plan(data, ctx)
    assert [list(r.targets) for r in plan.ranks if r.kind == "generate"] == [["PUT /owners/{id}"]]
    assert [(b.target, b.kind, b.reason) for b in plan.backlog] == [("GET /vets", "generate", "budget")]


def test_backlog_augment_goes_to_its_origin_slot():
    data = _scenario("07")
    ctx = copy.deepcopy(data["context"])
    ctx["backlog"] = [
        {"target": "LegacyService", "kind": "augment", "reason": "budget", "score": 9,
         "first_seen": "2026-12-01T01:00:00+09:00", "attempts": 0, "last_run": "r1", "origin": "drop"},
        {"target": "POST /a", "kind": "augment", "reason": "budget", "score": 1,
         "first_seen": "2026-12-01T01:00:00+09:00", "attempts": 0, "last_run": "r1"},
    ]
    schemas.validate("backlog", ctx["backlog"])
    plan = _plan(data, ctx)
    assert _allowed(plan) == [
        {"rank": 1, "kind": "run-all", "targets": ["suite"], "required": True},
        {"rank": 2, "kind": "augment", "targets": ["LegacyService"], "required": False},
        {"rank": 3, "kind": "augment", "targets": ["PaymentService", "OrderService"], "required": False},
        {"rank": 4, "kind": "augment", "targets": ["POST /a"], "required": False},
    ]


def test_drop_caused_by_deleted_tests_is_restored():
    data = _scenario("07")
    ctx = copy.deepcopy(data["context"])
    ctx["coverage"]["drop_cause"] = "test-deleted"
    ctx["budget"]["estimate"]["restore"] = 0.4
    plan = _plan(data, ctx)
    assert _allowed(plan)[1] == {
        "rank": 2, "kind": "restore", "targets": ["PaymentService", "OrderService"], "required": False,
    }
    assert "augment" not in _kinds(plan)


def test_drop_of_exactly_the_threshold_is_not_a_drop():
    data = _scenario("07")
    ctx = copy.deepcopy(data["context"])
    ctx["baseline_coverage"] = {"branch": 0.88}  # 0.88 - 0.83 = 5pp exactly
    plan = _plan(data, ctx)
    assert _kinds(plan) == ["run-all"]


def test_release_with_fault_injection_on_runs_the_fault_suite():
    data = _scenario("12")
    plan = _plan(data, cfg_over={"gates": {"fault": {"release": "on"}}})
    assert _allowed(plan) == [
        {"rank": 1, "kind": "run-all", "targets": ["suite"], "required": True},
        {"rank": 1, "kind": "fault-suite", "targets": ["postgres"], "required": True},
    ]
    assert "fault-suite" not in plan.forbidden


def test_scheduled_fault_suite_off_by_config():
    data = _scenario("11")
    plan = _plan(data, cfg_over={"gates": {"fault": {"schedule": "off"}}})
    assert _kinds(plan) == ["run-all"]


def test_accepts_loaded_config_object():
    from agentic_bbtg.config.load import LoadedConfig

    data = _scenario("03")
    plan = rules.allowed_actions(data["context"], LoadedConfig(values=_cfg()))
    assert _kinds(plan) == ["run-selected"]


def test_inputs_are_not_modified():
    data = _scenario("17")
    ctx = copy.deepcopy(data["context"])
    cfg = _cfg()
    before = (copy.deepcopy(ctx), copy.deepcopy(cfg))
    rules.allowed_actions(ctx, cfg)
    assert (ctx, cfg) == before
