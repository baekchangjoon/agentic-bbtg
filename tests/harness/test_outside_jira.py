"""What is only true of Jira Cloud, and of its ADF. What every kind promises is tested over CASES in the other
test_outside files."""
from __future__ import annotations

import base64

import pytest

from harness.context_store.adapters._http import Limits
from harness.context_store.adapters._text import adf_to_text
from tests.harness.outside_support import (CASES, JIRA_API, SINCE, STORE, jira_adf, jira_comment, jira_person,
                                           jira_serve, jira_ticket, jira_time)

CASE = CASES["jira"]
LATER = "2026-12-26T10:00:00Z"


@pytest.fixture
def store(open_store, fakes):
    return open_store(CASE, fakes)


def kinds(answer: dict) -> dict[str, str]:
    assert answer["ok"] is True, answer
    return {item["id"]: item["kind"] for item in answer["items"]}


def missing(store, item_id: str) -> None:
    answer = store.read(STORE, item_id)
    assert answer == {"ok": False, "error": f"there is no item {item_id!r} in the store {STORE!r}"}
    assert store.list(STORE, f"in:{item_id}", None)["ok"] is False


def paths(fakes) -> list[str]:
    """What was asked for, after the address of the API."""
    return [seen.path.removeprefix(JIRA_API) for seen in fakes.outside.requests]


def text(*content, type: str = "paragraph", **more) -> dict:
    return {"type": type, "content": list(content), **more}


def word(value: str, *marks: dict) -> dict:
    return {"type": "text", "text": value, **({"marks": list(marks)} if marks else {})}


def link(address: str) -> dict:
    return {"type": "link", "attrs": {"href": address}}


def doc(*content) -> dict:
    return {"type": "doc", "version": 1, "content": list(content)}


ADF = doc(
    text(word("안녕 "), {"type": "mention", "attrs": {"id": "acc-1", "text": "@Alice Kim"}}),
    text(word("자세한 것은 "), word("문서", link("https://example.com/d"))),
    text(text(text(word("하나")), type="listItem"), text(text(word("둘")), type="listItem"), type="bulletList"),
    {"type": "codeBlock", "attrs": {"language": "java"}, "content": [word("code();")]},
    text(text(text(text(word("칸1")), type="tableHeader"), text(text(word("칸2")), type="tableCell"),
              type="tableRow"), type="table"))


# --- the items --------------------------------------------------------------------------------------------------------

def test_req165_a_ticket_and_its_comments(store):
    assert kinds(store.list(STORE, "in:issues/ORD-12", None)) == {
        "issues/ORD-12": "ticket", "issues/ORD-12/comments/10001": "comment", "issues/ORD-12/comments/10002": "comment",
        "issues/ORD-12/comments/10003": "comment", "issues/ORD-12/comments/10004": "comment",
        "issues/ORD-12/comments/10005": "comment"}


def test_req165_what_a_ticket_holds(store, fakes):
    ticket = store.read(STORE, "issues/ORD-12")
    assert (ticket["kind"], ticket["title"], ticket["author"], ticket["text"]) == (
        "ticket", "제목 ORD-12", "acc-dev-listed", "본문 ORD-12")
    assert (ticket["written_at"], ticket["source"]["revision"]) == ("2026-12-24T09:00:00Z", "2026-12-26T12:00:00Z")
    assert ticket["attributes"] == {"edited_at": None, "url": f"{fakes.outside.url}/browse/ORD-12",
                                    "author_name": "이름 acc-dev-listed", "state": "Done", "labels": ["api-change"],
                                    "attachments": ["log.txt"]}
    assert ticket["format"] == {"name": "jira.cloud", "version": "cloud-3", "read_as": None} and ticket["links"] == []


def test_req165_what_a_comment_holds(store, fakes):
    edited = store.read(STORE, "issues/ORD-12/comments/10001")
    assert (edited["kind"], edited["author"], edited["text"], edited["title"]) == (
        "comment", "acc-dev-listed", "댓글 10001", None)
    assert edited["written_at"] == "2026-12-25T09:00:00Z" and edited["source"]["revision"] == LATER
    assert edited["attributes"] == {"edited_at": LATER, "author_name": "이름 acc-dev-listed",
                                    "url": f"{fakes.outside.url}/browse/ORD-12?focusedCommentId=10001"}
    assert edited["links"] == [{"rel": "parent", "id": "issues/ORD-12"}]
    kept = store.read(STORE, "issues/ORD-12/comments/10002")
    assert kept["attributes"]["edited_at"] is None and kept["source"]["revision"] == SINCE


def test_a_comment_is_not_edited_when_its_two_times_are_one_moment(store, fakes):
    row = {**jira_comment(7, "x", LATER), "updated": jira_time(LATER, "UTC")}   # the same moment, written otherwise
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", LATER)], {"ORD-12": [row]})
    assert store.read(STORE, "issues/ORD-12/comments/7")["attributes"]["edited_at"] is None


def test_req165_the_search_address(store, fakes):
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is True
    assert "/search/jql" in paths(fakes)
    assert not [path for path in paths(fakes) if path.startswith("/search") and path != "/search/jql"]


def test_req165_what_is_asked_for_in_a_since_listing(store, fakes):
    store.list(STORE, "since:2026-12-26T09:00:30.500Z", None)
    first, second = [seen for seen in fakes.outside.requests if seen.path.endswith("/search/jql")]
    # a day before since, to the minute, in UTC digits: the account's zone may be anywhere from -12:00 to +14:00
    assert first.query == {"jql": 'project = "ORD" AND updated >= "2026-12-25 09:00" ORDER BY updated ASC',
                           "fields": "summary,description,creator,created,updated,status,labels,attachment",
                           "maxResults": "100"}
    assert second.query == {**first.query, "nextPageToken": "token-2"}
    comments = [seen.query for seen in fakes.outside.requests if seen.path.endswith("/comment")]
    assert comments and all(query["orderBy"] == "-created" and query["maxResults"] == "100" for query in comments)


def test_a_since_from_before_there_was_jira_is_no_error(store, fakes):
    assert store.list(STORE, "since:0001-01-01T00:00:00Z", None)["ok"] is True
    assert 'updated >= "1999-12-31 00:00"' in fakes.outside.requests[1].query["jql"]


