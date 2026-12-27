"""The common layer of the context store: `stores`, `list`, `read` and the record view (Task 5a).

The service is built directly, with the real `repo_folder` store (`traces`) and fake adapters from
tests/harness/context_support.py, so every store goes through the same layer.
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
from pathlib import Path

import jsonschema
import pytest

from harness.context import MAIN_AGENT, AgentRef
from harness.context_store import formats, service as service_module
from harness.context_store.limits import LIST_PAGE, READ_LIMIT
from harness.context_store.locks import store_lock
from harness.context_store.service import ContextService, record_view
from harness.policy import load_policy
from harness.records import RecordStore
from tests.harness.conftest import write_policy
from tests.harness.context_support import fake_adapter_module

FIXTURE = Path(__file__).parent / "fixtures" / "manifest-example-2026-12-27.json"
GIT_ADDRESS = "git@example.invalid:secret-org/secret-repo.git"
ENVELOPE_KEYS = {"ok", "store", "id", "kind", "title", "author", "written_at", "format", "source", "links", "trust",
                 "truncated"}


def v0_manifest() -> dict:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    del data["format"], data["format_version"]
    return data


def keep(value):
    """A redact that changes nothing, for record views of answers without secrets."""
    return value


def notify_never(kind: str, text: str) -> tuple[bool, str]:
    raise AssertionError("reading and listing never notify")


@pytest.fixture
def build(make_ctx, project_root, monkeypatch):
    """build(stores, adapters=[folders], service=None, agent=MAIN_AGENT, **ctx_overrides) -> ContextService."""
    made = {}

    def factory(stores: list[dict] | None = None, adapters: list[Path] = (), service: str | None = None,
                agent: AgentRef = MAIN_AGENT, lock_wait_s: float = 30.0) -> ContextService:
        if adapters:
            monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", os.pathsep.join(str(folder) for folder in adapters))
        context: dict = {"stores": stores or []}
        if service:
            context["service"] = service
        write_policy(project_root, context=context)
        ctx = made.get("ctx") or make_ctx()
        made["ctx"] = ctx
        policy = load_policy(project_root / "policy/policy.yaml", ctx)
        records = RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values())
        return ContextService(ctx, agent, policy, records, notify_never, lock_wait_s=lock_wait_s)

    factory.made = made
    return factory


def put(workdir: Path, item_id: str, text: str) -> Path:
    path = workdir / ".bbtg" / item_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def fake(tmp_path: Path, kind: str = "fake_ro", **options) -> Path:
    return fake_adapter_module(tmp_path, kind=kind, versions=("1",), **options)


# --- REQ-181: what `stores` answers -------------------------------------------------------------------------------------

def test_req181_stores_names_each_store_with_exactly_the_agreed_keys_and_no_location(build, tmp_path):
    folder = fake(tmp_path, items=[{"id": "a", "kind": "issue"}])
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only", "location": GIT_ADDRESS}], [folder])

    answer = svc.stores()

    assert answer["ok"] is True
    by_name = {entry["name"]: entry for entry in answer["stores"]}
    assert list(by_name) == ["traces", "ext"]
    for entry in answer["stores"]:
        assert set(entry) == {"name", "kind", "read_only", "item_kinds", "query_help", "write_formats"}, entry
    assert by_name["traces"]["kind"] == "repo_folder" and by_name["traces"]["read_only"] is False
    assert [{key: found[key] for key in ("kind", "format", "version")}
            for found in by_name["traces"]["write_formats"]] == [
        {"kind": "manifest", "format": "bbtg.manifest", "version": 1},
        {"kind": "note", "format": "bbtg.note", "version": 1}]
    assert {"manifest", "note"} <= set(by_name["traces"]["item_kinds"])
    assert by_name["ext"] == {"name": "ext", "kind": "fake_ro", "read_only": True, "item_kinds": ["issue"],
                              "query_help": "fake 1", "write_formats": []}
    text = json.dumps(answer, ensure_ascii=False)
    for piece in (GIT_ADDRESS, "example.invalid", "secret-org"):
        assert piece not in text


def schema_file(name: str) -> dict:
    return json.loads((Path(formats.__file__).parent / "formats" / name).read_text(encoding="utf-8"))


def test_req181_stores_gives_the_schema_of_each_format_a_writable_store_accepts(build):
    svc = build()

    by_kind = {found["kind"]: found for found in svc.stores()["stores"][0]["write_formats"]}

    assert by_kind["manifest"]["schema"] == schema_file("bbtg.manifest.v1.json")
    assert by_kind["note"]["schema"] == schema_file("bbtg.note.v1.json")
    assert {"format", "format_version", "service", "targets", "protection"} <= set(by_kind["manifest"]["schema"]["required"])


def test_req181_a_writable_adapter_of_another_kind_gets_the_schemas_too_and_a_read_only_store_has_no_formats(
        build, tmp_path, monkeypatch):
    rw = fake(tmp_path, "fake_rw", writable=True, module_name="rw")
    ro = fake(tmp_path, "fake_ro", module_name="ro")
    svc = build([{"name": "w", "kind": "fake_rw", "access": "read_write"},
                 {"name": "r", "kind": "fake_ro", "access": "read_only"}], [rw, ro])
    real = svc._adapter

    def with_formats(config):
        adapter = real(config)
        describe = adapter.describe
        adapter.describe = lambda: dataclasses.replace(describe(), write_formats=[
            {"kind": "note", "name": "bbtg.note", "version": 1}, {"kind": "other", "name": "x", "version": 2}])
        return adapter

    monkeypatch.setattr(svc, "_adapter", with_formats)

    by_name = {entry["name"]: entry for entry in svc.stores()["stores"]}

    assert by_name["w"]["write_formats"][0]["schema"] == schema_file("bbtg.note.v1.json")
    assert "schema" not in by_name["w"]["write_formats"][1]
    assert by_name["r"]["write_formats"] == []


def test_req181_data_valid_by_the_returned_schema_is_accepted_by_context_write(build, workdir):
    svc = build()
    schema = next(found["schema"] for found in svc.stores()["stores"][0]["write_formats"] if found["kind"] == "note")
    note = {"format": "bbtg.note", "format_version": 1, "title": "t", "about": ["order-service"], "body": "b",
            "basis": "code", "status": "current"}
    jsonschema.validate(note, schema)

    answer = svc.write("traces", "note", "notes/a.json", note, None)

    assert answer["ok"] is True and answer["written"] is True, answer


def test_req181_the_decisions_record_of_context_stores_keeps_no_schema(build):
    svc = build()
    answer = svc.stores()

    _, view = record_view("context_stores", {}, answer, redact=keep)

    text = json.dumps(view)
    assert "$schema" not in text and '"schema"' not in text
    assert [set(found) for found in view["stores"][0]["write_formats"]] == [{"kind", "format", "version"}] * 2
    assert "schema" in answer["stores"][0]["write_formats"][0]


def test_req181_a_store_that_cannot_be_reached_does_not_hide_the_others(build, tmp_path):
    folder = fake(tmp_path, raises={"describe": ("RuntimeError", f"no route to {GIT_ADDRESS}")})
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only", "location": GIT_ADDRESS}], [folder])

    answer = svc.stores()

    assert answer["ok"] is True
    by_name = {entry["name"]: entry for entry in answer["stores"]}
    assert by_name["traces"]["write_formats"]
    assert by_name["ext"]["read_only"] is True and "error" in by_name["ext"]
    assert "example.invalid" not in json.dumps(answer) and "secret-repo" not in json.dumps(answer)


# --- REQ-189 (criteria 1 and 5) -----------------------------------------------------------------------------------------

def test_req189_a_v0_manifest_in_traces_is_read_as_version_1_and_the_file_is_not_changed(build, workdir):
    original = v0_manifest()
    original["mood"] = "calm"
    path = put(workdir, "manifest.json", json.dumps(original, ensure_ascii=False, indent=2))
    before = path.read_bytes()
    svc = build()

    answer = svc.read("traces", "manifest.json")

    assert answer["ok"] is True, answer
    assert answer["kind"] == "manifest"
    assert answer["format"]["name"] == "bbtg.manifest"
    assert answer["format"]["version"] == 0 and answer["format"]["read_as"] == 1
    assert answer["format"]["incomplete"] is False and answer["format"]["errors"] == []
    assert answer["data"]["targets"] == original["targets"]
    assert answer["data"]["protection"] == original["protection"]
    assert answer["data"]["service"] == original["service"]
    assert answer["data"]["extra"] == {"mood": "calm"}
    assert "text" not in answer
    assert answer["source"] == {"adapter": "repo_folder", "adapter_version": "1",
                                "revision": hashlib.sha256(before).hexdigest()}
    assert path.read_bytes() == before


def test_req189_a_v0_manifest_without_protection_is_incomplete_and_still_unchanged(build, workdir):
    original = v0_manifest()
    del original["protection"]
    path = put(workdir, "manifest.json", json.dumps(original))
    before = path.read_bytes()

    answer = build().read("traces", "manifest.json")

    assert answer["format"]["incomplete"] is True and "protection" not in answer["data"]
    assert path.read_bytes() == before


# --- REQ-191 ------------------------------------------------------------------------------------------------------------

def test_req191_a_known_version_that_breaks_the_schema_in_a_shared_store_is_read_as_text_with_errors(build, tmp_path):
    broken = {**json.loads(FIXTURE.read_text(encoding="utf-8")), "protection": "사람이 고침"}
    raw = json.dumps(broken, ensure_ascii=False)
    folder = fake(tmp_path, kind="fake_shared", writable=True, shared=True,
                  items=[{"id": "order-service/manifest.json", "kind": "manifest", "raw": raw, "revision": "7",
                          "author": "kim", "written_at": "2026-12-20T10:00:00+09:00"}])
    svc = build([{"name": "shared", "kind": "fake_shared", "access": "read_only"}], [folder], service="order-service")

    answer = svc.read("shared", "order-service/manifest.json")

    assert answer["ok"] is True, answer
    assert answer["text"] == raw and "data" not in answer
    assert answer["format"]["name"] == "bbtg.manifest" and answer["format"]["version"] == 1
    assert [error["at"] for error in answer["format"]["errors"]] == ["protection"]
    assert answer["author"] == "kim" and answer["written_at"] == "2026-12-20T10:00:00+09:00"
    assert answer["source"]["revision"] == "7"


# --- REQ-195 (first criterion, the read side) ---------------------------------------------------------------------------

BAD_IDS = ["/etc/passwd", "../x", "a//b", ".git/config", "notes/a\x00b.json", "notes/\x1b.json"]


@pytest.mark.parametrize("item_id", BAD_IDS)
def test_req195_repo_folder_refuses_ids_that_could_leave_the_store(build, workdir, tmp_path, item_id):
    (workdir / "x").write_text("outside the store")
    put(workdir, "manifest.json", "{}")
    answer = build().read("traces", item_id)
    assert answer["ok"] is False and "outside the store" not in json.dumps(answer)
    assert "id" in answer["error"]


@pytest.mark.parametrize("item_id", BAD_IDS)
def test_req195_the_id_is_checked_before_a_fake_adapter_is_asked(build, tmp_path, item_id):
    # the fake would hand these over: the common layer must refuse before it is asked
    folder = fake(tmp_path, items=[{"id": item_id, "kind": "document", "raw": "leaked"}])
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [folder])
    answer = svc.read("ext", item_id)
    assert answer["ok"] is False and "leaked" not in json.dumps(answer)


# --- REQ-196 ------------------------------------------------------------------------------------------------------------

def test_req196_repo_folder_and_a_fake_give_the_same_envelope(build, workdir, tmp_path):
    put(workdir, "docs/readme.md", "# 안내\n")
    folder = fake(tmp_path, items=[{"id": "issues/42", "kind": "issue", "raw": "본문", "title": "버그", "author": "lee",
                                    "written_at": "2026-12-27T01:02:03Z", "revision": "r9",
                                    "links": [{"rel": "refers_to", "id": "pr/7"}], "format_name": "github-rest",
                                    "format_version": "2022-11-28"}],
                  adapter_version="3.1")
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [folder])

    local = svc.read("traces", "docs/readme.md")
    outside = svc.read("ext", "issues/42")

    for answer in (local, outside):
        assert set(answer) == ENVELOPE_KEYS | {"text"}, answer
        assert answer["trust"] == "data" and answer["truncated"] is False
        assert set(answer["source"]) == {"adapter", "adapter_version", "revision"}
        assert "data" not in answer
    assert local["store"] == "traces" and local["id"] == "docs/readme.md" and local["kind"] == "document"
    assert local["author"] is None and local["written_at"] is None and local["title"] is None
    assert local["text"] == "# 안내\n" and local["links"] == []
    assert local["format"] == {"name": None, "version": None, "read_as": None}
    assert outside == {"ok": True, "store": "ext", "id": "issues/42", "kind": "issue", "title": "버그", "author": "lee",
                       "written_at": "2026-12-27T01:02:03Z",
                       "format": {"name": "github-rest", "version": "2022-11-28", "read_as": None},
                       "source": {"adapter": "fake_ro", "adapter_version": "3.1", "revision": "r9"},
                       "links": [{"rel": "refers_to", "id": "pr/7"}], "trust": "data", "truncated": False,
                       "text": "본문"}


def test_req196_a_valid_note_comes_as_data_with_its_format(build, workdir):
    note = {"format": "bbtg.note", "format_version": 1, "title": "t", "about": ["order-service"], "body": "b",
            "basis": "code", "status": "current", "written_at": "2026-12-27T00:00:00+00:00"}
    put(workdir, "notes/a.json", json.dumps(note))
    answer = build().read("traces", "notes/a.json")
    assert answer["data"] == note and "text" not in answer
    assert answer["written_at"] == "2026-12-27T00:00:00+00:00"
    assert answer["format"] == {"name": "bbtg.note", "version": 1, "read_as": 1, "incomplete": False,
                                "newer_than_known": False, "errors": []}


def test_req196_decision_lines_come_as_text(build, workdir):
    lines = '{"kind": "decision", "subject": "s"}\n{"kind": "tool_call"}\n'
    put(workdir, "decisions/run-1.jsonl", lines)
    answer = build().read("traces", "decisions/run-1.jsonl")
    assert answer["ok"] is True and answer["kind"] == "decisions" and answer["text"] == lines
    assert answer["format"] == {"name": "bbtg.decisions", "version": 0, "read_as": 0}


def test_req196_a_missing_item_and_an_unknown_store_are_answers_not_exceptions(build, tmp_path):
    folder = fake(tmp_path)
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [folder])
    missing = svc.read("ext", "nothing-here")
    assert missing["ok"] is False and "nothing-here" in missing["error"] and "no item" in missing["error"]
    unknown = svc.read("elsewhere", "a")
    assert unknown["ok"] is False and "elsewhere" in unknown["error"]
    assert "traces" in unknown["error"] and "ext" in unknown["error"]
    assert svc.list("elsewhere", None, None)["ok"] is False


# --- REQ-240 (third criterion: an adapter that raises with its location) ------------------------------------------------

@pytest.mark.parametrize("location", [GIT_ADDRESS, "https://example.invalid/secret-org/secret-repo.git"])
@pytest.mark.parametrize("method", ["read", "list", "init"])
def test_req240_an_adapter_exception_comes_back_as_an_error_without_the_location(build, tmp_path, location, method):
    folder = fake(tmp_path, items=[{"id": "a"}],
                  raises={method: ("RuntimeError", f"cannot reach {location} (branch main)")})
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only", "location": location}], [folder])

    answer = svc.read("ext", "a") if method != "list" else svc.list("ext", None, None)

    assert answer["ok"] is False and set(answer) == {"ok", "error"}, answer
    assert "cannot reach" in answer["error"] and "***" in answer["error"]
    assert "branch main" in answer["error"]   # a value that is not an address is not hidden
    for piece in (location, "example.invalid", "secret-org/secret-repo.git"):
        assert piece not in answer["error"], answer["error"]
    # the next call works normally
    assert svc.stores()["ok"] is True


def test_req240_a_policy_secret_in_an_adapter_error_is_hidden(build, tmp_path, monkeypatch, project_root):
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", "dummy-token-value-123")
    write_policy(project_root, secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    folder = fake(tmp_path, raises={"read": ("RuntimeError", "refused token dummy-token-value-123")})
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [folder])
    answer = svc.read("ext", "a")
    assert answer["ok"] is False and "dummy-token-value-123" not in answer["error"]


def test_req240_a_query_the_adapter_refuses_is_an_answer(build):
    answer = build().list("traces", "x" * 2000, None)
    assert answer["ok"] is False and "too long" in answer["error"]


# --- REQ-245 ------------------------------------------------------------------------------------------------------------

def _rows_250() -> list[dict]:
    rows = []
    for number in range(250):
        if number % 5 == 4:
            written_at = None
        elif number % 7 == 0:
            written_at = "2026-12-01T00:00:00+00:00"   # many ties
        else:
            written_at = f"2026-11-{1 + number % 28:02d}T{number % 24:02d}:00:00+09:00"
        rows.append({"id": f"item-{number:03d}", "written_at": written_at})
    return rows


def _all_pages(svc: ContextService, store: str) -> list[list[dict]]:
    pages, cursor = [], None
    while True:
        answer = svc.list(store, None, cursor)
        assert answer["ok"] is True, answer
        pages.append(answer["items"])
        cursor = answer["next_cursor"]
        if cursor is None:
            return pages


def test_req245_250_items_come_in_pages_of_at_most_100_without_overlap_newest_first(build, tmp_path):
    rows = _rows_250()
    folder = fake(tmp_path, items=rows)
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [folder])

    pages = _all_pages(svc, "ext")

    assert [len(page) for page in pages] == [LIST_PAGE, LIST_PAGE, 50]
    ids = [item["id"] for page in pages for item in page]
    assert len(ids) == 250 and len(set(ids)) == 250
    from datetime import datetime, timezone
    known = sorted((row for row in rows if row["written_at"]),
                   key=lambda row: (-datetime.fromisoformat(row["written_at"]).astimezone(timezone.utc).timestamp(),
                                    row["id"]))
    unknown = sorted((row for row in rows if not row["written_at"]), key=lambda row: row["id"])
    assert ids == [row["id"] for row in known + unknown]
    assert set(pages[0][0]) == {"id", "kind", "title", "author", "written_at"}


def test_req245_times_are_compared_in_utc_ties_by_id_and_unknown_or_unreadable_last(build, tmp_path):
    rows = [
        {"id": "seoul-nine", "written_at": "2026-12-27T09:00:00+09:00"},   # 00:00 UTC
        {"id": "utc-half-past", "written_at": "2026-12-27T00:30:00+00:00"},   # newer, though it sorts lower as text
        {"id": "b-tie", "written_at": "2026-12-26T00:00:00Z"},
        {"id": "a-tie", "written_at": "2026-12-26T09:00:00+09:00"},
        {"id": "z-unknown", "written_at": None},
        {"id": "m-unreadable", "written_at": "어제쯤"},
        {"id": "c-unknown", "written_at": None},
    ]
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [fake(tmp_path, items=rows)])
    answer = svc.list("ext", None, None)
    assert [item["id"] for item in answer["items"]] == [
        "utc-half-past", "seoul-nine", "a-tie", "b-tie", "c-unknown", "m-unreadable", "z-unknown"]
    assert answer["next_cursor"] is None
    # what the store said is handed over as it is
    assert answer["items"][1]["written_at"] == "2026-12-27T09:00:00+09:00"


def test_req245_an_item_added_between_pages_loses_none_of_the_first_ones(build, tmp_path):
    state = tmp_path / "fake-state.json"
    rows = [{"id": row["id"], "kind": "note", "written_at": row["written_at"], "raw": "", "revision": "1"}
            for row in _rows_250()]
    state.write_text(json.dumps(rows), encoding="utf-8")
    folder = fake(tmp_path, kind="fake_rw", writable=True)
    svc = build([{"name": "ext", "kind": "fake_rw", "access": "read_write", "state_file": str(state)}], [folder])

    first = svc.list("ext", None, None)
    added = rows + [{"id": "item-new-newest", "kind": "note", "written_at": "2027-01-01T00:00:00Z"},
                    {"id": "item-new-oldest", "kind": "note", "written_at": "2020-01-01T00:00:00Z"}]
    state.write_text(json.dumps(added), encoding="utf-8")
    seen = [item["id"] for item in first["items"]]
    cursor = first["next_cursor"]
    while cursor is not None:
        answer = svc.list("ext", None, cursor)
        assert answer["ok"] is True, answer
        seen += [item["id"] for item in answer["items"]]
        cursor = answer["next_cursor"]

    assert {row["id"] for row in rows} <= set(seen)


def test_req245_a_cursor_that_was_not_given_out_is_refused(build):
    svc = build()
    for cursor in ("not base64 !!", base64.urlsafe_b64encode(b'{"x": 1}').decode()):
        answer = svc.list("traces", None, cursor)
        assert answer["ok"] is False and "cursor" in answer["error"]


def test_req245_repo_folder_lists_through_the_same_layer(build, workdir):
    put(workdir, "notes/old.json", json.dumps({"written_at": "2026-01-01T00:00:00+00:00"}))
    put(workdir, "notes/new.json", json.dumps({"written_at": "2026-12-27T09:00:00+09:00"}))
    put(workdir, "docs/a.md", "x")
    answer = build().list("traces", "notes/*.json", None)
    assert [item["id"] for item in answer["items"]] == ["notes/new.json", "notes/old.json"]
    assert answer["store"] == "traces"


# --- REQ-246 ------------------------------------------------------------------------------------------------------------

KOREAN_300K = ("가나다라마바사아자차카타파하" * 30_000)[:300_000]


def test_req246_a_300k_character_korean_document_is_cut_to_200k_characters(build, workdir, tmp_path):
    put(workdir, "docs/big.md", KOREAN_300K)
    folder = fake(tmp_path, items=[{"id": "big", "kind": "document", "raw": KOREAN_300K}])
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [folder])
    for answer in (svc.read("traces", "docs/big.md"), svc.read("ext", "big")):
        assert answer["ok"] is True
        assert len(answer["text"]) == READ_LIMIT == 200_000
        assert answer["text"] == KOREAN_300K[:READ_LIMIT]
        assert answer["truncated"] is True and "data" not in answer


def test_req246_a_manifest_over_200k_characters_comes_as_cut_text_without_data(build, workdir):
    manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
    manifest["notes"] = ["가" * 250_000]
    raw = json.dumps(manifest, ensure_ascii=False)
    put(workdir, "manifest.json", raw)
    answer = build().read("traces", "manifest.json")
    assert answer["ok"] is True and answer["truncated"] is True and "data" not in answer
    assert answer["text"] == raw[:READ_LIMIT]
    assert answer["kind"] == "manifest"


def test_req246_a_10k_document_comes_whole(build, workdir):
    body = ("한" * 10_000)
    put(workdir, "docs/small.md", body)
    answer = build().read("traces", "docs/small.md")
    assert answer["text"] == body and answer["truncated"] is False


# --- reading leaves what this session saw, for the write half (Task 5b) -------------------------------------------------

def test_req196_reading_a_writable_store_remembers_the_revision_this_session_saw(build, workdir, tmp_path):
    put(workdir, "notes/a.json", "{}")
    agent = AgentRef("abc12345", "main", 1)
    svc = build(agent=agent)
    answer = svc.read("traces", "notes/a.json")
    seen = json.loads((build.made["ctx"].state_dir / "context/seen/abc12345/traces.json").read_text())
    assert seen == {"notes/a.json": answer["source"]["revision"]}


def test_req196_a_read_while_another_session_holds_the_store_lock_asks_to_try_again(build, workdir):
    put(workdir, "notes/a.json", "{}")
    svc = build(lock_wait_s=0.3)
    with store_lock(build.made["ctx"].state_dir, "traces"):
        answer = svc.read("traces", "notes/a.json")
    assert answer["ok"] is False and answer["retry_after_s"] == 10
    assert "다른 세션이 쓰는 중이다" in answer["error"]
    assert svc.read("traces", "notes/a.json")["ok"] is True


# --- the record view (R3, R4) -------------------------------------------------------------------------------------------

def test_req196_the_record_view_keeps_no_body_only_its_length_and_hash():
    text = "한글 본문 abc"
    result = {"ok": True, "store": "docs", "id": "a.md", "kind": "document", "title": None, "author": None,
              "written_at": None, "format": {"name": None, "version": None, "read_as": None},
              "source": {"adapter": "folder", "adapter_version": "1", "revision": "r1"}, "links": [],
              "trust": "data", "truncated": False, "text": text}
    args, view = record_view("context_read", {"store": "docs", "id": "a.md"}, result, redact=keep)
    assert args == {"store": "docs", "id": "a.md"}
    assert "text" not in view and view["length"] == len(text) == 9
    assert view["sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert view["store"] == "docs" and view["id"] == "a.md" and view["revision"] == "r1" and view["ok"] is True

    data = {"format": "bbtg.note", "title": "제목"}
    data_result = {key: value for key, value in result.items() if key != "text"} | {"data": data}
    _, data_view = record_view("context_read", {}, data_result, redact=keep)
    body = service_module.body_text(data)
    assert "data" not in data_view and data_view["length"] == len(body)
    assert data_view["sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest()


def test_req196_the_record_view_of_list_stores_and_write_keeps_the_rest():
    listed = {"ok": True, "store": "ext", "items": [{"id": "a", "kind": "note", "title": None, "author": None,
                                                     "written_at": None}], "next_cursor": None}
    assert record_view("context_list", {"store": "ext"}, listed, redact=keep) == ({"store": "ext"}, listed)
    stores = {"ok": True, "stores": [{"name": "traces"}]}
    assert record_view("context_stores", {}, stores, redact=keep) == ({}, stores)
    failed = {"ok": False, "error": "no"}
    assert record_view("context_read", {"store": "x", "id": "y"}, failed, redact=keep)[1] == failed

    data = {"format": "bbtg.note", "body": "본문"}
    args, view = record_view(
        "context_write", {"store": "traces", "kind": "note", "id": "notes/a.json", "data": data, "based_on": None},
        {"ok": True, "written": False, "conflict": True,
         "current": {"store": "traces", "id": "notes/a.json", "source": {"revision": "r2"}, "text": "지금 글"}},
        redact=keep)
    body = service_module.body_text(data)
    assert args["data"] == {"length": len(body), "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}
    assert args["store"] == "traces" and args["id"] == "notes/a.json"
    assert view["conflict"] is True and "text" not in view["current"]
    assert view["current"]["revision"] == "r2" and view["current"]["length"] == 4


# --- fix round 1 ------------------------------------------------------------------------------------------------------

def test_req245_an_adapter_with_list_page_is_paged_by_the_adapter(build, tmp_path):
    rows = [{"id": f"item-{number:03d}", "written_at": None} for number in range(150)]
    folder = fake(tmp_path, items=rows, page_size=LIST_PAGE)
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [folder])
    first = svc.list("ext", None, None)
    assert first["ok"] is True and len(first["items"]) == LIST_PAGE and first["next_cursor"] == str(LIST_PAGE)
    second = svc.list("ext", None, first["next_cursor"])
    assert [item["id"] for item in first["items"] + second["items"]] == [row["id"] for row in rows]
    assert second["next_cursor"] is None


def test_req245_an_adapter_page_over_the_limit_is_an_error_not_a_silent_cut(build, tmp_path):
    rows = [{"id": f"item-{number:03d}"} for number in range(150)]
    folder = fake(tmp_path, items=rows, page_size=LIST_PAGE + 1)
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [folder])
    answer = svc.list("ext", None, None)
    assert answer["ok"] is False and str(LIST_PAGE) in answer["error"] and "101" in answer["error"]


def test_req196_an_agent_id_with_a_trailing_newline_is_not_used_as_a_file_name(build, workdir):
    put(workdir, "notes/a.json", "{}")
    svc = build(agent=AgentRef("abc\n", "main", 1))
    assert svc.read("traces", "notes/a.json")["ok"] is True
    names = [path.name for path in (build.made["ctx"].state_dir / "context/seen").iterdir()]
    assert names == [hashlib.sha256("abc\n".encode("utf-8")).hexdigest()]


def test_req196_seen_is_kept_per_agent_and_store_so_two_stores_keep_both_entries(build, workdir, tmp_path):
    put(workdir, "notes/a.json", "{}")
    state = tmp_path / "fake-state.json"
    state.write_text(json.dumps([{"id": "b", "kind": "note", "raw": "x", "revision": "5"}]), encoding="utf-8")
    folder = fake(tmp_path, kind="fake_rw", writable=True)
    agent = AgentRef("abc12345", "main", 1)
    svc = build([{"name": "ext", "kind": "fake_rw", "access": "read_write", "state_file": str(state)}], [folder],
                agent=agent)
    local = svc.read("traces", "notes/a.json")
    assert svc.read("ext", "b")["ok"] is True
    seen = build.made["ctx"].state_dir / "context/seen/abc12345"
    assert json.loads((seen / "traces.json").read_text()) == {"notes/a.json": local["source"]["revision"]}
    assert json.loads((seen / "ext.json").read_text()) == {"b": "5"}
    assert svc.seen_revision("traces", "notes/a.json") == local["source"]["revision"]
    assert svc.seen_revision("ext", "b") == "5" and svc.seen_revision("ext", "other") is None


def test_req196_a_read_whose_seen_cannot_be_recorded_still_answers(build, workdir):
    put(workdir, "notes/a.json", "{}")
    svc = build()
    seen = build.made["ctx"].state_dir / "context/seen"
    seen.mkdir(parents=True)
    (seen / "main").write_text("a file where the folder should be")
    answer = svc.read("traces", "notes/a.json")
    assert answer["ok"] is True and answer["seen_not_recorded"] is True and answer["text"] == "{}"


def test_req240_every_part_of_a_location_url_is_hidden_raw_and_unquoted(build, tmp_path):
    location = "https://Robot%20Bot:p%40ss@Example.Invalid:8443/secret-org/secret-repo.git?token=s%2Fecret&x=v#frag-part"
    pieces = ["Robot%20Bot", "Robot Bot", "p%40ss", "p@ss", "Robot%20Bot:p%40ss", "Example.Invalid",
              "example.invalid", "token=s%2Fecret&x=v", "s%2Fecret", "s/ecret", "frag-part"]
    for number, piece in enumerate(pieces):
        message = f"failed near [{piece}] on branch main"
        folder = fake(tmp_path / f"piece-{number}", raises={"read": ("RuntimeError", message)})
        svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only", "location": location}], [folder])
        answer = svc.read("ext", "a")
        assert answer["ok"] is False and f"[{piece}]" not in answer["error"], (piece, answer["error"])
        assert "branch main" in answer["error"]
    # a password and a query value are hidden even when short
    short = "https://u:pw@host.invalid/r.git?k=v1"
    folder = fake(tmp_path / "short", raises={"read": ("RuntimeError", "bad [pw] and [v1]")})
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only", "location": short}], [folder])
    error = svc.read("ext", "a")["error"]
    assert "[pw]" not in error and "[v1]" not in error


def test_req181_a_location_an_adapter_puts_into_query_help_is_hidden(build, tmp_path):
    folder = fake(tmp_path, query_help="glob over {location}")
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only", "location": GIT_ADDRESS}], [folder])
    [entry] = [entry for entry in svc.stores()["stores"] if entry["name"] == "ext"]
    assert entry["query_help"] == "glob over ***"


def test_req196_the_record_keeps_where_a_format_error_is_but_not_its_text(build, tmp_path):
    broken = {**json.loads(FIXTURE.read_text(encoding="utf-8")), "protection": "본문에 든 비밀 같은 글"}
    folder = fake(tmp_path, items=[{"id": "m", "kind": "manifest", "raw": json.dumps(broken, ensure_ascii=False)}])
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [folder])
    answer = svc.read("ext", "m")
    assert answer["format"]["errors"][0]["problem"]   # the agent is told what is wrong
    _, view = record_view("context_read", {"store": "ext", "id": "m"}, answer, redact=keep)
    assert view["format"]["errors"] == [{"at": "protection"}] and view["format"]["error_count"] == 1
    assert "본문에 든" not in json.dumps(view, ensure_ascii=False)
    assert answer["format"]["errors"][0]["problem"]   # the answer itself is not changed


def test_req245_a_time_out_of_range_in_utc_does_not_fail_the_listing(build, tmp_path):
    rows = [{"id": "ancient", "written_at": "0001-01-01T00:00:00+14:00"},
            {"id": "normal", "written_at": "2026-12-27T00:00:00Z"}]
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [fake(tmp_path, items=rows)])
    answer = svc.list("ext", None, None)
    assert answer["ok"] is True and [item["id"] for item in answer["items"]] == ["normal", "ancient"]


# --- Task 5b additions: masking in one pass, the record of format errors, a location urlsplit refuses -----------------

def test_req240_a_policy_secret_that_holds_a_location_piece_is_hidden_whole(build, tmp_path, monkeypatch, project_root):
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", "tok-host.example-123")
    write_policy(project_root, secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    folder = fake(tmp_path, raises={"read": ("RuntimeError", "refused [tok-host.example-123] by host.example")})
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only",
                  "location": "https://host.example/org/repo.git"}], [folder])

    answer = svc.read("ext", "a")

    assert answer["ok"] is False and "refused [***] by ***" in answer["error"], answer["error"]
    for fragment in ("tok-", "-123", "host.example"):
        assert fragment not in answer["error"]


def test_req240_a_location_urlsplit_refuses_is_hidden_whole_and_nothing_is_raised(build, tmp_path):
    location = "https://[bad/x"
    folder = fake(tmp_path, raises={"read": ("RuntimeError", f"cannot reach {location} at all")})
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only", "location": location}], [folder])

    answer = svc.read("ext", "a")

    assert answer["ok"] is False and "cannot reach *** at all" in answer["error"], answer
    assert "[bad" not in answer["error"]


def test_req196_the_record_hides_secrets_in_where_a_format_error_is_and_cuts_it(build, tmp_path, monkeypatch,
                                                                                 project_root):
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", "s3cr3t-dummy-value")
    write_policy(project_root, secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    long_key = "k" * 300
    broken = {**json.loads(FIXTURE.read_text(encoding="utf-8")), "s3cr3t-dummy-value": 1, long_key: 2}
    folder = fake(tmp_path, items=[{"id": "m", "kind": "manifest", "raw": json.dumps(broken)}])
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only"}], [folder])
    records = RecordStore(build.made["ctx"].state_dir, build.made["ctx"].run_id, ["s3cr3t-dummy-value"])

    answer = svc.read("ext", "m")
    _, view = record_view("context_read", {"store": "ext", "id": "m"}, answer, redact=records.redact)

    assert sorted(error["at"] for error in answer["format"]["errors"]) == [long_key, "s3cr3t-dummy-value"]
    assert sorted(error["at"] for error in view["format"]["errors"]) == ["***", long_key[:200]]


def test_req196_record_view_needs_a_redact():
    with pytest.raises(TypeError):
        record_view("context_read", {}, {"ok": False, "error": "no"})


def test_req240_masking_covers_pieces_that_overlap(build, tmp_path, monkeypatch, project_root):
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", "example-123token")
    write_policy(project_root, secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    folder = fake(tmp_path, raises={"read": ("RuntimeError", "failed at api.host.example-123token now")})
    svc = build([{"name": "ext", "kind": "fake_ro", "access": "read_only",
                  "location": "https://api.host.example/org/repo.git"}], [folder])
    assert svc.read("ext", "a")["error"].endswith("failed at *** now")
