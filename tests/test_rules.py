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
    # Row 83: the instruction sets this run's scope; the first-adoption targets
    # it displaces are kept in the backlog, in hotspot order, not lost.
    assert [(b.target, b.kind, b.reason) for b in plan.backlog] == [
        ("POST /owners/{id}/pets", "generate", "instruction-scope"),
        ("PUT /owners/{id}", "generate", "instruction-scope"),
        ("GET /owners", "generate", "instruction-scope"),
    ]


def _trusted(kind: str, targets: list[str]) -> dict:
    return {
        "author": "instructor-a", "text": "x",
        "request": {"kind": kind, "targets": targets}, "exceeds_limits": False,
    }


TRUST = {"triggers": {"trust": {"instructors": ["instructor-a"]}}}


@pytest.mark.parametrize("prefix", ["04", "06"])
def test_unrelated_generate_instruction_keeps_new_targets(prefix):
    # Rows 74 and 76 are not scoped by an instruction (only row 83 is).
    data = _scenario(prefix)
    ctx = copy.deepcopy(data["context"])
    ctx["instruction"] = _trusted("generate", ["GET /owners"])
    plan = _plan(data, ctx, TRUST)
    gen = [t for r in plan.ranks if r.kind == "generate" for t in r.targets]
    added = data["context"]["inventory_diff"]["added"]
    assert set(gen) == set(added) | {"GET /owners"}
    assert plan.backlog == []


def test_augment_instruction_keeps_restore_of_a_drop():
    # Row 77: a drop from deleted tests is restored first, instruction or not.
    data = _scenario("07")
    ctx = copy.deepcopy(data["context"])
    ctx["coverage"]["drop_cause"] = "test-deleted"
    ctx["budget"]["estimate"]["restore"] = 0.4
    ctx["instruction"] = _trusted("augment", ["LegacyService"])
    plan = _plan(data, ctx, TRUST)
    assert _allowed(plan) == [
        {"rank": 1, "kind": "run-all", "targets": ["suite"], "required": True},
        {"rank": 2, "kind": "restore", "targets": ["PaymentService", "OrderService"], "required": False},
        {"rank": 3, "kind": "augment", "targets": ["LegacyService"], "required": False},
    ]
    assert plan.backlog == []


def test_augment_instruction_keeps_drop_augments_in_their_slot():
    # The instructed target is also a drop target: it stays in the drop slot.
    data = _scenario("07")
    ctx = copy.deepcopy(data["context"])
    ctx["instruction"] = _trusted("augment", ["OrderService", "LegacyService"])
    plan = _plan(data, ctx, TRUST)
    assert _allowed(plan) == [
        {"rank": 1, "kind": "run-all", "targets": ["suite"], "required": True},
        {"rank": 2, "kind": "augment", "targets": ["PaymentService", "OrderService"], "required": False},
        {"rank": 3, "kind": "augment", "targets": ["LegacyService"], "required": False},
    ]


@pytest.mark.parametrize("prefix", ["08", "09"])
def test_augment_instruction_keeps_gap_augments(prefix):
    # Rows 78 and 79 are not scoped by an instruction either.
    data = _scenario(prefix)
    expected = [list(r["targets"]) for r in data["expected"]["allowed"] if r["kind"] == "augment"]
    ctx = copy.deepcopy(data["context"])
    ctx["instruction"] = _trusted("augment", ["LegacyService"])
    plan = _plan(data, ctx, TRUST)
    aug = [t for r in plan.ranks if r.kind == "augment" for t in r.targets]
    assert set(aug) == set(expected[0]) | {"LegacyService"}
    assert plan.backlog == []


def test_release_run_with_failures_under_the_env_ratio_is_triaged():
    # Line 86 orders triage before the release full run; row 82 only rules out
    # generation and quarantine on failure, not judging.
    data = _scenario("16")
    ctx = copy.deepcopy(data["context"])
    failed = data["context"]["test_results"]["failed_tests"][:2]
    ctx["test_results"] = {"executed": 20, "failed": 2, "failed_tests": failed}
    plan = _plan(data, ctx)
    assert _allowed(plan) == [
        {"rank": 1, "kind": "triage", "targets": failed, "required": True},
        {"rank": 2, "kind": "run-all", "targets": ["suite"], "required": True},
    ]
    assert "triage" not in plan.forbidden
    assert plan.unjudged == []