@pytest.mark.parametrize("zone", ["America/Los_Angeles", "Pacific/Kiritimati", "Etc/GMT+12", "UTC"])
def test_req165_a_search_by_the_minute_in_another_time_zone_loses_nothing(open_store, fakes, zone):
    store = open_store(CASE, fakes)
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", "2026-12-01T09:00:00Z", SINCE)],
               {"ORD-12": [jira_comment(1, "x", "2026-12-26T08:59:59Z"), jira_comment(2, "x", SINCE),
                           jira_comment(3, "x", "2026-12-26T09:00:01Z")]}, zone=zone)
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {
        "issues/ORD-12/comments/2", "issues/ORD-12/comments/3"}


def test_a_ticket_updated_a_few_hours_before_since_is_asked_for(open_store, fakes):
    # the account's zone is not known: what the search is asked for is a day wider than since
    store = open_store(CASE, fakes)
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", "2026-12-01T09:00:00Z", "2026-12-26T01:00:00Z")],
               {"ORD-12": [jira_comment(1, "x", "2026-12-26T01:00:00Z")]}, zone="Pacific/Kiritimati")
    assert set(kinds(store.list(STORE, "since:2026-12-26T02:00:00Z", None))) == set()
    assert any(seen.path.endswith("/ORD-12/comment") for seen in fakes.outside.requests)


# --- the pages of the search ------------------------------------------------------------------------------------------

def search(fakes, *answers: dict) -> None:
    """The search gives these answers one after another, then fails."""
    left = list(answers)
    fakes.outside.on("GET", f"{JIRA_API}/search/jql", lambda seen: (200, {}, left.pop(0)) if left else (500, {}, {}))
    jira_serve_the_rest(fakes)


def jira_serve_the_rest(fakes) -> None:
    for number in (1, 2, 3):
        fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-{number}", (200, {}, row(number)))
        fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-{number}/comment",
                         (200, {}, {"startAt": 0, "maxResults": 2, "total": 0, "comments": []}))


def row(number: int, key: str | None = None) -> dict:
    return jira_ticket(key or f"ORD-{number}", "acc-guest", LATER)


def test_the_pages_of_the_search_follow_the_tokens_and_end_without_one(store, fakes):
    search(fakes, {"issues": [row(1)], "nextPageToken": "a b/&?"}, {"issues": [row(2)], "nextPageToken": "c"},
           {"issues": [row(3)]})
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"issues/ORD-1", "issues/ORD-2", "issues/ORD-3"}
    assert [seen.query.get("nextPageToken") for seen in fakes.outside.requests if seen.path.endswith("/search/jql")] \
        == [None, "a b/&?", "c"]


def test_the_last_page_ends_the_search_even_with_a_token(store, fakes):
    search(fakes, {"issues": [row(1)], "nextPageToken": "a", "isLast": True})
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"issues/ORD-1"}
    assert len([seen for seen in fakes.outside.requests if seen.path.endswith("/search/jql")]) == 1


def test_an_empty_page_with_a_token_is_not_the_last(store, fakes):
    search(fakes, {"issues": [], "nextPageToken": "a"}, {"issues": [row(2)], "isLast": True})
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"issues/ORD-2"}


def test_the_same_token_twice_is_an_error(store, fakes):
    search(fakes, {"issues": [row(1)], "nextPageToken": "same"}, {"issues": [row(2)], "nextPageToken": "same"})
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "same" not in answer["error"]
    assert len([seen for seen in fakes.outside.requests if seen.path.endswith("/search/jql")]) == 2


@pytest.mark.parametrize("data", [{"odd-value": 1}, ["odd-value"], None, {"issues": "odd-value"},
                                  {"issues": [], "nextPageToken": 5}, {"issues": ["odd-value"]}])
def test_a_search_of_another_shape_is_an_error(store, fakes, data):
    fakes.outside.on("GET", f"{JIRA_API}/search/jql", (200, {}, data))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


def test_a_row_of_another_project_is_dropped_and_its_comments_are_not_asked_for(store, fakes):
    moved = jira_ticket("OTHER-5", "acc-guest", LATER)
    odd = {**jira_ticket("ORD-3", "a", LATER), "key": "ORD-x"}
    search(fakes, {"issues": [moved, row(1), jira_ticket("ORDER-3", "acc-guest", LATER), odd], "isLast": True})
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"issues/ORD-1"}
    assert paths(fakes) == ["/project/ORD", "/search/jql", "/issue/ORD-1/comment", "/issue/ORD-1"]


def test_a_search_answer_that_says_it_is_not_the_last_but_has_no_token_is_an_error(store, fakes):
    search(fakes, {"issues": [row(1)], "isLast": False})
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"]


@pytest.mark.parametrize("key", ["warningMessages", "warnings"])
def test_a_search_answer_that_reports_an_incomplete_result_is_an_error(store, fakes, key):
    search(fakes, {"issues": [row(1)], "isLast": True, key: ["odd-value"]})
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "불완전" in answer["error"] and "odd-value" not in answer["error"]


def test_empty_warnings_are_no_warning(store, fakes):
    search(fakes, {"issues": [row(1)], "isLast": True, "warningMessages": [], "warnings": []})
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"issues/ORD-1"}


# --- a wrong token or a changed key gives an empty search, not an error -----------------------------------------------

def test_an_empty_search_with_a_project_that_is_not_seen_is_an_error(store, fakes):
    # Jira lets a search through without a good token and answers it empty (JRACLOUD-97088)
    fakes.outside.on("GET", f"{JIRA_API}/search/jql", (200, {}, {"issues": [], "isLast": True}))
    fakes.outside.on("GET", f"{JIRA_API}/project/ORD", (404, {}, {"errorMessages": ["odd-value"]}))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "토큰" in answer["error"] and "odd-value" not in answer["error"]
    assert paths(fakes) == ["/project/ORD"]


def test_a_project_that_answers_under_another_key_is_an_error(store, fakes):
    fakes.outside.on("GET", f"{JIRA_API}/project/ORD", (200, {}, {"key": "NEW"}))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "키" in answer["error"] and "NEW" not in answer["error"]
    assert paths(fakes) == ["/project/ORD"]


