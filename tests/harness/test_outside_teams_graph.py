"""What is only true of Teams read through Microsoft Graph. What every kind promises is tested over CASES in the other
test_outside files."""
from __future__ import annotations

import json
import random
import time

import pytest

from harness.context_store.adapters._http import Limits
from harness.context_store.adapters._text import html_to_text
from harness.policy import load_policy
from tests.harness.conftest import write_policy
from tests.harness.outside_support import (CASES, SINCE, STORE, TEAMS_ACCESS, TEAMS_CHANNEL, TEAMS_CHAT, TEAMS_CLIENT,
                                           TEAMS_GUEST, TEAMS_LISTED, TEAMS_MAIN, TEAMS_PLACES, TEAMS_SECRET,
                                           TEAMS_TEAM, TEAMS_TENANT, TEAMS_TOKEN_PATH, FakeClock, no_such_item,
                                           teams_message, teams_mid, teams_serve, teams_thread)

CASE = CASES["teams-graph"]
FAR = "2026-12-26T10:00:00Z"
CHANNEL_PATH = f"{TEAMS_PLACES['channels']}/{TEAMS_CHANNEL.replace(':', '%3A').replace('@', '%40')}/messages"
CHAT_PATH = f"{TEAMS_PLACES['chats']}/{TEAMS_CHAT.replace(':', '%3A').replace('@', '%40')}/messages"
PLACES = {"team_id": TEAMS_TEAM, "channels": [TEAMS_CHANNEL], "chats": [TEAMS_CHAT]}
OWN_KEYS = {"graph-v1.0": {"tenant_id": TEAMS_TENANT, "client_id": TEAMS_CLIENT, "token_env": "FAKE_TEAMS_SECRET"}}


@pytest.fixture
def store(open_store, fakes):
    return open_store(CASE, fakes)


@pytest.fixture
def load(make_ctx, project_root):
    """load(version, **places and other keys) -> the policy with one store of Teams."""
    def factory(version: str, **keys):
        entry = {"name": "ext", "kind": "teams", "access": "read_only", "version": version, **OWN_KEYS[version], **keys}
        write_policy(project_root, context={"stores": [entry]})
        return load_policy(project_root / "policy/policy.yaml", make_ctx())
    return factory


def mid(moment: str) -> str:
    return f"channels/{TEAMS_CHANNEL}/messages/{teams_mid(moment)}"


def rid(thread: str, moment: str) -> str:
    return f"{mid(thread)}/replies/{teams_mid(moment)}"


def cid(moment: str) -> str:
    return f"chats/{TEAMS_CHAT}/messages/{teams_mid(moment)}"


def found(answer: dict) -> set[str]:
    assert answer["ok"] is True, answer
    return {item["id"] for item in answer["items"]}


def since(store, moment: str = SINCE) -> set[str]:
    return found(store.list(STORE, f"since:{moment}", None))


def missing(store, item_id: str) -> None:
    assert store.read(STORE, item_id) == store.list(STORE, f"in:{item_id}", None) == no_such_item(item_id)


def serve(fakes, *threads: dict, chat: list[dict] = ()) -> None:
    teams_serve(fakes, channels={TEAMS_CHANNEL: list(threads)}, chats={TEAMS_CHAT: list(chat)})


def one(store, fakes, **more) -> dict:
    """The item that is read when a message of the channel has these fields."""
    serve(fakes, teams_message(FAR, **more))
    item = store.read(STORE, mid(FAR))
    assert item["ok"] is True, item
    return item


def html(content: str) -> dict:
    return {"contentType": "html", "content": content}


def paths(fakes) -> list[str]:
    return [seen.path for seen in fakes.outside.requests]


# --- the items --------------------------------------------------------------------------------------------------------

def test_req167_channel_messages_replies_and_group_chats(store):
    main = "2026-12-24T09:00:00Z"
    assert since(store) == {mid("2026-12-26T11:00:00Z"), mid("2026-12-26T13:00:00Z"), mid("2026-12-26T15:00:00Z"),
                            rid(main, SINCE), rid(main, "2026-12-26T12:00:00Z"), cid("2026-12-26T14:00:00Z")}
    reply = store.read(STORE, rid(main, SINCE))
    assert reply["links"] == [{"rel": "parent", "id": mid(main)}]
    assert (reply["kind"], reply["author"], reply["written_at"]) == ("message", TEAMS_GUEST, SINCE)
    assert reply["format"] == {"name": "teams.graph", "version": "graph-v1.0", "read_as": None}
    assert reply["attributes"]["author_name"] == f"이름 {TEAMS_GUEST}"
    assert store.read(STORE, mid(main))["links"] == []
    chat = store.read(STORE, cid("2026-12-26T14:00:00Z"))
    assert (chat["links"], chat["author"]) == ([], TEAMS_LISTED)


def test_req167_a_thread_comes_with_all_its_replies_and_a_chat_message_alone(store):
    main = "2026-12-24T09:00:00Z"
    replies = {rid(main, moment) for moment in ("2026-12-25T09:00:00Z", SINCE, "2026-12-26T12:00:00Z")}
    assert found(store.list(STORE, f"in:{mid(main)}", None)) == {mid(main), *replies}
    assert found(store.list(STORE, f"in:{rid(main, SINCE)}", None)) == {rid(main, SINCE)}
    assert found(store.list(STORE, f"in:{cid('2026-12-20T14:00:00Z')}", None)) == {cid("2026-12-20T14:00:00Z")}


def test_the_fields_of_a_message(store, fakes):
    item = one(store, fakes, subject="제목", body=html("<p>글</p>"), lastEditedDateTime="2026-12-26T11:00:00Z",
               lastModifiedDateTime="2026-12-26T12:00:00.123Z",
               attachments=[{"contentType": "reference", "name": "설계.docx", "content": None,
                             "contentUrl": "https://example.com/x"}])
    assert (item["title"], item["text"], item["written_at"]) == ("제목", "글", FAR)
    assert item["attributes"]["edited_at"] == "2026-12-26T11:00:00Z"
    assert item["attributes"]["attachments"] == ["설계.docx"]
    assert item["source"]["revision"] == "2026-12-26T12:00:00.123000Z"
    assert one(store, fakes, subject="")["title"] is None


def test_a_body_that_is_plain_text_is_taken_as_it_is(store, fakes):
    text = "a < b <b>x</b> &amp;\n\n\n  c"
    assert one(store, fakes, body={"contentType": "text", "content": text})["text"] == text
    assert one(store, fakes, body={"contentType": "html", "content": None})["text"] == ""


