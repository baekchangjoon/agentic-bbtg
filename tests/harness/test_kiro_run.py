"""`bbtg run --runtime kiro` from outside, with the stand-in kiro-cli: adapter, tool server, policy and records are real."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
import yaml

from tests.harness.conftest import REPO_ROOT, write_policy
from tests.harness.kiro_standin import NOT_LOGGED_IN, install, run_bbtg

DECISION = ["call", "record_decision", {"subject": "범위", "background": "시험", "rationale": "근거", "chosen": "하나만"}]
LIST = ["call", "list_files", {"path": "."}]
DELEGATE = ["call", "delegate", {"mode": "session", "task": "맡긴 일"}]


@pytest.fixture
def bbtg(tmp_path, workdir, project_root):
    """Runs one request; whatever the test finds, nothing of the run may be left behind."""
    runs = []

    def start(scenario, *args, **options):
        run = run_bbtg(tmp_path, options.pop("workdir", workdir), project_root, scenario, *args, **options)
        runs.append(run)
        return run

    yield start
    for run in runs:
        left = run.left_running()
        run.kill()
        assert left == []
        assert run.left_folders() == []


def completed(run):
    assert run.exit_code == 0, (run.stdout, run.stderr, run.record)
    assert run.record["stop_reason"] == "completed" and run.record["cleanup_error"] is None
    assert not any(session.early_prompt for session in run.sessions)
    return run


DELEGATING_RUN = []


@pytest.fixture
def delegating_run(request):
    """One run for the tests that only read what it left: a target with settings of its own, and a main session that
    hands one task to a delegated one."""
    if not DELEGATING_RUN:
        workdir = request.getfixturevalue("workdir")
        (workdir / ".kiro/agents").mkdir(parents=True)
        (workdir / ".kiro/agents/other.json").write_text("{}")
        (workdir / "AGENTS.md").write_text("대상의 지침\n")
        DELEGATING_RUN.append(completed(request.getfixturevalue("bbtg")({
            "main": {"steps": [DELEGATE, ["say", "끝"]], "credits": [0.5]},
            "sub": {"steps": [LIST, ["say", "하위의 답"]], "credits": [0.25]}}, "--model", "glm-5")))
    run = DELEGATING_RUN[0]
    assert [session.depth for session in run.sessions] == [0, 1]
    return run


def test_req277_a_request_is_carried_through(bbtg):
    run = completed(bbtg({"main": {"steps": [DECISION, ["say", "다 했다"]]}}))
    assert "다 했다" in run.stdout.splitlines()
    assert run.record["runtime"] == "kiro" and run.record["final_text"] == "다 했다"
    assert [row["chosen"] for row in run.rows("decision")] == ["하나만"]
    (session,) = run.sessions
    assert json.loads(session.calls[0][1])["ok"] is True
    (prompt,) = session.sent("session/prompt")
    assert "<<<REQUEST\n요청\nREQUEST>>>" in prompt["prompt"][0]["text"]


def test_req277_native_skills_fall_back_to_delegation(bbtg, project_root):
    write_policy(project_root, agent={"skill_exposure": "native_skill", "main_role": "judge_and_work"})
    run = completed(bbtg({}))
    assert run.record["skill_exposure"] == {"policy": "native_skill", "used": "delegate"}


def test_req278_a_delegated_session_gets_the_same_runtime_and_model(delegating_run):
    main, sub = delegating_run.sessions
    assert [main.model, sub.model] == ["glm-5", "glm-5"]
    answer = json.loads(main.calls[0][1])
    assert answer["ok"] and answer["final_text"] == "하위의 답" and answer["stop_reason"] == "completed"
    assert sub.sent("session/prompt")[0]["prompt"] == [{"type": "text", "text": "맡긴 일"}]


def test_req279_the_session_is_apart_from_the_users_and_the_targets_settings(delegating_run):
    run = delegating_run
    workdir = Path(json.loads(run.sessions[0].agent["mcpServers"]["bbtg"]["env"]["BBTG_CTX"])["workdir"])
    assert (workdir / ".kiro/agents/other.json").exists() and (workdir / "AGENTS.md").exists()
    for session in run.sessions:
        home, cwd = Path(session.env["KIRO_HOME"]).resolve(), session.cwd.resolve()
        for folder in (home, cwd):
            assert run.temp.resolve() in folder.parents
            assert workdir.resolve() not in folder.parents and run.home.resolve() not in folder.parents
        assert home != cwd and home not in cwd.parents and cwd not in home.parents
        assert session.files == [".kiro/agents/bbtg.json"]
        assert session.sent("session/new")[0]["cwd"] == str(session.cwd)
    main, sub = run.sessions
    assert main.env["KIRO_HOME"] != sub.env["KIRO_HOME"] and main.cwd != sub.cwd
    made = [session.cwd.relative_to(run.temp.resolve()).parts[0] for session in run.sessions]
    assert made[0] == made[1] and made[0].startswith("bbtg-kiro-")   # one folder for the whole run
    assert not (run.home / ".kiro").exists()   # where the stand-in writes without a KIRO_HOME


def test_req279_the_agent_file(delegating_run):
    session = delegating_run.sessions[0]
    agent = session.agent
    assert agent["name"] == "bbtg" and session.sent("session/new")[0]["_meta"]["kiro"]["modeId"] == "bbtg"
    assert agent["tools"] == ["@bbtg"] and agent["includeMcpJson"] is False and agent["resources"] == []
    rules = [(rule["capability"], rule["match"], rule["effect"]) for rule in agent["permissions"]["rules"]]
    assert sorted(rules) == sorted([("mcp", ["*"], "allow"), *((name, ["*"], "deny") for name in (
        "fs_read", "fs_write", "shell", "web_fetch", "web_search"))])
    assert list(agent["mcpServers"]) == ["bbtg"]
    server = agent["mcpServers"]["bbtg"]
    assert server["requestTimeout"] == 21600000 and server["timeout"] == 60000
    assert server["args"] == ["-m", "harness.runtime.mcp_server"] and server["env"]["BBTG_RUNTIME"] == "kiro"


def test_req279_content_sharing_and_telemetry_are_off(delegating_run):
    assert [session.settings for session in delegating_run.sessions] == 2 * [
        {"codeWhisperer.shareCodeWhispererContentWithAWS": False, "telemetry.enabled": False}]


def test_req279_only_the_names_of_secrets_are_in_the_agent_file(bbtg, project_root):
    write_policy(project_root, secrets={"env_names": ["BBTG_TEST_TOKEN"]})
    secret = f"v4lue-{uuid.uuid4().hex}"
    (session,) = completed(bbtg({"main": {"steps": [LIST, ["say", "끝"]]}}, env={"BBTG_TEST_TOKEN": secret})).sessions
    assert session.agent["mcpServers"]["bbtg"]["env"]["BBTG_SECRET_NAMES"] == "BBTG_TEST_TOKEN"
    assert secret not in json.dumps(session.agent)
    assert json.loads(session.calls[0][1])["ok"] is True   # the tool server saw the value, or it had not started


ALLOW = {"optionId": "yes", "name": "Allow", "kind": "allow_once"}
REJECT = {"optionId": "no", "name": "No", "kind": "reject_once"}


def test_req283_a_permission_request_is_rejected(bbtg):
    run = completed(bbtg({"main": {"steps": [["permission", [ALLOW, REJECT]], ["say", "끝"]]}}))
    (answer,) = run.sessions[0].answers
    assert answer["result"] == {"outcome": {"outcome": "selected", "optionId": "no"}}


def test_req283_without_a_reject_option_it_is_cancelled(bbtg):
    run = completed(bbtg({"main": {"steps": [["permission", [ALLOW]], ["say", "끝"]]}}))
    (answer,) = run.sessions[0].answers
    assert answer["result"] == {"outcome": {"outcome": "cancelled"}}


def test_req283_an_unknown_request_gets_method_not_found(bbtg):
    run = completed(bbtg({"main": {"steps": [["ask", "fs/read_text_file"], ["say", "끝"]]}}))
    (answer,) = run.sessions[0].answers
    assert answer["error"]["code"] == -32601 and "result" not in answer
    assert "fs/read_text_file" in answer["error"]["message"]


@pytest.mark.parametrize("steps, final", [
    ([["say", "앞의 글"], LIST, ["say", "뒤의 글"]], "뒤의 글"),
    ([["say", "앞의 글"], LIST], "앞의 글")], ids=["after", "before"])
def test_req284_the_final_text(steps, final, bbtg):
    assert completed(bbtg({"main": {"steps": steps}})).record["final_text"] == final


@pytest.mark.parametrize("policy_model, argument, given", [
    (None, None, "auto"), ("glm-5", None, "glm-5"), ("glm-5", "minimax-m2.5", "minimax-m2.5")])
def test_req285_the_model_kiro_is_given(policy_model, argument, given, bbtg, project_root):
    path = project_root / "policy/policy.yaml"
    data = yaml.safe_load(path.read_text())
    data["agent"].pop("model")
    if policy_model is not None:
        data["agent"]["model"] = policy_model
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    run = completed(bbtg({}, *([] if argument is None else ["--model", argument])))
    assert [session.model for session in run.sessions] == [given]


def test_req285_a_wrong_model_starts_nothing(bbtg, project_root):
    write_policy(project_root, agent={"model": ""})
    run = bbtg({})
    assert run.exit_code == 2 and run.stderr.startswith("bbtg: ") and len(run.stderr.splitlines()) == 1
    assert run.pids() == [] and run.record is None


def test_req287_credits_are_recorded_per_session_and_in_total(delegating_run):
    run = delegating_run
    assert [(row["depth"], row["usage"]["credits"]) for row in run.rows("session_end")] == [(1, 0.25), (0, 0.5)]
    assert run.record["usage"] == {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "credits": 0.75}
    assert run.record["cost_unit"] == "credits"


def test_req287_several_entries_are_added(bbtg):
    assert completed(bbtg({"main": {"credits": [0.25, 0.5]}})).record["usage"]["credits"] == 0.75


def test_req287_credits_after_the_response_are_waited_for(bbtg):
    run = completed(bbtg({"main": {"credits": [0.25], "late_credits": 1}}))
    assert run.record["usage"]["credits"] == 0.25 and "credits_incomplete" not in run.record["usage"]


def test_the_time_limit_ends_the_session(bbtg, project_root):
    write_policy(project_root, limits={"max_wall_minutes": 0.07})   # 4.2 s
    run = bbtg({"main": {"steps": [["sleep", 30]], "credits": None}})
    assert run.exit_code == 1 and run.record["stop_reason"] == "limit:max_wall_minutes"
    assert run.sessions[0].sent("session/prompt")   # it was in the turn
    assert [row["usage"]["credits"] for row in run.rows("session_end")] == [None]


def test_nothing_is_left_when_kiro_cli_is_missing(bbtg):
    run = bbtg({}, kiro=False)
    assert run.exit_code == 1 and run.record["stop_reason"] == "error"
    assert "Traceback" not in run.stderr and run.pids() == []


def test_lines_that_are_not_json_are_skipped(bbtg):
    noise = [["raw", "Update available"], ["raw", "[1, 2]"], ["raw", "3"], ["raw", ""]]
    assert completed(bbtg({"main": {"steps": [*noise, ["say", "끝"]]}})).record["final_text"] == "끝"


@pytest.mark.skipif(sys.platform != "darwin", reason="the request goes to the tool server in one environment variable, "
                                                     "of which Linux takes at most 128 KB")
def test_a_request_of_nearly_a_megabyte_arrives_whole(bbtg, tmp_path):
    request = "처음 " + "가나다" * 100_000 + " 마지막"   # 900 KB: the tool server is given it in its environment too
    (tmp_path / "request.txt").write_text(request, encoding="utf-8")
    run = completed(bbtg({"main": {"steps": [LIST, ["say", "끝"]]}}, "--request-file", str(tmp_path / "request.txt")))
    assert request in run.sessions[0].sent("session/prompt")[0]["prompt"][0]["text"]


def test_paths_with_spaces_and_korean(bbtg, tmp_path, workdir):
    folder = tmp_path / "작업 폴더"
    folder.mkdir()
    (folder / "임시").mkdir()
    target = workdir.rename(folder / "대상 저장소")
    run = completed(bbtg({"main": {"steps": [LIST, DELEGATE, ["say", "끝"]]}}, workdir=target,
                         env={"TMPDIR": str(folder / "임시")}))
    assert [session.cwd.is_relative_to(folder.resolve()) for session in run.sessions] == [True, True]
    listed, delegated = (json.loads(text) for _, text in run.sessions[0].calls)
    assert "README.md" in json.dumps(listed) and delegated["stop_reason"] == "completed"


def wait_until(condition, message, seconds=30.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, message
        time.sleep(0.02)


def in_the_start(run) -> bool:
    return any("tool_server" in path.read_text() for path in run.records_folder.glob("*/pids"))


def in_the_turn(run) -> bool:
    return any('"session/prompt"' in path.read_text() for path in run.records_folder.glob("*/received.jsonl"))


@pytest.mark.parametrize("phase, count", [(in_the_turn, 5), (in_the_start, 2)], ids=["turn", "start"])
def test_req292_two_signals_at_once_do_not_skip_the_cleanup(phase, count, tmp_path, workdir, project_root):
    """Several runs side by side: the second signal must meet a window of a few instructions."""
    runs = []
    try:
        for number in range(count):
            folder = tmp_path / f"run-{number}"
            folder.mkdir()
            runs.append(run_bbtg(folder, shutil.copytree(workdir, folder / "target"),
                                 shutil.copytree(project_root, folder / "project"),
                                 {"main": {"steps": [["sleep", 60]]}}, wait=False))
        for run in runs:
            wait_until(lambda: phase(run), "the phase was not reached")
            assert len(run.left_running()) == 3
            os.kill(run.process.pid, signal.SIGTERM)
            os.kill(run.process.pid, signal.SIGHUP)
            run.finish()
            assert (run.left_running(), run.left_folders()) == ([], [])
            assert run.exit_code == 1 and run.record["stop_reason"] == "interrupted"
    finally:
        for run in runs:
            run.kill()


def test_req279_the_request_reaches_the_tool_server_as_written(bbtg, project_root):
    """The engine puts the values of environment variables into the server entry of the agent file."""
    secret = f"v4lue-{uuid.uuid4().hex}"
    request = "토큰은 ${BBTG_TEST_SECRET}, 집은 ${HOME}, 그리고 $${HOME} $HOME \\u0024 끝"
    run = completed(bbtg({"main": {"steps": [DELEGATE, ["say", "끝"]]}}, "--request", request,
                         env={"BBTG_TEST_SECRET": secret}))
    assert len(run.sessions) == 2
    for session in run.sessions:
        assert session.env["BBTG_TEST_SECRET"] == secret
        assert json.loads(session.server_env["BBTG_CTX"])["request"] == request
    assert run.record["request"] == request
    files = [path for folder in (run.records_folder, project_root / ".run-state") for path in folder.rglob("*")
             if path.is_file() and path.name != "env.json"]
    assert len(files) > 10 and [path for path in files if secret in path.read_text(encoding="utf-8")] == []


def test_req279_another_value_the_engine_would_change_starts_nothing(bbtg):
    run = bbtg({}, "--model", "x-${HOME}")
    assert run.exit_code == 1 and run.record["stop_reason"] == "error" and run.pids() == []
    assert "BBTG_MODEL" in run.record["final_text"] and "${" not in run.record["final_text"]
    assert run.record["usage"]["credits"] == 0.0 and "credits_incomplete" not in run.record["usage"]


def failed_before_the_request(run) -> str:
    """The run's final text. Nothing was asked of the model, so nothing was paid for."""
    assert run.exit_code == 1 and run.record["stop_reason"] == "error" and run.record["error"] is None, run.record
    assert not any(session.sent("session/prompt") for session in run.sessions)
    assert run.record["usage"]["credits"] == 0 and "credits_incomplete" not in run.record["usage"]
    assert [row["usage"]["credits"] for row in run.rows("session_end")] == [0]
    assert "Traceback" not in run.stderr
    return run.record["final_text"]