@pytest.mark.parametrize("data", [{"odd-value": 1}, ["odd-value"], {"key": None}, None])
def test_a_project_answer_of_another_shape_is_an_error(store, fakes, data):
    fakes.outside.on("GET", f"{JIRA_API}/project/ORD", (200, {}, data))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


def test_the_project_is_checked_once_and_only_for_a_since_listing(store, fakes):
    assert store.read(STORE, "issues/ORD-12")["ok"] is True
    assert store.list(STORE, "in:issues/ORD-12", None)["ok"] is True
    assert "/project/ORD" not in paths(fakes)
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is True
    assert paths(fakes).count("/project/ORD") == 1


@pytest.mark.parametrize("path", ["/project/ORD", "/search/jql", "/issue/ORD-12", "/issue/ORD-12/comment",
                                  "/issue/ORD-12/comment/10002"])
def test_a_failed_authentication_in_the_headers_is_an_error_on_every_request(store, fakes, path):
    original = fakes.outside.replies[("GET", JIRA_API + path)]

    def failed(seen):
        status, headers, body = original(seen) if callable(original) else original
        return status, {**headers, "X-Seraph-LoginReason": "AUTHENTICATED_FAILED"}, body

    fakes.outside.on("GET", JIRA_API + path, failed)
    ask = store.read(STORE, "issues/ORD-12/comments/10002") if "10002" in path else (
        store.list(STORE, f"since:{SINCE}", None) if path in ("/project/ORD", "/search/jql")
        else store.list(STORE, "in:issues/ORD-12", None))
    assert ask["ok"] is False and "인증" in ask["error"]


# --- a ticket that moved while the search did not know ----------------------------------------------------------------

def test_a_ticket_moved_after_the_search_is_not_given_with_its_comments(open_store, fakes):
    store = open_store(CASE, fakes)
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12", (200, {}, jira_ticket("OTHER-5", "acc-guest", LATER)))
    found = kinds(store.list(STORE, f"since:{SINCE}", None))
    assert not [each for each in found if "ORD-12" in each] and "issues/ORD-15" in found
    comments = [path for path in paths(fakes) if path == "/issue/ORD-12/comment"]
    assert comments and paths(fakes).index("/issue/ORD-12") > paths(fakes).index("/issue/ORD-12/comment")


def test_a_ticket_is_asked_for_once_after_its_comments_and_only_when_it_has_something_new(open_store, fakes):
    store = open_store(CASE, fakes)
    found = kinds(store.list(STORE, f"since:{SINCE}", None))
    assert {each.split("/")[1] for each in found} == {"ORD-12", "ORD-15", "ORD-16"}
    asked = [path for path in paths(fakes) if path.startswith("/issue/") and "/comment" not in path]
    assert sorted(asked) == ["/issue/ORD-12", "/issue/ORD-15", "/issue/ORD-16"]
    for key in ("ORD-12", "ORD-15", "ORD-16"):
        assert paths(fakes).index(f"/issue/{key}/comment") < paths(fakes).index(f"/issue/{key}")
    assert [seen.query for seen in fakes.outside.requests if seen.path == f"{JIRA_API}/issue/ORD-12"] == [
        {"fields": "summary"}]


def test_a_ticket_with_nothing_new_costs_no_request_after_its_comments(open_store, fakes):
    store = open_store(CASE, fakes)
    old = "2026-12-01T09:00:00Z"
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", old, LATER)], {"ORD-12": [jira_comment(1, "x", old)]})
    assert kinds(store.list(STORE, f"since:{SINCE}", None)) == {}
    assert paths(fakes) == ["/project/ORD", "/search/jql", "/issue/ORD-12/comment"]


def test_a_ticket_that_is_gone_when_it_is_asked_for_again_is_not_given(open_store, fakes):
    store = open_store(CASE, fakes)
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12", (404, {}, {}))
    found = kinds(store.list(STORE, f"since:{SINCE}", None))
    assert "issues/ORD-15" in found and not [each for each in found if "ORD-12" in each]


# --- the limit, the comments that are gone, the ticket that is not there --------------------------------------------

def test_req177_a_ticket_with_many_new_comments_stops_at_the_page_that_passes_the_limit(open_store, fakes):
    old = "2026-12-01T09:00:00Z"
    store = open_store(CASE, fakes, limits=Limits(items=3))
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", old, LATER)],
               {"ORD-12": [jira_comment(number, "x", f"2026-12-26T1{number % 10}:00:00Z") for number in range(1, 11)]})
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "3개" in answer["error"]
    assert paths(fakes) == ["/project/ORD", "/search/jql", "/issue/ORD-12/comment", "/issue/ORD-12/comment"]


def test_req177_what_the_listing_holds_already_counts_for_the_next_ticket(open_store, fakes):
    store = open_store(CASE, fakes, limits=Limits(items=3))
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", LATER, LATER), jira_ticket("ORD-15", "x", LATER, LATER)],
               {"ORD-12": [jira_comment(1, "x", LATER), jira_comment(2, "x", LATER)],
                "ORD-15": [jira_comment(3, "x", LATER), jira_comment(4, "x", LATER)]})
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "3개" in answer["error"]
    assert "/issue/ORD-15" not in paths(fakes) and "/issue/ORD-15/comment" not in paths(fakes)


def test_req177_older_texts_and_repeats_do_not_count(open_store, fakes):
    old = "2026-12-01T09:00:00Z"
    store = open_store(CASE, fakes, limits=Limits(items=3))
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", old, LATER)],
               {"ORD-12": [jira_comment(1, "x", LATER), jira_comment(2, "x", LATER), jira_comment(3, "x", LATER),
                           *[jira_comment(number, "x", old) for number in range(4, 12)]]})
    assert len(kinds(store.list(STORE, f"since:{SINCE}", None))) == 3


def test_comments_that_are_gone_drop_the_ticket_and_not_the_listing(open_store, fakes):
    store = open_store(CASE, fakes)
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12/comment", (404, {}, {}))
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12", (404, {}, {}))   # the ticket is gone as well
    found = kinds(store.list(STORE, f"since:{SINCE}", None))
    assert "issues/ORD-15" in found and not [each for each in found if "ORD-12" in each]
    assert paths(fakes).count("/issue/ORD-12") == 1 and paths(fakes).count("/project/ORD") == 2


