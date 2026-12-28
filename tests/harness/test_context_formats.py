"""Formats of what the agent leaves: Schema files, checking, version detection, reading the earlier free form (v0)."""
import copy
import json
from pathlib import Path

import jsonschema
import pytest

from harness.context_store import formats

FORMATS_DIR = Path(formats.__file__).parent / "formats"
FIXTURE = Path(__file__).parent / "fixtures" / "manifest-example-2026-12-27.json"
DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"


def example_manifest() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def v0_manifest() -> dict:
    """What a run of main left: the same example, without the format marks."""
    data = example_manifest()
    for key in ("format", "format_version"):
        del data[key]
    return data


def good_note() -> dict:
    return {"format": "bbtg.note", "format_version": 1, "title": "t", "about": ["order-service"],
            "body": "b", "basis": "code", "status": "current"}


# REQ-242

def test_req242_the_three_schema_files_are_draft_2020_12_and_pass_the_meta_schema():
    for name in ("bbtg.manifest.v1.json", "bbtg.note.v1.json", "bbtg.run.v1.json"):
        schema = json.loads((FORMATS_DIR / name).read_text(encoding="utf-8"))
        assert schema["$schema"] == DRAFT_2020_12
        jsonschema.Draft202012Validator.check_schema(schema)


def test_req242_the_recommended_example_of_2026_12_27_passes_the_v1_schema():
    assert formats.validate("manifest", example_manifest()) == []


def test_req242_a_defect_with_tracker_ref_and_answers_seen_passes():
    data = example_manifest()
    data["suspected_defects"][0]["tracker_ref"] = {"store": "issues", "id": "42"}
    data["suspected_defects"][0]["answers_seen"] = {"written_at": "2026-12-27T00:00:00Z", "revision": "abc"}
    assert formats.validate("manifest", data) == []


def test_req242_a_note_missing_a_required_key_or_with_a_wrong_status_is_refused():
    assert formats.validate("note", good_note()) == []
    for key in ("title", "about", "body", "basis", "status"):
        broken = good_note()
        del broken[key]
        assert formats.validate("note", broken), key
    for status in ("old", "", None):
        broken = good_note()
        broken["status"] = status
        errors = formats.validate("note", broken)
        assert [error.at for error in errors] == ["status"], status


# the shape checks the brief and the design name

def test_req242_an_unknown_key_is_named_by_the_key_itself_at_top_level_and_inside_protection():
    data = example_manifest()
    data["x"] = 1
    data["protection"]["y"] = 2
    assert sorted(error.at for error in formats.validate("manifest", data)) == ["protection.y", "x"]


def test_req242_extra_is_free_and_a_defect_with_a_bad_basis_is_located_by_path():
    data = example_manifest()
    data["extra"] = {"anything": [1, {"a": None}]}
    assert formats.validate("manifest", data) == []
    data["suspected_defects"][0]["basis"] = "hunch"
    assert [error.at for error in formats.validate("manifest", data)] == ["suspected_defects[0].basis"]


def test_req242_a_target_needs_an_endpoint_or_a_behavior_that_is_not_null():
    data = example_manifest()
    data["targets"][0] = {"endpoint": None, "tests": [], "status": "active"}
    assert [error.at for error in formats.validate("manifest", data)] == ["targets[0]"]


def test_req242_a_value_that_is_not_an_object_is_one_error_at_the_top():
    errors = formats.validate("manifest", [])
    assert len(errors) == 1 and errors[0].at == ""


def test_req242_the_run_schema_takes_what_close_writes_and_keys_others_add():
    record = {"format": "bbtg.run", "format_version": 1, "decisions_format": {"name": "bbtg.decisions", "version": 1},
              "run_id": "r1", "request": "q", "stop_reason": "done", "added_by_someone": True}
    assert formats.validate("run", record) == []
    del record["decisions_format"]
    assert formats.validate("run", record)


def test_req242_stamp_overwrites_what_the_agent_wrote_and_leaves_the_input_alone():
    data = example_manifest()
    data["written_by"] = {"run_id": "forged", "agent_id": "forged"}
    stamped = formats.stamp("manifest", data, "run-1", "main", "2026-12-27T00:00:00Z")
    assert stamped["written_by"] == {"run_id": "run-1", "agent_id": "main"}
    assert stamped["written_at"] == "2026-12-27T00:00:00Z"
    assert data["written_by"]["run_id"] == "forged" and "written_at" not in data
    assert formats.validate("manifest", stamped) == []


