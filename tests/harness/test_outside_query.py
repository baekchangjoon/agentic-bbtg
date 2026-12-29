"""What the stores of outside services share: the words of a query, the scope, who is listed, the limit of a listing
and the listing that is kept. A toy adapter stands in for the real ones, which are asked at the end."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from harness.context import MAIN_AGENT
from harness.context_store import registry
from harness.context_store.adapter import StoreConfig
from harness.context_store.adapters import _outside
from harness.context_store.adapters._http import Limits, OutsideError
from harness.context_store.adapters._outside import (UNKNOWN_EDITOR, Found, OutsideAdapter, Post, Query, iso,
                                                     parse_query, utc)
from harness.context_store.service import ContextService
from harness.policy import load_policy
from harness.records import RecordStore
from tests.harness.conftest import write_policy
from tests.harness.context_support import fake_adapter_module
from tests.harness.outside_support import (CASES, NOW, SINCE, STORE, FakeClock, each_case, each_http_case,
                                           no_such_item)

NINE = datetime(2026, 12, 26, 9, tzinfo=timezone.utc)
FIRST = "channels/C1/messages/1"
REPLY = f"{FIRST}/replies/2"


def post(id: str = FIRST, written_at: datetime = NINE, **more) -> Post:
    return Post(**{"id": id, "kind": "message", "author": "U1", "written_at": written_at, "text": "글", **more})


class Toy(OutsideAdapter):
    """Messages of the channel C1 and their replies, kept in `posts`. `calls` is what was asked of the service."""
    kind = "toy"
    versions = ("v9",)
    format_name = "toy.rest"
    item_kinds = ["message"]
    query_notes = "답글은 14일 앞까지 본다."

    def __init__(self, posts=(), options=None, **more) -> None:
        super().__init__(StoreConfig("ext", "toy", None, "read_only", options or {}, None), None,
                         **{"now": lambda: utc(NOW), **more})
        self.posts = posts
        self.calls: list[tuple] = []
        self.failure: Exception | None = None

    def _called(self, *call) -> None:
        self.calls.append(call)
        if self.failure is not None:
            raise self.failure

    def check_scope(self, item_id):
        if not re.fullmatch(r"channels/C1/messages/[0-9]+(/replies/[0-9]+)?", item_id):
            raise ValueError("범위 밖의 id다")

    def collect_since(self, budget, since, found):
        self._called("since", since)
        for each in self.posts:
            found.add(each)

    def collect_inside(self, budget, item_id, found):
        self._called("inside", item_id)
        for each in self.posts:
            if each.id == item_id or each.parent == item_id:
                found.add(each)

    def fetch(self, budget, item_id):
        self._called("fetch", item_id)
        for each in self.posts:
            if each.id == item_id:
                return each
        raise FileNotFoundError(item_id)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def service_with(make_ctx, project_root, monkeypatch, tmp_path):
    """service_with(adapter) -> ContextService whose store ext is that adapter."""

    def factory(adapter) -> ContextService:
        folder = fake_adapter_module(tmp_path, kind="fake_out", versions=("1",), outside=True)
        monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", os.pathsep.join([str(folder)]))
        write_policy(project_root, context={"stores": [{"name": "ext", "kind": "fake_out", "access": "read_only"}]})
        ctx = make_ctx()
        policy = load_policy(project_root / "policy/policy.yaml", ctx)
        service = ContextService(ctx, MAIN_AGENT, policy,
                                 RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values()),
                                 lambda kind, text: pytest.fail("reading and listing never notify"))
        service._adapters["ext"] = adapter
        return service

    return factory


def ids(summaries) -> set[str]:
    return {found.id for found in summaries}


# --- the words ------------------------------------------------------------------------------------------------------

def test_req171_the_words_of_a_query():
    expected = Query(since=NINE, inside="pulls/12")
    assert parse_query("since:2026-12-26T18:00:00+09:00 in:pulls/12") == expected
    assert parse_query("  in:pulls/12   since:2026-12-26T09:00:00Z ") == expected
    assert parse_query("since:2026-12-26T09:00:00Z") == Query(NINE, None)
    assert parse_query("in:pulls/12") == Query(None, "pulls/12")


@pytest.mark.parametrize("text", [None, "", "  ", "alice", "until:2026-12-26T09:00:00Z", "since:어제", "since:2026-12-26",
                                  "since:2026-12-26T09:00:00", "since:", "since:0001-01-01T00:00:00+14:00",
                                  "in:", "in:a in:b", "in:../x", "in:issues/7\n",
                                  "since:2026-12-26T09:00:00Z since:2026-12-27T09:00:00Z"])
def test_req171_a_query_that_cannot_be_read_is_refused_with_the_words(text):
    toy = Toy([post()])
    with pytest.raises(ValueError) as refused:
        toy.list(text)
    assert "since:2026-12-26T09:00:00Z" in str(refused.value) and "in:" in str(refused.value)
    assert toy.calls == []


def test_a_time_is_written_in_utc_with_its_microseconds():
    assert iso(utc("2026-12-27T11:11:09+09:00")) == "2026-12-27T02:11:09Z"
    assert iso(utc("2026-12-27T02:11:09.000100Z")) == "2026-12-27T02:11:09.000100Z"


def test_req171_in_with_a_comment_gives_that_one_and_a_channel_alone_is_refused():
    toy = Toy([post(), post(REPLY, parent=FIRST), post("channels/C1/messages/3")])
    assert ids(toy.list(f"in:{FIRST}")) == {FIRST, REPLY}
    assert ids(toy.list(f"in:{REPLY}")) == {REPLY}
    with pytest.raises(ValueError, match="범위 밖"):
        toy.list("in:channels/C1")
    assert len(toy.calls) == 2


def test_req171_since_includes_its_own_moment():
    before = post("channels/C1/messages/2", NINE - timedelta(microseconds=1), edited_at=NINE + timedelta(hours=1))
    assert ids(Toy([before, post()]).list("since:2026-12-26T09:00:00Z")) == {FIRST}


@pytest.mark.parametrize("words", ["", f" in:{FIRST}"])
def test_req171_a_since_that_is_still_to_come_is_refused_with_the_time_now(words):
    toy = Toy([post()], now=lambda: NINE + timedelta(microseconds=7))
    with pytest.raises(ValueError, match="2026-12-26T09:00:00Z") as refused:
        toy.list(f"since:2026-12-26T18:05:01+00:00{words}")   # the local time of Seoul, said to be UTC
    assert "UTC" in str(refused.value) and toy.calls == []
    toy.list(f"since:2026-12-26T09:05:00Z{words}")   # five minutes for clocks that differ
    assert len(toy.calls) == 1


def test_the_time_now_is_the_computers_when_none_is_given():
    assert abs(_outside.utc_now() - datetime.now(timezone.utc)) < timedelta(seconds=5)
    assert _outside.utc_now().tzinfo is timezone.utc


def test_req171_both_words_ask_for_the_item_and_drop_what_is_older():
    toy = Toy([post(written_at=NINE - timedelta(days=1)), post(REPLY, parent=FIRST), post("channels/C1/messages/3")])
    assert ids(toy.list(f"in:{FIRST} since:2026-12-26T09:00:00Z")) == {REPLY}
    assert toy.calls == [("inside", FIRST)]


# --- the scope ------------------------------------------------------------------------------------------------------

def test_the_scope_is_checked_before_anything_is_collected():
    toy = Toy([post()])
    for ask in (lambda: toy.list("in:channels/C2/messages/1"), lambda: toy.read("channels/C2/messages/1")):
        with pytest.raises(ValueError, match="범위 밖"):
            ask()
    assert toy.calls == []


# --- the limit and what is kept -------------------------------------------------------------------------------------

def test_req177_a_thousand_items_are_a_listing_and_one_more_is_a_refusal():
    found = Found(Query(NINE, None), Limits().items)
    for number in range(1000):
        found.add(post(f"channels/C1/messages/{number}"))
    found.add(post("channels/C1/messages/0"))                                    # the same one again
    found.add(post("channels/C1/messages/1000", NINE - timedelta(seconds=1)))    # older than since
    assert len(found.posts) == 1000
    with pytest.raises(ValueError) as refused:
        found.add(post("channels/C1/messages/1000"))
    assert "1000개" in str(refused.value) and "since:" in str(refused.value) and "in:" in str(refused.value)


def test_req177_the_next_page_comes_from_what_was_kept(service_with, clock):
    toy = Toy([post(f"channels/C1/messages/{number}", NINE + timedelta(seconds=number)) for number in range(150)],
              clock=clock)
    service = service_with(toy)
    query = "since:2026-12-26T09:00:00Z"
    first = service.list("ext", query, None)
    assert first["items"][0]["id"] == "channels/C1/messages/149"
    clock.now += 120
    second = service.list("ext", query, first["next_cursor"])
    assert (len(first["items"]), len(second["items"]), second["next_cursor"]) == (100, 50, None)
    assert len(toy.calls) == 1
    clock.now += 1
    assert len(service.list("ext", query, first["next_cursor"])["items"]) == 50
    assert len(toy.calls) == 2


def test_req171_a_listing_says_when_its_collecting_began(service_with, clock):
    wall = [NINE + timedelta(microseconds=7)]

    class Slow(Toy):
        def _called(self, *call):
            super()._called(*call)
            wall[0] += timedelta(seconds=40)   # what is written meanwhile may be missing from the listing

    toy = Slow([post(f"channels/C1/messages/{number}") for number in range(150)], clock=clock, now=lambda: wall[0])
    service = service_with(toy)
    query = "since:2026-12-26T09:00:00Z"
    first = service.list("ext", query, None)
    assert first["listed_at"] == "2026-12-26T09:00:00Z"
    assert service.list("ext", query, first["next_cursor"])["listed_at"] == first["listed_at"]
    assert service.list("ext", query, None)["listed_at"] == first["listed_at"] and len(toy.calls) == 1
    clock.now += 121   # it is not kept any longer
    assert service.list("ext", query, first["next_cursor"])["listed_at"] == "2026-12-26T09:00:40Z"


def test_req171_an_empty_listing_says_when_as_well(service_with):
    answer = service_with(Toy()).list("ext", f"in:{FIRST}", None)
    assert (answer["items"], answer["listed_at"]) == ([], NOW)


def test_req177_another_query_does_not_get_the_kept_listing(clock):
    toy = Toy([post()], clock=clock)
    toy.list("since:2026-12-26T09:00:00Z")
    toy.list("since:2026-12-26T18:00:00+09:00")   # the same moment
    assert len(toy.calls) == 1
    toy.list("since:2026-12-26T08:00:00Z")
    assert len(toy.calls) == 2


def test_req177_a_listing_that_failed_is_not_kept(clock):
    toy = Toy([post()], clock=clock)
    toy.failure = OutsideError("서비스가 오류로 답했다(HTTP 500).", status=500)
    with pytest.raises(OutsideError):
        toy.list("since:2026-12-26T09:00:00Z")
    assert toy.kept(FIRST) is None
    toy.failure = None
    assert ids(toy.list("since:2026-12-26T09:00:00Z")) == {FIRST}


def test_a_post_of_a_kept_listing_can_be_taken_out_until_it_is_too_old(clock):
    toy = Toy([post()], clock=clock)
    assert toy.kept(FIRST) is None
    toy.list("since:2026-12-26T09:00:00Z")
    clock.now += 60
    toy.posts = [post(text="고친 글")]
    toy.list(f"in:{FIRST}")
    assert toy.kept(FIRST).text == "고친 글"
    assert toy.kept(REPLY) is None
    clock.now += 121
    assert toy.kept(FIRST) is None


def test_req177_every_call_has_a_budget_of_its_own(clock):
    asked = []

    class Asks(Toy):
        def collect_since(self, budget, since, found):
            asked.append(budget.next_request())

        def fetch(self, budget, item_id):
            asked.append(budget.next_request())
            return post()

    toy = Asks(clock=clock, limits=Limits(requests=1))
    for _ in range(2):
        toy.list("since:2026-12-26T09:00:00Z")
        toy.read(FIRST)
        clock.now += 200
    assert asked == [20] * 4


def test_req177_a_listing_can_be_kept_while_another_call_looks_at_the_kept_ones(clock):
    """The tool server runs its calls in threads that share the adapter."""
    others = []
    other = "channels/C1/messages/3"

    class Meanwhile(float):
        """A cache_s that lets another call in at the moment it is compared with."""
        def __ge__(self, age):
            if not others:
                others.append(threading.Thread(target=toy.list, args=(f"in:{other}",)))
                others[0].start()
                others[0].join(0.3)   # with a lock the other call can only end after this one has looked
            return float(self) >= age

    toy = Toy([post(), post(other)], clock=clock, limits=Limits(cache_s=Meanwhile(120)))
    toy.list(f"in:{FIRST}")
    try:
        assert toy.kept(FIRST) is not None
    finally:
        others[0].join()
    assert toy.kept(other) is not None


def test_req177_overlapping_calls_all_get_their_listing():
    toy = Toy([post()], limits=Limits(cache_s=0))   # every call throws the listings of the others out

    def ask(number: int) -> None:
        moment = iso(NINE - timedelta(seconds=number % 7))
        for _ in range(300):
            assert ids(toy.list(f"since:{moment}")) == {FIRST}
            toy.kept(FIRST)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(ask, range(8)))
    finally:
        sys.setswitchinterval(interval)


def test_req177_a_call_does_not_wait_for_the_collecting_of_another():
    both_collect = threading.Barrier(2, timeout=5)

    class Slow(Toy):
        def collect_since(self, budget, since, found):
            both_collect.wait()
            super().collect_since(budget, since, found)

    toy = Slow([post()])
    with ThreadPoolExecutor(2) as pool:
        listings = list(pool.map(toy.list, ["since:2026-12-26T09:00:00Z", "since:2026-12-26T08:00:00Z"]))
    assert [ids(listing) for listing in listings] == [{FIRST}, {FIRST}]


# --- who is listed --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("more, listed, expected", [
    ({"author": "U1"}, ["U1"], True),
    ({"author": "U2"}, ["U1"], False),
    ({"author": None}, ["U1"], False),
    ({"author": "U1"}, None, None),
    ({"author": "U1"}, [], None),
    ({"author": "Alice Kim", "author_is_name": True}, ["Alice Kim"], None),
    ({"author": "Alice Kim", "author_is_name": True}, None, None),
    ({"author": "B1", "writer": "bot"}, ["B1"], False),
    ({"author": "B1", "writer": "bot"}, None, None),
    ({"author": "B1", "writer": "bot", "author_is_name": True}, ["B1"], False),
    ({"author": "U1", "writer": "service", "author_is_name": True}, ["U1"], False),
    ({"author": "U1", "writer": "service", "author_is_name": True}, None, False),
    ({"author": "U1", "writer": "service"}, ["U1"], False),
    ({"author": "U1", "writer": "service"}, None, False),
    ({"author": "U1", "edited_by": "U2"}, ["U1", "U2"], True),
    ({"author": "U1", "edited_by": "U2"}, ["U1"], False),
    ({"author": "U1", "edited_by": "U2"}, ["U2"], False),
    ({"author": "U1", "edited_by": "U2"}, None, None),
    ({"author": None, "edited_by": "U2"}, ["U2"], False),
    ({"author": "U1", "edited_by": UNKNOWN_EDITOR}, ["U1", "?"], False),
    ({"author": "U1", "edited_by": UNKNOWN_EDITOR}, ["U1"], False),
    ({"author": "U1", "edited_by": UNKNOWN_EDITOR}, None, None),
    ({"author": "U1", "edited_by": "U2", "writer": "bot"}, ["U1", "U2"], False),
    ({"author": "U1", "edited_by": "U2", "writer": "service"}, ["U1", "U2"], False),
    ({"author": "Alice Kim", "author_is_name": True, "edited_by": "U2"}, ["Alice Kim", "U2"], None),
])
def test_req173_who_is_listed(more, listed, expected):
    toy = Toy([post(**more)], {} if listed is None else {"answer_authors": listed})
    [summary] = toy.list(f"in:{FIRST}")
    item = toy.read(FIRST)
    for given in (summary, item):
        assert given.author == more["author"] and given.author_listed is expected
        assert given.author_is_name is more.get("author_is_name", False)


@pytest.mark.parametrize("ignore_case, expected", [(True, True), (False, False)])
def test_req173_the_case_of_a_name_counts_unless_the_service_ignores_it(ignore_case, expected):
    class Names(Toy):
        authors_ignore_case = ignore_case

    toy = Names([post(author="Alice-Kim")], {"answer_authors": ["alice-KIM"]})
    item = toy.read(FIRST)
    assert (item.author, item.author_listed) == ("Alice-Kim", expected)
    assert Names([post(author=None)], {"answer_authors": ["alice"]}).read(FIRST).author_listed is False
    edited = Names([post(author="Alice-Kim", edited_by="Bob")], {"answer_authors": ["alice-KIM", "BOB"]})
    assert edited.read(FIRST).author_listed is expected
    assert OutsideAdapter.authors_ignore_case is False


# --- the item -------------------------------------------------------------------------------------------------------

def test_req174_a_post_becomes_an_item():
    full = post(REPLY, title="제목", author_name="Alice Kim", edited_at=NINE + timedelta(hours=1), parent=FIRST,
                refers_to=("issues/7", "pulls/3"), url="https://service.test/2", state="open", labels=("a", "b"),
                attachments=("x.png",), changed_at=NINE + timedelta(hours=2))
    toy = Toy([full])
    item = toy.read(REPLY)
    assert (item.id, item.kind, item.title, item.author, item.raw) == (REPLY, "message", "제목", "U1", "글")
    assert (item.written_at, item.revision) == ("2026-12-26T09:00:00Z", "2026-12-26T11:00:00Z")
    assert (item.format_name, item.format_version) == ("toy.rest", "v9")
    assert item.links == [{"rel": "parent", "id": FIRST}, {"rel": "refers_to", "id": "issues/7"},
                          {"rel": "refers_to", "id": "pulls/3"}]
    assert item.attributes == {"edited_at": "2026-12-26T10:00:00Z", "url": "https://service.test/2",
                               "author_name": "Alice Kim", "state": "open", "labels": ["a", "b"],
                               "attachments": ["x.png"]}
    [summary] = toy.list(f"in:{REPLY}")
    assert (summary.id, summary.kind, summary.title, summary.written_at) == (REPLY, "message", "제목", item.written_at)


def test_req174_what_a_post_does_not_have_is_left_out():
    item = Toy([post()]).read(FIRST)
    assert item.attributes == {"edited_at": None} and item.links == []
    assert item.revision == "2026-12-26T09:00:00Z"


@pytest.mark.parametrize("listed", [None, ["U1", "U2"]], ids=["no list", "a list"])
@pytest.mark.parametrize("more, expected", [
    ({}, {}),
    ({"edited_at": NINE}, {}),   # by the author, or the service does not say
    ({"edited_by": "U2"}, {"edited_by": "U2"}),
    ({"edited_by": UNKNOWN_EDITOR}, {"edited_by": "unknown"}),
    ({"writer": "bot"}, {"author_kind": "bot"}),
    ({"writer": "service", "edited_by": "U2"}, {"author_kind": "service", "edited_by": "U2"}),
])
def test_req173_who_edited_it_and_that_no_person_wrote_it_are_told(service_with, more, expected, listed):
    toy = Toy([post(**more)], {} if listed is None else {"answer_authors": listed})
    attributes = service_with(toy).read("ext", FIRST)["attributes"]
    assert {key: value for key, value in attributes.items() if key != "edited_at"} == expected


def test_req174_no_address_when_item_urls_is_false():
    posts = [post(url="https://service.test/1")]
    assert "url" not in Toy(posts, {"item_urls": False}).read(FIRST).attributes
    assert Toy(posts, {"item_urls": True}).read(FIRST).attributes["url"] == "https://service.test/1"


@pytest.mark.parametrize("key", ["written_at", "edited_at", "changed_at"])
def test_a_time_without_an_offset_is_no_time_of_a_post(key):
    with pytest.raises(ValueError, match=key):
        post(**{key: datetime(2026, 12, 26, 9)})


@pytest.mark.parametrize("more", [{"id": "issues/\ud83d"}, {"id": "channels/공지"}, {"parent": "issues/\ud83d"},
                                  {"refers_to": ("issues/7", "issues/\ud83d")}])
def test_an_id_that_is_not_ascii_is_refused(more):
    with pytest.raises(ValueError, match="ASCII"):
        post(**more)


def test_half_an_emoji_does_not_break_the_answer(service_with):
    half = "a\ud83d"
    broken = post(text=half, title=half, author=half, author_name=half, state=half, url=half, labels=(half,),
                  attachments=(half,))
    service = service_with(Toy([broken]))
    whole = "a\ufffd"
    answer = service.read("ext", FIRST)
    assert (answer["text"], answer["title"], answer["author"]) == (whole, whole, whole)
    assert answer["attributes"] == {"edited_at": None, "author_name": whole, "state": whole, "url": whole,
                                    "labels": [whole], "attachments": [whole]}
    listing = service.list("ext", f"in:{FIRST}", None)
    assert (listing["items"][0]["title"], listing["items"][0]["author"]) == (whole, whole)
    json.dumps([answer, listing], ensure_ascii=False).encode("utf-8")


def test_an_item_the_service_does_not_find_is_no_item():
    toy = Toy()
    toy.failure = OutsideError("찾을 수 없다(HTTP 404).", status=404)
    with pytest.raises(FileNotFoundError):
        toy.read(FIRST)
    with pytest.raises(OutsideError):   # of a listing it may be the project that is missing
        toy.list("since:2026-12-26T09:00:00Z")
    toy.failure = OutsideError("이 토큰으로는 볼 권한이 없다(HTTP 403).", status=403)
    with pytest.raises(OutsideError):
        toy.read(FIRST)


# --- the rest of the contract ---------------------------------------------------------------------------------------

def test_the_description_names_the_words_and_the_limits():
    description = Toy().describe()
    assert description.item_kinds == ["message"] and description.write_formats == []
    for part in ("since:2026-12-26T09:00:00Z", "in:", "반드시", "처음 쓰인", "1000개", Toy.query_notes):
        assert part in description.query_help


def test_nothing_is_written():
    toy = Toy([post()])
    result = toy.write(FIRST, "글", None)
    assert result.written is False and result.error
    assert toy.baseline(FIRST) is None and toy.calls == []


def test_the_shared_class_is_not_an_adapter_itself():
    assert registry._classes_of(_outside) == []
    assert registry._classes_of(SimpleNamespace(__name__=__name__, Toy=Toy, OutsideAdapter=OutsideAdapter)) == [Toy]


# --- the kinds of stores ----------------------------------------------------------------------------------------------

def listed_ids(answer: dict) -> set[str]:
    assert answer["ok"] is True, answer
    return {item["id"] for item in answer["items"]}


def belongs(item_id: str, case) -> bool:
    return item_id == case.main_id or item_id.startswith(f"{case.main_id}/")


@each_http_case
def test_req171_since_gives_what_was_written_then_or_later(open_store, fakes, case):
    answer = open_store(case, fakes).list(STORE, f"since:{SINCE}", None)
    found = listed_ids(answer)
    assert case.at_since_id in found and not {case.old_edited_id, case.main_id} & found
    assert not all(belongs(each, case) for each in found)
    assert all(utc(item["written_at"]) >= utc(SINCE) for item in answer["items"])


@each_http_case
def test_req171_since_reads_the_next_pages(open_store, fakes, case):
    assert case.second_page_id in listed_ids(open_store(case, fakes).list(STORE, f"since:{SINCE}", None))


@each_http_case
def test_req171_in_gives_the_item_and_what_belongs_to_it(open_store, fakes, case):
    store = open_store(case, fakes)
    found = listed_ids(store.list(STORE, f"in:{case.main_id}", None))
    assert {case.main_id, case.at_since_id, case.old_edited_id} <= found   # whenever they were written
    assert all(belongs(each, case) for each in found)
    assert listed_ids(store.list(STORE, f"in:{case.at_since_id}", None)) == {case.at_since_id}


@each_http_case
def test_req171_both_words_together(open_store, fakes, case):
    store = open_store(case, fakes)
    inside = store.list(STORE, f"in:{case.main_id}", None)["items"]
    both = listed_ids(store.list(STORE, f"since:{SINCE} in:{case.main_id}", None))
    assert both == {item["id"] for item in inside if utc(item["written_at"]) >= utc(SINCE)}
    assert case.at_since_id in both and not {case.main_id, case.old_edited_id} & both


@each_http_case
def test_req171_newest_first(open_store, fakes, case):
    items = open_store(case, fakes).list(STORE, f"since:{SINCE}", None)["items"]
    moments = [utc(item["written_at"]) for item in items]
    assert len(set(moments)) > 1 and moments == sorted(moments, reverse=True)


@each_case
def test_req171_a_refused_query_sends_nothing(open_store, fakes, case):
    store = open_store(case, fakes)
    for query in (None, "", "alice", f"until:{SINCE}", "since:어제"):
        answer = store.list(STORE, query, None)
        assert answer["ok"] is False and "since:" in answer["error"] and "in:" in answer["error"]
    assert fakes.calls() == 0


@each_http_case
def test_req171_a_since_that_is_still_to_come_sends_nothing(open_store, fakes, case):
    answer = open_store(case, fakes).list(STORE, "since:2026-12-31T00:06:00Z", None)
    assert answer["ok"] is False and NOW in answer["error"] and fakes.calls() == 0


@pytest.mark.parametrize("status", [404, 410])
@each_http_case
def test_req273_what_is_not_there_is_told_in_the_same_words(open_store, fakes, case, status):
    """Of a read and of in:, whether the service says "not found" or "gone"."""
    store = open_store(case, fakes)
    gone = (status, {}, {"message": "odd-value"})
    if case.kind == "jira":   # its project must be there: without that the answer is about the token
        fakes.outside.on("GET", "/rest/api/3/issue/ORD-12", gone)
    else:
        fakes.outside.always = gone
    assert store.read(STORE, case.main_id) == no_such_item(case.main_id)
    assert store.list(STORE, f"in:{case.main_id}", None) == no_such_item(case.main_id)
    if case.kind != "jira":   # of a since: it is the place itself that is missing
        assert "항목이 없다" not in store.list(STORE, f"since:{SINCE}", None)["error"]


def test_req273_what_belongs_to_an_item_that_was_read_and_is_not_found_is_no_missing_item(open_store, fakes):
    store = open_store(CASES["github"], fakes)
    fakes.outside.on("GET", "/repos/octo/shop/issues/7/comments", (404, {}, {}))
    answer = store.list(STORE, "in:issues/7", None)
    assert answer["ok"] is False and "HTTP 404" in answer["error"] and "항목이 없다" not in answer["error"]
