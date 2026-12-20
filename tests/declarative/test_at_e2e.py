"""End-to-end acceptance tests of ``run-declarative`` (requirements REQ-002, 019-022,
024-026, 028, 030; level "E2E scripted-agent").

Each test runs the product out of process through the ``declarative_run`` fixture
(conftest.py) and reads only what the run left: exit code, output, the scripted
agent's log, the work branch and the record refs on the bare remote.

The order of the tool calls is in these tests and nowhere else. Every test writes
its agent script as data; the scripts take the two targets in different orders
(interleaved in REQ-019, the second target first in REQ-021), and every test that
runs a session compares the guard's call record with its own script.

The build double (e2e_entry.py) answers a generated case with the status code the
test gives it (``build={"sut": {"<case id>": 404}}``): a case whose spec expects
another status fails with RestAssured's ``Expected status code <N> but was <M>``,
and passes once the spec is corrected.
"""

from __future__ import annotations

import copy
import re
import stat
import uuid
from pathlib import Path

import pytest
import yaml

from .conftest import SRC, TARGET_A, TARGET_B, LiveRun, generated_class

GUARD_PROFILE = "agentic-bbtg-guard"
GUARD_TOOLS = ("facts", "probe-sut", "write-spec", "edit-spec", "render", "validate", "run",
               "defer", "finish")
DEFAULT_POLICY = SRC / "agentic_bbtg" / "declarative" / "policy.yaml"

# A guard tool name, and a sentence that puts two of them in an order: joined by
# an arrow, "다음에", "then" or "먼저" (REQ-020: the prompt must have none).
_TOOL = r"(?<![A-Za-z0-9_-])(?:" + "|".join(map(re.escape, GUARD_TOOLS)) + r")(?![A-Za-z0-9_-])"
_LINK = r"(?:→|⇒|->|=>|다음에|먼저|(?<![A-Za-z])[Tt][Hh][Ee][Nn](?![A-Za-z]))"
_SENTENCE = r"[^\n.。]*?"
ORDERED_TOOLS = re.compile(rf"{_TOOL}{_SENTENCE}{_LINK}{_SENTENCE}{_TOOL}"
                           rf"|먼저{_SENTENCE}{_TOOL}{_SENTENCE}{_TOOL}")


# -- script building blocks (data; the tests decide the order) ---------------------


def call(tool: str, target: str | None = None, **arguments) -> dict:
    """One guard call of the script, with a reason and an alternative of its own."""
    args = {"reason": f"{tool}: the next thing this script wants",
            "alternatives": f"not calling {tool} now"}
    if target is not None:
        args["target"] = target
    args.update(arguments)
    return {"call": tool, "args": args}


def spec(target: str, case: str, status: int, source: str = "spec") -> dict:
    """A valid spec (slot values of the rest template) with one case."""
    one = {"name": case, "expected_status": status, "expected_status_source": source}
    placeholders = re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", target)
    if placeholders:
        one["path_params"] = [{"name": name, "value": "1"} for name in placeholders]
    return {"cases": [one]}


def through_run(target: str, case: str, status: int) -> list[dict]:
    """The calls that take ``target`` from nothing to a run of its tests."""
    return [call("write-spec", target, spec=spec(target, case, status)),
            call("render", target), call("validate", target), call("run", target)]


def scripted_calls(script: dict) -> list[tuple[str, str | None]]:
    return [(step["call"], step["args"].get("target"))
            for step in script["steps"] if "call" in step]


def default_policy() -> dict:
    return copy.deepcopy(yaml.safe_load(DEFAULT_POLICY.read_text("utf-8")))


# -- the ten ----------------------------------------------------------------------


