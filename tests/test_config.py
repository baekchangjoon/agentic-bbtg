"""Layered configuration (Task 3).

Layers, later wins: defaults < org policy < repo file < env < args. The org
policy sets the limits; the repo file, env and args may only make a value
stricter than default+org, per the strictness table in config/load.py. Keys
outside that table, unknown keys and looser values are ignored and returned
as ConfigChange records. The repo file is read from the default branch, never
from the PR head.
"""

from __future__ import annotations

import fnmatch
import subprocess
from pathlib import Path

import re

import pytest
import yaml

from agentic_bbtg import schemas
from agentic_bbtg.config import load as config_load
from agentic_bbtg.config.load import (
    ConfigChange,
    ConfigError,
    LoadedConfig,
    cap_key,
    load_config,
    load_defaults,
)
from agentic_bbtg.schemas import SchemaError

REPO_FILE = "agentic-bbtg.yaml"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _make_repo(tmp_path: Path, repo_cfg: dict | str | None) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    (root / "README").write_text("x\n")
    if repo_cfg is not None:
        text = repo_cfg if isinstance(repo_cfg, str) else yaml.safe_dump(repo_cfg)
        (root / REPO_FILE).write_text(text)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _org(tmp_path: Path, policy: dict) -> Path:
    path = tmp_path / "org-policy.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(policy))
    return path


def _load(tmp_path, *, org=None, repo=None, env=None, args=None, pr_head=None):
    return load_config(
        org_policy=_org(tmp_path, org or {}),
        repo_root=_make_repo(tmp_path, repo),
        default_branch="main",
        env=env or {},
        args=args or {},
        pr_head=pr_head,
    )


def _ignored(cfg: LoadedConfig, key: str) -> list[ConfigChange]:
    return [c for c in cfg.changes if c.key == key and c.action == "ignored"]


def _applied(cfg: LoadedConfig, key: str) -> list[ConfigChange]:
    return [c for c in cfg.changes if c.key == key and c.action == "applied"]


# --- defaults -------------------------------------------------------------


def test_defaults_validate_against_config_schema():
    schemas.validate("config", load_defaults())


def test_defaults_use_example_values_only():
    d = load_defaults()
    assert d["jira"]["project_key"] == "PROJ"
    assert d["triage"]["confirmers"]["jira_groups"] == ["jira-users-example"]
    assert d["triage"]["confirmers"]["github_users"] == []


def _leaves(obj, prefix=()):
    if isinstance(obj, dict) and obj:
        for k, v in obj.items():
            yield from _leaves(v, prefix + (k,))
    else:
        yield ".".join(prefix)


def test_every_strictness_rule_has_a_default():
    leaves = list(_leaves(load_defaults()))
    for pattern in config_load.STRICTNESS:
        assert any(fnmatch.fnmatchcase(leaf, pattern) for leaf in leaves), pattern


def test_no_org_no_repo_gives_defaults(tmp_path):
    cfg = _load(tmp_path)
    assert cfg.values == load_defaults()
    assert cfg.changes == []


# --- precedence -----------------------------------------------------------


def test_precedence_default_org_repo_env_args(tmp_path):
    cfg = _load(
        tmp_path,
        org={"budget": {"daily": 40, "monthly": 700}, "limits": {"prompts_per_run": 30}},
        repo={"budget": {"daily": 30, "monthly": 600}, "limits": {"prompts_per_run": 20}},
        env={
            "AGENTIC_BBTG__BUDGET__DAILY": "20",
            "AGENTIC_BBTG__BUDGET__MONTHLY": "500",
            "PATH": "/usr/bin",
        },
        args={"budget.daily": 10},
    )
    v = cfg.values
    assert v["budget"]["daily"] == 10  # args
    assert v["budget"]["monthly"] == 500  # env
    assert v["limits"]["prompts_per_run"] == 20  # repo
    assert v["limits"]["read_requests_per_run"] == 300  # default
    assert [c.layer for c in _applied(cfg, "budget.daily")] == ["repo", "env", "args"]


def test_later_layer_wins_within_org_limit(tmp_path):
    # env may be looser than the repo file, as long as it stays within org policy.
    cfg = _load(
        tmp_path,
        org={"budget": {"daily": 40}},
        repo={"budget": {"daily": 10}},
        env={"AGENTIC_BBTG__BUDGET__DAILY": "35"},
    )
    assert cfg.values["budget"]["daily"] == 35


