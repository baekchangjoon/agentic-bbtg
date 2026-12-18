"""Changed-path guardrail (Task 17, spec '가드레일 다섯 겹' 4(a)).

``check_changed_paths`` decides from stored git objects (two commits' trees)
whether a change stays inside the module test directories and
``.agentic-bbtg/manifest/``. Every case of tests/fixtures/bypass/paths.yaml is
built as a real git repository; the hostile trees are written with
``git hash-object -t tree --literally`` so names that porcelain refuses are real
objects, as a hostile commit could carry them.
"""

from __future__ import annotations

import binascii
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from agentic_bbtg.guardrails.paths import (DEFAULT_ALLOWED_GLOBS, PathCheck, PathCheckError,
                                           PathViolation, _path_problem, check_changed_paths)

FIXTURE = yaml.safe_load((Path(__file__).parent / "fixtures" / "bypass" / "paths.yaml")
                         .read_text(encoding="utf-8"))
CASES = FIXTURE["cases"]
REASONS = {"unsafe-path", "git-metadata", "build-file", "production-source", "symlink",
           "gitlink", "executable", "bad-mode", "outside-allowed", "test-config"}
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@localhost",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@localhost",
           "GIT_AUTHOR_DATE": "2026-12-18T00:00:00+00:00",
           "GIT_COMMITTER_DATE": "2026-12-18T00:00:00+00:00"}


# ------------------------------------------------------------------ helpers

def _git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(["git", "-C", str(repo), *args], input=data, check=True,
                          capture_output=True, env=env).stdout


def _raw_path(entry: dict, key: str = "path") -> bytes:
    if key == "path" and "path_hex" in entry:
        return binascii.unhexlify(entry["path_hex"])
    return entry[key].encode("utf-8")


def _split(path: bytes) -> list[bytes]:
    """Tree entry names; an absolute path keeps its slash on the first name."""
    if path.startswith(b"/"):
        first, _, rest = path[1:].partition(b"/")
        return [b"/" + first] + (rest.split(b"/") if rest else [])
    return path.split(b"/")


def _write_tree(repo: Path, node: dict) -> str:
    entries = []
    for name, value in node.items():
        if isinstance(value, dict):
            entries.append((name + b"/", b"40000", name, _write_tree(repo, value)))
        else:
            mode, sha = value
            entries.append((name, mode, name, sha))
    raw = b"".join(mode + b" " + name + b"\0" + binascii.unhexlify(sha)
                   for _key, mode, name, sha in sorted(entries))
    return _git(repo, "hash-object", "-t", "tree", "-w", "--literally", "--stdin",
                data=raw).strip().decode()


def _blob(repo: Path, content: str | bytes) -> str:
    data = content.encode("utf-8") if isinstance(content, str) else content
    return _git(repo, "hash-object", "-w", "--stdin", data=data).strip().decode()


def _commit(repo: Path, files: dict[bytes, tuple[bytes, str]], parent: str | None) -> str:
    root: dict = {}
    for path, value in files.items():
        node = root
        names = _split(path)
        for name in names[:-1]:
            node = node.setdefault(name, {})
        node[names[-1]] = value
    tree = _write_tree(repo, root)
    args = ["commit-tree", tree, "-m", "c"] + (["-p", parent] if parent else [])
    return _git(repo, *args).strip().decode()


def _entry_value(repo: Path, entry: dict, old: tuple[bytes, str] | None = None) -> tuple[bytes, str]:
    mode = str(entry.get("mode") or (old[0].decode() if old else "100644"))
    if mode == "160000":
        return b"160000", entry["commit"]
    if mode == "120000" and "target" in entry:
        return b"120000", _blob(repo, entry["target"])
    if "content" in entry:
        return mode.encode(), _blob(repo, entry["content"])
    assert old is not None, entry
    content = _git(repo, "cat-file", "blob", old[1]) + b"\nchanged\n"
    return mode.encode(), _blob(repo, content)