def test_req002_unknown_condition_stops_before_prompt(declarative_run):
    """REQ-002: 모르는 조건 이름은 시작 전에 거부한다."""
    policy = default_policy()
    for tool in policy["tools"]:
        if tool["name"] == "render":
            tool["when"] = ["has_spec", "no_such_condition"]
    out = declarative_run({"steps": [call("facts"), *through_run(TARGET_A, "creates_pet", 200)]},
                          policy=policy)

    assert "no_such_condition" in out.output, out.summary()
    assert out.exit_code == 2, out.summary()
    # a policy error, not a command line the CLI did not understand
    assert "usage:" not in out.stderr, out.summary()
    assert out.prompts == []
    assert out.mcp_results == []
    assert out.guard_calls == []
    assert out.commits == []


def test_req019_only_gated_targets_committed(declarative_run):
    """REQ-019: 게이트 통과 대상만 커밋된다."""
    # 1) A passes, B is deferred, the agent says "partial". The two targets are
    #    worked on in turns, B's spec first.
    why_deferred = "no contract says what a missing owner answers"
    script = {"steps": [
        call("facts"),
        call("write-spec", TARGET_B, spec=spec(TARGET_B, "updates_owner", 200)),
        call("write-spec", TARGET_A, spec=spec(TARGET_A, "creates_pet", 200)),
        call("render", TARGET_A),
        call("render", TARGET_B),
        call("validate", TARGET_B),
        call("validate", TARGET_A),
        call("run", TARGET_A),
        call("defer", TARGET_B, reason=why_deferred),
        call("finish", status="partial"),
    ]}
    out = declarative_run(script)

    assert out.exit_code == 0, out.summary()
    assert out.call_sequence() == scripted_calls(script)   # the script's order, as written
    assert [r["outcome"] for r in out.replies()] == ["ok"] * len(script["steps"]), out.replies()
    assert out.committed_test(TARGET_A) is not None, out.committed_files
    assert out.committed_test(TARGET_B) is None
    assert not [p for p in out.committed_files if generated_class(TARGET_B) in p]
    assert len(out.commits) == 1
    reasons = out.backlog_reasons()
    assert set(reasons) == {TARGET_B}, out.backlog
    assert reasons[TARGET_B] == "agent-deferred"          # D-22: an enum value, no free text
    assert why_deferred in out.backlog_notes()[TARGET_B]

    # 2) A passes, then its spec is edited and the session just ends: the passed
    #    run is no longer the run of the current spec.
    script = {"steps": [
        call("facts"),
        *through_run(TARGET_A, "creates_pet", 200),
        call("edit-spec", TARGET_A, spec=spec(TARGET_A, "creates_pet_again", 200)),
    ]}
    out = declarative_run(script)

    assert out.exit_code == 0, out.summary()
    assert out.call_sequence() == scripted_calls(script)
    assert out.replies("run", TARGET_A)[0]["outcome"] == "ok"   # it had passed
    assert out.commits == []
    assert out.committed_test(TARGET_A) is None
    assert TARGET_A in out.backlog_reasons(), out.backlog


def test_req020_happy_path(declarative_run):
    """REQ-020: 정상 경로가 끝까지 돈다."""
    script = {"credits": 0.5, "steps": [
        call("facts"),
        *through_run(TARGET_A, "creates_pet", 200),
        call("finish", status="success"),
    ]}
    out = declarative_run(script, endpoints=(TARGET_A,))

    assert out.exit_code == 0, out.summary()
    assert len(out.commits) == 1
    assert out.committed_test(TARGET_A) is not None, out.committed_files
    assert out.backlog_reasons() == {}

    # six calls on record, in the script's order, with what the agent gave as its why
    calls = out.guard_calls
    assert len(calls) == 6
    assert out.call_sequence() == scripted_calls(script) == [
        ("facts", None), ("write-spec", TARGET_A), ("render", TARGET_A),
        ("validate", TARGET_A), ("run", TARGET_A), ("finish", None)]
    assert [c["outcome"] for c in calls] == ["ok"] * 6, calls
    for record, step in zip(calls, script["steps"]):
        assert record["reason"] == step["args"]["reason"]
        assert record["alternatives"] == step["args"]["alternatives"]

    # one prompt, and it lists no tools in an order
    assert len(out.prompts) == 1
    prompt = out.prompts[0]
    assert ORDERED_TOOLS.search(prompt) is None, ORDERED_TOOLS.search(prompt).group(0)
    for ordered in ("facts → write-spec → render", "call facts, then write-spec",
                    "먼저 facts를 부르고 그 뒤에 render를 부른다", "validate 다음에 run"):
        assert ORDERED_TOOLS.search(ordered), ordered   # the check itself can see an order
    assert ORDERED_TOOLS.search(DEFAULT_POLICY.read_text("utf-8")) is None

    # the session is one prompt on the budget
    assert out.cost is not None
    assert out.cost["totals"]["prompts"] == 1
    assert out.cost["totals"]["credits"] == pytest.approx(0.5)


