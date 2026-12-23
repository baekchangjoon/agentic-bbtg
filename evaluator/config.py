"""The rule configuration file (`config.yaml` in the rules folder) and the list of rules."""
from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import yaml

from evaluator.structure import RULES as STRUCTURE_RULES

CONFIG_FILE = "config.yaml"
PATTERNS_DIR = "patterns"
RULE_LEVELS = ("block", "warn", "off")
COVERAGE_MODES = ("record", "threshold")
DEFAULT_LEVEL = "block"
ALLOWED_KEYS = {
    "db-compare": {"query_patterns", "assert_patterns"},
    "coverage-per-test": {"mode", "threshold"},
}
"""Keys a rule's entry may have besides `level`."""
PATTERN_LIST_KEYS = ("query_patterns", "assert_patterns")


class ConfigError(Exception):
    """The rules folder or its configuration cannot be used."""


@dataclass(frozen=True)
class RuleInfo:
    id: str
    kind: str
    """"pattern" or "structure"."""
    level: str
    description: str


@dataclass(frozen=True)
class RuleConfig:
    entries: dict[str, dict]

    def level_of(self, rule_id: str) -> str:
        return self.entries.get(rule_id, {}).get("level", DEFAULT_LEVEL)

    def options(self, rule_id: str) -> dict:
        return {key: value for key, value in self.entries.get(rule_id, {}).items() if key != "level"}


def load_config(rules_dir: Path) -> RuleConfig:
    known = set(STRUCTURE_RULES) | set(pattern_rules(rules_dir))
    path = rules_dir / CONFIG_FILE
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise ConfigError(f"규칙 설정을 읽을 수 없다: {path}: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("rules"), dict):
        raise ConfigError(f"규칙 설정에 `rules` 표가 없다: {path}")
    entries = {}
    for rule_id, entry in data["rules"].items():
        if rule_id not in known:
            raise ConfigError(f"어느 규칙에도 맞지 않는 식별자: {rule_id}")
        entry = entry or {}
        if not isinstance(entry, dict):
            raise ConfigError(f"{rule_id}: 설정은 표여야 한다")
        _check_entry(rule_id, entry)
        entries[rule_id] = entry
    return RuleConfig(entries=entries)


def _check_entry(rule_id: str, entry: dict) -> None:
    allowed = {"level"} | ALLOWED_KEYS.get(rule_id, set())
    unknown = sorted(str(key) for key in entry if key not in allowed)
    if unknown:
        raise ConfigError(f"{rule_id}: 모르는 설정 키 {', '.join(unknown)} (쓸 수 있는 키: {', '.join(sorted(allowed))})")
    level = entry.get("level", DEFAULT_LEVEL)
    if level not in RULE_LEVELS:
        raise ConfigError(f"{rule_id}: 모르는 수준 {level!r} (쓸 수 있는 값: {', '.join(RULE_LEVELS)})")
    mode = entry.get("mode", COVERAGE_MODES[0])
    if mode not in COVERAGE_MODES:
        raise ConfigError(f"{rule_id}: 모르는 방식 {mode!r} (쓸 수 있는 값: {', '.join(COVERAGE_MODES)})")
    if mode == "threshold" and "threshold" not in entry:
        raise ConfigError(f"{rule_id}: 방식이 threshold이면 기준값(threshold)을 적어야 한다")
    for key in PATTERN_LIST_KEYS:
        if key in entry:
            _check_patterns(rule_id, key, entry[key])
    if "threshold" in entry:
        threshold = entry["threshold"]
        if isinstance(threshold, bool) or not isinstance(threshold, int | float) or not 0 <= threshold <= 100:
            raise ConfigError(f"{rule_id}: 기준값은 0~100의 수여야 한다: {threshold!r}")
        if (Fraction(str(threshold)) * 100).denominator != 1:
            raise ConfigError(f"{rule_id}: 기준값은 소수 둘째 자리까지만 쓸 수 있다(보이는 수치가 두 자리다): {threshold!r}")


def _check_patterns(rule_id: str, key: str, patterns: object) -> None:
    if not isinstance(patterns, list) or not patterns:
        raise ConfigError(f"{rule_id}: {key}는 정규식 문자열이 하나 이상 든 목록이어야 한다: {patterns!r}")
    for pattern in patterns:
        if not isinstance(pattern, str):
            raise ConfigError(f"{rule_id}: {key}의 값은 문자열이어야 한다: {pattern!r}")
        try:
            re.compile(pattern)
        except re.error as error:
            raise ConfigError(f"{rule_id}: {key}의 정규식을 읽을 수 없다: {pattern!r}: {error}") from error


def pattern_rules(rules_dir: Path) -> dict[str, str]:
    """Pattern rule ids mapped to their messages, from the Semgrep files in `patterns/`."""
    rules = {}
    for path in sorted((rules_dir / PATTERNS_DIR).glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as error:
            raise ConfigError(f"패턴 규칙 파일을 읽을 수 없다: {path}: {error}") from error
        if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
            raise ConfigError(f"패턴 규칙 파일에 `rules` 목록이 없다: {path}")
        for rule in data["rules"]:
            if not isinstance(rule, dict) or "id" not in rule:
                raise ConfigError(f"패턴 규칙 파일에 식별자가 없는 규칙이 있다: {path}")
            rules[rule["id"]] = " ".join(str(rule.get("message", "")).split())
    return rules


def options_in_force(config: RuleConfig) -> dict[str, dict]:
    """For each rule that takes options, the values its check uses: the configured ones over the defaults."""
    from evaluator.structure.db_compare import DEFAULT_ASSERT_PATTERNS, DEFAULT_QUERY_PATTERNS

    defaults = {
        "db-compare": {"query_patterns": list(DEFAULT_QUERY_PATTERNS), "assert_patterns": list(DEFAULT_ASSERT_PATTERNS)},
        "coverage-per-test": {"mode": COVERAGE_MODES[0]},
    }
    return {rule_id: {**values, **config.options(rule_id)} for rule_id, values in defaults.items()}


def list_rules(rules_dir: Path) -> list[RuleInfo]:
    config = load_config(rules_dir)
    infos = [RuleInfo(rule_id, "structure", config.level_of(rule_id), description)
             for rule_id, (description, _check) in STRUCTURE_RULES.items()]
    infos += [RuleInfo(rule_id, "pattern", config.level_of(rule_id), message)
              for rule_id, message in pattern_rules(rules_dir).items()]
    return infos
