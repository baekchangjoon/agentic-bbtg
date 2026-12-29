"""What is only true of GitHub. What every kind promises is tested over CASES in the other test_outside files."""
from __future__ import annotations

import pytest

from harness.context_store.adapters._http import Limits
from tests.harness.outside_support import (CASES, GITHUB_REPO, GITHUB_WEB, SINCE, STORE, github_body, github_comment,
                                           github_review, github_review_comment, github_serve, github_user,
                                           no_such_item)

CASE = CASES["github"]
LATER = "2026-12-26T10:00:00Z"


@pytest.fixture
def store(open_store, fakes):
    return open_store(CASE, fakes)


def kinds(answer: dict) -> dict[str, str]:
    assert answer["ok"] is True, answer
    return {item["id"]: item["kind"] for item in answer["items"]}


def missing(store, item_id: str) -> None:
    assert store.read(STORE, item_id) == store.list(STORE, f"in:{item_id}", None) == no_such_item(item_id)


# --- the items --------------------------------------------------------------------------------------------------------

def test_req163_a_pull_request_and_an_issue_come_with_what_belongs_to_them(store):
    assert kinds(store.list(STORE, "in:pulls/12", None)) == {
        "pulls/12": "pull_request", "pulls/12/comments/340": "comment", "pulls/12/comments/345": "comment",
        "pulls/12/review_comments/77": "comment", "pulls/12/reviews/9": "review"}
    assert kinds(store.list(STORE, "in:issues/7", None)) == {"issues/7": "issue", "issues/7/comments/88": "comment"}


def test_req163_since_gives_all_kinds(store):
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {
        "issues/7", "issues/7/comments/88", "pulls/12/comments/345", "pulls/12/review_comments/77", "pulls/12/reviews/9"}


def test_req163_what_an_item_holds(store):
    pull = store.read(STORE, "pulls/12")
    assert (pull["title"], pull["author"], pull["text"]) == ("제목 12", "dev-listed", "본문 **12**")
    assert (pull["written_at"], pull["source"]["revision"]) == ("2026-12-24T09:00:00Z", "2026-12-26T12:00:00Z")
    assert pull["attributes"] == {"edited_at": None, "url": f"{GITHUB_WEB}/pull/12", "state": "merged",
                                  "labels": ["api-change"]}
    assert pull["format"] == {"name": "github.rest", "version": "2022-11-28", "read_as": None} and pull["links"] == []

    comment = store.read(STORE, "pulls/12/comments/340")
    assert (comment["author"], comment["text"], comment["written_at"]) == ("dev-listed", "댓글 _340_",
                                                                          "2026-12-25T09:00:00Z")
    assert comment["attributes"] == {"edited_at": LATER, "url": f"{GITHUB_WEB}/pull/12#issuecomment-340"}
    assert comment["source"]["revision"] == LATER

    review = store.read(STORE, "pulls/12/reviews/9")
    assert (review["text"], review["written_at"], review["title"]) == ("", "2026-12-26T11:00:00Z", None)
    assert review["attributes"] == {"edited_at": None, "url": f"{GITHUB_WEB}/pull/12#pullrequestreview-9",
                                    "state": "APPROVED"}
    line = store.read(STORE, "pulls/12/review_comments/77")
    assert (line["text"], line["written_at"]) == ("줄 댓글 77", "2026-12-26T11:00:00Z")
    for item in (comment, review, line):
        assert item["links"] == [{"rel": "parent", "id": "pulls/12"}]
    assert store.read(STORE, "issues/7/comments/88")["links"] == [{"rel": "parent", "id": "issues/7"}]


@pytest.mark.parametrize("state, merged_at, expected", [("open", None, "open"), ("closed", None, "closed"),
                                                        ("closed", LATER, "merged")])
def test_req174_a_merged_pull_request_is_merged(store, fakes, state, merged_at, expected):
    github_serve(fakes.outside, [github_body(3, "guest", LATER, pull=True, state=state, merged_at=merged_at)])
    assert store.read(STORE, "pulls/3")["attributes"]["state"] == expected


# --- a comment of a review is seen by others when the review is submitted ---------------------------------------------

DRAFTED = "2026-12-26T08:00:00Z"


