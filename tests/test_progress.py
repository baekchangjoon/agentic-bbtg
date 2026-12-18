"""Run artifacts and resumable progress on the records ref (Task 7).

Spec '중간 산출물과 시각화': every run keeps ``runs/<run-id>/`` on the records ref
``agentic-bbtg/records``. progress.jsonl gets one line per finished step and target,
each with ``commit_sha``; the next run resumes only on the same commit. Lines go to
a local buffer file first (flush + fsync per line) and up to the ref at step end.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from agentic_bbtg import schemas
from agentic_bbtg.gitstore import GitStoreError, RefStore
from agentic_bbtg.progress import (ARTIFACTS, ArtifactWriteError, RunArtifacts,
                                   WriterConflictError)

REF = "agentic-bbtg/records"
SHA_A = "3f2a9c1"
SHA_B = "9d8e7f6"


def _store(remote: str, tmp_path: Path, name: str = "a") -> RefStore:
    return RefStore(remote, REF, tmp_path / f"w-{name}", jitter_ms=5)


def _event(step: str, target: str = "", status: str = "done", sha: str = SHA_A,
           at: str = "2026-12-18T10:00:00+09:00", **kw) -> dict:
    return {"commit_sha": sha, "step": step, "target": target, "status": status, "at": at, **kw}


def _artifacts(remote: str, tmp_path: Path, run_id: str = "run-1", buf: str = "buf",
               store: str = "a") -> RunArtifacts:
    return RunArtifacts(_store(remote, tmp_path, store), run_id, buffer_dir=tmp_path / buf)


def _ref_lines(remote: str, tmp_path: Path, run_id: str = "run-1") -> list[dict]:
    files = _store(remote, tmp_path, "reader").read().files
    raw = files.get(f"runs/{run_id}/progress.jsonl", b"").decode()
    return [json.loads(line) for line in raw.splitlines()]


# ------------------------------------------------------------- progress.jsonl
def test_append_buffers_locally_and_flush_uploads_to_records_ref(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("collect"))
    arts.append_progress(_event("generate", "OrderController#create"))

    local = (tmp_path / "buf" / "run-1" / "progress.jsonl").read_text().splitlines()
    assert [json.loads(l)["step"] for l in local] == ["collect", "generate"]
    assert _store(bare_remote, tmp_path, "r0").read().sha is None  # nothing pushed per line

    arts.flush_step()
    assert _ref_lines(bare_remote, tmp_path) == [
        _event("collect"), _event("generate", "OrderController#create")]
    for line in _ref_lines(bare_remote, tmp_path):
        schemas.validate("progress-event", line)


def test_flush_is_idempotent_and_appends_only_new_lines(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("collect"))
    arts.flush_step()
    sha = _store(bare_remote, tmp_path, "r1").read().sha
    arts.flush_step()  # nothing new: no write
    assert _store(bare_remote, tmp_path, "r2").read().sha == sha
    arts.append_progress(_event("plan"))
    arts.flush_step()
    assert [e["step"] for e in _ref_lines(bare_remote, tmp_path)] == ["collect", "plan"]


def test_resume_on_same_commit_returns_done_steps(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("collect"))
    arts.append_progress(_event("generate", "A"))
    arts.append_progress(_event("generate", "B", status="failed"))
    arts.append_progress(_event("generate", "C", status="abandoned"))
    arts.flush_step()

    later = _artifacts(bare_remote, tmp_path, buf="other-host", store="b")
    assert later.resume_point("run-1", SHA_A) == {("collect", ""), ("generate", "A")}


def test_resume_uses_latest_status_per_step_and_target(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("generate", "A", status="failed"))
    arts.append_progress(_event("generate", "A"))              # retried, done
    arts.append_progress(_event("generate", "B"))
    arts.append_progress(_event("generate", "B", status="failed"))  # redone, failed
    arts.flush_step()
    assert arts.resume_point("run-1", SHA_A) == {("generate", "A")}


def test_commit_changed_means_start_over(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("collect"))
    arts.flush_step()
    assert arts.resume_point("run-1", SHA_B) is None


def test_latest_commit_decides_when_lines_mix_commits(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("collect", sha=SHA_A))
    arts.append_progress(_event("collect", sha=SHA_B))
    arts.append_progress(_event("plan", sha=SHA_B))
    arts.flush_step()
    assert arts.resume_point("run-1", SHA_A) is None  # older commit is stale
    assert arts.resume_point("run-1", SHA_B) == {("collect", ""), ("plan", "")}


def test_no_progress_is_none(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    assert arts.resume_point("run-1", SHA_A) is None
    assert arts.resume_point("never-ran", SHA_A) is None


def test_progress_without_done_is_empty_set(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("collect", status="failed"))
    arts.flush_step()
    assert arts.resume_point("run-1", SHA_A) == set()


def test_interrupted_run_keeps_lines_up_to_last_upload(bare_remote, tmp_path):
    """Lines are not pushed one by one: a run cut off keeps what the last step end uploaded."""
    arts = _artifacts(bare_remote, tmp_path, buf="lost-runner")
    arts.append_progress(_event("collect"))
    arts.append_progress(_event("generate", "A"))
    arts.flush_step()
    arts.append_progress(_event("generate", "B"))  # cut off before the step end
    del arts

    # The runner and its local buffer are gone; the next run sees the ref only.
    nxt = _artifacts(bare_remote, tmp_path, buf="fresh-runner", store="b")
    assert nxt.resume_point("run-1", SHA_A) == {("collect", ""), ("generate", "A")}


def test_restart_sets_leftover_buffer_aside_and_never_uploads_it(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("collect"))
    arts.flush_step()
    arts.append_progress(_event("generate", "A"))  # buffered, never uploaded
    del arts

    again = _artifacts(bare_remote, tmp_path, store="b")  # same buffer dir
    run_dir = tmp_path / "buf" / "run-1"
    aside = sorted(run_dir.glob("progress.leftover.*.jsonl"))
    assert len(aside) == 1  # kept for inspection, with both lines
    assert [json.loads(l)["step"] for l in aside[0].read_text().splitlines()] == [
        "collect", "generate"]
    assert not (run_dir / "progress.jsonl").exists()
    # resume trusts the ref only: generate A re-runs
    assert again.resume_point("run-1", SHA_A) == {("collect", "")}
    again.append_progress(_event("generate", "B"))
    assert again.flush_step() == 1
    assert [(e["step"], e["target"]) for e in _ref_lines(bare_remote, tmp_path)] == [
        ("collect", ""), ("generate", "B")]
    assert aside[0].exists()  # still there, still not pushed


def test_restart_deletes_a_fully_uploaded_buffer(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("collect"))
    arts.flush_step()
    del arts
    _artifacts(bare_remote, tmp_path, store="b")
    run_dir = tmp_path / "buf" / "run-1"
    assert not list(run_dir.glob("progress.leftover.*"))
    assert not (run_dir / "progress.jsonl").exists()


def test_restart_sets_aside_a_buffer_whose_sidecar_does_not_match(bare_remote, tmp_path):
    a = _artifacts(bare_remote, tmp_path)
    a.append_progress(_event("collect"))
    a.flush_step()
    del a
    path = tmp_path / "buf" / "run-1" / "progress.jsonl"
    path.write_text(json.dumps(_event("plan"), separators=(",", ":")) + "\n")  # rewritten
    b = _artifacts(bare_remote, tmp_path, store="b")
    assert len(list((tmp_path / "buf" / "run-1").glob("progress.leftover.*.jsonl"))) == 1
    b.append_progress(_event("generate", "X"))
    assert b.flush_step() == 1
    assert [e["step"] for e in _ref_lines(bare_remote, tmp_path)] == ["collect", "generate"]


def test_identical_rerun_event_is_still_uploaded(bare_remote, tmp_path):
    """Uploaded lines are tracked by position, not text: a retry in the same second counts."""
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("generate", "A", status="failed"))
    assert arts.flush_step() == 1
    arts.append_progress(_event("generate", "A"))
    assert arts.flush_step() == 1
    arts.append_progress(_event("generate", "A", status="failed"))  # same bytes as line 1
    assert arts.flush_step() == 1
    assert [e["status"] for e in _ref_lines(bare_remote, tmp_path)] == [
        "failed", "done", "failed"]
    assert arts.resume_point("run-1", SHA_A) == set()  # the latest attempt failed
    assert arts.flush_step() == 0


def test_resume_ignores_buffered_lines_whose_upload_failed(tmp_path):
    remote = tmp_path / "later.git"  # not there yet: the upload fails
    arts = RunArtifacts(RefStore(str(remote), REF, tmp_path / "w"), "run-1",
                        buffer_dir=tmp_path / "buf")
    arts.append_progress(_event("generate", "A"))
    with pytest.raises(ArtifactWriteError):
        arts.flush_step()

    import subprocess
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    # the same instance resumes only after a successful flush
    assert arts.resume_point("run-1", SHA_A) is None  # "done" never reached the ref
    assert arts.flush_step() == 1
    assert arts.resume_point("run-1", SHA_A) == {("generate", "A")}


def test_done_line_left_by_a_failed_upload_is_lost_and_the_step_reruns(tmp_path):
    remote = tmp_path / "later.git"
    arts = RunArtifacts(RefStore(str(remote), REF, tmp_path / "w"), "run-1",
                        buffer_dir=tmp_path / "buf")
    arts.append_progress(_event("generate", "A"))
    with pytest.raises(ArtifactWriteError):
        arts.flush_step()

    import subprocess
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    again = RunArtifacts(RefStore(str(remote), REF, tmp_path / "w2"), "run-1",
                         buffer_dir=tmp_path / "buf")
    assert again.flush_step() == 0  # the earlier process's line is never uploaded
    assert again.resume_point("run-1", SHA_A) is None  # so generate A re-runs


def test_stale_buffer_does_not_overrule_newer_ref_commit(bare_remote, tmp_path):
    # host 1 buffered lines for commit A and never uploaded them
    h1 = RunArtifacts(RefStore(str(tmp_path / "missing.git"), REF, tmp_path / "w"),
                      "run-1", buffer_dir=tmp_path / "b1")
    h1.append_progress(_event("collect", sha=SHA_A))
    h1.append_progress(_event("plan", sha=SHA_A))
    # the ref already has progress for the newer commit B
    h2 = _artifacts(bare_remote, tmp_path, buf="b2", store="h2")
    h2.append_progress(_event("collect", sha=SHA_B, at="2026-12-18T11:00:00+09:00"))
    h2.flush_step()

    h1b = _artifacts(bare_remote, tmp_path, buf="b1", store="h1b")
    assert h1b.resume_point("run-1", SHA_A) is None
    assert h1b.resume_point("run-1", SHA_B) == {("collect", "")}
    h1b.append_progress(_event("plan", sha=SHA_B, at="2026-12-18T11:01:00+09:00"))
    assert h1b.flush_step() == 1  # the leftover commit-A lines were set aside, not pushed
    assert [(e["step"], e["commit_sha"]) for e in _ref_lines(bare_remote, tmp_path)] == [
        ("collect", SHA_B), ("plan", SHA_B)]
    assert h1b.flush_step() == 0  # and they stay dropped


def test_leftover_lines_dropped_when_ref_moved_to_another_commit(bare_remote, tmp_path):
    h1 = _artifacts(bare_remote, tmp_path, buf="b1", store="h1")
    h1.append_progress(_event("collect", sha=SHA_A))
    h1.flush_step()
    h1.append_progress(_event("plan", sha=SHA_A))  # buffered, never uploaded
    del h1
    h2 = _artifacts(bare_remote, tmp_path, buf="b2", store="h2")
    h2.append_progress(_event("collect", sha=SHA_B))
    h2.flush_step()

    h1b = _artifacts(bare_remote, tmp_path, buf="b1", store="h1b")
    assert h1b.resume_point("run-1", SHA_A) is None  # the ref's latest line is commit B
    h1b.append_progress(_event("collect", sha=SHA_A, at="2026-12-18T12:00:00+09:00"))
    assert h1b.flush_step() == 1  # only this instance's line; the leftover plan is set aside
    assert [(e["step"], e["commit_sha"]) for e in _ref_lines(bare_remote, tmp_path)] == [
        ("collect", SHA_A), ("collect", SHA_B), ("collect", SHA_A)]


def test_same_commit_leftover_does_not_overrule_newer_ref(bare_remote, tmp_path):
    """A leftover line is never uploaded, so it cannot hide another host's later failure."""
    h1 = RunArtifacts(RefStore(str(tmp_path / "missing.git"), REF, tmp_path / "w1"),
                      "run-1", buffer_dir=tmp_path / "b1")
    h1.append_progress(_event("generate", "A", at="2026-12-18T10:00:00+09:00"))
    with pytest.raises(ArtifactWriteError):
        h1.flush_step()
    # another host re-ran generate A later on the same commit, and it failed
    h2 = _artifacts(bare_remote, tmp_path, buf="b2", store="h2")
    h2.append_progress(_event("generate", "A", status="failed",
                              at="2026-12-18T10:05:00+09:00"))
    h2.flush_step()

    h1b = _artifacts(bare_remote, tmp_path, buf="b1", store="h1b")
    assert h1b.resume_point("run-1", SHA_A) == set()
    assert h1b.flush_step() == 0  # the leftover "done" is set aside, not pushed
    assert [e["status"] for e in _ref_lines(bare_remote, tmp_path)] == ["failed"]
    assert h1b.resume_point("run-1", SHA_A) == set()
    assert h1b.flush_step() == 0  # and it stays aside