def test_later_layer_may_restore_policy_value(tmp_path):
    # A later layer that sets the policy value back over a stricter earlier
    # layer is applied and recorded, not dropped.
    cfg = _load(
        tmp_path,
        repo={"budget": {"daily": 10}},
        env={"AGENTIC_BBTG__BUDGET__DAILY": "50"},
    )
    assert cfg.values["budget"]["daily"] == 50
    (change,) = [c for c in _applied(cfg, "budget.daily") if c.layer == "env"]
    assert change.value == 50
    assert change.policy == 50


def test_args_may_restore_policy_value(tmp_path):
    cfg = _load(
        tmp_path,
        repo={"budget": {"daily": 10}},
        args={"budget.daily": 50},
    )
    assert cfg.values["budget"]["daily"] == 50
    assert [c.layer for c in _applied(cfg, "budget.daily")] == ["repo", "args"]


def test_value_equal_to_current_value_is_not_recorded(tmp_path):
    cfg = _load(
        tmp_path,
        repo={"budget": {"daily": 10}},
        env={"AGENTIC_BBTG__BUDGET__DAILY": "10"},
    )
    assert cfg.values["budget"]["daily"] == 10
    assert [c.layer for c in cfg.changes] == ["repo"]


def test_org_policy_may_loosen_defaults(tmp_path):
    cfg = _load(tmp_path, org={"budget": {"daily": 100}, "approval": {"generate": "pr"}})
    assert cfg.values["budget"]["daily"] == 100
    assert cfg.values["approval"]["generate"] == "pr"
    assert cfg.changes == []


def test_args_accept_nested_mapping(tmp_path):
    cfg = _load(tmp_path, args={"budget": {"per_run": {"pr": 1}}})
    assert cfg.values["budget"]["per_run"] == {"pr": 1, "schedule": 30, "release": 30}


# --- stricter only --------------------------------------------------------


def test_repo_can_lower_budget(tmp_path):
    cfg = _load(
        tmp_path,
        repo={"budget": {"per_run": {"pr": 2}, "credits": {"daily": 100}}},
    )
    assert cfg.values["budget"]["per_run"]["pr"] == 2
    assert cfg.values["budget"]["credits"]["daily"] == 100
    (change,) = _applied(cfg, "budget.per_run.pr")
    assert change.layer == "repo"
    assert change.value == 2
    assert change.policy == 5
    assert change.reason == "stricter"


def test_repo_cannot_raise_budget_ignored_and_recorded(tmp_path):
    cfg = _load(
        tmp_path,
        org={"budget": {"monthly": 600}},
        repo={"budget": {"monthly": 900, "per_run": {"schedule": 31}}},
    )
    assert cfg.values["budget"]["monthly"] == 600
    assert cfg.values["budget"]["per_run"]["schedule"] == 30
    (change,) = _ignored(cfg, "budget.monthly")
    assert change.layer == "repo"
    assert change.value == 900
    assert change.policy == 600
    assert change.reason == "looser-than-policy"
    assert _ignored(cfg, "budget.per_run.schedule")


def test_env_and_args_cannot_exceed_org_policy(tmp_path):
    cfg = _load(
        tmp_path,
        org={"limits": {"prompts_per_run": 20}},
        env={"AGENTIC_BBTG__LIMITS__PROMPTS_PER_RUN": "25"},
        args={"limits.run_timeout_min.pr": 45},
    )
    assert cfg.values["limits"]["prompts_per_run"] == 20
    assert cfg.values["limits"]["run_timeout_min"]["pr"] == 30
    assert _ignored(cfg, "limits.prompts_per_run")[0].layer == "env"
    assert _ignored(cfg, "limits.run_timeout_min.pr")[0].layer == "args"


def test_repo_can_turn_approval_on_but_not_off(tmp_path):
    cfg = _load(
        tmp_path,
        org={"approval": {"delete": "pr"}},
        repo={"approval": {"generate": "pr", "delete": "auto", "bug_report": "draft"}},
    )
    a = cfg.values["approval"]
    assert a["generate"] == "pr"
    assert a["bug_report"] == "draft"
    assert a["delete"] == "pr"
    assert _ignored(cfg, "approval.delete")[0].reason == "looser-than-policy"


