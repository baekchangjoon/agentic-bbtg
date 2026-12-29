"""What is only true of GitLab. What every kind promises is tested over CASES in the other test_outside files."""
from __future__ import annotations

import pytest

from tests.harness.outside_support import (CASES, GITLAB_API, GITLAB_WEB, SINCE, STORE, gitlab_issue,
                                           gitlab_merge_request, gitlab_note, gitlab_serve, gitlab_user, no_such_item)

CASE = CASES["gitlab"]
LATER = "2026-12-26T10:00:00Z"


@pytest.fixture
def store(open_store, fakes):
    return open_store(CASE, fakes)


def kinds(answer: dict) -> dict[str, str]:
    assert answer["ok"] is True, answer
    return {item["id"]: item["kind"] for item in answer["items"]}


def missing(store, item_id: str) -> None:
    assert store.read(STORE, item_id) == store.list(STORE, f"in:{item_id}", None) == no_such_item(item_id)


def paths(fakes) -> list[str]:
    """What was asked for, after the address of the project."""
    return [seen.path.removeprefix(GITLAB_API) for seen in fakes.outside.requests]


# --- the items --------------------------------------------------------------------------------------------------------

def test_req164_a_merge_request_and_an_issue_come_with_their_notes(store):
    assert kinds(store.list(STORE, "in:merge_requests/3", None)) == {
        "merge_requests/3": "merge_request", "merge_requests/3/notes/50": "comment",
        "merge_requests/3/notes/54": "system_note", "merge_requests/3/notes/55": "comment",
        "merge_requests/3/notes/58": "comment"}
    assert kinds(store.list(STORE, "in:issues/4", None)) == {"issues/4": "issue", "issues/4/notes/60": "comment"}


def test_req164_since_gives_all_kinds(store):
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {
        "merge_requests/5", "merge_requests/6", "merge_requests/5/notes/70", "merge_requests/3/notes/54",
        "merge_requests/3/notes/55", "merge_requests/3/notes/58", "issues/4", "issues/4/notes/60"}


def test_req164_what_gitlab_wrote_itself_is_a_system_note(store):
    note = store.read(STORE, "merge_requests/3/notes/54")
    assert (note["kind"], note["text"]) == ("system_note", "mentioned in commit abc")
    assert note["links"] == [{"rel": "parent", "id": "merge_requests/3"}]


@pytest.mark.parametrize("changes", [{}, {"answer_authors": ["guest"]}], ids=["no list", "its author is listed"])
def test_req173_a_system_note_is_never_listed(open_store, fakes, changes):
    store = open_store(CASE, fakes, **changes)
    [listed] = [item for item in store.list(STORE, "in:merge_requests/3", None)["items"]
                if item["id"] == "merge_requests/3/notes/54"]
    assert listed["author"] == "guest"
    assert listed["author_listed"] is False
    assert store.read(STORE, "merge_requests/3/notes/54")["author_listed"] is False


def test_req164_what_an_item_holds(store):
    request = store.read(STORE, "merge_requests/3")
    assert (request["title"], request["author"], request["text"]) == ("제목 3", "dev-listed", "본문 **3**")
    assert (request["written_at"], request["source"]["revision"]) == ("2026-12-24T09:00:00Z", "2026-12-26T12:00:00Z")
    assert request["attributes"] == {"edited_at": None, "url": f"{GITLAB_WEB}/-/merge_requests/3",
                                     "author_name": "이름 dev-listed", "state": "merged", "labels": ["api-change"]}
    assert request["format"] == {"name": "gitlab.rest", "version": "v4", "read_as": None}
    assert request["links"] == [{"rel": "refers_to", "id": "issues/4"}]

    edited = store.read(STORE, "merge_requests/3/notes/50")
    assert (edited["author"], edited["text"], edited["written_at"]) == ("dev-listed", "댓글 _50_",
                                                                       "2026-12-25T09:00:00Z")
    assert edited["attributes"] == {"edited_at": LATER, "url": f"{GITLAB_WEB}/-/merge_requests/3#note_50",
                                    "author_name": "이름 dev-listed"}
    assert edited["source"]["revision"] == LATER
    kept = store.read(STORE, "merge_requests/3/notes/55")
    assert kept["attributes"]["edited_at"] is None and kept["source"]["revision"] == SINCE
    for item in (edited, kept):
        assert item["links"] == [{"rel": "parent", "id": "merge_requests/3"}]

    issue = store.read(STORE, "issues/4")
    assert (issue["attributes"]["state"], issue["links"]) == ("opened", [])
    assert store.read(STORE, "issues/4/notes/60")["links"] == [{"rel": "parent", "id": "issues/4"}]