@pytest.mark.parametrize("url, kept", [
    ("https://teams.microsoft.com/l/message/1", True), ("https://teams.cloud.microsoft/l/message/1", True),
    ("https://gov.teams.microsoft.com/l/1", True), ("http://teams.microsoft.com/l/1", False),
    ("https://teams.microsoft.com.evil.example/l/1", False), ("https://evilteams.microsoft.com/l/1", False),
    ("https://x.teams.cloud.microsoft/l/1", False), ("https://me@teams.microsoft.com/l/1", False),
    ("https://teams.microsoft.com:444/l/1", False), ("https://evil.example\\@teams.microsoft.com/", False),
    ("https://[teams.microsoft.com/", False), ("https://teams.microsoft.com/a b", False), (None, False), (5, False)])
def test_only_an_address_of_teams_is_given(store, fakes, url, kept):
    assert one(store, fakes, webUrl=url)["attributes"].get("url") == (url if kept else None)


# --- who wrote it -----------------------------------------------------------------------------------------------------

def person(user: object) -> dict:
    return {"application": None, "device": None, "user": user}


BOT = {"application": {"id": "bot-1", "displayName": "봇"}, "device": None, "user": None}
ON_BEHALF = {**BOT, "user": {"id": TEAMS_LISTED, "displayName": "이름"}}


@pytest.mark.parametrize("fields, author, without_list, with_list", [
    ({}, TEAMS_LISTED, None, True),
    ({"from": person({"id": TEAMS_LISTED.upper(), "displayName": None})}, TEAMS_LISTED.upper(), None, True),
    ({"from": person({"id": TEAMS_GUEST})}, TEAMS_GUEST, None, False),
    ({"messageType": "systemEventMessage"}, TEAMS_LISTED, False, False),
    ({"messageType": "unknownFutureValue", "from": None}, None, False, False),
    ({"messageType": None}, TEAMS_LISTED, False, False),
    ({"messageType": "systemEventMessage", "from": BOT}, "bot-1", False, False),
    ({"from": BOT}, "bot-1", None, False), ({"from": ON_BEHALF}, "bot-1", None, False),
    ({"from": {**ON_BEHALF, "application": {}}}, None, None, False),
    ({"from": None}, None, None, False), ({"from": person(None)}, None, None, False),
    ({"from": person({"id": None})}, None, None, False), ({"from": person({"id": ""})}, None, None, False)])
def test_req173_messages_of_people_bots_and_the_service(open_store, fakes, fields, author, without_list, with_list):
    for changes, listed in (({}, without_list), ({"answer_authors": [TEAMS_LISTED, "bot-1"]}, with_list)):
        store = open_store(CASE, fakes, **changes)
        serve(fakes, teams_message(FAR, TEAMS_LISTED, **fields))
        [item] = store.list(STORE, f"since:{SINCE}", None)["items"]
        assert (item["author"], item["author_listed"]) == (author, listed)
        assert store.read(STORE, item["id"])["author_listed"] is listed


def test_req173_a_message_without_the_field_from_is_the_services(store, fakes):
    row = teams_message(FAR)
    del row["from"]
    serve(fakes, row)
    [item] = store.list(STORE, f"since:{SINCE}", None)["items"]
    assert (item["author"], item["author_listed"]) == (None, False)


def test_messages_the_service_wrote_and_deleted_ones(store, fakes):
    gone = {"deletedDateTime": "2026-12-26T12:00:00Z", "from": None, "body": html("")}
    serve(fakes, teams_thread(teams_message("2026-12-26T09:30:00Z", **gone), teams_message(FAR),
                              teams_message("2026-12-26T10:30:00Z", **gone)),
          teams_message("2026-12-26T11:00:00Z", messageType="systemEventMessage", body=html("<systemEventMessage/>")),
          chat=[teams_message("2026-12-26T11:00:00Z", **gone), teams_message("2026-12-26T11:30:00Z")])
    first = "2026-12-26T09:30:00Z"
    assert since(store) == {rid(first, FAR), mid("2026-12-26T11:00:00Z"), cid("2026-12-26T11:30:00Z")}
    for item_id in (mid(first), rid(first, "2026-12-26T10:30:00Z"), cid("2026-12-26T11:00:00Z")):
        missing(store, item_id)


# --- what others wrote, and cards -------------------------------------------------------------------------------------

FORWARDED, QUOTED, CARD = (f"[{what}: 내용은 싣지 않음]" for what in ("전달한 글", "인용한 글", "카드"))
ORIGINAL = "SECRET-ORIGINAL"


def forwarded(place: object, number: object = "1727881360458", **more) -> dict:
    content = {"originalMessageId": number, "originalMessageContent": f"<p>{ORIGINAL}</p>",
               "originalConversationId": place, "originalMessageSender": person({"id": TEAMS_LISTED})}
    return {"id": "1", "contentType": "forwardedMessageReference", "content": json.dumps(content), "name": None, **more}


def quoted(number: object = "1727881360458", **more) -> dict:
    content = {"messageId": number, "messagePreview": ORIGINAL, "messageSender": person({"id": TEAMS_LISTED})}
    return {"id": "1", "contentType": "messageReference", "content": json.dumps(content), "name": None, **more}


def test_a_forwarded_message_is_marked_and_linked_only_inside_the_policy(store, fakes):
    item = one(store, fakes, body=html('<p>이것 봐</p><attachment id="1"></attachment>'), attachments=[
        forwarded(TEAMS_CHAT), forwarded(TEAMS_CHANNEL), forwarded(TEAMS_CHAT), forwarded("19:other@thread.v2"),
        forwarded(TEAMS_CHAT, "../x"), forwarded(TEAMS_CHAT, 5), forwarded([TEAMS_CHAT]),
        forwarded(TEAMS_CHAT, content="{"), forwarded(TEAMS_CHAT, content="[" * 100_000),
        forwarded(TEAMS_CHAT, content=None), forwarded(TEAMS_CHAT, content="[]")])
    assert item["text"] == "\n".join(["이것 봐", *[FORWARDED] * 11])
    assert item["links"] == [{"rel": "refers_to", "id": f"chats/{TEAMS_CHAT}/messages/1727881360458"},
                             {"rel": "refers_to", "id": f"channels/{TEAMS_CHANNEL}/messages/1727881360458"}]
    assert ORIGINAL not in str(item) and "19:other" not in str(item)


