"""Context store, manifest and inputs_digest (Task 8, spec '맥락 저장과 재사용').

Everything runs offline: the target repository is a local git repo and the git
store's remote is the ``bare_remote`` fixture.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from agentic_bbtg import schemas
from agentic_bbtg.config.load import ConfigError, load_config
from agentic_bbtg.context import store as store_mod
from agentic_bbtg.context.digest import glob_matches, inputs_digest
from agentic_bbtg.context.manifest import (
    MANIFEST,
    ContextManifest,
    Resolution,
)
from agentic_bbtg.context.store import (
    ContextStoreError,
    GitContextStore,
    PathContextStore,
    open_store,
)
from agentic_bbtg.gitstore import RefStore

REPO = "example-org/petclinic"
T0 = datetime(2026, 12, 18, 1, 0, tzinfo=timezone(timedelta(hours=9)))
BATCH = "bbtg/inspect-batch@19957bd"
INPUTS = ["svc/src/main/java/**", "svc/src/main/resources/application*.yml"]


# ------------------------------------------------------------------ helpers
def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Target:
    """A local target repository; commit() returns the new commit sha."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True)
        _git(root, "init", "-q", "-b", "main")

    def commit(self, files: dict[str, str | None]) -> str:
        for path, text in files.items():
            p = self.root / path
            if text is None:
                p.unlink()
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "--allow-empty", "-m", "c")
        return _git(self.root, "rev-parse", "HEAD")


BASE_FILES = {
    "svc/src/main/java/a/Job.java": "class Job {}\n",
    "svc/src/main/java/a/b/Step.java": "class Step {}\n",
    "svc/src/main/resources/application.yml": "x: 1\n",
    "svc/src/main/resources/application-dev.yml": "x: 2\n",
    "svc/src/main/resources/nested/application.yml": "x: 3\n",
    "svc/src/test/java/a/JobTest.java": "class JobTest {}\n",
    "README.md": "readme\n",
}


@pytest.fixture
def target(tmp_path: Path) -> Target:
    t = Target(tmp_path / "target")
    t.base = t.commit(BASE_FILES)
    return t


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _git_store(remote: str, tmp_path: Path, name: str = "w") -> GitContextStore:
    return GitContextStore(RefStore(remote, "agentic-bbtg/context", tmp_path / f"objs-{name}",
                                    jitter_ms=20), REPO)


def _manifest(store, target: Target, clock=None) -> ContextManifest:
    return ContextManifest(store, target.root, REPO, clock=clock or Clock(T0))


def _save(m: ContextManifest, rev: str, item: str = "batch-map", producer: str = BATCH,
          inputs=INPUTS, files=None, run_id: str = "run-1", path=None):
    files = files or {f"{item}/index.json": b'{"jobs": []}'}
    return m.save(item, files, producer=producer, inputs=inputs, run_id=run_id,
                  base_commit=rev, path=path or next(iter(files)))


def _folder(files: dict, item: str) -> str:
    """The item's current save folder (``<item>/<save-id>/``), from the manifest entry."""
    path = json.loads(files[MANIFEST])["items"][item]["path"]
    item_dir, save_id, _ = path.split("/", 2)
    assert item_dir == item and re.fullmatch(r"[0-9a-f]{32}", save_id)
    return f"{item}/{save_id}/"


# ------------------------------------------------------------------ digest
def test_digest_format_and_stable(target):
    d1 = inputs_digest(target.root, target.base, INPUTS)
    d2 = inputs_digest(target.root, "HEAD", list(reversed(INPUTS)) + INPUTS)
    assert d1 == d2
    assert d1.startswith("sha256:") and len(d1) == len("sha256:") + 64


def test_digest_reacts_to_content_change(target):
    before = inputs_digest(target.root, target.base, INPUTS)
    rev = target.commit({"svc/src/main/java/a/b/Step.java": "class Step { int x; }\n"})
    assert inputs_digest(target.root, rev, INPUTS) != before


def test_digest_reacts_to_path_change_with_same_content(target):
    before = inputs_digest(target.root, target.base, INPUTS)
    os.rename(target.root / "svc/src/main/java/a/Job.java",
              target.root / "svc/src/main/java/a/Job2.java")
    rev = target.commit({})
    assert inputs_digest(target.root, rev, INPUTS) != before