def test_a_note_is_not_edited_when_its_two_times_are_one_moment(store, fakes):
    same = "2026-12-26T09:00:00Z"
    gitlab_serve(fakes.outside, [gitlab_merge_request(3, "x", same)],
                 notes=[gitlab_note(1, 3, "x", "2026-12-26T09:00:00.000Z", same, merge_request=True)])
    assert store.read(STORE, "merge_requests/3/notes/1")["attributes"]["edited_at"] is None


def test_req164_only_issues_when_only_issues_are_on(open_store, fakes):
    store = open_store(CASE, fakes, include=["issues"])
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"issues/4", "issues/4/notes/60"}
    assert not [path for path in paths(fakes) if "merge_requests" in path]


def test_only_merge_requests_when_only_they_are_on(open_store, fakes):
    found = kinds(open_store(CASE, fakes, include=["merge_requests"]).list(STORE, f"since:{SINCE}", None))
    assert not [each for each in found if each.startswith("issues/")] and "merge_requests/5" in found
    assert not [path for path in paths(fakes) if "issues" in path]


# --- what is asked for ------------------------------------------------------------------------------------------------

def test_req164_the_project_is_one_encoded_part(store, fakes):
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is True
    assert store.read(STORE, "issues/4/notes/60")["ok"] is True
    assert fakes.outside.requests
    for seen in fakes.outside.requests:
        assert seen.path.startswith("/api/v4/projects/group%2Fname/"), seen.path


def test_a_project_may_be_given_by_its_number(open_store, fakes):
    store = open_store(CASE, fakes, project=7)
    gitlab_serve(fakes.outside, [gitlab_merge_request(3, "x", LATER)], api="/api/v4/projects/7")
    assert store.read(STORE, "merge_requests/3")["ok"] is True
    assert {seen.path for seen in fakes.outside.requests} == {"/api/v4/projects/7/merge_requests/3",
                                                              "/api/v4/projects/7/merge_requests/3/closes_issues"}


def test_the_address_of_the_server_may_have_a_path_of_its_own(open_store, fakes):
    store = open_store(CASE, fakes, base_url=fakes.outside.url + "/gitlab/")
    gitlab_serve(fakes.outside, [gitlab_merge_request(3, "x", LATER)], api="/gitlab" + GITLAB_API)
    assert store.read(STORE, "merge_requests/3")["ok"] is True


def test_the_token_goes_in_the_private_token_header(store, fakes):
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is True
    for seen in fakes.outside.requests:
        assert seen.headers["private-token"] == "fake-gitlab-token-0001"
        assert "authorization" not in seen.headers


def test_what_is_asked_for_in_a_since_listing(store, fakes):
    store.list(STORE, f"since:{SINCE}", None)
    # two minutes earlier than since: a body's updated_at lags behind its notes
    first = {"scope": "all", "state": "all", "updated_after": "2026-12-26T08:58:00Z", "per_page": "100"}
    asked = [(path, seen.query) for seen, path in zip(fakes.outside.requests, paths(fakes))
             if path in ("/merge_requests", "/issues")]
    assert asked == [("/merge_requests", first), ("/merge_requests", {**first, "page": "2"}), ("/issues", first)]
    notes = [seen.query for seen in fakes.outside.requests if seen.path.endswith("/notes")]
    assert notes and all(query["sort"] == "desc" and query["order_by"] == "created_at"
                         and query["per_page"] == "100" for query in notes)
    assert not [path for path in paths(fakes) if path.endswith("closes_issues")]