def test_a_quoted_message_is_marked_and_linked_in_its_own_chat(store, fakes):
    row = teams_message(FAR, body=html('<attachment id="1"></attachment>\n<p>네</p>'), attachments=[quoted()])
    serve(fakes, row, chat=[row])
    in_chat, in_channel = store.read(STORE, cid(FAR)), store.read(STORE, mid(FAR))
    assert in_chat["text"] == in_channel["text"] == f"네\n{QUOTED}"
    assert in_chat["links"] == [{"rel": "refers_to", "id": f"chats/{TEAMS_CHAT}/messages/1727881360458"}]
    assert in_channel["links"] == []   # Graph does not say of which thread it is
    assert ORIGINAL not in str((in_chat, in_channel))


@pytest.mark.parametrize("sender", [person({"id": TEAMS_GUEST}), BOT])
def test_a_card_is_marked_and_never_given(store, fakes, sender):
    cards = [{"contentType": "application/vnd.microsoft.card.adaptive", "content": json.dumps({"text": ORIGINAL})},
             {"contentType": "application/vnd.microsoft.card.codesnippet", "content": None, "name": ORIGINAL},
             {"contentType": "something/new", "content": ORIGINAL}]
    item = one(store, fakes, attachments=cards, body=html("<p>글</p>"), **{"from": sender})
    assert item["text"] == f"글\n{CARD}\n{CARD}\n{CARD}" and ORIGINAL not in str(item)


# --- since: -----------------------------------------------------------------------------------------------------------

def test_req167_a_new_reply_in_an_old_thread_is_found(store, fakes):
    old = "2026-12-14T09:00:00Z"
    quiet = [teams_message(f"2026-12-26T1{hour}:00:00Z") for hour in range(1, 6)]
    serve(fakes, *quiet, teams_thread(teams_message(old), teams_message(FAR)))   # its first message did not change
    assert rid(old, FAR) in since(store) and mid(old) not in since(store)


def channel_pages(fakes, *pages: list[dict]) -> list[str]:
    """The channel answers these pages in turn; what is asked for is collected."""
    asked = []

    def reply(seen):
        number = int(seen.query.get("page", 0))
        asked.append(seen.query)
        link = f"{fakes.outside.url}{seen.path}?page={number + 1}" if len(pages) > number + 1 else None
        return 200, {}, {"value": pages[number], "@odata.nextLink": link}
    fakes.outside.on("GET", CHANNEL_PATH, reply)
    return asked


def bare(moment: str, *replies: dict, **more) -> dict:
    return teams_thread(teams_message(moment, **more), *replies)


OLD, OLDER = bare("2026-12-01T09:00:00Z"), bare("2026-11-20T09:00:00Z")


@pytest.mark.parametrize("page", [
    [OLD, bare("2026-12-01T08:00:00Z", teams_message(SINCE))],
    [OLD, bare("2026-12-01T08:00:00Z", lastModifiedDateTime=FAR)],
    [OLD, bare("2026-12-01T08:00:00Z", lastEditedDateTime=FAR)],
    [OLD, bare("2026-12-01T08:00:00Z", deletedDateTime=FAR)],
    [OLD, bare("2026-12-01T08:00:00Z", teams_message("2026-12-02T09:00:00Z", deletedDateTime=FAR))],
    [bare("2026-12-13T09:00:00Z"), OLD],            # quiet, and inside the look back
    [OLDER, OLD],                                   # not newest first: this is no sign that the rest is older
    []],
    ids=["reply", "modified", "edited", "deleted", "deleted reply", "look back", "oldest first", "empty"])
def test_a_channel_is_read_on_after_a_page_that_does_not_show_the_rest_is_older(store, fakes, page):
    serve(fakes)
    asked = channel_pages(fakes, page, [bare(FAR)], [OLD], [bare("2026-12-26T11:00:00Z")])
    # The third page, which is older, ends it; then the first again. An empty one tells nothing: that takes two looks.
    assert mid(FAR) in since(store) and len(asked) == (4 if page else 8)


@pytest.mark.parametrize("days, reads", [(0, 1), (14, 3)])   # with the first page again
def test_the_look_back_is_a_policy_option(open_store, fakes, days, reads):
    store = open_store(CASE, fakes, thread_lookback_days=days)
    serve(fakes)
    asked = channel_pages(fakes, [bare("2026-12-20T09:00:00Z")], [OLD], [OLDER])
    assert since(store) == set() and len(asked) == reads


def moving_channel(fakes, *looks: list[dict]) -> list[str]:
    """The first page as it is at each look (the last one stays), and a second page that is always older."""
    asked = []

    def reply(seen):
        if "page" in seen.query:
            return 200, {}, {"value": [OLD]}
        asked.append(seen.path)
        rows = looks[min(len(asked), len(looks)) - 1]
        return 200, {}, {"value": rows, "@odata.nextLink": f"{fakes.outside.url}{seen.path}?page=1"}
    fakes.outside.on("GET", CHANNEL_PATH, reply)
    return asked


def moved(moment: str, *replies: str) -> dict:
    return bare(moment, *map(teams_message, replies))


FIRST = "2026-12-26T09:30:00Z"
EARLY, LATE = "2026-12-20T09:00:00Z", [f"2026-12-26T1{hour}:00:00Z" for hour in range(1, 7)]


def test_a_thread_that_moves_to_the_front_while_the_channel_is_read_is_found(store, fakes):
    serve(fakes)
    asked = moving_channel(fakes, [bare(FIRST)], [moved(EARLY, FAR, LATE[0]), bare(FIRST)])
    assert since(store) == {mid(FIRST), rid(EARLY, FAR), rid(EARLY, LATE[0])}
    assert len(asked) == 3   # the third look shows nothing newer than the second


def test_an_empty_first_page_does_not_make_the_second_look_read_everything(store, fakes):
    serve(fakes)
    asked = channel_pages(fakes, [], [OLD], *[[OLDER]] * 5)
    assert since(store) == set() and len(asked) == 4