@pytest.mark.parametrize(
    "repo, key, expected, applied",
    [
        ({"gates": {"green_runs": 5}}, "gates.green_runs", 5, True),
        ({"gates": {"green_runs": 1}}, "gates.green_runs", 3, False),
        ({"gates": {"mutation": {"schedule": "off"}}}, "gates.mutation.schedule", True, False),
        ({"gates": {"mutation": {"min_score": 0.5}}}, "gates.mutation.min_score", 0.8, False),
        ({"gates": {"fault": {"release": True}}}, "gates.fault.release", True, True),
        ({"gates": {"contract_filter": False}}, "gates.contract_filter", "when-contract", False),
        ({"coverage": {"drop_threshold_pp": 2}}, "coverage.drop_threshold_pp", 2, True),
        ({"coverage": {"pr_drop_pp": 1}}, "coverage.pr_drop_pp", 0, False),
        ({"approval": {"recover_after": 10}}, "approval.recover_after", 20, False),
        ({"limits": {"env_failure_ratio": 0.1}}, "limits.env_failure_ratio", 0.1, True),
    ],
)
def test_strictness_direction_per_key(tmp_path, repo, key, expected, applied):
    cfg = _load(tmp_path, repo=repo)
    value = cfg.values
    for part in key.split("."):
        value = value[part]
    assert value == expected
    assert bool(_applied(cfg, key)) is applied
    assert bool(_ignored(cfg, key)) is not applied


# Keys phase 1 does not act on are refused when set to a non-default value
# (final review findings 2 and 5): the four repo-layer rows were stricter
# overrides above; now they stop the run with a clear message.
@pytest.mark.parametrize("layer, doc, key", [
    ("org", {"records": {"store": "repo"}}, "records.store"),
    ("org", {"records": {"repo": "example-org/agentic-bbtg-records"}}, "records.repo"),
    ("org", {"records": {"refs": {"ledger": "example/ledger"}}}, "records.refs.ledger"),
    ("org", {"coverage": {"pr_drop_pp": 2}}, "coverage.pr_drop_pp"),
    ("org", {"approval": {"precision_source": "human-sample"}}, "approval.precision_source"),
    ("org", {"approval": {"recover_after": 5}}, "approval.recover_after"),
    ("org", {"triggers": {"trust": {"members": "team:example/devs"}}},
     "triggers.trust.members"),
    ("org", {"budget": {"rates": {"gpu_second": 0.001}}}, "budget.rates.gpu_second"),
    ("org", {"gates": {"mutation": {"release": "on"}}}, "gates.mutation.release"),
    ("repo", {"gates": {"mutation": {"pr": "on"}}}, "gates.mutation.pr"),
    ("repo", {"gates": {"mutation": {"min_score": 0.9}}}, "gates.mutation.min_score"),
    ("repo", {"gates": {"contract_filter": "on"}}, "gates.contract_filter"),
    ("repo", {"approval": {"precision_floor": 0.95}}, "approval.precision_floor"),
])
def test_unwired_keys_with_a_non_default_value_are_refused(tmp_path, layer, doc, key):
    with pytest.raises(ConfigError, match=re.escape(key)):
        _load(tmp_path, **{layer: doc})


def test_unwired_keys_at_their_default_or_turned_off_are_accepted(tmp_path):
    cfg = _load(tmp_path, org={"records": {"store": "branch", "repo": "",
                                           "refs": {"ledger": "agentic-bbtg/ledger",
                                                    "records": "agentic-bbtg/records"}},
                               "coverage": {"pr_drop_pp": 0},
                               "gates": {"mutation": {"schedule": "off"}}})
    assert cfg.values["gates"]["mutation"]["schedule"] == "off"


@pytest.mark.parametrize("layer", ["repo", "env", "args"])
def test_env_failure_ratio_zero_is_not_stricter(tmp_path, layer):
    # 0 would count every failure as an environment problem and hide real
    # failures, so the ratio must stay above 0.
    kwargs = {
        "repo": {"repo": {"limits": {"env_failure_ratio": 0}}},
        "env": {"env": {"AGENTIC_BBTG__LIMITS__ENV_FAILURE_RATIO": "0"}},
        "args": {"args": {"limits.env_failure_ratio": 0}},
    }[layer]
    cfg = _load(tmp_path, **kwargs)
    assert cfg.values["limits"]["env_failure_ratio"] == 0.20
    (change,) = _ignored(cfg, "limits.env_failure_ratio")
    assert change.layer == layer
    assert change.reason == "below-floor"
    assert not _applied(cfg, "limits.env_failure_ratio")