def test_digest_reacts_to_added_and_removed_input(target):
    before = inputs_digest(target.root, target.base, INPUTS)
    added = target.commit({"svc/src/main/java/New.java": "class New {}\n"})
    assert inputs_digest(target.root, added, INPUTS) != before
    removed = target.commit({"svc/src/main/java/New.java": None})
    assert inputs_digest(target.root, removed, INPUTS) == before


def test_digest_ignores_unrelated_files(target):
    before = inputs_digest(target.root, target.base, INPUTS)
    rev = target.commit({"README.md": "changed\n",
                         "svc/src/test/java/a/JobTest.java": "class JobTest { }\n",
                         # nested: application*.yml does not cross '/'
                         "svc/src/main/resources/nested/application.yml": "x: 4\n"})
    assert inputs_digest(target.root, rev, INPUTS) == before


def _gitlink(target: Target, path: str, sha: str) -> str:
    _git(target.root, "update-index", "--add", "--cacheinfo", f"160000,{sha},{path}")
    _git(target.root, "commit", "-q", "-m", "submodule")
    return _git(target.root, "rev-parse", "HEAD")


def test_digest_includes_submodule_commit(target):
    globs = ["libs/**"]
    empty = inputs_digest(target.root, target.base, globs)
    first = _gitlink(target, "libs/core", "1" * 40)
    d1 = inputs_digest(target.root, first, globs)
    assert d1 != empty  # a gitlink under an input glob is an input
    bumped = _gitlink(target, "libs/core", "2" * 40)
    assert inputs_digest(target.root, bumped, globs) != d1  # submodule bump -> refresh
    # Unrelated inputs are not affected by the gitlink.
    assert inputs_digest(target.root, bumped, INPUTS) == inputs_digest(target.root, target.base,
                                                                       INPUTS)


def test_digest_unknown_rev_raises(target):
    with pytest.raises(ValueError, match="no such commit"):
        inputs_digest(target.root, "--output=/tmp/x", INPUTS)
    with pytest.raises(ValueError, match="no such commit"):
        inputs_digest(target.root, "0" * 40, INPUTS)


@pytest.mark.parametrize("pattern,path,expected", [
    # '*' and '?' stay inside one path segment (unlike fnmatch, where '*' crosses '/').
    ("*.yml", "a.yml", True),
    ("*.yml", "dir/a.yml", False),
    ("src/*.java", "src/A.java", True),
    ("src/*.java", "src/a/A.java", False),
    ("a?c", "abc", True),
    ("a?c", "a/c", False),
    # '**' as a whole segment: zero or more segments.
    ("**/pom.xml", "pom.xml", True),
    ("**/pom.xml", "m/sub/pom.xml", True),
    ("src/**", "src/a/b/C.java", True),
    ("src/**", "src", False),
    ("src/**", "srcx/a", False),
    ("a/**/b.txt", "a/b.txt", True),
    ("a/**/b.txt", "a/x/y/b.txt", True),
    ("**", "any/path/at/all", True),
    # '**' inside a segment is a plain '*'.
    ("src/**.java", "src/A.java", True),
    ("src/**.java", "src/a/A.java", False),
    # Character classes, case-sensitive, never matching '/'.
    ("[ab].txt", "a.txt", True),
    ("[!ab].txt", "c.txt", True),
    ("[!ab].txt", "a.txt", False),
    ("a[!x]b", "a/b", False),
    ("[a-c]x", "bx", True),
    ("Pom.xml", "pom.xml", False),
    # Everything else is literal.
    ("a+b(c).yml", "a+b(c).yml", True),
    ("a[b", "a[b", True),
])
def test_glob_rule(pattern, path, expected):
    assert glob_matches(pattern, path) is expected


@pytest.mark.parametrize("bad", ["", "/abs/**", "a/../b", "./a", "a//b", "a/", "a\\b",
                                 "a\nb", "[z-a]"])
def test_invalid_glob_rejected(target, bad):
    with pytest.raises(ValueError):
        inputs_digest(target.root, target.base, [bad])