def test_external_pr_instruction_is_recorded_as_rejected():
    # Row 84 says rejected instructions are recorded; the external signal
    # forbids the action, so the plan carries the record instead.
    data = _scenario("01")
    ctx = copy.deepcopy(data["context"])
    ctx["instruction"] = {
        "author": "outside-contributor", "text": "x",
        "request": {"kind": "generate", "targets": ["GET /x"]}, "exceeds_limits": False,
    }
    plan = _plan(data, ctx)
    assert _kinds(plan) == ["run-existing-sandbox"]
    assert plan.rejected_instruction == rules.RejectedInstruction(
        author="outside-contributor", kind="generate", targets=("GET /x",),
    )


def test_rejected_instruction_is_in_the_plan_record_too():
    data = _scenario("14")
    plan = rules.allowed_actions(_instruction_ctx("someone-else"), _cfg(data["config"]))
    assert plan.rejected_instruction == rules.RejectedInstruction(
        author="someone-else", kind="generate", targets=("POST /owners/{id}/pets",),
    )
    assert rules.allowed_actions(_instruction_ctx(), _cfg(data["config"])).rejected_instruction is None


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
    # README Q9: the pipeline keeps them failed and records cap-reached.
    assert plan.unjudged == ["OrderApiTest#cancelPaidOrder"]


def test_unjudged_lists_only_the_failures_left_out_of_triage():
    data = _scenario("05")
    ctx = copy.deepcopy(data["context"])
    ctx["test_results"] = {
        "executed": 10, "failed": 2,  # 20%, not over the env ratio
        "failed_tests": ["OrderApiTest#cancelPaidOrder", "OrderApiTest#getOrder"],
    }
    ctx["budget"]["remaining"] = 0.5  # one triage at 0.3
    plan = _plan(data, ctx)
    assert _allowed(plan)[0] == {
        "rank": 1, "kind": "triage", "targets": ["OrderApiTest#cancelPaidOrder"], "required": True,
    }
    assert plan.unjudged == ["OrderApiTest#getOrder"]


def test_failures_under_a_zero_cap_are_unjudged():
    data = _scenario("15")
    plan = _plan(data, cfg_over={"budget": {"daily": 0}})
    assert plan.unjudged == list(data["context"]["test_results"]["failed_tests"])


@pytest.mark.parametrize("estimate", [
    {"triage": 0.3},  # generate missing
    {"triage": 0.3, "generate": None},
])
def test_missing_estimate_for_a_paid_kind_fails_loudly(estimate):
    data = _scenario("06")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["estimate"] = estimate
    with pytest.raises(rules.RulesError, match="estimate.*generate"):
        _plan(data, ctx)


def test_missing_triage_estimate_fails_loudly():
    data = _scenario("05")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["estimate"] = {"generate": 0.5}
    with pytest.raises(rules.RulesError, match="estimate.*triage"):
        _plan(data, ctx)


@pytest.mark.parametrize("bad", [-5, -0.01, "nan", "inf", float("nan"), float("inf"), "-inf"])
def test_negative_or_non_finite_estimate_fails_loudly(bad):
    data = _scenario("15")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["estimate"]["triage"] = bad
    with pytest.raises(rules.RulesError, match="estimate"):
        _plan(data, ctx)


@pytest.mark.parametrize("bad", [-1, "nan", float("inf")])
def test_negative_or_non_finite_remaining_fails_loudly(bad):
    data = _scenario("15")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["remaining"] = bad
    with pytest.raises(rules.RulesError, match="remaining"):
        _plan(data, ctx)


def test_estimate_for_a_kind_with_no_candidate_is_not_required():
    data = _scenario("03")  # run-selected only
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["estimate"] = {}
    assert _kinds(_plan(data, ctx)) == ["run-selected"]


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


def test_zero_cap_needs_no_estimates():
    data = _scenario("15")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"].pop("estimate", None)
    plan = _plan(data, ctx, cfg_over={"limits": {"prompts_per_run": 0}})
    assert _kinds(plan) == ["run-selected"]
    assert {b.reason for b in plan.backlog} == {"cap"}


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


