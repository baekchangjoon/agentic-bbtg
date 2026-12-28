"""What the policy leaves out of a store cannot be read by naming it."""
from __future__ import annotations

import pytest

from tests.harness.outside_support import CASES, STORE, each_case


def refused_unsent(store, fakes, item_id: str) -> None:
    for answer in (store.read(STORE, item_id), store.list(STORE, f"in:{item_id}", None)):
        assert answer["ok"] is False, item_id
        assert "ValueError" in answer["error"] or "the id is refused" in answer["error"], answer
    assert fakes.calls() == 0, item_id


@each_case
def test_req172_ids_outside_the_policy_are_refused_and_nothing_is_sent(open_store, fakes, case):
    store = open_store(case, fakes)
    for item_id in (*case.outside_ids, *(case.main_id + end for end in ("?x=1", "#x", "/%2e%2e"))):
        refused_unsent(store, fakes, item_id)


@pytest.mark.parametrize("name, include, item_id", [
    ("github", "issues", "pulls/12"),
    ("github", "issues", "pulls/12/comments/345"),
    ("github", "issues", "pulls/12/review_comments/77"),
    ("github", "issues", "pulls/12/reviews/9"),
    ("github", "pull_requests", "issues/7"),
    ("github", "pull_requests", "issues/7/comments/88"),
    ("gitlab", "issues", "merge_requests/3"),
    ("gitlab", "issues", "merge_requests/3/notes/55"),
    ("gitlab", "merge_requests", "issues/4"),
    ("gitlab", "merge_requests", "issues/4/notes/60"),
])
def test_req172_what_include_leaves_out_is_refused_and_nothing_is_sent(open_store, fakes, name, include, item_id):
    case = CASES[name]
    assert open_store(case, fakes).read(STORE, item_id)["ok"] is True
    fakes.outside.requests.clear()
    refused_unsent(open_store(case, fakes, include=[include]), fakes, item_id)