# ---------------------------------------------------------------- resolve
def test_resolve_miss_without_manifest_then_hit(bare_remote, tmp_path, target):
    m = _manifest(_git_store(bare_remote, tmp_path), target)
    r = m.resolve("batch-map", BATCH, INPUTS, target.base, "changed_only", None)
    assert isinstance(r, Resolution)
    assert (r.status, r.reason) == ("miss", "no-manifest")
    assert r.digest == inputs_digest(target.root, target.base, INPUTS)

    _save(m, target.base, files={"batch-map/index.json": b"{}", "batch-map/jobs/a.json": b"[1]"})
    r = m.resolve("batch-map", BATCH, INPUTS, target.base, "changed_only", None)
    assert (r.status, r.reason) == ("hit", "unchanged")
    assert r.files == {"batch-map/index.json": b"{}", "batch-map/jobs/a.json": b"[1]"}
    assert m.resolve("test-env", "bbtg/test-env@1", ["compose.yml"], target.base,
                     "changed_only", 7).status == "miss"


def test_changed_only_refreshes_on_input_change_only(bare_remote, tmp_path, target):
    m = _manifest(_git_store(bare_remote, tmp_path), target)
    _save(m, target.base)
    unrelated = target.commit({"README.md": "other\n"})
    assert m.resolve("batch-map", BATCH, INPUTS, unrelated, "changed_only", None).status == "hit"
    changed = target.commit({"svc/src/main/resources/application-dev.yml": "x: 9\n"})
    r = m.resolve("batch-map", BATCH, INPUTS, changed, "changed_only", None)
    assert (r.status, r.reason) == ("refresh", "inputs-changed")
    assert r.digest == inputs_digest(target.root, changed, INPUTS)


def test_changed_only_refreshes_when_input_globs_change(bare_remote, tmp_path, target):
    m = _manifest(_git_store(bare_remote, tmp_path), target)
    _save(m, target.base)
    r = m.resolve("batch-map", BATCH, INPUTS + ["svc/pom.xml"], target.base, "changed_only", None)
    assert (r.status, r.reason) == ("refresh", "inputs-changed")


def test_producer_version_change_refreshes(bare_remote, tmp_path, target):
    m = _manifest(_git_store(bare_remote, tmp_path), target)
    _save(m, target.base)
    r = m.resolve("batch-map", "bbtg/inspect-batch@abc1234", INPUTS, target.base,
                  "changed_only", None)
    assert (r.status, r.reason) == ("refresh", "producer-changed")


def test_never_uses_stored_item_whatever_inputs_or_age(bare_remote, tmp_path, target):
    m = _manifest(_git_store(bare_remote, tmp_path), target, clock=Clock(T0 + timedelta(days=30)))
    _save(m, target.base)
    changed = target.commit({"svc/src/main/java/a/Job.java": "class Job { int y; }\n"})
    r = m.resolve("batch-map", BATCH, INPUTS + ["svc/pom.xml"], changed, "never", 7)
    assert (r.status, r.reason) == ("hit", "refresh-never")
    assert r.files == {"batch-map/index.json": b'{"jobs": []}'}
    assert m.resolve("other", BATCH, INPUTS, changed, "never", None).status == "miss"


def test_never_still_refreshes_on_producer_change(bare_remote, tmp_path, target):
    # Controller ruling: a new producer may write another file format, so it overrides never.
    m = _manifest(_git_store(bare_remote, tmp_path), target)
    _save(m, target.base)
    r = m.resolve("batch-map", "bbtg/inspect-batch@new", INPUTS, target.base, "never", None)
    assert (r.status, r.reason) == ("refresh", "producer-changed")
    assert r.digest == inputs_digest(target.root, target.base, INPUTS)
    assert r.files == {}


def test_always_refreshes_existing_item(bare_remote, tmp_path, target):
    m = _manifest(_git_store(bare_remote, tmp_path), target)
    _save(m, target.base)
    r = m.resolve("batch-map", BATCH, INPUTS, target.base, "always", None)
    assert (r.status, r.reason) == ("refresh", "refresh-always")
    assert m.resolve("other", BATCH, INPUTS, target.base, "always", None).status == "miss"


def test_max_age_days_refreshes_test_env_item(bare_remote, tmp_path, target):
    clock = Clock(T0)
    m = _manifest(_git_store(bare_remote, tmp_path), target, clock=clock)
    _save(m, target.base, item="test-env", producer="bbtg/test-env@1", inputs=["compose.yml"])

    def resolve(now, max_age):
        return m.resolve("test-env", "bbtg/test-env@1", ["compose.yml"], target.base,
                         "changed_only", max_age, now=now)

    assert resolve(T0 + timedelta(days=7), 7).status == "hit"
    late = resolve(T0 + timedelta(days=7, seconds=1), 7)
    assert (late.status, late.reason) == ("refresh", "max-age")
    # Items that are not test-environment items pass no max_age_days.
    assert resolve(T0 + timedelta(days=70), None).status == "hit"
    # The injected clock is the default for now.
    clock.now = T0 + timedelta(days=8)
    assert m.resolve("test-env", "bbtg/test-env@1", ["compose.yml"], target.base,
                     "changed_only", 7).reason == "max-age"


