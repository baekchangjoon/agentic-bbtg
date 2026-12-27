"""The commit check (`harness/context_store/commit_check.py`) without Docker: the git commands it asks for run with the
local git in a temporary repository (global configuration switched off), with the flags the executor uses. Only the
place they run differs from a real commit (the executor's git container); test_context_commit.py covers that path.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.context_store import commit_check
from harness.context_store.commit_check import (ALL_PATHS, TracesProblem, blob_id, can_be_left_out,
                                                check_staged_traces, parse_cat_file_batch, read_archive_files)
from harness.sandbox import CommandResult
from harness.tools.executor import GIT_BASE

RUN_ID = "run-1234abcd"
OLD_RUN = "run-0ld0ld00"
ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


class LocalGit:
    """`run`, `read_output` and `read_blobs` as the executor gives them, over a local repository."""

    def __init__(self, repo: Path):
        self.repo = repo
        self.base = [str(repo) if part == "/work" else part.replace("=/work", f"={repo}") for part in GIT_BASE]
        self.blob_reads: list[list[str]] = []
        self.fail_blobs = False

    def git(self, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([*self.base, *args], input=stdin, capture_output=True, env=ENV)

    def run(self, *args: str) -> CommandResult:
        done = self.git(*args)
        return CommandResult(done.returncode, done.stdout.decode("utf-8", errors="replace"), False, False)

    def read_output(self, *args: str) -> bytes | None:
        done = self.git(*args)
        return done.stdout if done.returncode == 0 else None

    def read_blobs(self, oids) -> dict[str, bytes]:
        oids = list(oids)
        self.blob_reads.append(oids)
        if self.fail_blobs:
            raise RuntimeError("the output could not be taken out whole")
        done = self.git("cat-file", "--batch", stdin="".join(f"{oid}\n" for oid in oids).encode())
        return parse_cat_file_batch(done.stdout)


def plain_git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], input=stdin, capture_output=True, check=True,
                          env=ENV).stdout.decode()


@pytest.fixture
def repo(tmp_path):
    def make(object_format: str = "sha1", first_commit: bool = True) -> Path:
        path = tmp_path / f"repo-{object_format}-{first_commit}"
        path.mkdir()
        plain_git(path, "init", "-q", f"--object-format={object_format}")
        plain_git(path, "config", "user.email", "t@example.invalid")
        plain_git(path, "config", "user.name", "t")
        if first_commit:
            (path / "README.md").write_text("# target\n")
            plain_git(path, "add", "-A")
            plain_git(path, "commit", "-q", "-m", "init")
        return path

    return make


def policy(format_check="enforce", service=None):
    return SimpleNamespace(context=SimpleNamespace(format_check=format_check, service=service,
                                                   on_invalid_traces="refuse_commit"))


def manifest(run_id=RUN_ID, **changes) -> dict:
    data = {
        "format": "bbtg.manifest", "format_version": 1, "service": "order-service",
        "written_by": {"run_id": run_id, "agent_id": "w1"}, "written_at": "2026-12-27T10:00:00.000+00:00",
        "targets": [{"endpoint": "POST /orders", "tests": ["OrderApiTest#creates"], "status": "protected"}],
        "protection": {"covered": "POST /orders", "gaps": [], "stopped_because": "test"},
    }
    data.update(changes)
    return data


def note(run_id=RUN_ID, **changes) -> dict:
    data = {"format": "bbtg.note", "format_version": 1, "title": "t", "about": ["order-service"], "body": "b",
            "basis": "code", "status": "current", "written_by": {"run_id": run_id, "agent_id": "w1"}}
    data.update(changes)
    return data


def put(repo: Path, relative: str, content) -> bytes:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content if isinstance(content, bytes) else (content if isinstance(content, str) else json.dumps(content)).encode()
    path.write_bytes(data)
    return data


def stage(repo: Path) -> None:
    plain_git(repo, "add", "-A", "-f")


def commit(repo: Path) -> None:
    stage(repo)
    plain_git(repo, "commit", "-q", "-m", "earlier")


def check(repo: Path, own: dict | None = None, **policy_args):
    local = LocalGit(repo)
    tree, problems = check_staged_traces(local.run, local.read_output, local.read_blobs, policy(**policy_args), RUN_ID,
                                         own or {})
    return tree, problems, local


def paths(problems) -> list[str]:
    return [found.path for found in problems]


# --- REQ-186 ---------------------------------------------------------------------------------------------------------

def test_req186_a_valid_manifest_and_note_pass_and_the_tree_is_the_staged_one(repo):
    path = repo()
    put(path, ".bbtg/manifest.json", manifest())
    put(path, ".bbtg/notes/a.json", note())
    stage(path)
    tree, problems, _ = check(path)
    assert problems == [] and tree == plain_git(path, "write-tree").strip()


@pytest.mark.parametrize("content, words", [("{not json", "not JSON"), (json.dumps(manifest(protection={"covered": 3})),
                                                                          "protection")])
def test_req186_a_broken_manifest_is_a_problem(repo, content, words):
    path = repo()
    put(path, ".bbtg/manifest.json", content)
    stage(path)
    _, problems, _ = check(path)
    assert paths(problems) and set(paths(problems)) == {".bbtg/manifest.json"}
    assert any(words in found.problem for found in problems)


@pytest.mark.parametrize("relative", [".bbtg/other.txt", ".bbtg/notes/deep/x.json", ".bbtg/notes/x.txt",
                                      ".bbtg/runs/x.txt", ".bbtg/notes/.json"])
def test_req186_a_place_not_agreed_is_a_problem_and_its_removal_is_not(repo, relative):
    path = repo()
    put(path, relative, "{}")
    stage(path)
    assert paths(check(path)[1]) == [relative]
    commit(path)
    (path / relative).unlink()
    stage(path)
    assert check(path)[1] == []


@pytest.mark.parametrize("change", ["edit", "remove"])
@pytest.mark.parametrize("relative", [f".bbtg/runs/{OLD_RUN}.json", f".bbtg/decisions/{OLD_RUN}.jsonl"])
def test_req186_another_runs_record_may_not_change(repo, change, relative):
    path = repo()
    put(path, relative, "{}\n")
    commit(path)
    if change == "edit":
        put(path, relative, "{} \n")
    else:
        (path / relative).unlink()
    stage(path)
    _, problems, _ = check(path, format_check="off")   # also with the format check off
    assert paths(problems) == [relative] and "another run's record" in problems[0].problem


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_req186_this_runs_own_records_must_be_what_the_harness_placed(repo, object_format):
    path = repo(object_format)
    run_record, decisions = f".bbtg/runs/{RUN_ID}.json", f".bbtg/decisions/{RUN_ID}.jsonl"
    placed = {run_record: put(path, run_record, '{"run_id": "x"}\n'), decisions: put(path, decisions, '{"kind": "a"}\n')}
    stage(path)
    assert check(path, placed)[1] == []
    put(path, decisions, '{"kind": "forged"}\n')   # overwritten after the harness placed it
    stage(path)
    _, problems, _ = check(path, placed, format_check="off")
    assert paths(problems) == [decisions] and "differs from what the harness placed" in problems[0].problem
    _, problems, _ = check(path, {run_record: placed[run_record]})   # not placed by the harness at all
    assert paths(problems) == [decisions] and "did not place" in problems[0].problem


def test_req186_this_runs_own_record_removed_after_it_was_placed_is_a_problem(repo):
    path = repo()
    decisions = f".bbtg/decisions/{RUN_ID}.jsonl"
    placed = {decisions: put(path, decisions, "{}\n")}
    commit(path)   # a first commit of this run already holds it
    (path / decisions).unlink()
    stage(path)
    _, problems, _ = check(path, placed)
    assert paths(problems) == [decisions] and "removed" in problems[0].problem


def test_req186_a_file_named_like_the_folder_at_the_top_is_a_problem(repo):
    path = repo()
    put(path, ".bbtg", "{}")
    stage(path)
    _, problems, _ = check(path)
    assert paths(problems) == [".bbtg"] and "must be a folder" in problems[0].problem
    assert not can_be_left_out(".bbtg", RUN_ID)


@pytest.mark.parametrize("name", [".BBTG", ".bbtg.", ".bbtg ", ".bb\u200ctg", ".bbtg\\manifest.json"])
def test_req186_a_variant_of_the_folder_name_is_a_problem(repo, name):
    path = repo()
    target = name if "\\" in name else f"{name}/manifest.json"
    put(path, target, manifest())
    stage(path)
    _, problems, _ = check(path)
    assert paths(problems) == [name] and "variant" in problems[0].problem


def test_req186_a_link_under_the_folder_is_a_problem(repo):
    path = repo()
    (path / ".bbtg/notes").mkdir(parents=True)
    (path / ".bbtg/notes/x.json").symlink_to("../../README.md")
    stage(path)
    _, problems, _ = check(path)
    assert paths(problems) == [".bbtg/notes/x.json"] and "regular file" in problems[0].problem


@pytest.mark.parametrize("where", [".bbtg", ".bbtg/notes/sub.json"])
def test_req186_a_gitlink_is_reported_even_when_gitmodules_says_ignore_all(repo, where):
    path = repo()
    head = plain_git(path, "rev-parse", "HEAD").strip()
    put(path, ".gitmodules", f'[submodule "s"]\n\tpath = {where}\n\turl = ./x\n\tignore = all\n')
    plain_git(path, "config", "diff.ignoreSubmodules", "all")
    commit(path)
    plain_git(path, "update-index", "--add", "--cacheinfo", f"160000,{head},{where}")
    _, problems, _ = check(path)
    assert paths(problems) == [where]


def test_req186_a_mode_only_change_of_a_manifest_is_still_checked(repo):
    path = repo()
    put(path, ".bbtg/manifest.json", {"protection": {"covered": ["old"]}})   # v0, unchanged it passes
    commit(path)
    stage(path)
    assert check(path)[1] == []
    plain_git(path, "update-index", "--chmod=+x", ".bbtg/manifest.json")
    _, problems, _ = check(path)
    assert paths(problems) == [".bbtg/manifest.json"] and "not marked" in problems[0].problem


@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("attributes", [".bbtg/manifest.json text eol=crlf\n",
                                        ".bbtg/manifest.json text working-tree-encoding=UTF-16\n"])
def test_req186_gitattributes_do_not_change_the_verdict(repo, valid, attributes):
    """The blob is checked, not a checkout of it: the verdict follows what is committed."""
    path = repo()
    put(path, ".gitattributes", attributes)
    commit(path)
    text = json.dumps(manifest() if valid else manifest(protection={"covered": 3}))
    put(path, ".bbtg/manifest.json", text.encode("utf-16") if "UTF-16" in attributes else text.replace("\n", "\r\n"))
    stage(path)
    committed = plain_git(path, "cat-file", "blob", ":.bbtg/manifest.json")
    assert json.loads(committed) == json.loads(text)   # git converted on add: the blob is UTF-8 with LF
    _, problems, _ = check(path)
    assert (problems == []) is valid


def test_req186_a_thousand_changed_notes_are_all_judged(repo):
    path = repo()
    for index in range(1000):
        put(path, f".bbtg/notes/n{index:04d}.json", note(body=f"note {index}"))
    put(path, ".bbtg/notes/n0999.json", note(status="maybe"))
    stage(path)
    _, problems, local = check(path)
    assert paths(problems) == [".bbtg/notes/n0999.json"]
    assert len(local.blob_reads) == 1 and len(local.blob_reads[0]) == 1000   # one read, every changed blob


def test_req186_only_the_changed_files_are_read(repo):
    path = repo()
    for index in range(5):
        put(path, f".bbtg/notes/old{index}.json", {"anything": index})   # older items, left as they are
    commit(path)
    put(path, ".bbtg/notes/new.json", note())
    stage(path)
    _, problems, local = check(path)
    assert problems == [] and len(local.blob_reads) == 1 and len(local.blob_reads[0]) == 1


def test_req186_a_file_too_large_to_check_is_not_read(repo):
    path = repo()
    put(path, ".bbtg/manifest.json", json.dumps(manifest(notes="x" * commit_check.FILE_READ_LIMIT)))
    stage(path)
    _, problems, local = check(path)
    assert paths(problems) == [".bbtg/manifest.json"] and "too large" in problems[0].problem
    assert local.blob_reads == []


def test_req186_more_than_the_total_cap_is_a_problem_of_the_folder(repo, monkeypatch):
    path = repo()
    put(path, ".bbtg/notes/a.json", note())
    put(path, ".bbtg/notes/b.json", note())
    stage(path)
    monkeypatch.setattr(commit_check, "TOTAL_READ_LIMIT", 100)
    _, problems, _ = check(path)
    assert paths(problems) == [".bbtg"] and "too large" in problems[0].problem


def test_req186_blobs_that_cannot_be_read_are_a_problem_of_the_folder(repo):
    path = repo()
    put(path, ".bbtg/manifest.json", manifest())
    stage(path)
    local = LocalGit(path)
    local.fail_blobs = True
    _, problems = check_staged_traces(local.run, local.read_output, local.read_blobs, policy(), RUN_ID, {})
    assert paths(problems) == [".bbtg"]


def test_req186_blobs_that_do_not_hash_to_their_id_are_a_problem(repo):
    path = repo()
    put(path, ".bbtg/manifest.json", manifest())
    stage(path)
    local = LocalGit(path)
    forged = lambda oids: {oid: json.dumps(manifest()).encode() + b" " for oid in oids}
    _, problems = check_staged_traces(local.run, local.read_output, forged, policy(), RUN_ID, {})
    assert paths(problems) == [".bbtg/manifest.json"] and "as it is committed" in problems[0].problem


def test_req186_a_listing_that_cannot_be_taken_out_whole_is_a_problem(repo):
    path = repo()
    put(path, ".bbtg/manifest.json", manifest())
    stage(path)
    local = LocalGit(path)
    top_only = lambda *args: None if "-r" in args else local.read_output(*args)
    _, problems = check_staged_traces(local.run, top_only, local.read_blobs, policy(), RUN_ID, {})
    assert paths(problems) == [".bbtg"]
    _, problems = check_staged_traces(local.run, lambda *args: None, local.read_blobs, policy(), RUN_ID, {})
    assert paths(problems) == [ALL_PATHS] and not can_be_left_out(ALL_PATHS, RUN_ID)


def test_req186_the_first_commit_is_checked_too(repo):
    path = repo(first_commit=False)
    put(path, ".bbtg/other.txt", "x")
    put(path, "a.txt", "x")
    stage(path)
    tree, problems, _ = check(path)
    assert tree and paths(problems) == [".bbtg/other.txt"]


def test_req186_no_change_under_the_folder_reads_nothing(repo):
    path = repo()
    put(path, "a.txt", "x")
    stage(path)
    _, problems, local = check(path)
    assert problems == [] and local.blob_reads == []


# --- REQ-187 ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("data, words", [({"protection": {"covered": ["new"]}}, "not marked"),
                                         (manifest(format_version=2), "newer"),
                                         (manifest(format_version=0), "not the current version"),
                                         (manifest(run_id=OLD_RUN), "written_by")])
def test_req187_a_changed_manifest_must_be_the_newest_format_of_this_run(repo, data, words):
    path = repo()
    put(path, ".bbtg/manifest.json", {"protection": {"covered": ["old"]}})
    commit(path)
    put(path, ".bbtg/manifest.json", data)
    stage(path)
    _, problems, _ = check(path)
    assert paths(problems) and any(words in found.problem for found in problems)


def test_req187_a_manifest_must_name_the_policys_service(repo):
    path = repo()
    put(path, ".bbtg/manifest.json", manifest())
    stage(path)
    _, problems, _ = check(path, service="payment-service")
    assert any("service" in found.problem for found in problems)


# --- REQ-247 ---------------------------------------------------------------------------------------------------------

def test_req247_with_the_format_check_off_the_format_is_not_read_but_places_still_count(repo):
    path = repo()
    put(path, ".bbtg/manifest.json", "{not json")
    stage(path)
    _, problems, local = check(path, format_check="off")
    assert problems == [] and local.blob_reads == []
    put(path, ".bbtg/other.txt", "x")
    stage(path)
    assert paths(check(path, format_check="off")[1]) == [".bbtg/other.txt"]


# --- REQ-248: what may be left out ----------------------------------------------------------------------------------

def test_req248_the_folder_the_listing_and_this_runs_records_are_never_left_out():
    assert can_be_left_out(".bbtg/manifest.json", RUN_ID) and can_be_left_out(".BBTG", RUN_ID)
    assert can_be_left_out(f".bbtg/runs/{OLD_RUN}.json", RUN_ID)
    for path in (".bbtg", ALL_PATHS, f".bbtg/runs/{RUN_ID}.json", f".bbtg/decisions/{RUN_ID}.jsonl"):
        assert not can_be_left_out(path, RUN_ID)


# --- the readers -----------------------------------------------------------------------------------------------------

def test_req186_cat_file_batch_output_is_read_exactly():
    stream = b"a" * 40 + b" blob 3\nx\ny\n" + b"b" * 40 + b" missing\n" + b"c" * 40 + b" tree 1\nz\n"
    assert parse_cat_file_batch(stream) == {"a" * 40: b"x\ny"}
    with pytest.raises(ValueError):
        parse_cat_file_batch(b"a" * 40 + b" blob 10\nshort\n")


def test_req186_blob_ids_match_git(repo, tmp_path):
    for object_format in ("sha1", "sha256"):
        path = repo(object_format)
        data = b"some bytes\n\x00\xff"
        (tmp_path / "f").write_bytes(data)
        assert blob_id(data, object_format) == plain_git(path, "hash-object", str(tmp_path / "f")).strip()


def test_req186_archive_files_are_read_in_memory_regular_files_only_and_capped():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("./out")
        info.size = 3
        archive.addfile(info, io.BytesIO(b"abc"))
        link = tarfile.TarInfo("./link")
        link.type, link.linkname = tarfile.SYMTYPE, "out"
        archive.addfile(link)
    buffer.seek(0)
    assert read_archive_files(buffer, 100) == {"out": b"abc"}
    buffer.seek(0)
    with pytest.raises(commit_check.TooLarge):
        read_archive_files(buffer, 2)
