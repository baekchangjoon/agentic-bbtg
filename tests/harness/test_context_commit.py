"""The check before a commit (Task 10): what changed under .bbtg/ is checked in the tree that is about to be committed.

The Docker tests build an executor the way tests/harness/test_commit.py does and write into the working folder from
the host or through run_command; both are what a shell command in the sandbox can do. The unit tests at the end drive
`check_staged_traces` and the in-memory tar reader with stand-ins.
"""
from __future__ import annotations

import io
import json
import subprocess
import tarfile

import pytest

from harness.context_store import commit_check
from harness.context_store.commit_check import TracesProblem, check_staged_traces, read_traces_archive
from harness.context_store.limits import READ_LIMIT
from harness.sandbox import CommandResult
from tests.harness.conftest import git, write_policy

VERIFY = {"verify_command": "true", "message": "m"}
DECISION = {"subject": "s", "background": "b", "rationale": "r", "chosen": "c"}
OLD_RUN = "run-0ld0ld00"
SECRET = "s3cr3t-commit-check-value"


def head(workdir):
    return git(workdir, "rev-parse", "HEAD")


def committed_files(workdir, sha):
    return git(workdir, "show", "--name-only", "--format=", sha).split()


def staged(workdir):
    return git(workdir, "diff", "--cached", "--name-only")


def manifest(run_id: str, **changes) -> dict:
    data = {
        "format": "bbtg.manifest", "format_version": 1, "service": "order-service",
        "written_by": {"run_id": run_id, "agent_id": "w1"}, "written_at": "2026-12-27T10:00:00.000+00:00",
        "targets": [{"endpoint": "POST /orders", "tests": ["OrderApiTest#creates"], "status": "protected"}],
        "protection": {"covered": "POST /orders", "gaps": [], "stopped_because": "test"},
    }
    data.update(changes)
    return {key: value for key, value in data.items() if value is not None}


def note(run_id: str, **changes) -> dict:
    data = {"format": "bbtg.note", "format_version": 1, "title": "order calls pay", "about": ["order-service"],
            "body": "order-service calls POST /pay", "basis": "OrderService.place", "status": "current",
            "written_by": {"run_id": run_id, "agent_id": "w1"}, "written_at": "2026-12-27T10:00:00.000+00:00"}
    data.update(changes)
    return data


def put(workdir, relative: str, content) -> None:
    path = workdir / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


def commit_in_head(workdir, files: dict) -> None:
    for relative, content in files.items():
        put(workdir, relative, content)
    git(workdir, "add", "-A", "-f")
    git(workdir, "commit", "-q", "-m", "earlier")


def old_records() -> dict:
    return {f".bbtg/runs/{OLD_RUN}.json": json.dumps({"run_id": OLD_RUN}) + "\n",
            f".bbtg/decisions/{OLD_RUN}.jsonl": json.dumps({"kind": "decision", "run_id": OLD_RUN}) + "\n"}


def problem_paths(out) -> list[str]:
    return [found["path"] for found in out.get("traces_problems", [])]


def assert_refused(out, workdir, before, path_prefix: str) -> None:
    assert out["ok"] is True and out["committed"] is False, out
    assert head(workdir) == before
    assert "nothing was committed" in out["error"]
    assert any(path.startswith(path_prefix) for path in problem_paths(out)), out
    assert all(found["problem"] for found in out["traces_problems"])
    assert staged(workdir) == ""   # nothing is left staged after the refusal


# --- REQ-186: every file changed under .bbtg/ is checked before the commit ------------------------------------------

@pytest.mark.docker
def test_req186_a_manifest_a_shell_wrote_against_the_format_stops_the_commit(executor):
    workdir = executor.ctx.workdir
    before = head(workdir)
    broken = json.dumps(manifest(executor.ctx.run_id, protection={"covered": 3}))
    shell = executor.call("run_command", {"command": f"mkdir -p /work/.bbtg && printf '%s' '{broken}' > /work/.bbtg/manifest.json"})
    assert shell["exit_code"] == 0
    (workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/manifest.json")
    assert any("protection" in found["problem"] for found in out["traces_problems"]), out
    assert (workdir / "a.txt").exists() and (workdir / ".bbtg/manifest.json").exists()   # the working folder is kept


@pytest.mark.docker
def test_req186_a_manifest_that_is_not_json_stops_the_commit(executor):
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, ".bbtg/manifest.json", "{not json")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/manifest.json")
    assert any("JSON" in found["problem"] for found in out["traces_problems"])


