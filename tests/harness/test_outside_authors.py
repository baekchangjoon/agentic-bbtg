"""Whether the author of a post is on the policy's list, in a listing and in the envelope."""
from __future__ import annotations

import pytest

from tests.harness.outside_support import (CASES, SINCE, SLACK_CHANNEL, STORE, TEAMS_CHAT, each_case, each_http_case,
                                           gitlab_issue, gitlab_serve, jira_comment, jira_person, jira_serve,
                                           jira_ticket, slack_message, slack_serve, slack_ts, teams_message,
                                           teams_serve)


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


# --- without a list, the envelope tells what is not a person's own text -----------------------------------------------

@each_http_case
def test_req173_a_persons_own_text_has_neither_key(open_store, fakes, case):
    store = open_store(case, fakes)
    for item_id in (case.main_id, case.old_edited_id):   # the second was edited by its author
        assert not {"author_kind", "edited_by"} & set(store.read(STORE, item_id)["attributes"])


def test_req173_gitlab_tells_its_own_notes_and_those_of_bots(open_store, fakes):
    store = open_store(CASES["gitlab"], fakes)
    assert store.read(STORE, "merge_requests/3/notes/54")["attributes"]["author_kind"] == "service"
    gitlab_serve(fakes.outside, issues=[gitlab_issue(4, "project_12_bot", SINCE)])
    assert store.read(STORE, "issues/4")["attributes"]["author_kind"] == "bot"


@pytest.mark.parametrize("more, expected", [
    ({"edited": {"user": "U0OTHER", "ts": slack_ts(SINCE)}}, {"edited_by": "U0OTHER"}),
    ({"edited": {"ts": slack_ts(SINCE)}}, {"edited_by": "unknown"}),
    ({"bot_id": "B0BOT"}, {"author_kind": "bot"}),
    ({"subtype": "channel_topic"}, {"author_kind": "service"})])
def test_req173_slack_tells_who_edited_and_what_wrote(open_store, fakes, more, expected):
    store = open_store(CASES["slack"], fakes)
    row = slack_message(SINCE, **more)
    slack_serve(fakes.outside, history={SLACK_CHANNEL: [row]})
    attributes = store.read(STORE, f"channels/{SLACK_CHANNEL}/messages/{row['ts']}")["attributes"]
    assert {key: value for key, value in attributes.items() if key in ("edited_by", "author_kind")} == expected


@pytest.mark.parametrize("editor, expected", [(jira_person("acc-other"), "acc-other"), (None, "unknown")])
def test_req173_jira_tells_who_edited_a_comment(open_store, fakes, editor, expected):
    store = open_store(CASES["jira"], fakes)
    comment = jira_comment(1, "acc-guest", "2026-12-25T09:00:00Z", SINCE, updateAuthor=editor)
    jira_serve(fakes.outside, [jira_ticket("ORD-3", "acc-guest", SINCE)], {"ORD-3": [comment]})
    assert store.read(STORE, "issues/ORD-3/comments/1")["attributes"]["edited_by"] == expected


def test_req173_teams_tells_what_an_application_wrote(open_store, fakes):
    store = open_store(CASES["teams-graph"], fakes)
    row = teams_message(SINCE, **{"from": {"application": {"id": "app-1", "displayName": "CI"}, "user": None}})
    teams_serve(fakes, chats={TEAMS_CHAT: [row]})
    assert store.read(STORE, f"chats/{TEAMS_CHAT}/messages/{row['id']}")["attributes"]["author_kind"] == "bot"
