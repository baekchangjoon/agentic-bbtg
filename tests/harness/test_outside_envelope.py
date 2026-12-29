"""The envelope and the listing of a store whose items are written in an outside service (Task 2 of the answers plan)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from harness.context import MAIN_AGENT
from harness.context_store.adapter import StoreBusy
from harness.context_store.service import RETRY_AFTER_S, ContextService
from harness.policy import load_policy
from harness.records import RecordStore
from tests.harness.conftest import write_policy
from tests.harness.context_support import fake_adapter_module
from tests.harness.outside_support import SINCE, STORE, each_http_case


def notify_never(kind: str, text: str) -> tuple[bool, str]:
    raise AssertionError("reading and listing never notify")


@pytest.fixture
def service_for(make_ctx, project_root, monkeypatch, tmp_path):
    """service_for(**fake_adapter_module options) -> ContextService with one read-only store named ext."""

    def factory(**options) -> ContextService:
        folder = fake_adapter_module(tmp_path, kind="fake_out", versions=("1",), **options)
        monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", os.pathsep.join([str(folder)]))
        write_policy(project_root, context={"stores": [{"name": "ext", "kind": "fake_out", "access": "read_only"}]})
        ctx = make_ctx()
        policy = load_policy(project_root / "policy/policy.yaml", ctx)
        return ContextService(ctx, MAIN_AGENT, policy, RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values()),
                              notify_never)

    return factory


@pytest.fixture
def read_one(service_for):
    """read_one(outside=True, **row) -> the answer of reading one item of an outside fake."""

    def read(outside: bool = True, **row) -> dict:
        answer = service_for(outside=outside, items=[{"id": "issues/7", "kind": "issue", **row}]).read("ext", "issues/7")
        assert answer["ok"] is True, answer
        return answer

    return read


def test_req174_only_the_agreed_attributes_go_through_and_are_cut(read_one):
    got = read_one(attributes={"edited_at": None, "url": "u" * 2001, "state": 3, "labels": ["a"] * 51,
                               "attachments": ["x", 1], "mood": "x"})["attributes"]
    assert got == {"edited_at": None, "url": "u" * 2000, "labels": ["a"] * 50}


def test_req174_who_edited_it_and_what_kind_of_author_go_through(read_one):
    given = {"edited_at": None, "edited_by": "U2", "author_kind": "bot"}
    assert read_one(attributes=given)["attributes"] == given


def test_req174_one_label_longer_than_the_limit_is_cut(read_one):
    got = read_one(attributes={"labels": ["l" * 2001, "short"]})["attributes"]
    assert got == {"labels": ["l" * 2000, "short"]}


def test_req174_an_outside_envelope_always_has_author_listed_and_attributes(read_one):
    got = read_one()
    assert got["author_listed"] is None and got["attributes"] == {}
    assert "author_is_name" not in got


def test_req174_author_is_name_and_author_listed_come_from_the_item(read_one):
    got = read_one(author="Alice Kim", author_listed=True, author_is_name=True)
    assert got["author_listed"] is True and got["author_is_name"] is True


def test_req174_the_listing_of_an_outside_store_carries_author_listed(service_for):
    rows = [{"id": "a", "author_listed": False}, {"id": "b", "author_listed": True, "author_is_name": True},
            {"id": "c"}]
    items = {item["id"]: item for item in service_for(outside=True, items=rows).list("ext", None, None)["items"]}
    assert items["a"]["author_listed"] is False and "author_is_name" not in items["a"]
    assert items["b"]["author_listed"] is True and items["b"]["author_is_name"] is True
    assert items["c"]["author_listed"] is None


def test_req174_a_store_that_is_not_outside_has_the_envelope_it_had(read_one, service_for):
    got = read_one(outside=False, author_listed=True, attributes={"url": "u"})
    assert not {"author_listed", "attributes", "author_is_name"} & set(got)
    listed = service_for(outside=False, items=[{"id": "a", "author_listed": True}]).list("ext", None, None)["items"]
    assert set(listed[0]) == {"id", "kind", "title", "author", "written_at"}
    assert set(service_for(outside=False, items=[{"id": "a"}]).list("ext", None, None)) == {
        "ok", "store", "items", "next_cursor"}


def test_req273_a_busy_service_becomes_an_answer_with_retry_after(service_for):
    service = service_for(outside=True, items=[{"id": "a"}])

    class Busy:
        def list(self, query):
            raise StoreBusy("한도를 넘었다", 30)

    service._adapters["ext"] = Busy()
    answer = service.list("ext", None, None)
    assert answer["ok"] is False and answer["retry_after_s"] == 30 and "한도를 넘었다" in answer["error"]


def test_req273_a_busy_service_that_names_no_time_gets_the_default(service_for):
    service = service_for(outside=True, items=[{"id": "a"}])

    class Busy:
        def list(self, query):
            raise StoreBusy("잠시 막혔다")

    service._adapters["ext"] = Busy()
    assert service.list("ext", None, None)["retry_after_s"] == RETRY_AFTER_S


def test_req273_a_busy_service_asked_to_read_gives_retry_after_too(service_for):
    service = service_for(outside=True, items=[{"id": "a"}])

    class Busy:
        def read(self, item_id):
            raise StoreBusy("한도를 넘었다", 45)

    service._adapters["ext"] = Busy()
    answer = service.read("ext", "a")
    assert answer["ok"] is False and answer["retry_after_s"] == 45 and "한도를 넘었다" in answer["error"]


# --- the kinds of stores ----------------------------------------------------------------------------------------------

@each_http_case
def test_req174_the_address_follows_the_policy(open_run, fakes, case):
    def read(**changes) -> tuple[dict, dict]:
        """The attributes in the answer, and the row of the call."""
        executor = open_run(case, fakes, **changes)
        answer = executor.call("context_read", {"store": STORE, "id": case.at_since_id})
        assert answer["ok"] is True, answer
        [row] = [row for row in executor.records.read_all() if row["kind"] == "tool_call"]
        return answer["attributes"], row

    given, row = read()
    url = given["url"]
    assert url.startswith("http") and row["result"]["attributes"]["url"] == url
    given, row = read(item_urls=True)
    assert given["url"] == row["result"]["attributes"]["url"] == url
    given, row = read(item_urls=False)
    assert "url" not in given and url not in json.dumps([given, row], ensure_ascii=False)


@each_http_case
def test_req174_edited_comments_tell_when(open_store, fakes, case):
    store = open_store(case, fakes)
    edited = store.read(STORE, case.old_edited_id)
    assert edited["written_at"] < SINCE < edited["attributes"]["edited_at"]
    assert store.read(STORE, case.at_since_id)["attributes"]["edited_at"] is None


@each_http_case
def test_req174_bodies_do_not(open_store, fakes, case):
    attributes = open_store(case, fakes).read(STORE, case.main_id)["attributes"]
    assert "edited_at" in attributes and attributes["edited_at"] is None
