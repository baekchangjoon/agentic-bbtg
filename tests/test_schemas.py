"""Inter-tool data schemas (Task 2).

The spec's own examples (decision record YAML, context-manifest JSON, the full
agentic-bbtg.yaml, the RCA output JSON) live verbatim in
tests/fixtures/spec_examples/ and must validate unchanged. Field lists the
spec gives only as tables (gaps[], backlog, Jira cursor, batch-map) are built
here from those tables. Missing required fields and out-of-enum values must
raise SchemaError.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from agentic_bbtg import schemas
from agentic_bbtg.schemas import SchemaError

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = Path(__file__).resolve().parent / "fixtures" / "spec_examples"
SPEC = ROOT / "docs" / "spec" / "design-r142.md"

ALL_NAMES = [
    "config",
    "decision-record",
    "plan",
    "context",
    "context-manifest",
    "progress-event",
    "gates",
    "cost",
    "backlog",
    "ledger",
    "runner-request",
    "runner-response",
    "template",
    "batch-map",
    "jira-cursor",
    "rca-input",
    "rca-output",
    "input-matrix",
    "bbtg-run",
    "slots",
    "guard-calls",
    "declarative-policy",
]

TRIGGERS = ["pr", "schedule", "release_tag", "manual"]
REQUESTERS = ["member", "bot", "external", "instructor"]
KINDS = [
    "action-select",
    "generate",
    "augment",
    "failure-triage",
    "quarantine",
    "regenerate",
    "delete",
    "bug-report",
    "coverage-exception",
    "confirm-request",
    "guardrail-block",
    "cap-reached",
    "config-change",
]
APPROVALS = ["auto", "pr", "draft", "human-approved", "human-rejected"]


def _yaml(name: str):
    return yaml.safe_load((EXAMPLES / name).read_text(encoding="utf-8"))


def _json(name: str):
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def _raises(name: str, obj, path: str) -> SchemaError:
    with pytest.raises(SchemaError) as info:
        schemas.validate(name, obj)
    err = info.value
    assert err.name == name
    assert err.path == path, (err.path, err.message)
    assert err.message
    return err


# --------------------------------------------------------------------------
# Loading and the schema files themselves
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ALL_NAMES)
def test_schema_is_valid_draft_2020_12(name):
    schema = schemas.load(name)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == f"urn:agentic-bbtg:schema:{name}"
    Draft202012Validator.check_schema(schema)


def test_exactly_the_planned_schema_files_ship():
    from importlib import resources

    shipped = sorted(
        p.name[: -len(".json")]
        for p in (resources.files("agentic_bbtg") / "schemas").iterdir()
        if p.name.endswith(".json")
    )
    assert shipped == sorted(ALL_NAMES)


def test_load_returns_independent_copy():
    first = schemas.load("backlog")
    first["items"] = "mutated"
    assert schemas.load("backlog")["items"] != "mutated"


@pytest.mark.parametrize("bad", ["nope", "../config", "config.json", "", ["config"], None])
def test_unknown_schema_name_rejected(bad):
    with pytest.raises(KeyError):
        schemas.load(bad)
    with pytest.raises(KeyError):
        schemas.validate(bad, {})


def test_schemas_load_from_installed_package_not_cwd(tmp_path):
    code = (
        "from agentic_bbtg import schemas; "
        "schemas.validate('progress-event', {'commit_sha': 'a1', 'step': 's', "
        "'target': '', 'status': 'done', 'at': '2026-12-18T00:00:00Z'}); print('ok')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def test_schema_error_fields_and_text():
    err = _raises("decision-record", {**_yaml("decision-record.yaml"), "kind": "foo"}, "/kind")
    assert isinstance(err, ValueError)
    text = str(err)
    assert "decision-record" in text and "/kind" in text and "foo" in text


def test_shared_enums_are_identical_across_schemas():
    dr = schemas.load("decision-record")["properties"]
    assert dr["trigger"]["enum"] == TRIGGERS
    assert dr["requester"]["enum"] == REQUESTERS
    assert dr["kind"]["enum"] == KINDS
    assert dr["approval"]["enum"] == APPROVALS
    assert dr["confidence"]["enum"] == ["high", "medium", "low"]
    ctx = schemas.load("context")
    assert ctx["properties"]["trigger"]["enum"] == TRIGGERS
    assert ctx["properties"]["requester"]["enum"] == REQUESTERS
    pe = schemas.load("progress-event")
    cfg = schemas.load("config")
    assert cfg["$defs"]["trigger"]["enum"] == TRIGGERS
    assert cfg["$defs"]["requester"]["enum"] == REQUESTERS
    assert pe["properties"]["status"]["enum"]  # defined, non-empty
    assert schemas.load("cost")["properties"]["trigger"]["enum"] == TRIGGERS
    gate_names = schemas.load("gates")["properties"]["targets"]["items"]["properties"]["gates"]["items"]["properties"]["name"]["enum"]
    assert schemas.load("template")["properties"]["gates"]["items"]["enum"] == gate_names
    evidence = dr["evidence"]["items"]["enum"]
    rca = schemas.load("rca-output")["properties"]["basis"]["items"]["properties"]
    assert rca["evidence"]["enum"] == evidence


def _patterns(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "pattern" and isinstance(value, str):
                yield value
            else:
                yield from _patterns(value)
    elif isinstance(node, list):
        for value in node:
            yield from _patterns(value)


def test_timestamp_pattern_is_identical_across_schemas():
    stamps = {
        pat
        for name in ALL_NAMES
        for pat in _patterns(schemas.load(name))
        if pat.startswith("^\\d{4}-\\d{2}-\\d{2}T")
    }
    assert len(stamps) == 1, stamps


# The repository is public, so the spec copy (docs/spec/, git-ignored) and the
# fixtures differ in deployment-specific values: the fixtures carry
# placeholders. Both sides are normalised with the same rules before the
# comparison, so the private values never have to appear in this repository.
#   any https://<site>.atlassian.net      -> https://example.atlassian.net
#   the value of `project_key:`           -> PROJ
#   `jira_groups: [jira-users-<x>]  # ...` -> `jira_groups: [jira-users-example]   # 예시 그룹`
PLACEHOLDERS = [
    (re.compile(r"https://[A-Za-z0-9-]+\.atlassian\.net"), "https://example.atlassian.net"),
    (re.compile(r"^(\s*project_key:)[ \t]*\S+[ \t]*", re.M), r"\1 PROJ "),
    (
        re.compile(r"^(\s*jira_groups:)[ \t]*\[jira-users-[^\]\n]*\][^\n]*$", re.M),
        r"\1 [jira-users-example]   # 예시 그룹",
    ),
]


def _placeholders(text: str) -> str:
    for pattern, replacement in PLACEHOLDERS:
        text = pattern.sub(replacement, text)
    return text


def test_placeholder_rules_reach_the_scrubbed_fixture_lines():
    text = (EXAMPLES / "agentic-bbtg.yaml").read_text(encoding="utf-8")
    normalised = _placeholders(text)
    assert "https://example.atlassian.net" in normalised
    assert re.search(r"^\s*project_key: PROJ # ", normalised, re.M)
    assert re.search(r"^\s*jira_groups: \[jira-users-example\]   # 예시 그룹$", normalised, re.M)


@pytest.mark.skipif(
    not SPEC.is_file(),
    reason="docs/spec/design-r142.md is git-ignored and absent from public checkouts",
)
def test_spec_example_fixtures_are_copies_up_to_placeholders():
    spec = _placeholders(SPEC.read_text(encoding="utf-8"))
    for path in EXAMPLES.iterdir():
        assert _placeholders(path.read_text(encoding="utf-8")) in spec, path.name


# --------------------------------------------------------------------------
# decision-record (spec '판단 기록')
# --------------------------------------------------------------------------


def test_decision_record_spec_example_passes():
    record = _yaml("decision-record.yaml")
    # PyYAML turns created_at into a datetime; validate must accept that.
    assert isinstance(record["created_at"], dt.datetime)
    schemas.validate("decision-record", record)


def test_decision_record_validate_does_not_mutate_input():
    record = _yaml("decision-record.yaml")
    before = copy.deepcopy(record)
    schemas.validate("decision-record", record)
    assert record == before


def test_decision_record_naive_timestamp_rejected():
    record = _yaml("decision-record.yaml")
    record["created_at"] = dt.datetime(2026, 12, 17, 21, 40)
    _raises("decision-record", record, "/created_at")


@pytest.mark.parametrize(
    "field",
    ["decision_id", "run_id", "trigger", "requester", "repo", "commit", "kind",
     "result", "confidence", "approval", "created_at"],
)
def test_decision_record_missing_required_field(field):
    record = _yaml("decision-record.yaml")
    del record[field]
    _raises("decision-record", record, "")


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", "foo"),
        ("confidence", "very-high"),
        ("trigger", "push"),
        ("requester", "stranger"),
        ("approval", "yes"),
    ],
)
def test_decision_record_out_of_enum(field, value):
    record = _yaml("decision-record.yaml")
    record[field] = value
    _raises("decision-record", record, f"/{field}")


@pytest.mark.parametrize("kind", KINDS)
def test_decision_record_all_kinds_accepted(kind):
    record = _yaml("decision-record.yaml")
    record["kind"] = kind
    schemas.validate("decision-record", record)


@pytest.mark.parametrize("approval", APPROVALS)
def test_decision_record_all_approvals_accepted(approval):
    record = _yaml("decision-record.yaml")
    record["approval"] = approval
    schemas.validate("decision-record", record)


def test_decision_record_nested_enums():
    record = _yaml("decision-record.yaml")
    record["evidence"] = ["E1", "E9"]
    _raises("decision-record", record, "/evidence/1")
    record = _yaml("decision-record.yaml")
    record["context_cache"] = {"test-env": "stale"}
    _raises("decision-record", record, "/context_cache/test-env")


def test_decision_record_confirmed_by_needs_account_role_time():
    record = _yaml("decision-record.yaml")
    record["confirmed_by"] = {
        "account": "baekchangjoon",
        "role": "author",
        "at": "2026-12-18T01:00:00+09:00",
        "source": "github",
        "comment_id": "123",
    }
    schemas.validate("decision-record", record)
    record["confirmed_by"]["role"] = "boss"
    _raises("decision-record", record, "/confirmed_by/role")
    record["confirmed_by"] = {"account": "baekchangjoon"}
    _raises("decision-record", record, "/confirmed_by")


def test_decision_record_unknown_field_rejected():
    record = _yaml("decision-record.yaml")
    record["confidance"] = "high"
    _raises("decision-record", record, "")


# --------------------------------------------------------------------------
# context-manifest (spec '맥락 manifest')
# --------------------------------------------------------------------------


def test_context_manifest_spec_example_passes():
    schemas.validate("context-manifest", _json("context-manifest.json"))


@pytest.mark.parametrize(
    "field", ["producer", "path", "inputs", "inputs_digest", "created_at", "run_id"]
)
def test_context_manifest_item_missing_field(field):
    manifest = _json("context-manifest.json")
    del manifest["items"]["batch-map"][field]
    _raises("context-manifest", manifest, "/items/batch-map")


def test_context_manifest_digest_must_be_sha256():
    manifest = _json("context-manifest.json")
    manifest["items"]["batch-map"]["inputs_digest"] = "md5:abc"
    _raises("context-manifest", manifest, "/items/batch-map/inputs_digest")


def test_context_manifest_missing_items():
    manifest = _json("context-manifest.json")
    del manifest["items"]
    _raises("context-manifest", manifest, "")


# --------------------------------------------------------------------------
# context.json and its gaps[] (spec '중간 산출물과 시각화', '핵심 데이터 계약 초안')
# --------------------------------------------------------------------------

GAP_BRANCH = {
    "kind": "branch",
    "target": "com.example.order.OrderService",
    "detail": "OrderService.java:142 if(paid) false-branch",
    "rank": 3,
    "reason": "",
}
GAP_COMBO = {
    "kind": "input_combo",
    "target": "POST /orders",
    "detail": {"quantity": "boundary", "couponCode": "missing"},
    "rank": 1,
    "reason": "",
}
GAP_PAIR = {
    "kind": "pairwise",
    "target": "order-events",
    "detail": ["key", "header.type"],
    "rank": None,
    "reason": "unreachable from black-box input",
}


def _context(**overrides):
    ctx = {
        "run_id": "r0142",
        "commit_sha": "3f2a9c1",
        "trigger": "pr",
        "requester": "member",
        "changed_files": ["order-service/src/main/java/OrderService.java"],
        "baseline_coverage": {"branch": 0.74},
        "hotspot": [{"target": "com.example.order.OrderService", "rank": 3}],
        "tia": {"selected": ["OrderApiTest#cancelPaidOrder"], "run_all_modules": []},
        "gaps": [GAP_BRANCH, GAP_COMBO, GAP_PAIR],
    }
    ctx.update(overrides)
    return ctx


def test_context_with_gaps_passes():
    schemas.validate("context", _context())


@pytest.mark.parametrize("gap", [GAP_BRANCH, GAP_COMBO, GAP_PAIR])
@pytest.mark.parametrize("field", ["kind", "target", "detail", "rank", "reason"])
def test_context_gap_missing_field(gap, field):
    bad = dict(gap)
    del bad[field]
    _raises("context", _context(gaps=[bad]), "/gaps/0")


def test_context_gap_kind_out_of_enum():
    _raises("context", _context(gaps=[{**GAP_BRANCH, "kind": "foo"}]), "/gaps/0/kind")


def test_context_trigger_and_requester_enums():
    _raises("context", _context(trigger="push"), "/trigger")
    _raises("context", _context(requester="stranger"), "/requester")


def test_context_requires_gaps():
    ctx = _context()
    del ctx["gaps"]
    _raises("context", ctx, "")


# --------------------------------------------------------------------------
# backlog.json
# --------------------------------------------------------------------------

BACKLOG_ITEM = {
    "target": "POST /orders/{id}/cancel",
    "kind": "generate",
    "reason": "budget",
    "score": 0.82,
    "first_seen": "2026-12-17T21:40:00+09:00",
    "attempts": 1,
    "last_run": "r0142",
}


def test_backlog_item_passes():
    schemas.validate("backlog", [BACKLOG_ITEM])
    schemas.validate("backlog", [])


@pytest.mark.parametrize("reason", ["budget", "cap", "failed", "instruction-scope",
                                    "planner-scope"])
def test_backlog_reasons_accepted(reason):
    # instruction-scope (Task 14 fix): first-adoption targets left out because
    # an accepted instruction set this run's scope (row 83).
    # planner-scope (Task 15 fix): targets of an optional action the planner's
    # limit left out of this run.
    schemas.validate("backlog", [{**BACKLOG_ITEM, "reason": reason}])


def test_backlog_reason_out_of_enum():
    _raises("backlog", [{**BACKLOG_ITEM, "reason": "bored"}], "/0/reason")


@pytest.mark.parametrize("origin", ["drop", "below-target", "input-combo"])
def test_backlog_augment_origin_accepted(origin):
    # Optional: which augment slot a deferred augment goes back to (Task 14).
    schemas.validate("backlog", [{**BACKLOG_ITEM, "kind": "augment", "origin": origin}])


def test_backlog_origin_out_of_enum():
    _raises("backlog", [{**BACKLOG_ITEM, "origin": "elsewhere"}], "/0/origin")


@pytest.mark.parametrize("field", list(BACKLOG_ITEM))
def test_backlog_item_missing_field(field):
    bad = dict(BACKLOG_ITEM)
    del bad[field]
    _raises("backlog", [bad], "/0")


# --------------------------------------------------------------------------
# jira-cursor and batch-map
# --------------------------------------------------------------------------

JIRA_CURSOR = {
    "site": "example.atlassian.net",
    "project_key": "PROJ",
    "last_comment_id": "10042",
    "last_seen_at": "2026-12-18T04:55:00Z",
    "processed_ids": ["10040", "10041", "10042"],
}


def test_jira_cursor_passes():
    schemas.validate("jira-cursor", JIRA_CURSOR)


def test_jira_cursor_first_poll_has_no_last_comment():
    schemas.validate(
        "jira-cursor",
        {**JIRA_CURSOR, "last_comment_id": None, "last_seen_at": None, "processed_ids": []},
    )


@pytest.mark.parametrize("field", list(JIRA_CURSOR))
def test_jira_cursor_missing_field(field):
    bad = dict(JIRA_CURSOR)
    del bad[field]
    _raises("jira-cursor", bad, "")


BATCH_MAP_ITEM = {
    "tid": "t-7f3a",
    "test_id": "SettlementJobTest#settlesDailyOrders",
    "job_name": "dailySettlementJob",
    "exec_file": "batch-t-7f3a.exec",
    "runs": 2,
}


def test_batch_map_item_passes():
    schemas.validate("batch-map", [BATCH_MAP_ITEM])


@pytest.mark.parametrize("field", list(BATCH_MAP_ITEM))
def test_batch_map_item_missing_field(field):
    bad = dict(BATCH_MAP_ITEM)
    del bad[field]
    _raises("batch-map", [bad], "/0")


def test_batch_map_exec_file_has_batch_exec_shape():
    # Shape only; code must check exec_file == f"batch-{tid}.exec".
    _raises("batch-map", [{**BATCH_MAP_ITEM, "exec_file": "t-7f3a.exec"}], "/0/exec_file")
    _raises("batch-map", [{**BATCH_MAP_ITEM, "runs": 0}], "/0/runs")


# --------------------------------------------------------------------------
# config (spec '설정 파일' + '0단계 PoC 반영')
# --------------------------------------------------------------------------


def test_config_spec_example_passes_verbatim():
    cfg = _yaml("agentic-bbtg.yaml")
    schemas.validate("config", cfg)
    assert cfg["budget"]["ledger"]["write"] == "per_run_ref"
    assert cfg["budget"]["ledger"]["push_retries"] == 20


def test_config_partial_layer_passes():
    schemas.validate("config", {})
    schemas.validate("config", {"budget": {"per_run": {"pr": 2}}})


@pytest.mark.parametrize("value", ["off", False, "package", "module"])
def test_config_uncovered_change_fallback_values(value):
    # YAML 1.1 reads a bare `off` as false, so both spellings mean off.
    schemas.validate("config", {"tia": {"uncovered_change_fallback": value}})


@pytest.mark.parametrize(
    "path,cfg",
    [
        ("/runtime/default", {"runtime": {"default": "gpt"}}),
        ("/runtime/fallback", {"runtime": {"fallback": "gpt"}}),
        ("/approval/generate", {"approval": {"generate": "maybe"}}),
        ("/approval/bug_report", {"approval": {"bug_report": "pr"}}),
        ("/budget/ledger/write", {"budget": {"ledger": {"write": "shared"}}}),
        ("/budget/ledger/push_retries", {"budget": {"ledger": {"push_retries": 0}}}),
        ("/budget/per_run/pr", {"budget": {"per_run": {"pr": -1}}}),
        ("/tia/uncovered_change_fallback", {"tia": {"uncovered_change_fallback": "repo"}}),
        ("/context/refresh", {"context": {"refresh": "sometimes"}}),
        ("/context/store", {"context": {"store": "ftp"}}),
        ("/records/store", {"records": {"store": "db"}}),
        ("/jira/auth_type", {"jira": {"auth_type": "oauth"}}),
        ("/limits/env_failure_ratio", {"limits": {"env_failure_ratio": 1.5}}),
        ("/limits/prompts_per_run", {"limits": {"prompts_per_run": "40"}}),
        ("/gates/mutation/pr", {"gates": {"mutation": {"pr": "maybe"}}}),
        ("/triage/allow_author_requesters/0", {"triage": {"allow_author_requesters": ["anyone"]}}),
        ("/context/writers/0", {"context": {"writers": ["nightly"]}}),
        ("", {"budgett": {}}),
        ("/budget", {"budget": {"per_runn": {}}}),
    ],
)
def test_config_invalid_values_rejected(path, cfg):
    _raises("config", cfg, path)


# --------------------------------------------------------------------------
# rca-output (spec example) and rca-input
# --------------------------------------------------------------------------


def test_rca_output_spec_example_passes():
    schemas.validate("rca-output", _json("rca-output.json"))


def test_rca_output_needs_basis():
    out = _json("rca-output.json")
    out["basis"] = []
    _raises("rca-output", out, "/basis")
    out = _json("rca-output.json")
    out["basis"][0]["evidence"] = "E9"
    _raises("rca-output", out, "/basis/0/evidence")


def test_rca_output_enums_and_ranges():
    _raises("rca-output", {**_json("rca-output.json"), "suspect": "nobody"}, "/suspect")
    _raises("rca-output", {**_json("rca-output.json"), "llm_confidence": 1.2}, "/llm_confidence")


RCA_INPUT = {
    "test_id": "OrderApiTest#cancelPaidOrder",
    "assertion": "$.status",
    "test_expected": "CANCELLED",
    "actual": "REFUND_PENDING",
    "stack_trace": "org.opentest4j.AssertionFailedError: ...",
    "changed_lines": [
        {"file": "OrderService.java", "line": 142, "diff": "+ status = REFUND_PENDING;", "blame": "a1b2c3d"}
    ],
    "base_result": "pass",
    "contract_diff": "",
    "assertion_source": "observed",
    "co_failures": [{"test_id": "OrderApiTest#cancelUnpaidOrder", "status": "pass"}],
    "pr_description": "결제 완료 주문을 취소하면 REFUND_PENDING으로 바꾼다",
}


def test_rca_input_passes():
    schemas.validate("rca-input", RCA_INPUT)


def test_rca_input_enums_and_required():
    _raises("rca-input", {**RCA_INPUT, "assertion_source": "guess"}, "/assertion_source")
    _raises("rca-input", {**RCA_INPUT, "base_result": "maybe"}, "/base_result")
    bad = dict(RCA_INPUT)
    del bad["actual"]
    _raises("rca-input", bad, "")


# --------------------------------------------------------------------------
# Schemas with no spec field list (minimal, from the plan's Interfaces lines)
# --------------------------------------------------------------------------

PROGRESS = {
    "commit_sha": "3f2a9c1",
    "step": "generate",
    "target": "POST /orders",
    "status": "done",
    "at": "2026-12-18T07:00:00Z",
}


def test_progress_event():
    schemas.validate("progress-event", PROGRESS)
    _raises("progress-event", {**PROGRESS, "status": "half"}, "/status")
    bad = dict(PROGRESS)
    del bad["commit_sha"]
    _raises("progress-event", bad, "")


RESERVATION = {
    "id": "r0142-0001",
    "run_id": "r0142",
    "unit": "credits",
    "amount": 3.0,
    "scope": ["per_run", "daily", "monthly"],
    "created_at": "2026-12-18T07:00:00Z",
    "expires_at": "2026-12-18T08:00:00Z",
    "settled_amount": None,
}


def test_ledger():
    ledger = {"schema_version": 1, "run_id": "r0142", "reservations": [RESERVATION]}
    schemas.validate("ledger", ledger)
    settled = {**RESERVATION, "settled_amount": 2.4}
    schemas.validate("ledger", {**ledger, "reservations": [settled]})
    _raises("ledger", {**ledger, "reservations": [{**RESERVATION, "unit": "yen"}]}, "/reservations/0/unit")
    _raises("ledger", {**ledger, "reservations": [{**RESERVATION, "scope": ["weekly"]}]}, "/reservations/0/scope/0")
    _raises("ledger", {**ledger, "reservations": [{**RESERVATION, "amount": -1}]}, "/reservations/0/amount")
    bad = dict(RESERVATION)
    del bad["expires_at"]
    _raises("ledger", {**ledger, "reservations": [bad]}, "/reservations/0")


RUNNER_REQUEST = {
    "task_kind": "fill-slots",
    "schema_name": "rca-output",
    "instructions": "Fill the input matrix for POST /orders.",
    "inputs": {"endpoint": "POST /orders"},
    "snapshot_dir": None,
    "limits": {"read_requests_per_prompt": 30, "prompt_timeout_sec": 600},
}


def test_runner_request():
    schemas.validate("runner-request", RUNNER_REQUEST)
    _raises("runner-request", {**RUNNER_REQUEST, "schema_name": "../config"}, "/schema_name")
    bad = dict(RUNNER_REQUEST)
    del bad["instructions"]
    _raises("runner-request", bad, "")


RUNNER_RESPONSE = {
    "text": "{\"ok\": true}",
    "usage": {"credits": None, "input_tokens": 1200, "output_tokens": 300, "seconds": 4.2},
    "read_requests": 3,
    "denied_requests": [{"kind": "write", "target": "/snapshot/pom.xml", "reason": "write denied"}],
    "cancelled": False,
}


def test_runner_response():
    schemas.validate("runner-response", RUNNER_RESPONSE)
    _raises(
        "runner-response",
        {**RUNNER_RESPONSE, "usage": {**RUNNER_RESPONSE["usage"], "seconds": None}},
        "/usage/seconds",
    )
    _raises("runner-response", {**RUNNER_RESPONSE, "read_requests": -1}, "/read_requests")
    _raises(
        "runner-response",
        {**RUNNER_RESPONSE, "denied_requests": [{"kind": "write", "why": "typo"}]},
        "/denied_requests/0",
    )


PLAN = {
    "run_id": "r0142",
    "actions": [
        {"rank": 2, "kind": "failure-triage", "targets": ["OrderApiTest#cancelPaidOrder"], "required": True},
        {"rank": 4, "kind": "generate", "targets": ["POST /orders"], "required": False, "limit": 1},
    ],
    "backlog": [{"target": "POST /refunds", "kind": "generate", "reason": "budget"}],
    "rationale": "hotspot order first",
}


def test_plan():
    schemas.validate("plan", PLAN)
    _raises("plan", {**PLAN, "actions": [{**PLAN["actions"][0], "rank": 0}]}, "/actions/0/rank")
    _raises("plan", {**PLAN, "backlog": [{**PLAN["backlog"][0], "reason": "x"}]}, "/backlog/0/reason")
    schemas.validate("plan", {**PLAN, "backlog": [{**PLAN["backlog"][0], "reason": "instruction-scope"}]})
    schemas.validate("plan", {**PLAN, "backlog": [{**PLAN["backlog"][0], "reason": "planner-scope"}]})
    schemas.validate("plan", {**PLAN, "backlog": [{**PLAN["backlog"][0], "kind": "augment",
                                                   "reason": "planner-scope", "origin": "input-combo"}]})
    schemas.validate("plan", {**PLAN, "backlog": [{**PLAN["backlog"][0], "kind": "augment", "origin": "drop"}]})
    _raises("plan", {**PLAN, "backlog": [{**PLAN["backlog"][0], "origin": "x"}]}, "/backlog/0/origin")


GATES = {
    "run_id": "r0142",
    "targets": [
        {
            "target": "POST /orders",
            "attempt": 1,
            "passed": False,
            "gates": [
                {"name": "paths", "status": "pass"},
                {"name": "static", "status": "pass", "detail": {"engine": "builtin"}},
                {"name": "compile", "status": "fail", "detail": "cannot find symbol"},
                {"name": "mutation", "status": "skipped"},
            ],
        }
    ],
}


def test_gates():
    schemas.validate("gates", GATES)
    bad = copy.deepcopy(GATES)
    bad["targets"][0]["gates"][0]["status"] = "ok"
    _raises("gates", bad, "/targets/0/gates/0/status")
    bad = copy.deepcopy(GATES)
    bad["targets"][0]["gates"][0]["name"] = "vibes"
    _raises("gates", bad, "/targets/0/gates/0/name")


COST = {
    "run_id": "r0142",
    "trigger": "pr",
    "totals": {"usd": 0.41, "credits": 3.2, "prompts": 5, "read_requests": 40, "seconds": 310},
    "caps": {"usd": 5, "credits": 50, "prompts": 40, "read_requests": 300, "seconds": 1800},
    "cap_reached": None,
    "context_seconds": {"batch-map": 1.2},
}


def test_cost():
    schemas.validate("cost", COST)
    schemas.validate("cost", {**COST, "cap_reached": "credits"})
    _raises("cost", {**COST, "cap_reached": "patience"}, "/cap_reached")
    _raises("cost", {**COST, "totals": {**COST["totals"], "dollars": 1}}, "/totals")


TEMPLATE = {
    "kind": "rest",
    "version": "1.0.0",
    "slots": [
        {"name": "request", "type": "object", "required": True},
        {"name": "expected_status", "type": "integer", "required": True},
    ],
    "setup": ["setup.sql.mustache", "wiremock-stubs.mustache"],
    "teardown": ["teardown.sql.mustache"],
    "isolation_key": "RUN_ID",
    "parallel": True,
    "coverage_link": "pjacoco-restassured",
    "gates": ["paths", "static", "compile", "template", "green", "coverage"],
    "requires": ["db"],
}


def test_template():
    schemas.validate("template", TEMPLATE)
    _raises("template", {**TEMPLATE, "slots": [{"name": "x", "type": "blob", "required": True}]}, "/slots/0/type")
    bad = dict(TEMPLATE)
    del bad["isolation_key"]
    _raises("template", bad, "")
    _raises("template", {**TEMPLATE, "requires": ["gpu"]}, "/requires/0")



# --------------------------------------------------------------------------
# input-matrix (spec '중간 산출물과 시각화'; extracted by the orchestrator)
# --------------------------------------------------------------------------

INPUT_MATRIX = {
    "run_id": "r0142",
    "commit_sha": "9f1c2ab",
    "entries": [
        {
            "kind": "api",
            "test_id": "OrderApiTest#createOrder_boundaryQty",
            "target": "POST /orders",
            "params": {"qty": "boundary", "couponCode": "missing", "customerId": "normal"},
        },
        {
            "kind": "message",
            "test_id": "SettlementListenerTest#rejectsUnknownCurrency",
            "target": "settlement-events",
            "destination": {"type": "topic", "name": "settlement-events"},
            "key": "normal",
            "headers": {"correlationId": "normal", "x-retry": "missing"},
            "payload": {"currency": "invalid", "amount": "boundary"},
        },
        {
            "kind": "batch",
            "test_id": "SettlementJobTest#emptyDate",
            "target": "settlementJob",
            "job_params": {"runDate": "missing"},
        },
        {
            "kind": "fault",
            "test_id": "OrderFaultTest#dbLatency",
            "target": "POST /orders",
            "proxy": "postgres",
            "toxic": "latency",
        },
    ],
}


def test_input_matrix_passes():
    schemas.validate("input-matrix", INPUT_MATRIX)
    schemas.validate("input-matrix", {**INPUT_MATRIX, "entries": []})


def _matrix_with(entry):
    return {**INPUT_MATRIX, "entries": [entry]}


def test_input_matrix_value_class_enum():
    api = INPUT_MATRIX["entries"][0]
    _raises("input-matrix", _matrix_with({**api, "params": {"qty": "weird"}}), "/entries/0/params/qty")
    msg = INPUT_MATRIX["entries"][1]
    _raises("input-matrix", _matrix_with({**msg, "payload": {"amount": "huge"}}), "/entries/0/payload/amount")
    _raises("input-matrix", _matrix_with({**msg, "key": "x"}), "/entries/0/key")
    batch = INPUT_MATRIX["entries"][2]
    _raises("input-matrix", _matrix_with({**batch, "job_params": {"runDate": "x"}}), "/entries/0/job_params/runDate")


def test_input_matrix_unknown_kind_and_kind_specific_fields():
    api, msg, batch, fault = INPUT_MATRIX["entries"]
    _raises("input-matrix", _matrix_with({**api, "kind": "grpc"}), "/entries/0/kind")
    # a field of another kind is not accepted
    _raises("input-matrix", _matrix_with({**api, "toxic": "latency"}), "/entries/0")
    _raises("input-matrix", _matrix_with({**fault, "toxic": "explode"}), "/entries/0/toxic")
    _raises(
        "input-matrix",
        _matrix_with({**msg, "destination": {"type": "exchange", "name": "x"}}),
        "/entries/0/destination/type",
    )


@pytest.mark.parametrize(
    "index,field",
    [(0, "params"), (1, "destination"), (2, "job_params"), (3, "proxy"), (3, "toxic"), (0, "test_id"), (1, "target")],
)
def test_input_matrix_required_fields(index, field):
    entry = dict(INPUT_MATRIX["entries"][index])
    del entry[field]
    _raises("input-matrix", _matrix_with(entry), "/entries/0")


def test_input_matrix_top_level_required():
    bad = dict(INPUT_MATRIX)
    del bad["entries"]
    _raises("input-matrix", bad, "")