def test_deferred_augment_records_its_origin():
    data = _scenario("07")
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["remaining"] = 0
    plan = _plan(data, ctx)
    assert [(b.target, b.kind, b.reason, b.origin) for b in plan.backlog] == [
        ("PaymentService", "augment", "budget", "drop"),
        ("OrderService", "augment", "budget", "drop"),
    ]
    for prefix, origin in (("08", "below-target"), ("09", "input-combo")):
        data = _scenario(prefix)
        ctx = copy.deepcopy(data["context"])
        ctx["budget"]["remaining"] = 0
        plan = _plan(data, ctx)
        assert plan.backlog and {b.origin for b in plan.backlog} == {origin}
    data = _scenario("06")  # generate entries carry no origin
    ctx = copy.deepcopy(data["context"])
    ctx["budget"]["remaining"] = 0
    assert {b.origin for b in _plan(data, ctx).backlog} == {None}


def _as_backlog_json(entries, run_id: str) -> list[dict]:
    out = []
    for n, b in enumerate(entries):
        item = {
            "target": b.target, "kind": b.kind, "reason": b.reason, "score": n + 1,
            "first_seen": "2026-12-17T01:00:00+09:00", "attempts": 0, "last_run": run_id,
        }
        if b.origin is not None:
            item["origin"] = b.origin
        out.append(item)
    schemas.validate("backlog", out)
    return out


def test_deferred_drop_augment_returns_in_the_drop_slot():
    # Night 1: a coverage drop, no budget -> both augments deferred (origin drop).
    # Night 2 (no drop, below 80% with gaps, one older below-target item): the
    # drop items rank ahead of the below-target backlog and the new gaps.
    first = _scenario("07")
    ctx = copy.deepcopy(first["context"])
    ctx["budget"]["remaining"] = 0
    deferred = _plan(first, ctx).backlog
    second = _scenario("08")
    ctx = copy.deepcopy(second["context"])
    older = rules.BacklogEntry("LegacyService", "augment", "budget", "below-target")
    ctx["backlog"] = _as_backlog_json([*deferred, older], "s07")
    plan = _plan(second, ctx)
    assert _allowed(plan) == [
        {"rank": 1, "kind": "run-all", "targets": ["suite"], "required": True},
        {"rank": 2, "kind": "augment", "targets": ["PaymentService", "OrderService"], "required": False},
        {"rank": 3, "kind": "augment", "targets": ["LegacyService"], "required": False},
        {"rank": 4, "kind": "augment", "targets": ["OwnerController", "PetValidator"], "required": False},
    ]
    # Deferred again: each keeps its origin, so it returns to the same slot.
    ctx["budget"]["remaining"] = 0
    again = _plan(second, ctx).backlog
    assert [(b.target, b.origin) for b in again] == [
        ("PaymentService", "drop"), ("OrderService", "drop"),
        ("LegacyService", "below-target"),
        ("OwnerController", "below-target"), ("PetValidator", "below-target"),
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


# Task 15 review fix: the planner needs what the reservation left, and each kept
# augment target's origin (so a target the planner leaves out returns to its slot).

@pytest.mark.parametrize("prefix, over, left", [
    ("17", None, "0"),          # remaining 1.0, two generates at 0.5 kept
    ("15", None, "0.2"),        # 1.0 - triage 0.3 - generate 0.5
    ("06", {"budget": {"per_run": {"schedule": 0.7}}}, "0.2"),  # per-run cap bounds it
    ("06", None, "29"),
    ("15", {"limits": {"prompts_per_run": 0}}, "0"),  # zero cap reserves nothing
])
def test_budget_left_after_the_kept_targets(prefix, over, left):
    from fractions import Fraction
    plan = _plan(_scenario(prefix), cfg_over=over)
    assert plan.budget_left == Fraction(left)


@pytest.mark.parametrize("prefix, origin", [("09", "input-combo"), ("07", "drop")])
def test_kept_augment_targets_carry_their_origin(prefix, origin):
    plan = _plan(_scenario(prefix))
    (aug,) = [r for r in plan.ranks if r.kind == "augment"]
    assert dict(aug.origins) == {t: origin for t in aug.targets}
    assert all(r.origins == () for r in plan.ranks if r.kind != "augment")