def test_a_since_from_before_there_was_gitlab_is_no_error(store, fakes):
    assert "merge_requests/2" in kinds(store.list(STORE, "since:0001-01-01T00:00:00Z", None))
    assert fakes.outside.requests[0].query["updated_after"] == "1999-12-31T23:58:00Z"


def test_a_since_with_a_fraction_asks_for_the_two_minutes_before(store, fakes):
    store.list(STORE, "since:2026-12-26T09:00:00.500Z", None)
    assert fakes.outside.requests[0].query["updated_after"] == "2026-12-26T08:58:00Z"


def test_a_note_on_a_body_that_was_touched_before_since_is_found(open_store, fakes):
    # GitLab moves the updated_at of a body at most once a minute when a note is added
    store = open_store(CASE, fakes, include=["merge_requests"])
    gitlab_serve(fakes.outside, [gitlab_merge_request(9, "x", "2026-12-01T09:00:00Z", "2026-12-26T08:59:30Z")],
                 notes=[gitlab_note(7, 9, "x", "2026-12-26T09:00:10Z", merge_request=True)])
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"merge_requests/9/notes/7"}


def test_an_empty_page_of_notes_is_not_the_last(open_store, fakes):
    # GitLab removes the notes a token may not see after it has paged
    store = open_store(CASE, fakes, include=["merge_requests"])
    gitlab_serve(fakes.outside, [gitlab_merge_request(9, "x", "2026-12-01T09:00:00Z", LATER)])
    fakes.outside.on("GET", GITLAB_API + "/merge_requests/9/notes", lambda seen: (
        (200, {"X-Next-Page": "2"}, []) if "page" not in seen.query
        else (200, {}, [gitlab_note(7, 9, "x", LATER, merge_request=True)])))
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"merge_requests/9/notes/7"}


def test_another_major_version_of_the_server_is_not_refused(store, fakes):
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is True
    assert store.read(STORE, "issues/4")["ok"] is True
    assert not [path for path in paths(fakes) if "version" in path]


def test_notes_stop_at_the_first_page_that_is_all_older_than_since(open_store, fakes):
    store = open_store(CASE, fakes, include=["merge_requests"])
    old = [gitlab_note(number, 9, "x", f"2026-12-0{number}T09:00:00Z", merge_request=True) for number in range(1, 5)]
    gitlab_serve(fakes.outside, [gitlab_merge_request(9, "x", "2026-12-01T09:00:00Z", LATER)],
                 notes=[gitlab_note(7, 9, "x", LATER, merge_request=True),
                        gitlab_note(8, 9, "x", "2026-12-26T11:00:00Z", merge_request=True), *old])
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"merge_requests/9/notes/7",
                                                                    "merge_requests/9/notes/8"}
    pages = [seen.query.get("page", "1") for seen in fakes.outside.requests if seen.path.endswith("/9/notes")]
    assert pages == ["1", "2"]   # page 2 is all older, so page 3 is not asked for


def test_a_page_with_old_and_new_notes_is_not_the_last(open_store, fakes):
    store = open_store(CASE, fakes, include=["merge_requests"])
    gitlab_serve(fakes.outside, [gitlab_merge_request(9, "x", "2026-12-01T09:00:00Z", LATER)],
                 notes=[gitlab_note(number, 9, "x", f"2026-12-{day}T09:00:00Z", merge_request=True)
                        for number, day in ((1, 27), (2, 25), (3, 24), (4, 23))])
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {"merge_requests/9/notes/1"}
    assert [seen.query.get("page", "1") for seen in fakes.outside.requests if seen.path.endswith("/9/notes")] == [
        "1", "2"]


# --- the next page ----------------------------------------------------------------------------------------------------

def notes_of_issue(fakes, header: dict, page: str = "1", rows: list | None = None) -> None:
    gitlab_serve(fakes.outside, issues=[gitlab_issue(4, "x", LATER)])
    fakes.outside.on("GET", GITLAB_API + "/issues/4/notes",
                     lambda seen: (200, header if seen.query.get("page", "1") == page else {}, rows or []))