def test_every_page_of_moved_threads_is_read(store, fakes):
    serve(fakes)
    pages = [[bare(FIRST)], [OLD], [moved(EARLY, LATE[0])], [moved("2026-12-21T09:00:00Z", FAR), bare(FIRST)]]

    def reply(seen):
        page = int(seen.query.get("page", 0 if len(fakes.outside.requests) == 1 else 2))   # later the front is page 2
        link = f"{fakes.outside.url}{seen.path}?page={page + 1}" if page in (0, 2) else None
        return 200, {}, {"value": pages[page], "@odata.nextLink": link}
    fakes.outside.on("GET", CHANNEL_PATH, reply)
    assert since(store) == {mid(FIRST), rid(EARLY, LATE[0]), rid("2026-12-21T09:00:00Z", FAR)}


def test_a_channel_that_never_rests_is_looked_at_three_times_more(store, fakes):
    serve(fakes)
    asked = moving_channel(fakes, [bare(FIRST)], *([moved(EARLY, *LATE[:count])] for count in range(1, 7)))
    assert since(store) == {mid(FIRST), *(rid(EARLY, moment) for moment in LATE[:3])}
    assert len(asked) == 4


def long_channel(fakes, rows: list[dict], heavy: int) -> list[str]:
    """A channel that keeps to $top, also in its next addresses. The row `heavy` makes a page of several too long."""
    asked = []

    def reply(seen):
        top, start = seen.query["$top"], int(seen.query.get("$skiptoken", 0))
        asked.append(top)
        end = start + int(top)
        page = [dict(row) for row in rows[start:end]]
        if start <= heavy < end and len(page) > 1:
            page[0]["summary"] = "x" * 100_000
        link = f"{fakes.outside.url}{seen.path}?$top={top}&$skiptoken={end}" if end < len(rows) else None
        return 200, {}, {"value": page, "@odata.nextLink": link}
    fakes.outside.on("GET", CHANNEL_PATH, reply)
    return asked


@pytest.mark.parametrize("count, heavy, tops", [
    (4, 0, ["20", "5", *["1"] * 5]), (24, 21, ["20", "20", *["5"] * 5, *["1"] * 25]),
    (24, 23, ["20", "20", *["5"] * 5, *["1"] * 25])])
def test_a_page_that_is_too_long_is_asked_for_in_smaller_ones(open_store, fakes, count, heavy, tops):
    store = open_store(CASE, fakes, limits=Limits(response_bytes=90_000))
    moments = [f"2026-12-26T10:{minute:02}:00Z" for minute in range(59, 59 - count, -1)]
    serve(fakes)
    asked = long_channel(fakes, [bare(moment) for moment in moments], heavy)
    assert since(store) == {mid(moment) for moment in moments} and asked == tops


def test_a_thread_that_is_too_long_alone_is_an_error(open_store, fakes):
    store = open_store(CASE, fakes, limits=Limits(response_bytes=90_000))
    serve(fakes)
    asked = long_channel(fakes, [bare(FAR, summary="x" * 100_000)], 0)
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "90000바이트" in answer["error"] and asked == ["20", "5", "1"]


def test_req177_the_total_limit_holds_for_the_smaller_pages_too(open_store, fakes):
    store = open_store(CASE, fakes, limits=Limits(response_bytes=90_000, total_bytes=120_000))
    serve(fakes)
    asked = long_channel(fakes, [bare(FAR, summary="x" * 100_000)], 0)
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "120000바이트" in answer["error"] and asked == ["20", "5"]


def test_a_since_from_the_beginning_of_the_calendar_is_no_error(open_store, fakes):
    store = open_store(CASE, fakes, thread_lookback_days=3650)
    assert mid("2026-12-01T09:00:00Z") in since(store, "0001-01-02T00:00:00Z")


def test_replies_past_the_expanded_ones_decide_about_the_page_too(store, fakes):
    serve(fakes)
    thread = bare("2026-12-01T09:00:00Z", teams_message("2026-12-02T09:00:00Z"))
    path = f"{CHANNEL_PATH}/{thread['id']}/replies"
    thread["replies@odata.nextLink"] = f"{fakes.outside.url}{path}?$skiptoken=1"
    fakes.outside.on("GET", path, (200, {}, {"value": [{**teams_message(FAR), "replyToId": thread["id"]}]}))
    channel_pages(fakes, [thread], [bare("2026-12-26T11:00:00Z")])
    assert since(store) == {rid("2026-12-01T09:00:00Z", FAR), mid("2026-12-26T11:00:00Z")}


def test_replies_that_were_not_expanded_are_asked_for(store, fakes):
    old = "2026-12-20T09:00:00Z"
    serve(fakes, bare(old, teams_message(FAR)))
    channel_pages(fakes, [teams_message(old)])
    assert since(store) == {rid(old, FAR)}


def test_a_chat_is_read_newest_first_until_a_page_is_older(store, fakes):
    serve(fakes, chat=[teams_message(f"2026-12-{day:02}T09:00:00Z") for day in range(10, 28)])
    assert since(store) == {cid("2026-12-26T09:00:00Z"), cid("2026-12-27T09:00:00Z")}
    asked = [seen for seen in fakes.outside.requests if "/chats/" in seen.path]
    assert len(asked) == 2 and asked[0].query == {"$top": "50", "$orderby": "createdDateTime desc"}


@pytest.mark.parametrize("page", [[], [teams_message("2026-12-01T09:00:00Z", lastModifiedDateTime=FAR)]],
                         ids=["empty", "sorted by the last change after all"])
def test_a_chat_is_read_on_after_a_page_that_does_not_show_the_rest_is_older(store, fakes, page):
    serve(fakes)
    pages = iter([{"value": page, "@odata.nextLink": f"{fakes.outside.url}{CHAT_PATH}?page=1"},
                  {"value": [teams_message(FAR)]}])
    fakes.outside.on("GET", CHAT_PATH, lambda seen: (200, {}, next(pages)))
    assert since(store) == {cid(FAR)}


def test_a_message_that_does_not_say_when_it_changed_is_read(store, fakes):
    assert one(store, fakes, lastModifiedDateTime=None)["source"]["revision"] == FAR
    row = bare("2026-12-01T09:00:00Z", lastModifiedDateTime=None)
    channel_pages(fakes, [bare(FAR, lastModifiedDateTime=None)], [row])
    assert mid(FAR) in since(store)


def test_the_channel_is_asked_for_with_its_replies(store, fakes):
    since(store)
    assert fakes.outside.requests[0].path == CHANNEL_PATH
    assert fakes.outside.requests[0].query == {"$top": "20", "$expand": "replies"}


