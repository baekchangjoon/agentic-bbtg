"""Layered configuration with stricter-only overrides (spec '설정 파일').

Layers, later wins: built-in defaults < org policy < repo ``agentic-bbtg.yaml``
< environment (``AGENTIC_BBTG__<SECTION>__<KEY>``) < run arguments.

The org policy lives outside the target repo and may set anything. The repo
file, env and args may only make a value stricter than the org baseline
(defaults merged with org policy), as decided per key by :data:`STRICTNESS`.
Keys missing from that table cannot be changed by those layers. Unknown keys,
non-overridable keys and looser values are dropped and returned as
:class:`ConfigChange` records (material for config-change decision records);
accepted overrides are returned too. Invalid values stop the load.

The repo file is read from the default branch with ``git show``, never from
the working tree or the PR head; a PR that changes it gets a change record.
"""

from __future__ import annotations

import copy
import json
import fnmatch
import subprocess
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

import yaml

from agentic_bbtg import schemas
from agentic_bbtg.context.store import context_config_error

REPO_FILE = "agentic-bbtg.yaml"
ENV_PREFIX = "AGENTIC_BBTG__"

# Change actions and reasons.
APPLIED = "applied"
IGNORED = "ignored"
STRICTER = "stricter"
UNKNOWN_KEY = "unknown-key"
NOT_OVERRIDABLE = "not-overridable"
LOOSER = "looser-than-policy"
PR_CHANGED = "pr-changed-config"
BELOW_FLOOR = "below-floor"

# budget.per_run and limits.run_timeout_min have pr/schedule/release keys only.
# A release_tag run uses release; a manual run uses schedule (ruling, Task 3).
_CAP_KEYS = {"pr": "pr", "schedule": "schedule", "release_tag": "release", "manual": "schedule"}


def cap_key(trigger: str) -> str:
    """Key of ``budget.per_run`` / ``limits.run_timeout_min`` for ``trigger``."""
    return _CAP_KEYS[trigger]


class ConfigError(Exception):
    """The configuration cannot be read; the run must not start."""


@dataclass(frozen=True)
class ConfigChange:
    """One override that was applied or ignored.

    ``key`` is a dotted path ("budget.per_run.pr") or, for a PR-changed repo
    file, the file name. ``policy`` is the default+org value it was checked
    against (None when there is none).
    """

    layer: str  # repo | env | args
    key: str
    value: Any
    action: str  # applied | ignored
    reason: str
    policy: Any = None


@dataclass(frozen=True)
class LoadedConfig:
    values: dict
    changes: list[ConfigChange] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# --- strictness table -----------------------------------------------------

Rule = Callable[[Any, Any], bool]  # (new, policy) -> new is at least as strict


def _switch(value: Any) -> Any:
    if value is True or value == "on":
        return "on"
    if value is False or value == "off":
        return "off"
    return value


def _lower(new: Any, policy: Any) -> bool:
    return new <= policy


def _higher(new: Any, policy: Any) -> bool:
    return new >= policy


def _ranked(*loosest_to_strictest: Any) -> Rule:
    order = [_switch(v) for v in loosest_to_strictest]

    def rule(new: Any, policy: Any) -> bool:
        n, p = _switch(new), _switch(policy)
        if n not in order or p not in order:
            return False
        return order.index(n) >= order.index(p)

    return rule


def _only_to(strictest: Any) -> Rule:
    return lambda new, policy: new == strictest


_ON = _ranked("off", "on")
_APPROVAL = _ranked("auto", "pr")

# Dotted-path patterns (fnmatch, "*" also matches dots) -> rule.
STRICTNESS: dict[str, Rule] = {
    "budget.per_run.*": _lower,
    "budget.daily": _lower,
    "budget.monthly": _lower,
    "budget.credits.per_run.*": _lower,
    "budget.credits.daily": _lower,
    "budget.credits.monthly": _lower,
    "limits.*": _lower,
    "gates.green_runs": _higher,
    "gates.mutation.pr": _ON,
    "gates.mutation.schedule": _ON,
    "gates.mutation.release": _ON,
    "gates.mutation.min_score": _higher,
    "gates.fault.*": _ON,
    "gates.contract_filter": _ranked("off", "when-contract", "on"),
    "approval.generate": _APPROVAL,
    "approval.quarantine": _APPROVAL,
    "approval.regenerate": _APPROVAL,
    "approval.delete": _APPROVAL,
    "approval.bug_report": _ranked("auto", "draft"),
    "approval.precision_floor": _higher,
    "approval.recover_after": _higher,
    "coverage.drop_threshold_pp": _lower,
    "coverage.pr_drop_pp": _lower,
    "coverage.llm_reason_cap_pp": _lower,
    "runtime.fallback": _only_to("none"),
}


# Exclusive lower bounds for the repo, env and args layers. A value at or below
# the floor is not "stricter", even where the rule says smaller is stricter:
# env_failure_ratio 0 would count every failure as an environment problem and
# hide real failures.
FLOORS: dict[str, float] = {
    "limits.env_failure_ratio": 0,
}