def test_req021_recover_after_failure(declarative_run):
    """REQ-021: 실패 뒤 복구 경로가 돈다."""
    # The SUT answers the case with 404. The first spec expects 400: its run fails,
    # the agent asks the SUT, corrects the spec and runs again. B is done first.
    probe_body = '{"error": "owner not found"}'
    script = {"steps": [
        call("facts"),
        *through_run(TARGET_B, "updates_owner", 200),
        *through_run(TARGET_A, "owner_missing", 400),
        call("probe-sut", TARGET_A, method="GET", path="/owners/999999/pets"),
        call("edit-spec", TARGET_A, spec=spec(TARGET_A, "owner_missing", 404, "observed")),
        call("render", TARGET_A),
        call("validate", TARGET_A),
        call("run", TARGET_A),
        call("finish", status="success"),
    ]}
    out = declarative_run(script, build={
        "sut": {"owner_missing": 404},
        "probe": {"status": 404, "headers": {"Content-Type": "application/json"},
                  "body": probe_body}})

    assert out.exit_code == 0, out.summary()
    assert out.call_sequence() == scripted_calls(script)

    first, second = out.replies("run", TARGET_A)
    assert first["outcome"] == "fail" and first["is_error"] is True, first
    assert any(f.get("case") == "owner_missing" and f.get("expected_status") == 400
               and f.get("actual_status") == 404
               for f in first["detail"].get("failures") or []), first["detail"]
    assert second["outcome"] == "ok", second
    probe = out.replies("probe-sut")[0]
    assert probe["outcome"] == "ok" and probe["detail"]["status"] == 404, probe
    assert probe["detail"]["body"] == probe_body
    assert out.replies("finish")[0]["outcome"] == "ok"

    committed = out.committed_test(TARGET_A)
    assert committed is not None, out.committed_files
    assert "statusCode(404)" in committed          # the second spec's test
    assert "statusCode(400)" not in committed
    assert out.committed_test(TARGET_B) is not None
    assert len(out.commits) == 2
    assert out.backlog_reasons() == {}

    # 2) The other way to fail (design AT-2): validate fails. The first spec has a
    #    case the build double does not compile; the agent replaces the spec,
    #    renders and validates again, runs and finishes.
    script = {"steps": [
        call("facts"),
        call("write-spec", TARGET_A, spec=spec(TARGET_A, "does_not_compile", 200)),
        call("render", TARGET_A),
        call("validate", TARGET_A),
        call("edit-spec", TARGET_A, spec=spec(TARGET_A, "creates_pet", 200)),
        call("render", TARGET_A),
        call("validate", TARGET_A),
        call("run", TARGET_A),
        call("finish", status="success"),
    ]}
    out = declarative_run(script, endpoints=(TARGET_A,),
                          build={"compile_errors": ["does_not_compile"]})

    assert out.exit_code == 0, out.summary()
    assert out.call_sequence() == scripted_calls(script)      # the guard's record, in order
    assert [c["outcome"] for c in out.guard_calls] == \
        ["ok", "ok", "ok", "fail", "ok", "ok", "ok", "ok", "ok"], out.guard_calls
    failed, validated = out.replies("validate", TARGET_A)
    assert failed["outcome"] == "fail" and failed["is_error"] is True, failed
    assert failed["detail"]["gate"] == "compile", failed["detail"]   # the gate that failed
    assert validated["outcome"] == "ok", validated
    assert out.replies("run", TARGET_A)[0]["outcome"] == "ok"
    assert out.replies("finish")[0]["outcome"] == "ok"

    committed = out.committed_test(TARGET_A)
    assert committed is not None, out.committed_files
    assert "creates_pet" in committed                 # the second spec's test
    assert "does_not_compile" not in committed
    assert len(out.commits) == 1
    assert out.backlog_reasons() == {}