def test_resolve_rejects_bad_arguments(bare_remote, tmp_path, target):
    m = _manifest(_git_store(bare_remote, tmp_path), target)
    with pytest.raises(ValueError, match="refresh"):
        m.resolve("batch-map", BATCH, INPUTS, target.base, "sometimes", None)
    for bad in ["", "../x", "a/b", ".hidden", "x\n", "context-manifest.json"]:
        with pytest.raises(ValueError):
            m.resolve(bad, BATCH, INPUTS, target.base, "changed_only", None)
    with pytest.raises(ValueError):
        m.resolve("batch-map", BATCH, INPUTS, target.base, "changed_only", None,
                  now=datetime(2026, 12, 18))  # naive


def test_missing_item_file_is_a_miss(bare_remote, tmp_path, target):
    git = _git_store(bare_remote, tmp_path)
    m = _manifest(git, target)
    _save(m, target.base)
    git.update(lambda files: {_folder(files, "batch-map") + "index.json": None}, message="drop")
    r = m.resolve("batch-map", BATCH, INPUTS, target.base, "changed_only", None)
    assert (r.status, r.reason) == ("miss", "file-missing")


@pytest.mark.parametrize("bad", [
    b"not json",
    json.dumps({"schema_version": 1, "repo": REPO, "base_commit": "x",
                "items": {"batch-map": {"producer": BATCH, "path": "../../escape",
                                        "inputs": [], "inputs_digest": "sha256:" + "0" * 64,
                                        "created_at": "2026-12-18T01:00:00+09:00",
                                        "run_id": "r"}}}).encode(),
    json.dumps({"schema_version": 1, "repo": "someone-else/repo", "base_commit": "x",
                "items": {}}).encode(),
])
def test_invalid_manifest_is_a_miss_and_rebuilt(bare_remote, tmp_path, target, bad):
    git = _git_store(bare_remote, tmp_path)
    git.update(lambda files: {MANIFEST: bad}, message="corrupt")
    m = _manifest(git, target)
    r = m.resolve("batch-map", BATCH, INPUTS, target.base, "changed_only", None)
    assert (r.status, r.reason) == ("miss", "invalid-manifest")
    _save(m, target.base)
    doc = json.loads(git.read()[MANIFEST])
    schemas.validate("context-manifest", doc)
    assert list(doc["items"]) == ["batch-map"] and doc["repo"] == REPO


# ------------------------------------------------------------------- save
def test_save_writes_schema_valid_manifest(bare_remote, tmp_path, target):
    git = _git_store(bare_remote, tmp_path)
    m = _manifest(git, target)
    _save(m, target.base, run_id="run-7")
    doc = json.loads(git.read()[MANIFEST])
    schemas.validate("context-manifest", doc)
    assert doc["base_commit"] == target.base
    folder = _folder(git.read(), "batch-map")
    assert doc["items"]["batch-map"] == {
        "producer": BATCH, "path": folder + "index.json", "inputs": INPUTS,
        "inputs_digest": inputs_digest(target.root, target.base, INPUTS),
        "created_at": "2026-12-18T01:00:00+09:00", "run_id": "run-7"}


def test_git_save_is_one_commit_under_repo_root(bare_remote, tmp_path, target):
    m = _manifest(_git_store(bare_remote, tmp_path), target)
    _save(m, target.base, files={"batch-map/index.json": b"1", "batch-map/x/y.json": b"2"})
    _save(m, target.base, files={"batch-map/index.json": b"3"})
    ref = "refs/heads/agentic-bbtg/context"
    log = subprocess.run(["git", "-C", bare_remote, "rev-list", ref], capture_output=True,
                         text=True, check=True).stdout.split()
    assert len(log) == 2  # item files and manifest land together: one commit per save
    tree = subprocess.run(["git", "-C", bare_remote, "ls-tree", "-r", "--name-only", ref],
                          capture_output=True, text=True, check=True).stdout.split()
    # The refresh replaced the item's files: the old save folder is gone.
    folder = _folder(_git_store(bare_remote, tmp_path, "check").read(), "batch-map")
    assert sorted(tree) == [f"{REPO}/{folder}index.json", f"{REPO}/{MANIFEST}"]


