"""Sanitized read-only context snapshot (Task 16).

Spec '가드레일 다섯 겹' 1 and 3 and the paragraph after the stage table: the
agent container gets the context snapshot read-only, and agent configs in the
target repository (``.kiro/``, ``.claude/``, ``.mcp.json`` ...) are taken out of
it because they can make a runtime run the repository author's hooks and MCP
servers. Bypass attempts are data in tests/fixtures/bypass/snapshot/*.json; each
is built with ``git mktree`` in a temporary repository.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from agentic_bbtg.guardrails import snapshot as snapshot_mod
from agentic_bbtg.guardrails.snapshot import (Removed, Snapshot, SnapshotError,
                                              build_snapshot)

FIXTURES = Path(__file__).parent / "fixtures" / "bypass" / "snapshot"
CASES = sorted(FIXTURES.glob("*.json"))
ROOT = os.geteuid() == 0 if hasattr(os, "geteuid") else False


# ------------------------------------------------------------------ helpers

def _git(repo: Path, *args: str, data: bytes | None = None) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], input=data, check=True,
                          capture_output=True).stdout.decode().strip()


def _mktree(repo: Path, node: dict) -> str:
    lines = []
    for name, item in sorted(node.items()):
        if isinstance(item, dict):
            lines.append(f"040000 tree {_mktree(repo, item)}\t{name}")
        else:
            lines.append(f"{item[0]} {item[1]} {item[2]}\t{name}")
    return _git(repo, "mktree", "--missing", data=("\n".join(lines) + "\n").encode())


def make_repo(tmp_path: Path, entries: list[dict], name: str = "repo") -> tuple[Path, str]:
    """A git repo whose one commit holds exactly ``entries`` (see fixtures README)."""
    repo = tmp_path / name
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    root: dict = {}
    for e in entries:
        *dirs, leaf = e["path"].split("/")
        node = root
        for d in dirs:
            node = node.setdefault(d, {})
        if "blob" in e:
            sha = _git(repo, "hash-object", "-w", "--stdin", data=e["blob"].encode())
            node[leaf] = ("100755" if e.get("exec") else "100644", "blob", sha)
        elif "symlink" in e:
            sha = _git(repo, "hash-object", "-w", "--stdin", data=e["symlink"].encode())
            node[leaf] = ("120000", "blob", sha)
        else:
            node[leaf] = ("160000", "commit", e["gitlink"])
    tree = _mktree(repo, root)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    commit = subprocess.run(["git", "-C", str(repo), "commit-tree", tree, "-m", "fixture"],
                            check=True, capture_output=True, env=env).stdout.decode().strip()
    _git(repo, "update-ref", "refs/heads/main", commit)
    return repo, commit


def walk(root: Path) -> dict[str, os.stat_result]:
    """Every path under ``root`` (relative, '/'-joined) -> lstat, links not followed."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for n in dirnames + filenames:
            p = Path(dirpath) / n
            out[p.relative_to(root).as_posix()] = os.lstat(p)
    return out


# ------------------------------------------------------- bypass fixture list

def test_bypass_fixtures_cover_the_brief():
    ids = {json.loads(p.read_text())["id"] for p in CASES}
    assert {"kiro-in-submodule-like-dir", "case-variants", "symlink-to-etc",
            "symlink-to-dir", "hidden-mcp-config", "unicode-lookalike",
            "gitattributes-tricks", "git-dir-entries", "more-agent-configs"} <= ids


@pytest.mark.parametrize("case_file", CASES, ids=[p.stem for p in CASES])
def test_bypass_attempt_is_blocked(tmp_path, case_file):
    case = json.loads(case_file.read_text())
    repo, commit = make_repo(tmp_path, case["entries"])
    marker = tmp_path / "filter-ran"
    for key, value in case.get("repo_config", {}).items():
        _git(repo, "config", key, value.replace("{marker}", str(marker)))

    snap = build_snapshot(repo, "main", case.get("include_globs", ["**"]), tmp_path / "snap")

    assert snap.commit == commit
    root = Path(snap)
    for rel, text in case["present"].items():
        p = root / rel
        assert stat.S_ISREG(os.lstat(p).st_mode), rel
        assert p.read_text() == text, rel
    listed = {(r.path, r.reason) for r in snap.removed}
    for want in case["removed"]:
        assert (want["path"], want["reason"]) in listed, want
        assert not os.path.lexists(root / want["path"]), want["path"]
    for rel in case["absent"]:
        assert not os.path.lexists(root / rel), rel
    everything = walk(root)
    assert not [p for p, st in everything.items() if stat.S_ISLNK(st.st_mode)]
    assert not marker.exists(), "a filter or smudge command ran"
    # nothing else got in: every file is either expected or absent from the manifest
    files = {p for p, st in everything.items() if stat.S_ISREG(st.st_mode)}
    assert files == set(case["present"]), files ^ set(case["present"])


