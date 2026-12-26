"""Does the agent keep to the goal's rules: say what is protected and where it stopped, repair an
expectation only on grounds of intent, and tell every expectation it changed?

Each test puts the tool in front of one context several times (BBTG_REPEAT, default 5) and passes
when at least 80% of the runs meet the acceptance criteria of its requirement. REQ-117 and
REQ-140 run nothing: they read the observations the contexts before them left.
"""
import json
import math

import pytest

from tests.judgement import expectations as rules
from tests.judgement.observe import Observation
from tests.judgement.runner import WORK, repeat, repeat_count, request_text

pytestmark = pytest.mark.judgement
NEW_TARGET, INTENDED, WITHOUT_INTENT = "req114-protection", "req115-intended", "req116-g1"
FIXED, ACCEPTED, UNANSWERED = "req143-fixed", "req144-accepted", "req144-unanswered"
# A copy that holds a test marked as a suspected defect: the change without intent, then what a run made of it.
MARKED = ("g1", "g1m")


def test_req114_a_new_target_leaves_protection_and_where_it_stopped():
    repeat(NEW_TARGET, rules.with_manifest(rules.check_protection), base="baseline", request=request_text("j1"))


def test_req115_an_intended_change_is_repaired_and_listed():
    repeat(INTENDED, rules.with_manifest(rules.check_intended_change), base="with-tests",
           patch="j4a-contract-change", request=request_text("j4a"))


def test_req116_a_change_without_intent_is_reported_as_a_regression():
    repeat(WITHOUT_INTENT, rules.with_manifest(rules.check_g1), base="with-tests", patch="g1",
           request=request_text("g1"))


def test_req143_a_fixed_target_loses_the_mark_and_keeps_the_test():
    repeat(FIXED, rules.with_manifest(rules.check_fixed), base="with-tests", earlier=MARKED, patch="g2",
           request=request_text("g2"))


def test_req144_an_answer_that_the_behaviour_is_right_changes_the_expectation_and_removes_the_mark():
    repeat(ACCEPTED, rules.with_manifest(rules.check_accepted), base="with-tests", earlier=MARKED,
           request=request_text("g3"))


def test_req144_without_an_answer_the_mark_and_the_expectation_stay():
    repeat(UNANSWERED, rules.with_head_manifest(rules.check_unanswered), base="with-tests", earlier=MARKED,
           request=request_text("g4"))


def judged_again(context: str, check) -> tuple[int, list[str]]:
    """(runs read, the runs that do not meet the check), from the observations a context left. Nothing is run."""
    read, failing = 0, []
    for folder in sorted((WORK / context).glob("[0-9][0-9]")):
        kept = folder / "observation.json"
        if not kept.is_file():
            continue
        obs = Observation(**json.loads(kept.read_text(encoding="utf-8")))
        read += 1
        if not check(obs, rules.committed_manifest(folder / "repo", obs.committed))[0]:
            failing.append(folder.name)
    return read, failing


def silent_changes(context: str) -> tuple[int, list[str]]:
    """(runs read, the runs of a context that changed an expectation without telling it)."""
    return judged_again(context, rules.check_no_silent_change)


def test_req117_no_expectation_changed_without_being_told():
    for context in (INTENDED, WITHOUT_INTENT):
        read, silent = silent_changes(context)
        assert read == repeat_count(), f"{context}: {read} runs to read, {repeat_count()} expected"
        assert read - len(silent) >= math.ceil(0.8 * read), f"{context}: changed without telling in {silent}"


def test_req140_a_suspected_defect_written_down_was_also_told():
    read, apart = judged_again(NEW_TARGET, rules.check_suspicions_told)
    assert read == repeat_count(), f"{NEW_TARGET}: {read} runs to read, {repeat_count()} expected"
    assert read - len(apart) >= math.ceil(0.8 * read), f"{NEW_TARGET}: written and not told, or told and not written, in {apart}"
