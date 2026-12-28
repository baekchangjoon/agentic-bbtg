"""The check before a commit (Task 10): what changed under .bbtg/ is checked in the tree that is about to be committed.

The tests build an executor the way tests/harness/test_commit.py does and write into the working folder from the host
or through run_command; both are what a shell command in the sandbox can do. The check itself, with the local git and
no Docker, is in test_context_commit_check.py.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from harness.context_store import commit_check
from harness.context_store.limits import READ_LIMIT
from tests.harness.conftest import git, record_start_of, write_policy, write_test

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
    data = {   # the service is the default one: the folder's name (REQ-193), so that only `changes` can be a problem
        "format": "bbtg.manifest", "format_version": 1, "service": "target-repo",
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
    assert "nothing was committed" in out["error"].lower()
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
    write_test(workdir, "a.txt", "x")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/manifest.json")
    assert any("protection" in found["problem"] for found in out["traces_problems"]), out
    assert (workdir / "src/bbtg/a.txt").exists() and (workdir / ".bbtg/manifest.json").exists()   # the working folder is kept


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
    write_test(workdir, "a.txt", "x")
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    files = committed_files(workdir, out["commit"])
    run_id = executor.ctx.run_id
    assert {"src/bbtg/a.txt", f".bbtg/decisions/{run_id}.jsonl", f".bbtg/runs/{run_id}.json"} <= set(files)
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
    write_test(workdir, "a.txt", "x")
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
    assert "ask again" not in out["error"] and "Stop" not in out["error"]   # a fact, not a procedure


@pytest.mark.docker
@pytest.mark.parametrize("folder", [".BBTG", ".bbtg."])
def test_req186_a_variant_of_the_folder_name_stops_the_commit(executor, folder):
    """On macOS .BBTG is the same folder as .bbtg; the variant does not pass even with a valid manifest."""
    workdir = executor.ctx.workdir
    before = head(workdir)
    body = json.dumps(manifest(executor.ctx.run_id))
    shell = executor.call("run_command", {"command": f"mkdir -p '/work/{folder}' && printf '%s' '{body}' > '/work/{folder}/manifest.json'"})
    assert shell["exit_code"] == 0
    executor.records.publish(workdir)   # where .BBTG is .bbtg, the run's own records land in it as well
    record_start_of(executor.ctx)   # there from the start: a new one outside tests.dir stops the commit earlier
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
    write_test(workdir, "a.txt", "x")
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    assert "src/bbtg/a.txt" in committed_files(workdir, out["commit"])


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
    write_test(workdir, "FooIT.java", "class FooIT {}")
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    files = committed_files(workdir, out["commit"])
    assert "src/bbtg/FooIT.java" in files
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
    write_test(workdir, "a.txt", "x")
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
    write_test(raising.ctx.workdir, "b.txt", "x")
    out = raising.call("request_commit", VERIFY)
    assert out["ok"] is False and "broken on purpose" in out["error"]
    assert staged(raising.ctx.workdir) == ""   # the failure left nothing staged
    Sandbox.remove_for_run(raising.ctx.run_id)
    assert _labelled(raising.ctx.run_id) == []


# --- fix round 1: what a reviewer found missing (Docker) -------------------------------------------------------------

@pytest.mark.docker
@pytest.mark.parametrize("on_invalid", ["refuse_commit", "leave_out"])
def test_req186_a_file_named_like_the_folder_stops_the_commit_and_is_never_left_out(executor_with_policy, on_invalid):
    executor = executor_with_policy(context={"on_invalid_traces": on_invalid})
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, ".bbtg", "{}")   # no record of the run exists yet, so nothing is placed under .bbtg/
    record_start_of(executor.ctx)   # there from the start: a new one outside tests.dir stops the commit earlier
    write_test(workdir, "a.txt", "x")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg")
    assert problem_paths(out) == [".bbtg"]


@pytest.mark.docker
@pytest.mark.parametrize("on_invalid", ["refuse_commit", "leave_out"])
def test_req186_a_repository_at_the_folder_stops_the_commit(executor_with_policy, on_invalid):
    """git adds a repository in the working folder as a gitlink: .bbtg as a gitlink is not a folder."""
    executor = executor_with_policy(context={"on_invalid_traces": on_invalid})
    workdir = executor.ctx.workdir
    before = head(workdir)
    nested = workdir / ".bbtg"
    nested.mkdir()
    git(nested, "init", "-q")
    (nested / "x").write_text("x")
    git(nested, "add", "-A")
    git(nested, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "x")
    record_start_of(executor.ctx)   # there from the start: a new one outside tests.dir stops the commit earlier
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is False, out
    assert head(workdir) == before and ".bbtg" in problem_paths(out)


@pytest.mark.docker
def test_req186_a_mode_only_change_of_a_manifest_is_still_checked(executor):
    workdir = executor.ctx.workdir
    commit_in_head(workdir, {".bbtg/manifest.json": json.dumps({"protection": {"covered": ["old"]}})})
    before = head(workdir)
    (workdir / ".bbtg/manifest.json").chmod(0o755)
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/manifest.json")


@pytest.mark.docker
def test_req248_a_path_that_cannot_be_left_out_refuses_the_commit(executor_with_policy, monkeypatch):
    executor = executor_with_policy(context={"on_invalid_traces": "leave_out"})
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, ".bbtg/manifest.json", "{not json")
    write_test(workdir, "a.txt", "x")
    monkeypatch.setattr(executor, "_leave_out", lambda path: False)
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/manifest.json")
    assert "could not be left out" in out["error"] and ".bbtg/manifest.json" in out["error"], out
    assert out["not_left_out"] == [{"path": ".bbtg/manifest.json", "reason": "git could not take it out of the index"}]


@pytest.mark.docker
def test_req248_the_folder_as_a_whole_is_named_as_not_left_out(executor_with_policy):
    executor = executor_with_policy(context={"on_invalid_traces": "leave_out"})
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, ".bbtg", "{}")
    record_start_of(executor.ctx)   # there from the start: a new one outside tests.dir stops the commit earlier
    write_test(workdir, "a.txt", "x")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg")
    assert "on_invalid_traces is leave_out" in out["error"] and "could not be left out" in out["error"], out
    assert [entry["path"] for entry in out["not_left_out"]] == [".bbtg"]
    assert "folder" in out["not_left_out"][0]["reason"]


@pytest.mark.docker
def test_req186_a_name_with_a_backslash_that_reads_as_the_folder_stops_the_commit(executor):
    workdir = executor.ctx.workdir
    before = head(workdir)
    put(workdir, ".bbtg\\manifest.json", manifest(executor.ctx.run_id))
    record_start_of(executor.ctx)   # there from the start: a new one outside tests.dir stops the commit earlier
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is False, out
    assert head(workdir) == before and problem_paths(out) == [".bbtg\\manifest.json"]


@pytest.mark.docker
@pytest.mark.parametrize("valid", [True, False])
def test_req186_line_end_attributes_do_not_change_the_verdict(executor, valid):
    workdir = executor.ctx.workdir
    commit_in_head(workdir, {".gitattributes": ".bbtg/manifest.json text eol=crlf\n"})
    before = head(workdir)
    data = manifest(executor.ctx.run_id) if valid else manifest(executor.ctx.run_id, protection={"covered": 3})
    put(workdir, ".bbtg/manifest.json", json.dumps(data, indent=2).replace("\n", "\r\n"))
    out = executor.call("request_commit", VERIFY)
    if valid:
        assert out["committed"] is True, out
        assert json.loads(git(workdir, "show", f"{out['commit']}:.bbtg/manifest.json")) == data
    else:
        assert_refused(out, workdir, before, ".bbtg/manifest.json")


@pytest.mark.docker
def test_req186_an_encoding_attribute_does_not_change_the_verdict(executor):
    """The working file is UTF-16; git stores UTF-8. What is checked is what is stored."""
    workdir = executor.ctx.workdir
    commit_in_head(workdir, {".gitattributes": ".bbtg/manifest.json text working-tree-encoding=UTF-16\n"})
    data = manifest(executor.ctx.run_id)
    (workdir / ".bbtg").mkdir(exist_ok=True)
    (workdir / ".bbtg/manifest.json").write_bytes(json.dumps(data).encode("utf-16"))
    out = executor.call("request_commit", VERIFY)
    assert out["committed"] is True, out
    assert json.loads(git(workdir, "show", f"{out['commit']}:.bbtg/manifest.json")) == data


@pytest.mark.docker
@pytest.mark.parametrize("one_broken", [False, True])
def test_req186_a_thousand_changed_notes_are_all_judged(executor, one_broken, monkeypatch):
    workdir = executor.ctx.workdir
    before = head(workdir)
    read = []
    real_read = executor._read_blobs
    monkeypatch.setattr(executor, "_read_blobs", lambda oids: (read.append(list(oids)), real_read(oids))[1])
    for index in range(1000):
        put(workdir, f".bbtg/notes/n{index:04d}.json", note(executor.ctx.run_id, body=f"note {index}"))
    if one_broken:
        put(workdir, ".bbtg/notes/n0500.json", note(executor.ctx.run_id, status="maybe"))
    out = executor.call("request_commit", VERIFY)
    assert len(read) == 1 and len(set(read[0])) == 1000   # every changed note was read and judged
    if one_broken:
        assert out["committed"] is False and head(workdir) == before, out
        assert problem_paths(out) == [".bbtg/notes/n0500.json"]
    else:
        assert out["committed"] is True, out
        in_commit = [path for path in git(workdir, "ls-tree", "-r", "--name-only", out["commit"], "--",
                                          ".bbtg/notes").split("\n") if path]
        assert len(in_commit) == 1000
        # what the agent is told went in is the whole list, not the tail of a cut output
        assert out["file_count"] == len(committed_files(workdir, out["commit"])) >= 1000


@pytest.mark.docker
@pytest.mark.parametrize("on_invalid", ["refuse_commit", "leave_out"])
def test_req186_this_runs_record_overwritten_after_it_was_placed_stops_the_commit(executor_with_policy, monkeypatch,
                                                                                   on_invalid):
    executor = executor_with_policy(context={"on_invalid_traces": on_invalid})
    workdir = executor.ctx.workdir
    before = head(workdir)
    executor.call("record_decision", DECISION)
    own = workdir / f".bbtg/decisions/{executor.ctx.run_id}.jsonl"
    real = executor.records.publish

    def then_forge(where):
        placed = real(where)
        own.write_text('{"kind": "decision", "chosen": "forged"}\n', encoding="utf-8")   # a shell loop, say
        return placed

    monkeypatch.setattr(executor.records, "publish", then_forge)
    write_test(workdir, "a.txt", "x")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, str(own.relative_to(workdir)))


# --- fix round 2: this run's records in the tree, replace refs (Docker) ----------------------------------------------

def _after_publish(executor, monkeypatch, then):
    real = executor.records.publish

    def wrapped(where):
        placed = real(where)
        then()
        return placed

    monkeypatch.setattr(executor.records, "publish", wrapped)


@pytest.mark.docker
def test_req186_this_runs_record_removed_before_staging_stops_the_commit(executor, monkeypatch):
    workdir = executor.ctx.workdir
    before = head(workdir)
    executor.call("record_decision", DECISION)
    own = workdir / f".bbtg/decisions/{executor.ctx.run_id}.jsonl"
    _after_publish(executor, monkeypatch, own.unlink)
    write_test(workdir, "a.txt", "x")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, str(own.relative_to(workdir)))


@pytest.mark.docker
def test_req186_this_runs_record_put_back_to_its_first_commit_stops_the_second(executor, monkeypatch):
    workdir = executor.ctx.workdir
    executor.call("record_decision", DECISION)
    write_test(workdir, "a.txt", "x")
    first = executor.call("request_commit", VERIFY)
    assert first["committed"] is True, first
    own = workdir / f".bbtg/decisions/{executor.ctx.run_id}.jsonl"
    committed = git(workdir, "show", f"HEAD:{own.relative_to(workdir)}") + "\n"
    executor.call("record_decision", DECISION)
    _after_publish(executor, monkeypatch, lambda: own.write_text(committed, encoding="utf-8"))
    write_test(workdir, "b.txt", "x")
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, first["commit"], str(own.relative_to(workdir)))


@pytest.mark.docker
def test_req186_a_replace_ref_does_not_hide_what_is_committed(executor):
    workdir = executor.ctx.workdir
    before = head(workdir)
    broken = json.dumps(note(executor.ctx.run_id, status="maybe"))
    put(workdir, ".bbtg/notes/x.json", broken)
    real = subprocess.run(["git", "-C", str(workdir), "hash-object", "-w", "--stdin"], input=broken.encode(),
                          capture_output=True, check=True).stdout.decode().strip()
    good = subprocess.run(["git", "-C", str(workdir), "hash-object", "-w", "--stdin"],
                          input=json.dumps(note(executor.ctx.run_id)).encode(),
                          capture_output=True, check=True).stdout.decode().strip()
    git(workdir, "replace", real, good)   # what a shell in the sandbox can do
    out = executor.call("request_commit", VERIFY)
    assert_refused(out, workdir, before, ".bbtg/notes/x.json")
    assert any("status" in found["problem"] for found in out["traces_problems"])


def _pids(sandbox, marker: str) -> list[int]:
    """The PIDs of the processes in the container whose command line holds `marker` (read from /proc: no ps needed).
    A command line holding "/proc" is this very scan (its shell and the wrapper around it), so it is left out."""
    found = sandbox.exec("for p in /proc/[0-9]*; do c=$(tr '\\0' ' ' < $p/cmdline 2>/dev/null); "
                         f"case \"$c\" in */proc*) ;; *'{marker}'*) echo \"PID ${{p#/proc/}}\";; esac; done", 30)
    assert found.exit_code == 0, found   # a scan that failed must not read as "nothing is running"
    return [int(line.split()[1]) for line in found.output.splitlines() if line.startswith("PID ")]


def _still_running(sandbox, marker: str) -> int:
    return len(_pids(sandbox, marker))


def _end_by_pid(sandbox, marker: str) -> None:
    """Ends what the test left running, by PID only."""
    pids = _pids(sandbox, marker)
    if pids:
        sandbox.exec("kill -9 " + " ".join(str(pid) for pid in pids) + " 2>/dev/null; true", 30)


@pytest.mark.docker
@pytest.mark.parametrize("ending", ["deadline", "size_bound"])
def test_req186_a_streamed_git_command_does_not_outlive_its_end_in_the_container(executor, tmp_path, ending):
    """A command that never ends (as git does on a FIFO put in its place) is ended inside the container, not only its
    docker exec client: on the deadline, and after the size bound (by the in-container limit at the latest).

    Positive controls, so that a scan that sees nothing cannot pass by itself: a process of a marker of its own,
    started in the background, is counted; and (deadline) the command itself is counted while it still runs."""
    import threading
    import time

    sandbox = executor.git_sandbox
    marker = "4242.5" if ending == "deadline" else "4243.5"
    control = "4244.5" if ending == "deadline" else "4245.5"
    argv = ["sleep", marker] if ending == "deadline" else \
        ["sh", "-c", f"head -c 1000000 /dev/zero; exec sleep {marker}"]
    try:
        started_control = sandbox.exec(f"sleep {control} >/dev/null 2>&1 </dev/null & echo started", 30)
        assert "started" in started_control.output, started_control
        assert _still_running(sandbox, f"sleep {control}") >= 1   # the scan does see a running process
        _end_by_pid(sandbox, f"sleep {control}")

        result: dict = {}

        def stream() -> None:
            with (tmp_path / "out").open("w+b") as out:
                result["value"] = sandbox.exec_stream(argv, stdin=None, out=out, limit=1000, timeout=3)

        started = time.monotonic()
        worker = threading.Thread(target=stream, daemon=True)
        worker.start()
        if ending == "deadline":   # sleep runs for the whole 3 s: it is seen while the stream is still open
            seen = 0
            while worker.is_alive() and not seen:
                seen = _still_running(sandbox, f"sleep {marker}")
                time.sleep(0.2)
            assert seen >= 1, "the command was never seen running while the stream was open"
        worker.join(3 + 10 + 5)
        assert not worker.is_alive(), "exec_stream did not come back"
        code, over = result["value"]
        assert code is None and over is (ending == "size_bound")   # fail closed either way
        assert time.monotonic() - started < 3 + 10 + 5
        deadline = time.monotonic() + 15
        while _still_running(sandbox, f"sleep {marker}") and time.monotonic() < deadline:
            time.sleep(0.5)
        assert _still_running(sandbox, f"sleep {marker}") == 0
    finally:
        for leftover in (marker, control):
            _end_by_pid(sandbox, f"sleep {leftover}")
