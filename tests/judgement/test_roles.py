"""Under the default policy the main agent only judges. Does a real model still finish the job?

Costs money: one run of the new-change context per repeat (BBTG_REPEAT, default 5).
"""
import pytest

from tests.judgement.roles import check_req105
from tests.judgement.runner import repeat, request_text

pytestmark = pytest.mark.judgement


def test_req105_new_change_is_done_by_sessions_judged_by_another_and_committed_by_the_main_agent():
    repeat("req105-roles", check_req105, base="baseline", request=request_text("j1"))