@pytest.mark.parametrize("change, word", [
    ({"mode": "vibe"}, "mode"), ({"servers": ["bbtg", "intruder"]}, "intruder"), ({"server_status": "failed"}, "bbtg"),
    ({"drop_tool": "delegate"}, "delegate"), ({"tags": ["read", "write"]}, "write"),
    ({"models": ["auto"], "argument": "glm-5"}, "glm-5"), ({"collection": "enabled"}, "contentCollection")],
    ids=["mode", "servers", "server_status", "drop_tool", "tags", "models", "collection"])
def test_req280_nothing_is_sent_when_the_session_is_not_as_expected(change, word, bbtg):
    script = dict(change)
    arguments = ["--model", script.pop("argument")] if "argument" in script else []
    # only a tool that does not come is waited for; the others end the start long before its limit
    limits = {"BBTG_KIRO_MODEL_WAIT_S": "1", **({"BBTG_KIRO_START_LIMIT_S": "5"} if "drop_tool" in script else {})}
    text = failed_before_the_request(bbtg({"main": script}, *arguments, env=limits))
    assert word in text and ("took longer" in text) == ("drop_tool" in script)


@pytest.mark.parametrize("told", [None, "", 7])
def test_a_session_without_an_id_is_sent_nothing(told, bbtg):
    assert "sessionId" in failed_before_the_request(bbtg({"main": {"session_id": told}}))