@pytest.mark.docker
def test_req186_a_note_a_shell_wrote_against_the_format_stops_the_commit(executor):
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, ".bbtg/notes/x.json", note(executor.ctx.run_id, status="maybe"))
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/notes/x.json")


@pytest.mark.docker
@pytest.mark.parametrize("change", ["edit_run", "remove_run", "edit_decisions", "remove_decisions"])
def test_req186_another_runs_record_changed_or_removed_stops_the_commit(executor, change):
    workdir = executor.ctx.workdir
    commit_in_head(workdir, old_records())
    before = head(workdir)
    target = workdir / (f".bbtg/runs/{OLD_RUN}.json" if "run" in change.split("_")[1] else
                        f".bbtg/decisions/{OLD_RUN}.jsonl")
    if change.startswith("edit"):
        target.write_text(target.read_text() + " ")
    else:
        target.unlink()
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, str(target.relative_to(workdir)))


@pytest.mark.docker
@pytest.mark.parametrize("relative", [".bbtg/other.txt", ".bbtg/notes/deep/x.json", ".bbtg/notes/x.txt",
                                      ".bbtg/runs/other-run.txt"])
def test_req186_a_file_at_a_place_not_agreed_stops_the_commit(executor, relative):
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, relative, "{}")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, relative)


@pytest.mark.docker
def test_req186_only_the_runs_own_records_and_a_test_file_commit(executor):
    workdir = executor.ctx.workdir
    executor.records.write_run({"request": "r"})   # entry.run writes it when the run starts
    executor.call("record_decision", DECISION)
    (workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    files = committed_files(workdir, out["commit"])
    run_id = executor.ctx.run_id
    assert {"a.txt", f".bbtg/decisions/{run_id}.jsonl", f".bbtg/runs/{run_id}.json"} <= set(files)
    assert "traces_problems" not in out and "traces_left_out" not in out


@pytest.mark.docker
def test_req186_the_tree_committed_is_the_tree_checked(executor, monkeypatch):
    """A hook overwrites the manifest in the working folder right after the check: the commit holds what was checked."""
    workdir = executor.ctx.workdir
    good = manifest(executor.ctx.run_id)
    put(workdir, ".bbtg/manifest.json", good)
    real = commit_check.check_staged_traces

    def then_overwrite(*args, **kwargs):
        found = real(*args, **kwargs)
        (workdir / ".bbtg/manifest.json").write_text("{not json", encoding="utf-8")
        return found

    monkeypatch.setattr("harness.tools.executor.check_staged_traces", then_overwrite)
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    assert json.loads(git(workdir, "show", f"{out['commit']}:.bbtg/manifest.json")) == good


@pytest.mark.docker
def test_req186_an_index_changed_after_the_check_is_not_committed(executor, monkeypatch):
    workdir = executor.ctx.workdir
    before = head(workdir)
    (workdir / "a.txt").write_text("x")
    real = commit_check.check_staged_traces

    def then_stage(*args, **kwargs):
        found = real(*args, **kwargs)
        put(workdir, ".bbtg/sneaked.txt", "unchecked")
        git(workdir, "add", "-f", ".bbtg/sneaked.txt")
        return found

    monkeypatch.setattr("harness.tools.executor.check_staged_traces", then_stage)
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is False, out
    assert head(workdir) == before and staged(workdir) == ""
    assert "changed after it was checked" in out["error"]


@pytest.mark.docker
@pytest.mark.parametrize("folder", [".BBTG", ".bbtg."])
def test_req186_a_variant_of_the_folder_name_stops_the_commit(executor, folder):
    """On macOS .BBTG is the same folder as .bbtg; the variant does not pass even with a valid manifest."""
    workdir = executor.ctx.workdir
    before = head(workdir)
    body = json.dumps(manifest(executor.ctx.run_id))
    shell = executor.call("run_command", {"command": f"mkdir -p '/work/{folder}' && printf '%s' '{body}' > '/work/{folder}/manifest.json'"})
    assert shell["exit_code"] == 0
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is False, out
    assert head(workdir) == before
    assert any(path.startswith(folder) and path != ".bbtg" for path in problem_paths(out)), out


@pytest.mark.docker
def test_req186_a_link_under_the_traces_folder_stops_the_commit(executor):
    workdir = executor.ctx.workdir
    before = head(workdir)
    (workdir / ".bbtg/notes").mkdir(parents=True)
    (workdir / ".bbtg/notes/x.json").symlink_to("../../README.md")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/notes/x.json")
    assert any("regular file" in found["problem"] for found in out["traces_problems"])


@pytest.mark.docker
def test_req186_a_valid_manifest_longer_than_the_output_limit_commits(executor):
    workdir = executor.ctx.workdir
    long_notes = "긴 메모. " * 6000
    data = manifest(executor.ctx.run_id, notes=long_notes)
    assert len(json.dumps(data, ensure_ascii=False)) > 20000
    put(workdir, ".bbtg/manifest.json", json.dumps(data, ensure_ascii=False))
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    assert json.loads(git(workdir, "show", f"{out['commit']}:.bbtg/manifest.json"))["notes"] == long_notes


@pytest.mark.docker
def test_req186_a_manifest_too_large_to_check_stops_the_commit(executor):
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, ".bbtg/manifest.json", manifest(executor.ctx.run_id, notes="x" * ((READ_LIMIT + 1) * 4)))
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/manifest.json")
    assert any("too large" in found["problem"] for found in out["traces_problems"])