def test_comments_that_answer_404_for_a_ticket_that_is_there_are_an_error(open_store, fakes):
    store = open_store(CASE, fakes)
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12/comment", (404, {}, {}))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "items" not in answer
    assert paths(fakes).count("/issue/ORD-12") == 1 and paths(fakes).count("/project/ORD") == 1


def test_a_token_lost_after_the_comments_of_the_last_ticket_is_not_an_empty_listing(open_store, fakes):
    store = open_store(CASE, fakes)
    answers = iter([(200, {}, {"key": "ORD"})])   # the check before the search; the next one sees the project gone
    fakes.outside.on("GET", f"{JIRA_API}/project/ORD", lambda seen: next(answers, (404, {}, {"errorMessages": ["x"]})))
    for key in ("ORD-12", "ORD-15", "ORD-16"):   # the comments are read, and the ticket is "gone" when asked for after
        fakes.outside.on("GET", f"{JIRA_API}/issue/{key}", (404, {}, {}))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "토큰" in answer["error"]


def test_a_token_lost_while_the_tickets_are_dropped_is_not_an_empty_listing(open_store, fakes):
    store = open_store(CASE, fakes)
    answers = iter([(200, {}, {"key": "ORD"})])   # the check before the search; later ones see the project gone

    def project(seen):
        return next(answers, (404, {}, {"errorMessages": ["odd-value"]}))

    fakes.outside.on("GET", f"{JIRA_API}/project/ORD", project)
    for key in ("ORD-12", "ORD-15", "ORD-16"):
        fakes.outside.on("GET", f"{JIRA_API}/issue/{key}/comment", (404, {}, {}))
        fakes.outside.on("GET", f"{JIRA_API}/issue/{key}", (404, {}, {}))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "토큰" in answer["error"] and "odd-value" not in answer["error"]


def test_a_ticket_that_is_not_there_is_told_apart_from_a_token_that_is_wrong(open_store, fakes):
    store = open_store(CASE, fakes)
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-14", (404, {}, {}))
    missing(store, "issues/ORD-14")
    assert paths(fakes).count("/project/ORD") == 2   # once for the read and once for the listing in missing()
    fakes.outside.on("GET", f"{JIRA_API}/project/ORD", (404, {}, {}))
    for answer in (store.read(STORE, "issues/ORD-14"), store.list(STORE, "in:issues/ORD-14", None)):
        assert answer["ok"] is False and "토큰" in answer["error"]


def test_a_comment_that_is_not_there_is_not_a_reason_to_read_the_project(store, fakes):
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12/comment/10999", (404, {}, {}))
    missing(store, "issues/ORD-12/comments/10999")
    assert "/project/ORD" not in paths(fakes)


def test_the_description_says_that_only_the_last_editor_is_known(store):
    [shown] = [found for found in store.stores()["stores"] if found["name"] == STORE]
    assert "마지막" in shown["query_help"] and "편집" in shown["query_help"]


# --- the pages of the comments ----------------------------------------------------------------------------------------

def comments_of(fakes, *answers: dict, key: str = "ORD-12") -> None:
    """The comments of the ticket are these answers one after another; a request after the last one is answered 500."""
    left = list(answers)
    fakes.outside.on("GET", f"{JIRA_API}/issue/{key}/comment",
                     lambda seen: (200, {}, left.pop(0)) if left else (500, {}, {}))


def page(start: int, total: int, ids: list[int], size: int = 100, created: str = LATER) -> dict:
    return {"startAt": start, "maxResults": size, "total": total, "comments": [jira_comment(id, "x", created)
                                                                              for id in ids]}


def asked(fakes) -> list[tuple[str, str, str]]:
    return [(seen.query["startAt"], seen.query["maxResults"], seen.query["orderBy"]) for seen in fakes.outside.requests
            if seen.path.endswith("/ORD-12/comment")]


def test_in_reads_all_the_comments_oldest_first_and_goes_forward_by_what_came(store, fakes):
    # the service gave 2 where 100 were asked for: startAt goes forward by 2, and the end is startAt + 2 >= total
    comments_of(fakes, page(0, 5, [1, 2], 2), page(2, 5, [3, 4], 2), page(4, 5, [5], 2))
    found = kinds(store.list(STORE, "in:issues/ORD-12", None))
    assert sorted(found) == ["issues/ORD-12"] + [f"issues/ORD-12/comments/{number}" for number in (1, 2, 3, 4, 5)]
    assert asked(fakes) == [("0", "100", "created"), ("2", "100", "created"), ("4", "100", "created")]


def test_a_page_that_has_less_than_it_may_have_does_not_skip_the_ones_behind_it(store, fakes):
    # Jira drops comments that the account may not see after it has paged: the next page starts where this one ended
    comments_of(fakes, page(0, 4, [1], 3), page(1, 4, [2, 3], 3), page(3, 4, [4], 3))
    assert len(kinds(store.list(STORE, "in:issues/ORD-12", None))) == 5
    assert [start for start, *_ in asked(fakes)] == ["0", "1", "3"]


def test_an_empty_page_with_more_to_come_goes_forward_by_the_size_of_the_page(store, fakes):
    comments_of(fakes, page(0, 5, [], 2), page(2, 5, [3, 4], 2), page(4, 5, [5], 2))
    assert len(kinds(store.list(STORE, "in:issues/ORD-12", None))) == 4
    assert [start for start, *_ in asked(fakes)] == ["0", "2", "4"]


def test_an_empty_page_with_more_to_come_and_no_size_is_an_error(store, fakes):
    comments_of(fakes, {"startAt": 0, "maxResults": 0, "total": 5, "comments": []})
    answer = store.list(STORE, "in:issues/ORD-12", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"]
    assert len(asked(fakes)) == 1


def test_since_stops_at_the_first_page_that_is_all_older_than_since(store, fakes):
    old = "2026-12-01T09:00:00Z"
    search(fakes, {"issues": [jira_ticket("ORD-12", "x", old, LATER)], "isLast": True})
    comments_of(fakes, page(0, 8, [8, 7], 2), page(2, 8, [6, 5], 2, created=old), page(4, 8, [4, 3], 2, created=old))
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"issues/ORD-12/comments/8",
                                                                     "issues/ORD-12/comments/7"}
    assert asked(fakes) == [("0", "100", "-created"), ("2", "100", "-created")]