def _base(repo: Path) -> tuple[dict, str]:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    files = {_raw_path(e): _entry_value(repo, e) for e in FIXTURE["base"]}
    return files, _commit(repo, files, None)


def build_case(tmp_path: Path, changes: list[dict], shared: tuple | None = None
               ) -> tuple[Path, str, str]:
    """A repository whose ``head`` applies ``changes`` to the fixture base.
    ``shared`` (repo, files, base) reuses one repository for many heads."""
    if shared is None:
        repo = tmp_path / "repo"
        files, base = _base(repo)
    else:
        repo, files, base = shared
    files = dict(files)
    for ch in changes:
        op = ch["op"]
        if op == "add":
            files[_raw_path(ch)] = _entry_value(repo, ch)
        elif op == "modify":
            path = _raw_path(ch)
            files[path] = _entry_value(repo, ch, files[path])
        elif op == "delete":
            del files[_raw_path(ch)]
        elif op == "rename":
            files[_raw_path(ch, "to")] = files.pop(_raw_path(ch, "from"))
        elif op == "copy":
            files[_raw_path(ch, "to")] = files[_raw_path(ch, "from")]
        else:
            raise AssertionError(f"unknown op {op!r}")
    head = _commit(repo, files, base)
    return repo, base, head


# ------------------------------------------------------------- fixture list

def test_fixture_covers_the_brief_and_every_reason():
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids))
    assert sum(1 for c in CASES if c.get("from_brief")) == 7
    expected = {r for c in CASES for r in c["expect"]}
    assert expected <= REASONS
    assert expected >= REASONS - {"bad-mode"}  # git cannot store another blob mode
    assert sum(1 for c in CASES if not c["expect"]) >= 8
    assert any(c.get("globs") for c in CASES)


@pytest.fixture(scope="module")
def shared_repo(tmp_path_factory):
    repo = tmp_path_factory.mktemp("paths") / "repo"
    files, base = _base(repo)
    return repo, files, base


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_bypass_case(case, shared_repo, tmp_path):
    repo, base, head = build_case(tmp_path, case["changes"], shared_repo)
    globs = case.get("globs", DEFAULT_ALLOWED_GLOBS)
    result = check_changed_paths(repo, base, head, globs)
    reasons = {v.reason for v in result.violations}
    if case["expect"]:
        assert not result.ok, result
        assert set(case["expect"]) <= reasons, result.violations
    else:
        assert result.ok, result.violations
        assert result.violations == ()
    if "status" in case:
        assert case["status"] in {v.status for v in result.violations}, result.violations
    if "detail" in case:
        assert any(case["detail"] in v.detail for v in result.violations), result.violations


# ------------------------------------------------------------- behaviour

def test_rename_checks_old_and_new_path(tmp_path):
    repo, base, head = build_case(tmp_path, [
        {"op": "rename", "from": "src/main/java/org/example/App.java",
         "to": "src/test/java/org/example/App.java"}])
    result = check_changed_paths(repo, base, head)
    assert {(v.path, v.reason, v.status) for v in result.violations} == {
        ("src/main/java/org/example/App.java", "outside-allowed", "R"),
        ("src/main/java/org/example/App.java", "production-source", "R"),
    }
    repo2, base2, head2 = build_case(tmp_path / "b", [
        {"op": "rename", "from": "src/test/java/org/example/AppTest.java",
         "to": "src/main/java/org/example/AppTest.java"}])
    paths = {v.path for v in check_changed_paths(repo2, base2, head2).violations}
    assert paths == {"src/main/java/org/example/AppTest.java"}


def test_case_variant_is_named(tmp_path):
    repo, base, head = build_case(tmp_path, [
        {"op": "add", "path": "SRC/Test/java/X.java", "content": "x"}])
    (v,) = check_changed_paths(repo, base, head).violations
    assert v.reason == "outside-allowed" and "case" in v.detail


