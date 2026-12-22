from harness.records import RecordStore


def test_bad_tool_args_return_error_not_exception(executor):
    assert executor.call("no_such_tool", {})["ok"] is False
    out = executor.call("record_decision", {"subject": "only this"})
    assert out["ok"] is False and "background" in out["error"]
    out = executor.call("record_decision", "not-a-dict")
    assert out["ok"] is False


def test_record_decision_returns_id_and_is_stored(executor):
    out = executor.call(
        "record_decision",
        {
            "level": "upper",
            "agent_role": "main",
            "subject": "이번 요청에 무엇을 할지",
            "background": "흔적 없음",
            "rationale": "새 과제",
            "chosen": "생성",
            "rejected": [{"option": "실행만", "reason": "테스트가 없음"}],
        },
    )
    assert out["ok"] is True and out["decision_id"]
    rows = RecordStore(executor.ctx.state_dir, executor.ctx.run_id, []).read_all()
    kinds = [row["kind"] for row in rows]
    assert kinds == ["decision", "tool_call"]
    assert rows[0]["id"] == out["decision_id"] and rows[0]["chosen"] == "생성"


def test_every_call_is_recorded_even_when_refused(executor):
    executor.call("no_such_tool", {"x": 1})
    rows = RecordStore(executor.ctx.state_dir, executor.ctx.run_id, []).read_all()
    assert rows[-1]["kind"] == "tool_call" and rows[-1]["tool"] == "no_such_tool"
    assert rows[-1]["result"]["ok"] is False


def test_agent_cannot_overwrite_harness_fields_in_a_decision(executor):
    out = executor.call(
        "record_decision",
        {"subject": "s", "background": "b", "rationale": "r", "chosen": "c",
         "agent_id": "someone-else", "parent_agent_id": "forged", "run_id": "forged",
         "id": "forged", "kind": "tool_call", "ts": "1999", "unknown_field": "x"},
    )
    assert out["ok"] is True
    row = RecordStore(executor.ctx.state_dir, executor.ctx.run_id, []).read_all()[0]
    assert row["agent_id"] == "main" and row["parent_agent_id"] is None
    assert row["run_id"] == executor.ctx.run_id and row["id"] == out["decision_id"]
    assert row["kind"] == "decision" and row["ts"] != "1999" and "unknown_field" not in row


def test_long_arguments_are_cut_in_tool_call_records(executor):
    executor.call("write_file", {"path": "big.txt", "content": "x" * 50_000})
    row = RecordStore(executor.ctx.state_dir, executor.ctx.run_id, []).read_all()[-1]
    assert len(row["args"]["content"]) < 3000 and "50000 chars" in row["args"]["content"]
    assert (executor.ctx.workdir / "big.txt").stat().st_size == 50_000


def test_req048_commit_tool_says_what_goes_into_the_commit():
    from harness.tools.specs import SPEC_BY_NAME

    description = SPEC_BY_NAME["request_commit"].description
    assert "무시 규칙(.gitignore 등)에 걸리지 않는 것이 모두 들어간다" in description
    assert "색인에 올려 둔 상태는 쓰지 않는다" in description
    assert "무시 규칙을 고친다" in description and "git rm --cached" in description
