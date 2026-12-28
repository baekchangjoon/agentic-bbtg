"""REQ-199: the run record names its own format and the format of its decisions record."""
import json
from pathlib import Path

import pytest

from harness.context import MAIN_AGENT
from harness.context_store import formats
from harness.context_store.service import ContextService
from harness.entry import run
from harness.policy import load_policy
from harness.records import RecordStore
from tests.harness.conftest import write_policy


def _service(ctx, project_root) -> ContextService:
    write_policy(project_root, context={"stores": []})
    policy = load_policy(project_root / "policy/policy.yaml", ctx)
    records = RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values())
    return ContextService(ctx, MAIN_AGENT, policy, records, lambda kind, text: (False, ""))


def _put(workdir: Path, item_id: str, text: str) -> None:
    path = workdir / ".bbtg" / item_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_req199_the_run_record_names_its_format_and_that_of_the_decisions(make_ctx, fake_runtime):
    ctx = make_ctx()
    run(ctx, fake_runtime([lambda tools, message: "done"]))
    record = json.loads((ctx.workdir / ".bbtg/runs" / f"{ctx.run_id}.json").read_text(encoding="utf-8"))
    assert record["format"] == "bbtg.run" and record["format_version"] == 1
    assert record["decisions_format"] == {"name": "bbtg.decisions", "version": 1}
    assert list(record)[:3] == ["format", "format_version", "decisions_format"]


def test_req199_the_three_keys_win_over_what_the_caller_gives(tmp_path):
    store = RecordStore(tmp_path, "r1", [])
    written = store.write_run({"format": "evil", "format_version": 9, "decisions_format": "x", "request": "q"})
    assert written["format"] == "bbtg.run" and written["format_version"] == 1
    assert written["decisions_format"] == {"name": "bbtg.decisions", "version": 1}
    assert json.loads(store.run_path.read_text(encoding="utf-8")) == written


def test_req199_every_line_of_the_decisions_record_has_a_kind(make_ctx, fake_runtime):
    ctx = make_ctx()
    run(ctx, fake_runtime([lambda tools, message: "done"]))
    rows = RecordStore(ctx.state_dir, ctx.run_id, []).read_all()
    assert rows and all("kind" in row for row in rows)
    lines = (ctx.workdir / ".bbtg/decisions" / f"{ctx.run_id}.jsonl").read_text(encoding="utf-8").splitlines()
    assert lines and all("kind" in json.loads(line) for line in lines)


def test_req199_an_old_run_record_without_format_is_read_as_version_0(make_ctx, project_root):
    ctx = make_ctx()
    _put(ctx.workdir, "runs/old.json", json.dumps({"request": "q", "stop_reason": "completed"}))
    answer = _service(ctx, project_root).read("traces", "runs/old.json")
    assert answer["format"]["version"] == 0 and answer["format"]["read_as"] == 0
    assert answer["data"] == {"request": "q", "stop_reason": "completed"}


def test_req199_old_decisions_without_a_run_record_are_read_as_version_0(make_ctx, project_root):
    ctx = make_ctx()
    lines = '{"kind": "decision", "subject": "s"}\n'
    _put(ctx.workdir, "decisions/old.jsonl", lines)
    answer = _service(ctx, project_root).read("traces", "decisions/old.jsonl")
    assert answer["format"] == {"name": "bbtg.decisions", "version": 0, "read_as": 0}
    assert answer["text"] == lines and "data" not in answer


def test_req199_decisions_of_an_old_run_record_without_decisions_format_are_version_0(make_ctx, project_root):
    ctx = make_ctx()
    _put(ctx.workdir, "runs/old.json", json.dumps({"request": "q"}))
    _put(ctx.workdir, "decisions/old.jsonl", '{"kind": "decision"}\n')
    answer = _service(ctx, project_root).read("traces", "decisions/old.jsonl")
    assert answer["format"] == {"name": "bbtg.decisions", "version": 0, "read_as": 0}


def _decisions_read(make_ctx, project_root, run_text, decisions="{\"kind\": \"decision\"}\n"):
    ctx = make_ctx()
    if run_text is not None:
        _put(ctx.workdir, "runs/x.json", run_text)
    _put(ctx.workdir, "decisions/x.jsonl", decisions)
    return _service(ctx, project_root).read("traces", "decisions/x.jsonl")


_UNREADABLE = {"name": "bbtg.decisions", "version": None, "read_as": None}


