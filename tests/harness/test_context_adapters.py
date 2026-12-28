import dataclasses
import importlib
import sys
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
    table = registry.adapters([folder])
    assert {key for key in table if key[0] == "fake_ro"} == {("fake_ro", "1"), ("fake_ro", "2")}
    adapter = table[("fake_ro", "2")](make_config(version="2"), make_runtime(tmp_path))
    assert adapter.describe().query_help == "fake 2"
    assert adapter.read("a").raw == "x"


def test_req197_pick_uses_the_version_named_and_leaves_detect_out(tmp_path, monkeypatch):
    folder = fake_adapter_module(tmp_path, versions=("1", "2"), detect=False)
    picked = registry.pick(make_config(version="1"), make_runtime(tmp_path), [folder])
    assert picked.describe().query_help == "fake 1"


def test_req197_pick_without_a_version_takes_the_one_that_detects(tmp_path, monkeypatch):
    folder = fake_adapter_module(tmp_path, versions=("1", "2"), detect={"1": False, "2": True})
    picked = registry.pick(make_config(), make_runtime(tmp_path), [folder])
    assert picked.describe().query_help == "fake 2"


@pytest.mark.parametrize("detect", [True, False])
def test_req197_pick_with_no_or_several_detecting_names_the_supported_versions(tmp_path, monkeypatch, detect):
    folder = fake_adapter_module(tmp_path, versions=("1", "2"), detect=detect)
    with pytest.raises(LookupError) as raised:
        registry.pick(make_config(), make_runtime(tmp_path), [folder])
    assert "['1', '2']" in str(raised.value)


def test_req197_pick_of_a_version_that_does_not_exist_names_the_supported_ones(tmp_path, monkeypatch):
    with pytest.raises(LookupError) as raised:
        registry.pick(make_config(version="9"), make_runtime(tmp_path),
                      [fake_adapter_module(tmp_path, versions=("1", "2"))])
    assert "['1', '2']" in str(raised.value)


def test_req197_pick_of_an_unknown_kind_is_a_lookup_error(tmp_path):
    with pytest.raises(LookupError):
        registry.pick(make_config(kind="nothing_like_it"), make_runtime(tmp_path))


def test_req197_two_adapters_for_one_kind_and_version_stop_the_start(tmp_path):
    first = fake_adapter_module(tmp_path, kind="fake_rw", versions=("1",), module_name="first")
    second = fake_adapter_module(tmp_path, kind="fake_rw", versions=("1",), module_name="second")
    with pytest.raises(ValueError, match="fake_rw"):
        registry.adapters([first, second])


