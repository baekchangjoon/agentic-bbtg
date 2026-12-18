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


# --------------------------------------------------------- review fix round 1
def _counter_fn(calls: list):
    def bump(snap: Snapshot):
        calls.append(snap.sha)
        n = int(snap.files.get("counter", b"0"))
        return {"counter": str(n + 1).encode()}
    return bump


def _push_lands_then_reports_failure(store: RefStore, monkeypatch):
    real = store._git

    def fake(*args, data=None):
        res = real(*args, data=data)
        if args[0] == "push" and res.returncode == 0:
            return subprocess.CompletedProcess(res.args, 1, b"",
                                               b"fatal: the remote end hung up unexpectedly\n")
        return res

    monkeypatch.setattr(store, "_git", fake)


def test_update_push_landed_but_reported_failure_runs_fn_once(bare_remote, tmp_path, monkeypatch):
    store = _store(bare_remote, tmp_path, "a", jitter_ms=1)
    _push_lands_then_reports_failure(store, monkeypatch)
    calls: list = []
    result = store.update(_counter_fn(calls), retries=3)
    assert len(calls) == 1
    assert result.files == {"counter": b"1"}
    assert result.sha == _remote_sha(bare_remote, REF)
    assert _store(bare_remote, tmp_path, "check").read().files == {"counter": b"1"}


def test_commit_and_push_landed_but_reported_failure_is_success(bare_remote, tmp_path, monkeypatch):
    store = _store(bare_remote, tmp_path, "a")
    store.commit_and_push(None, {"f": b"0"}, "m")
    parent = store.read().sha
    _push_lands_then_reports_failure(store, monkeypatch)
    assert store.commit_and_push(parent, {"f": b"1"}, "m2") is True
    assert _remote_sha(bare_remote, REF) != parent


def _install_hook(remote: str, message: str) -> None:
    hook = Path(remote) / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho '{message}' >&2\nexit 1\n")
    hook.chmod(0o755)


@pytest.mark.parametrize("message", ["push blocked by policy", "locked down: no writes"])
def test_remote_refusal_raises_not_retried(bare_remote, tmp_path, message):
    from agentic_bbtg.gitstore import GitStoreError
    store = _store(bare_remote, tmp_path, "a", jitter_ms=1)
    store.commit_and_push(None, {"counter": b"0"}, "m")
    _install_hook(bare_remote, message)
    with pytest.raises(GitStoreError) as info:
        store.commit_and_push(store.read().sha, {"counter": b"9"}, "m")
    assert not isinstance(info.value, RefConflictError)
    calls: list = []
    with pytest.raises(GitStoreError) as info:
        store.update(_counter_fn(calls), retries=3)
    assert not isinstance(info.value, RefConflictError)
    assert len(calls) == 1
    assert store.read().files == {"counter": b"0"}


@pytest.mark.parametrize("stderr", [
    b"error: cannot lock ref 'refs/heads/x': is at abc but expected def\n",
    b"error: failed to lock ref\n",
    b" ! [rejected]        abc -> x (stale info)\n",
    b" ! [rejected]        abc -> x (fetch first)\n",
    b" ! [remote rejected] abc -> x (incorrect old value provided)\n",
])
def test_lease_messages_count_as_lost_race(bare_remote, tmp_path, monkeypatch, stderr):
    store = _store(bare_remote, tmp_path, "a")
    store.commit_and_push(None, {"f": b"0"}, "m")
    parent = store.read().sha
    real = store._git

    def fake(*args, data=None):
        if args[0] == "push":  # refused without landing; remote still at parent
            return subprocess.CompletedProcess(["git"], 1, b"", stderr)
        return real(*args, data=data)

    monkeypatch.setattr(store, "_git", fake)
    assert store.commit_and_push(parent, {"f": b"1"}, "m2") is False
    assert _remote_sha(bare_remote, REF) == parent


@pytest.mark.parametrize("bad", [
    "a\nb", "a\tb", "x/\x01y", "a\x1fb",
    ".GIT/x", ".git./x", ".git /x", "d/.Git.. ./f", ".git", "a/.git",
])
def test_control_chars_and_dotgit_lookalikes_rejected(bare_remote, tmp_path, bad):
    with pytest.raises(ValueError):
        _store(bare_remote, tmp_path, "a").commit_and_push(None, {bad: b"x"}, "m")
    assert _remote_sha(bare_remote, REF) is None