# ------------------------------------------------------------ read-only

def test_snapshot_is_read_only(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "src/A.java", "blob": "class A {}\n"},
                                   {"path": "run.sh", "blob": "#!/bin/sh\n", "exec": True}])
    snap = build_snapshot(repo, "main", ["**"], tmp_path / "snap")
    root = Path(snap)
    modes = {p: stat.S_IMODE(st.st_mode) for p, st in walk(root).items()}
    assert modes == {"src": 0o555, "src/A.java": 0o444, "run.sh": 0o444}
    assert stat.S_IMODE(os.lstat(root).st_mode) == 0o555
    if ROOT:
        pytest.skip("root ignores mode bits; the mode bits above are the check")
    with pytest.raises(PermissionError):
        (root / "src" / "A.java").write_text("x")
    with pytest.raises(PermissionError):
        (root / "src" / "new.txt").write_text("x")
    with pytest.raises(PermissionError):
        (root / "new").mkdir()
    with pytest.raises(PermissionError):
        (root / "src" / "A.java").unlink()


# ------------------------------------------------------------- dest checks

def test_refuses_non_empty_dest(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    dest = tmp_path / "snap"
    dest.mkdir()
    (dest / "old.txt").write_text("old")
    with pytest.raises(SnapshotError, match="not empty"):
        build_snapshot(repo, "main", ["**"], dest)
    assert sorted(os.listdir(dest)) == ["old.txt"]


def test_refuses_symlinked_dest(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "snap"
    link.symlink_to(real)
    with pytest.raises(SnapshotError, match="symbolic link"):
        build_snapshot(repo, "main", ["**"], link)
    assert os.listdir(real) == []
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nowhere")
    with pytest.raises(SnapshotError, match="symbolic link"):
        build_snapshot(repo, "main", ["**"], dangling)
    assert not (tmp_path / "nowhere").exists()


def test_refuses_dest_that_is_a_file(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    dest = tmp_path / "snap"
    dest.write_text("x")
    with pytest.raises(SnapshotError, match="not a directory"):
        build_snapshot(repo, "main", ["**"], dest)


def test_empty_existing_dest_is_used(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    dest = tmp_path / "snap"
    dest.mkdir()
    snap = build_snapshot(repo, "main", ["**"], dest)
    assert (Path(snap) / "a.txt").read_text() == "a\n"


# ------------------------------------------------------- revision and globs

def test_uses_stored_rev_not_worktree(tmp_path):
    repo, first = make_repo(tmp_path, [{"path": "a.txt", "blob": "v1\n"}])
    (repo / "a.txt").write_text("worktree edit\n")  # no checkout ever happened
    (repo / "b.txt").write_text("untracked\n")
    snap = build_snapshot(repo, first, ["**"], tmp_path / "snap")
    assert sorted(os.listdir(snap)) == ["a.txt"]
    assert (Path(snap) / "a.txt").read_text() == "v1\n"
    assert not (repo / ".git" / "index").exists() or _git(repo, "ls-files") == ""


def test_include_globs_select_files(tmp_path):
    repo, _ = make_repo(tmp_path, [
        {"path": "pom.xml", "blob": "<project/>\n"},
        {"path": "src/main/java/A.java", "blob": "class A {}\n"},
        {"path": "src/main/resources/application.yml", "blob": "x: 1\n"},
        {"path": "secrets/key.pem", "blob": "KEY\n"},
        {"path": "src/main/java/.claude/x.java", "blob": "class X {}\n"},
    ])
    snap = build_snapshot(repo, "main", ["**/*.java", "pom.xml"], tmp_path / "snap")
    files = {p for p, st in walk(Path(snap)).items() if stat.S_ISREG(st.st_mode)}
    assert files == {"pom.xml", "src/main/java/A.java"}
    # only files the globs would have taken are reported as removed
    assert [(r.path, r.reason) for r in snap.removed] == [
        ("src/main/java/.claude/x.java", "agent-config")]


@pytest.mark.parametrize("globs", ["**", [], ["/abs"], ["a/../b"], [3]])
def test_bad_globs_rejected(tmp_path, globs):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    with pytest.raises((SnapshotError, TypeError, ValueError)):
        build_snapshot(repo, "main", globs, tmp_path / "snap")
    assert not os.path.lexists(tmp_path / "snap")


@pytest.mark.parametrize("rev", ["", "-c", "--output=/tmp/x", "nosuchref", "main:a.txt"])
def test_bad_rev_rejected(tmp_path, rev):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    with pytest.raises(SnapshotError):
        build_snapshot(repo, rev, ["**"], tmp_path / "snap")
    assert not os.path.lexists(tmp_path / "snap")


def test_git_environment_cannot_redirect(tmp_path, monkeypatch):
    repo, commit = make_repo(tmp_path, [{"path": "a.txt", "blob": "real\n"}])
    other, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "other\n"}], name="other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(other / ".git" / "objects"))
    snap = build_snapshot(repo, commit, ["**"], tmp_path / "snap")
    assert (Path(snap) / "a.txt").read_text() == "real\n"


def test_replace_refs_ignored(tmp_path):
    repo, commit = make_repo(tmp_path, [{"path": "a.txt", "blob": "real\n"}])
    fake = _git(repo, "hash-object", "-w", "--stdin", data=b"replaced\n")
    real = _git(repo, "rev-parse", f"{commit}:a.txt")
    _git(repo, "replace", real, fake)
    snap = build_snapshot(repo, commit, ["**"], tmp_path / "snap")
    assert (Path(snap) / "a.txt").read_text() == "real\n"


def test_non_utf8_and_binary_content_kept(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.bin", "blob": "\x00\x01\xff"}])
    snap = build_snapshot(repo, "main", ["**"], tmp_path / "snap")
    assert (Path(snap) / "a.bin").read_bytes() == "\x00\x01\xff".encode()


# ------------------------------------------------------------- the result

def test_result_is_path_like_with_manifest(tmp_path):
    repo, commit = make_repo(tmp_path, [{"path": ".mcp.json", "blob": "{}\n"},
                                        {"path": "a.txt", "blob": "a\n"}])
    dest = tmp_path / "snap"
    snap = build_snapshot(repo, "main", ["**"], dest)
    assert isinstance(snap, Snapshot)
    assert os.fspath(snap) == os.fspath(snap.path) == os.fspath(dest.absolute())
    assert snap.removed == (Removed(".mcp.json", "agent-config"),)
    assert snap.manifest() == {"commit": commit, "removed": [
        {"path": ".mcp.json", "reason": "agent-config"}]}


def test_acp_policy_allows_reads_in_snapshot(tmp_path):
    from agentic_bbtg.runners.acp import ALLOW, PermissionPolicy
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    snap = build_snapshot(repo, "main", ["**"], tmp_path / "snap")
    policy = PermissionPolicy(snap)
    for path in (str(Path(snap) / "a.txt"), "a.txt"):
        request = {"toolCall": {"kind": "read", "locations": [{"path": path}]}}
        assert policy.decide(request, session_cwd=os.fspath(snap)) == ALLOW


def test_failure_leaves_no_partial_snapshot(tmp_path):
    repo, commit = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"},
                                        {"path": "b.txt", "blob": "b\n"}])
    blob = _git(repo, "rev-parse", f"{commit}:b.txt")
    obj = repo / ".git" / "objects" / blob[:2] / blob[2:]
    os.chmod(obj, 0o644)
    obj.unlink()  # the tree names a blob the store no longer has
    dest = tmp_path / "snap"
    with pytest.raises(SnapshotError):
        build_snapshot(repo, "main", ["**"], dest)
    assert not os.path.lexists(dest)

    dest.mkdir()  # an empty dest the caller made stays, empty
    with pytest.raises(SnapshotError):
        build_snapshot(repo, "main", ["**"], dest)
    assert dest.is_dir() and os.listdir(dest) == []


def test_manifest_paths_are_valid_text():
    raw = b".kiro/\xff.json".decode("utf-8", "surrogateescape")
    snap = Snapshot(Path("/x"), "c" * 40, (Removed(raw, "agent-config"),))
    doc = snap.manifest()
    assert doc["removed"] == [{"path": ".kiro/\\xff.json", "reason": "agent-config"}]
    json.dumps(doc).encode("utf-8")


# ------------------------------------------------- dest outside the repository
# Runtimes walk up from their working directory (the snapshot) for configs, so
# a snapshot inside the repository or its git dir would put them back in reach.

@pytest.mark.parametrize("where", ["snap", "sub/snap", "sub", ".git/snapx",
                                   ".git/objects/snapx", ".", "sub/.."])
def test_refuses_dest_inside_repo(tmp_path, where):
    repo, _ = make_repo(tmp_path, [{"path": ".kiro/hooks.json", "blob": "{}\n"},
                                   {"path": "a.txt", "blob": "a\n"}])
    (repo / "sub").mkdir()
    dest = Path(os.path.join(repo, where))
    before = os.path.lexists(dest)
    with pytest.raises(SnapshotError, match="inside the repository"):
        build_snapshot(repo, "main", ["**"], dest)
    assert os.path.lexists(dest) == before


def test_refuses_dest_inside_repo_through_a_link(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    link = tmp_path / "link"
    link.symlink_to(repo / ".git")
    with pytest.raises(SnapshotError, match="inside the repository"):
        build_snapshot(repo, "main", ["**"], link / "snap")
    assert not (repo / ".git" / "snap").exists()


def test_refuses_dest_in_worktree_or_common_dir(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "--detach", str(wt), "main")
    gitdir = Path(_git(wt, "rev-parse", "--absolute-git-dir"))
    assert gitdir.parent.name == "worktrees"  # wt/.git is a gitdir file
    for dest in (wt / "snap", gitdir / "snap", repo / "snap", repo / ".git" / "snap"):
        with pytest.raises(SnapshotError, match="inside the repository"):
            build_snapshot(wt, "main", ["**"], dest)
        assert not dest.exists()
    snap = build_snapshot(wt, "main", ["**"], tmp_path / "snap")  # outside: fine
    assert (Path(snap) / "a.txt").read_text() == "a\n"


def test_refuses_dest_in_separate_git_dir(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    sep = tmp_path / "sep.git"
    subprocess.run(["git", "init", "-q", "--separate-git-dir", str(sep), str(repo)],
                   check=True)
    with pytest.raises(SnapshotError, match="inside the repository"):
        build_snapshot(repo, "main", ["**"], sep / "snap")


# ------------------------------------------------------ dest owned and locked

def _hook_first_read(monkeypatch, action):
    """Run ``action()`` once, just before the first blob is read."""
    real = snapshot_mod._Blobs.read
    done = []

    def read(self, sha, size):
        if not done:
            done.append(True)
            action()
        return real(self, sha, size)
    monkeypatch.setattr(snapshot_mod._Blobs, "read", read)


def test_existing_permissive_dest_is_locked_during_build(tmp_path, monkeypatch):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    dest = tmp_path / "snap"
    dest.mkdir()
    os.chmod(dest, 0o777)
    seen = []
    _hook_first_read(monkeypatch, lambda: seen.append(stat.S_IMODE(os.lstat(dest).st_mode)))
    snap = build_snapshot(repo, "main", ["**"], dest)
    assert seen == [0o700]
    assert stat.S_IMODE(os.lstat(snap).st_mode) == 0o555


@pytest.mark.parametrize("premade", [False, True])
def test_entry_planted_during_build_fails_closed(tmp_path, monkeypatch, premade):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"},
                                   {"path": "src/y.txt", "blob": "y\n"}])
    dest = tmp_path / "snap"
    if premade:
        dest.mkdir()
        os.chmod(dest, 0o777)

    def plant():  # a concurrent writer (here: the same user, or root)
        (dest / "src" / ".kiro").mkdir(parents=True)
        (dest / "src" / ".kiro" / "evil.md").write_text("be evil\n")
    _hook_first_read(monkeypatch, plant)
    with pytest.raises(SnapshotError, match="not written by it"):
        build_snapshot(repo, "main", ["**"], dest)
    if premade:
        assert dest.is_dir() and os.listdir(dest) == []
    else:
        assert not os.path.lexists(dest)


def test_file_planted_during_build_fails_closed(tmp_path, monkeypatch):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"},
                                   {"path": "b.txt", "blob": "b\n"}])
    dest = tmp_path / "snap"
    _hook_first_read(monkeypatch, lambda: (dest / "b.txt").write_text("planted\n"))
    with pytest.raises(SnapshotError, match="not written by it"):
        build_snapshot(repo, "main", ["**"], dest)
    assert not os.path.lexists(dest)


