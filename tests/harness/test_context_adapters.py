import dataclasses
from pathlib import Path

import pytest

from harness.context_store import registry
from harness.context_store.adapter import Item, StoreConfig, StoreRuntime
from tests.harness.context_support import fake_adapter_module


def make_config(kind="fake_ro", version=None, **options) -> StoreConfig:
    return StoreConfig(name="s", kind=kind, version=version, access="read_only", options=options, service=None)


def make_runtime(tmp_path: Path) -> StoreRuntime:
    return StoreRuntime(workdir=tmp_path / "work", state_dir=tmp_path / "state", run_id="r1")


def test_req197_the_adapter_of_the_version_named_answers(tmp_path):
    folder = fake_adapter_module(tmp_path, kind="fake_ro", versions=("1", "2"),
                                 items=[{"id": "a", "raw": "x"}])
    table = registry.adapters(extra_paths=[folder])
    assert {key for key in table if key[0] == "fake_ro"} == {("fake_ro", "1"), ("fake_ro", "2")}
    adapter = table[("fake_ro", "2")](make_config(version="2"), make_runtime(tmp_path))
    assert adapter.describe().query_help == "fake 2"
    assert adapter.read("a").raw == "x"


def test_req197_pick_uses_the_version_named_and_leaves_detect_out(tmp_path, monkeypatch):
    folder = fake_adapter_module(tmp_path, versions=("1", "2"), detect=False)
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", str(folder))
    picked = registry.pick(make_config(version="1"), make_runtime(tmp_path))
    assert picked.describe().query_help == "fake 1"


def test_req197_pick_without_a_version_takes_the_one_that_detects(tmp_path, monkeypatch):
    folder = fake_adapter_module(tmp_path, versions=("1", "2"), detect={"1": False, "2": True})
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", str(folder))
    picked = registry.pick(make_config(), make_runtime(tmp_path))
    assert picked.describe().query_help == "fake 2"


@pytest.mark.parametrize("detect", [True, False])
def test_req197_pick_with_no_or_several_detecting_names_the_supported_versions(tmp_path, monkeypatch, detect):
    folder = fake_adapter_module(tmp_path, versions=("1", "2"), detect=detect)
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", str(folder))
    with pytest.raises(LookupError) as raised:
        registry.pick(make_config(), make_runtime(tmp_path))
    assert "['1', '2']" in str(raised.value)


def test_req197_pick_of_a_version_that_does_not_exist_names_the_supported_ones(tmp_path, monkeypatch):
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", str(fake_adapter_module(tmp_path, versions=("1", "2"))))
    with pytest.raises(LookupError) as raised:
        registry.pick(make_config(version="9"), make_runtime(tmp_path))
    assert "['1', '2']" in str(raised.value)


def test_req197_pick_of_an_unknown_kind_is_a_lookup_error(tmp_path):
    with pytest.raises(LookupError):
        registry.pick(make_config(kind="nothing_like_it"), make_runtime(tmp_path))


def test_req197_two_adapters_for_one_kind_and_version_stop_the_start(tmp_path):
    first = fake_adapter_module(tmp_path, kind="fake_rw", versions=("1",), module_name="first")
    second = fake_adapter_module(tmp_path, kind="fake_rw", versions=("1",), module_name="second")
    with pytest.raises(ValueError, match="fake_rw"):
        registry.adapters(extra_paths=[first, second])


def test_req197_a_relative_adapter_path_is_refused(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        registry.adapters(extra_paths=[Path("relative/folder")])
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", "relative/folder")
    with pytest.raises(ValueError):
        registry.adapters()


def test_req197_the_paths_come_from_the_environment_split_by_pathsep(tmp_path, monkeypatch):
    import os
    one = fake_adapter_module(tmp_path, kind="fake_ro", versions=("1",))
    two = fake_adapter_module(tmp_path, kind="fake_shared", versions=("1",), shared=True)
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", os.pathsep.join([str(one), str(two)]))
    assert {"fake_ro", "fake_shared"} <= registry.kinds()
    monkeypatch.delenv("BBTG_CONTEXT_ADAPTER_PATHS")
    assert "fake_ro" not in registry.kinds()


def test_req197_the_schema_of_an_adapter_names_its_own_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", str(fake_adapter_module(tmp_path)))
    assert "answer_authors" in registry.config_schema("fake_ro")["properties"]
    with pytest.raises(LookupError):
        registry.config_schema("nothing_like_it")


def test_req197_a_fake_writable_adapter_keeps_its_items_in_a_file(tmp_path):
    folder = fake_adapter_module(tmp_path, kind="fake_rw", versions=("1",), writable=True)
    cls = registry.adapters(extra_paths=[folder])[("fake_rw", "1")]
    config = dataclasses.replace(make_config("fake_rw"), access="read_write",
                                 options={"state_file": str(tmp_path / "state.json")})
    first = cls(config, make_runtime(tmp_path))
    assert first.baseline("notes/a.json") == "absent"
    assert first.write("notes/a.json", "hello", "absent").written
    second = cls(config, make_runtime(tmp_path))   # another process would see the same
    assert second.read("notes/a.json").raw == "hello"
    assert second.baseline("notes/a.json") == "1"
    stale = second.write("notes/a.json", "again", "absent")
    assert stale.conflict and stale.current.raw == "hello"
    assert second.write("notes/a.json", "again", "1").revision == "2"


def test_req197_a_preset_item_keeps_its_links_and_format(tmp_path):
    folder = fake_adapter_module(tmp_path, items=[{"id": "i", "links": [{"rel": "parent", "id": "p"}],
                                                   "format_name": "tracker", "format_version": "3"}])
    cls = registry.adapters(extra_paths=[folder])[("fake_ro", "1")]
    item = cls(make_config(), make_runtime(tmp_path)).read("i")
    assert isinstance(item, Item)
    assert (item.links, item.format_name, item.format_version) == ([{"rel": "parent", "id": "p"}], "tracker", "3")
    with pytest.raises(FileNotFoundError):
        cls(make_config(), make_runtime(tmp_path)).read("missing")


def test_req197_a_fake_can_raise_what_a_test_asks_for(tmp_path):
    folder = fake_adapter_module(tmp_path, raises={"read": ("ConnectionError", "no route")})
    cls = registry.adapters(extra_paths=[folder])[("fake_ro", "1")]
    with pytest.raises(ConnectionError, match="no route"):
        cls(make_config(), make_runtime(tmp_path)).read("x")