def test_resume_orders_lines_by_ref_position_not_time(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path, "w")
    lines = [_event("generate", "A", status="failed", at="2026-12-18T10:05:00+09:00"),
             _event("generate", "A", at="2026-12-18T10:00:00+09:00"),     # older `at`, later line
             _event("generate", "B", at="2026-12-18T10:09:00+09:00"),
             _event("generate", "B", status="failed", at="2026-12-18T10:00:00+09:00"),
             _event("generate", "C", status="failed", at="2026-12-18T10:00:00+09:00"),
             _event("generate", "C", at="2026-12-18T10:00:00+09:00")]
    data = "".join(json.dumps(e) + "\n" for e in lines).encode()
    store.commit_and_push(None, {"runs/run-1/progress.jsonl": data}, "seed")
    arts = _artifacts(bare_remote, tmp_path)
    assert arts.resume_point("run-1", SHA_A) == {("generate", "A"), ("generate", "C")}


def test_resume_counts_only_the_latest_attempt_on_the_commit(bare_remote, tmp_path):
    """History A, B, A: lines from the first A attempt do not count."""
    store = _store(bare_remote, tmp_path, "w")
    lines = [_event("collect", sha=SHA_A), _event("plan", sha=SHA_A),
             _event("collect", sha=SHA_B, at="2026-12-18T11:00:00+09:00"),
             _event("collect", sha=SHA_A, at="2026-12-18T12:00:00+09:00")]
    data = "".join(json.dumps(e) + "\n" for e in lines).encode()
    store.commit_and_push(None, {"runs/run-1/progress.jsonl": data}, "seed")
    arts = _artifacts(bare_remote, tmp_path)
    assert arts.resume_point("run-1", SHA_A) == {("collect", "")}