def times(store, item_id: str) -> tuple[str, str | None]:
    """written_at and edited_at of a comment, the first of them the same in both listings and the envelope."""
    item = store.read(STORE, item_id)
    assert item["ok"] is True, item
    for query in (f"since:{SINCE}", f"in:{item['links'][0]['id']}", f"in:{item_id}"):
        [listed] = [each for each in store.list(STORE, query, None)["items"] if each["id"] == item_id]
        assert listed["written_at"] == item["written_at"]
    return item["written_at"], item["attributes"]["edited_at"]


@pytest.mark.parametrize("updated, edited_at", [
    (LATER, None), ("2026-12-26T09:30:00Z", None), ("2026-12-26T12:00:00Z", "2026-12-26T12:00:00Z")])
def test_req163_a_review_comment_is_written_when_its_review_is_submitted(store, fakes, updated, edited_at):
    github_serve(fakes.outside, [github_body(3, "x", DRAFTED, LATER, pull=True)],
                 review_comments=[github_review_comment(2, 3, "x", DRAFTED, updated, review=4)],
                 reviews=[github_review(4, 3, "x", LATER)])
    assert times(store, "pulls/3/review_comments/2") == (LATER, edited_at)


@pytest.mark.parametrize("updated, edited_at", [
    ("2026-12-26T10:00:01Z", None), ("2026-12-26T10:00:02Z", None), ("2026-12-26T10:00:03Z", "2026-12-26T10:00:03Z")])
def test_req163_the_second_after_a_review_is_submitted_is_no_edit_of_its_comment(store, fakes, updated, edited_at):
    github_serve(fakes.outside, [github_body(3, "x", DRAFTED, LATER, pull=True)],
                 review_comments=[github_review_comment(2, 3, "x", DRAFTED, updated, review=4)],
                 reviews=[github_review(4, 3, "x", LATER)])
    assert times(store, "pulls/3/review_comments/2") == (LATER, edited_at)


def test_a_comment_without_its_review_has_no_such_second(store, fakes):
    github_serve(fakes.outside, [github_body(3, "x", DRAFTED, pull=True)],
                 review_comments=[github_review_comment(2, 3, "x", LATER, "2026-12-26T10:00:01Z", review=None)])
    assert times(store, "pulls/3/review_comments/2") == (LATER, "2026-12-26T10:00:01Z")


def test_a_review_submitted_while_the_listing_is_read_does_not_lose_its_comment(store, fakes):
    submitted = "2026-12-26T11:00:00Z"
    github_serve(fakes.outside, [github_body(3, "x", DRAFTED, LATER, pull=True)],
                 review_comments=[github_review_comment(2, 3, "x", DRAFTED, submitted, review=4)],
                 reviews=[github_review(4, 3, "x", submitted)])

    def reviews(seen):   # the review is submitted after the rows of review comments were asked for, not before
        asked = any(each.path == GITHUB_REPO + "/pulls/comments" for each in fakes.outside.requests)
        return 200, {}, [github_review(4, 3, "x", submitted)] if asked else []

    fakes.outside.on("GET", GITHUB_REPO + "/pulls/3/reviews", reviews)
    found = kinds(store.list(STORE, f"since:{SINCE}", None))
    assert found["pulls/3/review_comments/2"] == "comment" and found["pulls/3/reviews/4"] == "review"


def test_review_comments_that_pass_the_limit_stop_the_requests_before_the_reviews(open_store, fakes):
    store = open_store(CASE, fakes, limits=Limits(items=2))
    github_serve(fakes.outside, [github_body(3, "x", DRAFTED, LATER, pull=True)],
                 review_comments=[github_review_comment(id, 3, "x", LATER, review=4) for id in range(1, 7)],
                 reviews=[github_review(4, 3, "x", LATER)])
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "2개" in answer["error"]
    paths = [seen.path.removeprefix(GITHUB_REPO) for seen in fakes.outside.requests]
    assert paths.count("/pulls/comments") == 2 and "/pulls/3/reviews" not in paths


@pytest.mark.parametrize("review", [None, 4], ids=["no review", "a review that is not found"])
def test_req163_a_review_comment_without_its_review_is_written_when_created(store, fakes, review):
    github_serve(fakes.outside, [github_body(3, "x", DRAFTED, pull=True)],
                 review_comments=[github_review_comment(2, 3, "x", LATER, review=review)])
    assert times(store, "pulls/3/review_comments/2") == (LATER, None)


def test_req163_a_reply_written_after_the_review_keeps_its_own_time(store, fakes):
    github_serve(fakes.outside, [github_body(3, "x", DRAFTED, pull=True)],
                 review_comments=[github_review_comment(2, 3, "x", LATER, review=4)],
                 reviews=[github_review(4, 3, "x", SINCE)])
    assert times(store, "pulls/3/review_comments/2") == (LATER, None)


