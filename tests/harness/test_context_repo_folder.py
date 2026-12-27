import hashlib
import json
import subprocess
import sys

import pytest

from harness.context_store import formats, registry
from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters.repo_folder import RepoFolderAdapter
from harness.context_store.locks import LockBusy, store_lock

MANIFEST = json.dumps({"format": "bbtg.manifest", "version": 1, "written_at": "2026-12-27T10:00:00Z"})


def make_adapter(tmp_path):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    config = StoreConfig(name="traces", kind="repo_folder", version=None, access="read_write", options={},
                         service=None)
    return RepoFolderAdapter(config, StoreRuntime(workdir=work, state_dir=tmp_path / "state", run_id="r1")), work


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_req197_repo_folder_is_found_by_the_registry():
    assert registry.adapters()[("repo_folder", "-")] is RepoFolderAdapter


def test_req196_describe_names_kinds_and_write_formats(tmp_path):
    adapter, _ = make_adapter(tmp_path)
    described = adapter.describe()
    assert described.item_kinds == ["manifest", "note", "run", "decisions", "document"]
    assert described.write_formats == [{"kind": kind, "name": formats.CURRENT[kind][0],
                                        "version": formats.CURRENT[kind][1]} for kind in formats.AGENT_KINDS]
    assert "notes/*.json" in described.query_help


def test_req196_read_gives_revision_author_none_and_written_at(tmp_path):
    adapter, work = make_adapter(tmp_path)
    (work / ".bbtg").mkdir()
    (work / ".bbtg/manifest.json").write_text(MANIFEST, encoding="utf-8")
    item = adapter.read("manifest.json")
    assert (item.kind, item.author, item.written_at) == ("manifest", None, "2026-12-27T10:00:00Z")
    assert item.revision == sha(MANIFEST) and item.raw == MANIFEST


@pytest.mark.parametrize("item_id,kind", [("manifest.json", "manifest"), ("notes/a.json", "note"),
                                          ("runs/r.json", "run"), ("decisions/r.jsonl", "decisions"),
                                          ("other/readme.md", "document"), ("notes/a.md", "document")])
def test_req196_kind_comes_from_the_place(tmp_path, item_id, kind):
    adapter, work = make_adapter(tmp_path)
    target = work / ".bbtg" / item_id
    target.parent.mkdir(parents=True)
    target.write_text("not json at all", encoding="utf-8")
    item = adapter.read(item_id)
    assert item.kind == kind and item.written_at is None


def test_req196_list_gives_regular_files_without_links_and_filters_by_glob(tmp_path):
    adapter, work = make_adapter(tmp_path)
    base = work / ".bbtg"
    (base / "notes").mkdir(parents=True)
    (base / "notes/a.json").write_text("{}")
    (base / "manifest.json").write_text(MANIFEST)
    (base / "notes/link.json").symlink_to(base / "manifest.json")
    (base / "linked").symlink_to(tmp_path, target_is_directory=True)
    assert sorted(item.id for item in adapter.list(None)) == ["manifest.json", "notes/a.json"]
    assert [item.id for item in adapter.list("notes/*.json")] == ["notes/a.json"]
    assert {item.id: item.kind for item in adapter.list(None)}["manifest.json"] == "manifest"


def test_req195_write_is_refused_when_notes_is_a_link(tmp_path):
    adapter, work = make_adapter(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (work / ".bbtg").mkdir()
    (work / ".bbtg/notes").symlink_to(outside, target_is_directory=True)
    with pytest.raises(PermissionError):
        adapter.write("notes/x.json", "{}", None)
    assert list(outside.iterdir()) == []


def test_req196_without_a_traces_folder_list_is_empty_read_fails_write_creates(tmp_path):
    adapter, work = make_adapter(tmp_path)
    assert adapter.list(None) == []
    assert adapter.baseline("manifest.json") is None
    with pytest.raises(FileNotFoundError):
        adapter.read("manifest.json")
    result = adapter.write("manifest.json", MANIFEST, "absent")
    assert result.written and result.revision == sha(MANIFEST) and not result.conflict
    assert (work / ".bbtg/manifest.json").read_text(encoding="utf-8") == MANIFEST


def test_req196_names_with_korean_and_spaces(tmp_path):
    adapter, work = make_adapter(tmp_path)
    text = json.dumps({"제목": "한글 내용"}, ensure_ascii=False)
    result = adapter.write("notes/주문 서비스 메모.json", text, "absent")
    assert result.written and result.id == "notes/주문 서비스 메모.json"
    assert adapter.read("notes/주문 서비스 메모.json").raw == text
    assert [item.id for item in adapter.list("notes/*.json")] == ["notes/주문 서비스 메모.json"]


def test_req194_write_conflicts_when_the_current_revision_differs(tmp_path):
    adapter, _ = make_adapter(tmp_path)
    first = adapter.write("manifest.json", MANIFEST, "absent")
    assert adapter.write("manifest.json", "{}", "absent").conflict
    stale = adapter.write("manifest.json", "{}", "0" * 64)
    assert stale.conflict and not stale.written and stale.current.revision == first.revision
    assert adapter.read("manifest.json").raw == MANIFEST
    fresh = adapter.write("manifest.json", '{"a": 1}', first.revision)
    assert fresh.written and fresh.revision == sha('{"a": 1}')


def test_req195_a_bad_id_is_refused(tmp_path):
    adapter, _ = make_adapter(tmp_path)
    for bad in ["/etc/passwd", "../x", "a//b", ".git/config"]:
        with pytest.raises(ValueError):
            adapter.read(bad)
        with pytest.raises(ValueError):
            adapter.write(bad, "{}", None)


HOLDER = """
import fcntl, sys
handle = open(sys.argv[1], "a")
fcntl.flock(handle, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.readline()
"""


def test_req194_lock_busy_after_the_wait_while_another_process_holds_it(tmp_path):
    state = tmp_path / "state"
    lock_file = state / "context/locks/traces.lock"
    lock_file.parent.mkdir(parents=True)
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(lock_file)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(LockBusy):
            with store_lock(state, "traces", wait_s=1):
                pytest.fail("the lock must not be taken")
    finally:
        holder.kill()
        holder.wait()
    with store_lock(state, "traces", wait_s=1):
        pass


def test_req194_lock_is_released_on_exit_and_on_error(tmp_path):
    with pytest.raises(RuntimeError):
        with store_lock(tmp_path, "s", wait_s=1):
            raise RuntimeError("inside")
    with store_lock(tmp_path, "s", wait_s=1):
        pass
