"""What the decisions record keeps of items that come from outside services (Task 2 of the answers plan)."""
from __future__ import annotations

import hashlib
import json

from harness.context_store.service import _digest, record_view
from tests.harness.outside_support import NOW, STORE, each_case

URL = "https://example.invalid/o/r/issues/7"
WRITTEN = "2026-12-01T00:00:00Z"


def keep(value):
    return value


def measure(text) -> dict:
    return _digest(text)


def envelope(**changes) -> dict:
    base = {"ok": True, "store": "ext", "id": "issues/7", "kind": "issue", "title": "비밀 제목", "author": "alice",
            "written_at": WRITTEN, "author_listed": True,
            "attributes": {"edited_at": WRITTEN, "url": URL, "author_name": "Alice Kim", "state": "opened",
                           "labels": ["라벨"], "attachments": ["첨부.png"]},
            "format": {"name": None, "version": None, "read_as": None},
            "source": {"adapter": "x", "adapter_version": "1", "revision": "r1"}, "links": [], "trust": "data",
            "truncated": False, "text": "본문"}
    return {**base, **changes}


def test_req175_title_names_labels_and_state_become_measures():
    _, view = record_view("context_read", {"store": "ext", "id": "issues/7"}, envelope(), redact=keep)
    text = json.dumps(view, ensure_ascii=False)
    for hidden in ("비밀 제목", "Alice Kim", "라벨", "opened", "본문", "첨부.png"):
        assert hidden not in text
    assert view["title"] == measure("비밀 제목") and view["attributes"]["url"] == URL
    assert view["attributes"]["edited_at"] == WRITTEN
    assert view["attributes"]["labels"] == measure(["라벨"])
    assert (view["store"], view["id"], view["kind"], view["author"], view["written_at"], view["author_listed"]) == (
        "ext", "issues/7", "issue", "alice", WRITTEN, True)


def test_req175_the_id_of_an_editor_and_the_kind_of_an_author_stay():
    given = {"edited_at": WRITTEN, "edited_by": "U2", "author_kind": "service"}
    _, view = record_view("context_read", {}, envelope(attributes=given), redact=keep)
    assert view["attributes"] == given


def test_req175_a_display_name_in_author_becomes_a_measure():
    _, view = record_view("context_read", {}, envelope(author="Alice Kim", author_is_name=True), redact=keep)
    assert view["author"] == measure("Alice Kim")
    item = {"id": "issues/7", "kind": "issue", "title": "t", "author": "Alice Kim", "written_at": WRITTEN,
            "author_listed": False, "author_is_name": True}
    _, listing = record_view("context_list", {}, {"ok": True, "store": "ext", "items": [item], "next_cursor": None},
                             redact=keep)
    assert listing["items"][0]["author"] == measure("Alice Kim")
    assert "Alice Kim" not in json.dumps(listing, ensure_ascii=False)


def test_req175_empty_values_stay_empty():
    _, view = record_view("context_read", {}, envelope(title=None, attributes={"edited_at": None, "state": None}),
                          redact=keep)
    assert view["title"] is None and view["attributes"] == {"edited_at": None, "state": None}


def test_req175_the_items_of_a_listing_are_treated_the_same():
    item = {"id": "issues/7", "kind": "issue", "title": "비밀 제목", "author": "alice", "written_at": WRITTEN,
            "author_listed": True}
    _, view = record_view("context_list", {}, {"ok": True, "store": "ext", "items": [item], "next_cursor": "c"},
                          redact=keep)
    assert view["items"] == [{**item, "title": measure("비밀 제목")}]
    assert view["next_cursor"] == "c"


def test_req175_records_of_the_other_stores_do_not_change():
    plain = {"ok": True, "store": "t", "id": "a", "kind": "note", "title": "제목", "author": "bob",
             "written_at": WRITTEN, "format": {"name": None, "version": None, "read_as": None},
             "source": {"adapter": "repo_folder", "adapter_version": "1", "revision": "r"}, "links": [],
             "trust": "data", "truncated": False, "text": "x"}
    _, view = record_view("context_read", {}, plain, redact=keep)
    assert view == {**{key: value for key, value in plain.items() if key != "text"}, "revision": "r",
                    **_digest("x")}
    listing = {"ok": True, "store": "t", "items": [{"id": "a", "kind": "note", "title": "제목", "author": "bob",
                                                    "written_at": WRITTEN}], "next_cursor": None}
    _, listed = record_view("context_list", {}, listing, redact=keep)
    assert listed == listing


def test_a_record_of_a_text_with_half_an_emoji_does_not_fail():
    measured = measure("x\ud83d")
    assert measured["length"] == 2 and len(measured["sha256"]) == 64
    _, view = record_view("context_read", {}, envelope(title="x\ud83d"), redact=keep)
    assert view["title"] == measured


def test_the_hash_of_a_valid_text_is_what_it_was():
    assert measure("본문")["sha256"] == hashlib.sha256("본문".encode("utf-8")).hexdigest()


@each_case
def test_req175_nothing_of_the_text_stays_in_the_record(open_run, fakes, case):
    executor = open_run(case, fakes)
    listing = executor.call("context_list", {"store": STORE, "query": f"in:{case.main_id}"})
    assert listing["listed_at"] == NOW
    items = [executor.call("context_read", {"store": STORE, "id": found["id"]}) for found in listing["items"]]
    assert len(items) > 1 and all(item["ok"] for item in items)
    rows = [row for row in executor.records.read_all() if row["kind"] == "tool_call"]
    assert rows[0]["result"]["listed_at"] == NOW
    kept = json.dumps(rows, ensure_ascii=False)
    for item in items:
        attributes = item["attributes"]
        written = [item["text"], item["title"], attributes.get("author_name"), *attributes.get("labels", []),
                   item["author"] if item.get("author_is_name") else None]
        assert not [text for text in written if text and json.dumps(text, ensure_ascii=False)[1:-1] in kept]
        assert "state" not in attributes or json.dumps(attributes["state"], ensure_ascii=False) not in kept
    assert any(item["text"] for item in items)
    for item, row in zip(items, rows[1:], strict=True):
        view = row["result"]
        assert {"length": view["length"], "sha256": view["sha256"]} == measure(item["text"])
        named = ("store", "id", "kind", "written_at", "author_listed",
                 *(() if item.get("author_is_name") else ("author",)))
        assert {key: view[key] for key in named} == {key: item[key] for key in named}
