import pytest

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


@pytest.mark.parametrize("which", ["project root", "policy file", "run state"])
def test_req098_mount_that_would_expose_the_harness_is_refused(make_ctx, fake_runtime, project_root, which):
    ctx = make_ctx()
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    host = {"project root": project_root.parent, "policy file": project_root / "policy",
            "run state": ctx.state_dir.parent}[which]
    write_policy(project_root, mounts=[{"host": str(host), "container": "/cache"}])
    runtime = fake_runtime([lambda tools, message: "done"])
    with pytest.raises(ValueError, match=which):
        run(ctx, runtime)
    assert runtime.messages == []   # refused before any session starts


def test_req098_mount_below_the_project_that_holds_nothing_of_the_harness_is_allowed(
        make_ctx, fake_runtime, project_root):
    cache = project_root / "cache"
    cache.mkdir()
    write_policy(project_root, mounts=[{"host": str(cache), "container": "/root/.m2"}])
    runtime = fake_runtime([lambda tools, message: "done"])
    assert run(make_ctx(), runtime)["stop_reason"] == "completed"
    assert "/root/.m2" in runtime.messages[0]


def test_req098_mount_that_holds_the_docker_socket_is_refused(make_ctx, fake_runtime, project_root, tmp_path,
                                                             monkeypatch):
    daemon = tmp_path / "daemon"
    daemon.mkdir()
    monkeypatch.setenv("DOCKER_HOST", f"unix://{daemon}/docker.sock")
    runtime = fake_runtime([lambda tools, message: "done"])
    for host in (daemon, "/var/run"):
        write_policy(project_root, mounts=[{"host": str(host), "container": "/cache"}])
        with pytest.raises(ValueError, match="Docker socket"):
            run(make_ctx(), runtime)
    assert runtime.messages == []


@pytest.mark.parametrize("which", ["harness code", "agent declarations", "working folder", "inside working folder"])
def test_req098_mount_inside_what_the_agent_must_not_reach_is_refused(make_ctx, fake_runtime, project_root, which):
    from tests.harness.conftest import REPO_ROOT

    ctx = make_ctx()
    (ctx.workdir / "cache").mkdir()
    host, word = {
        "harness code": (REPO_ROOT / "harness", "harness code"),
        "agent declarations": (project_root / "agent", "agent declarations"),
        "working folder": (ctx.workdir, "working folder"),
        "inside working folder": (ctx.workdir / "cache", "working folder"),
    }[which]
    write_policy(project_root, mounts=[{"host": str(host), "container": "/cache"}])
    runtime = fake_runtime([lambda tools, message: "done"])
    with pytest.raises(ValueError, match=word):
        run(ctx, runtime)
    assert runtime.messages == []


def test_req098_mount_that_holds_the_harness_repository_is_refused(make_ctx, fake_runtime, project_root):
    from tests.harness.conftest import REPO_ROOT

    write_policy(project_root, mounts=[{"host": str(REPO_ROOT), "container": "/cache"}])
    with pytest.raises(ValueError, match="harness repository"):
        run(make_ctx(), fake_runtime([lambda tools, message: "done"]))


def test_req098_mount_is_checked_again_where_the_container_is_made(make_ctx, project_root):
    """The tools run in their own process and read the policy again."""
    from harness.context import AgentRef
    from harness.runtime.fake import FakeRuntime
    from harness.tools.executor import build_executor

    write_policy(project_root, mounts=[{"host": str(project_root / "agent"), "container": "/cache"}])
    with pytest.raises(ValueError, match="agent declarations"):
        build_executor(make_ctx(), AgentRef("main", None, 0), FakeRuntime([]), None)


def test_sigterm_during_a_command_is_an_interrupted_run(make_ctx, fake_runtime):
    from evaluator.procgroup import Terminated

    def terminated(tools, message):
        raise Terminated("SIGTERM")

    ctx = make_ctx()
    record = run(ctx, fake_runtime([terminated]))
    assert record["stop_reason"] == "interrupted"
    assert (ctx.state_dir / "runs" / f"{ctx.run_id}.json").exists()