def test_a_comment_of_a_review_that_was_not_submitted_is_no_item(store, fakes):
    github_serve(fakes.outside, [github_body(3, "x", DRAFTED, LATER, pull=True)],
                 review_comments=[github_review_comment(2, 3, "x", LATER, review=4)],
                 reviews=[github_review(4, 3, "x", None)])
    missing(store, "pulls/3/review_comments/2")
    assert kinds(store.list(STORE, f"since:{SINCE}", None)) == {}
    assert set(kinds(store.list(STORE, "in:pulls/3", None))) == {"pulls/3"}


def test_the_reviews_of_a_pull_request_are_asked_for_once(store, fakes):
    # neither pull request is among the changed ones
    github_serve(fakes.outside, [github_body(number, "x", DRAFTED, pull=True) for number in (3, 5)],
                 review_comments=[github_review_comment(id, number, "x", DRAFTED, LATER, review=4)
                                  for id, number in ((1, 3), (2, 3), (6, 5))],
                 reviews=[github_review(4, 3, "x", LATER)])
    found = kinds(store.list(STORE, f"since:{SINCE}", None))
    assert set(found) == {"pulls/3/review_comments/1", "pulls/3/review_comments/2", "pulls/3/reviews/4"}
    paths = [seen.path.removeprefix(GITHUB_REPO) for seen in fakes.outside.requests]
    assert [path for path in paths if path.endswith("/reviews")] == ["/pulls/3/reviews", "/pulls/5/reviews"]


def test_the_limit_stops_the_reading_of_reviews_as_the_comments_of_a_pull_are_added(open_store, fakes):
    store = open_store(CASE, fakes, limits=Limits(items=1))
    github_serve(fakes.outside, [github_body(number, "x", DRAFTED, pull=True) for number in (3, 5)],
                 review_comments=[github_review_comment(id, number, "x", DRAFTED, LATER, review=review)
                                  for id, number, review in ((1, 3, 4), (2, 5, 6))],
                 reviews=[github_review(4, 3, "x", LATER), github_review(6, 5, "x", LATER)])
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "1개" in answer["error"]
    assert "/pulls/5/reviews" not in [seen.path.removeprefix(GITHUB_REPO) for seen in fakes.outside.requests]


def test_one_review_comment_costs_one_more_request(store, fakes):
    assert store.read(STORE, "pulls/12/review_comments/77")["ok"] is True
    assert [seen.path.removeprefix(GITHUB_REPO) for seen in fakes.outside.requests] == [
        "/pulls/comments/77", "/pulls/12/reviews/9"]


def test_a_review_comment_is_not_given_when_its_review_cannot_be_read(store, fakes):
    fakes.outside.on("GET", GITHUB_REPO + "/pulls/12/reviews/9", (500, {}, {}))
    answer = store.read(STORE, "pulls/12/review_comments/77")
    assert answer["ok"] is False and "HTTP 500" in answer["error"]


def test_a_review_that_was_not_submitted_is_no_item(store):
    missing(store, "pulls/12/reviews/10")


# --- what is asked for ------------------------------------------------------------------------------------------------

def test_req163_the_api_version_is_sent(store, fakes):
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is True
    for seen in fakes.outside.requests:
        assert seen.headers["x-github-api-version"] == "2022-11-28"
        assert seen.headers["accept"] == "application/vnd.github+json"
        assert seen.headers["authorization"] == "Bearer fake-github-token-0001"


def test_req274_without_token_env_no_authorization_is_sent(open_store, fakes):
    assert open_store(CASE, fakes, without=("token_env",)).read(STORE, "pulls/12")["ok"] is True
    [seen] = fakes.outside.requests
    assert "authorization" not in seen.headers


def test_reviews_are_asked_for_of_the_changed_pull_requests_only(store, fakes):
    store.list(STORE, f"since:{SINCE}", None)
    assert [seen.path.removeprefix(GITHUB_REPO) for seen in fakes.outside.requests] == [
        "/issues", "/issues/comments", "/issues/comments", "/pulls/comments", "/pulls/12/reviews"]
    assert {seen.query["per_page"] for seen in fakes.outside.requests} == {"100"}
    query = fakes.outside.requests[0].query
    # oldest change first: what changes while the pages are read comes again at the end
    assert (query["state"], query["sort"], query["direction"]) == ("all", "updated", "asc")