def test_runtime_fallback_may_only_become_none(tmp_path):
    cfg = _load(tmp_path, org={"runtime": {"fallback": "local-http"}}, repo={"runtime": {"fallback": "bedrock"}})
    assert cfg.values["runtime"]["fallback"] == "local-http"
    assert _ignored(cfg, "runtime.fallback")[0].reason == "looser-than-policy"

    cfg = _load(tmp_path / "b", org={"runtime": {"fallback": "local-http"}}, repo={"runtime": {"fallback": "none"}})
    assert cfg.values["runtime"]["fallback"] == "none"


def test_key_outside_table_cannot_be_changed(tmp_path):
    cfg = _load(
        tmp_path,
        repo={
            "jira": {"project_key": "OTHER"},
            "budget": {"rates": {"kiro_credit": 0.5}, "on_exceed": "stop"},
            "runtime": {"default": "local-http"},
        },
    )
    assert cfg.values["jira"]["project_key"] == "PROJ"
    assert cfg.values["budget"]["rates"]["kiro_credit"] == 0
    assert cfg.values["runtime"]["default"] == "kiro"
    for key in ("jira.project_key", "budget.rates.kiro_credit", "budget.on_exceed", "runtime.default"):
        (change,) = _ignored(cfg, key)
        assert change.reason == "not-overridable"


def test_repo_value_equal_to_policy_is_not_recorded(tmp_path):
    spec_example = Path(__file__).parent / "fixtures" / "spec_examples" / REPO_FILE
    cfg = _load(tmp_path, repo=spec_example.read_text())
    # The spec example equals the defaults except for the personal confirmer.
    assert [(c.key, c.reason) for c in cfg.changes] == [
        ("triage.confirmers.github_users", "not-overridable")
    ]
    assert cfg.values["triage"]["confirmers"]["github_users"] == []


def test_switch_spellings_are_equal(tmp_path):
    cfg = _load(tmp_path, repo={"gates": {"mutation": {"schedule": True, "pr": False}}})
    assert cfg.changes == []


# --- unknown keys ---------------------------------------------------------


def test_unknown_key_ignored_and_recorded(tmp_path):
    cfg = _load(
        tmp_path,
        repo={"budget": {"daily": 10, "hourly": 1}, "surprise": {"x": 1}},
        env={"AGENTIC_BBTG__LIMITS__NOPE": "1"},
    )
    assert cfg.values["budget"]["daily"] == 10
    assert "hourly" not in cfg.values["budget"]
    assert "surprise" not in cfg.values
    assert _ignored(cfg, "budget.hourly")[0].reason == "unknown-key"
    assert _ignored(cfg, "surprise")[0].reason == "unknown-key"
    (env_change,) = _ignored(cfg, "limits.nope")
    assert env_change.layer == "env"
    assert env_change.reason == "unknown-key"


def test_unknown_key_in_org_policy_fails(tmp_path):
    with pytest.raises(SchemaError):
        _load(tmp_path, org={"budget": {"hourly": 1}})


# --- PR head --------------------------------------------------------------


def test_pr_changed_config_ignored(tmp_path):
    root = _make_repo(tmp_path, {"budget": {"daily": 20}})
    _git(root, "checkout", "-q", "-b", "pr")
    (root / REPO_FILE).write_text(yaml.safe_dump({"budget": {"daily": 1}}))
    _git(root, "commit", "-q", "-am", "pr changes config")
    pr_head = _git(root, "rev-parse", "HEAD").strip()
    # The working tree holds the PR version too; it must not be read.
    cfg = load_config(
        org_policy=_org(tmp_path, {}),
        repo_root=root,
        default_branch="main",
        env={},
        args={},
        pr_head=pr_head,
    )
    assert cfg.values["budget"]["daily"] == 20
    (change,) = _ignored(cfg, REPO_FILE)
    assert change.reason == "pr-changed-config"