def test_since_does_not_stop_at_an_empty_page_and_goes_forward(store, fakes):
    search(fakes, {"issues": [jira_ticket("ORD-12", "x", "2026-12-01T09:00:00Z", LATER)], "isLast": True})
    comments_of(fakes, page(0, 4, [], 2), page(2, 4, [3], 2), page(3, 4, [4], 2))
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"issues/ORD-12/comments/3",
                                                                    "issues/ORD-12/comments/4"}
    assert [start for start, *_ in asked(fakes)] == ["0", "2", "3"]


@pytest.mark.parametrize("data", [{"odd-value": 1}, None, [], {"comments": [], "total": "odd-value", "maxResults": 2},
                                  {"comments": "odd-value", "total": 1, "maxResults": 2},
                                  {"comments": [], "total": True, "maxResults": 2},
                                  {"comments": ["odd-value"], "total": 1, "maxResults": 2}])
def test_comments_of_another_shape_are_an_error(store, fakes, data):
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12/comment", (200, {}, data))
    answer = store.list(STORE, "in:issues/ORD-12", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


# --- a ticket that is not where its id says ---------------------------------------------------------------------------

@pytest.mark.parametrize("item_id", ["issues/ORD-12", "issues/ORD-12/comments/10001"])
def test_a_ticket_moved_to_another_project_is_not_given(store, fakes, item_id):
    # Jira answers under the old key with the new one
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12", (200, {}, jira_ticket("OTHER-5", "acc-guest", LATER)))
    missing(store, item_id)
    assert "/issue/ORD-12/comment" not in paths(fakes) and not [path for path in paths(fakes) if "comment/" in path]


@pytest.mark.parametrize("key", ["ord-12", "ORD-120", "ＯＲＤ-12"])
def test_a_ticket_answered_under_another_key_is_not_given(store, fakes, key):
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12", (200, {}, {**jira_ticket("ORD-12", "x", LATER), "key": key}))
    missing(store, "issues/ORD-12")


@pytest.mark.parametrize("key", [None, 12, True])
def test_a_ticket_answered_with_a_key_that_is_no_text_is_an_error(store, fakes, key):
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12", (200, {}, {**jira_ticket("ORD-12", "x", LATER), "key": key}))
    answer = store.read(STORE, "issues/ORD-12")
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"]


def test_every_reading_of_a_comment_first_reads_the_ticket(store, fakes):
    assert store.read(STORE, "issues/ORD-12/comments/10002")["ok"] is True
    assert paths(fakes) == ["/issue/ORD-12", "/issue/ORD-12/comment/10002"]
    assert fakes.outside.requests[0].query["fields"]


def test_a_comment_answered_with_another_id_is_not_given(store, fakes):
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12/comment/10002", (200, {}, jira_comment(10003, "x", LATER)))
    missing(store, "issues/ORD-12/comments/10002")


def test_a_number_of_another_ticket_is_not_given(store):
    missing(store, "issues/ORD-15/comments/10001")
    missing(store, "issues/ORD-14")


def test_in_a_comment_reads_the_ticket_first_too(store, fakes):
    found = kinds(store.list(STORE, "in:issues/ORD-12/comments/10002", None))
    assert found == {"issues/ORD-12/comments/10002": "comment"}
    assert paths(fakes) == ["/issue/ORD-12", "/issue/ORD-12/comment/10002"]


# --- who wrote it -----------------------------------------------------------------------------------------------------

def test_req173_an_app_in_the_list_is_not_true(open_store, fakes):
    store = open_store(CASE, fakes, answer_authors=["acc-app", "acc-guest"])
    ticket = jira_ticket("ORD-12", "acc-app", LATER)
    ticket["fields"]["creator"] = jira_person("acc-app", "app")
    jira_serve(fakes.outside, [ticket],
               {"ORD-12": [{**jira_comment(1, "acc-app", LATER), "author": jira_person("acc-app", "app")},
                           jira_comment(2, "acc-guest", LATER)]})
    for item_id in ("issues/ORD-12", "issues/ORD-12/comments/1"):
        item = store.read(STORE, item_id)
        assert (item["author"], item["author_listed"]) == ("acc-app", False)
    assert store.read(STORE, "issues/ORD-12/comments/2")["author_listed"] is True
    assert open_store(CASE, fakes).read(STORE, "issues/ORD-12/comments/1")["author_listed"] is None


def test_req173_the_case_of_an_account_id_counts(open_store, fakes):
    assert open_store(CASE, fakes, answer_authors=["ACC-DEV-LISTED"]).read(STORE, "issues/ORD-12")["author_listed"] \
        is False


@pytest.mark.parametrize("editor, listed, expected", [
    ("acc-guest", ["acc-guest", "acc-dev-listed"], True),
    ("acc-other", ["acc-guest"], False),
    ("acc-other", ["acc-other"], False),
    ("acc-guest", ["acc-guest"], True),
    ("acc-other", None, None)])
def test_req173_a_comment_that_somebody_else_edited_is_listed_only_when_both_are(open_store, fakes, editor, listed,
                                                                              expected):
    more = {} if editor is None else {"updateAuthor": jira_person(editor)}
    store = open_store(CASE, fakes, **({} if listed is None else {"answer_authors": listed}))
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", LATER)],
               {"ORD-12": [jira_comment(1, "acc-guest", LATER, "2026-12-26T11:00:00Z", **more)]})
    assert store.read(STORE, "issues/ORD-12/comments/1")["author_listed"] is expected
    [listed_item] = [item for item in store.list(STORE, "in:issues/ORD-12", None)["items"]
                     if item["id"].endswith("/1")]
    assert listed_item["author_listed"] is expected


@pytest.mark.parametrize("update_author", [None, "missing", {"accountId": None}, {"displayName": "이름"}, "odd-value",
                                           jira_person("acc-bot", "app"), jira_person("acc-guest", "app")],
                         ids=["null", "absent", "no id", "no id but a name", "not a user", "app", "app that wrote it"])