def test_resume_latest_attempt_uses_its_own_last_status(bare_remote, tmp_path):
    """History A, B, A: in the second A attempt the last line per target decides."""
    store = _store(bare_remote, tmp_path, "w")
    lines = [_event("generate", "X", sha=SHA_A), _event("generate", "Y", sha=SHA_A),
             _event("collect", sha=SHA_B),
             _event("generate", "X", status="failed", sha=SHA_A),
             _event("generate", "Y", status="failed", sha=SHA_A),
             _event("generate", "Y", sha=SHA_A)]
    data = "".join(json.dumps(e) + "\n" for e in lines).encode()
    store.commit_and_push(None, {"runs/run-1/progress.jsonl": data}, "seed")
    arts = _artifacts(bare_remote, tmp_path)
    assert arts.resume_point("run-1", SHA_A) == {("generate", "Y")}


def test_buffer_lost_with_counter_kept_fails_closed(bare_remote, tmp_path):
    """A settled count that no longer matches the buffer must not skip new lines."""
    a = _artifacts(bare_remote, tmp_path)
    a.append_progress(_event("collect"))
    a.append_progress(_event("plan"))
    a.flush_step()
    (tmp_path / "buf" / "run-1" / "progress.jsonl").unlink()  # count (2) stays
    a.append_progress(_event("generate", "X"))
    with pytest.raises(ArtifactWriteError, match="shorter"):
        a.flush_step()
    a.append_progress(_event("generate", "Y"))
    with pytest.raises(ArtifactWriteError, match="does not match"):
        a.flush_step()
    assert [e["step"] for e in _ref_lines(bare_remote, tmp_path)] == ["collect", "plan"]