@pytest.mark.parametrize("ok", [".gitignore", ".gitmodules", "a/.github/x.md", "git/x"])
def test_dotgit_prefixed_names_allowed(bare_remote, tmp_path, ok):
    store = _store(bare_remote, tmp_path, "a")
    assert store.commit_and_push(None, {ok: b"x"}, "m") is True
    assert store.read().files == {ok: b"x"}


def test_unknown_parent_sha_raises(bare_remote, tmp_path):
    from agentic_bbtg.gitstore import GitStoreError
    store = _store(bare_remote, tmp_path, "a")
    store.commit_and_push(None, {"f": b"0"}, "m")
    before = _remote_sha(bare_remote, REF)
    with pytest.raises(GitStoreError):
        store.commit_and_push("0123456789abcdef0123456789abcdef01234567", {"f": b"1"}, "m")
    assert _remote_sha(bare_remote, REF) == before
    # Also when the ref does not exist on the remote at all.
    other = _store(bare_remote, tmp_path, "b", ref="agentic-bbtg/none")
    with pytest.raises(GitStoreError):
        other.commit_and_push("0123456789abcdef0123456789abcdef01234567", {"f": b"1"}, "m")


# --------------------------------------------------------- review fix round 2
def _fixed_dates(monkeypatch):
    for var in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(var, "1700000000 +0000")


def test_identical_writes_get_distinct_commits(bare_remote, tmp_path, monkeypatch):
    # Same author, message, tree, parent and second: still two different commits.
    _fixed_dates(monkeypatch)
    a, b = _store(bare_remote, tmp_path, "a", ref="x/a"), _store(bare_remote, tmp_path, "b", ref="x/b")
    assert a.commit_and_push(None, {"counter": b"1"}, "update") is True
    assert b.commit_and_push(None, {"counter": b"1"}, "update") is True
    sha_a, sha_b = _remote_sha(bare_remote, "refs/heads/x/a"), _remote_sha(bare_remote, "refs/heads/x/b")
    assert sha_a and sha_b and sha_a != sha_b
    body = subprocess.run(["git", "-C", bare_remote, "log", "-1", "--format=%B", sha_a],
                          capture_output=True, check=True, text=True).stdout
    assert body.startswith("update\n") and "Agentic-Bbtg-Write: " in body


def test_identical_write_from_same_parent_loses_race(bare_remote, tmp_path, monkeypatch):
    # B computed the same change from the same parent in the same second as A. A's
    # commit must not be credited to B: B lost, and its update counts again.
    _fixed_dates(monkeypatch)
    a, b = _store(bare_remote, tmp_path, "a", jitter_ms=1), _store(bare_remote, tmp_path, "b", jitter_ms=1)
    a.commit_and_push(None, {"counter": b"0"}, "update")
    parent = a.read().sha
    b.read()
    assert a.commit_and_push(parent, {"counter": b"1"}, "update") is True
    assert b.commit_and_push(parent, {"counter": b"1"}, "update") is False
    assert b.update(_counter_fn([]), retries=3).files == {"counter": b"2"}
    assert a.read().files == {"counter": b"2"}


def test_landed_push_overtaken_before_check_runs_fn_once(bare_remote, tmp_path, monkeypatch):
    # A's push lands but reports failure; before A checks, B pushes on top of it.
    a = _store(bare_remote, tmp_path, "a", jitter_ms=1)
    b = _store(bare_remote, tmp_path, "b", jitter_ms=1)
    real = a._git
    b_calls: list = []
    state = {"overtaken": False}

    def fake(*args, data=None):
        res = real(*args, data=data)
        if args[0] == "push" and res.returncode == 0 and not state["overtaken"]:
            state["overtaken"] = True
            b.update(_counter_fn(b_calls), retries=3)
            return subprocess.CompletedProcess(res.args, 1, b"",
                                               b"fatal: the remote end hung up unexpectedly\n")
        return res

    monkeypatch.setattr(a, "_git", fake)
    a_calls: list = []
    result = a.update(_counter_fn(a_calls), retries=3)
    assert len(a_calls) == 1 and len(b_calls) == 1
    assert result.files == {"counter": b"1"}
    assert _store(bare_remote, tmp_path, "check").read().files == {"counter": b"2"}
    # commit_and_push reports the same write as landed.
    parent = a.read().sha
    state["overtaken"] = False
    assert a.commit_and_push(parent, {"counter": b"3"}, "m") is True
    assert _store(bare_remote, tmp_path, "check2").read().files == {"counter": b"4"}