def test_every_place_of_the_policy_is_read_and_no_other(open_store, fakes):
    other = "19:second@thread.skype"
    store = open_store(CASE, fakes, channels=[other], without=("chats",))
    teams_serve(fakes, channels={other: [teams_message(FAR)], TEAMS_CHANNEL: [teams_message(FAR)]})
    assert since(store) == {f"channels/{other}/messages/{teams_mid(FAR)}"} and len(fakes.outside.requests) == 1
    store = open_store(CASE, fakes, without=("channels", "team_id"))
    assert since(store) == {cid("2026-12-26T14:00:00Z")}


# --- pages and shapes -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", [CHANNEL_PATH, CHAT_PATH, f"{CHANNEL_PATH}/{TEAMS_MAIN}/replies"])
def test_the_same_next_address_twice_is_an_error(store, fakes, path):
    fakes.outside.on("GET", path, (200, {}, {"value": [], "@odata.nextLink": f"{fakes.outside.url}{path}?again"}))
    query = f"in:{CASE.main_id}" if path.endswith("replies") else f"since:{SINCE}"
    answer = store.list(STORE, query, None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and paths(fakes).count(path) == 2


def test_a_next_address_with_spaces_is_followed(store, fakes):
    """The documentation shows one: ...?$top=2&$orderby=lastModifiedDateTime desc&$skiptoken=..."""
    serve(fakes)
    pages = iter([{"value": [], "@odata.nextLink": f"{fakes.outside.url}{CHAT_PATH}?$orderby=createdDateTime desc"},
                  {"value": [teams_message(FAR)]}])
    fakes.outside.on("GET", CHAT_PATH, lambda seen: (200, {}, next(pages)))
    assert since(store) == {cid(FAR)}
    assert fakes.outside.requests[-1].query == {"$orderby": "createdDateTime desc"}


@pytest.mark.parametrize("link", ["https://evil.example/v1.0/chats", "http://127.0.0.1:1/x"])
@pytest.mark.parametrize("key", ["@odata.nextLink", "replies@odata.nextLink"])
def test_req176_a_next_address_elsewhere_is_not_followed(store, fakes, key, link):
    serve(fakes)
    page = {"value": [bare(FAR)]}
    (page if key.startswith("@") else page["value"][0])[key] = link
    fakes.outside.on("GET", CHANNEL_PATH, (200, {}, page))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and link not in str(answer) and len(fakes.outside.requests) == 1


S = "SECRET-TEXT"


@pytest.mark.parametrize("body", [
    [], "x", {}, {"value": None}, {"value": {}}, {"value": [5]}, {"value": [], "@odata.nextLink": 5},
    {"value": [], "@odata.nextLink": ""}, {"value": [{}]},
    *({"value": [{**bare(FAR), **wrong}]} for wrong in (
        {"id": S}, {"id": 5}, {"id": "１２"}, {"createdDateTime": S}, {"createdDateTime": None},
        {"createdDateTime": "2026-12-26T10:00:00"}, {"lastModifiedDateTime": S}, {"lastEditedDateTime": 5},
        {"deletedDateTime": S}, {"replyToId": S}, {"subject": [S]}, {"from": S}, {"from": {"user": S}},
        {"from": {"application": S}}, {"from": {"user": {"id": [S]}}}, {"body": S}, {"body": {"content": [S]}},
        {"attachments": S}, {"attachments": [S]}, {"attachments": [{"contentType": [S]}]}, {"replies": S},
        {"replies": [S]}, {"replies": [{"id": S}]}, {"replies@odata.nextLink": [S]},
        {"replies": [teams_message(FAR)]}))])   # a reply that is not said to be one
def test_an_answer_that_cannot_be_read_is_an_error_that_does_not_quote_it(store, fakes, body):
    fakes.outside.on("GET", CHANNEL_PATH, (200, {}, body))
    answer = store.list(STORE, f"since:{SINCE}", None)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and S not in str(answer)


def test_an_item_is_what_graph_answered_and_not_what_was_asked_for(store, fakes):
    serve(fakes, bare(FAR, teams_message("2026-12-26T11:00:00Z")))
    reply = {**teams_message("2026-12-26T11:00:00Z"), "replyToId": teams_mid(FAR)}
    fakes.outside.on("GET", f"{CHANNEL_PATH}/{reply['id']}", (200, {}, reply))
    missing(store, mid("2026-12-26T11:00:00Z"))          # a reply is no message of the channel
    fakes.outside.on("GET", f"{CHANNEL_PATH}/7/replies/{reply['id']}", (200, {}, reply))
    missing(store, f"channels/{TEAMS_CHANNEL}/messages/7/replies/{reply['id']}")      # nor one of another thread
    missing(store, f"channels/{TEAMS_CHANNEL}/messages/404404")


# --- the token --------------------------------------------------------------------------------------------------------

def test_req162_the_only_post_is_for_the_token(store, fakes):
    since(store)
    assert store.read(STORE, CASE.main_id)["ok"] is True
    [post] = fakes.login.requests
    assert (post.method, post.path) == ("POST", TEAMS_TOKEN_PATH)
    assert post.body.decode() == (f"grant_type=client_credentials&client_id={TEAMS_CLIENT}&client_secret={TEAMS_SECRET}"
                                  "&scope=https%3A%2F%2Fgraph.microsoft.com%2F.default")
    assert {seen.method for seen in fakes.outside.requests} == {"GET"}
    assert {seen.headers["authorization"] for seen in fakes.outside.requests} == {f"Bearer {TEAMS_ACCESS}"}


def test_the_token_is_asked_for_once_until_it_runs_out(open_store, fakes):
    clock = FakeClock()
    store = open_store(CASE, fakes, clock=clock)
    teams_serve(fakes, channels={TEAMS_CHANNEL: [teams_message(FAR)]}, expires_in=3600)
    for passed, asked in ((0, 1), (3539, 1), (1, 2), (3539, 2)):
        clock.now += passed
        assert store.read(STORE, mid(FAR))["ok"] is True
        assert len(fakes.login.requests) == asked


def test_a_token_that_graph_refuses_is_dropped_and_the_call_fails(store, fakes):
    assert store.read(STORE, CASE.main_id)["ok"] is True
    fakes.outside.always = (401, {}, {})
    assert store.read(STORE, CASE.main_id)["ok"] is False
    assert (len(fakes.outside.requests), len(fakes.login.requests)) == (2, 1)
    fakes.outside.always = None
    assert store.read(STORE, CASE.main_id)["ok"] is True and len(fakes.login.requests) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500, 302])