def _rule_for(key: str) -> Rule | None:
    for pattern, rule in STRICTNESS.items():
        if fnmatch.fnmatchcase(key, pattern):
            return rule
    return None


# --- helpers --------------------------------------------------------------

_MISSING = object()


def _parse_yaml(text: str, where: str) -> dict:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{where}: not valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: top level must be a mapping")
    return data


def _parse_scalar(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return yaml.safe_load(value)
    except yaml.YAMLError:
        return value


def _merge(base: dict, over: Mapping) -> dict:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _set(tree: dict, path: tuple[str, ...], value: Any, where: str) -> None:
    node = tree
    for part in path[:-1]:
        child = node.setdefault(part, {})
        if not isinstance(child, dict):
            raise ConfigError(f"{where}: conflicting values for {'.'.join(path)}")
        node = child
    if isinstance(node.get(path[-1]), dict) and isinstance(value, Mapping):
        node[path[-1]] = _merge(node[path[-1]], value)
    else:
        node[path[-1]] = value


def _get(tree: Any, path: tuple[str, ...]) -> Any:
    for part in path:
        if not isinstance(tree, dict) or part not in tree:
            return _MISSING
        tree = tree[part]
    return tree


def _leaves(tree: Any, prefix: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], Any]]:
    if isinstance(tree, dict):
        for key, value in tree.items():
            yield from _leaves(value, prefix + (str(key),))
    elif prefix:
        yield prefix, tree


def _same(a: Any, b: Any) -> bool:
    return _switch(a) == _switch(b)


# --- schema walk: drop keys the config schema does not know ---------------


def _resolve(node: dict, root: dict) -> dict:
    while "$ref" in node:
        node = root["$defs"][node["$ref"].rsplit("/", 1)[-1]]
    return node


def _strip_unknown(
    obj: dict, node: dict, root: dict, prefix: tuple[str, ...], layer: str, changes: list
) -> dict:
    node = _resolve(node, root)
    props = node.get("properties")
    extra = node.get("additionalProperties", True)
    if props is None and not isinstance(extra, dict):
        return obj  # free-form object (e.g. jira.fields)
    out = {}
    for key, value in obj.items():
        path = prefix + (str(key),)
        if props is not None and key in props:
            child = props[key]
        elif isinstance(extra, dict):
            child = extra
        elif extra is False:
            changes.append(ConfigChange(layer, ".".join(path), value, IGNORED, UNKNOWN_KEY))
            continue
        else:
            out[key] = value
            continue
        if isinstance(value, dict):
            value = _strip_unknown(value, child, root, path, layer, changes)
        out[key] = value
    return out


# --- layers ---------------------------------------------------------------


def load_defaults() -> dict:
    text = (resources.files("agentic_bbtg.config") / "defaults.yaml").read_text(encoding="utf-8")
    return _parse_yaml(text, "defaults.yaml")


def _git_show(repo_root: Path, rev: str, path: str) -> str | None:
    """File ``path`` at ``rev``; None when the commit has no such file."""
    verify = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"],
        cwd=repo_root, capture_output=True, text=True,
    )
    if verify.returncode != 0:
        raise ConfigError(f"{repo_root}: no such commit: {rev}")
    commit = verify.stdout.strip()
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{commit}:{path}"], cwd=repo_root, capture_output=True
    )
    if exists.returncode != 0:
        return None
    shown = subprocess.run(
        ["git", "show", f"{commit}:{path}"], cwd=repo_root, capture_output=True, text=True
    )
    if shown.returncode != 0:
        raise ConfigError(f"{repo_root}: cannot read {rev}:{path}: {shown.stderr.strip()}")
    return shown.stdout


def _env_layer(env: Mapping[str, str]) -> dict:
    layer: dict = {}
    for name in sorted(env):
        if not name.startswith(ENV_PREFIX):
            continue
        path = tuple(part.lower() for part in name[len(ENV_PREFIX):].split("__"))
        _set(layer, path, _parse_scalar(env[name]), f"env {name}")
    return layer


def _args_layer(args: Mapping[str, Any]) -> dict:
    layer: dict = {}
    for key, value in args.items():
        if isinstance(value, Mapping):
            value = _args_layer(value)
        else:
            value = _parse_scalar(value)
        _set(layer, tuple(str(key).split(".")), value, f"args {key}")
    return layer


def _overrides(
    layer_name: str, layer: dict, policy: dict, current: dict, changes: list
) -> list:
    """Leaves of ``layer`` that may be applied over ``current``.

    A value equal to the current merged value changes nothing and is skipped.
    Any other value is checked against ``policy`` (default+org), so a later
    layer may set a value back to the policy value over a stricter earlier
    layer, and that is recorded like any other applied override.
    """
    accepted = []
    for path, value in _leaves(layer):
        key = ".".join(path)
        now = _get(current, path)
        if now is not _MISSING and _same(value, now):
            continue
        base = _get(policy, path)
        rule = _rule_for(key)
        shown = None if base is _MISSING else base
        floor = FLOORS.get(key)
        if rule is None or base is _MISSING or isinstance(base, dict):
            changes.append(ConfigChange(layer_name, key, value, IGNORED, NOT_OVERRIDABLE, shown))
        elif floor is not None and not value > floor:
            changes.append(ConfigChange(layer_name, key, value, IGNORED, BELOW_FLOOR, shown))
        elif rule(value, base):
            changes.append(ConfigChange(layer_name, key, value, APPLIED, STRICTER, shown))
            accepted.append((path, value))
        else:
            changes.append(ConfigChange(layer_name, key, value, IGNORED, LOOSER, shown))
    return accepted