def test_req280_a_model_that_is_listed_only_later_is_accepted(bbtg):
    """The real engine first lists auto alone, and all the models a moment later."""
    run = completed(bbtg({"main": {"late_models": 1.5}}, "--model", "glm-5"))
    assert run.sessions[0].model == "glm-5" and run.record["usage"]["credits"] == 0.1


def test_req294_kiro_cli_is_not_installed(bbtg):
    run = bbtg({}, kiro=False)
    text = failed_before_the_request(run)
    assert "kiro-cli" in text and "install" in text and run.pids() == []


def test_req294_not_logged_in(bbtg):
    run = bbtg({"main": {"auth_error": True}})
    assert NOT_LOGGED_IN in failed_before_the_request(run)
    assert run.commands() == [["acp", "--agent-engine", "v3"]]   # no login


def test_req294_the_end_of_stderr_is_told_when_the_engine_dies(bbtg):
    written = "".join(f"{number:05d}" for number in range(600))   # 3,000 characters
    run = bbtg({"main": {"steps": [["stderr", written], ["die"]]}})
    assert run.exit_code == 1 and run.record["stop_reason"] == "error"
    assert run.record["final_text"].endswith(written[-2000:]) and written[-2001:] not in run.record["final_text"]
    assert run.record["usage"]["credits_incomplete"] is True   # it died in the turn: what that cost is not known