def test_req274_a_wrong_client_secret_says_so_without_it(open_run, fakes, status):
    executor = open_run(CASE, fakes)
    fakes.login.always = (status, {}, {"error": "invalid_client", "error_description": f"AADSTS7000215 {TEAMS_SECRET}"})
    for call in (("context_list", {"store": STORE, "query": f"since:{SINCE}"}),
                 ("context_read", {"store": STORE, "id": CASE.main_id})):
        answer = executor.call(*call)
        assert answer["ok"] is False and "토큰을 받지 못했다" in answer["error"] and "client_id" in answer["error"]
        assert not [word for word in (TEAMS_SECRET, "AADSTS", "invalid_client", TEAMS_TENANT) if word in str(answer)]
    assert fakes.outside.requests == [] and len(fakes.login.requests) == 2


def test_req273_a_busy_or_silent_token_server(open_store, fakes, unused_port):
    store = open_store(CASE, fakes)
    fakes.login.always = (429, {"Retry-After": "30"}, {})
    assert store.read(STORE, CASE.main_id)["retry_after_s"] == 30
    fakes.login.always = None
    real, fakes.login.url = fakes.login.url, f"http://127.0.0.1:{unused_port}"
    answer = open_store(CASE, fakes).read(STORE, CASE.main_id)
    assert answer["ok"] is False and "토큰을 받지 못했다" in answer["error"] and "닿지 못했다" in answer["error"]
    fakes.login.url = real
    assert open_store(CASE, fakes).read(STORE, CASE.main_id)["ok"] is True


@pytest.mark.parametrize("changes", [{"token_type": "mac"}, {"token_type": None}, {"access_token": None},
                                     {"access_token": ""}, {"access_token": ["SECRET"]}, {"access_token": "SECRET\nx"},
                                     {"expires_in": None}, {"expires_in": "3599"}, {"expires_in": True}, None])
def test_a_token_of_another_shape_is_not_understood(store, fakes, changes):
    body = {"token_type": "Bearer", "expires_in": 3599, "access_token": TEAMS_ACCESS}
    fakes.login.always = (200, {}, [] if changes is None else {**body, **changes})
    answer = store.read(STORE, CASE.main_id)
    assert answer["ok"] is False and "알아볼 수 없다" in answer["error"] and "SECRET" not in str(answer)
    assert fakes.outside.requests == []


def test_req274_the_access_token_is_in_no_answer_record_or_repr(open_run, fakes):
    executor = open_run(CASE, fakes)
    answers = [executor.call("context_read", {"store": STORE, "id": CASE.main_id})]
    adapter = executor.context._adapters[STORE]
    fakes.outside.always = (500, {}, {"message": TEAMS_ACCESS})
    answers.append(executor.call("context_read", {"store": STORE, "id": CASE.main_id}))
    assert [answer["ok"] for answer in answers] == [True, False]
    written = [path.read_text() for path in executor.ctx.state_dir.rglob("*") if path.is_file()]
    assert written and not [text for text in (*written, str(answers), repr(adapter)) if TEAMS_ACCESS in text]


def test_a_refusal_names_the_permissions(store, fakes):
    fakes.outside.always = (403, {}, {"error": S})
    for answer in (store.list(STORE, f"since:{SINCE}", None), store.read(STORE, CASE.main_id)):
        assert answer["ok"] is False and S not in answer["error"]
        for word in ("ChannelMessage.Read.All", "Chat.Read.All", "관리자", "403"):
            assert word in answer["error"]


# --- the policy -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("version", ["graph-v1.0"])
def test_req167_which_places_may_be_named(load, version):
    load(version, chats=[TEAMS_CHAT])
    load(version, team_id=TEAMS_TEAM, channels=[TEAMS_CHANNEL, "19:x_Y.z-1@thread.skype"])
    load(version, **PLACES)
    for wrong, key in (({}, "channels"), ({"team_id": TEAMS_TEAM}, "channels"),
                       ({**PLACES, "channels": []}, "channels"),
                       ({"chats": []}, "chats"), ({"channels": [TEAMS_CHANNEL]}, "team_id"),
                       ({**PLACES, "team_id": "SECRET"}, "team_id"), ({"chats": [TEAMS_CHAT] * 2}, "chats"),
                       *(({"chats": [f"{place}"]}, "chats") for place in (
                           "SECRET", "19:SECRET_b@unq.gbl.spaces", "19:SECRET/x@thread.v2", f"{TEAMS_CHAT}\n",
                           "19:SECRET@thread.v2x", "19:@thread.v2"))):
        with pytest.raises(ValueError, match=key) as refused:
            load(version, **wrong)
        assert "SECRET" not in str(refused.value) and TEAMS_CHAT not in str(refused.value)


@pytest.mark.parametrize("key, value", [("tenant_id", "SECRET.onmicrosoft.com"), ("tenant_id", f"{TEAMS_TENANT}/x"),
                                        ("client_id", "SECRET"), ("thread_lookback_days", -1),
                                        ("thread_lookback_days", 3651), ("thread_lookback_days", True)])
def test_a_wrong_option_is_refused_by_its_name(load, key, value):
    with pytest.raises(ValueError, match=key) as refused:
        load("graph-v1.0", **PLACES, **{key: value})
    assert "SECRET" not in str(refused.value)
    load("graph-v1.0", **PLACES, thread_lookback_days=3650)


@pytest.mark.parametrize("key", ["base_url", "api_base", "login_base", "hosts"])
def test_req176_the_address_cannot_be_set_in_the_policy(load, key):
    with pytest.raises(ValueError, match=key):
        load("graph-v1.0", **PLACES, **{key: "https://evil.example"})


def test_req169_graph_is_used_when_named_and_refuses_the_keys_of_the_other(load, store):
    assert load("graph-v1.0", **PLACES).context.store("ext").version == "graph-v1.0"
    assert store.read(STORE, CASE.main_id)["format"]["name"] == "teams.graph"
    with pytest.raises(ValueError, match="debug_url"):
        load("graph-v1.0", **PLACES, debug_url="http://127.0.0.1:9222")


def test_the_tool_description_names_what_cannot_be_found(store):
    [shown] = [each for each in store.stores()["stores"] if each["name"] == STORE]
    for word in ("channels/19:", "/replies/", "chats/19:", "thread_lookback_days", "in:<", "전달한 글", "인용한 글", "마지막 몇 순간"):
        assert word in shown["query_help"]