def test_pr_without_config_change_records_nothing(tmp_path):
    root = _make_repo(tmp_path, {"budget": {"daily": 20}})
    _git(root, "checkout", "-q", "-b", "pr")
    (root / "README").write_text("y\n")
    _git(root, "commit", "-q", "-am", "pr")
    cfg = load_config(_org(tmp_path, {}), root, "main", {}, {}, "pr")
    assert cfg.values["budget"]["daily"] == 20
    assert _ignored(cfg, REPO_FILE) == []


def test_pr_adding_config_is_ignored(tmp_path):
    root = _make_repo(tmp_path, None)
    _git(root, "checkout", "-q", "-b", "pr")
    (root / REPO_FILE).write_text(yaml.safe_dump({"budget": {"daily": 1}}))
    _git(root, "add", REPO_FILE)
    _git(root, "commit", "-q", "-m", "add config")
    cfg = load_config(_org(tmp_path, {}), root, "main", {}, {}, "pr")
    assert cfg.values["budget"]["daily"] == 50
    assert _ignored(cfg, REPO_FILE)[0].reason == "pr-changed-config"


def test_missing_default_branch_fails(tmp_path):
    with pytest.raises(ConfigError):
        load_config(_org(tmp_path, {}), _make_repo(tmp_path, None), "no-such-branch", {}, {}, None)


def test_missing_org_policy_fails(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "absent.yaml", _make_repo(tmp_path, None), "main", {}, {}, None)


# --- warnings and errors --------------------------------------------------


def test_kiro_credit_zero_warns(tmp_path):
    cfg = _load(tmp_path)
    assert cfg.values["budget"]["rates"]["kiro_credit"] == 0
    assert any("kiro_credit" in w for w in cfg.warnings)

    cfg = _load(tmp_path / "b", org={"budget": {"rates": {"kiro_credit": 0.04}}})
    assert not any("kiro_credit" in w for w in cfg.warnings)


@pytest.mark.parametrize(
    "layer",
    [
        {"repo": {"budget": {"daily": -1}}},
        {"repo": {"approval": {"generate": "maybe"}}},
        {"repo": "budget: [unclosed\n"},
        {"repo": "- just a list\n"},
        {"env": {"AGENTIC_BBTG__BUDGET__DAILY": "lots"}},
        {"args": {"gates.green_runs": 0}},
        {"org": {"limits": {"prompts_per_run": "many"}}},
    ],
)
def test_invalid_value_fails_at_start(tmp_path, layer):
    with pytest.raises((SchemaError, ConfigError)):
        _load(tmp_path, **layer)


# --- trigger keys ---------------------------------------------------------


def test_cap_key_maps_every_trigger():
    trigger_enum = schemas.load("config")["$defs"]["trigger"]["enum"]
    assert {t: cap_key(t) for t in trigger_enum} == {
        "pr": "pr",
        "schedule": "schedule",
        "release_tag": "release",
        "manual": "schedule",
    }
    with pytest.raises(KeyError):
        cap_key("nightly")


# --- I-20: runtime.runners.kiro.tool_profile -------------------------------


def test_kiro_tool_profile_defaults_to_none_and_org_may_turn_it_on(tmp_path):
    assert _load(tmp_path).values["runtime"]["runners"]["kiro"]["tool_profile"] == "none"
    cfg = _load(tmp_path / "on", org={"runtime": {"runners": {"kiro": {
        "tool_profile": "read-search"}}}})
    assert cfg.values["runtime"]["runners"]["kiro"]["tool_profile"] == "read-search"


@pytest.mark.parametrize("value", ["all", "trust-all", "", "READ-SEARCH", 1, None])
def test_kiro_tool_profile_unknown_value_refused_at_load(tmp_path, value):
    with pytest.raises((SchemaError, ConfigError)):
        _load(tmp_path, org={"runtime": {"runners": {"kiro": {"tool_profile": value}}}})


def test_kiro_tool_profile_is_org_only(tmp_path):
    cfg = _load(tmp_path, repo={"runtime": {"runners": {"kiro": {"tool_profile": "read-search"}}}},
                env={"AGENTIC_BBTG__RUNTIME__RUNNERS__KIRO__TOOL_PROFILE": "read-search"})
    assert cfg.values["runtime"]["runners"]["kiro"]["tool_profile"] == "none"