def test_save_keeps_other_items(bare_remote, tmp_path, target):
    git = _git_store(bare_remote, tmp_path)
    m = _manifest(git, target)
    _save(m, target.base, item="batch-map")
    _save(m, target.base, item="test-env", producer="bbtg/test-env@1", inputs=["compose.yml"])
    files = git.read()
    assert set(json.loads(files[MANIFEST])["items"]) == {"batch-map", "test-env"}
    assert files[_folder(files, "batch-map") + "index.json"] == b'{"jobs": []}'


@pytest.mark.parametrize("files,path", [
    ({"other-item/index.json": b"x"}, "other-item/index.json"),  # outside the item's dir
    ({"batch-map/../escape.json": b"x"}, "batch-map/../escape.json"),
    ({"/abs/batch-map/x": b"x"}, "/abs/batch-map/x"),
    ({"batch-map/.git/config": b"x"}, "batch-map/.git/config"),
    ({"batch-map/a\x01b": b"x"}, "batch-map/a\x01b"),
    ({"batch-map/index.json": b"x"}, "batch-map/missing.json"),  # path not among files
    ({}, "batch-map/index.json"),
    ({"batch-map/index.json": "text, not bytes"}, "batch-map/index.json"),
])
def test_save_rejects_bad_files(bare_remote, tmp_path, target, files, path):
    m = _manifest(_git_store(bare_remote, tmp_path), target)
    with pytest.raises((ValueError, TypeError)):
        m.save("batch-map", files, producer=BATCH, inputs=INPUTS, run_id="r",
               base_commit=target.base, path=path)
    assert RefStore(bare_remote, "agentic-bbtg/context", tmp_path / "check").read().sha is None


def test_save_rejects_bad_digest_and_inputs(bare_remote, tmp_path, target):
    m = _manifest(_git_store(bare_remote, tmp_path), target)
    kw = dict(producer=BATCH, inputs=INPUTS, run_id="r", base_commit=target.base,
              path="batch-map/index.json")
    with pytest.raises(ValueError, match="digest"):
        m.save("batch-map", {"batch-map/index.json": b"x"}, digest="sha1:abc", **kw)
    with pytest.raises(ValueError):
        m.save("batch-map", {"batch-map/index.json": b"x"}, **{**kw, "inputs": ["../x"]})
    with pytest.raises(ValueError, match="no such commit"):
        m.save("batch-map", {"batch-map/index.json": b"x"}, **{**kw, "base_commit": "0" * 40})


def test_save_computes_digest_from_base_commit(bare_remote, tmp_path, target):
    git = _git_store(bare_remote, tmp_path)
    m = _manifest(git, target)
    head = target.commit({"svc/src/main/java/a/Job.java": "class Job { int head; }\n"})
    # A digest resolved at another commit (the PR head) cannot be saved for files
    # derived at base_commit: the entry would then hit forever on stale files.
    with pytest.raises(ValueError, match="does not match"):
        m.save("batch-map", {"batch-map/index.json": b"x"}, producer=BATCH, inputs=INPUTS,
               run_id="r", base_commit=target.base, path="batch-map/index.json",
               digest=inputs_digest(target.root, head, INPUTS))
    assert RefStore(bare_remote, "agentic-bbtg/context", tmp_path / "check").read().sha is None
    # Without a digest, save computes it at base_commit.
    entry = m.save("batch-map", {"batch-map/index.json": b"x"}, producer=BATCH, inputs=INPUTS,
                   run_id="r", base_commit=target.base, path="batch-map/index.json")
    assert entry["inputs_digest"] == inputs_digest(target.root, target.base, INPUTS)
    assert m.resolve("batch-map", BATCH, INPUTS, head, "changed_only", None).status == "refresh"
    # The old positional digest argument is gone: it cannot bind to run_id silently.
    with pytest.raises(TypeError):
        m.save("batch-map", {"batch-map/index.json": b"x"}, BATCH, INPUTS,
               inputs_digest(target.root, target.base, INPUTS), "r",
               base_commit=target.base, path="batch-map/index.json")


