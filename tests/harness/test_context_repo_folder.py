import hashlib
import json
import subprocess
import sys
import time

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
    assert adapter.baseline("manifest.json") == "absent"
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
        started = time.monotonic()
        with pytest.raises(LockBusy):
            with store_lock(state, "traces", wait_s=1):
                pytest.fail("the lock must not be taken")
        assert time.monotonic() - started >= 1
    finally:
        holder.kill()
        holder.wait()
        holder.stdin.close()
        holder.stdout.close()
    with store_lock(state, "traces", wait_s=1):
        pass


def test_req194_lock_is_released_on_exit_and_on_error(tmp_path):
    with pytest.raises(RuntimeError):
        with store_lock(tmp_path, "s", wait_s=1):
            raise RuntimeError("inside")
    with store_lock(tmp_path, "s", wait_s=1):
        pass


def _seed(work, ids):
    for item_id in ids:
        target = work / ".bbtg" / item_id
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}", encoding="utf-8")


def test_req196_list_skips_temporary_files_and_git_folders(tmp_path):
    adapter, work = make_adapter(tmp_path)
    _seed(work, ["notes/a.json", "notes/.a.json.0123456789abcdef.tmp", ".GIT/config", "x/.git /y.json",
                 "notes/.hidden.json"])
    assert sorted(item.id for item in adapter.list(None)) == ["notes/.hidden.json", "notes/a.json"]


def test_req196_everything_list_shows_can_be_read(tmp_path):
    adapter, work = make_adapter(tmp_path)
    _seed(work, ["notes/a.json", "a\\b.json", "ok/b.md", ".git/HEAD"])
    for item in adapter.list(None):
        assert adapter.read(item.id).id == item.id


@pytest.mark.parametrize("query,expected", [
    ("notes/*.json", ["notes/a.json"]),
    ("notes/**", ["notes/a.json", "notes/sub/deep.json"]),
    ("**/*.json", ["manifest.json", "notes/a.json", "notes/sub/deep.json"]),
    ("*.json", ["manifest.json"]),
    ("notes/?.json", ["notes/a.json"]),
])
def test_req196_glob_stars_stay_inside_one_folder_and_double_star_crosses(tmp_path, query, expected):
    adapter, work = make_adapter(tmp_path)
    _seed(work, ["manifest.json", "notes/a.json", "notes/sub/deep.json"])
    assert sorted(item.id for item in adapter.list(query)) == expected


def test_req196_query_help_tells_the_glob_rules(tmp_path):
    adapter, _ = make_adapter(tmp_path)
    assert "**" in adapter.describe().query_help


def test_req194_revision_covers_the_whole_file_not_the_truncated_read(tmp_path):
    from harness.context_store.limits import READ_LIMIT
    adapter, work = make_adapter(tmp_path)
    (work / ".bbtg").mkdir()
    target = work / ".bbtg/documents.md"
    head = b"a" * ((READ_LIMIT + 1) * 4 + 10)
    target.write_bytes(head + b"X")
    first = adapter.read("documents.md").revision
    target.write_bytes(head + b"Y")
    second = adapter.read("documents.md").revision
    assert first == hashlib.sha256(head + b"X").hexdigest() and second != first


def test_req194_revision_of_invalid_utf8_is_the_hash_of_its_bytes(tmp_path):
    adapter, work = make_adapter(tmp_path)
    (work / ".bbtg").mkdir()
    (work / ".bbtg/raw.bin").write_bytes(b"\xff\xfe")
    assert adapter.read("raw.bin").revision == hashlib.sha256(b"\xff\xfe").hexdigest()
    (work / ".bbtg/raw.bin").write_bytes(b"\xfe\xff")
    assert adapter.read("raw.bin").revision == hashlib.sha256(b"\xfe\xff").hexdigest()


def test_req195_lock_file_that_is_a_link_is_refused(tmp_path):
    outside = tmp_path / "outside.lock"
    outside.write_text("")
    locks = tmp_path / "state/context/locks"
    locks.mkdir(parents=True)
    (locks / "s.lock").symlink_to(outside)
    with pytest.raises(OSError):
        with store_lock(tmp_path / "state", "s", wait_s=1):
            pytest.fail("must not lock through a link")


def test_req194_read_takes_text_and_revision_from_one_open(tmp_path, monkeypatch):
    from harness import safe_fs
    adapter, work = make_adapter(tmp_path)
    (work / ".bbtg").mkdir()
    (work / ".bbtg/d.md").write_bytes(b"hello")
    adapter.baseline("d.md")   # the run's snapshot of what it first saw is taken on the first touch, apart from read

    def fail(*args, **kwargs):
        raise AssertionError("a second open")

    monkeypatch.setattr(safe_fs, "read_text", fail)
    monkeypatch.setattr(safe_fs, "sha256_of", fail)
    item = adapter.read("d.md")
    assert item.raw == "hello" and item.revision == hashlib.sha256(b"hello").hexdigest()


