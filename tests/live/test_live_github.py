"""REQ-271: the `github` store reads a real public pull request, octocat/Hello-World #8, without a token.

GitHub gives 60 requests an hour to this computer without one: the plain answers are fetched once for the module."""
from __future__ import annotations

import pytest

from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters.github import GithubAdapter
from tests.live.plain import github_get_all, moment

REPO = "octocat/Hello-World"
PULL = "pulls/8"


@pytest.fixture(scope="module")
def plain() -> dict:
    return {"body": github_get_all(f"/repos/{REPO}/issues/8"),
            "pull": github_get_all(f"/repos/{REPO}/pulls/8"),
            "comments": github_get_all(f"/repos/{REPO}/issues/8/comments"),
            "review_comments": github_get_all(f"/repos/{REPO}/pulls/8/comments"),
            "reviews": github_get_all(f"/repos/{REPO}/pulls/8/reviews")}


@pytest.fixture
def store(tmp_path) -> GithubAdapter:
    config = StoreConfig(name="live-github", kind="github", version="2022-11-28", access="read_only", service=None,
                         options={"repo": REPO})
    return GithubAdapter(config, StoreRuntime(workdir=tmp_path, state_dir=tmp_path, run_id="live"))


def login(row: dict) -> str | None:
    return (row["user"] or {}).get("login")   # a deleted account is null: the author is then null as well


def test_req271_a_public_pull_request_is_read(store, plain):
    submitted = {row["id"]: row for row in plain["reviews"] if row.get("submitted_at")}
    assert plain["comments"] and submitted and plain["review_comments"], "the sample has all three kinds"

    def review_comment_written(row: dict):
        review = submitted.get(row.get("pull_request_review_id"))   # an old comment may be on no review
        return moment(row["created_at"]) if review is None else max(moment(row["created_at"]),
                                                                    moment(review["submitted_at"]))

    expected = {PULL: ("pull_request", login(plain["body"]), moment(plain["body"]["created_at"])),
                **{f"{PULL}/comments/{row['id']}": ("comment", login(row), moment(row["created_at"]))
                   for row in plain["comments"]},
                **{f"{PULL}/reviews/{id}": ("review", login(row), moment(row["submitted_at"]))
                   for id, row in submitted.items()},
                **{f"{PULL}/review_comments/{row['id']}": ("comment", login(row),
                                                           review_comment_written(row))
                   for row in plain["review_comments"]}}
    listed = {each.id: each for each in store.list(f"in:{PULL}")}
    assert set(listed) == set(expected)
    for item_id, (kind, author, written_at) in expected.items():
        summary = listed[item_id]
        assert (summary.kind, summary.author, moment(summary.written_at)) == (kind, author, written_at), item_id

    body = store.read(PULL)
    assert body.raw == (plain["body"]["body"] or "")
    assert body.title == plain["body"]["title"]
    assert body.attributes["state"] == ("merged" if plain["pull"]["merged_at"] else plain["pull"]["state"])
    assert body.attributes["url"] == plain["body"]["html_url"]

    comment_row = plain["comments"][0]
    comment = store.read(f"{PULL}/comments/{comment_row['id']}")
    assert comment.raw == (comment_row["body"] or "")
    assert comment.links == [{"rel": "parent", "id": PULL}]

    review_id, review_row = next(iter(submitted.items()))
    review = store.read(f"{PULL}/reviews/{review_id}")
    assert review.raw == (review_row["body"] or "")
    assert review.attributes["state"] == review_row["state"]
    assert review.links == [{"rel": "parent", "id": PULL}]

    row = plain["review_comments"][0]
    item_id = f"{PULL}/review_comments/{row['id']}"
    read = store.read(item_id)
    assert read.raw == (row["body"] or "")
    assert read.links == [{"rel": "parent", "id": PULL}]
    assert (read.id, read.kind, read.author, read.written_at) == (
        listed[item_id].id, listed[item_id].kind, listed[item_id].author, listed[item_id].written_at)