class RacingStore:
    """Wraps a store; runs ``interloper`` once, between the first read and its push."""

    def __init__(self, inner, interloper):
        self.inner, self.interloper, self.seen = inner, interloper, []

    def read(self):
        return self.inner.read()

    def update(self, fn, message):
        def wrapped(files):
            self.seen.append(dict(files))
            if len(self.seen) == 1:
                self.interloper()
            return fn(files)
        return self.inner.update(wrapped, message=message)


def test_git_conflict_rereads_and_recomputes(bare_remote, tmp_path, target):
    other = _manifest(_git_store(bare_remote, tmp_path, "other"), target)
    _save(other, target.base, item="dependency-map", producer="bbtg/dependency-map@1",
          inputs=["svc/src/main/java/**"])
    racing = RacingStore(_git_store(bare_remote, tmp_path, "mine"), lambda: _save(
        other, target.base, item="test-env", producer="bbtg/test-env@1",
        inputs=["compose.yml"], run_id="run-other"))
    mine = _manifest(racing, target)
    _save(mine, target.base, item="batch-map", run_id="run-mine")

    assert len(racing.seen) == 2  # lost the race once, then re-read
    assert not any(p.startswith("test-env/") for p in racing.seen[0])
    assert any(p.startswith("test-env/") for p in racing.seen[1])
    doc = json.loads(_git_store(bare_remote, tmp_path, "check").read()[MANIFEST])
    # The manifest was recomputed from the new snapshot: the interloper's item survived.
    assert set(doc["items"]) == {"dependency-map", "test-env", "batch-map"}
    assert doc["items"]["test-env"]["run_id"] == "run-other"


def test_git_concurrent_saves_lose_nothing(bare_remote, tmp_path, target):
    items = [f"item-{i}" for i in range(6)]
    barrier = threading.Barrier(len(items))
    errors: list[BaseException] = []

    def work(item: str) -> None:
        try:
            m = _manifest(_git_store(bare_remote, tmp_path, item), target)
            barrier.wait()
            _save(m, target.base, item=item, producer=f"p/{item}@1", run_id=f"run-{item}")
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in items]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    files = _git_store(bare_remote, tmp_path, "check").read()
    assert set(json.loads(files[MANIFEST])["items"]) == set(items)
    assert all(_folder(files, i) + "index.json" in files for i in items)


def test_git_store_errors_are_context_store_errors(tmp_path, target):
    m = _manifest(_git_store(str(tmp_path / "no-such-remote.git"), tmp_path), target)
    with pytest.raises(ContextStoreError):
        m.resolve("batch-map", BATCH, INPUTS, target.base, "changed_only", None)


def test_git_store_conflict_on_every_try_raises(bare_remote, tmp_path, target, monkeypatch):
    git = _git_store(bare_remote, tmp_path)
    monkeypatch.setattr(RefStore, "_commit_and_push", lambda self, *a, **k: None)
    with pytest.raises(ContextStoreError, match="lost"):
        git.update(lambda files: {"x/y": b"1"}, message="m")


# -------------------------------------------------------------- path store
def test_path_store_roundtrip_and_layout(tmp_path, target):
    root = tmp_path / "shared"
    m = _manifest(PathContextStore(root, REPO), target)
    _save(m, target.base, files={"batch-map/index.json": b"1", "batch-map/jobs/a.json": b"2"})
    base = root / REPO
    folder = _folder({MANIFEST: (base / MANIFEST).read_bytes()}, "batch-map")
    assert (base / folder / "jobs/a.json").read_bytes() == b"2"
    r = m.resolve("batch-map", BATCH, INPUTS, target.base, "changed_only", None)
    assert r.status == "hit"
    assert r.files == {"batch-map/index.json": b"1", "batch-map/jobs/a.json": b"2"}
    # A refresh writes a new save folder and removes the old one (empty dirs included);
    # no temp files are left behind.
    _save(m, target.base, files={"batch-map/index.json": b"3"})
    new = _folder({MANIFEST: (base / MANIFEST).read_bytes()}, "batch-map")
    assert new != folder
    left = sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file())
    assert left == [".lock", f"{new}index.json", MANIFEST]
    assert [p.name for p in (base / "batch-map").iterdir()] == [new.split("/")[1]]