def test_req194_read_of_a_file_over_the_hash_cap_fails_and_list_does_not_hash(tmp_path, monkeypatch):
    from harness import safe_fs
    from harness.context_store.adapters import repo_folder
    adapter, work = make_adapter(tmp_path)
    (work / ".bbtg").mkdir()
    (work / ".bbtg/big.md").write_bytes(b"x" * 50)
    monkeypatch.setattr(repo_folder, "_MAX_HASH_BYTES", 10)
    with pytest.raises(ValueError) as raised:
        adapter.read("big.md")
    assert "big.md" in str(raised.value)

    def fail(*args, **kwargs):
        raise AssertionError("list hashed")

    monkeypatch.setattr(safe_fs, "read_text_and_digest", fail)
    monkeypatch.setattr(safe_fs, "sha256_of", fail)
    assert [item.id for item in adapter.list(None)] == ["big.md"]


def test_req196_stacked_double_stars_match_in_bounded_time(tmp_path):
    adapter, work = make_adapter(tmp_path)
    deep = "/".join(f"d{number}" for number in range(30)) + "/x.json"
    _seed(work, [deep])
    started = time.monotonic()
    assert [item.id for item in adapter.list("**/" * 30 + "y.json")] == []
    assert [item.id for item in adapter.list("**/" * 30 + "x.json")] == [deep]
    assert time.monotonic() - started < 1


@pytest.mark.parametrize("query", ["a" * 1001, "/".join(["a"] * 65)])
def test_req196_an_over_long_query_is_a_value_error(tmp_path, query):
    adapter, work = make_adapter(tmp_path)
    _seed(work, ["a.json"])
    with pytest.raises(ValueError):
        adapter.list(query)


# --- what the run first saw (design 4.6) -------------------------------------------------------------------------------

def _snapshot(tmp_path):
    return json.loads((tmp_path / "state/context/traces.first.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("touch", ["list", "read", "write", "baseline"])
def test_req193_the_first_touch_keeps_what_the_run_first_saw_once(tmp_path, touch):
    adapter, work = make_adapter(tmp_path)
    (work / ".bbtg/notes").mkdir(parents=True)
    (work / ".bbtg/manifest.json").write_text(MANIFEST, encoding="utf-8")
    (work / ".bbtg/notes/a.json").write_text("{}", encoding="utf-8")
    if touch == "list":
        adapter.list(None)
    elif touch == "read":
        adapter.read("manifest.json")
    elif touch == "write":
        adapter.write("notes/new.json", "{}", None)
    else:
        adapter.baseline("notes/x.json")
    assert _snapshot(tmp_path) == {"manifest.json": sha(MANIFEST), "notes/a.json": sha("{}")}

    (work / ".bbtg/manifest.json").write_text("changed", encoding="utf-8")
    later, _ = make_adapter(tmp_path)   # another session of the same run
    later.list(None)
    assert _snapshot(tmp_path) == {"manifest.json": sha(MANIFEST), "notes/a.json": sha("{}")}
    assert later.baseline("manifest.json") == sha(MANIFEST) and later.baseline("notes/new.json") == "absent"


def test_req193_write_keeps_the_snapshot_before_it_writes(tmp_path):
    adapter, work = make_adapter(tmp_path)
    assert adapter.write("manifest.json", MANIFEST, None).written
    assert _snapshot(tmp_path) == {}
    assert make_adapter(tmp_path)[0].baseline("manifest.json") == "absent"


def test_req193_the_snapshot_holds_only_what_agents_write_and_does_not_hash_the_rest(tmp_path, monkeypatch):
    adapter, work = make_adapter(tmp_path)
    (work / ".bbtg/notes").mkdir(parents=True)
    (work / ".bbtg/decisions").mkdir()
    (work / ".bbtg/runs").mkdir()
    (work / ".bbtg/manifest.json").write_text(MANIFEST, encoding="utf-8")
    (work / ".bbtg/notes/a.json").write_text("{}", encoding="utf-8")
    (work / ".bbtg/decisions/x.jsonl").write_text("{}\n" * 100_000, encoding="utf-8")
    (work / ".bbtg/runs/r.json").write_text("{}", encoding="utf-8")
    (work / ".bbtg/docs.md").write_text("hi", encoding="utf-8")
    hashed = []
    from harness import safe_fs
    real = safe_fs.sha256_of
    monkeypatch.setattr(safe_fs, "sha256_of", lambda *args: hashed.append(args[1]) or real(*args))

    assert adapter.baseline("manifest.json") == sha(MANIFEST)

    assert sorted(_snapshot(tmp_path)) == ["manifest.json", "notes/a.json"]
    assert sorted(hashed) == [".bbtg/manifest.json", ".bbtg/notes/a.json"], hashed
    for other in ("decisions/x.jsonl", "runs/r.json", "docs.md"):
        assert adapter.baseline(other) is None


def test_req196_a_deeply_nested_stored_item_is_listed_and_read_with_no_written_at(tmp_path):
    adapter, work = make_adapter(tmp_path)
    (work / ".bbtg/notes").mkdir(parents=True)
    (work / ".bbtg/notes/deep.json").write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
    assert [(item.id, item.written_at) for item in adapter.list(None)] == [("notes/deep.json", None)]
    assert adapter.read("notes/deep.json").written_at is None