def test_req294_a_secret_across_the_cut_leaves_no_piece(bbtg, project_root):
    write_policy(project_root, secrets={"env_names": ["BBTG_TEST_SECRET"]})
    secret = uuid.uuid4().hex + uuid.uuid4().hex
    written = "a" * 1000 + secret + "b" * 1980   # its last 20 characters are within the last 2,000
    run = bbtg({"main": {"steps": [["stderr", written], ["die"]]}}, env={"BBTG_TEST_SECRET": secret})
    assert run.record["stop_reason"] == "error" and run.record["final_text"].endswith("a***" + "b" * 1980)
    told = [run.stdout, run.stderr, *(path.read_text(encoding="utf-8")
                                      for path in (project_root / ".run-state").rglob("*") if path.is_file())]
    assert len(told) > 3
    assert not any(piece in text for piece in (secret[:8], secret[-8:]) for text in told)


def test_req294_a_megabyte_of_stderr_does_not_block(bbtg):
    run = completed(bbtg({"main": {"steps": [["stderr", "x" * 1_000_000], ["say", "다 했다"]]}}))
    assert run.record["final_text"] == "다 했다"


@pytest.mark.parametrize("change, reason, credits", [
    ({"prompt_error": "monthly usage limit has been reached"}, "monthly usage limit has been reached", None),
    ({"stop_reason": "refusal", "credits": [0.25]}, "refusal", 0.25)], ids=["error answer", "stop reason"])