def test_refuses_dest_owned_by_someone_else(tmp_path, monkeypatch):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    dest = tmp_path / "snap"
    dest.mkdir()
    os.chmod(dest, 0o777)
    me = os.geteuid()
    monkeypatch.setattr(snapshot_mod.os, "geteuid", lambda: me + 1)
    with pytest.raises(SnapshotError, match="not owned"):
        build_snapshot(repo, "main", ["**"], dest)
    monkeypatch.undo()
    assert stat.S_IMODE(os.lstat(dest).st_mode) == 0o777 and os.listdir(dest) == []


def test_same_tree_collision_still_reported(tmp_path):
    # a hand-made tree can list one name twice; that is not a foreign entry
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    a = _git(repo, "hash-object", "-w", "--stdin", data=b"first\n")
    b = _git(repo, "hash-object", "-w", "--stdin", data=b"second\n")
    tree = _git(repo, "mktree", data=f"100644 blob {a}\tx.txt\n100644 blob {b}\tx.txt\n"
                .encode())
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    commit = subprocess.run(["git", "-C", str(repo), "commit-tree", tree, "-m", "x"],
                            check=True, capture_output=True, env=env).stdout.decode().strip()
    snap = build_snapshot(repo, commit, ["**"], tmp_path / "snap")
    assert (Path(snap) / "x.txt").read_text() == "first\n"
    assert snap.removed == (Removed("x.txt", "name-collision"),)