def test_req197_a_relative_adapter_path_is_refused(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        registry.adapters([Path("relative/folder")])
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", "relative/folder")   # the registry does not read it
    assert ("fake_ro", "1") not in registry.adapters()


def test_req197_the_registry_never_reads_the_environment(tmp_path, monkeypatch):
    one = fake_adapter_module(tmp_path, kind="fake_ro", versions=("1",))
    two = fake_adapter_module(tmp_path, kind="fake_shared", versions=("1",), shared=True)
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", str(one))
    assert "fake_ro" not in registry.kinds()
    assert {"fake_ro", "fake_shared"} <= registry.kinds([one, two])


def test_req197_the_schema_of_an_adapter_names_its_own_keys(tmp_path, monkeypatch):
    folder = fake_adapter_module(tmp_path)
    assert "answer_authors" in registry.config_schema("fake_ro", [folder])["properties"]
    with pytest.raises(LookupError):
        registry.config_schema("nothing_like_it", [folder])


def test_req197_a_fake_writable_adapter_keeps_its_items_in_a_file(tmp_path):
    folder = fake_adapter_module(tmp_path, kind="fake_rw", versions=("1",), writable=True)
    cls = registry.adapters([folder])[("fake_rw", "1")]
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
    cls = registry.adapters([folder])[("fake_ro", "1")]
    item = cls(make_config(), make_runtime(tmp_path)).read("i")
    assert isinstance(item, Item)
    assert (item.links, item.format_name, item.format_version) == ([{"rel": "parent", "id": "p"}], "tracker", "3")
    with pytest.raises(FileNotFoundError):
        cls(make_config(), make_runtime(tmp_path)).read("missing")


def test_req197_a_fake_can_raise_what_a_test_asks_for(tmp_path):
    folder = fake_adapter_module(tmp_path, raises={"read": ("ConnectionError", "no route")})
    cls = registry.adapters([folder])[("fake_ro", "1")]
    with pytest.raises(ConnectionError, match="no route"):
        cls(make_config(), make_runtime(tmp_path)).read("x")


ADAPTER_IN_A_SUBMODULE = '''
from .inner.words import WORD


class PackageAdapter:
    kind = "fake_package"
    versions = ("1",)
    writable = False
    shared = False
    secret_options = ()
    config_schema = {"type": "object"}
    adapter_version = "0"
    word = WORD

    @staticmethod
    def late():
        from . import late
        return late.WORD
'''


def adapter_package(folder: Path, name: str, *, init: str = "from .impl import PackageAdapter\n",
                    word: str = "inner") -> Path:
    package = folder / name
    (package / "inner").mkdir(parents=True)
    (package / "__init__.py").write_text(init, encoding="utf-8")
    (package / "impl.py").write_text(ADAPTER_IN_A_SUBMODULE, encoding="utf-8")
    (package / "late.py").write_text(f"WORD = 'late {word}'\n", encoding="utf-8")
    (package / "inner" / "__init__.py").write_text("", encoding="utf-8")
    (package / "inner" / "words.py").write_text(f"WORD = {word!r}\n", encoding="utf-8")
    return folder


@pytest.mark.parametrize("init", ["from .impl import PackageAdapter\n", ADAPTER_IN_A_SUBMODULE])
def test_req197_a_package_adapter_that_imports_its_own_submodules_is_loaded(tmp_path, init):
    folder = adapter_package(tmp_path / "adapters", "mypkg", init=init)
    cls = registry.adapters([folder])[("fake_package", "1")]
    assert (cls.word, cls.late()) == ("inner", "late inner")
    assert registry.adapters([folder])[("fake_package", "1")].word == "inner"   # loaded again, as every call does


def test_req197_a_package_adapter_neither_hides_nor_is_hidden_by_a_module_of_the_same_name(tmp_path):
    import json
    folder = adapter_package(tmp_path / "adapters", "json")
    cls = registry.adapters([folder])[("fake_package", "1")]
    assert cls.word == "inner" and cls.late() == "late inner"
    assert sys.modules["json"] is json and importlib.import_module("json") is json
    assert "json.impl" not in sys.modules


def test_req197_packages_of_one_name_in_two_folders_do_not_mix(tmp_path):
    words = [registry.adapters([adapter_package(tmp_path / part, "mypkg", word=part)])[("fake_package", "1")]
             for part in ("one", "two")]
    assert [(cls.word, cls.late()) for cls in words] == [("one", "late one"), ("two", "late two")]


def test_req197_a_package_adapter_that_fails_leaves_no_module_and_can_be_loaded_once_repaired(tmp_path):
    folder = adapter_package(tmp_path / "adapters", "mypkg",
                             init="from .impl import PackageAdapter\nraise RuntimeError('broken')\n")
    with pytest.raises(RuntimeError, match="broken"):
        registry.adapters([folder])
    assert not [name for name, module in list(sys.modules.items())
                if str(folder) in str(getattr(module, "__file__", None))]
    (folder / "mypkg" / "__init__.py").write_text("from .impl import PackageAdapter\n", encoding="utf-8")
    assert registry.adapters([folder])[("fake_package", "1")].word == "inner"


def test_req197_an_adapter_module_may_hold_a_dataclass_with_postponed_annotations(tmp_path):
    folder = fake_adapter_module(tmp_path)
    source = folder / "fake_ro.py"
    source.write_text("from __future__ import annotations\nfrom dataclasses import dataclass as _dataclass\n"
                      "from typing import ClassVar\n\n\n@_dataclass\nclass Row:\n    a: int\n    b: ClassVar[int] = 1\n\n\n"
                      + source.read_text(encoding="utf-8"), encoding="utf-8")
    assert ("fake_ro", "1") in registry.adapters([folder])


def test_req197_a_file_that_vanishes_while_a_package_is_checked_does_not_stop_the_load(tmp_path, monkeypatch):
    # another process writing its bytecode: the temporary file is listed, then renamed away before it is looked at
    package = tmp_path / "vanishing"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    real = registry.os.listdir
    monkeypatch.setattr(registry.os, "listdir",
                        lambda path: real(path) + (["gone.pyc.4242"] if str(path) == str(package) else []))
    assert [spec.name for spec in registry.checked_specs(tmp_path)] == ["vanishing"]
    (package / "linked.py").symlink_to(package / "__init__.py")   # what is there is still refused
    with pytest.raises(ValueError, match="is a link"):
        registry.checked_specs(tmp_path)
