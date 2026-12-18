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
            "gitattributes-tricks", "git-dir-entries"} <= ids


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