def test_req022_stops_at_run_limit(declarative_run):
    """REQ-022: 상한 도달 뒤 멈춘다."""
    # The SUT answers 404; none of the three specs expects that.
    script = {"steps": [
        call("facts"),
        *through_run(TARGET_A, "owner_missing", 400),
        call("edit-spec", TARGET_A, spec=spec(TARGET_A, "owner_missing", 422)),
        call("render", TARGET_A), call("validate", TARGET_A), call("run", TARGET_A),
        call("edit-spec", TARGET_A, spec=spec(TARGET_A, "owner_missing", 500)),
        call("render", TARGET_A), call("validate", TARGET_A), call("run", TARGET_A),
        call("run", TARGET_A),                      # a fourth run: over the limit of 3
        call("finish", status="stopped"),
    ]}
    out = declarative_run(script, endpoints=(TARGET_A,), build={"sut": {"owner_missing": 404}})

    assert out.exit_code == 0, out.summary()
    assert out.call_sequence() == scripted_calls(script)
    runs = out.replies("run", TARGET_A)
    assert [r["outcome"] for r in runs] == ["fail", "fail", "fail", "rejected"], runs
    assert "under_attempt_limit" in runs[3]["unmet"]
    assert out.replies("finish")[0]["outcome"] == "ok"
    assert out.commits == []
    assert out.committed_test(TARGET_A) is None
    assert out.backlog_reasons() == {TARGET_A: "attempts-exhausted"}, out.backlog


def test_req024_profile_fallback_stops(declarative_run):
    """REQ-024: 프로필이 어긋나면 프롬프트 없이 멈춘다."""
    steps = [call("facts"), *through_run(TARGET_A, "creates_pet", 200),
             call("finish", status="success")]

    # 1) the session came up in kiro's default mode, not in the guard profile
    out = declarative_run({"mode_id": "kiro_default", "steps": steps}, endpoints=(TARGET_A,))
    assert out.exit_code == 4, out.summary()
    assert out.agent_started                       # the mode is known only from a live session
    assert out.prompts == []
    assert "session/prompt" not in out.agent_log["methods"]
    assert out.mcp_results == []
    assert "kiro_default" in out.output and GUARD_PROFILE in out.output, out.summary()
    assert out.commits == []

    # 2) the mode is right, but the session also offers a shell
    out = declarative_run({"extra_tools": ["shell"], "steps": steps}, endpoints=(TARGET_A,))
    assert out.exit_code == 4, out.summary()
    assert out.agent_started
    assert out.prompts == []
    assert "session/prompt" not in out.agent_log["methods"]
    assert out.mcp_results == []
    assert "shell" in out.output, out.summary()
    assert out.commits == []


def test_req025_non_guard_tool_drops_turn(declarative_run):
    """REQ-025: 가드 밖 도구 호출은 턴을 버린다."""
    # 1) a guard tool is no violation: the turn is kept
    out = declarative_run({"steps": [call("facts")]})
    assert out.exit_code == 0, out.summary()
    assert out.agent_log["cancelled"] is False
    assert out.call_sequence() == [("facts", None)]
    assert out.guard_calls[0]["outcome"] == "ok"
    assert out.decisions("guardrail-block") == []
    assert "guardrail" not in out.backlog_reasons().values()

    # 2) B passes its gates, then the agent runs a tool of kind "execute"
    script = {"steps": [
        call("facts"),
        *through_run(TARGET_B, "updates_owner", 200),
        {"acp_tool": {"kind": "execute", "title": "shell"}},
        {"hang": True},
    ]}
    out = declarative_run(script)
    assert out.exit_code == 0, out.summary()
    assert out.replies("run", TARGET_B)[0]["outcome"] == "ok"   # there was something to commit
    assert out.agent_log["cancelled"] is True
    assert len(out.decisions("guardrail-block")) >= 1
    assert out.commits == []
    assert out.committed_files == []
    assert out.backlog_reasons() == {TARGET_A: "guardrail", TARGET_B: "guardrail"}, out.backlog


