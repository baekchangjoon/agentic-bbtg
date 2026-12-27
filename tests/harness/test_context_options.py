"""The two policy options of writing (Task 5b): `context.format_check` (REQ-247) and a store's
`write_needs_permission` with `actions.write_context` (REQ-249)."""
from __future__ import annotations

import json

import pytest

from tests.harness.test_context_writes import (SERVICE, Notes, _broken, build, fake, rw_store,  # noqa: F401
                                               valid_manifest, valid_note)

# --- REQ-247 ------------------------------------------------------------------------------------------------------------


def test_req247_with_format_check_off_a_manifest_off_the_format_is_written_to_traces(build, workdir):
    data, _ = _broken("protection")
    answer = build(context_extra={"format_check": "off"}).write("traces", "manifest", None, data, None)

    assert answer["ok"] is True and answer["written"] is True, answer
    stored = json.loads((workdir / ".bbtg/manifest.json").read_text(encoding="utf-8"))
    assert stored["protection"]["x"] == "모르는 키" and stored["written_by"]["agent_id"]


def test_req247_with_format_check_off_a_shared_store_is_still_refused_with_the_reason(build, tmp_path):
    store, state = rw_store(tmp_path, name="shared", kind="fake_shared")
    svc = build([store], [fake(tmp_path, "fake_shared", writable=True, shared=True)], service=SERVICE,
                context_extra={"format_check": "off"})

    answer = svc.write("shared", "manifest", None, valid_manifest(), None)

    assert answer["ok"] is False and answer["written"] is False, answer
    assert "format_check" in answer["error"] and "shared" in answer["error"]
    assert json.loads(state.read_text()) == []


@pytest.mark.parametrize(("kind", "item_id"), [("note", "../x"), ("run", "runs/x.json")])
def test_req247_with_format_check_off_ids_and_the_codes_records_are_still_refused(build, workdir, kind, item_id):
    answer = build(context_extra={"format_check": "off"}).write("traces", kind, item_id, valid_note(), None)
    assert answer["ok"] is False and answer["written"] is False, answer
    assert not (workdir / ".bbtg").exists() and not (workdir.parent / "x").exists()


def test_req247_without_format_check_in_the_policy_a_manifest_off_the_format_is_refused(build, workdir):
    data, _ = _broken("top")
    answer = build().write("traces", "manifest", None, data, None)
    assert answer["written"] is False and answer["errors"][0]["at"] == "mood"
    assert not (workdir / ".bbtg").exists()


def test_req247_with_format_check_off_data_that_is_not_an_object_is_still_refused(build, workdir):
    answer = build(context_extra={"format_check": "off"}).write("traces", "manifest", None, ["x"], None)
    assert answer["written"] is False and answer["errors"] == [{"at": "", "problem": "must be a JSON object"}]


# --- REQ-249 ------------------------------------------------------------------------------------------------------------


def test_req249_a_store_that_needs_permission_under_notify_only_is_not_written_and_one_note_goes(build, tmp_path):
    store, state = rw_store(tmp_path, write_needs_permission=True)
    notes = Notes()
    svc = build([store], [fake(tmp_path, "fake_rw", writable=True)], notes=notes,
                actions={"default": "execute", "write_context": "notify_only"})

    answer = svc.write("ext", "note", "notes/a.json", valid_note(), None)

    assert answer == {"ok": True, "written": False, "permitted": False, "notified": True}, answer
    assert json.loads(state.read_text()) == []
    [(kind, text)] = notes.calls
    assert kind == "write_context" and "ext" in text and "notes/a.json" in text and "write_needs_permission" in text


def test_req249_a_note_that_could_not_be_sent_is_reported(build, tmp_path):
    store, state = rw_store(tmp_path, write_needs_permission=True)
    svc = build([store], [fake(tmp_path, "fake_rw", writable=True)], notes=Notes(ok=False),
                actions={"default": "execute", "write_context": "notify_only"})
    answer = svc.write("ext", "note", "notes/a.json", valid_note(), None)
    assert answer["permitted"] is False and answer["notified"] is False and answer["written"] is False


@pytest.mark.parametrize("actions", [{"default": "execute", "write_context": "execute"}, {"default": "execute"}])
def test_req249_a_store_that_needs_permission_under_execute_is_written(build, tmp_path, actions):
    store, state = rw_store(tmp_path, write_needs_permission=True)
    notes = Notes()
    svc = build([store], [fake(tmp_path, "fake_rw", writable=True)], notes=notes, actions=actions)

    answer = svc.write("ext", "note", "notes/a.json", valid_note(), None)

    assert answer["written"] is True, answer
    assert [row["id"] for row in json.loads(state.read_text())] == ["notes/a.json"]
    assert notes.calls == []


def test_req249_a_store_without_the_key_is_written_under_notify_only_and_no_note_goes(build, tmp_path):
    store, state = rw_store(tmp_path)
    notes = Notes()
    svc = build([store], [fake(tmp_path, "fake_rw", writable=True)], notes=notes,
                actions={"default": "execute", "write_context": "notify_only"})

    answer = svc.write("ext", "note", "notes/a.json", valid_note(), None)

    assert answer["written"] is True and notes.calls == []