# --- HTML -------------------------------------------------------------------------------------------------------------

def test_req167_html_becomes_text_with_addresses():
    assert html_to_text(
        '<p>안녕 <at id="0">Alice Kim</at></p><p><a href="https://example.com/d">문서</a>&nbsp;참고</p><ul><li>하나</li></ul>'
        '<script>x()</script>') == "안녕 @Alice Kim\n문서 (https://example.com/d) 참고\n- 하나"


@pytest.mark.parametrize("source, text", [
    ("", ""), ("그냥 &lt;글&gt; &amp; &#44032;", "그냥 <글> & 가"), ("a < b", "a < b"),
    ("<div><div>a\n  b</div></div>\n<div>c</div>", "a b\nc"), ("a<br>b<br/>c<br>", "a\nb\nc"),
    ("<p>a</p><p>&nbsp;</p><p>&nbsp;</p><br><br><p>b</p>", "a\n\nb"),
    ("<b>굵</b>은 <i>글</i>", "굵은 글"),
    ("<p>이건 <s>아니다</s> 맞다</p>", "이건 ~~아니다~~ 맞다"), ("<strike> a </strike>b<del>c</del>", "~~a~~ b~~c~~"),
    ("<s><p>a</p><p>b</p></s>c", "~~a~~\n~~b~~\nc"), ("<s>a<del>b</del>c</s>", "~~abc~~"), ("a<s></s>b", "ab"),
    ('<span style="text-decoration: line-through">a <span>b</span> c</span> d', "~~a b c~~ d"),
    ('<a href="https://e.com/">https://e.com/</a>', "https://e.com/"),
    ('<a href="https://e.com/"></a>', "https://e.com/"),
    ('<a href="https://e.com/"> 문서 </a>는', "문서 (https://e.com/) 는"), ("<a>x</a>", "x"),
    ('<a href="u"><img alt="표"></a>', "[그림: 표] (u)"), ('<a href="u">하나<a href="v">둘', "하나 (u)둘 (v)"),
    ('<s><a href="u">문서</a></s>', "~~문서 (u)~~"),
    ("<ol><li>a</li><li>b<ul><li>c</li></ul></li><li>d</li></ol>", "1. a\n2. b\n   - c\n3. d"),
    ('<ol start="3"><li>a<li>b</ol>e', "3. a\n4. b\ne"), ('<ol start="x"><li value="7">a<li>b</ol>', "7. a\n8. b"),
    ("<ul><li><p>a</p><p>b</p></li></ul>", "- a\n  b"), ("<li>a</li>b", "- a\nb"),
    ("<table><tr><th>a</th><th>b</th></tr><tr><td><p>1</p><p>2</p></td><td></td><td>3</td></tr></table>c",
     "a | b\n1 2 |  | 3\nc"),
    ("<table><tr><td>a<table><tr><td>b</td><td>c</td></tr></table></td><td>d</td></tr></table>", "a b | c | d"),
    ('<img src="x"><img alt=" 화면\n1 ">', "[그림][그림: 화면 1]"),
    ('<p>좋아요&nbsp;<emoji id="1" alt="👀" title="Eyes"></emoji><customemoji alt="ok"></customemoji></p>', "좋아요 👀ok"),
    ("<p>a</p><codeblock class='x'><code>if x:<br>    y  = 1\n\n\n  z</code></codeblock><p>b</p>",
     "a\nif x:\n    y  = 1\n\n  z\nb"),
    ("<pre>a\n  b</pre>c", "a\n  b\nc"),
    ("<blockquote><p>a</p><p>b</p></blockquote>c", "> a\n> b\nc"),
    ("<blockquote>a<blockquote>b</blockquote></blockquote>", "> a\n> > b"),
    ("<style>p {}</style>a<script>b</script>c<script/>d", "acd"),
    ('<attachment id="1"></attachment>\n답', "답"), ('<attachment id="1">답', "답"), ("<systemEventMessage/>", ""),
    ("</p></s></a></ul></li></table></td></blockquote>a", "a"), ("<![if !x]>a<![endif]><!-- b -->c<?d?>e", "ace"),
    ("<at id='0'>@Alice</at>, <at id='1'></at>b", "@Alice, b"),
    ('a<br style="text-decoration:line-through">b', "a\nb"),
    ('<img style="text-decoration:line-through">b', "[그림]b"),
    ('<input hidden>a<wbr style="display:none">b<img hidden alt="x"><hr hidden>c', "abc"),
    ('a<span hidden>x<span>y</span>z</span>b', "ab"), ('a<div style="DISPLAY : none">x</div>b', "ab"),
    ('a<i style="visibility:hidden">x</i>b', "ab"), ("a<span hidden>x<b>y", "a"), ("<p hidden>x<p>a", "a"),
    ('<blockquote hidden>x<ul><li>y</blockquote>a', "a"), ('<a href="u">x</a><a href="v"></a>', "x (u)v"),
    ('<ol><li>a</li><li hidden>x</li><li>b</li></ol>', "1. a\n2. b"),
    ('<span hidden><img alt="x"><emoji alt="x"></emoji><a href="u">x</a><br></span>a', "a"),
    ('<div hidden><script>x</script></div>a', "a"),
    *((f'{before}<blockquote itemscope itemtype="{scheme}://schema.skype.com/Reply" itemid="1"><strong>Alice</strong>'
       '<p>x</p><blockquote>y</blockquote>z</blockquote><p>네</p>', f"{before}\n[인용한 글: 내용은 싣지 않음]\n네".strip())
      for scheme in ("http", "https") for before in ("", "a")),
    ("&#0000000065;&#x0000000041", "AA"), ("a&#99999999;b&#xffffffffffb", "a\ufffdb\ufffd"),
])
def test_what_html_says(source, text):
    assert html_to_text(source) == text


@pytest.mark.parametrize("unit", ["<div>", "<b>x", "<blockquote>x", "<ul><li>x", "<ol><li>", "<table><tr><td>x", "<s>x",
                                  '<a href="u">x', "<a href='", "<at>", "<", "<!--", "<![", "</b>", "&", "&#", "x<br>",
                                  "<pre>\n", "<script>", " ", "<span style='text-decoration:line-through'>x", "<td>", "<img alt='",
                                  "<span hidden>x", "&#1", "&#" + "1" * 5000 + ";"])
