"""The rule configuration file and the `rules` command."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from evaluator.config import ConfigError, load_config
from tests.evaluator.conftest import java, rules_dir, run_eval

STRUCTURE_RULES = ["out-of-process", "db-compare", "parallel-on", "event-declared", "coverage-per-test"]
PATTERN_RULES = ["no-in-process-boot", "no-fixed-wait", "no-unexplained-skip"]
IGNORE_FORMAT = "// bbtg-eval:ignore <식별자> <이유>"


def rule_rows(stdout: str) -> dict[str, list[str]]:
    """Rows of the rules table keyed by rule id: [id, kind, level, description]."""
    rows = {}
    for line in stdout.splitlines():
        cells = line.split("\t")
        if len(cells) == 4 and cells[0] in STRUCTURE_RULES + PATTERN_RULES:
            rows[cells[0]] = cells
    return rows


def write_config(folder: Path, rules: dict) -> None:
    (folder / "config.yaml").write_text(yaml.safe_dump({"rules": rules}), encoding="utf-8")


def test_req094_rules_command(tmp_path):
    default_run = run_eval(tmp_path, "rules")
    assert default_run.code == 0
    rows = rule_rows(default_run.stdout)
    assert sorted(rows) == sorted(STRUCTURE_RULES + PATTERN_RULES)
    for rule_id in STRUCTURE_RULES:
        assert rows[rule_id][1] == "structure"
    for rule_id in PATTERN_RULES:
        assert rows[rule_id][1] == "pattern"
    expected_levels = {rule_id: "block" for rule_id in rows}
    expected_levels["no-unexplained-skip"] = "warn"
    assert {rule_id: row[2] for rule_id, row in rows.items()} == expected_levels
    for row in rows.values():
        assert row[3].strip(), f"no description for {row[0]}"
    assert IGNORE_FORMAT in default_run.stdout

    warned = rules_dir(tmp_path, no_fixed_wait="warn")
    warned_run = run_eval(tmp_path, "rules", "--rules", str(warned))
    assert warned_run.code == 0
    assert rule_rows(warned_run.stdout)["no-fixed-wait"][2] == "warn"

    broken = rules_dir(tmp_path)
    write_config(broken, {"no-fixed-wait": {"level": "fatal"}})
    assert run_eval(tmp_path, "rules", "--rules", str(broken)).code == 2


@pytest.mark.parametrize(
    "rules",
    [
        {"no-fixed-wait": {"level": "fatal"}},
        {"coverage-per-test": {"level": "block", "mode": "sometimes"}},
        {"coverage-per-test": {"level": "block", "mode": "threshold", "threshold": 101}},
        {"coverage-per-test": {"level": "block", "mode": "threshold", "threshold": -1}},
        {"coverage-per-test": {"level": "block", "mode": "threshold", "threshold": "high"}},
        {"no-such-rule": {"level": "block"}},
    ],
    ids=["unknown-level", "unknown-mode", "threshold-above-100", "threshold-below-0",
         "threshold-not-a-number", "unknown-rule"],
)
def test_wrong_config_is_rejected(tmp_path, rules):
    folder = rules_dir(tmp_path)
    write_config(folder, rules)
    with pytest.raises(ConfigError):
        load_config(folder)


def test_rules_missing_from_config_block_and_options_come_from_config(tmp_path):
    folder = rules_dir(tmp_path)
    write_config(folder, {"no-fixed-wait": {"level": "warn"},
                          "coverage-per-test": {"level": "block", "mode": "threshold", "threshold": 75}})
    config = load_config(folder)
    assert config.level_of("no-fixed-wait") == "warn"
    assert config.level_of("db-compare") == "block"
    assert config.options("coverage-per-test") == {"mode": "threshold", "threshold": 75}
    assert config.options("db-compare") == {}


def test_wrong_config_is_not_evaluated_in_both_modes(tmp_path):
    java(tmp_path, "src/test/java/OrderIT.java", """
        class OrderIT {
            @org.junit.jupiter.api.Test
            void places() {}
        }
    """)
    broken = rules_dir(tmp_path)
    write_config(broken, {"no-fixed-wait": {"level": "fatal"}})
    for mode_args in (["format"], ["full", "--command", "true"]):
        result = run_eval(tmp_path, *mode_args, "--files", "src/test/java/OrderIT.java",
                          "--rules", str(broken))
        assert result.code == 2
        assert result.data["verdict"] == "not_evaluated"
        assert "fatal" in result.stdout
