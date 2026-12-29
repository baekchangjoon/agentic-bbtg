"""What is only true of Slack. What every kind promises is tested over CASES in the other test_outside files."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from harness.context_store.adapters._http import Limits
from harness.context_store.adapters.slack import moment_of, ts_of
from tests.harness.outside_support import (CASES, SINCE, SLACK_API, SLACK_CHANNEL, SLACK_MAIN, SLACK_USERS, STORE,
                                           slack_message, slack_parent, slack_reply, slack_serve, slack_ts)

CASE = CASES["slack"]
FAR = "2026-12-26T10:00:00Z"
SINCE_AT = datetime(2026, 12, 26, 9, tzinfo=timezone.utc)


@pytest.fixture
def store(open_store, fakes):
    return open_store(CASE, fakes)


def mid(ts: str) -> str:
    return f"channels/{SLACK_CHANNEL}/messages/{ts}"


def rid(thread: str, ts: str) -> str:
    return f"{mid(thread)}/replies/{ts}"


def kinds(answer: dict) -> dict[str, str]:
    assert answer["ok"] is True, answer
    return {item["id"]: item["kind"] for item in answer["items"]}


def missing(store, item_id: str) -> None:
    answer = store.read(STORE, item_id)
    assert answer == {"ok": False, "error": f"there is no item {item_id!r} in the store {STORE!r}"}
    assert store.list(STORE, f"in:{item_id}", None)["ok"] is False


def serve(fakes, history: list[dict] = (), threads: dict[str, list[dict]] | None = None, **more) -> None:
    """Replaces what the case registered: this channel's list and these threads (the key is the ts of the first
    message, which comes first in the list)."""
    slack_serve(fakes.outside, history={SLACK_CHANNEL: list(history)},
                threads={(SLACK_CHANNEL, ts): rows for ts, rows in (threads or {}).items()}, users=SLACK_USERS, **more)


def asked(fakes, method: str) -> list:
    return [seen for seen in fakes.outside.requests if seen.path == f"{SLACK_API}/{method}"]


def thread_of(moment: str, replies: list[str], user: str = "U0LISTED", **more) -> tuple[dict, list[dict], dict]:
    """The first message of a thread, its replies (at these moments) and the `threads` entry for `serve`."""
    thread = slack_ts(moment)
    rows = [slack_reply(thread, each) for each in replies]
    first = slack_parent(moment, user, rows, **more)
    return first, rows, {thread: [first, *rows]}


# --- the items --------------------------------------------------------------------------------------------------------

def test_req166_messages_and_replies_are_items_of_their_own(store):
    thread, hours = SLACK_MAIN, ("11:00", "11:30", "12:00")
    assert kinds(store.list(STORE, f"since:{SINCE}", None)) == {
        mid(slack_ts("2026-12-26T11:00:00Z")): "message", mid(slack_ts("2026-12-26T13:00:00Z")): "message",
        mid(slack_ts("2026-12-26T15:00:00Z")): "message", rid(thread, slack_ts(SINCE)): "message",
        **{rid(thread, slack_ts(f"2026-12-26T{hour}:00Z")): "message" for hour in hours}}
    reply = store.read(STORE, rid(thread, slack_ts(SINCE)))
    assert reply["links"] == [{"rel": "parent", "id": mid(thread)}]
    assert (reply["kind"], reply["author"], reply["written_at"]) == ("message", "U0GUEST", SINCE)
    assert reply["format"] == {"name": "slack.web", "version": "web-api", "read_as": None}
    assert store.read(STORE, mid(thread))["links"] == []


def test_req166_a_thread_and_its_replies_come_with_in(store):
    assert set(kinds(store.list(STORE, f"in:{mid(SLACK_MAIN)}", None))) == {
        mid(SLACK_MAIN), rid(SLACK_MAIN, slack_ts("2026-12-25T09:00:00Z")), rid(SLACK_MAIN, slack_ts(SINCE)),
        *(rid(SLACK_MAIN, slack_ts(f"2026-12-26T{hour}:00Z")) for hour in ("11:00", "11:30", "12:00"))}


def test_req166_a_new_reply_in_an_old_thread_is_found(store, fakes):
    first, rows, threads = thread_of("2026-12-13T09:00:00Z", [FAR])   # 13 days before since
    serve(fakes, [first], threads)
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {rid(first["ts"], rows[0]["ts"])}
    [history] = asked(fakes, "conversations.history")
    assert (history.query["oldest"], history.query["inclusive"]) == (slack_ts("2026-12-12T09:00:00Z"), "true")
    [replies] = asked(fakes, "conversations.replies")
    assert (replies.query["ts"], replies.query["oldest"], replies.query["inclusive"]) == (
        first["ts"], slack_ts(SINCE), "true")


def test_req166_a_thread_older_than_the_look_back_is_read_with_in_only(store, fakes):
    first, rows, threads = thread_of("2026-12-11T09:00:00Z", [FAR])   # 15 days before since
    serve(fakes, [first], threads)
    assert kinds(store.list(STORE, f"since:{SINCE}", None)) == {}
    assert asked(fakes, "conversations.replies") == []
    assert set(kinds(store.list(STORE, f"in:{mid(first['ts'])}", None))) == {mid(first["ts"]),
                                                                              rid(first["ts"], rows[0]["ts"])}


@pytest.mark.parametrize("days, found", [(0, False), (14, False), (15, True), (20, True)])
def test_the_look_back_is_a_policy_option(open_store, fakes, days, found):
    store = open_store(CASE, fakes, thread_lookback_days=days)
    first, rows, threads = thread_of("2026-12-11T09:00:00Z", [FAR])
    serve(fakes, [first], threads)
    assert bool(kinds(store.list(STORE, f"since:{SINCE}", None))) is found
    assert asked(fakes, "conversations.history")[0].query["oldest"] == ts_of(SINCE_AT - timedelta(days=days))


def test_a_thread_whose_last_reply_is_before_since_is_not_read(store, fakes):
    first, _, threads = thread_of("2026-12-20T09:00:00Z", ["2026-12-21T10:00:00Z"])
    serve(fakes, [first], threads)
    assert kinds(store.list(STORE, f"since:{SINCE}", None)) == {}
    assert asked(fakes, "conversations.replies") == []


def test_a_thread_whose_last_reply_was_exactly_at_since_is_read(store, fakes):
    first, rows, threads = thread_of("2026-12-20T09:00:00Z", [SINCE])
    serve(fakes, [first], threads)
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {rid(first["ts"], rows[0]["ts"])}


def test_a_thread_that_does_not_say_when_its_last_reply_was_is_read(store, fakes):
    first, rows, threads = thread_of("2026-12-20T09:00:00Z", [FAR])
    del first["latest_reply"]
    serve(fakes, [first], {first["ts"]: [first, *rows]})
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {rid(first["ts"], rows[0]["ts"])}


def test_a_message_that_is_its_own_thread_without_a_count_is_read(store, fakes):
    first, rows, threads = thread_of("2026-12-20T09:00:00Z", [FAR])
    for key in ("reply_count", "latest_reply"):
        del first[key]
    serve(fakes, [first], {first["ts"]: [first, *rows]})
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {rid(first["ts"], rows[0]["ts"])}


def test_a_thread_without_replies_is_not_read(store, fakes):
    serve(fakes, [slack_message(FAR, thread_ts=slack_ts(FAR), reply_count=0)])
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {mid(slack_ts(FAR))}
    assert asked(fakes, "conversations.replies") == []


def test_every_channel_of_the_policy_is_read(open_store, fakes):
    store = open_store(CASE, fakes, channels=[SLACK_CHANNEL, "G0PRIVATE9"])
    slack_serve(fakes.outside, history={SLACK_CHANNEL: [slack_message(FAR)], "G0PRIVATE9": [slack_message(FAR, "U0X")]},
                users=SLACK_USERS)
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {
        mid(slack_ts(FAR)), f"channels/G0PRIVATE9/messages/{slack_ts(FAR)}"}
    assert [seen.query["channel"] for seen in asked(fakes, "conversations.history")] == [SLACK_CHANNEL, "G0PRIVATE9"]


def test_only_the_channels_of_the_policy_are_asked_for(open_store, fakes):
    store = open_store(CASE, fakes, channels=["C0OTHER999"])
    serve(fakes, [slack_message(FAR)])
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "채널" in answer["error"]
    assert {seen.query["channel"] for seen in fakes.outside.requests} == {"C0OTHER999"}


# --- who wrote it, and what it says -----------------------------------------------------------------------------------

def test_req166_a_bot_is_its_own_id_and_never_true(open_store, fakes):
    store = open_store(CASE, fakes, answer_authors=["U0LISTED", "B0BOT"])
    bot = slack_message(FAR, "U0LISTED", bot_id="B0BOT", subtype="bot_message")
    only_bot = {key: value for key, value in slack_message("2026-12-26T10:30:00Z", bot_id="B0BOT").items()
                if key != "user"}
    serve(fakes, [bot, only_bot])
    listed = store.list(STORE, f"since:{SINCE}", None)
    assert [(item["author"], item["author_listed"]) for item in listed["items"]] == [("B0BOT", False)] * 2
    assert store.read(STORE, mid(bot["ts"]))["author_listed"] is False
    assert asked(fakes, "users.info") == []   # a bot has no user to look up


def test_req166_an_edited_message_tells_when(store, fakes):
    serve(fakes, [slack_message("2026-12-25T10:00:00Z", edited={"user": "U0GUEST", "ts": slack_ts(FAR, 250)})])
    item = store.read(STORE, mid(slack_ts("2026-12-25T10:00:00Z")))
    assert item["written_at"] == "2026-12-25T10:00:00Z"
    assert item["attributes"]["edited_at"] == "2026-12-26T10:00:00.000250Z"
    assert item["source"]["revision"] == "2026-12-26T10:00:00.000250Z"


@pytest.mark.parametrize("editor, listed, answer", [
    ("U0GUEST", ["U0LISTED"], False), ("U0GUEST", ["U0LISTED", "U0GUEST"], True), ("U0LISTED", ["U0LISTED"], True),
    ("U0LISTED", ["U0GUEST"], False), (None, ["U0LISTED"], False), (None, ["U0LISTED", "?"], False)])
def test_req173_a_message_that_somebody_else_edited_is_listed_only_when_both_are(open_store, fakes, editor, listed,
                                                                               answer):
    store = open_store(CASE, fakes, answer_authors=listed)
    edit = {"ts": slack_ts(FAR), **({"user": editor} if editor else {})}
    serve(fakes, [slack_message("2026-12-25T10:00:00Z", "U0LISTED", edited=edit)])
    assert store.read(STORE, mid(slack_ts("2026-12-25T10:00:00Z")))["author_listed"] is answer


@pytest.mark.parametrize("subtype", ["channel_join", "channel_topic", "channel_archive", "group_join", "group_name"])
@pytest.mark.parametrize("changes", [{}, {"answer_authors": ["U0GUEST"]}], ids=["no list", "its user is listed"])
def test_req173_what_slack_wrote_itself_is_never_listed(open_store, fakes, subtype, changes):
    store = open_store(CASE, fakes, **changes)
    serve(fakes, [slack_message(FAR, subtype=subtype, text="<@U0GUEST> has joined the channel")])
    [item] = store.list(STORE, f"since:{SINCE}", None)["items"]
    assert (item["author"], item["author_listed"]) == ("U0GUEST", False)
    assert store.read(STORE, item["id"])["author_listed"] is False


def test_a_message_of_what_slack_wrote_is_that_even_when_a_bot_is_named(open_store, fakes):
    store = open_store(CASE, fakes, answer_authors=["U0GUEST", "B0BOT"])
    serve(fakes, [slack_message(FAR, subtype="channel_join", bot_id="B0BOT")])
    [item] = store.list(STORE, f"since:{SINCE}", None)["items"]
    assert (item["author"], item["author_listed"]) == ("U0GUEST", False)


@pytest.mark.parametrize("subtype", ["pinned_item", "unpinned_item", "reminder_add", "document_mention",
                                     "file_mention", "bot_add", "bot_remove", "something_slack_adds_later", ""])
@pytest.mark.parametrize("changes", [{}, {"answer_authors": ["U0GUEST"]}], ids=["no list", "its user is listed"])
def test_req173_only_what_a_person_wrote_counts_as_that_persons(open_store, fakes, subtype, changes):
    store = open_store(CASE, fakes, **changes)
    serve(fakes, [slack_message(FAR, subtype=subtype)])
    [item] = store.list(STORE, f"since:{SINCE}", None)["items"]
    assert (item["author"], item["author_listed"]) == ("U0GUEST", False)
    assert store.read(STORE, item["id"])["author_listed"] is False


@pytest.mark.parametrize("subtype", ["file_share", "me_message", "thread_broadcast", "reply_broadcast"])
def test_req173_these_subtypes_are_a_persons(open_store, fakes, subtype):
    store = open_store(CASE, fakes, answer_authors=["U0GUEST"])
    serve(fakes, [slack_message(FAR, subtype=subtype)])
    assert [item["author_listed"] for item in store.list(STORE, f"since:{SINCE}", None)["items"]] == [True]


def test_a_message_of_a_person_with_another_subtype_is_a_persons(open_store, fakes):
    store = open_store(CASE, fakes, answer_authors=["U0GUEST"])
    serve(fakes, [slack_message(FAR, subtype="file_share"),
                  slack_message("2026-12-26T10:30:00Z", subtype="me_message")])
    assert [item["author_listed"] for item in store.list(STORE, f"since:{SINCE}", None)["items"]] == [True, True]


def test_the_text_is_the_mrkdwn_as_it_is(store, fakes):
    text = "*bold* <@U0LISTED> <https://example.com/a?b=1&amp;c=2|a link> :tada:\n```code```"
    serve(fakes, [slack_message(FAR, text=text)])
    assert store.read(STORE, mid(slack_ts(FAR)))["text"] == text


@pytest.mark.parametrize("more, text", [
    ({"attachments": [{"text": "첫째", "fallback": "x"}, {"fallback": "둘째"}, {"title": "셋째 없음"}]}, "첫째\n둘째"),
    ({"attachments": [{"fallback": "하나"}], "blocks": [{"type": "section", "text": {"type": "mrkdwn",
                                                                                   "text": "블록"}}]}, "하나"),
    ({"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "블록 하나"}},
                 {"type": "section", "fields": [{"type": "plain_text", "text": "블록 둘"}]}]}, "블록 하나\n블록 둘"),
    ({"blocks": [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
        {"type": "text", "text": "서식 있는 글"}]}]}]}, ""),
    ({"blocks": [{"type": "divider"}], "attachments": []}, ""),
], ids=["attachments", "attachments before blocks", "blocks", "rich text is no text object", "nothing"])
def test_a_bot_without_text_says_what_its_attachments_and_blocks_say(store, fakes, more, text):
    serve(fakes, [slack_message(FAR, text="", bot_id="B0BOT", **more)])
    assert store.read(STORE, mid(slack_ts(FAR)))["text"] == text


@pytest.mark.parametrize("more", [
    {"attachments": [{"text": "붙임", "fallback": "x"}]},
    {"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "블록"}}]},
    {"attachments": [{"title": "링크", "title_link": "https://example.com", "text": "미리 보기"}]}])
def test_what_a_person_wrote_is_the_text_and_never_attachments_or_blocks(store, fakes, more):
    serve(fakes, [slack_message(FAR, text="", **more)])
    assert store.read(STORE, mid(slack_ts(FAR)))["text"] == ""
    serve(fakes, [slack_message(FAR, text="글", **more)])
    assert store.read(STORE, mid(slack_ts(FAR)))["text"] == "글"


MARK = "[전달한 글: 내용은 싣지 않음]"
ORIGINAL = "SECRET-ORIGINAL"


def shared(channel: str = "C0OUTSIDE9", ts: str | None = None, key: str = "is_share", **more) -> dict:
    return {key: True, "channel_id": channel, "author_id": "U0OTHER", "ts": ts or slack_ts("2026-12-20T08:00:00Z"),
            "text": ORIGINAL, "fallback": ORIGINAL, **more}


def test_a_forwarded_message_without_words_is_marked_and_never_given(store, fakes):
    serve(fakes, [slack_message(FAR, text="", attachments=[shared()])])
    for answer in (store.read(STORE, mid(slack_ts(FAR))), store.list(STORE, f"since:{SINCE}", None)):
        assert ORIGINAL not in str(answer) and "C0OUTSIDE9" not in str(answer)
    item = store.read(STORE, mid(slack_ts(FAR)))
    assert item["text"] == MARK and item["links"] == []


@pytest.mark.parametrize("key", ["is_share", "is_msg_unfurl"])
def test_a_forwarded_message_with_words_has_the_mark_as_the_last_line_once_for_each(store, fakes, key):
    serve(fakes, [slack_message(FAR, text="이것 봐", attachments=[shared(key=key), {"text": "미리 보기"},
                                                                   shared(key=key)])])
    assert store.read(STORE, mid(slack_ts(FAR)))["text"] == f"이것 봐\n{MARK}\n{MARK}"


def test_a_forwarded_message_of_a_channel_of_the_policy_is_linked(open_store, fakes):
    store = open_store(CASE, fakes, channels=[SLACK_CHANNEL, "C0INSIDE99"])
    other, thread = slack_ts("2026-12-20T08:00:00Z"), slack_ts("2026-12-19T08:00:00Z")
    serve(fakes, [slack_message(FAR, text="", attachments=[
        shared("C0INSIDE99", other), shared("C0INSIDE99", other, thread_ts=thread), shared("C0INSIDE99", other),
        shared("C0INSIDE99", "1766800000"), shared("C0INSIDE99", "x"), shared("C0OUTSIDE9", other)])])
    item = store.read(STORE, mid(slack_ts(FAR)))
    assert item["links"] == [
        {"rel": "refers_to", "id": f"channels/C0INSIDE99/messages/{other}"},
        {"rel": "refers_to", "id": f"channels/C0INSIDE99/messages/{thread}/replies/{other}"}]
    assert item["text"] == "\n".join([MARK] * 6) and ORIGINAL not in str(item)


def test_a_forwarded_reply_is_found_by_the_thread_of_its_link(open_store, fakes):
    store = open_store(CASE, fakes, channels=[SLACK_CHANNEL, "C0INSIDE99"])
    other, thread = slack_ts("2026-12-20T08:00:00Z"), slack_ts("2026-12-19T08:00:00Z")
    link = f"https://acme.slack.com/archives/C0INSIDE99/p{other.replace('.', '')}"
    serve(fakes, [slack_message(FAR, text="", attachments=[
        shared("C0INSIDE99", other, from_url=f"{link}?thread_ts={thread}&cid=C0INSIDE99"),   # taken
        shared("C0INSIDE99", other, thread_ts=thread, from_url=f"{link}?thread_ts={other}&cid=C0INSIDE99"),   # own wins
        shared("C0INSIDE99", other, from_url=f"{link}?thread_ts={thread}&cid=C0OTHER999"),   # another channel
        shared("C0INSIDE99", other, from_url=f"{link}?thread_ts={thread}"),   # no channel to compare
        shared("C0INSIDE99", other, from_url=f"{link}?thread_ts=17668&cid=C0INSIDE99"),   # not a ts
        shared("C0INSIDE99", other, from_url=f"{link}?thread_ts={thread}&thread_ts={other}&cid=C0INSIDE99"),
        shared("C0INSIDE99", other, from_url=link), shared("C0INSIDE99", other, from_url=5)])])
    ids = [found["id"] for found in store.read(STORE, mid(slack_ts(FAR)))["links"]]
    assert ids == [f"channels/C0INSIDE99/messages/{thread}/replies/{other}", f"channels/C0INSIDE99/messages/{other}"]


def test_the_notes_say_a_forwarded_link_can_miss_a_reply(store):
    assert "항목이 없다" in [found["query_help"] for found in store.stores()["stores"] if found["name"] == STORE][0]


@pytest.mark.parametrize("writer", [{"bot_id": "B0BOT"}, {"subtype": "pinned_item"}])
def test_a_bot_or_slack_without_text_says_its_attachments_but_not_a_forwarded_message(store, fakes, writer):
    serve(fakes, [slack_message(FAR, text="", attachments=[shared(), {"text": "안내"}], **writer)])
    item = store.read(STORE, mid(slack_ts(FAR)))
    assert item["text"] == f"안내\n{MARK}" and ORIGINAL not in str(item)


def test_the_text_of_the_message_wins_over_its_attachments(store, fakes):
    serve(fakes, [slack_message(FAR, text="글", attachments=[{"text": "붙임"}])])
    assert store.read(STORE, mid(slack_ts(FAR)))["text"] == "글"


def test_the_names_of_the_files_are_the_attachments(store, fakes):
    serve(fakes, [slack_message(FAR, files=[{"name": "log.txt"}, {"id": "F1"}, {"name": "b.png"}])])
    assert store.read(STORE, mid(slack_ts(FAR)))["attributes"]["attachments"] == ["log.txt", "b.png"]


def test_a_message_has_no_title_and_no_state(store):
    item = store.read(STORE, mid(SLACK_MAIN))
    assert (item["title"], "state" not in item["attributes"], "labels" not in item["attributes"]) == (None, True, True)


# --- what the service tells about a reply and a thread ----------------------------------------------------------------

def test_a_reply_also_sent_to_the_channel_is_one_item(store, fakes):
    first, rows, threads = thread_of("2026-12-20T09:00:00Z", [FAR])
    broadcast = {**rows[0], "subtype": "thread_broadcast"}
    serve(fakes, [first, broadcast], {first["ts"]: [first, broadcast]})
    items = store.list(STORE, f"since:{SINCE}", None)["items"]
    assert [item["id"] for item in items] == [rid(first["ts"], broadcast["ts"])]
    assert store.read(STORE, items[0]["id"])["links"] == [{"rel": "parent", "id": mid(first["ts"])}]


def test_a_reply_also_sent_to_the_channel_is_found_in_a_thread_older_than_the_look_back(store, fakes):
    first, rows, threads = thread_of("2026-11-20T09:00:00Z", [FAR])
    broadcast = {**rows[0], "subtype": "thread_broadcast"}
    serve(fakes, [broadcast], {first["ts"]: [first, broadcast]})
    assert [item["id"] for item in store.list(STORE, f"since:{SINCE}", None)["items"]] == [
        rid(first["ts"], broadcast["ts"])]
    assert asked(fakes, "conversations.replies") == []


def test_the_first_message_is_not_a_reply_to_itself(store, fakes):
    for query in (f"since:{SINCE}", f"in:{mid(SLACK_MAIN)}"):
        assert rid(SLACK_MAIN, SLACK_MAIN) not in kinds(store.list(STORE, query, None))
    fakes.outside.requests.clear()
    missing(store, rid(SLACK_MAIN, SLACK_MAIN))
    assert fakes.calls() == 0


def test_replies_under_a_deleted_message_are_read(store, fakes):
    thread = slack_ts("2026-12-24T09:00:00Z")
    gone = {"type": "message", "subtype": "tombstone", "text": "This message was deleted.", "ts": thread,
            "thread_ts": thread, "reply_count": 1, "latest_reply": slack_ts(FAR), "hidden": True}
    reply = slack_reply(thread, FAR)
    serve(fakes, [gone], {thread: [gone, reply]})
    assert kinds(store.list(STORE, f"since:{SINCE}", None)) == {rid(thread, reply["ts"]): "message"}
    assert set(kinds(store.list(STORE, f"in:{rid(thread, reply['ts'])}", None))) == {rid(thread, reply["ts"])}
    missing(store, mid(thread))


def test_one_message_and_one_reply_are_read_by_their_ts(store, fakes):
    thread, reply = SLACK_MAIN, slack_ts(SINCE)
    assert store.read(STORE, mid(thread))["ok"] is True and store.read(STORE, rid(thread, reply))["ok"] is True
    [history] = asked(fakes, "conversations.history")
    assert {key: history.query[key] for key in ("channel", "latest", "oldest", "inclusive", "limit")} == {
        "channel": SLACK_CHANNEL, "latest": thread, "oldest": thread, "inclusive": "true", "limit": "1"}
    [replies] = asked(fakes, "conversations.replies")
    assert {key: replies.query[key] for key in ("channel", "ts", "latest", "oldest", "inclusive")} == {
        "channel": SLACK_CHANNEL, "ts": thread, "latest": reply, "oldest": reply, "inclusive": "true"}


def test_a_neighbour_is_not_given_for_the_message_that_was_asked_for(store, fakes):
    neighbour = slack_message(FAR, "U0GUEST")
    asked_ts = slack_ts(FAR, 1)
    fakes.outside.on("GET", f"{SLACK_API}/conversations.history", (200, {}, {"ok": True, "messages": [neighbour]}))
    missing(store, mid(asked_ts))
    reply = slack_reply(SLACK_MAIN, FAR)
    first = slack_message("2026-12-24T09:00:00Z", "U0LISTED", thread_ts=SLACK_MAIN)
    fakes.outside.on("GET", f"{SLACK_API}/conversations.replies", (200, {}, {"ok": True, "messages": [first, reply]}))
    missing(store, rid(SLACK_MAIN, asked_ts))
    assert store.read(STORE, rid(SLACK_MAIN, reply["ts"]))["ok"] is True


def test_a_message_that_is_the_first_one_of_the_answer_is_not_taken_for_the_one_asked_for(store, fakes):
    parent = slack_message("2026-12-24T09:00:00Z", "U0LISTED", thread_ts=SLACK_MAIN)
    fakes.outside.on("GET", f"{SLACK_API}/conversations.replies", (200, {}, {"ok": True, "messages": [parent]}))
    missing(store, rid(SLACK_MAIN, slack_ts(FAR)))


def test_a_reply_asked_for_as_a_message_and_a_message_as_a_reply_are_not_there(store, fakes):
    reply = slack_reply(SLACK_MAIN, FAR)
    fakes.outside.on("GET", f"{SLACK_API}/conversations.history", (200, {}, {"ok": True, "messages": [reply]}))
    missing(store, mid(reply["ts"]))   # it is a reply: its id is the one of a reply
    plain = slack_message(FAR)
    fakes.outside.on("GET", f"{SLACK_API}/conversations.replies", (200, {}, {"ok": True, "messages": [plain]}))
    missing(store, rid(SLACK_MAIN, plain["ts"]))   # not of that thread


def test_the_id_of_a_reply_is_made_from_the_answer_and_not_from_what_was_asked_for(store, fakes):
    other = slack_ts("2026-12-23T09:00:00Z")
    reply = slack_reply(other, FAR)   # a message of another thread, answered with this ts
    fakes.outside.on("GET", f"{SLACK_API}/conversations.replies", (200, {}, {"ok": True, "messages": [reply]}))
    missing(store, rid(SLACK_MAIN, reply["ts"]))


def test_req172_a_message_that_is_not_there_is_not_found_and_not_an_error(store, fakes):
    fakes.outside.on("GET", f"{SLACK_API}/conversations.history", (200, {}, {"ok": True, "messages": []}))
    missing(store, mid(slack_ts(FAR)))


# --- time -------------------------------------------------------------------------------------------------------------

def test_a_ts_keeps_its_microseconds():
    assert moment_of("1766800000.000100") == datetime.fromtimestamp(1766800000, timezone.utc).replace(microsecond=100)
    assert moment_of("1766800000.999999").microsecond == 999999
    assert ts_of(moment_of("1766800000.000100")) == "1766800000.000100"
    assert ts_of(datetime(2026, 12, 26, 9, 0, 0, 123457, tzinfo=timezone.utc)) == "1798275600.123457"


def test_every_microsecond_of_a_ts_comes_back():
    for micro in (1, 7, 999_999, 123_457):
        ts = f"1798275600.{micro:06d}"
        assert moment_of(ts).microsecond == micro and ts_of(moment_of(ts)) == ts


def test_the_time_of_a_listing_is_sent_to_the_microsecond(open_store, fakes):
    store = open_store(CASE, fakes)
    serve(fakes, [])
    assert store.list(STORE, "since:2026-12-26T09:00:00.123457Z", None)["ok"] is True
    [history] = asked(fakes, "conversations.history")
    assert history.query["oldest"] == "1797066000.123457"   # fourteen days before


def test_a_since_from_before_there_was_slack_is_no_error(store, fakes):
    serve(fakes, [])
    assert store.list(STORE, "since:1960-01-01T00:00:00Z", None)["ok"] is True
    assert asked(fakes, "conversations.history")[0].query["oldest"] == "0.000000"


def test_a_time_of_a_message_is_the_ts(store, fakes):
    serve(fakes, [slack_message("2026-12-26T10:00:00Z")])
    [item] = store.list(STORE, f"since:{SINCE}", None)["items"]
    assert item["written_at"] == "2026-12-26T10:00:00Z"


# --- paging -----------------------------------------------------------------------------------------------------------

def page(messages: list[dict], cursor: str | None = None, **more) -> tuple[int, dict, dict]:
    metadata = {} if cursor is None else {"response_metadata": {"next_cursor": cursor}}
    return 200, {}, {"ok": True, "messages": messages, "has_more": bool(cursor), **metadata, **more}


def serve_pages(fakes, *pages) -> list:
    """The listing of the channel answers these in turn, whatever the cursor; the cursors that came are collected."""
    cursors, answers = [], iter(pages)

    def reply(seen):
        cursors.append(seen.query.get("cursor"))
        return next(answers)
    fakes.outside.on("GET", f"{SLACK_API}/conversations.history", reply)
    return cursors


def test_the_pages_follow_the_cursors_and_end_without_one(store, fakes):
    cursors = serve_pages(fakes, page([slack_message(FAR)], "c1"), page([slack_message("2026-12-26T11:00:00Z")], "c2"),
                          page([slack_message("2026-12-26T12:00:00Z")]))
    assert len(kinds(store.list(STORE, f"since:{SINCE}", None))) == 3
    assert cursors == [None, "c1", "c2"]


@pytest.mark.parametrize("last", [page([], ""), page([], None), page([], "", has_more=False)])
def test_an_empty_or_missing_cursor_ends_the_listing(store, fakes, last):
    serve_pages(fakes, page([slack_message(FAR)], "c1"), last)
    assert len(kinds(store.list(STORE, f"since:{SINCE}", None))) == 1


def test_an_empty_page_with_a_cursor_is_not_the_last(store, fakes):
    cursors = serve_pages(fakes, page([], "c1"), page([], "c2"), page([slack_message(FAR)]))
    assert len(kinds(store.list(STORE, f"since:{SINCE}", None))) == 1
    assert cursors == [None, "c1", "c2"]


def test_the_same_cursor_twice_is_an_error(store, fakes):
    cursors = serve_pages(fakes, page([slack_message(FAR)], "c1"), page([], "c1"), page([], "c1"), page([], "c1"))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and len(cursors) <= 3


def test_a_cursor_that_comes_back_later_is_an_error_too(store, fakes):
    serve_pages(fakes, page([], "c1"), page([], "c2"), page([], "c1"), page([], "c1"))
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is False


def test_an_answer_that_says_there_is_more_but_has_no_cursor_is_an_error(store, fakes):
    serve_pages(fakes, (200, {}, {"ok": True, "messages": [slack_message(FAR)], "has_more": True,
                                 "response_metadata": {"next_cursor": ""}}))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"]
    serve_pages(fakes, (200, {}, {"ok": True, "messages": [slack_message(FAR)], "has_more": True}))
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is False


@pytest.mark.parametrize("cursor", [5, ["c"], {"a": 1}])
def test_a_cursor_that_is_no_text_is_an_error(store, fakes, cursor):
    serve_pages(fakes, (200, {}, {"ok": True, "messages": [], "response_metadata": {"next_cursor": cursor}}))
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is False


def test_one_message_is_looked_for_on_every_page_until_it_is_found(store, fakes):
    wanted = slack_message(FAR)
    serve_pages(fakes, page([slack_message("2026-12-26T11:00:00Z")], "c1"), page([wanted]))
    assert store.read(STORE, mid(wanted["ts"]))["ok"] is True
    reply = slack_reply(SLACK_MAIN, FAR)
    answers = iter([page([slack_message("2026-12-24T09:00:00Z", thread_ts=SLACK_MAIN)], "r1"), page([reply])])
    fakes.outside.on("GET", f"{SLACK_API}/conversations.replies", lambda seen: next(answers))
    assert store.read(STORE, rid(SLACK_MAIN, reply["ts"]))["ok"] is True


def test_the_replies_of_a_thread_are_paged_and_the_first_message_is_skipped_on_every_page(store, fakes):
    cursors = []
    first, rows, _ = thread_of("2026-12-24T09:00:00Z", [FAR, "2026-12-26T11:00:00Z", "2026-12-26T12:00:00Z"])
    answers = iter([page([first, rows[0], rows[1]], "r1"), page([first, rows[2]])])

    def replies(seen):
        cursors.append(seen.query.get("cursor"))
        return next(answers)
    serve(fakes, [first])
    fakes.outside.on("GET", f"{SLACK_API}/conversations.replies", replies)
    assert set(kinds(store.list(STORE, f"since:{SINCE}", None))) == {rid(first["ts"], row["ts"]) for row in rows}
    assert cursors == [None, "r1"]


def test_the_item_limit_is_kept_for_the_replies_of_a_thread(open_store, fakes):
    store = open_store(CASE, fakes, limits=Limits(items=2))
    answer = store.list(STORE, f"in:{mid(SLACK_MAIN)}", None)
    assert answer["ok"] is False and "2개" in answer["error"]
    assert len(asked(fakes, "conversations.replies")) == 1


# --- what Slack says when it does not work ----------------------------------------------------------------------------

def said(fakes, error: str | None, headers: dict | None = None, **more) -> None:
    fakes.outside.always = (200, headers or {}, {"ok": False, **({} if error is None else {"error": error}), **more})


def test_req273_ratelimited_in_a_200_is_store_busy(store, fakes):
    said(fakes, "ratelimited", {"Retry-After": "30"})
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and answer["retry_after_s"] == 30 and "ratelimited" not in answer["error"]
    assert len(fakes.outside.requests) == 1


def test_req273_ratelimited_without_a_time_still_asks_to_wait(store, fakes):
    said(fakes, "ratelimited")
    answer = store.read(STORE, mid(SLACK_MAIN))
    assert answer["ok"] is False and answer["retry_after_s"] > 0 and "ratelimited" not in answer["error"]
    assert len(fakes.outside.requests) == 1


@pytest.mark.parametrize("word", ["invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive",
                                  "missing_scope", "no_permission", "access_denied", "not_allowed_token_type",
                                  "team_access_not_granted", "ekm_access_denied", "org_login_required"])
def test_a_token_that_does_not_work_is_told_and_is_not_an_empty_list(store, fakes, word):
    said(fakes, word, needed="channels:history")
    for answer in (store.list(STORE, f"since:{SINCE}", None), store.read(STORE, mid(SLACK_MAIN)),
                   store.list(STORE, f"in:{mid(SLACK_MAIN)}", None)):
        assert answer["ok"] is False and "토큰" in answer["error"]
        assert word not in answer["error"] and "channels:history" not in answer["error"]


@pytest.mark.parametrize("word", ["channel_not_found", "not_in_channel"])
def test_a_channel_that_cannot_be_reached_is_told_and_is_not_an_empty_list(store, fakes, word):
    said(fakes, word)
    for answer in (store.list(STORE, f"since:{SINCE}", None), store.read(STORE, mid(SLACK_MAIN))):
        assert answer["ok"] is False and "채널" in answer["error"] and word not in answer["error"]


@pytest.mark.parametrize("error", ["is_archived", "fatal_error", "internal_error", "", None, 7])
def test_any_other_error_is_told_without_its_word(store, fakes, error):
    said(fakes, error)
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "Slack이 오류로 답했다" in answer["error"]
    if error:
        assert str(error) not in answer["error"]


@pytest.mark.parametrize("word", ["thread_not_found", "message_not_found"])
def test_a_thread_or_message_that_is_not_there_is_no_such_item(store, fakes, word):
    said(fakes, word)
    missing(store, mid(SLACK_MAIN))
    missing(store, rid(SLACK_MAIN, slack_ts(SINCE)))


def test_a_thread_that_is_gone_while_it_is_read_is_an_error_and_not_an_empty_thread(store, fakes):
    fakes.outside.on("GET", f"{SLACK_API}/conversations.replies", (200, {}, {"ok": False, "error": "thread_not_found"}))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "thread_not_found" not in answer["error"]


def test_a_token_that_was_changed_is_not_taken_for_no_answer(store, monkeypatch):
    monkeypatch.setenv("FAKE_SLACK_TOKEN", "another-token-0002")
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "토큰" in answer["error"]


@pytest.mark.parametrize("body", [[], "ok", 5, {}, {"ok": "true"}, {"ok": 1}, {"ok": None},
                                  {"ok": True}, {"ok": True, "messages": {}}, {"ok": True, "messages": "x"},
                                  {"ok": True, "messages": [5]}, {"ok": True, "messages": [{"text": "x"}]},
                                  {"ok": True, "messages": [{"ts": "x", "text": "SECRET-TEXT"}]},
                                  {"ok": True, "messages": [{"ts": "1766800000.0001", "text": "SECRET-TEXT"}]},
                                  {"ok": True, "messages": [{"ts": 1766800000.1, "text": "SECRET-TEXT"}]},
                                  {"ok": True, "messages": [{"ts": "1766800000.000100", "text": 7}]},
                                  {"ok": True, "messages": [{"ts": "1766800000.000100", "text": "SECRET-TEXT",
                                                              "user": ["U"]}]},
                                  {"ok": True, "messages": [{"ts": "1766800000.000100", "text": "SECRET-TEXT",
                                                              "edited": "SECRET-TEXT"}]},
                                  {"ok": True, "messages": [{"ts": "1766800000.000100", "text": "SECRET-TEXT",
                                                              "edited": {"ts": "SECRET-TEXT"}}]},
                                  {"ok": True, "messages": [{"ts": "1766800000.000100", "text": "SECRET-TEXT",
                                                              "thread_ts": "SECRET-TEXT"}]},
                                  {"ok": True, "messages": [{"ts": "1766800000.000100", "text": "SECRET-TEXT",
                                                              "reply_count": "SECRET-TEXT", "thread_ts":
                                                                  "1766800000.000100"}]},
                                  {"ok": True, "messages": [{"ts": "1766800000.000100", "text": "SECRET-TEXT",
                                                              "reply_count": 1, "thread_ts": "1766800000.000100",
                                                              "latest_reply": "SECRET-TEXT"}]}])
def test_an_answer_that_cannot_be_read_is_an_error_that_does_not_quote_it(store, fakes, body):
    fakes.outside.always = (200, {}, body)
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "SECRET" not in str(answer)


def test_a_message_that_cannot_be_read_is_an_error_that_does_not_quote_it(store, fakes):
    fakes.outside.always = (200, {}, {"ok": True, "messages": [{"ts": "SECRET-TEXT"}]})
    answer = store.read(STORE, mid(SLACK_MAIN))
    assert answer["ok"] is False and "SECRET" not in str(answer)


def test_a_missing_text_is_an_empty_one_and_a_missing_user_no_author(store, fakes):
    fakes.outside.always = (200, {}, {"ok": True, "messages": [{"ts": slack_ts(FAR)}]})
    [item] = store.list(STORE, f"since:{SINCE}", None)["items"]
    assert item["author"] is None
    assert store.read(STORE, mid(slack_ts(FAR)))["text"] == ""


# --- who and where ----------------------------------------------------------------------------------------------------

def test_the_name_of_the_author_is_looked_up_when_one_message_is_read(store, fakes):
    assert store.list(STORE, f"in:{mid(SLACK_MAIN)}", None)["ok"] is True
    assert asked(fakes, "users.info") == [] and asked(fakes, "auth.test") == []
    item = store.read(STORE, mid(SLACK_MAIN))
    assert item["attributes"]["author_name"] == "이름 U0LISTED"
    [seen] = asked(fakes, "users.info")
    assert seen.query == {"user": "U0LISTED"}


@pytest.mark.parametrize("user, name", [
    ({"profile": {"real_name": "프로필"}, "real_name": "진짜", "name": "핸들"}, "프로필"),
    ({"profile": {"real_name": ""}, "real_name": "진짜", "name": "핸들"}, "진짜"),
    ({"profile": {}, "real_name": "진짜", "name": "핸들"}, "진짜"),
    ({"real_name": "진짜", "name": "핸들"}, "진짜"),
    ({"name": "핸들"}, "핸들"),
    ({"profile": {"real_name": 5}, "real_name": None, "name": "핸들"}, "핸들"),
    ({}, None)])
def test_the_name_is_the_profile_one_then_the_real_one_then_the_handle(store, fakes, user, name):
    fakes.outside.on("GET", f"{SLACK_API}/users.info", (200, {}, {"ok": True, "user": user}))
    attributes = store.read(STORE, mid(SLACK_MAIN))["attributes"]
    assert attributes.get("author_name") == name


@pytest.mark.parametrize("answer", [(200, {}, {"ok": False, "error": "ratelimited"}, ),
                                    (200, {"Retry-After": "5"}, {"ok": False, "error": "ratelimited"}),
                                    (200, {}, {"ok": False, "error": "user_not_found"}), (200, {}, {"ok": True}),
                                    (200, {}, {"ok": True, "user": []}), (200, {}, []), (429, {"Retry-After": "5"}, {}),
                                    (500, {}, {}), (403, {}, {}), (200, {}, b"not json")])
def test_an_item_is_given_without_a_name_when_the_look_up_fails(store, fakes, answer):
    fakes.outside.on("GET", f"{SLACK_API}/users.info", answer)
    item = store.read(STORE, mid(SLACK_MAIN))
    assert item["ok"] is True and "author_name" not in item["attributes"] and item["attributes"]["url"]
    assert item["author"] == "U0LISTED"


def test_the_url_of_a_message_and_of_a_reply(store, fakes):
    message = store.read(STORE, mid(SLACK_MAIN))
    archive = f"https://acme.slack.com/archives/{SLACK_CHANNEL}"
    assert message["attributes"]["url"] == f"{archive}/p{SLACK_MAIN.replace('.', '')}"
    reply = store.read(STORE, rid(SLACK_MAIN, slack_ts(SINCE)))
    assert reply["attributes"]["url"] == (f"{archive}/p{slack_ts(SINCE).replace('.', '')}"
                                          f"?thread_ts={SLACK_MAIN}&cid={SLACK_CHANNEL}")


def test_the_workspace_is_asked_for_once_and_only_when_the_urls_are_wanted(open_store, fakes):
    store = open_store(CASE, fakes)
    store.read(STORE, mid(SLACK_MAIN))
    store.read(STORE, rid(SLACK_MAIN, slack_ts(SINCE)))
    assert len(asked(fakes, "auth.test")) == 1
    fakes.outside.requests.clear()
    quiet = open_store(CASE, fakes, item_urls=False)
    assert quiet.read(STORE, mid(SLACK_MAIN))["ok"] is True and quiet.list(STORE, f"since:{SINCE}", None)["ok"] is True
    assert asked(fakes, "auth.test") == []


def test_the_workspace_is_not_asked_for_in_a_listing(store, fakes):
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is True
    assert asked(fakes, "auth.test") == []


@pytest.mark.parametrize("address", [
    "http://acme.slack.com/", "https://acme.slack.com.evil.example/", "https://evil.example/", "https://slack.com/",
    "https://evilslack.com/", "https://user@acme.slack.com/", "https://acme.slack.com:444/x", "", None, 5,
    "https://acme.slack.com\\@evil.example/", "https://a cme.slack.com/", "//acme.slack.com/", "acme.slack.com"])
def test_an_address_that_is_not_slacks_is_left_out(store, fakes, address):
    fakes.outside.on("GET", f"{SLACK_API}/auth.test", (200, {}, {"ok": True, "url": address}))
    item = store.read(STORE, mid(SLACK_MAIN))
    assert item["ok"] is True and "url" not in item["attributes"]


@pytest.mark.parametrize("answer", [(200, {}, {"ok": False, "error": "invalid_auth"}),
                                    (200, {}, {"ok": False, "error": "ratelimited"}), (500, {}, {}), (200, {}, {}),
                                    (200, {}, [])])
def test_an_item_is_given_without_an_address_when_the_workspace_cannot_be_asked_for(store, fakes, answer):
    fakes.outside.on("GET", f"{SLACK_API}/auth.test", answer)
    item = store.read(STORE, mid(SLACK_MAIN))
    assert item["ok"] is True and "url" not in item["attributes"] and item["attributes"]["author_name"]
    fakes.outside.on("GET", f"{SLACK_API}/auth.test", (200, {}, {"ok": True, "url": "https://acme.slack.com/"}))
    assert store.read(STORE, mid(SLACK_MAIN))["attributes"]["url"]   # a failure is not kept


def test_the_address_of_the_workspace_is_taken_as_its_host_only(store, fakes):
    fakes.outside.on("GET", f"{SLACK_API}/auth.test",
                     (200, {}, {"ok": True, "url": "https://Acme.Slack.com/some/path?x=1#y"}))
    assert store.read(STORE, mid(SLACK_MAIN))["attributes"]["url"].startswith(
        f"https://acme.slack.com/archives/{SLACK_CHANNEL}/p")


# --- what is asked for ------------------------------------------------------------------------------------------------

def test_the_token_goes_in_the_authorization_header(store, fakes):
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is True
    assert store.read(STORE, mid(SLACK_MAIN))["ok"] is True
    assert fakes.outside.requests
    for seen in fakes.outside.requests:
        assert seen.headers["authorization"] == "Bearer fake-slack-token-0001"
        assert "fake-slack-token-0001" not in seen.path + str(seen.query)


def test_the_requests_ask_for_200_messages_and_the_boundary_too(store, fakes):
    assert store.list(STORE, f"since:{SINCE}", None)["ok"] is True
    for seen in asked(fakes, "conversations.history") + asked(fakes, "conversations.replies"):
        assert seen.query["limit"] == "200" and seen.query["inclusive"] == "true"


def test_req176_the_address_cannot_be_set_in_the_policy(open_run, fakes):
    for key in ("base_url", "api_base"):
        with pytest.raises(ValueError, match=key):
            open_run(CASE, fakes, **{key: "https://evil.example/api"})


@pytest.mark.parametrize("changes, key", [
    ({"channels": []}, "channels"), ({"channels": ["C0123ABCD", "C0123ABCD"]}, "channels"),
    ({"channels": ["c0123abcd"]}, "channels"), ({"channels": ["D0123ABCD"]}, "channels"),
    ({"channels": ["C0123ABCD "]}, "channels"), ({"channels": ["C0123_ABCD"]}, "channels"),
    ({"channels": ["C0123!"]}, "channels"), ({"channels": ["#general"]}, "channels"),
    ({"thread_lookback_days": -1}, "thread_lookback_days"), ({"thread_lookback_days": 1.5}, "thread_lookback_days"),
    ({"thread_lookback_days": True}, "thread_lookback_days")])
def test_a_wrong_option_is_refused_by_its_name_and_the_value_is_not_repeated(open_run, fakes, changes, key):
    with pytest.raises(ValueError, match=key) as refused:
        open_run(CASE, fakes, **changes)
    value = next(iter(changes.values()))
    if isinstance(value, list):
        value = value[0] if value else None
    assert value is None or isinstance(value, (bool, int, float)) or str(value) not in str(refused.value)


def test_the_look_back_is_at_most_ten_years(open_run, fakes):
    open_run(CASE, fakes, thread_lookback_days=3650)
    with pytest.raises(ValueError, match="thread_lookback_days"):
        open_run(CASE, fakes, thread_lookback_days=3651)


def test_a_since_at_the_beginning_of_the_calendar_is_no_error(open_store, fakes):
    store = open_store(CASE, fakes, thread_lookback_days=3650)
    serve(fakes, [])
    assert store.list(STORE, "since:0001-01-02T00:00:00Z", None)["ok"] is True
    assert asked(fakes, "conversations.history")[0].query["oldest"] == "0.000000"


def test_a_look_back_stops_at_1970(open_store, fakes):
    store = open_store(CASE, fakes, thread_lookback_days=3650)
    serve(fakes, [])
    assert store.list(STORE, "since:1971-01-01T00:00:00Z", None)["ok"] is True
    assert asked(fakes, "conversations.history")[0].query["oldest"] == "0.000000"


def test_a_look_back_that_is_no_number_is_refused_by_its_name(open_run, fakes):
    with pytest.raises(ValueError, match="thread_lookback_days"):
        open_run(CASE, fakes, thread_lookback_days="7")


@pytest.mark.parametrize("changes", [{"channels": ["C0123ABCD", "G0123ABCD"]}, {"channels": ["G0123ABCD9"]},
                                     {"thread_lookback_days": 0}, {"thread_lookback_days": 90}])
def test_a_right_option_is_accepted(open_run, fakes, changes):
    open_run(CASE, fakes, **changes)


def test_the_tool_description_names_what_cannot_be_found(store):
    [shown] = [found for found in store.stores()["stores"] if found["name"] == STORE]
    help_text = shown["query_help"]
    assert "channels/C0123ABCD/messages/1766800000.000100" in help_text and "replies/" in help_text
    assert "thread_lookback_days" in help_text and "in:" in help_text
    assert "지워진" in help_text and "무료" in help_text and "전달한 글" in help_text