def test_hostile_html_is_read_in_time_and_without_a_deep_stack(unit):
    read_in_time(unit * (1_000_000 // len(unit)))


def test_hostile_ends_of_a_link_are_read_in_time():
    read_in_time('<a href="u">' + "x " * 200_000 + "</a>" * 150_000)
    read_in_time("&#" + "1" * 1_000_000)
    read_in_time("&#x" + "0" * 1_000_000)


@pytest.mark.parametrize("style, text", [
    ("backface-visibility:hidden", "abc"), ("-webkit-backface-visibility: hidden", "abc"), ("x-display:none", "abc"),
    ("display:none !important", "ac"), ("color:red; DISPLAY : NONE!Important ;", "ac"), ("visibility:\nhidden", "ac"),
    ("display:none;display:block", "abc"), ("display:block;display:none", "ac"),
    ("display:none!important;display:block", "ac"), ("display:none;visibility:visible", "ac"),
    ("display:nonesuch", "abc"), ("display", "abc"), ("content:'x;display:none;y'", "abc"),
    ("background:url(x;display:none;y)", "abc"), ("/* a */display:none", "ac"),
    ("text-decoration:underline Line-Through red", "a~~b~~c"), ("text-decoration-line:line-through", "a~~b~~c"),
    ("text-decoration:line-through;text-decoration:none", "abc"), ("text-decoration:line-throughs", "abc"),
    ("font-family:line-through", "abc"), ("font-family:'x;text-decoration:line-through;'", "abc"),
    ("background:url(line-through.png)", "abc"), ("-x-text-decoration:line-through", "abc")])
def test_only_a_style_that_hides_or_strikes_a_text_does(style, text):
    assert html_to_text(f'a<span style="{style}">b</span>c') == text


@pytest.mark.parametrize("style, text", [
    ("background:url(&quot;)&quot;);display:none", "ac"), ("background:url(')');display:none", "ac"),
    ("content:&quot;a\\&quot;;display:none;b&quot;", "abc"), ("content:'a\\';display:none;b'", "abc"),
    ("content:&quot;a\\\\&quot;;display:none", "ac"),
    ("background:url(it's.png);display:none", "ac"), ("background:URL( it's.png );display:none", "ac"),
    ("display:none;display:-webkit-flex", "abc"), ("display:none;display:-webkit-inline-flex", "abc"),
    ("display:none;display:x", "ac"), ("display:none;display:", "ac"), ("display:none;display:block", "abc"),
    ("display:none;display:x !important", "ac"), ("display:none;display:block !important", "abc"),
    ("display:none !important;display:block", "ac"), ("display:none;display:inherit", "abc"),
    ("display:none;display:Inline-Block", "abc"), ("display:none;display:block flow", "abc"),
    ("visibility:hidden;visibility:x", "ac"), ("visibility:hidden;visibility:", "ac"),
    ("visibility:hidden;visibility:visible", "abc"), ("visibility:hidden;visibility:visible!important", "abc"),
    ("visibility:hidden;visibility:x!important", "ac"), ("visibility:hidden;visibility:revert-layer", "abc"),
    ("text-decoration:line-through;text-decoration:", "a~~b~~c"),
    ("text-decoration:line-through;text-decoration:x", "abc")])
def test_a_declaration_a_browser_would_ignore_does_not_count(style, text):
    assert html_to_text(f'a<span style="{style}">b</span>c') == text


@pytest.mark.parametrize("unit", ["(", "&quot;", "'", "/*", ";", ":", "!", " ", "display:none;", "/*/", "url('"])
def test_a_hostile_style_is_read_in_time(unit):
    read_in_time(f'<b style="{unit * (1_000_000 // len(unit))}">x</b>')


def read_in_time(source: str) -> None:
    started = time.monotonic()
    text = html_to_text(source)
    assert time.monotonic() - started < 5 and len(text) < 20 * max(len(source), 1)


@pytest.mark.parametrize("long", ["&#" + "1" * 5000 + ";", "&#" + "1" * 5000, "&#x" + "f" * 5000 + ";"])
def test_a_character_number_too_long_to_be_one_spoils_nothing(store, fakes, long):
    assert html_to_text(f"a{long} b") == "a\ufffd b"
    assert html_to_text(f'<img alt="{long}">b') == "[그림: \ufffd]b"
    serve(fakes, teams_message(FAR, body=html(long)), teams_message("2026-12-26T11:00:00Z"))
    assert since(store) == {mid(FAR), mid("2026-12-26T11:00:00Z")}


def test_no_text_makes_the_reader_fail():
    chance = random.Random(20261229)
    tags = ("p", "a", "s", "at", "ul", "ol", "li", "table", "tr", "td", "pre", "blockquote", "br", "img", "span",
            "script", "style", "title", "textarea", "svg", "emoji", "attachment")
    pieces = [*(f"<{tag}>" for tag in tags), *(f"</{tag}>" for tag in tags), *(f"<{tag} " for tag in tags),
              "<![CDATA[", "<![if", "<![", "]]>", "]>", "<!", "<!DOCTYPE", "<!--", "-->", "--!>", "<?", ">", "<", "/>",
              "&", "&#", "&#x", ";", "&amp", "&nbsp;", "9" * 5000, "0" * 9, "f" * 9, "=", "'", '"', " hidden ",
              " href='u' ", ' style="text-decoration:line-through" ', " start=9999999999 ",
              "\0", "\ud800", "\n", "가", "٣"]
    for _ in range(20_000):
        source = "".join(chance.choices(pieces, k=chance.randint(1, 25)))
        assert isinstance(html_to_text(source), str)


def test_req177_the_item_limit_is_kept_for_the_replies_of_a_thread(open_store, fakes):
    answer = open_store(CASE, fakes, limits=Limits(items=2)).list(STORE, f"in:{CASE.main_id}", None)
    assert answer["ok"] is False and "2개" in answer["error"]


@pytest.mark.parametrize("source, text", [
    ('<a href="https://one.test" href="https://two.test">x</a>', "x (https://one.test)"),
    ('a<span style="display:none" style="">b</span>c', "ac"),
    ('a<span style="" style="display:none">b</span>c', "abc"),
    ('<img alt alt="two">', "[그림]")])
def test_of_an_attribute_that_is_there_twice_the_first_counts(source, text):
    assert html_to_text(source) == text   # as in a browser