# ------------------------------------------------------- Task 5 additions
def test_refused_push_is_outcome_unknown(bare_remote, tmp_path):
    from agentic_bbtg.gitstore import GitStoreOutcomeUnknown
    store = _store(bare_remote, tmp_path, "a", jitter_ms=1)
    store.commit_and_push(None, {"f": b"0"}, "m")
    _install_hook(bare_remote, "push blocked by policy")
    with pytest.raises(GitStoreOutcomeUnknown):
        store.commit_and_push(store.read().sha, {"f": b"1"}, "m")


def test_push_failure_with_unverifiable_landing_is_outcome_unknown(bare_remote, tmp_path,
                                                                   monkeypatch):
    from agentic_bbtg.gitstore import GitStoreOutcomeUnknown
    store = _store(bare_remote, tmp_path, "a")
    store.commit_and_push(None, {"f": b"0"}, "m")
    parent = store.read().sha
    real = store._git

    def fake(*args, data=None):
        if args[0] == "push":
            return subprocess.CompletedProcess(["git"], 1, b"", b"fatal: hung up\n")
        if args[0] in ("fetch", "ls-remote"):  # remote gone right after the push
            return subprocess.CompletedProcess(["git"], 128, b"", b"fatal: unreachable\n")
        return real(*args, data=data)

    monkeypatch.setattr(store, "_git", fake)
    with pytest.raises(GitStoreOutcomeUnknown):
        store.commit_and_push(parent, {"f": b"1"}, "m")


def test_unreachable_remote_on_read_is_not_outcome_unknown(tmp_path):
    from agentic_bbtg.gitstore import GitStoreOutcomeUnknown
    store = RefStore(str(tmp_path / "missing.git"), REF, tmp_path / "w")
    with pytest.raises(Exception) as info:
        store.read()
    assert not isinstance(info.value, GitStoreOutcomeUnknown)


def test_fetch_prefix_and_read_file(bare_remote, tmp_path):
    for run in ("r1", "r2"):
        _store(bare_remote, tmp_path, run, ref=f"agentic-bbtg/ledger-runs/{run}").commit_and_push(
            None, {"ledger.json": run.encode()}, run)
    _store(bare_remote, tmp_path, "other", ref="agentic-bbtg/ledger").commit_and_push(
        None, {"ledger.json": b"{}"}, "m")
    store = _store(bare_remote, tmp_path, "x")
    assert store.fetch_prefix("agentic-bbtg/nothing/") == {}
    refs = store.fetch_prefix("agentic-bbtg/ledger-runs/")
    assert set(refs) == {"refs/heads/agentic-bbtg/ledger-runs/r1",
                         "refs/heads/agentic-bbtg/ledger-runs/r2"}
    assert store.read_file(refs["refs/heads/agentic-bbtg/ledger-runs/r2"], "ledger.json") == b"r2"
    assert store.read_file(refs["refs/heads/agentic-bbtg/ledger-runs/r2"], "missing") is None
    # No scratch refs are left behind in the object store.
    left = subprocess.run(["git", "-C", str(tmp_path / "work-x"), "for-each-ref"],
                          capture_output=True, check=True, text=True).stdout
    assert left == ""


def test_leased_delete_ref(bare_remote, tmp_path):
    ref = "agentic-bbtg/ledger-runs/r1"
    store = _store(bare_remote, tmp_path, "a", ref=ref)
    store.commit_and_push(None, {"f": b"0"}, "m")
    old = store.read().sha
    store.commit_and_push(old, {"f": b"1"}, "m")
    assert store.delete_ref(ref, expect=old) is False  # ref moved: lease lost, kept
    assert _remote_sha(bare_remote, "refs/heads/" + ref) is not None
    assert store.delete_ref(ref, expect=store.read().sha) is True
    assert _remote_sha(bare_remote, "refs/heads/" + ref) is None
    assert store.delete_ref(ref) is True  # missing ref: no-op