def test_req199_a_decisions_format_of_the_wrong_shape_is_an_error_not_version_0(make_ctx, project_root):
    for named in ("x", ["a"], {"name": "bbtg.decisions"}, {"name": 3, "version": 1},
                  {"name": "bbtg.decisions", "version": True}, {"name": "bbtg.decisions", "version": "1"}):
        answer = _decisions_read(make_ctx, project_root, json.dumps({"decisions_format": named}))
        assert answer["ok"] is True
        assert answer["format"] == {**_UNREADABLE, "errors": [
            {"at": "decisions_format", "problem": answer["format"]["errors"][0]["problem"]}]}, named
        assert answer["format"]["errors"][0]["problem"]


def test_req199_a_run_record_that_is_not_json_or_not_an_object_is_an_error_not_version_0(make_ctx, project_root):
    for broken in ("{not json", "[1, 2]", "42"):
        answer = _decisions_read(make_ctx, project_root, broken)
        assert answer["ok"] is True
        assert answer["format"]["version"] is None and answer["format"]["read_as"] is None
        assert answer["format"]["errors"][0]["at"] == "decisions_format"


def test_req199_decisions_of_a_newer_version_than_known_are_not_read_as_any(make_ctx, project_root):
    newer = formats.CURRENT["decisions"][1] + 1
    answer = _decisions_read(make_ctx, project_root,
                             json.dumps({"decisions_format": {"name": "bbtg.decisions", "version": newer}}))
    assert answer["format"] == {"name": "bbtg.decisions", "version": newer, "read_as": None,
                                "newer_than_known": True}


def test_req199_truncated_decisions_are_not_read_as_any_version(make_ctx, project_root):
    run_text = json.dumps({"decisions_format": {"name": "bbtg.decisions", "version": 1}})
    answer = _decisions_read(make_ctx, project_root, run_text, decisions='{"kind": "decision"}\n' * 12_000)
    assert answer["truncated"] is True
    assert answer["format"]["read_as"] is None and answer["format"]["version"] == 1


def test_req199_the_record_of_a_read_keeps_only_where_the_format_errors_are(make_ctx, project_root):
    from harness.context_store.service import record_view
    answer = _decisions_read(make_ctx, project_root, "{not json")
    _, shown = record_view("context_read", {}, answer, redact=lambda value: value)
    assert shown["format"]["errors"] == [{"at": "decisions_format"}]


def test_req199_this_runs_decisions_are_read_with_the_format_its_run_record_names(make_ctx, fake_runtime, project_root):
    ctx = make_ctx()
    run(ctx, fake_runtime([lambda tools, message: "done"]))   # the run publishes its records into .bbtg/
    answer = _service(ctx, project_root).read("traces", f"decisions/{ctx.run_id}.jsonl")
    assert answer["ok"] is True
    assert answer["format"] == {"name": "bbtg.decisions", "version": 1, "read_as": 1}
    assert "data" not in answer
    assert all("kind" in json.loads(line) for line in answer["text"].splitlines())


def test_req199_decisions_are_read_as_text_by_formats_and_not_validated_as_one_object():
    raw = '{"kind": "decision"}\n{"kind": "tool_call"}\n'
    reading = formats.read("decisions", raw)
    assert (reading.name, reading.version, reading.read_as) == ("bbtg.decisions", None, None)
    assert reading.text == raw and reading.data is None and reading.errors == []
    [error] = formats.validate("decisions", {"kind": "decision"})
    assert error.at == "" and "decisions" in error.problem


def _raises(failure: BaseException):
    def step(tools, message):
        raise failure
    return step


@pytest.mark.parametrize("last_step, stop_reason", [(lambda tools, message: "done", "completed"),
                                                    (_raises(RuntimeError("boom")), "error"),
                                                    (_raises(KeyboardInterrupt()), "interrupted")])
def test_req199_the_run_record_reads_cleanly_at_every_stage_it_is_written(make_ctx, fake_runtime, last_step,
                                                                          stop_reason):
    """The record written at the start is what a commit made during the run holds, so it stays in the history."""
    ctx = make_ctx()
    at_start = []

    def step(tools, message):
        at_start.append((ctx.state_dir / "runs" / f"{ctx.run_id}.json").read_text(encoding="utf-8"))
        return last_step(tools, message)

    run(ctx, fake_runtime([step]))
    at_end = (ctx.workdir / ".bbtg/runs" / f"{ctx.run_id}.json").read_text(encoding="utf-8")
    for text, reason in ((at_start[0], "in_progress"), (at_end, stop_reason)):
        reading = formats.read("run", text)
        assert reading.errors == [] and reading.data is not None, reading
        assert reading.data["stop_reason"] == reason