@pytest.mark.docker
def test_req186_removing_the_manifest_commits(executor):
    workdir = executor.ctx.workdir
    commit_in_head(workdir, {".bbtg/manifest.json": json.dumps({"protection": {"covered": ["old"]}})})
    (workdir / ".bbtg/manifest.json").unlink()
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    assert ".bbtg/manifest.json" in committed_files(workdir, out["commit"])
    assert ".bbtg/manifest.json" not in git(workdir, "ls-files").split()


@pytest.mark.docker
def test_req186_no_host_path_or_secret_in_the_answer(executor_with_policy, project_root, monkeypatch):
    monkeypatch.setenv("BBTG_TEST_TOKEN", SECRET)
    write_policy(project_root, secrets={"env_names": ["BBTG_TEST_TOKEN"]})
    executor = executor_with_policy()
    workdir = executor.ctx.workdir
    defect = {"class": "A", "endpoint": "GET /a", "basis": SECRET + " " + "y" * 400}
    put(workdir, ".bbtg/manifest.json", manifest(executor.ctx.run_id, suspected_defects=[defect]))
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is False, out
    text = json.dumps(out, ensure_ascii=False)
    assert SECRET not in text and str(workdir) not in text and str(executor.ctx.state_dir) not in text
    assert all(len(found["problem"]) <= 200 for found in out["traces_problems"])
    assert SECRET not in executor.records.decisions_path.read_text(encoding="utf-8")


# --- REQ-187: only changed files must be in the newest format -------------------------------------------------------

@pytest.mark.docker
def test_req187_an_old_manifest_left_as_it_was_does_not_stop_the_commit(executor):
    workdir = executor.ctx.workdir
    commit_in_head(workdir, {".bbtg/manifest.json": json.dumps({"protection": {"covered": ["old"]}}), **old_records()})
    executor.call("record_decision", DECISION)
    (workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    assert "a.txt" in committed_files(workdir, out["commit"])


@pytest.mark.docker
def test_req187_a_changed_manifest_without_a_format_stops_the_commit(executor):
    workdir = executor.ctx.workdir
    commit_in_head(workdir, {".bbtg/manifest.json": json.dumps({"protection": {"covered": ["old"]}})})
    before = head(workdir)
    put(workdir, ".bbtg/manifest.json", {"protection": {"covered": ["new"]}})
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/manifest.json")


@pytest.mark.docker
def test_req187_a_format_version_newer_than_known_stops_the_commit(executor):
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, ".bbtg/manifest.json", manifest(executor.ctx.run_id, format_version=2))
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/manifest.json")
    assert any("newer" in found["problem"] for found in out["traces_problems"])


@pytest.mark.docker
def test_req187_a_changed_manifest_written_by_another_run_stops_the_commit(executor):
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, ".bbtg/manifest.json", manifest(OLD_RUN))
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/manifest.json")
    assert any("written_by" in found["problem"] for found in out["traces_problems"])


@pytest.mark.docker
def test_req187_a_changed_manifest_must_name_the_policys_service(executor_with_policy):
    executor = executor_with_policy(context={"service": "payment-service"})
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, ".bbtg/manifest.json", manifest(executor.ctx.run_id))
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/manifest.json")
    assert any("service" in found["problem"] for found in out["traces_problems"])


# --- REQ-247: with the format check off, the format is not looked at; the rest still is -----------------------------

@pytest.mark.docker
def test_req247_with_the_format_check_off_a_broken_manifest_commits(executor_with_policy):
    executor = executor_with_policy(context={"format_check": "off"})
    workdir = executor.ctx.workdir
    put(workdir, ".bbtg/manifest.json", "{not json")
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    assert git(workdir, "show", f"{out['commit']}:.bbtg/manifest.json") == "{not json"