@pytest.mark.parametrize("listed, expected", [(["acc-guest", "acc-bot", "?"], False), (None, None)])
def test_req173_a_comment_edited_by_nobody_known_or_by_an_app_is_never_listed(open_store, fakes, update_author, listed,
                                                                           expected):
    comment = jira_comment(1, "acc-guest", LATER, "2026-12-26T11:00:00Z", updateAuthor=update_author)
    if update_author == "missing":
        del comment["updateAuthor"]
    store = open_store(CASE, fakes, **({} if listed is None else {"answer_authors": listed}))
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", LATER)], {"ORD-12": [comment]})
    assert store.read(STORE, "issues/ORD-12/comments/1")["author_listed"] is expected
    [item] = [each for each in store.list(STORE, "in:issues/ORD-12", None)["items"] if each["id"].endswith("/1")]
    assert item["author_listed"] is expected


@pytest.mark.parametrize("update_author, expected", [(jira_person("acc-bot", "app"), False),
                                                      (jira_person("acc-guest", "app"), True)],
                         ids=["another app", "the author, an app"])
def test_req173_an_app_that_is_not_the_author_is_an_unknown_editor_whatever_the_times_are(open_store, fakes,
                                                                                      update_author, expected):
    store = open_store(CASE, fakes, answer_authors=["acc-guest", "acc-bot"])
    comment = jira_comment(1, "acc-guest", LATER, updateAuthor=update_author)
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", LATER)], {"ORD-12": [comment]})
    assert store.read(STORE, "issues/ORD-12/comments/1")["author_listed"] is expected


def test_req173_a_comment_that_was_not_edited_has_no_editor_to_know(open_store, fakes):
    store = open_store(CASE, fakes, answer_authors=["acc-guest"])
    comments = [jira_comment(1, "acc-guest", LATER), jira_comment(2, "acc-guest", LATER, updateAuthor=None)]
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", LATER)], {"ORD-12": comments})
    assert [store.read(STORE, f"issues/ORD-12/comments/{number}")["author_listed"] for number in (1, 2)] == [True,
                                                                                                           True]


@pytest.mark.parametrize("changes", [{}, {"updated": None}, {"updated": "gone"}], ids=["equal", "null", "absent"])
def test_req173_a_named_editor_counts_whatever_the_times_say(open_store, fakes, changes):
    store = open_store(CASE, fakes, answer_authors=["acc-guest"])
    comment = {**jira_comment(1, "acc-guest", LATER, updateAuthor=jira_person("acc-other")), **changes}
    if comment.get("updated") == "gone":
        del comment["updated"]
    jira_serve(fakes.outside, [jira_ticket("ORD-12", "x", LATER)], {"ORD-12": [comment]})
    item = store.read(STORE, "issues/ORD-12/comments/1")
    assert item["author_listed"] is False and item["attributes"]["edited_at"] is None
    assert open_store(CASE, fakes, answer_authors=["acc-guest", "acc-other"]).read(
        STORE, "issues/ORD-12/comments/1")["author_listed"] is True


def test_the_description_says_that_a_ticket_may_have_been_edited_by_somebody_else(store):
    [shown] = [found for found in store.stores()["stores"] if found["name"] == STORE]
    assert "작성자가 아닌" in shown["query_help"] and "본문" in shown["query_help"]


# --- odd answers ------------------------------------------------------------------------------------------------------

def test_missing_users_and_texts_do_not_break_a_listing(store, fakes):
    ticket = jira_ticket("ORD-12", "x", LATER)
    ticket["fields"].update(creator=None, description=None, labels=None, attachment=None, status=None)
    nameless = {k: v for k, v in jira_comment(3, "x", LATER).items() if k not in ("body", "author")}
    comments = [{**jira_comment(1, "x", LATER), "author": None, "body": None},
                {**jira_comment(2, "x", LATER), "body": "", "author": {"accountId": None}}, nameless]
    jira_serve(fakes.outside, [ticket], {"ORD-12": comments})
    assert len(kinds(store.list(STORE, f"since:{SINCE}", None))) == 4
    for item_id in ("issues/ORD-12", "issues/ORD-12/comments/1", "issues/ORD-12/comments/2",
                    "issues/ORD-12/comments/3"):
        item = store.read(STORE, item_id)
        assert (item["text"], item.get("author"), item.get("author_name")) == ("", None, None)
        assert set(item["attributes"]) <= {"edited_at", "edited_by", "url"}   # updateAuthor is there, author is not


@pytest.mark.parametrize("change", [{"created": None}, {"created": "odd-value"}, {"created": "2026-12-26T09:00:00"},
                                    {"updated": "odd-value"}])
def test_an_answer_that_cannot_be_read_is_an_error_that_does_not_quote_it(store, fakes, change):
    odd = jira_ticket("ORD-12", "guest", LATER)
    odd["fields"].update(change)
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12", (200, {}, odd))
    fakes.outside.on("GET", f"{JIRA_API}/search/jql", (200, {}, {"issues": [odd]}))
    for answer in (store.read(STORE, "issues/ORD-12"), store.list(STORE, f"since:{SINCE}", None)):
        assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


@pytest.mark.parametrize("change", [{"id": "odd-value"}, {"id": 10001}, {"id": True}, {"created": "odd-value"},
                                    {"updated": "odd-value"}])
def test_a_comment_that_cannot_be_read_is_an_error_that_does_not_quote_it(store, fakes, change):
    odd = {**jira_comment(10001, "guest", LATER), **change}
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12/comment/10001", (200, {}, odd))
    fakes.outside.on("GET", f"{JIRA_API}/issue/ORD-12/comment",
                     (200, {}, {"startAt": 0, "maxResults": 100, "total": 1, "comments": [odd]}))
    for answer in (store.read(STORE, "issues/ORD-12/comments/10001"), store.list(STORE, "in:issues/ORD-12", None)):
        assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


# --- the account ------------------------------------------------------------------------------------------------------

def test_the_account_goes_in_the_basic_header_and_nowhere_else(store, fakes):
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is True
    assert fakes.outside.requests
    expected = "Basic " + base64.b64encode(b"fake-user@example.test:fake-jira-token-0001").decode()
    for seen in fakes.outside.requests:
        assert seen.headers["authorization"] == expected
        assert "fake-jira-token" not in seen.path + str(seen.query)