def test_path_store_writes_temp_then_rename_manifest_last(tmp_path, target, monkeypatch):
    root = tmp_path / "shared"
    m = _manifest(PathContextStore(root, REPO), target)
    replaced: list[tuple[str, str]] = []
    synced: list[int] = []
    real_replace, real_fsync = os.replace, os.fsync

    def spy_replace(src, dst):
        replaced.append((Path(src).name, str(Path(dst).relative_to(root / REPO))))
        assert Path(src).parent == Path(dst).parent  # same dir: rename is atomic
        return real_replace(src, dst)

    def spy_fsync(fd):
        synced.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(store_mod.os, "replace", spy_replace)
    monkeypatch.setattr(store_mod.os, "fsync", spy_fsync)
    _save(m, target.base, files={"batch-map/index.json": b"1", "batch-map/jobs/a.json": b"2"})
    folder = _folder({MANIFEST: (root / REPO / MANIFEST).read_bytes()}, "batch-map")
    assert [dst for _, dst in replaced] == [
        f"{folder}index.json", f"{folder}jobs/a.json", MANIFEST]
    assert all(src.startswith(".") and src != dst for src, dst in replaced)
    assert len(synced) >= 3


def test_path_store_failed_write_keeps_old_manifest(tmp_path, target, monkeypatch):
    root = tmp_path / "shared"
    m = _manifest(PathContextStore(root, REPO), target)
    _save(m, target.base, files={"batch-map/index.json": b"old"})
    before = (root / REPO / MANIFEST).read_bytes()
    real_replace = os.replace

    def failing(src, dst):
        if Path(dst).name == MANIFEST:
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(store_mod.os, "replace", failing)
    with pytest.raises(ContextStoreError, match="disk full"):
        _save(m, target.base, item="test-env", producer="bbtg/test-env@1",
              inputs=["compose.yml"])
    assert (root / REPO / MANIFEST).read_bytes() == before
    assert not [p for p in (root / REPO).rglob(".*tmp*")]


def test_path_store_crash_between_files_and_manifest_keeps_old_item(tmp_path, target,
                                                                     monkeypatch):
    root = tmp_path / "shared"
    base = root / REPO
    m = _manifest(PathContextStore(root, REPO), target)
    _save(m, target.base, files={"batch-map/index.json": b"old", "batch-map/jobs/a.json": b"a"})
    old_folder = _folder({MANIFEST: (base / MANIFEST).read_bytes()}, "batch-map")
    real_replace = os.replace

    def crash_at_manifest(src, dst):
        if Path(dst).name == MANIFEST:
            raise OSError("killed before the manifest")
        return real_replace(src, dst)

    # An `always` refresh of unchanged inputs: the old entry's digest still matches, so
    # a hit after the crash must return the old files, all of them and only them.
    monkeypatch.setattr(store_mod.os, "replace", crash_at_manifest)
    with pytest.raises(ContextStoreError):
        _save(m, target.base, files={"batch-map/index.json": b"new"})
    monkeypatch.setattr(store_mod.os, "replace", real_replace)
    new_files = [p for p in (base / "batch-map").rglob("index.json")
                 if not str(p).startswith(str(base / old_folder))]
    assert [p.read_bytes() for p in new_files] == [b"new"]  # written, but not committed
    r = m.resolve("batch-map", BATCH, INPUTS, target.base, "changed_only", None)
    assert (r.status, r.reason) == ("hit", "unchanged")
    assert r.files == {"batch-map/index.json": b"old", "batch-map/jobs/a.json": b"a"}
    # The next save cleans up both the superseded folder and the orphan of the crash.
    _save(m, target.base, files={"batch-map/index.json": b"next"})
    folder = _folder({MANIFEST: (base / MANIFEST).read_bytes()}, "batch-map")
    assert [p.name for p in (base / "batch-map").iterdir()] == [folder.split("/")[1]]
    assert m.resolve("batch-map", BATCH, INPUTS, target.base, "changed_only",
                     None).files == {"batch-map/index.json": b"next"}


def test_path_store_cleanup_failure_does_not_fail_the_save(tmp_path, target, monkeypatch):
    root = tmp_path / "shared"
    m = _manifest(PathContextStore(root, REPO), target)
    _save(m, target.base, files={"batch-map/index.json": b"old"})
    monkeypatch.setattr(PathContextStore, "_delete",
                        lambda self, rel: (_ for _ in ()).throw(OSError("busy")))
    _save(m, target.base, files={"batch-map/index.json": b"new"})  # manifest is the commit
    assert m.resolve("batch-map", BATCH, INPUTS, target.base, "changed_only",
                     None).files == {"batch-map/index.json": b"new"}