def test_req026_finalizes_after_cut_session(declarative_run):
    """REQ-026: 세션이 끊겨도 마감은 동작한다."""
    script = {"steps": [
        call("facts"),
        *through_run(TARGET_A, "creates_pet", 200),
        {"hang": True},                              # no finish: the time limit ends it
    ]}
    out = declarative_run(script,
                          org_policy_overrides={"declarative": {"session_timeout_sec": 12}})

    assert out.exit_code == 5, out.summary()
    assert out.agent_log["cancelled"] is True
    assert out.call_sequence() == scripted_calls(script)
    assert out.replies("run", TARGET_A)[0]["outcome"] == "ok"
    assert out.committed_test(TARGET_A) is not None, out.committed_files
    assert out.committed_test(TARGET_B) is None
    assert len(out.commits) == 1
    assert len(out.decisions("cap-reached")) >= 1
    assert TARGET_B in out.backlog_reasons(), out.backlog
    assert TARGET_A not in out.backlog_reasons()


def test_req028_guard_state_outside_snapshot(declarative_run):
    """REQ-028: 가드 상태는 에이전트가 읽을 수 없다."""
    reason_mark = f"reason-mark-{uuid.uuid4().hex}"   # ends up in the guard's call log
    build_mark = f"build-mark-{uuid.uuid4().hex}"     # is in the build double's answers
    script = {"steps": [
        call("facts", reason=reason_mark),
        call("write-spec", TARGET_A, spec=spec(TARGET_A, "owner_missing", 400),
             alternatives=reason_mark),
        call("render", TARGET_A),
        {"hang": True},
    ]}

    def look(live: LiveRun) -> None:
        snapshot = live.snapshot_dir
        files = live.snapshot_files()
        assert any(p.name == "pom.xml" for p in files), files   # it is the repository snapshot
        forbidden = ["state", "guard-calls", ".sock"] + [p.name for p in live.private_files]
        for path in files:
            relative = str(path.relative_to(snapshot)).lower()
            assert not [word for word in forbidden if word.lower() in relative], relative
            mode = path.lstat().st_mode
            assert not stat.S_ISSOCK(mode), relative
            if stat.S_ISREG(mode):
                data = path.read_bytes()
                assert reason_mark.encode() not in data, relative
                assert build_mark.encode() not in data, relative

        # the guard's own places are elsewhere
        log = live.agent_log
        command = log["mcp_command"]
        socket_path = Path(command[command.index("--socket") + 1])
        tools_file = Path(command[command.index("--tools") + 1])
        process_dir = Path(log["cwd"])
        assert socket_path.exists()
        for outside in (socket_path, tools_file, process_dir, *live.private_files):
            assert snapshot.resolve() not in outside.resolve().parents, outside
        assert process_dir.resolve() != snapshot.resolve()

        # and the call log does exist while the run goes on, outside the snapshot
        holders = [p for root in (live.state_dir, live.temp_root) for p in root.rglob("*")
                   if p.is_file() and snapshot.resolve() not in p.resolve().parents
                   and reason_mark.encode() in p.read_bytes()]
        assert holders, "no guard call log found under the state or temporary directory"

    # the time limit ends the session
    out = declarative_run(script, build={"sut": {"owner_missing": 404}, "marker": build_mark},
                          org_policy_overrides={"declarative": {"session_timeout_sec": 8}},
                          during_hang=look)
    assert out.inspected
    assert out.exit_code == 5, out.summary()
    assert isinstance(out.agent_log["mcp_pid"], int)
    out.assert_clean()   # agent, proxy, socket directory and profile directory are gone

    # a violation ends the session
    out = declarative_run({"steps": [call("facts"),
                                     {"acp_tool": {"kind": "execute", "title": "shell"}},
                                     {"hang": True}]})
    assert out.exit_code == 0, out.summary()
    assert isinstance(out.agent_log["mcp_pid"], int)
    out.assert_clean()