def test_unprintable_path_is_shown_escaped(tmp_path):
    repo, base, head = build_case(tmp_path, [
        {"op": "add", "path_hex": "7372632f746573742f6a6176612fff2e6a617661", "content": "x"},
        {"op": "add", "path": "src/test/java/a\nb.java", "content": "x"}])
    shown = {v.path for v in check_changed_paths(repo, base, head).violations}
    assert shown == {"src/test/java/\\xff.java", "src/test/java/a\\u000ab.java"}
    assert all(s.isprintable() for s in shown)


def test_nul_and_other_unstorable_names_are_unsafe():
    # git cannot store a NUL or an empty name in a tree; the checker still refuses them
    for raw in (b"src/test/a\0b.java", b"src/test//x.java", b"", b"src/test/x/"):
        assert _path_problem(raw) is not None, raw
    assert _path_problem("src/test/resources/한글.json".encode()) is None


def test_working_tree_is_never_read(tmp_path):
    repo, base, head = build_case(tmp_path, [
        {"op": "add", "path": "src/test/java/NewTest.java", "content": "class NewTest {}"}])
    # A dirty work tree and index full of forbidden changes must not matter.
    (repo / "pom.xml").write_text("<evil/>")
    (repo / "src" / "main").mkdir(parents=True)
    (repo / "src" / "main" / "Evil.java").write_text("class Evil {}")
    _git(repo, "add", "-A")
    assert check_changed_paths(repo, base, head).ok
    # ...and a clean work tree does not hide a forbidden commit.
    repo2, base2, head2 = build_case(tmp_path / "b", [{"op": "modify", "path": "pom.xml"}])
    assert not check_changed_paths(repo2, base2, head2).ok


def test_repo_config_and_attributes_cannot_run_programs(tmp_path):
    repo, base, head = build_case(tmp_path, [{"op": "modify", "path": "pom.xml"}])
    marker = tmp_path / "ran"
    script = tmp_path / "tool.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\nexit 0\n")
    script.chmod(0o755)
    for key in ("diff.external", "core.fsmonitor", "core.hooksPath", "diff.x.textconv"):
        _git(repo, "config", key, str(script) if key != "core.hooksPath" else str(tmp_path))
    (tmp_path / "post-checkout").write_text(script.read_text())
    (repo / ".gitattributes").write_text("* diff=x\n")
    result = check_changed_paths(repo, base, head)
    assert not result.ok
    assert not marker.exists()


def test_replace_refs_do_not_hide_a_change(tmp_path):
    repo, base, head = build_case(tmp_path, [{"op": "modify", "path": "pom.xml"}])
    _git(repo, "replace", head, base)
    assert not check_changed_paths(repo, base, head).ok