def test_legacy_flat_item_path_is_invalid_manifest(bare_remote, tmp_path, target):
    git = _git_store(bare_remote, tmp_path)
    doc = {"schema_version": 1, "repo": REPO, "base_commit": target.base,
           "items": {"batch-map": {"producer": BATCH, "path": "batch-map/index.json",
                                   "inputs": INPUTS,
                                   "inputs_digest": inputs_digest(target.root, target.base,
                                                                  INPUTS),
                                   "created_at": "2026-12-18T01:00:00+09:00", "run_id": "r"}}}
    git.update(lambda files: {MANIFEST: json.dumps(doc).encode(),
                              "batch-map/index.json": b"{}"}, message="flat")
    r = _manifest(git, target).resolve("batch-map", BATCH, INPUTS, target.base,
                                        "changed_only", None)
    assert (r.status, r.reason) == ("miss", "invalid-manifest")


def test_path_store_refuses_symlink_escape(tmp_path, target):
    root = tmp_path / "shared"
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / REPO).mkdir(parents=True)
    (root / REPO / "batch-map").symlink_to(outside)
    m = _manifest(PathContextStore(root, REPO), target)
    with pytest.raises(ContextStoreError, match="symlink"):
        _save(m, target.base)
    assert list(outside.iterdir()) == []


def test_path_store_serialises_writers(tmp_path, target):
    root = tmp_path / "shared"
    items = [f"item-{i}" for i in range(6)]
    barrier = threading.Barrier(len(items))
    errors: list[BaseException] = []

    def work(item: str) -> None:
        try:
            m = _manifest(PathContextStore(root, REPO), target)
            barrier.wait()
            _save(m, target.base, item=item, producer=f"p/{item}@1")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in items]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert set(json.loads((root / REPO / MANIFEST).read_text())["items"]) == set(items)


@pytest.mark.parametrize("repo", ["", "noslash", "a/b/c", "../x", "a/..", "a/.git", "a/b\n"])
def test_store_rejects_bad_repo_name(tmp_path, bare_remote, repo):
    with pytest.raises(ValueError):
        PathContextStore(tmp_path / "s", repo)
    with pytest.raises(ValueError):
        GitContextStore(RefStore(bare_remote, "agentic-bbtg/context", tmp_path / "o"), repo)


# ------------------------------------------------------------------ config
def _values(**context) -> dict:
    from agentic_bbtg.config.load import load_defaults
    values = load_defaults()
    values["context"].update(context)
    return values


def test_open_store_picks_git_and_path(tmp_path, bare_remote):
    git = open_store(_values(), REPO, remote=bare_remote, workdir=tmp_path / "o")
    assert isinstance(git, GitContextStore)
    assert git.refstore.ref == "refs/heads/agentic-bbtg/context"
    path = open_store(_values(store="path", path=str(tmp_path / "s")), REPO)
    assert isinstance(path, PathContextStore)
    with pytest.raises(ValueError, match="remote"):
        open_store(_values(), REPO)


def test_open_store_rejects_s3(tmp_path):
    with pytest.raises(NotImplementedError, match="s3"):
        open_store(_values(store="s3", s3_uri="s3://bucket/prefix"), REPO)


def _load(tmp_path: Path, org: dict):
    repo = Target(tmp_path / "cfg-repo")
    repo.commit({"README": "x\n"})
    org_path = tmp_path / "org.yaml"
    org_path.write_text(yaml.safe_dump(org))
    return load_config(org_policy=org_path, repo_root=repo.root, default_branch="main",
                       env={}, args={}, pr_head=None)


def test_config_check_rejects_s3_store(tmp_path):
    with pytest.raises(ConfigError, match="context.store: s3 is not implemented"):
        _load(tmp_path, {"context": {"store": "s3", "s3_uri": "s3://bucket/prefix"}})


@pytest.mark.parametrize("path", ["", "relative/dir"])
def test_config_check_rejects_path_store_without_absolute_path(tmp_path, path):
    with pytest.raises(ConfigError, match="context.path"):
        _load(tmp_path, {"context": {"store": "path", "path": path}})


def test_config_check_accepts_git_and_path(tmp_path):
    assert _load(tmp_path, {}).values["context"]["store"] == "git"
    cfg = _load(tmp_path / "p", {"context": {"store": "path", "path": str(tmp_path / "s")}})
    assert cfg.values["context"]["store"] == "path"