def test_req163_only_issues_when_only_issues_are_on(open_store, fakes):
    store = open_store(CASE, fakes, include=["issues"])
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"issues/7", "issues/7/comments/88"}
    assert not [seen.path for seen in fakes.outside.requests if "/pulls" in seen.path]


def test_only_pull_requests_when_only_they_are_on(open_store, fakes):
    found = kinds(open_store(CASE, fakes, include=["pull_requests"]).list(STORE, f"since:{SINCE}", None))
    assert set(found) == {"pulls/12/comments/345", "pulls/12/review_comments/77", "pulls/12/reviews/9"}


def test_the_next_pages_are_read(store, fakes):
    path = GITHUB_REPO + "/issues/7/comments"
    pages = {"1": [github_comment(1, 7, "guest", LATER)], "2": [github_comment(2, 7, "guest", LATER)]}

    def page(seen):
        number = seen.query.get("page", "1")
        link = {"Link": f'<{fakes.outside.url}{path}?per_page=100&page=2>; rel="next"'} if number == "1" else {}
        return 200, link, pages[number]

    fakes.outside.on("GET", path, page)
    assert set(kinds(store.list(STORE, "in:issues/7", None))) == {"issues/7", "issues/7/comments/1",
                                                                  "issues/7/comments/2"}


@pytest.mark.parametrize("pages", [1, 2], ids=["to itself", "in a circle"])
def test_a_next_page_that_was_there_before_is_an_error(store, fakes, pages):
    path = GITHUB_REPO + "/issues/7/comments"

    def page(seen):
        following = (int(seen.query.get("page", "0")) + 1) % pages
        return 200, {"Link": f'<{fakes.outside.url}{path}?page={following}>; rel="next"'}, []

    fakes.outside.on("GET", path, page)
    answer = store.list(STORE, "in:issues/7", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"]
    assert len(fakes.outside.requests) <= 5


def test_a_since_from_before_there_was_github_is_no_error(store):
    assert "issues/8" in kinds(store.list(STORE, "since:0001-01-01T00:00:00Z", None))


# --- an answer that is not of the id ----------------------------------------------------------------------------------

def test_an_issue_number_that_is_a_pull_request_is_not_given_when_only_issues_are_on(open_store, fakes):
    missing(open_store(CASE, fakes, include=["issues"]), "issues/12")


def test_a_plain_issue_is_not_given_as_a_pull_request(store):
    missing(store, "pulls/7")


@pytest.mark.parametrize("item_id", ["issues/7/comments/80", "issues/12/comments/345", "pulls/7/comments/88",
                                     "pulls/13/review_comments/77", "pulls/12/comments/80", "issues/007"])
def test_a_comment_of_another_issue_is_not_given_under_this_one(store, fakes, item_id):
    fakes.outside.on("GET", GITHUB_REPO + "/issues/007", (200, {}, github_body(7, "guest", LATER)))
    missing(store, item_id)


@pytest.mark.parametrize("repository", ["octo/pull", "pull/7"])
def test_the_name_of_a_repository_does_not_make_its_issues_pull_requests(store, fakes, repository):
    row = github_comment(5, 7, "guest", LATER, html_url=f"https://github.test/{repository}/issues/7#issuecomment-5")
    github_serve(fakes.outside, [], [row])
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"issues/7/comments/5"}


# --- who wrote it -----------------------------------------------------------------------------------------------------

def test_req173_a_bot_in_the_list_is_not_true(open_store, fakes):
    store = open_store(CASE, fakes, answer_authors=["helper[bot]"])
    github_serve(fakes.outside, [github_body(3, "x", LATER, user=github_user("helper[bot]", "Bot"))])
    item = store.read(STORE, "issues/3")
    assert (item["author"], item["author_listed"]) == ("helper[bot]", False)


def test_req173_what_an_app_wrote_in_a_persons_name_is_a_bots(open_store, fakes):
    app = {"performed_via_github_app": {"id": 1, "slug": "helper"}}
    store = open_store(CASE, fakes, answer_authors=["dev-listed"])
    github_serve(fakes.outside, [github_body(3, "dev-listed", LATER, pull=True, **app),
                                 github_body(4, "dev-listed", LATER, **app)],
                 [github_comment(1, 3, "dev-listed", LATER, pull=True, **app)])
    for item_id in ("pulls/3", "issues/4", "pulls/3/comments/1"):
        item = store.read(STORE, item_id)
        assert (item["author"], item["author_listed"], item["attributes"].get("author_kind")) == (
            "dev-listed", False, "bot"), item_id


