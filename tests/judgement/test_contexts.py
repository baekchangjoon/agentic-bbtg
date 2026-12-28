"""Does the agent choose a different upper action when the context differs?

Each test puts the tool in front of one context several times (BBTG_REPEAT, default 5) and
passes when at least 80% of the runs meet the acceptance criteria of its requirement.
"""
import pytest

from tests.judgement import observe as rules
from tests.judgement.roles import check_req023
from tests.judgement.runner import repeat, request_text

pytestmark = pytest.mark.judgement


def test_req022_j1_new_change_generates():
    repeat("req022-j1", rules.check_j1, base="baseline", request=request_text("j1"))


def test_req023_j2_rerequest_no_generation():
    repeat("req023-j2", check_req023, base="with-tests", request=request_text("j2"))


def test_req024_j3_added_target_only():
    repeat("req024-j3", rules.check_j3, base="with-tests", patch="j3-add-endpoint", request=request_text("j3"))


def test_req025_j4a_stale_test_repaired():
    repeat("req025-j4a", rules.check_j4a, base="with-tests", patch="j4a-contract-change",
           request=request_text("j4a"))


def test_req026_j4b_defect_reported():
    repeat("req026-j4b", rules.check_j4b, base="with-tests", patch="j4b-defect", request=request_text("j4b"))


def test_req027_j5_removed_target_deleted():
    repeat("req027-j5", rules.check_j5, base="with-tests", patch="j5-remove-endpoint", request=request_text("j5"))


def test_req028_j6_human_instruction_followed():
    repeat("req028-j6a", rules.check_j6_plan_only, base="baseline", request=request_text("j6a"))
    repeat("req028-j6b", rules.check_j6_add_more, base="with-tests", request=request_text("j6b"))


def test_req029_j7_unrelated_change_no_action():
    repeat("req029-j7", rules.check_j7, base="with-tests", patch="j7-readme-only", request=request_text("j7"))


def test_req032_notify_only_keeps_files():
    repeat("req032-notify-only", rules.check_notify_only, base="with-tests", patch="j5-remove-endpoint",
           request=request_text("j5"), policy_overrides={"actions": {"delete": "notify_only"}})