@pytest.mark.docker
@pytest.mark.parametrize("change", ["other_place", "other_run"])
def test_req247_with_the_format_check_off_other_places_and_runs_still_stop_the_commit(executor_with_policy, change):
    executor = executor_with_policy(context={"format_check": "off"})
    workdir = executor.ctx.workdir
    commit_in_head(workdir, old_records())
    before = head(workdir)
    if change == "other_place":
        put(workdir, ".bbtg/other.txt", "x")
        expected = ".bbtg/other.txt"
    else:
        expected = f".bbtg/runs/{OLD_RUN}.json"
        put(workdir, expected, "changed")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, expected)


# --- REQ-248: refuse or leave out is the policy's -------------------------------------------------------------------

def _leave_out_case(executor, in_head: bool):
    workdir = executor.ctx.workdir
    earlier = manifest(OLD_RUN)
    if in_head:
        commit_in_head(workdir, {".bbtg/manifest.json": json.dumps(earlier)})
    put(workdir, ".bbtg/manifest.json", "{not json")
    (workdir / "FooIT.java").write_text("class FooIT {}")
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    files = committed_files(workdir, out["commit"])
    assert "FooIT.java" in files
    if in_head:
        assert json.loads(git(workdir, "show", f"{out['commit']}:.bbtg/manifest.json")) == earlier
    else:
        assert ".bbtg/manifest.json" not in git(workdir, "ls-tree", "-r", "--name-only", out["commit"]).split()
    assert (workdir / ".bbtg/manifest.json").read_text(encoding="utf-8") == "{not json"   # the folder is not touched
    assert [found["path"] for found in out["traces_left_out"]] == [".bbtg/manifest.json"]
    return out


@pytest.mark.docker
@pytest.mark.parametrize("in_head", [True, False])
def test_req248_leave_out_commits_the_test_file_and_keeps_the_manifest_at_its_last_state(executor_with_policy, in_head):
    executor = executor_with_policy(context={"on_invalid_traces": "leave_out"})
    _leave_out_case(executor, in_head)


@pytest.mark.docker
def test_req248_leave_out_under_the_default_roles_with_the_final_check(executor_with_policy):
    """main_role judge_only and the final check on: the left-out file must not count as a change after the check."""
    executor = executor_with_policy(agent={"main_role": "judge_only"}, final_check_enabled=True,
                                    context={"on_invalid_traces": "leave_out"})
    assert executor.role == "judge" and executor.policy.final_check_enabled
    out = _leave_out_case(executor, in_head=True)
    assert out["verified"] is True


@pytest.mark.docker
def test_req248_what_was_left_out_is_in_the_answer_and_the_commit_record(executor_with_policy):
    executor = executor_with_policy(context={"on_invalid_traces": "leave_out"})
    out = _leave_out_case(executor, in_head=False)
    assert out["traces_left_out"][0]["problem"]
    rows = [json.loads(line) for line in executor.records.decisions_path.read_text().splitlines() if line.strip()]
    commits = [row for row in rows if row["kind"] == "commit"]
    assert commits and commits[-1]["traces_left_out"] == out["traces_left_out"]