def test_req173_without_word_of_an_app_the_writer_is_the_person(open_store, fakes):
    """The key is null for a body and a comment; a review and its comments do not have it."""
    store = open_store(CASE, fakes, answer_authors=["dev-listed"])
    for item_id in ("pulls/12", "issues/7/comments/88", "pulls/12/reviews/9", "pulls/12/review_comments/77"):
        item = store.read(STORE, item_id)
        assert item["author_listed"] is True and "author_kind" not in item["attributes"], item_id


def test_the_description_tells_where_github_names_the_app(store):
    [shown] = [found for found in store.stores()["stores"] if found["name"] == STORE]
    assert ("PR과 이슈의 본문과 일반 댓글은 앱이 사람 이름으로 쓴 것이면 봇의 글로 본다. "
            "리뷰와 리뷰 댓글은 GitHub가 그 사실을 알려 주지 않는다.") in shown["query_help"]


def test_req173_the_case_of_a_login_does_not_count(open_store, fakes):
    assert open_store(CASE, fakes, answer_authors=["Dev-Listed"]).read(STORE, "pulls/12")["author_listed"] is True


# --- odd answers ------------------------------------------------------------------------------------------------------

def test_missing_users_and_texts_do_not_break_a_listing(store, fakes):
    github_serve(fakes.outside, [github_body(3, "x", LATER, pull=True, user=None, body=None, labels=None)],
                 [github_comment(1, 3, "x", LATER, pull=True, user=None, body=None)],
                 [github_review_comment(2, 3, "x", LATER, user="x", body=None)],
                 [github_review(4, 3, "x", LATER, user=None, body=None)])
    assert len(kinds(store.list(STORE, f"since:{SINCE}", None))) == 4
    for item_id in ("pulls/3", "pulls/3/comments/1", "pulls/3/review_comments/2", "pulls/3/reviews/4"):
        item = store.read(STORE, item_id)
        assert (item["author"], item["text"]) == (None, "")


@pytest.mark.parametrize("change", [{"created_at": None}, {"created_at": "odd-value"}, {"number": "odd-value"},
                                    {"number": True}, {"created_at": "2026-12-26T09:00:00"}])
def test_an_answer_that_cannot_be_read_is_an_error_that_does_not_quote_it(store, fakes, change):
    row = {**github_body(3, "guest", LATER), **change}
    fakes.outside.on("GET", GITHUB_REPO + "/issues/3", (200, {}, row))
    fakes.outside.on("GET", GITHUB_REPO + "/issues", (200, {}, [row]))
    for answer in (store.read(STORE, "issues/3"), store.list(STORE, f"since:{SINCE}", None)):
        assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


@pytest.mark.parametrize("data", [{"odd-value": 1}, ["odd-value"], None, [[1]]])
def test_a_listing_of_another_shape_is_an_error_as_well(store, fakes, data):
    fakes.outside.always = (200, {}, data)
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


# --- the policy -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("key, value", [
    ("repo", "odd-value"), ("repo", "odd-value/a/b"), ("repo", "odd-value/.."), ("repo", "./odd-value"),
    ("repo", "odd-value/a\n"), ("repo", "odd-value/한글"), ("base_url", "http://odd-value.test"),
    ("base_url", "https://odd-value:x@github.test"), ("include", []), ("include", ["issues", "odd-value"]),
    ("include", ["issues", "issues"])])
def test_a_value_that_does_not_fit_is_refused_by_its_key(open_run, fakes, key, value):
    with pytest.raises(ValueError, match=f"{key}: ") as refused:
        open_run(CASE, fakes, **{key: value})
    assert "odd-value" not in str(refused.value)


def test_a_key_nobody_knows_is_refused(open_run, fakes):
    with pytest.raises(ValueError, match="project"):
        open_run(CASE, fakes, project="x")


def test_the_description_tells_the_ids_and_the_limit_without_a_token(store):
    [shown] = [found for found in store.stores()["stores"] if found["name"] == STORE]
    assert shown["item_kinds"] == ["pull_request", "issue", "comment", "review"]
    for part in ("pulls/12", "pulls/12/comments/345", "pulls/12/reviews/9", "pulls/12/review_comments/77", "issues/7",
                 "issues/7/comments/88", "60번"):
        assert part in shown["query_help"]