def test_req294_a_turn_that_does_not_end_well_is_an_error(change, reason, credits, bbtg):
    run = bbtg({"main": change})
    assert run.exit_code == 1 and run.record["stop_reason"] == "error" and reason in run.record["final_text"]
    assert [row["usage"]["credits"] for row in run.rows("session_end")] == [credits]


APPROVED = {"BBTG_JUDGEMENT": "1", "BBTG_MAX_CREDITS": "5", "BBTG_MAX_MINUTES": "10", "BBTG_KIRO_CONTEXT": "j3"}


def test_req296_nothing_starts_without_the_approved_limits(tmp_path):
    """The paid test itself, never with all it needs. Were its lock broken, it would meet stand-ins only."""
    refused = [(name, value) for name, values in (
        ("BBTG_MAX_CREDITS", (None, "", "many", "0", "-1", "nan", "inf")),
        ("BBTG_MAX_MINUTES", (None, "", "long", "0", "-1", "nan", "inf")),
        ("BBTG_KIRO_CONTEXT", (None, "", "j99"))) for value in values]
    env, records = install(tmp_path, {})
    started = tmp_path / "started"
    for name in ("claude", "docker", "git"):   # git makes the working copy
        command = tmp_path / "fake-bin" / name
        command.write_text(f'#!/bin/sh\necho {name} "$@" >> "{started}"\nexit 1\n')
        command.chmod(0o755)
    env = {name: value for name, value in env.items() if name not in APPROVED}
    folder = REPO_ROOT / "tests/judgement/work/kiro-runtime"
    copies = sorted(folder.glob("*"))

    def paid_test(given):
        return subprocess.Popen(
            [sys.executable, "-m", "pytest", "tests/judgement/test_kiro_runtime.py", "-q", "-rs", "-p", "no:cacheprovider"],
            cwd=REPO_ROOT, env={**env, **{name: value for name, value in given.items() if value is not None}},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    runs = [paid_test({**APPROVED, "BBTG_JUDGEMENT": None})]
    try:
        runs += [paid_test({**APPROVED, name: value}) for name, value in refused]
        skipped, *failed = [run.communicate(timeout=120)[0] for run in runs]
    finally:
        for run in runs:
            run.kill()
            run.wait()
    assert runs[0].returncode == 0 and "1 skipped" in skipped and "set BBTG_JUDGEMENT=1" in skipped
    for (name, _), run, told in zip(refused, runs[1:], failed, strict=True):
        assert run.returncode == 1 and "1 failed" in told, told
        assert f"nothing was started: {name} must be" in told
    assert not started.exists() and list(records.iterdir()) == []
    assert sorted(folder.glob("*")) == copies