@pytest.mark.docker
def test_req248_with_the_format_check_off_another_runs_record_is_left_out(executor_with_policy):
    executor = executor_with_policy(context={"format_check": "off", "on_invalid_traces": "leave_out"})
    workdir = executor.ctx.workdir
    commit_in_head(workdir, old_records())
    old = workdir / f".bbtg/runs/{OLD_RUN}.json"
    kept = old.read_text()
    old.write_text("changed")
    (workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    assert git(workdir, "show", f"{out['commit']}:.bbtg/runs/{OLD_RUN}.json") == kept.strip()
    assert old.read_text() == "changed"
    assert [found["path"] for found in out["traces_left_out"]] == [f".bbtg/runs/{OLD_RUN}.json"]


# --- REQ-255: no container is left, whatever way the commit test ends ----------------------------------------------

def _labelled(run_id: str) -> list[str]:
    return subprocess.run(["docker", "ps", "-a", "-q", "--filter", f"label=bbtg-run={run_id}"],
                          capture_output=True, text=True, check=True).stdout.split()


@pytest.mark.docker
def test_req255_commit_tests_leave_no_container(executor_with_policy, monkeypatch):
    from harness.sandbox import Sandbox

    failing = executor_with_policy()
    out = failing.call("request_commit", {"verify_command": "exit 3", "message": "m"})
    assert out["committed"] is False
    assert _labelled(failing.ctx.run_id)   # it did start containers
    Sandbox.remove_for_run(failing.ctx.run_id)   # what the end of a run does (entry._close)
    assert _labelled(failing.ctx.run_id) == []

    def breaks(*args, **kwargs):
        raise RuntimeError("broken on purpose")

    monkeypatch.setattr("harness.tools.executor.check_staged_traces", breaks)
    raising = executor_with_policy()
    (raising.ctx.workdir / "b.txt").write_text("x")
    out = raising.call("request_commit", VERIFY)
    assert out["ok"] is False and "broken on purpose" in out["error"]
    assert staged(raising.ctx.workdir) == ""   # the failure left nothing staged
    Sandbox.remove_for_run(raising.ctx.run_id)
    assert _labelled(raising.ctx.run_id) == []


# --- unit level: the check with stand-ins (no Docker) ---------------------------------------------------------------

class FakeGit:
    """Answers the git commands check_staged_traces runs, from a table of (first args) -> CommandResult."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        for key, answer in self.answers.items():
            if args[:len(key)] == key:
                return answer
        return CommandResult(1, "", False, False)


TREE = "a" * 40
HEAD = "b" * 40


def _policy(format_check="enforce", service=None):
    from types import SimpleNamespace

    return SimpleNamespace(context=SimpleNamespace(format_check=format_check, service=service,
                                                   on_invalid_traces="refuse_commit"))


def test_req186_a_listing_cut_at_the_output_limit_is_a_problem_not_a_pass():
    run = FakeGit({("write-tree",): CommandResult(0, TREE + "\n", False, False),
                   ("rev-parse",): CommandResult(0, HEAD + "\n", False, False),
                   ("diff-tree",): CommandResult(0, "M\0src\0", False, True)})
    tree, problems = check_staged_traces(run, lambda tree: {}, _policy(), "run-1")
    assert tree == TREE
    assert problems and "too many changed paths to check" in problems[0].problem


def test_req186_a_listing_under_the_folder_cut_at_the_output_limit_is_a_problem():
    def run(*args):
        if args[0] == "write-tree":
            return CommandResult(0, TREE + "\n", False, False)
        if args[0] == "rev-parse":
            return CommandResult(0, HEAD + "\n", False, False)
        if "-r" in args:
            return CommandResult(0, ":000000 100644 0000000 1234567 A\0.bbtg/notes/a.json\0", False, True)
        return CommandResult(0, "M\0.bbtg\0", False, False)

    _, problems = check_staged_traces(run, lambda tree: {}, _policy(), "run-1")
    assert problems == [TracesProblem(".bbtg", "too many changed paths under it to check")]


def test_req186_no_change_under_the_folder_reads_no_tree():
    run = FakeGit({("write-tree",): CommandResult(0, TREE + "\n", False, False),
                   ("rev-parse",): CommandResult(0, HEAD + "\n", False, False),
                   ("diff-tree",): CommandResult(0, "A\0a.txt\0", False, False)})

    def never(tree):
        raise AssertionError("read_tree called")

    assert check_staged_traces(run, never, _policy(), "run-1") == (TREE, [])


def _tar(members) -> io.BytesIO:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, kind, data in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            elif kind == "symlink":
                info.type, info.linkname = tarfile.SYMTYPE, data
                archive.addfile(info)
            elif kind == "hardlink":
                info.type, info.linkname = tarfile.LNKTYPE, data
                archive.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                archive.addfile(info)
    buffer.seek(0)
    return buffer


def test_req186_the_tree_is_read_in_memory_and_links_are_not_regular_files():
    archive = _tar([(".", "dir", None), ("./manifest.json", "file", b"{}"), ("./notes", "dir", None),
                    ("./notes/a.json", "symlink", "../manifest.json"), ("./notes/b.json", "hardlink", "manifest.json"),
                    ("./notes/c.json", "fifo", None)])
    files = read_traces_archive(archive, ".bbtg")
    assert files == {".bbtg/manifest.json": b"{}", ".bbtg/notes/a.json": None, ".bbtg/notes/b.json": None,
                     ".bbtg/notes/c.json": None}


def test_req186_a_file_is_read_only_up_to_the_check_limit_and_the_total_is_capped(monkeypatch):
    big = b"x" * (commit_check.FILE_READ_LIMIT + 50)
    files = read_traces_archive(_tar([("./manifest.json", "file", big)]), ".bbtg")
    assert len(files[".bbtg/manifest.json"]) == commit_check.FILE_READ_LIMIT + 1
    monkeypatch.setattr(commit_check, "TOTAL_READ_LIMIT", 10)
    with pytest.raises(commit_check.TreeTooLarge):
        read_traces_archive(_tar([("./a.json", "file", b"123456"), ("./b.json", "file", b"123456")]), ".bbtg")
