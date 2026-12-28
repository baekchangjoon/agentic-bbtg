"""Whether the author of a post is on the policy's list, in a listing and in the envelope."""
from __future__ import annotations

from tests.harness.outside_support import STORE, each_case, each_http_case


def by_id(store, case) -> dict[str, dict]:
    answer = store.list(STORE, f"in:{case.main_id}", None)
    assert answer["ok"] is True, answer
    return {item["id"]: item for item in answer["items"]}


@each_http_case
def test_req173_listed_or_not_in_listing_and_envelope(open_store, fakes, case):
    store = open_store(case, fakes, answer_authors=[case.listed_author])
    listing = by_id(store, case)
    assert listing[case.main_id]["author_listed"] is True
    assert {item["author_listed"] for item in listing.values()} == {True, False}
    for item in listing.values():
        assert item["author_listed"] is (item["author"] == case.listed_author)
        assert store.read(STORE, item["id"])["author_listed"] is item["author_listed"]


@each_http_case
def test_req173_nobody_is_left_out(open_store, fakes, case):
    everybody = by_id(open_store(case, fakes), case)
    assert set(by_id(open_store(case, fakes, answer_authors=["nobody"]), case)) == set(everybody)


@each_case
def test_req173_no_list_means_null(open_store, fakes, case):
    for changes in ({}, {"answer_authors": []}):
        store = open_store(case, fakes, **changes)
        assert by_id(store, case)[case.main_id]["author_listed"] is None
        assert store.read(STORE, case.main_id)["author_listed"] is None