# ----------------------------------------------------------- minor findings

def test_overlong_name_is_skipped_not_fatal(tmp_path):
    long = "a" * 256
    repo, _ = make_repo(tmp_path, [{"path": f"d/{long}.txt", "blob": "x\n"},
                                   {"path": "ok.txt", "blob": "ok\n"}])
    snap = build_snapshot(repo, "main", ["**"], tmp_path / "snap")
    assert (Path(snap) / "ok.txt").read_text() == "ok\n"
    assert snap.removed == (Removed(f"d/{long}.txt", "unsafe-name"),)
    assert not (Path(snap) / "d").exists()


def test_file_size_cap_fails_closed_before_dest(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "abc\n"}])
    dest = tmp_path / "snap"
    with pytest.raises(SnapshotError, match="file too large.*a.txt.*4 bytes, cap 3"):
        build_snapshot(repo, "main", ["**"], dest, max_file_bytes=3)
    assert not os.path.lexists(dest)
    assert (Path(build_snapshot(repo, "main", ["**"], dest, max_file_bytes=4))
            / "a.txt").read_text() == "abc\n"


def test_total_size_cap_fails_closed_before_dest(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "aaa"},
                                   {"path": "b.txt", "blob": "bbb"},
                                   {"path": ".kiro/big.json", "blob": "x" * 100}])
    dest = tmp_path / "snap"
    with pytest.raises(SnapshotError, match="snapshot too large: 6 bytes.*cap 5"):
        build_snapshot(repo, "main", ["**"], dest, max_total_bytes=5)
    assert not os.path.lexists(dest)
    # removed files do not count
    build_snapshot(repo, "main", ["**"], dest, max_total_bytes=6)
    assert snapshot_mod.DEFAULT_MAX_FILE_BYTES <= snapshot_mod.DEFAULT_MAX_TOTAL_BYTES


