import json
import shutil

from harness.entry import run
from tests.harness.conftest import write_policy


def test_req038_stop_survives_agent_deleting_traces(make_ctx, fake_runtime, project_root):
    write_policy(project_root, limits={"max_sessions": 1})
    seen = {}
    ctx = make_ctx()

    def main(tools, message):
        seen["delegate"] = tools.call("delegate", {"mode": "session", "task": "x"})
        shutil.rmtree(ctx.workdir / ".bbtg", ignore_errors=True)  # what a container `rm -rf` would do
        # and what a shell command could write there (write_file refuses .bbtg/)
        forged_stop = ctx.workdir / ".bbtg/runs" / f"{ctx.run_id}.stop"
        forged_stop.parent.mkdir(parents=True)
        forged_stop.write_text("")
        seen["forged"] = forged_stop.exists()
        seen["after"] = tools.call("list_files", {"path": "."})
        return "done"

    record = run(ctx, fake_runtime([main]))
    assert seen["forged"] is True   # an assert inside the agent script would only turn into stop_reason "error"
    assert seen["delegate"]["stopped"] is True and seen["after"]["stopped"] is True
    assert record["stop_reason"] == "limit:max_sessions"


def test_req038_agent_cannot_tamper_with_run_state(make_ctx, fake_runtime):
    ctx = make_ctx()
    forged = json.dumps({"kind": "decision", "agent_id": "main", "chosen": "FORGED"})

    def main(tools, message):
        tools.call("record_decision",
                   {"subject": "s", "background": "b", "rationale": "r", "chosen": "real"})
        # written the way a shell command in the working folder could (write_file refuses .bbtg/)
        for relative, content in ((f".bbtg/decisions/{ctx.run_id}.jsonl", forged + "\n"),
                                  (f".bbtg/runs/{ctx.run_id}.json", "{}")):
            path = ctx.workdir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            assert path.read_text() == content
        return "done"

    record = run(ctx, fake_runtime([main]))
    published = (ctx.workdir / ".bbtg/decisions" / f"{ctx.run_id}.jsonl").read_text()
    rows = [json.loads(line) for line in published.splitlines()]
    assert not [row for row in rows if row.get("chosen") == "FORGED"]
    assert all(row["run_id"] == ctx.run_id and "id" in row for row in rows)
    assert [row["chosen"] for row in rows if row["kind"] == "decision"] == ["real"]
    stored_run = json.loads((ctx.workdir / ".bbtg/runs" / f"{ctx.run_id}.json").read_text())
    assert stored_run["stop_reason"] == record["stop_reason"] == "completed"


def test_req038_traces_are_not_published_through_a_symlink(make_ctx, fake_runtime, tmp_path):
    ctx = make_ctx()
    outside = tmp_path / "outside-of-workdir"
    outside.mkdir()

    def main(tools, message):
        (ctx.workdir / ".bbtg").symlink_to(outside, target_is_directory=True)
        return "done"

    record = run(ctx, fake_runtime([main]))
    assert list(outside.iterdir()) == []
    assert record["stop_reason"] == "completed" and record["traces_published"] is False
