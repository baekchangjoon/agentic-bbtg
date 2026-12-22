from harness.entry import run
from tests.harness.conftest import write_policy


def test_req001_request_passed_verbatim(make_ctx, fake_runtime, project_root):
    write_policy(project_root, agent={"module_exposure": "delegate"})
    request = "  이 PR을 봐줘.\n테스트는 만들지 마!  "
    ctx = make_ctx(
        request=request,
        trigger={"kind": "pr", "base": "a1b2c3", "head": "d4e5f6", "pr": 7, "repo": "owner/repo"},
    )
    runtime = fake_runtime([lambda tools, message: "done"])
    record = run(ctx, runtime)
    message = runtime.messages[0]
    assert request in message
    assert "a1b2c3" in message and "d4e5f6" in message and "owner/repo" in message
    assert str(ctx.workdir) in message
    assert "final_check" in message
    assert "sample-module" in message and "시험용 모듈" in message
    assert record["stop_reason"] == "completed" and record["request"] == request


def test_req002_context_has_definition_and_format_rules(make_ctx, fake_runtime, project_root):
    write_policy(project_root, format_rules=["테스트 클래스 이름은 IT로 끝난다"])
    runtime = fake_runtime([lambda tools, message: "done"])
    run(make_ctx(), runtime)
    prompt = runtime.specs[0].system_prompt
    assert "REST Assured" in prompt and "테스트 클래스 이름은 IT로 끝난다" in prompt
    assert "메인 에이전트 (시험용)" in prompt


def test_run_record_written_when_session_raises(make_ctx, fake_runtime):
    def boom(tools, message):
        raise RuntimeError("adapter exploded")

    ctx = make_ctx()
    record = run(ctx, fake_runtime([boom]))
    assert record["stop_reason"] == "error" and "adapter exploded" in record["error"]
    assert (ctx.workdir / ".bbtg/runs" / f"{ctx.run_id}.json").exists()


def test_returned_record_has_secrets_masked(make_ctx, fake_runtime, project_root, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN", "s3cr3t-value")
    write_policy(project_root, secrets={"env_names": ["FAKE_TOKEN"]})
    record = run(make_ctx(request="토큰은 s3cr3t-value"), fake_runtime([lambda t, m: "응답 s3cr3t-value"]))
    assert record["final_text"] == "응답 ***" and record["request"] == "토큰은 ***"


def test_req019_run_record_written_by_run(make_ctx, fake_runtime):
    import json

    ctx = make_ctx(request="요청 본문")
    run(ctx, fake_runtime([lambda tools, message: "끝"]))
    data = json.loads((ctx.workdir / ".bbtg/runs" / f"{ctx.run_id}.json").read_text())
    assert data["request"] == "요청 본문" and data["trigger"] == ctx.trigger
    assert data["started_at"] and data["ended_at"] and data["started_at"] <= data["ended_at"]
    assert data["stop_reason"] == "completed" and "cost_usd" in data["usage"]
    assert data["run_id"] == ctx.run_id