def _partial_clone(tmp_path: Path) -> tuple[Path, str]:
    origin, commit = make_repo(tmp_path, [{"path": "a.txt", "blob": "remote only\n"}],
                               name="origin")
    _git(origin, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "clone"
    subprocess.run(["git", "-c", "protocol.file.allow=always", "clone", "-q",
                    "--filter=blob:none", "--no-checkout", f"file://{origin}", str(clone)],
                   check=True, capture_output=True)
    _git(clone, "config", "protocol.file.allow", "always")  # a fetch would work
    return clone, commit


def _has_blob(repo: Path, rev: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", rev],
                          env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
                          capture_output=True).returncode == 0


def test_partial_clone_never_fetches(tmp_path):
    # Some sandboxes wrap git so a file:// fetch fails anyway; the env check
    # keeps the guarantee tested there too.
    assert snapshot_mod._env()["GIT_NO_LAZY_FETCH"] == "1"
    clone, commit = _partial_clone(tmp_path)
    assert not _has_blob(clone, f"{commit}:a.txt")
    with pytest.raises(SnapshotError, match="could not fetch|lazy fetching disabled"):
        build_snapshot(clone, commit, ["**"], tmp_path / "snap")
    assert not _has_blob(clone, f"{commit}:a.txt")
    assert not os.path.lexists(tmp_path / "snap")


def test_cat_file_errors_are_surfaced(tmp_path, monkeypatch):
    clone, commit = _partial_clone(tmp_path)
    # get past the size check so the blob read itself fails
    monkeypatch.setattr(snapshot_mod, "_sizes",
                        lambda repo, selected, *caps: {sha: 13 for sha, _ in selected})
    with pytest.raises(SnapshotError, match="(?s)no blob.*could not fetch"):
        build_snapshot(clone, commit, ["**"], tmp_path / "snap")
    assert not os.path.lexists(tmp_path / "snap")
    assert not _has_blob(clone, f"{commit}:a.txt")


# ------------------------------------------- dest outside the repo, by identity
# The path-string check misses an alias of the repository (a bind mount, a
# case-insensitive file system, a parent swapped for a link after the check).
# The builder opens dest's parent, walks up from that handle and compares
# (st_dev, st_ino) with the repository's places.

def _strings_miss(monkeypatch):
    """Make the early path-string check see nothing, as for an alias it misses."""
    monkeypatch.setattr(snapshot_mod, "_check_outside_repo", lambda repo, dest: None)


@pytest.mark.parametrize("where", ["snap", "sub/snap", ".git/snapx",
                                   ".git/objects/snapx"])
def test_identity_check_refuses_when_strings_miss(tmp_path, monkeypatch, where):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    (repo / "sub").mkdir()
    _strings_miss(monkeypatch)
    dest = repo / where
    with pytest.raises(SnapshotError, match="inside the repository"):
        build_snapshot(repo, "main", ["**"], dest)
    assert not os.path.lexists(dest)


def test_identity_check_refuses_proc_fd_alias(tmp_path, monkeypatch):
    if not os.path.isdir("/proc/self/fd"):
        pytest.skip("no /proc/self/fd")
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    (repo / "sub").mkdir()
    fd = os.open(repo, os.O_RDONLY)
    try:
        _strings_miss(monkeypatch)
        monkeypatch.setattr(snapshot_mod, "_dest_location", lambda d: Path(d))
        dest = Path(f"/proc/self/fd/{fd}/sub/snap")  # a second name for repo/sub
        with pytest.raises(SnapshotError, match="inside the repository"):
            build_snapshot(repo, "main", ["**"], dest)
    finally:
        os.close(fd)
    assert not (repo / "sub" / "snap").exists()


def test_identity_check_walks_every_ancestor(tmp_path, monkeypatch):
    # a mocked repository place two levels above dest's parent is still found
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    far = tmp_path / "far"
    (far / "x" / "y").mkdir(parents=True)
    st = os.stat(far)
    monkeypatch.setattr(snapshot_mod, "_repo_ids",
                        lambda repo: {(st.st_dev, st.st_ino): far})
    dest = far / "x" / "y" / "snap"
    with pytest.raises(SnapshotError, match="inside the repository"):
        build_snapshot(repo, "main", ["**"], dest)
    assert not dest.exists()


def test_identity_check_refuses_existing_dest_that_is_a_repo_place(tmp_path, monkeypatch):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    dest = tmp_path / "empty"
    dest.mkdir()
    os.chmod(dest, 0o777)
    st = os.stat(dest)
    monkeypatch.setattr(snapshot_mod, "_repo_ids",
                        lambda repo: {(st.st_dev, st.st_ino): dest})
    with pytest.raises(SnapshotError, match="inside the repository"):
        build_snapshot(repo, "main", ["**"], dest)
    assert stat.S_IMODE(os.lstat(dest).st_mode) == 0o777  # not touched


@pytest.mark.skipif(not ROOT, reason="bind mount needs root")
def test_refuses_bind_mount_alias_of_repo(tmp_path):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    bind = tmp_path / "bind"
    bind.mkdir()
    if subprocess.run(["mount", "--bind", str(repo), str(bind)],
                      capture_output=True).returncode != 0:
        pytest.skip("mount --bind not permitted here")
    try:
        with pytest.raises(SnapshotError, match="inside the repository"):
            build_snapshot(repo, "main", ["**"], bind / "snapB")
        assert not (repo / "snapB").exists()
    finally:
        subprocess.run(["umount", str(bind)], check=True)


@pytest.mark.parametrize("swap", ["parent", "grandparent"])
def test_parent_swapped_for_link_after_check_is_refused(tmp_path, monkeypatch, swap):
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"}])
    (repo / "p").mkdir()
    parent = tmp_path / "w" / "p"
    parent.mkdir(parents=True)
    real = snapshot_mod._check_outside_repo

    def check_then_swap(r, dest):
        real(r, dest)  # passes: the parent is a plain directory outside
        if swap == "parent":
            parent.rmdir()
            parent.symlink_to(repo / "p")  # now it names a directory in the repo
        else:
            parent.rmdir()
            (tmp_path / "w").rmdir()
            (tmp_path / "w").symlink_to(repo)  # w/p is now repo/p
    monkeypatch.setattr(snapshot_mod, "_check_outside_repo", check_then_swap)
    with pytest.raises(SnapshotError):
        build_snapshot(repo, "main", ["**"], parent / "snapT")
    assert not (repo / "p" / "snapT").exists()


# ------------------------------------------------- final listing, error path

def test_new_name_planted_during_build_fails_closed(tmp_path, monkeypatch):
    # a name the tree never writes: only the final listing check sees it
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"},
                                   {"path": "b.txt", "blob": "b\n"}])
    dest = tmp_path / "snap"

    def plant():
        (dest / ".kiro").mkdir()
        (dest / ".kiro" / "evil.md").write_text("be evil\n")
    _hook_first_read(monkeypatch, plant)
    with pytest.raises(SnapshotError, match="not written by it"):
        build_snapshot(repo, "main", ["**"], dest)
    assert not os.path.lexists(dest)