def test_buffer_missing_with_counter_fails_closed(bare_remote, tmp_path):
    a = _artifacts(bare_remote, tmp_path)
    a.append_progress(_event("collect"))
    a.flush_step()
    (tmp_path / "buf" / "run-1" / "progress.jsonl").unlink()
    with pytest.raises(ArtifactWriteError, match="missing"):
        a.flush_step()


def test_buffer_shorter_than_counter_fails_closed(bare_remote, tmp_path):
    a = _artifacts(bare_remote, tmp_path)
    a.append_progress(_event("collect"))
    a.append_progress(_event("plan"))
    a.flush_step()
    path = tmp_path / "buf" / "run-1" / "progress.jsonl"
    path.write_bytes(path.read_bytes().split(b"\n")[0] + b"\n")
    with pytest.raises(ArtifactWriteError, match="shorter"):
        a.flush_step()


def test_buffer_prefix_rewritten_fails_closed(bare_remote, tmp_path):
    a = _artifacts(bare_remote, tmp_path)
    a.append_progress(_event("collect"))
    a.flush_step()
    path = tmp_path / "buf" / "run-1" / "progress.jsonl"
    path.write_text(json.dumps(_event("plan"), separators=(",", ":")) + "\n")
    a.append_progress(_event("generate", "A"))
    with pytest.raises(ArtifactWriteError, match="does not match"):
        a.flush_step()


