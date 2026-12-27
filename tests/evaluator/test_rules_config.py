"""The rule configuration file and the `rules` command."""
from __future__ import annotations

from pathlib import Path

import shutil
import textwrap

import pytest
import yaml

from evaluator.config import ConfigError, load_config
from evaluator.findings import Finding, apply_ignores
from tests.evaluator.conftest import java, patterns_only, rules_dir, run_eval

STRUCTURE_RULES = ["out-of-process", "db-compare", "parallel-on", "event-declared", "suspected-defect-reason",
                   "rest-db-fixture", "rest-stub-fixture", "coverage-per-test"]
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
    # Options in force are shown for rules that have them: the agent in the container cannot read config.yaml.
    options = {line.split("\t")[0]: line for line in default_run.stdout.splitlines() if "\t옵션\t" in line}
    assert "query_patterns" in options["db-compare"] and "assert_patterns" in options["db-compare"]
    assert "executeQuery" in options["db-compare"]
    assert "mode: record" in options["coverage-per-test"] and "threshold: 80" in options["coverage-per-test"]
    assert "no-fixed-wait" not in options
    switched_off = run_eval(tmp_path, "rules", "--rules", str(rules_dir(tmp_path, db_compare="off")))
    assert "db-compare\t옵션\t" not in switched_off.stdout and "coverage-per-test\t옵션\t" in switched_off.stdout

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
        {"no-fixed-wait": {"levle": "warn"}},
        {"no-fixed-wait": {"level": "warn", "threshold": 80}},
        {"db-compare": {"level": "block", "mode": "record"}},
        {"coverage-per-test": {"level": "block", "query_patterns": ["x"]}},
        {"coverage-per-test": {"level": "block", "mode": "threshold"}},
        {"db-compare": {"level": "block", "query_patterns": ["(unclosed"]}},
        {"db-compare": {"level": "block", "assert_patterns": "assert"}},
        {"db-compare": {"level": "block", "query_patterns": []}},
        {"db-compare": {"level": "block", "assert_patterns": [42]}},
    ],
    ids=["unknown-level", "unknown-mode", "threshold-above-100", "threshold-below-0",
         "threshold-not-a-number", "unknown-rule", "misspelled-key", "key-of-another-rule",
         "mode-on-db-compare", "query-patterns-on-coverage", "threshold-mode-without-threshold",
         "query-pattern-does-not-compile", "assert-patterns-not-a-list", "query-patterns-empty",
         "assert-pattern-not-a-string"],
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


SLEEPING_SOURCE = """
    package com.example;

    import org.junit.jupiter.api.Test;
    import org.junit.jupiter.api.Disabled;

    class OrderIT {{
        @Test
        void places() throws Exception {{
{body}
        }}
    }}
"""
TEST_FILE = "src/test/java/com/example/OrderIT.java"


def eval_source(tmp_path, source: str, rules: Path):
    java(tmp_path, TEST_FILE, source)
    return run_eval(tmp_path, "format", "--files", TEST_FILE, "--rules", str(rules))


def sleeping(body: str) -> str:
    return SLEEPING_SOURCE.format(body=textwrap.indent(textwrap.dedent(body).strip("\n"), " " * 12))


def levels_of(result, rule: str) -> list[str]:
    return [finding["level"] for finding in result.data["findings"] if finding["rule"] == rule]


def test_req056_added_pattern_rule_applies(tmp_path):
    folder = rules_dir(tmp_path)
    (folder / "patterns" / "no-system-exit.yaml").write_text(textwrap.dedent("""
        rules:
          - id: no-system-exit
            languages: [java]
            severity: ERROR
            message: 테스트가 JVM을 끝내지 않는다.
            pattern: System.exit(...)
    """), encoding="utf-8")
    source = sleeping("System.exit(1);")

    result = eval_source(tmp_path, source, folder)
    assert result.code == 1, result.stdout
    [finding] = [finding for finding in result.data["findings"] if finding["rule"] == "no-system-exit"]
    assert finding["level"] == "block"
    assert (finding["file"], finding["line"]) == (TEST_FILE, 9)

    listing = run_eval(tmp_path, "rules", "--rules", str(folder))
    assert "no-system-exit\tpattern\tblock\t" in listing.stdout

    warned = rules_dir(tmp_path)
    shutil.copy(folder / "patterns" / "no-system-exit.yaml", warned / "patterns")
    write_config(warned, {**yaml.safe_load((warned / "config.yaml").read_text(encoding="utf-8"))["rules"],
                          "no-system-exit": {"level": "warn"}})
    assert levels_of(eval_source(tmp_path, source, warned), "no-system-exit") == ["warn"]