# Keys phase 1 accepts but does not act on, whose non-default value would
# promise something the run does not do: where caps and records are shared, a
# gate or a protection that is not wired. Refused at load (final review,
# findings 2 and 5); see the README's not-wired list for the harmless ones.
UNWIRED_KEYS: dict[str, str] = {
    "records.store": "records are always kept on the target repository's own refs "
                     "(store: branch); store: repo is not implemented, so budget caps "
                     "would not be shared across repositories",
    "records.repo": "a shared records repository (records.store: repo) is not implemented",
    "records.refs.ledger": "the ledger always uses refs/heads/agentic-bbtg/ledger-runs/<run-id>; "
                           "another ledger ref is not implemented",
    "coverage.pr_drop_pp": "there is no PR coverage-drop gate in phase 1",
    "approval.precision_floor": "approval precision tracking is not implemented in phase 1",
    "approval.precision_source": "approval precision tracking is not implemented in phase 1",
    "approval.recover_after": "approval precision tracking is not implemented in phase 1",
    "gates.contract_filter": "there is no contract gate in phase 1",
    "triggers.trust.members": "members are always decided by write permission "
                              "(author_kind / author_association)",
    "budget.rates.gpu_second": "GPU-second cost is not metered in phase 1; local LLM spend "
                               "would escape the money caps",
}


def unwired_config_error(values: Mapping[str, Any]) -> str | None:
    """Why ``values`` sets a key phase 1 does not act on (see :data:`UNWIRED_KEYS`),
    or None. ``gates.mutation`` may only be turned off: there is no mutation gate."""
    defaults = load_defaults()
    problems = []
    for key, why in UNWIRED_KEYS.items():
        path = tuple(key.split("."))
        value, default = _get(values, path), _get(defaults, path)
        if value is not _MISSING and not _same(value, default):
            problems.append(f"{key}: {json.dumps(value, default=str)} is not supported "
                            f"({why}); remove it or set {json.dumps(default)}")
    mutation = _get(values, ("gates", "mutation"))
    base = _get(defaults, ("gates", "mutation"))
    if isinstance(mutation, Mapping) and isinstance(base, Mapping):
        for stage, value in mutation.items():
            if stage == "min_score":
                if not _same(value, base.get(stage)):
                    problems.append(f"gates.mutation.min_score: there is no mutation gate in "
                                    f"phase 1; remove it or set {base.get(stage)}")
            elif _on(value) and not _on(base.get(stage)):
                problems.append(f"gates.mutation.{stage}: there is no mutation gate in "
                                "phase 1; it can only be off here")
    return "; ".join(problems) or None


def _on(value: Any) -> bool:
    return value is True or value == "on"


def load_config(
    org_policy: Path,
    repo_root: Path,
    default_branch: str,
    env: Mapping[str, str],
    args: Mapping[str, Any],
    pr_head: str | None,
) -> LoadedConfig:
    """Merge the layers; raise ConfigError or SchemaError if the run must not start."""
    root_schema = schemas.load("config")
    defaults = load_defaults()
    schemas.validate("config", defaults)

    org_path = Path(org_policy)
    try:
        org_text = org_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"org policy {org_path}: {exc}") from exc
    org = _parse_yaml(org_text, str(org_path))
    schemas.validate("config", org)  # operator file: unknown keys are errors
    policy = _merge(defaults, org)

    changes: list[ConfigChange] = []
    repo_root = Path(repo_root)
    repo_text = _git_show(repo_root, default_branch, REPO_FILE)
    if pr_head is not None and _git_show(repo_root, pr_head, REPO_FILE) != repo_text:
        changes.append(ConfigChange("repo", REPO_FILE, None, IGNORED, PR_CHANGED))

    layers = [
        ("repo", _parse_yaml(repo_text, f"{default_branch}:{REPO_FILE}") if repo_text else {}),
        ("env", _env_layer(env)),
        ("args", _args_layer(args)),
    ]

    values = copy.deepcopy(policy)
    for name, raw in layers:
        layer = _strip_unknown(raw, root_schema, root_schema, (), name, changes)
        schemas.validate("config", layer)
        for path, value in _overrides(name, layer, policy, values, changes):
            _set(values, path, copy.deepcopy(value), name)

    schemas.validate("config", values)
    context_error = context_config_error(values)
    if context_error:
        raise ConfigError(context_error)
    unwired = unwired_config_error(values)
    if unwired:
        raise ConfigError(unwired)

    warnings = []
    if values["budget"]["rates"]["kiro_credit"] == 0:
        warnings.append(
            "budget.rates.kiro_credit is 0: the kiro path has no money cap, "
            "only credit and time caps"
        )
    return LoadedConfig(values=values, changes=changes, warnings=warnings)
