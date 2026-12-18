"""CAS file store on git refs (Task 4).

A RefStore keeps a set of files in the tree of one ref on a remote. Writes
build a commit on top of the commit that was read and push it with
--force-with-lease, so a concurrent writer is never overwritten: the loser
gets False (commit_and_push) or re-reads and retries (update).
"""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

import pytest

from agentic_bbtg.gitstore import RefConflictError, RefStore, Snapshot

REF = "refs/heads/agentic-bbtg/records"


def _store(remote: str, tmp_path: Path, name: str, ref: str = REF, **kw) -> RefStore:
    return RefStore(remote, ref, tmp_path / f"work-{name}", **kw)


def _remote_sha(remote: str, ref: str) -> str | None:
    out = subprocess.run(["git", "ls-remote", remote, ref], capture_output=True,
                         check=True, text=True).stdout.split()
    return out[0] if out else None


def test_read_missing_ref_is_empty(bare_remote, tmp_path):
    assert _store(bare_remote, tmp_path, "a").read() == Snapshot(None, {})


def test_write_then_read(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path, "a")
    assert store.commit_and_push(None, {"ledger.json": b"{}\n"}, "first") is True
    snap = _store(bare_remote, tmp_path, "b").read()
    assert snap.files == {"ledger.json": b"{}\n"}
    assert snap.sha == _remote_sha(bare_remote, REF)


def test_nested_paths_kept(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path, "a")
    deep = "decisions/2026-12-18/r1-001-generate.md"
    store.commit_and_push(None, {deep: b"---\nkind: generate\n---\n", "index.json": b"[]"}, "m")
    snap = store.read()
    store.commit_and_push(snap.sha, {"decisions/2026-12-18/r1-002-skip.md": b"x"}, "m2")
    files = _store(bare_remote, tmp_path, "b").read().files
    assert files == {deep: b"---\nkind: generate\n---\n", "index.json": b"[]",
                     "decisions/2026-12-18/r1-002-skip.md": b"x"}
    tree = subprocess.run(["git", "-C", bare_remote, "ls-tree", REF], capture_output=True,
                          check=True, text=True).stdout
    assert "tree" in tree and "\tdecisions\n" in tree


def test_delete_file(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path, "a")
    store.commit_and_push(None, {"a/x.md": b"1", "a/y.md": b"2", "b.md": b"3"}, "m")
    snap = store.read()
    assert store.commit_and_push(snap.sha, {"a/x.md": None, "a/y.md": None, "nope": None}, "rm")
    assert store.read().files == {"b.md": b"3"}


def test_lost_race_returns_false_and_keeps_remote(bare_remote, tmp_path):
    a = _store(bare_remote, tmp_path, "a")
    b = _store(bare_remote, tmp_path, "b")
    a.commit_and_push(None, {"ledger.json": b"0"}, "init")
    seen_a, seen_b = a.read(), b.read()
    assert b.commit_and_push(seen_b.sha, {"ledger.json": b"b"}, "b wins") is True
    winner = _remote_sha(bare_remote, REF)
    assert a.commit_and_push(seen_a.sha, {"ledger.json": b"a"}, "a loses") is False
    assert _remote_sha(bare_remote, REF) == winner
    assert a.read().files == {"ledger.json": b"b"}


def test_first_push_loses_when_ref_appeared(bare_remote, tmp_path):
    a = _store(bare_remote, tmp_path, "a")
    b = _store(bare_remote, tmp_path, "b")
    assert a.read().sha is None
    assert b.commit_and_push(None, {"f": b"b"}, "b") is True
    assert a.commit_and_push(None, {"f": b"a"}, "a") is False
    assert a.read().files == {"f": b"b"}


def test_update_retries_after_conflict_and_keeps_both(bare_remote, tmp_path):
    a = _store(bare_remote, tmp_path, "a", jitter_ms=1)
    b = _store(bare_remote, tmp_path, "b")
    calls = []

    def add_a(snap: Snapshot):
        calls.append(snap.sha)
        if len(calls) == 1:  # another writer pushes between our read and our push
            b.commit_and_push(snap.sha, {"b.txt": b"b"}, "b")
        return {"a.txt": b"a"}

    result = a.update(add_a, retries=3)
    assert len(calls) == 2
    assert result.files == {"a.txt": b"a", "b.txt": b"b"}
    assert result.sha == _remote_sha(bare_remote, REF)
    assert _store(bare_remote, tmp_path, "c").read().files == {"a.txt": b"a", "b.txt": b"b"}