@pytest.mark.parametrize("txt", ["", "x", "-1", "5\n", '{"count": 1}',
                                 '{"count": 9, "bytes": 0, "sha256": ""}', "\x00"])
def test_corrupt_counter_fails_closed(bare_remote, tmp_path, txt):
    a = _artifacts(bare_remote, tmp_path)
    a.append_progress(_event("collect"))
    (tmp_path / "buf" / "run-1" / "progress.uploaded").write_text(txt)
    with pytest.raises(ArtifactWriteError):
        a.flush_step()
    assert a.resume_point("run-1", SHA_A) is None


def test_reset_buffer_discards_buffer_and_counter(bare_remote, tmp_path):
    a = _artifacts(bare_remote, tmp_path)
    a.append_progress(_event("collect"))
    a.flush_step()
    (tmp_path / "buf" / "run-1" / "progress.jsonl").unlink()
    a.append_progress(_event("plan"))
    with pytest.raises(ArtifactWriteError):
        a.flush_step()

    a.reset_buffer()  # an operator, after inspecting the buffer
    assert not (tmp_path / "buf" / "run-1" / "progress.jsonl").exists()
    assert json.loads((tmp_path / "buf" / "run-1" / "progress.uploaded").read_text())[
        "count"] == 0  # a fresh sidecar
    assert a.flush_step() == 0  # the discarded "plan" line is gone for good
    a.append_progress(_event("generate", "A"))
    assert a.flush_step() == 1
    assert [e["step"] for e in _ref_lines(bare_remote, tmp_path)] == ["collect", "generate"]
    a.reset_buffer()  # nothing to discard: no error
    assert a.flush_step() == 0


def test_partial_last_line_from_crash_is_set_aside(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("collect"))
    path = tmp_path / "buf" / "run-1" / "progress.jsonl"
    with path.open("a") as f:
        f.write('{"commit_sha": "3f2a9c1", "step": "gen')  # killed mid-write
    del arts

    again = _artifacts(bare_remote, tmp_path, store="b")
    aside = list((tmp_path / "buf" / "run-1").glob("progress.leftover.*.jsonl"))
    assert len(aside) == 1 and aside[0].read_text().endswith('"step": "gen')  # kept as is
    again.append_progress(_event("plan"))
    again.flush_step()
    assert [e["step"] for e in _ref_lines(bare_remote, tmp_path)] == ["plan"]
    assert again.resume_point("run-1", SHA_A) == {("plan", "")}  # collect re-runs


def test_corrupt_progress_on_ref_means_start_over(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path, "w")
    good = json.dumps(_event("collect"))
    store.commit_and_push(None, {"runs/run-1/progress.jsonl": f"{good}\nnot json\n".encode()},
                          "hand edit")
    arts = _artifacts(bare_remote, tmp_path)
    assert arts.resume_point("run-1", SHA_A) is None