def test_req057_level_and_switch_from_config(tmp_path):
    source = sleeping("Thread.sleep(1);")

    default_run = eval_source(tmp_path, source, patterns_only(tmp_path))
    assert default_run.code == 1
    assert levels_of(default_run, "no-fixed-wait") == ["block"]

    warned = eval_source(tmp_path, source, patterns_only(tmp_path, no_fixed_wait="warn"))
    assert warned.code == 0, warned.stdout
    assert levels_of(warned, "no-fixed-wait") == ["warn"]
    assert warned.data["verdict"] == "met"

    switched_off = eval_source(tmp_path, source, patterns_only(tmp_path, no_fixed_wait="off"))
    assert switched_off.code == 0, switched_off.stdout
    assert switched_off.data["findings"] == []

    skipped = sleeping("// nothing to wait for").replace("@Test", "@Test\n        @Disabled")
    assert eval_source(tmp_path, skipped, patterns_only(tmp_path)).code == 0
    raised = eval_source(tmp_path, skipped, patterns_only(tmp_path, no_unexplained_skip="block"))
    assert raised.code == 1
    assert levels_of(raised, "no-unexplained-skip") == ["block"]


def test_req057_structure_rule_levels(tmp_path):
    """Red until the structure rules exist (Task 6): the same levels apply to `event-declared` and `parallel-on`."""
    java(tmp_path, "pom.xml", "<project/>")
    source = sleeping("// no event tag, no parallel configuration")

    default_run = eval_source(tmp_path, source, patterns_only(tmp_path, event_declared="block"))
    assert default_run.code == 1, default_run.stdout
    assert levels_of(default_run, "event-declared") == ["block"]

    warned = eval_source(tmp_path, source, patterns_only(tmp_path, event_declared="warn"))
    assert warned.code == 0, warned.stdout
    assert levels_of(warned, "event-declared") == ["warn"]

    switched_off = eval_source(tmp_path, source, patterns_only(tmp_path, event_declared="off"))
    assert switched_off.code == 0
    assert switched_off.data["findings"] == []

    tagged = source.replace("@Test", '@Test\n        @org.junit.jupiter.api.Tag("event-api")')
    parallel_broken = eval_source(tmp_path, tagged, patterns_only(tmp_path, parallel_on="block"))
    assert parallel_broken.code == 1, parallel_broken.stdout
    assert levels_of(parallel_broken, "parallel-on") == ["block"]
    parallel_off = eval_source(tmp_path, tagged, patterns_only(tmp_path, parallel_on="off"))
    assert parallel_off.code == 0, parallel_off.stdout


IGNORE_CASES = {
    "same-line": ("Thread.sleep(1); // bbtg-eval:ignore no-fixed-wait the upstream needs a pause", True),
    "line-above": ("// bbtg-eval:ignore no-fixed-wait the upstream needs a pause\nThread.sleep(1);", True),
    "no-reason": ("Thread.sleep(1); // bbtg-eval:ignore no-fixed-wait", False),
    "blank-reason": ("Thread.sleep(1); // bbtg-eval:ignore no-fixed-wait    ", False),
    "other-rule": ("Thread.sleep(1); // bbtg-eval:ignore no-in-process-boot the upstream needs a pause", False),
    "two-lines-above": ("// bbtg-eval:ignore no-fixed-wait the upstream needs a pause\nint gap = 0;\nThread.sleep(1);", False),
    "nosemgrep-is-not-an-ignore": ("Thread.sleep(1); // nosemgrep: no-fixed-wait", False),
}