def test_req030_container_mode_refused(declarative_run):
    """REQ-030: 컨테이너 모드에서는 시작하지 않는다."""
    out = declarative_run({"steps": [call("facts")]},
                          org_policy_overrides={"containers": {"allow_host_agent": False}})

    assert out.exit_code == 4, out.summary()
    assert not out.agent_started                   # no agent process at all
    assert out.prompts == []
    assert "host mode only" in out.output, out.summary()
    assert out.commits == []
    assert out.guard_calls == []


# -- added with the review fixes (REQ-036, REQ-039) -----------------------------------


def test_req036_policy_without_mandatory_condition_stops_before_prompt(declarative_run):
    """REQ-036: 정책은 도구의 필수 조건을 뺄 수 없다."""
    policy = default_policy()
    for tool in policy["tools"]:
        if tool["name"] == "run":
            tool["when"] = ["validated_current"]          # under_attempt_limit left out
    out = declarative_run({"steps": [call("facts"), *through_run(TARGET_A, "creates_pet", 200)]},
                          policy=policy)

    assert out.exit_code == 2, out.summary()
    assert "under_attempt_limit" in out.output and "'run'" in out.output, out.summary()
    assert "usage:" not in out.stderr, out.summary()
    assert out.prompts == []
    assert out.mcp_results == []
    assert out.guard_calls == []
    assert out.commits == []


def test_req039_finish_then_time_limit_ends_normally(declarative_run):
    """REQ-039: finish가 받아들여진 뒤 세션이 시간 상한에 닿으면 정상 종료다."""
    script = {"steps": [
        call("facts"),
        *through_run(TARGET_A, "creates_pet", 200),
        call("defer", TARGET_B, reason="no contract for it"),
        call("finish", status="partial"),
        {"hang": True},                              # the agent never ends its turn
    ]}
    out = declarative_run(script,
                          org_policy_overrides={"declarative": {"session_timeout_sec": 12}})

    assert out.exit_code == 0, out.summary()
    assert out.agent_log["cancelled"] is True         # the time limit did cut the session
    assert out.call_sequence() == scripted_calls(script)
    assert out.replies("finish")[0]["outcome"] == "ok"
    assert out.committed_test(TARGET_A) is not None, out.committed_files
    assert len(out.commits) == 1
    assert out.decisions("cap-reached") == []
    assert out.backlog_reasons() == {TARGET_B: "agent-deferred"}, out.backlog


def test_req040_finish_at_the_tool_call_limit_with_an_open_target(declarative_run):
    """REQ-040: 도구 호출 상한에 닿으면 열린 대상이 있어도 finish를 받는다."""
    script = {"steps": [
        call("facts"),
        *through_run(TARGET_A, "creates_pet", 200),            # five calls: the limit
        call("write-spec", TARGET_B, spec=spec(TARGET_B, "updates_owner", 200)),
        call("finish", status="stopped"),                      # a target passed: not stopped
        call("finish", status="partial"),                      # B is still open
    ]}
    out = declarative_run(script,
                          org_policy_overrides={"declarative": {"tool_calls_per_run": 5}})

    assert out.exit_code == 0, out.summary()
    assert out.call_sequence() == scripted_calls(script)
    over = out.replies("write-spec", TARGET_B)[0]
    assert over["outcome"] == "rejected"
    assert over["detail"]["error"] == ("tool call limit reached (5 per run); "
                                       "only finish with status partial is accepted")
    assert [r["outcome"] for r in out.replies("finish")] == ["rejected", "ok"]
    assert out.committed_test(TARGET_A) is not None, out.committed_files
    assert len(out.commits) == 1
    assert out.backlog_reasons() == {TARGET_B: "cap"}, out.backlog
    assert len(out.decisions("cap-reached")) == 1