@pytest.mark.parametrize("bad", [
    {},
    _event("collect", status="running"),
    _event("Collect"),
    _event("collect", at="yesterday"),
    _event("collect", at="2026-13-45T10:00:00Z"),
    _event("collect", extra="x"),
    {k: v for k, v in _event("collect").items() if k != "commit_sha"},
])
def test_append_rejects_events_outside_schema(bare_remote, tmp_path, bad):
    arts = _artifacts(bare_remote, tmp_path)
    with pytest.raises(schemas.SchemaError):
        arts.append_progress(bad)
    path = tmp_path / "buf" / "run-1" / "progress.jsonl"
    assert not path.exists() or path.read_text() == ""


def test_append_rejects_non_json_values(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    with pytest.raises(ValueError):
        arts.append_progress(_event("collect", detail=object()))


def test_concurrent_runs_flush_to_shared_ref_without_loss(bare_remote, tmp_path):
    errors: list[BaseException] = []

    def run(i: int) -> None:
        try:
            arts = _artifacts(bare_remote, tmp_path, run_id=f"run-{i}", buf=f"b{i}",
                              store=f"s{i}")
            for step in ("collect", "plan", "generate"):
                arts.append_progress(_event(step))
                arts.flush_step()
            arts.write_json("plan", {"run_id": f"run-{i}", "actions": []})
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    files = _store(bare_remote, tmp_path, "final").read().files
    for i in range(4):
        assert [e["step"] for e in _ref_lines(bare_remote, tmp_path, f"run-{i}")] == [
            "collect", "plan", "generate"]
        assert f"runs/run-{i}/plan.json" in files


def test_flush_keeps_other_files_on_records_ref(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path, "w")
    store.commit_and_push(None, {"decisions/index.json": b"{}", "backlog.json": b"[]"}, "seed")
    arts = _artifacts(bare_remote, tmp_path)
    arts.append_progress(_event("collect"))
    arts.flush_step()
    files = _store(bare_remote, tmp_path, "r").read().files
    assert files["decisions/index.json"] == b"{}" and files["backlog.json"] == b"[]"


def test_upload_failure_raises(tmp_path):
    arts = RunArtifacts(RefStore(str(tmp_path / "missing.git"), REF, tmp_path / "w"),
                        "run-1", buffer_dir=tmp_path / "buf")
    arts.append_progress(_event("collect"))
    with pytest.raises(ArtifactWriteError):
        arts.flush_step()
    # the line stays buffered for the next try
    assert (tmp_path / "buf" / "run-1" / "progress.jsonl").read_text().count("\n") == 1


def test_resume_read_failure_raises(tmp_path):
    arts = RunArtifacts(RefStore(str(tmp_path / "missing.git"), REF, tmp_path / "w"),
                        "run-1", buffer_dir=tmp_path / "buf")
    with pytest.raises(GitStoreError):
        arts.resume_point("run-1", SHA_A)


# ------------------------------------------- ordering never depends on clocks
def test_skew_fast_host_done_does_not_hide_a_later_failure(bare_remote, tmp_path):
    """Host F's clock runs 10 min fast; host S re-runs X later and it fails."""
    f = _artifacts(bare_remote, tmp_path, buf="bf", store="f")
    f.append_progress(_event("generate", "X", at="2026-12-18T10:10:00Z"))
    f.flush_step()
    s = _artifacts(bare_remote, tmp_path, buf="bs", store="s")
    s.append_progress(_event("generate", "X", status="failed", at="2026-12-18T10:05:00Z"))
    assert s.flush_step() == 1
    assert [e["status"] for e in _ref_lines(bare_remote, tmp_path)] == ["done", "failed"]
    assert s.resume_point("run-1", SHA_A) == set()  # the latest attempt failed: re-run


def test_skew_fast_host_failure_does_not_drop_a_later_done(bare_remote, tmp_path):
    f = _artifacts(bare_remote, tmp_path, buf="bf", store="f")
    f.append_progress(_event("generate", "X", status="failed", at="2026-12-18T10:10:00Z"))
    f.flush_step()
    s = _artifacts(bare_remote, tmp_path, buf="bs", store="s")
    s.append_progress(_event("generate", "X", at="2026-12-18T10:05:00Z"))
    assert s.flush_step() == 1  # the done line reaches the ref
    assert s.resume_point("run-1", SHA_A) == {("generate", "X")}


def test_earlier_attempt_leftover_never_lands_in_the_latest_attempt(bare_remote, tmp_path):
    h1 = RunArtifacts(RefStore(str(tmp_path / "missing.git"), REF, tmp_path / "w1"),
                      "run-1", buffer_dir=tmp_path / "b1")
    h1.append_progress(_event("generate", "X", at="2026-12-18T10:00:00Z"))
    with pytest.raises(ArtifactWriteError):
        h1.flush_step()
    h2 = _artifacts(bare_remote, tmp_path, buf="b2", store="h2")
    h2.append_progress(_event("collect", sha=SHA_B, at="2026-12-18T11:00:00Z"))
    h2.flush_step()
    h3 = _artifacts(bare_remote, tmp_path, buf="b3", store="h3")  # attempt 3 on A
    h3.append_progress(_event("collect", at="2026-12-18T12:00:00Z"))
    h3.flush_step()

    h1b = _artifacts(bare_remote, tmp_path, buf="b1", store="h1b")
    assert h1b.flush_step() == 0
    assert h1b.resume_point("run-1", SHA_A) == {("collect", "")}  # generate X re-runs


def test_same_host_clock_stepping_back_keeps_append_order(bare_remote, tmp_path):
    a = _artifacts(bare_remote, tmp_path)
    a.append_progress(_event("generate", "X", at="2026-12-18T10:05:00Z"))
    a.flush_step()
    a.append_progress(_event("generate", "X", status="failed", at="2026-12-18T10:03:00Z"))
    a.flush_step()
    assert a.resume_point("run-1", SHA_A) == set()


# ------------------------------------------------------------------ one writer
def test_first_upload_writes_the_writer_token(bare_remote, tmp_path):
    a = _artifacts(bare_remote, tmp_path)
    a.append_progress(_event("collect"))
    a.flush_step()
    token = _store(bare_remote, tmp_path, "r").read().files["runs/run-1/writer"]
    a.append_progress(_event("plan"))
    a.flush_step()
    a.write_json("gates", VALID["gates"])
    assert _store(bare_remote, tmp_path, "r2").read().files["runs/run-1/writer"] == token


def test_newer_writer_takes_the_run_over_and_fences_the_older(bare_remote, tmp_path):
    old = _artifacts(bare_remote, tmp_path, buf="b1", store="old")
    old.append_progress(_event("collect"))
    old.flush_step()
    new = _artifacts(bare_remote, tmp_path, buf="b2", store="new")  # e.g. a restart
    new.append_progress(_event("plan"))
    assert new.flush_step() == 1  # takes the run over
    old.append_progress(_event("generate", "X"))
    with pytest.raises(WriterConflictError):
        old.flush_step()
    with pytest.raises(WriterConflictError):
        old.write_json("gates", VALID["gates"])
    assert isinstance(WriterConflictError("x"), ArtifactWriteError)
    assert [e["step"] for e in _ref_lines(bare_remote, tmp_path)] == ["collect", "plan"]
    new.append_progress(_event("generate", "Y"))
    assert new.flush_step() == 1


def test_writer_that_took_over_by_artifact_fences_older_progress(bare_remote, tmp_path):
    old = _artifacts(bare_remote, tmp_path, buf="b1", store="old")
    old.append_progress(_event("collect"))
    old.flush_step()
    new = _artifacts(bare_remote, tmp_path, buf="b2", store="new")
    new.write_json("plan", VALID["plan"])
    old.append_progress(_event("plan"))
    with pytest.raises(WriterConflictError):
        old.flush_step()


def test_second_instance_on_same_buffer_dir_fences_the_first(bare_remote, tmp_path):
    first = _artifacts(bare_remote, tmp_path, store="a")
    first.append_progress(_event("collect"))
    first.flush_step()
    first.append_progress(_event("generate", "X", status="failed"))
    _artifacts(bare_remote, tmp_path, store="b")  # sets first's buffer aside
    first.append_progress(_event("generate", "Y"))
    with pytest.raises(ArtifactWriteError, match="taken over"):
        first.flush_step()
    assert [e["step"] for e in _ref_lines(bare_remote, tmp_path)] == ["collect"]


# ---------------------------------------------------------------- json artifacts
VALID = {
    "context": {"run_id": "run-1", "commit_sha": SHA_A, "trigger": "pr",
                "requester": "member", "gaps": []},
    "plan": {"run_id": "run-1", "actions": [{"rank": 1, "kind": "generate",
                                              "targets": ["OrderController#create"]}]},
    "input-matrix": {"run_id": "run-1", "commit_sha": SHA_A, "entries": []},
    "gates": {"run_id": "run-1", "targets": []},
    "cost": {"run_id": "run-1", "trigger": "pr", "totals": {"usd": 0.4},
             "caps": {"usd": 5}, "cap_reached": None},
}


def test_artifact_names_are_the_spec_files():
    assert set(ARTIFACTS) == {"context", "plan", "input-matrix", "gates", "cost"}


@pytest.mark.parametrize("name", sorted(VALID))
def test_write_json_writes_validated_artifact(bare_remote, tmp_path, name):
    arts = _artifacts(bare_remote, tmp_path)
    path = arts.write_json(name, VALID[name])
    assert path == f"runs/run-1/{name}.json"
    files = _store(bare_remote, tmp_path, "r").read().files
    assert json.loads(files[path]) == VALID[name]


@pytest.mark.parametrize("name", sorted(VALID))
def test_write_json_rejects_object_outside_schema(bare_remote, tmp_path, name):
    arts = _artifacts(bare_remote, tmp_path)
    bad = {**VALID[name], "run_id": ""}
    with pytest.raises(schemas.SchemaError):
        arts.write_json(name, bad)
    assert _store(bare_remote, tmp_path, "r").read().sha is None


def test_write_json_rejects_other_runs_object(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    with pytest.raises(ValueError):
        arts.write_json("plan", {**VALID["plan"], "run_id": "run-2"})


@pytest.mark.parametrize("name", ["backlog", "progress", "../plan", "plan.json", "runs/x",
                                  "decision-record", "", "PLAN"])
def test_write_json_rejects_unknown_names(bare_remote, tmp_path, name):
    arts = _artifacts(bare_remote, tmp_path)
    with pytest.raises(ValueError):
        arts.write_json(name, VALID["plan"])


def test_write_json_overwrites_same_artifact(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    arts.write_json("gates", VALID["gates"])
    newer = {"run_id": "run-1", "targets": []}
    arts.write_json("gates", newer)
    files = _store(bare_remote, tmp_path, "r").read().files
    assert json.loads(files["runs/run-1/gates.json"]) == newer


def test_write_json_failure_raises(tmp_path):
    arts = RunArtifacts(RefStore(str(tmp_path / "missing.git"), REF, tmp_path / "w"),
                        "run-1", buffer_dir=tmp_path / "buf")
    with pytest.raises(ArtifactWriteError):
        arts.write_json("gates", VALID["gates"])


# ----------------------------------------------------------------- run id paths
@pytest.mark.parametrize("run_id", ["", "..", "../x", "a/b", ".hidden", "a\nb", "a..b",
                                    "x" * 201, None])
def test_run_id_that_could_escape_is_rejected(bare_remote, tmp_path, run_id):
    with pytest.raises(ValueError):
        RunArtifacts(_store(bare_remote, tmp_path), run_id, buffer_dir=tmp_path / "buf")


@pytest.mark.parametrize("run_id", ["../x", "a/b", ""])
def test_resume_point_rejects_escaping_run_id(bare_remote, tmp_path, run_id):
    arts = _artifacts(bare_remote, tmp_path)
    with pytest.raises(ValueError):
        arts.resume_point(run_id, SHA_A)


def test_restart_rewriting_identical_artifact_is_not_fenced(bare_remote, tmp_path):
    # An update that writes nothing must not count as claiming the run;
    # otherwise the restart fences itself out on its next real write.
    old = _artifacts(bare_remote, tmp_path, buf="buf-old", store="old")
    old.write_json("plan", VALID["plan"])
    old.append_progress(_event("collect"))
    old.flush_step()
    new = _artifacts(bare_remote, tmp_path, buf="buf-new", store="new")
    new.write_json("plan", VALID["plan"])          # identical: no commit
    new.append_progress(_event("gen", "X"))
    new.flush_step()
    assert [(e["step"], e["target"]) for e in _ref_lines(bare_remote, tmp_path)] == [
        ("collect", ""), ("gen", "X")]
    assert new.resume_point("run-1", SHA_A) == {("collect", ""), ("gen", "X")}