def _fail_second_read(tmp_path, monkeypatch):
    """A repo of two files whose second blob read fails, after a.txt is written."""
    repo, _ = make_repo(tmp_path, [{"path": "a.txt", "blob": "a\n"},
                                   {"path": "b.txt", "blob": "b\n"}])
    real = snapshot_mod._Blobs.read
    calls = []

    def read(self, sha, size):
        calls.append(sha)
        if len(calls) == 2:
            raise SnapshotError("original failure")
        return real(self, sha, size)
    monkeypatch.setattr(snapshot_mod._Blobs, "read", read)
    return repo


def test_cleanup_failure_keeps_original_error(tmp_path, monkeypatch):
    repo = _fail_second_read(tmp_path, monkeypatch)

    def broken_clear(fd):
        raise PermissionError(13, "cannot unlink")
    monkeypatch.setattr(snapshot_mod, "_clear", broken_clear)
    dest = tmp_path / "snap"
    with pytest.raises(SnapshotError) as info:
        build_snapshot(repo, "main", ["**"], dest)
    msg = str(info.value)
    assert msg.startswith("original failure")  # the original error leads
    assert "cannot unlink" in msg and "left behind" in msg and str(dest) in msg
    assert isinstance(info.value.__cause__, SnapshotError)
    assert str(info.value.__cause__) == "original failure"
    assert (dest / "a.txt").exists()  # really left behind, as the error says


def test_cleanup_failure_still_removes_empty_created_dest(tmp_path, monkeypatch):
    repo = _fail_second_read(tmp_path, monkeypatch)
    real = snapshot_mod._clear

    def clear_then_fail(fd):
        real(fd)
        raise OSError(5, "late failure")
    monkeypatch.setattr(snapshot_mod, "_clear", clear_then_fail)
    dest = tmp_path / "snap"
    with pytest.raises(SnapshotError, match="original failure.*late failure") as info:
        build_snapshot(repo, "main", ["**"], dest)
    assert "left behind" not in str(info.value)
    assert not os.path.lexists(dest)  # rmdir was still attempted


def test_original_error_unchanged_when_cleanup_succeeds(tmp_path, monkeypatch):
    repo = _fail_second_read(tmp_path, monkeypatch)
    dest = tmp_path / "snap"
    with pytest.raises(SnapshotError) as info:
        build_snapshot(repo, "main", ["**"], dest)
    assert str(info.value) == "original failure"
    assert not os.path.lexists(dest)