def test_the_account_is_read_when_it_is_used(open_store, fakes, monkeypatch):
    store = open_store(CASE, fakes)
    monkeypatch.setenv("FAKE_JIRA_TOKEN", "changed-token")
    assert store.read(STORE, "issues/ORD-12")["ok"] is True
    assert fakes.outside.requests[0].headers["authorization"] == (
        "Basic " + base64.b64encode(b"fake-user@example.test:changed-token").decode())


def test_req274_an_empty_user_env_sends_nothing(store, fakes, monkeypatch):
    monkeypatch.setenv("FAKE_JIRA_USER", " ")
    for answer in (store.list(STORE, f"since:{SINCE}", None), store.read(STORE, "issues/ORD-12")):
        assert answer["ok"] is False and "환경 변수" in answer["error"] and "FAKE_JIRA_USER" not in answer["error"]
    assert fakes.calls() == 0


# --- the policy -------------------------------------------------------------------------------------------------------

def test_req274_without_user_env_the_policy_is_refused(open_run, fakes):
    with pytest.raises(ValueError, match="user_env"):
        open_run(CASE, fakes, without=("user_env",))


@pytest.mark.parametrize("key, value", [
    ("project", "ord"), ("project", "O"), ("project", "1RD"), ("project", "odd-value"), ("project", "ODD_VALUE\n"),
    ("project", "ÖRD"), ("project", ""), ("project", 5),
    ("base_url", "http://odd-value.test"), ("base_url", "https://odd-value.test/jira"),
    ("base_url", "https://odd-value:x@odd-value.test"), ("base_url", "https://odd-value.test/?x=1"),
    ("include", ["issues"])])
def test_a_value_that_does_not_fit_is_refused_by_its_key(open_run, fakes, key, value):
    with pytest.raises(ValueError, match=f"{key}") as refused:
        open_run(CASE, fakes, **{key: value})
    assert "odd-value" not in str(refused.value)


def test_the_address_of_a_site_may_end_in_a_slash(open_store, fakes):
    store = open_store(CASE, fakes, base_url=fakes.outside.url + "/")
    assert store.read(STORE, "issues/ORD-12")["ok"] is True


def test_the_description_tells_the_ids_the_minute_and_the_lag(store):
    [shown] = [found for found in store.stores()["stores"] if found["name"] == STORE]
    assert shown["item_kinds"] == ["ticket", "comment"]
    for part in ("issues/ORD-12", "issues/ORD-12/comments/10001", "분", "늦"):
        assert part in shown["query_help"]


# --- ADF as text ------------------------------------------------------------------------------------------------------

def test_req165_adf_becomes_text_with_addresses_and_names():
    assert adf_to_text(ADF) == "안녕 @Alice Kim\n자세한 것은 문서 (https://example.com/d)\n- 하나\n- 둘\n\ncode();\n\n칸1 | 칸2"


def test_req165_a_ticket_with_adf_gives_its_text(store, fakes):
    ticket = jira_ticket("ORD-12", "x", LATER, description=ADF)
    jira_serve(fakes.outside, [ticket], {"ORD-12": [{**jira_comment(1, "x", LATER), "body": ADF}]})
    for item_id in ("issues/ORD-12", "issues/ORD-12/comments/1"):
        assert store.read(STORE, item_id)["text"] == adf_to_text(ADF)