def test_update_none_is_noop(bare_remote, tmp_path):
    a = _store(bare_remote, tmp_path, "a")
    a.commit_and_push(None, {"f": b"1"}, "m")
    before = _remote_sha(bare_remote, REF)
    assert a.update(lambda snap: None, retries=1).files == {"f": b"1"}
    assert _remote_sha(bare_remote, REF) == before


def test_update_raises_when_retries_run_out(bare_remote, tmp_path):
    a = _store(bare_remote, tmp_path, "a", jitter_ms=1)
    b = _store(bare_remote, tmp_path, "b")
    n = []

    def always_beaten(snap: Snapshot):
        n.append(1)
        b.commit_and_push(snap.sha, {"b": str(len(n)).encode()}, "b")
        return {"a": b"a"}

    with pytest.raises(RefConflictError):
        a.update(always_beaten, retries=2)
    assert len(n) == 3  # first try + 2 retries
    assert "a" not in a.read().files


def test_concurrent_updates_lose_nothing(bare_remote, tmp_path):
    workers, per_worker = 4, 5
    errors = []

    def work(w: int):
        store = _store(bare_remote, tmp_path, f"w{w}", jitter_ms=20)
        try:
            for n in range(per_worker):
                store.update(lambda snap, w=w, n=n: {f"runs/w{w}/{n}.json": b"1"}, retries=30)
        except Exception as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(w,)) for w in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    files = _store(bare_remote, tmp_path, "check").read().files
    assert len(files) == workers * per_worker


def test_short_ref_name_means_branch(bare_remote, tmp_path):
    store = RefStore(bare_remote, "agentic-bbtg/ledger", tmp_path / "w")
    store.commit_and_push(None, {"ledger.json": b"{}"}, "m")
    assert _remote_sha(bare_remote, "refs/heads/agentic-bbtg/ledger") is not None


def test_list_and_delete_refs(bare_remote, tmp_path):
    for run in ("r1", "r2"):
        _store(bare_remote, tmp_path, run, ref=f"agentic-bbtg/ledger-runs/{run}").commit_and_push(
            None, {"ledger.json": run.encode()}, run)
    _store(bare_remote, tmp_path, "other", ref="agentic-bbtg/ledger").commit_and_push(
        None, {"ledger.json": b"{}"}, "m")
    store = _store(bare_remote, tmp_path, "x")
    refs = store.list_refs("agentic-bbtg/ledger-runs/")
    assert set(refs) == {"refs/heads/agentic-bbtg/ledger-runs/r1",
                         "refs/heads/agentic-bbtg/ledger-runs/r2"}
    assert refs["refs/heads/agentic-bbtg/ledger-runs/r1"] == _remote_sha(
        bare_remote, "refs/heads/agentic-bbtg/ledger-runs/r1")
    store.delete_ref("agentic-bbtg/ledger-runs/r1")
    store.delete_ref("agentic-bbtg/ledger-runs/r1")  # deleting a missing ref is a no-op
    assert set(store.list_refs("agentic-bbtg/ledger-runs/")) == {
        "refs/heads/agentic-bbtg/ledger-runs/r2"}


@pytest.mark.parametrize("bad", ["", "/abs", "a/../b", "a//b", "./a", "a/", ".git/x"])
def test_bad_paths_rejected(bare_remote, tmp_path, bad):
    with pytest.raises(ValueError):
        _store(bare_remote, tmp_path, "a").commit_and_push(None, {bad: b"x"}, "m")
    assert _remote_sha(bare_remote, REF) is None


def test_file_dir_clash_rejected(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path, "a")
    store.commit_and_push(None, {"a": b"file"}, "m")
    with pytest.raises(ValueError):
        store.commit_and_push(store.read().sha, {"a/b": b"x"}, "m")


def test_unreachable_remote_raises(tmp_path):
    from agentic_bbtg.gitstore import GitStoreError
    store = RefStore(str(tmp_path / "missing.git"), REF, tmp_path / "w")
    with pytest.raises(GitStoreError):
        store.read()
    with pytest.raises(GitStoreError):
        store.commit_and_push(None, {"f": b"x"}, "m")


def test_author_does_not_need_global_git_config(bare_remote, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_AUTHOR_NAME", raising=False)
    monkeypatch.delenv("GIT_COMMITTER_EMAIL", raising=False)
    store = _store(bare_remote, tmp_path, "a")
    assert store.commit_and_push(None, {"f": b"x"}, "m")
    author = subprocess.run(["git", "-C", bare_remote, "log", "-1", "--format=%an <%ae>", REF],
                            capture_output=True, check=True, text=True).stdout.strip()
    assert author == "agentic-bbtg <bbtg@localhost>"