@pytest.mark.parametrize("body, ignored", IGNORE_CASES.values(), ids=IGNORE_CASES.keys())
def test_req058_ignore_needs_a_reason(tmp_path, body, ignored):
    result = eval_source(tmp_path, sleeping(body), patterns_only(tmp_path))
    if ignored:
        assert result.code == 0, result.stdout
        assert result.data["findings"] == []
        assert result.data["ignored"] == 1
    else:
        assert result.code == 1, result.stdout
        assert levels_of(result, "no-fixed-wait") == ["block"]
        assert result.data["ignored"] == 0


def test_req058_ignore_above_the_annotation_line_of_a_finding(tmp_path):
    source = sleeping("// no wait here").replace(
        "@Test", "// bbtg-eval:ignore no-unexplained-skip waiting for the vendor fix\n        @Disabled\n        @Test")
    result = eval_source(tmp_path, source, patterns_only(tmp_path, no_unexplained_skip="block"))
    assert result.code == 0, result.stdout
    assert result.data["findings"] == []
    assert result.data["ignored"] == 1


def test_req058_file_level_ignore(tmp_path):
    """Red until `db-compare` exists (Task 6): a file-level finding is ignored from above the first class."""
    source = sleeping("// no database query at all")
    flagged = eval_source(tmp_path, source, patterns_only(tmp_path, db_compare="block"))
    assert flagged.code == 1, flagged.stdout
    assert [finding["rule"] for finding in flagged.data["findings"]] == ["db-compare"]

    excused = source.replace("class OrderIT", "// bbtg-eval:ignore db-compare the check runs in a later suite\nclass OrderIT")
    result = eval_source(tmp_path, excused, patterns_only(tmp_path, db_compare="block"))
    assert result.code == 0, result.stdout
    assert result.data["findings"] == []
    assert result.data["ignored"] == 1


def test_req058_ignore_above_the_test_annotation_of_a_method_finding(tmp_path):
    source = sleeping("// no event tag").replace(
        "@Test", "// bbtg-eval:ignore event-declared tagged through the base class\n        @Test")
    result = eval_source(tmp_path, source, patterns_only(tmp_path, event_declared="block"))
    assert result.code == 0, result.stdout
    assert result.data["findings"] == []
    assert result.data["ignored"] == 1


@pytest.mark.parametrize(
    "body",
    [
        'Thread.sleep(1); String note = "// bbtg-eval:ignore no-fixed-wait the upstream needs a pause";',
        'Thread.sleep(1); /* // bbtg-eval:ignore no-fixed-wait the upstream needs a pause */',
    ],
    ids=["inside-a-string", "inside-a-block-comment"],
)
def test_only_line_comments_are_ignore_comments(tmp_path, body):
    result = eval_source(tmp_path, sleeping(body), patterns_only(tmp_path))
    assert result.code == 1, result.stdout
    assert levels_of(result, "no-fixed-wait") == ["block"]
    assert result.data["ignored"] == 0


def test_ignore_covers_the_lines_from_above_the_anchor_through_the_declaration():
    source = "\n".join([
        "class A {",                                                      # 1
        "    // bbtg-eval:ignore event-declared tagged by the base class",  # 2
        "    @Test",                                                      # 3
        "    @Slow",                                                      # 4
        "    void first() {}",                                            # 5
        "    void second() {}",                                           # 6
        "}",
    ])
    inside = Finding("event-declared", "block", "A.java", 5, "m", anchor=(3, 5))
    elsewhere = Finding("event-declared", "block", "A.java", 6, "m", anchor=(6, 6))
    other_rule = Finding("db-compare", "block", "A.java", 5, "m", anchor=(3, 5))
    kept, ignored = apply_ignores([inside, elsewhere, other_rule], {"A.java": {2: source.split("\n")[1].strip()}})
    assert kept == [elsewhere, other_rule]
    assert ignored == 1