@pytest.mark.parametrize("node, expected", [
    (None, ""), (5, ""), (True, ""), ([], ""), ({}, ""), ("직접 쓴 글", "직접 쓴 글"),
    ({"type": "doc", "content": 5}, ""), ({"type": "doc", "content": [None, 5, "x", [], {"type": 5}]}, "x"),
    ({"type": "text", "text": 5}, ""), ({"type": "text"}, ""),
    (text(word("a"), {"type": "hardBreak"}, word("b")), "a\nb"),
    (doc(text(word("a")), text(word("b"))), "a\nb"),
    (doc(text(word("a")), text(), text(), text(), text(word("b"))), "a\n\nb"),
    (doc(text(), text(word("a")), text()), "a"),
    (doc(text(word("  a  ")), text(word("b  "))), "a\nb"),
    (doc(text(word("a\r\nb\rc"))), "a\nb\nc"),
    (doc(text(word("a", link("https://x.test")))), "a (https://x.test)"),
    (doc(text(word("https://x.test", link("https://x.test")))), "https://x.test"),
    (doc(text(word("a", {"type": "strong"}, link("https://x.test")))), "a (https://x.test)"),
    (doc(text(word("a", {"type": "link", "attrs": {"href": 5}}))), "a"),
    (doc(text(word("a", {"type": "link"}))), "a"),
    (doc(text(word("a", "odd-value", None))), "a"),
    (doc(text({"type": "mention", "attrs": {"text": "Alice"}})), "@Alice"),
    (doc(text({"type": "mention", "attrs": {"text": "@Alice"}})), "@Alice"),
    (doc(text({"type": "mention", "attrs": {"id": "acc-1"}})), "@acc-1"),
    (doc(text({"type": "mention", "attrs": {"id": 5}})), ""),
    (doc(text({"type": "mention", "attrs": {"text": "", "id": "acc-1"}})), "@acc-1"),
    (doc({"type": "blockCard", "attrs": {"url": "", "data": {"url": "https://x.test/d"}}}), "https://x.test/d"),
    (doc(text({"type": "inlineCard", "attrs": {"url": ""}})), ""),
    (doc(text({"type": "mention"})), ""),
    (doc(text(word("x "), {"type": "inlineCard", "attrs": {"url": "https://x.test/a"}})), "x https://x.test/a"),
    (doc({"type": "blockCard", "attrs": {"url": "https://x.test/a"}}, text(word("b"))), "https://x.test/a\nb"),
    (doc(text({"type": "emoji", "attrs": {"shortName": ":smile:", "text": "😄"}})), "😄"),
    (doc(text({"type": "emoji", "attrs": {"shortName": ":smile:"}})), ":smile:"),
    (doc({"type": "mediaSingle", "content": [{"type": "media", "attrs": {"id": "m"}}]}, text(word("a"))),
     "[그림]\na"),
    (doc({"type": "mediaSingle", "content": [{"type": "media", "attrs": {"alt": "오류 화면"}}]}), "[그림: 오류 화면]"),
    (doc(text({"type": "mediaInline", "attrs": {"alt": 5}})), "[그림]"),
    (doc(text(word("취소됨", {"type": "strike"}), word(" 남음"))), "~~취소됨~~ 남음"),
    (doc(text(word("x", {"type": "strike"}, link("https://x.test")))), "~~x~~ (https://x.test)"),
    (doc(text(text(text(word("한 일")), type="taskItem", attrs={"state": "DONE"}),
              text(word("할 일"), type="taskItem", attrs={"state": "TODO"}),
              text(word("무엇"), type="taskItem"), type="taskList")), "- [x] 한 일\n- [ ] 할 일\n- [ ] 무엇"),
    (doc(text(text(text(word("긴 일")), type="blockTaskItem", attrs={"state": "DONE"}), type="taskList")),
     "- [x] 긴 일"),
    (doc(text(text(word("정함"), type="decisionItem"), type="decisionList")), "- 정함"),
    (doc(text(text(text(word("a")), type="listItem"), text(text(word("b")), type="listItem"), type="orderedList",
              attrs={"order": 3})), "3. a\n4. b"),
    (doc(text(text(text(word("a")), type="listItem"), type="orderedList", attrs={"order": "odd-value"})), "1. a"),
    (doc(text(text(text(word("a")), type="listItem"), type="orderedList", attrs={"order": True})), "1. a"),
    (doc(text(text(text(word("a")), type="listItem"), type="orderedList", attrs={"order": -4})), "1. a"),
    (doc(text(text(text(word("a")), text(text(text(word("b")), type="listItem"), type="orderedList"),
                   type="listItem"), type="orderedList", attrs={"order": 9})), "9. a\n   1. b"),
    (doc({"type": "expand", "attrs": {"title": "자세히"}, "content": [text(word("안쪽"))]}, text(word("뒤"))),
     "자세히\n안쪽\n뒤"),
    (doc({"type": "nestedExpand", "attrs": {"title": 5}, "content": [text(word("안쪽"))]}), "안쪽"),
    (doc({"type": "expand", "attrs": {"title": "제목만"}}), "제목만"),
    (doc(text(word("상태 "), {"type": "status", "attrs": {"text": "진행 중", "color": "blue"}})), "상태 진행 중"),
    (doc(text({"type": "status", "attrs": {"text": 5}})), ""),
    (doc(text({"type": "date", "attrs": {"timestamp": "1766707200000"}})), "2025-12-26"),
    (doc(text({"type": "date", "attrs": {"timestamp": 1766707200000}})), "2025-12-26"),
    (doc(text({"type": "date", "attrs": {"timestamp": "odd-value"}})), ""),
    (doc(text({"type": "date", "attrs": {"timestamp": "9" * 30}})), ""),
    (doc(text({"type": "date", "attrs": {"timestamp": True}})), ""),
    (doc(text({"type": "date"})), ""),
    (doc({"type": "blockCard", "attrs": {"data": {"url": "https://x.test/d"}}}), "https://x.test/d"),
    (doc(text({"type": "inlineCard", "attrs": {"data": {"url": "https://x.test/d"}}})), "https://x.test/d"),
    (doc(text({"type": "inlineCard", "attrs": {"url": "https://x.test/a", "data": {"url": "https://x.test/d"}}})),
     "https://x.test/a"),
    (doc(text({"type": "inlineCard", "attrs": {"data": "odd-value"}})), ""),
    (doc(text({"type": "unknownInline", "content": [word("안"), word("쪽")]}, word("!"))), "안쪽!"),
    (doc({"type": "unknownBlock", "content": [text(word("안쪽"))]}), "안쪽"),
    (doc(text(word("a")), {"type": "rule"}, text(word("b"))), "a\n\nb"),
    (doc(text(word("a")), text(word("b"), type="heading", attrs={"level": 2}), text(word("c"), type="blockquote")),
     "a\nb\nc"),
    (doc(text(text(word("x")), type="panel", attrs={"panelType": "info"})), "x"),
    (doc(text(text(text(word("a")), text(text(text(word("b")), type="listItem"), type="orderedList"),
                   type="listItem"), text(text(word("c")), type="listItem"), type="bulletList")),
     "- a\n  1. b\n- c"),
    (doc(text(word("a")), {"type": "codeBlock", "content": [word("x = 1\ny = 2")]}, text(word("b"))),
     "a\n\nx = 1\ny = 2\n\nb"),
    (doc({"type": "codeBlock"}, text(word("b"))), "b"),
    (doc(text(text(text(text(word("a")), text(word("b")), type="tableCell"), text(text(word("c")), type="tableCell"),
                   type="tableRow"), text(text(text(word("d")), type="tableCell"), type="tableRow"), type="table")),
     "a b | c\nd"),
    (doc(text(word("a")), text(text(text(text(word("x")), type="tableCell"), type="tableRow"), type="table"),
         text(word("b"))), "a\n\nx\n\nb"),
])
def test_adf_as_text_cases(node, expected):
    assert adf_to_text(node) == expected


def test_adf_nested_very_deep_does_not_crash():
    node: object = text(word("bottom"))
    for _ in range(5000):
        node = {"type": "blockquote", "content": [node]}
    result = adf_to_text(doc(text(word("top")), node))
    assert isinstance(result, str) and result.startswith("top") and result.count("[…]") == 1
    deep_lists: object = text(text(word("x")), type="listItem")
    for _ in range(5000):
        deep_lists = text(text(deep_lists), type="bulletList")
        deep_lists = text(deep_lists, type="listItem")
    assert isinstance(adf_to_text(deep_lists), str) and "[…]" in adf_to_text(deep_lists)
    deep_list: object = ["x"]
    for _ in range(5000):
        deep_list = [deep_list]
    assert adf_to_text(deep_list) == "[…]"
    wide_at_the_bottom = doc(*[text(word("a")) for _ in range(10)])
    for _ in range(60):
        wide_at_the_bottom = {"type": "blockquote", "content": [wide_at_the_bottom]}
    assert adf_to_text(wide_at_the_bottom) == "[…]"


def test_adf_wide_input_is_linear_enough():
    wide = doc(*[text(word("한 줄")) for _ in range(20_000)])
    assert adf_to_text(wide).count("\n") == 19_999


def test_adf_does_not_change_what_it_is_given():
    before = repr(ADF)
    adf_to_text(ADF)
    assert repr(ADF) == before and jira_adf("x") == doc(text(word("x")))
