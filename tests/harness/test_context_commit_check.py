"""The commit check (`harness/context_store/commit_check.py`) without Docker: the git commands it asks for run with the
local git in a temporary repository (global configuration switched off), with the flags the executor uses. Only the
place they run differs from a real commit (the executor's git container); test_context_commit.py covers that path.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.context_store import commit_check
from harness.context_store.commit_check import (ALL_PATHS, TracesProblem, blob_id, can_be_left_out,
                                                check_staged_traces, parse_cat_file_batch, shown_text)
from harness.context_store.limits import READ_LIMIT
from harness.sandbox import CommandResult, stream_process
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


@pytest.mark.parametrize("letter", ["a", "가"])
def test_req186_an_item_longer_than_one_read_is_a_problem_and_one_as_long_is_not(repo, letter):
    """context_write never replaces an item longer than READ_LIMIT characters, so none is committed."""
    path = repo()
    fill = READ_LIMIT - len(json.dumps(note(body=""), ensure_ascii=False))
    put(path, ".bbtg/notes/fits.json", json.dumps(note(body=letter * fill), ensure_ascii=False))
    put(path, ".bbtg/notes/long.json", json.dumps(note(body=letter * (fill + 1)), ensure_ascii=False))
    stage(path)
    _, problems, _ = check(path)
    assert paths(problems) == [".bbtg/notes/long.json"]
    assert str(READ_LIMIT) in problems[0].problem and str(READ_LIMIT + 1) in problems[0].problem


@pytest.mark.parametrize("name", ["a\\b.json", "bad\x07.json"])
def test_req186_a_note_whose_name_the_store_refuses_is_a_problem_and_its_removal_is_not(repo, name):
    path = repo()
    put(path, f".bbtg/notes/{name}", note())
    stage(path)
    _, problems, _ = check(path)
    assert paths(problems) == [f".bbtg/notes/{name}"] and "the id holds" in problems[0].problem
    commit(path)
    (path / ".bbtg/notes" / name).unlink()
    stage(path)
    assert check(path)[1] == []


def test_req186_the_removal_of_a_variant_of_the_folders_name_is_not_a_problem(repo):
    path = repo()
    put(path, ".BBTG/x.txt", "x")
    commit(path)
    (path / ".BBTG/x.txt").unlink()
    stage(path)
    assert check(path)[1] == []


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


def test_req248_why_a_path_is_not_left_out_is_told_as_a_fact():
    from harness.context_store.commit_check import why_not_left_out
    assert why_not_left_out(".bbtg/manifest.json", RUN_ID) is None
    assert why_not_left_out(f".bbtg/runs/{OLD_RUN}.json", RUN_ID) is None
    reasons = {path: why_not_left_out(path, RUN_ID) for path in
               (".bbtg", ALL_PATHS, f".bbtg/runs/{RUN_ID}.json", f".bbtg/decisions/{RUN_ID}.jsonl")}
    assert "folder" in reasons[".bbtg"]
    assert "listing" in reasons[ALL_PATHS]
    assert "this run's own record" in reasons[f".bbtg/runs/{RUN_ID}.json"]
    assert "this run's own record" in reasons[f".bbtg/decisions/{RUN_ID}.jsonl"]
    for reason in reasons.values():   # what is so, not what to do
        assert "ask again" not in reason and "remove" not in reason.lower(), reason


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


# --- this run's records are looked up in the tree to commit, changed or not ----------------------------------------

def _own_paths():
    return f".bbtg/runs/{RUN_ID}.json", f".bbtg/decisions/{RUN_ID}.jsonl"


def test_req186_this_runs_records_present_and_equal_have_no_problem(repo):
    path = repo()
    run_record, decisions = _own_paths()
    placed = {run_record: put(path, run_record, "{}\n"), decisions: put(path, decisions, '{"kind": "a"}\n')}
    commit(path)   # an earlier commit of this run; unchanged since, so not in the diff
    put(path, "a.txt", "x")
    stage(path)
    assert check(path, placed)[1] == []


def test_req186_this_runs_record_removed_before_the_first_commit_is_a_problem(repo):
    path = repo()
    run_record, decisions = _own_paths()
    placed = {run_record: put(path, run_record, "{}\n"), decisions: put(path, decisions, '{"kind": "a"}\n')}
    (path / decisions).unlink()   # a shell removed it after the harness placed it, before staging
    stage(path)
    _, problems, _ = check(path, placed)
    assert paths(problems) == [decisions] and "missing from the tree" in problems[0].problem
    assert not can_be_left_out(decisions, RUN_ID)


def test_req186_this_runs_record_put_back_to_the_older_commit_is_a_problem(repo):
    path = repo()
    _, decisions = _own_paths()
    put(path, decisions, '{"kind": "first"}\n')
    commit(path)   # the first commit of this run
    placed = {decisions: put(path, decisions, '{"kind": "first"}\n{"kind": "second"}\n')}   # the second publish
    put(path, decisions, '{"kind": "first"}\n')   # put back to HEAD's content: not in the diff
    put(path, "a.txt", "x")
    stage(path)
    _, problems, _ = check(path, placed, format_check="off")
    assert paths(problems) == [decisions] and "differs from what the harness placed" in problems[0].problem


def test_req186_this_runs_record_that_cannot_be_looked_up_is_a_problem(repo):
    path = repo()
    _, decisions = _own_paths()
    placed = {decisions: put(path, decisions, "{}\n")}
    stage(path)
    local = LocalGit(path)
    no_lookup = lambda *args: None if args[0] == "ls-tree" else local.read_output(*args)
    _, problems = check_staged_traces(local.run, no_lookup, local.read_blobs, policy(), RUN_ID, placed)
    assert paths(problems) == [decisions] and "could not be looked up" in problems[0].problem


# --- replace refs are not followed ----------------------------------------------------------------------------------

def _blob(repo: Path, data: bytes) -> str:
    return plain_git(repo, "hash-object", "-w", "--stdin", stdin=data).strip()


def test_req186_a_replace_ref_on_a_blob_does_not_hide_its_real_content(repo):
    path = repo()
    put(path, ".bbtg/notes/x.json", note(status="maybe"))
    stage(path)
    real = plain_git(path, "rev-parse", ":.bbtg/notes/x.json").strip()
    plain_git(path, "replace", real, _blob(path, json.dumps(note()).encode()))
    assert json.loads(plain_git(path, "cat-file", "blob", real))["status"] == "current"   # what a plain git shows
    _, problems, _ = check(path)
    assert paths(problems) == [".bbtg/notes/x.json"] and "status" in problems[0].problem


@pytest.mark.parametrize("subtree", [".bbtg/notes", ".bbtg"])
def test_req186_a_replace_ref_on_a_folder_does_not_hide_what_changed(repo, subtree):
    path = repo()
    put(path, ".bbtg/notes/x.json", note(status="maybe"))
    stage(path)
    tree = plain_git(path, "write-tree").strip()
    real = plain_git(path, "rev-parse", f"{tree}:{subtree}").strip()
    good = _blob(path, json.dumps(note()).encode())
    inner = plain_git(path, "mktree", stdin=f"100644 blob {good}\tx.json\n".encode()).strip()
    stand_in = inner if subtree == ".bbtg/notes" else plain_git(
        path, "mktree", stdin=f"040000 tree {inner}\tnotes\n".encode()).strip()
    plain_git(path, "replace", "-f", real, stand_in)
    _, problems, _ = check(path)
    assert paths(problems) == [".bbtg/notes/x.json"] and "status" in problems[0].problem


# --- a file name that is not UTF-8 -----------------------------------------------------------------------------------

def test_req186_a_problem_at_a_name_that_is_not_utf8_can_be_shown_and_recorded(repo, tmp_path):
    from harness.context import AgentRef
    from harness.records import RecordStore
    from harness.tools.executor import ToolExecutor

    path = repo()
    oid = _blob(path, b"x")
    subprocess.run(["git", "-C", str(path), "update-index", "--add", "--cacheinfo",
                    b"100644," + oid.encode() + b",.bbtg/\xff.txt"], check=True, env=ENV)
    _, problems, _ = check(path)
    assert len(problems) == 1 and "\udcff" in problems[0].path   # held for git as it is
    records = RecordStore(tmp_path / "state", RUN_ID, [])
    shown = ToolExecutor._shown(SimpleNamespace(records=records), problems)
    assert shown[0]["path"] == ".bbtg/\\xff.txt" and json.dumps(shown, ensure_ascii=False).encode("utf-8")
    records.append_commit(AgentRef("main", None, 0), "true", "container", "c" * 40, True, {"ran": False},
                          traces_left_out=shown)
    row = json.loads(records.decisions_path.read_text(encoding="utf-8").splitlines()[-1])
    assert row["traces_left_out"] == shown
    assert shown_text("plain") == "plain"


def test_req186_a_record_row_is_not_lost_to_a_lone_surrogate(tmp_path):
    from harness.context import AgentRef
    from harness.records import RecordStore

    records = RecordStore(tmp_path / "state", RUN_ID, [])
    records.append_tool_call(AgentRef("main", None, 0), "request_commit", {"path": ".bbtg/\udcff.txt"}, {"ok": True})
    rows = records.read_all()
    assert len(rows) == 1 and rows[0]["tool"] == "request_commit"   # written; read back as the same escape
    assert rows[0]["args"]["path"] == ".bbtg/\udcff.txt"


# --- the output of git is streamed, not cut and not staged in a file -------------------------------------------------

def test_req186_a_stream_is_copied_whole_with_its_input(tmp_path):
    with (tmp_path / "out").open("w+b") as out:
        assert stream_process(["cat"], stdin=b"a" * 300_000, out=out, limit=1_000_000, timeout=30) == (0, False)
        out.seek(0)
        assert out.read() == b"a" * 300_000


def test_req186_a_stream_past_its_limit_is_ended_and_said_so(tmp_path):
    with (tmp_path / "out").open("w+b") as out:
        code, over = stream_process(["sh", "-c", "head -c 5000000 /dev/zero"], stdin=None, out=out, limit=1000,
                                    timeout=30)
        assert code is None and over is True and out.tell() <= 1000


def test_req186_a_stream_that_fails_or_hangs_gives_no_success(tmp_path):
    with (tmp_path / "out").open("w+b") as out:
        assert stream_process(["sh", "-c", "echo partial; exit 3"], stdin=None, out=out, limit=1000,
                              timeout=30) == (3, False)
        assert stream_process(["sleep", "30"], stdin=None, out=out, limit=1000, timeout=1) == (None, False)


def test_req186_the_git_output_of_the_executor_fails_closed(monkeypatch):
    from harness.tools.executor import ToolExecutor

    calls = []

    class FakeSandbox:
        def __init__(self, answer):
            self.answer = answer

        def exec_stream(self, argv, *, stdin, out, limit, timeout, env=None):
            calls.append((argv, stdin, env))
            out.write(b"some output")
            return self.answer

    for answer in [(1, False), (None, True)]:
        with pytest.raises(RuntimeError):
            ToolExecutor._git_output(SimpleNamespace(git_sandbox=FakeSandbox(answer)), ("ls-tree", "x"))
    assert ToolExecutor._git_output(SimpleNamespace(git_sandbox=FakeSandbox((0, False))), ("cat-file", "--batch"),
                                    b"oid\n") == b"some output"
    argv, stdin, env = calls[-1]
    assert argv[:4] == ["env", "GIT_NO_REPLACE_OBJECTS=1", "git", "--no-replace-objects"]
    assert argv[-2:] == ["cat-file", "--batch"] and stdin == b"oid\n" and env == {"GIT_NO_REPLACE_OBJECTS": "1"}


# --- a streamed command ends inside the container too, not only its docker client ----------------------------------

def test_req186_a_streamed_command_has_a_time_limit_inside_the_container(monkeypatch):
    """Killing the docker exec client does not end the process it started: the command itself runs under a timeout
    in the container, which ends before the host gives up on the client, on the deadline and after the size bound."""
    from harness import sandbox as sandbox_module

    calls = []

    def fake_stream(argv, *, stdin, out, limit, timeout):
        calls.append((argv, timeout))
        return 0, False

    monkeypatch.setattr(sandbox_module, "stream_process", fake_stream)
    monkeypatch.setattr(sandbox_module.Sandbox, "ensure", lambda self: None)
    box = sandbox_module.Sandbox("run-1234abcd", Path("."), "image", kind="git")
    assert box.exec_stream(["git", "show"], stdin=None, out=None, limit=10, timeout=7.5,
                           env={"A": "1"}) == (0, False)
    argv, host_timeout = calls[-1]
    name_at = argv.index(box.name)
    assert argv[:name_at] == ["docker", "exec", "-i", "-w", "/work", "-e", "A=1"]
    assert argv[name_at + 1:] == ["timeout", "-s", "KILL", "8", "git", "show"]
    assert host_timeout > 8   # the container's own limit comes first


def test_req186_a_streamed_command_killed_by_its_time_limit_gives_no_exit_code(monkeypatch):
    from harness import sandbox as sandbox_module

    monkeypatch.setattr(sandbox_module, "stream_process", lambda argv, **kwargs: (137, False))
    monkeypatch.setattr(sandbox_module.Sandbox, "ensure", lambda self: None)
    box = sandbox_module.Sandbox("run-1234abcd", Path("."), "image", kind="git")
    assert box.exec_stream(["git", "show"], stdin=None, out=None, limit=10, timeout=1) == (None, False)


# --- the files a commit holds, as told back ----------------------------------------------------------------------

def test_req186_the_committed_files_are_streamed_whole_and_shown():
    from harness.tools.executor import ToolExecutor

    fake = SimpleNamespace(_read_output=lambda *args: b".bbtg/a.json\0caf\xff.txt\0",
                           _git=lambda *args: pytest.fail("the cut list is not used when the stream works"))
    listed = ToolExecutor._committed_files(fake, "abc")
    assert listed == {"files": [".bbtg/a.json", "caf\\xff.txt"], "file_count": 2, "files_outside_traces": 1}


def test_req186_a_committed_file_list_that_cannot_be_streamed_is_told_as_incomplete():
    from harness.tools.executor import COMMIT_FILES_SHOWN, ToolExecutor

    asked = []

    def cut_git(*args):
        asked.append(args)
        return 0, ".bbtg/a.json\ncaf\udcff.txt\n" + "".join(f"f{index}\n" for index in range(COMMIT_FILES_SHOWN))

    fake = SimpleNamespace(_read_output=lambda *args: None, _git=cut_git)
    listed = ToolExecutor._committed_files(fake, "abc")
    assert asked == [("show", "--name-only", "--format=", "abc")]
    assert listed["file_list_incomplete"] is True
    assert listed["files"][:2] == [".bbtg/a.json", "caf\\xff.txt"]   # shown the same way as the streamed list
    assert len(listed["files"]) == COMMIT_FILES_SHOWN
    assert listed["file_count"] == COMMIT_FILES_SHOWN + 2 and listed["files_outside_traces"] == COMMIT_FILES_SHOWN + 1