# REQ-189

def test_req189_a_v0_manifest_is_read_as_version_1_with_named_keys_in_place_and_unknown_keys_in_extra():
    original = v0_manifest()
    original["mood"] = "calm"
    got = formats.read("manifest", json.dumps(original))
    assert (got.name, got.version, got.read_as) == ("bbtg.manifest", 0, 1)
    assert got.text is None and not got.incomplete and not got.newer_than_known and got.errors == []
    assert got.data["targets"] == original["targets"]
    assert got.data["protection"] == original["protection"]
    assert got.data["extra"] == {"mood": "calm"}
    assert got.data["format"] == "bbtg.manifest" and got.data["format_version"] == 1


def test_req189_a_value_of_the_wrong_type_is_kept_verbatim_in_extra_unreadable():
    original = v0_manifest()
    original["how_to_run"] = ["docker", "compose"]
    got = formats.read("manifest", json.dumps(original))
    assert "how_to_run" not in got.data
    assert got.data["extra"]["unreadable"] == {"how_to_run": ["docker", "compose"]}
    assert not got.incomplete


def test_req189_an_existing_extra_key_moves_to_extra_extra():
    original = v0_manifest()
    original["extra"] = {"keep": 1}
    got = formats.read("manifest", json.dumps(original))
    assert got.data["extra"] == {"extra": {"keep": 1}}


def test_req189_a_v0_without_protection_is_incomplete_and_protection_is_not_invented():
    original = v0_manifest()
    del original["protection"]
    got = formats.read("manifest", json.dumps(original))
    assert got.incomplete is True
    assert "protection" not in got.data


def test_req189_reading_does_not_change_the_stored_text_or_alias_it():
    raw = json.dumps(v0_manifest())
    before = copy.deepcopy(raw)
    first = formats.read("manifest", raw)
    first.data["targets"].append("changed")
    assert raw == before
    assert formats.read("manifest", raw).data["targets"] == v0_manifest()["targets"]


# REQ-190 (reading side)

def test_req190_a_newer_version_is_handed_over_as_text_without_data():
    raw = json.dumps({**example_manifest(), "format_version": 2})
    got = formats.read("manifest", raw)
    assert got.data is None and got.text == raw
    assert got.newer_than_known is True and got.version == 2 and got.name == "bbtg.manifest"


# REQ-191

def test_req191_a_manifest_that_is_not_json_is_read_as_text_with_errors():
    for raw in ("", "{\"format\": \"bbtg.manifest\", ", "[]"):
        got = formats.read("manifest", raw)
        assert got.data is None and got.text == raw and got.errors


def test_req191_a_known_version_that_breaks_the_schema_is_read_as_text_with_the_places():
    data = example_manifest()
    data["suspected_defects"][0]["basis"] = "hunch"
    raw = json.dumps(data)
    got = formats.read("manifest", raw)
    assert got.data is None and got.text == raw
    assert [error.at for error in got.errors] == ["suspected_defects[0].basis"]
    assert (got.name, got.version, got.read_as) == ("bbtg.manifest", 1, 1)


def test_req191_a_good_v1_manifest_is_read_as_data_unchanged():
    got = formats.read("manifest", json.dumps(example_manifest()))
    assert got.data == example_manifest() and got.text is None and got.errors == []
    assert (got.version, got.read_as) == (1, 1)


def test_req191_a_wrong_format_name_is_read_as_text_with_an_error():
    raw = json.dumps({**example_manifest(), "format": "bbtg.note"})
    got = formats.read("manifest", raw)
    assert got.data is None and got.text == raw and got.errors


def test_the_current_versions_and_agent_kinds_are_the_agreed_ones():
    assert formats.CURRENT == {"manifest": ("bbtg.manifest", 1), "note": ("bbtg.note", 1),
                               "run": ("bbtg.run", 1), "decisions": ("bbtg.decisions", 1)}
    assert formats.AGENT_KINDS == ("manifest", "note")


def test_req181_schema_of_gives_a_copy_of_the_current_schema_of_an_agent_kind_and_refuses_other_kinds():
    first = formats.schema_of("manifest")
    first["required"].append("changed")

    assert formats.schema_of("manifest") == json.loads((FORMATS_DIR / "bbtg.manifest.v1.json").read_text("utf-8"))
    assert formats.schema_of("note")["$schema"] == DRAFT_2020_12
    for kind in ("run", "decisions", "nope"):
        with pytest.raises((KeyError, ValueError)):
            formats.schema_of(kind)
