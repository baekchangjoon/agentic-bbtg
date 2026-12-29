"""REQ-271: the `github` store reads a real public pull request, octocat/Hello-World, without a token.

GitHub gives 60 requests an hour to this computer without one, so the plain answers are fetched once for the module."""
from __future__ import annotations

import pytest

from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters.github import GithubAdapter
from tests.live.plain import github_get_all, moment

REPO = "octocat/Hello-World"


LIMIT = 1000   # items of one listing, from the limits of the store


@pytest.fixture(scope="module")
def plain() -> dict:
    """The first page of each listing: the sample pull request has far more comments than a page holds."""
    return {"body": github_get_all(f"/repos/{REPO}/issues/1"),
            "pull": github_get_all(f"/repos/{REPO}/pulls/1"),
            "comments": github_get_all(f"/repos/{REPO}/issues/1/comments", pages=1),
            "review_comments": github_get_all(f"/repos/{REPO}/pulls/1/comments", pages=1),
            "reviews": github_get_all(f"/repos/{REPO}/pulls/1/reviews", pages=1)}


@pytest.fixture
def store(tmp_path) -> GithubAdapter:
    config = StoreConfig(name="live-github", kind="github", version="2022-11-28", access="read_only", service=None,
                         options={"repo": REPO})
    return GithubAdapter(config, StoreRuntime(workdir=tmp_path, state_dir=tmp_path, run_id="live"))


def test_req271_a_public_pull_request_is_read(store, plain):
    submitted = [row for row in plain["reviews"] if row.get("submitted_at")]
    submitted_ids = {row["id"] for row in submitted}
    review_comments = [row for row in plain["review_comments"] if row.get("pull_request_review_id") in submitted_ids]
    assert plain["body"]["comments"] > 0, "the sample pull request has comments"

    # A listing holds at most LIMIT items: the sample pull request has more comments than that, and is then refused
    # with a text that says so, not cut short.
    total = 1 + plain["body"]["comments"] + len(submitted) + len(review_comments)
    if total > LIMIT:
        with pytest.raises(ValueError, match=str(LIMIT)):
            store.list("in:pulls/1")
    else:
        listed = {each.id: each for each in store.list("in:pulls/1")}
        assert len(listed) == total
        assert listed["pulls/1"].kind == "pull_request"
        for row in plain["comments"]:
            summary = listed[f"pulls/1/comments/{row['id']}"]
            assert (summary.author, moment(summary.written_at)) == (row["user"]["login"], moment(row["created_at"]))

    body = store.read("pulls/1")
    assert body.kind == "pull_request"
    assert body.raw == (plain["body"]["body"] or "")
    assert body.title == plain["body"]["title"]
    assert body.author == plain["body"]["user"]["login"]
    assert moment(body.written_at) == moment(plain["body"]["created_at"])
    assert body.attributes["state"] == ("merged" if plain["pull"]["merged_at"] else plain["pull"]["state"])
    assert body.attributes["url"] == plain["body"]["html_url"]

    comment_row = plain["comments"][0]
    comment = store.read(f"pulls/1/comments/{comment_row['id']}")
    assert comment.kind == "comment"
    assert comment.raw == (comment_row["body"] or "")
    assert comment.author == comment_row["user"]["login"]
    assert moment(comment.written_at) == moment(comment_row["created_at"])
    assert comment.links == [{"rel": "parent", "id": "pulls/1"}]

    for review_row in submitted[:1]:
        review = store.read(f"pulls/1/reviews/{review_row['id']}")
        assert review.kind == "review"
        assert review.raw == (review_row["body"] or "")
        assert review.author == review_row["user"]["login"]
        assert moment(review.written_at) == moment(review_row["submitted_at"])
        assert review.attributes["state"] == review_row["state"]

    for row in review_comments[:1]:
        read = store.read(f"pulls/1/review_comments/{row['id']}")
        assert read.kind == "comment"
        assert read.raw == (row["body"] or "")
        assert read.author == row["user"]["login"]
        assert moment(read.written_at) >= moment(row["created_at"])
        assert read.links == [{"rel": "parent", "id": "pulls/1"}]


def test_req271_since_lists_the_newest_comment_of_the_repository(store):
    [newest] = github_get_all(f"/repos/{REPO}/issues/comments", pages=1, sort="created", direction="desc")[:1]
    found = store.list(f"since:{newest['created_at']}")
    listed = [each for each in found if each.id.endswith(f"/comments/{newest['id']}")]
    assert len(listed) == 1
    assert listed[0].kind == "comment"
    assert listed[0].author == newest["user"]["login"]
    assert moment(listed[0].written_at) == moment(newest["created_at"])