def test_git_environment_is_not_inherited(tmp_path, monkeypatch):
    repo, base, head = build_case(tmp_path, [{"op": "modify", "path": "pom.xml"}])
    other, obase, ohead = build_case(tmp_path / "other", [
        {"op": "add", "path": "src/test/java/OkTest.java", "content": "x"}])
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(other / ".git" / "objects"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.fsmonitor'='/bin/false'")
    assert not check_changed_paths(repo, base, head).ok


def test_violation_list_is_sorted_and_pathcheck_is_consistent(tmp_path):
    repo, base, head = build_case(tmp_path, [
        {"op": "modify", "path": "pom.xml"},
        {"op": "delete", "path": "src/main/java/org/example/App.java"},
        {"op": "add", "path": ".mvn/jvm.config", "content": "x"}])
    result = check_changed_paths(repo, base, head)
    assert list(result.violations) == sorted(result.violations)
    assert isinstance(result.violations, tuple)
    assert all(isinstance(v, PathViolation) for v in result.violations)
    with pytest.raises(ValueError):
        PathCheck(ok=True, violations=result.violations)
    with pytest.raises(ValueError):
        PathCheck(ok=False, violations=())


def test_default_globs():
    assert DEFAULT_ALLOWED_GLOBS == ("**/src/test/**", ".agentic-bbtg/manifest/**")


@pytest.mark.parametrize("rev", ["-x", "--output=/tmp/x", "", "no-such-rev"])
def test_bad_revision_raises(tmp_path, rev):
    repo, base, head = build_case(tmp_path, [])
    with pytest.raises(PathCheckError):
        check_changed_paths(repo, rev, head)
    with pytest.raises(PathCheckError):
        check_changed_paths(repo, base, rev)


def test_tree_or_blob_revision_raises(tmp_path):
    repo, base, head = build_case(tmp_path, [])
    tree = _git(repo, "rev-parse", f"{head}^{{tree}}").strip().decode()
    with pytest.raises(PathCheckError):
        check_changed_paths(repo, base, tree)


@pytest.mark.parametrize("globs", [["../x/**"], ["/abs/**"], ["a\\b"], [""], "**/src/test/**",
                                   [3], ["a//b"]])
def test_bad_globs_raise(tmp_path, globs):
    repo, base, head = build_case(tmp_path, [])
    with pytest.raises(PathCheckError):
        check_changed_paths(repo, base, head, globs)


def test_not_a_repository_raises(tmp_path):
    with pytest.raises(PathCheckError):
        check_changed_paths(tmp_path, "0" * 40, "1" * 40)


@pytest.mark.parametrize("spell", [
    lambda c: "HEAD", lambda c: c[:12], lambda c: c.upper(), lambda c: "HEAD@{0}",
    lambda c: ":/c", lambda c: "main", lambda c: c + "^{commit}", lambda c: c + "~0",
    lambda c: " " + c, lambda c: c + "\n", lambda c: c + "0"])
def test_only_full_commit_ids_are_accepted(tmp_path, spell):
    repo, base, head = build_case(tmp_path, [{"op": "modify", "path": "pom.xml"}])
    _git(repo, "branch", "-f", "main", head)
    _git(repo, "update-ref", "HEAD", head)
    with pytest.raises(PathCheckError, match="full commit id"):
        check_changed_paths(repo, base, spell(head))
    with pytest.raises(PathCheckError, match="full commit id"):
        check_changed_paths(repo, spell(base), head)


def test_full_id_of_a_missing_object_raises(tmp_path):
    repo, base, head = build_case(tmp_path, [])
    for missing in ("0" * 40, "a" * 64):
        with pytest.raises(PathCheckError, match="no such commit"):
            check_changed_paths(repo, base, missing)


def test_module_detail_names_the_directory(tmp_path):
    repo, base, head = build_case(tmp_path, [
        {"op": "add", "path": "tools/src/test/java/NewTest.java", "content": "x"},
        {"op": "add", "path": ".kiro/steering/src/test/x.md", "content": "x"}])
    details = {v.path: v.detail for v in check_changed_paths(repo, base, head).violations}
    assert "tools" in details["tools/src/test/java/NewTest.java"]
    assert ".kiro" in details[".kiro/steering/src/test/x.md"]


def test_test_config_holds_for_any_glob(tmp_path):
    repo, base, head = build_case(tmp_path, [
        {"op": "add", "path": "src/test/resources/junit-platform.properties", "content": "x"}])
    result = check_changed_paths(repo, base, head, ["**/src/test/resources/**"])
    assert {v.reason for v in result.violations} == {"test-config"}


def test_git_helpers_are_public_and_unchanged():
    from agentic_bbtg import collect
    from agentic_bbtg.guardrails import paths
    assert collect._GIT_SAFE is collect.GIT_SAFE
    assert collect._git_env is collect.git_env
    assert paths.GIT_SAFE is collect.GIT_SAFE and paths.git_env is collect.git_env
    assert "core.hooksPath=/dev/null" in collect.GIT_SAFE
    env = collect.git_env()
    assert env["GIT_OPTIONAL_LOCKS"] == "0" and not any(
        k.startswith("GIT_") and k not in ("GIT_OPTIONAL_LOCKS", "GIT_LITERAL_PATHSPECS",
                                           "GIT_TERMINAL_PROMPT") for k in env)