def test_the_next_page_is_asked_for_by_its_number(store, fakes):
    notes_of_issue(fakes, {"X-Next-Page": "3"})
    assert set(kinds(store.list(STORE, "in:issues/4", None))) == {"issues/4"}
    assert [seen.query.get("page") for seen in fakes.outside.requests if seen.path.endswith("/notes")] == [None, "3"]


def test_an_address_in_the_headers_is_not_followed(store, fakes):
    notes_of_issue(fakes, {"Link": '<http://elsewhere.invalid/x?page=2>; rel="next"', "X-Next-Page": ""})
    assert store.list(STORE, "in:issues/4", None)["ok"] is True
    assert {seen.path for seen in fakes.outside.requests} <= {
        GITLAB_API + "/issues/4", GITLAB_API + "/issues/4/notes"}
    assert len(fakes.outside.requests) == 2


@pytest.mark.parametrize("value", ["odd-value", "2x", "-2", "+2", "0", "1", "²", "2, 3", "2.0", "9" * 40])
def test_a_next_page_that_is_not_understood_is_an_error(store, fakes, value):
    notes_of_issue(fakes, {"X-Next-Page": value})
    answer = store.list(STORE, "in:issues/4", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


def test_a_next_page_that_is_not_after_this_one_is_an_error(store, fakes):
    gitlab_serve(fakes.outside, issues=[gitlab_issue(4, "x", LATER)])
    fakes.outside.on("GET", GITLAB_API + "/issues/4/notes", (200, {"X-Next-Page": "2"}, []))
    answer = store.list(STORE, "in:issues/4", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"]
    assert len(fakes.outside.requests) == 3   # the body, the first page and the second


# --- the issues a merge request closes --------------------------------------------------------------------------------

def test_the_issues_a_merge_request_closes_are_referred_to(store, fakes):
    assert store.read(STORE, "merge_requests/3")["links"] == [{"rel": "refers_to", "id": "issues/4"}]
    assert "/merge_requests/3/closes_issues" in paths(fakes)
    fakes.outside.requests.clear()
    items = store.list(STORE, "in:merge_requests/3", None)["items"]
    assert "/merge_requests/3/closes_issues" in paths(fakes) and len(items) == 5
    fakes.outside.requests.clear()
    assert store.read(STORE, "merge_requests/3/notes/55")["links"] == [{"rel": "parent", "id": "merge_requests/3"}]
    assert not [path for path in paths(fakes) if "closes_issues" in path]


def test_an_issue_of_another_project_is_not_referred_to(store, fakes):
    here, elsewhere = gitlab_issue(4, "x", LATER), {**gitlab_issue(9, "x", LATER), "project_id": 8}
    gitlab_serve(fakes.outside, [gitlab_merge_request(3, "x", LATER)], closes={3: [elsewhere, here]})
    assert store.read(STORE, "merge_requests/3")["links"] == [{"rel": "refers_to", "id": "issues/4"}]


def test_what_does_not_fit_the_ids_of_issues_is_dropped(store, fakes):
    odd = [{**gitlab_issue(5, "x", LATER), "iid": value} for value in ("odd-value", True, None, -5, 5.0, "５")]
    gitlab_serve(fakes.outside, [gitlab_merge_request(3, "x", LATER)],
                 closes={3: [*odd, "odd-value", None, {"iid": 6}, gitlab_issue(4, "x", LATER)]})
    assert store.read(STORE, "merge_requests/3")["links"] == [{"rel": "refers_to", "id": "issues/4"}]


def test_nothing_is_referred_to_when_the_merge_request_has_no_project(store, fakes):
    merge_request = {**gitlab_merge_request(3, "x", LATER), "project_id": None}
    gitlab_serve(fakes.outside, [merge_request], closes={3: [{**gitlab_issue(4, "x", LATER), "project_id": None}]})
    assert store.read(STORE, "merge_requests/3")["links"] == []


def test_no_closed_issue_is_asked_for_when_issues_are_off(open_store, fakes):
    store = open_store(CASE, fakes, include=["merge_requests"])
    assert store.read(STORE, "merge_requests/3")["links"] == []
    assert not [path for path in paths(fakes) if "closes_issues" in path]


@pytest.mark.parametrize("status", [401, 403, 404])
def test_the_body_is_given_when_the_closed_issues_are_forbidden(store, fakes, status):
    fakes.outside.on("GET", GITLAB_API + "/merge_requests/3/closes_issues", (status, {}, {"message": "odd-value"}))
    item = store.read(STORE, "merge_requests/3")
    assert item["ok"] is True and item["links"] == [] and item["text"] == "본문 **3**"
    assert store.list(STORE, "in:merge_requests/3", None)["ok"] is True


@pytest.mark.parametrize("status, key", [(500, "error"), (429, "retry_after_s")])
def test_another_failure_of_the_closed_issues_is_an_error(store, fakes, status, key):
    fakes.outside.on("GET", GITLAB_API + "/merge_requests/3/closes_issues", (status, {"Retry-After": "30"}, {}))
    answer = store.read(STORE, "merge_requests/3")
    assert answer["ok"] is False and key in answer


@pytest.mark.parametrize("data", [{"odd-value": 1}, None, "odd-value"])
def test_closed_issues_of_another_shape_are_an_error(store, fakes, data):
    fakes.outside.on("GET", GITLAB_API + "/merge_requests/3/closes_issues", (200, {}, data))
    answer = store.read(STORE, "merge_requests/3")
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


# --- the address of a note --------------------------------------------------------------------------------------------

def test_one_note_has_its_address_and_none_is_asked_for_when_off(open_store, fakes):
    note = open_store(CASE, fakes).read(STORE, "issues/4/notes/60")
    assert note["attributes"]["url"] == f"{GITLAB_WEB}/-/issues/4#note_60"
    assert paths(fakes) == ["/issues/4/notes/60", "/issues/4"]
    fakes.outside.requests.clear()
    note = open_store(CASE, fakes, item_urls=False).read(STORE, "issues/4/notes/60")
    assert note["ok"] is True and "url" not in note["attributes"]
    assert paths(fakes) == ["/issues/4/notes/60"]


def test_notes_read_through_a_listing_cost_no_request_for_their_address(store, fakes):
    items = store.list(STORE, "in:issues/4", None)["items"]
    assert len(items) == 2
    assert paths(fakes) == ["/issues/4", "/issues/4/notes"]
    assert store.read(STORE, "issues/4/notes/60")["attributes"]["url"] == f"{GITLAB_WEB}/-/issues/4#note_60"


def test_a_note_whose_body_has_no_address_has_none(store, fakes):
    gitlab_serve(fakes.outside, issues=[{**gitlab_issue(4, "x", LATER), "web_url": None}],
                 notes=[gitlab_note(1, 4, "x", LATER)])
    assert "url" not in store.read(STORE, "issues/4/notes/1")["attributes"]


# --- an answer that is not of the id ----------------------------------------------------------------------------------

@pytest.mark.parametrize("item_id, path, row", [
    ("issues/4", "/issues/4", gitlab_issue(5, "guest", LATER)),
    ("issues/004", "/issues/004", gitlab_issue(4, "guest", LATER)),
    ("merge_requests/3", "/merge_requests/3", gitlab_merge_request(5, "guest", LATER)),
    ("issues/4/notes/60", "/issues/4/notes/60", gitlab_note(61, 4, "guest", LATER)),
    ("issues/4/notes/060", "/issues/4/notes/060", gitlab_note(60, 4, "guest", LATER)),
    ("issues/4/notes/99", "/issues/4/notes/99", gitlab_note(60, 4, "guest", LATER)),
], ids=["another issue", "another notation", "another merge request", "another note", "another notation of a note",
        "a note of another number"])
def test_what_the_service_answers_with_another_id_is_not_given(store, fakes, item_id, path, row):
    fakes.outside.on("GET", GITLAB_API + path, (200, {}, row))
    missing(store, item_id)


@pytest.mark.parametrize("item_id", ["issues/4/notes/70", "merge_requests/5/notes/60", "merge_requests/4",
                                     "issues/3", "merge_requests/3/notes/60"])
def test_a_number_of_the_other_kind_or_of_another_item_is_not_given(store, item_id):
    missing(store, item_id)


@pytest.mark.parametrize("item_id, row", [
    ("issues/4/notes/60", gitlab_note(60, 5, "guest", LATER)),
    ("issues/4/notes/60", gitlab_note(60, 4, "guest", LATER, merge_request=True)),
    ("issues/4/notes/60", gitlab_note(60, 4, "guest", LATER, noteable_type="Commit", noteable_iid=None)),
    ("issues/04/notes/60", gitlab_note(60, 4, "guest", LATER)),
], ids=["of another issue", "of a merge request", "of a commit", "another notation of the issue"])
def test_req164_a_note_of_something_else_is_not_given(store, fakes, item_id, row):
    fakes.outside.on("GET", f"{GITLAB_API}/{item_id}", (200, {}, row))
    missing(store, item_id)


@pytest.mark.parametrize("change", [{"noteable_type": None}, {"noteable_iid": None}, {"noteable_iid": "4"},
                                    {"noteable_iid": 5}, {"noteable_type": "Commit"}])
def test_a_listing_with_a_note_of_something_else_is_not_understood(store, fakes, change):
    gitlab_serve(fakes.outside, issues=[gitlab_issue(4, "x", LATER)])
    fakes.outside.on("GET", GITLAB_API + "/issues/4/notes", (200, {}, [gitlab_note(1, 4, "x", LATER, **change)]))
    for query in ("in:issues/4", f"since:{SINCE}"):
        answer = store.list(STORE, query, None)
        assert answer["ok"] is False and "알아볼 수 없다" in answer["error"]


@pytest.mark.parametrize("field", ["noteable_type", "noteable_iid"])
def test_a_note_that_does_not_say_what_it_is_of_is_not_understood(store, fakes, field):
    row = {key: value for key, value in gitlab_note(60, 4, "guest", LATER).items() if key != field}
    fakes.outside.on("GET", GITLAB_API + "/issues/4/notes/60", (200, {}, row))
    answer = store.read(STORE, "issues/4/notes/60")
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"]


# --- who wrote it -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("username", ["project_12_bot", "project_12_bot_a1b2c3", "group_3_bot", "group_3_bot_zz"])
def test_req173_a_project_bot_in_the_list_is_not_true(open_store, fakes, username):
    store = open_store(CASE, fakes, answer_authors=[username])
    gitlab_serve(fakes.outside, [gitlab_merge_request(3, username, LATER)], notes=[
        gitlab_note(1, 3, username, LATER, merge_request=True)])
    for item_id in ("merge_requests/3", "merge_requests/3/notes/1"):
        item = store.read(STORE, item_id)
        assert (item["author"], item["author_listed"]) == (username, False)
    assert {item["author_listed"] for item in store.list(STORE, "in:merge_requests/3", None)["items"]} == {False}
    assert open_store(CASE, fakes).read(STORE, "merge_requests/3")["author_listed"] is None


@pytest.mark.parametrize("username", ["project_12_bots", "xproject_12_bot", "project_x_bot", "project_１２_bot",
                                      "project_12_bot\n", "project__bot", "service_12_bot"])
def test_req173_a_name_that_only_looks_like_a_bot_is_a_person(open_store, fakes, username):
    store = open_store(CASE, fakes, answer_authors=[username])
    gitlab_serve(fakes.outside, issues=[gitlab_issue(4, username, LATER)])
    assert store.read(STORE, "issues/4")["author_listed"] is True


def test_req173_the_case_of_a_name_does_not_count(open_store, fakes):
    store = open_store(CASE, fakes, answer_authors=["Dev-Listed"])
    assert store.read(STORE, "merge_requests/3")["author_listed"] is True


# --- odd answers ------------------------------------------------------------------------------------------------------

def test_missing_users_and_texts_do_not_break_a_listing(store, fakes):
    gitlab_serve(fakes.outside,
                 [{**gitlab_merge_request(3, "x", LATER), "author": None, "description": None, "labels": None}],
                 [{**gitlab_issue(4, "x", LATER), "author": None, "description": None, "labels": None}],
                 [gitlab_note(1, 3, "x", LATER, merge_request=True, author=None, body=None),
                  gitlab_note(2, 4, "x", LATER, author=gitlab_user("x") | {"name": None}, body=None)])
    assert len(kinds(store.list(STORE, f"since:{SINCE}", None))) == 4
    for item_id in ("merge_requests/3", "issues/4", "merge_requests/3/notes/1", "issues/4/notes/2"):
        item = store.read(STORE, item_id)
        assert (item["text"], item.get("author_name")) == ("", None)
        assert "labels" not in item["attributes"]
    assert store.read(STORE, "merge_requests/3")["author"] is None


@pytest.mark.parametrize("change", [{"created_at": None}, {"created_at": "odd-value"}, {"iid": "odd-value"},
                                    {"iid": True}, {"created_at": "2026-12-26T09:00:00"}, {"updated_at": "odd-value"}])
def test_an_answer_that_cannot_be_read_is_an_error_that_does_not_quote_it(store, fakes, change):
    row = {**gitlab_merge_request(3, "guest", LATER), **change}
    fakes.outside.on("GET", GITLAB_API + "/merge_requests/3", (200, {}, row))
    fakes.outside.on("GET", GITLAB_API + "/merge_requests", (200, {}, [row]))
    for answer in (store.read(STORE, "merge_requests/3"), store.list(STORE, f"since:{SINCE}", None)):
        assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


@pytest.mark.parametrize("change", [{"created_at": "odd-value"}, {"id": "odd-value"}, {"id": True},
                                    {"system": "odd-value"}, {"updated_at": "odd-value"}])
def test_a_note_that_cannot_be_read_is_an_error_that_does_not_quote_it(store, fakes, change):
    row = {**gitlab_note(1, 4, "guest", LATER), **change}
    gitlab_serve(fakes.outside, issues=[gitlab_issue(4, "guest", LATER)])
    fakes.outside.on("GET", GITLAB_API + "/issues/4/notes", (200, {}, [row]))
    fakes.outside.on("GET", GITLAB_API + "/issues/4/notes/1", (200, {}, row))
    for answer in (store.read(STORE, "issues/4/notes/1"), store.list(STORE, "in:issues/4", None)):
        assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


@pytest.mark.parametrize("data", [{"odd-value": 1}, ["odd-value"], None, [[1]]])
def test_a_listing_of_another_shape_is_an_error_as_well(store, fakes, data):
    fakes.outside.always = (200, {}, data)
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "odd-value" not in answer["error"]


# --- the policy -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("key, value", [
    ("project", "odd-value\n"), ("project", "odd-value//a"), ("project", "odd-value/"), ("project", "/odd-value"),
    ("project", "odd-value/.."), ("project", "./odd-value"), ("project", "odd-value/한글"), ("project", ""),
    ("project", 0), ("project", -3), ("project", True),
    ("base_url", "http://odd-value.test"), ("base_url", "https://odd-value:x@gitlab.test"),
    ("include", []), ("include", ["issues", "odd-value"]), ("include", ["issues", "issues"]),
    ("include", ["pull_requests"])])
def test_a_value_that_does_not_fit_is_refused_by_its_key(open_run, fakes, key, value):
    with pytest.raises(ValueError, match=f"{key}") as refused:
        open_run(CASE, fakes, **{key: value})
    assert "odd-value" not in str(refused.value)


def test_a_key_nobody_knows_is_refused(open_run, fakes):
    with pytest.raises(ValueError, match="repo"):
        open_run(CASE, fakes, repo="x")


def test_the_description_tells_the_ids_and_what_a_system_note_is(store):
    [shown] = [found for found in store.stores()["stores"] if found["name"] == STORE]
    assert shown["item_kinds"] == ["merge_request", "issue", "comment", "system_note"]
    for part in ("merge_requests/3", "merge_requests/3/notes/55", "issues/4", "issues/4/notes/60", "system_note"):
        assert part in shown["query_help"]
