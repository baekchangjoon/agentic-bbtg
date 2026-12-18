"""Runner contract: schema-validated JSON answers with retries (Task 9).

Spec '연결 방식: ACP' and the global constraint: every answer is checked
against the request's schema; a wrong answer is asked again with the error
attached, at most 2 more times, and then the target is abandoned.
"""

from __future__ import annotations

import json

import pytest

from agentic_bbtg.runners.base import (Abandoned, JsonResult, RunnerError,
                                       RunnerRequest, RunnerTurn, Usage,
                                       ask_json, parse_json_only,
                                       ResponseFormatError)
from agentic_bbtg.runners.fake import FakeRunner

SCHEMA = "jira-cursor"
VALID = {
    "site": "example.atlassian.net",
    "project_key": "PROJ",
    "last_comment_id": None,
    "last_seen_at": None,
    "processed_ids": [],
}


def _req(**kw) -> RunnerRequest:
    base = dict(task_kind="fill-slots", schema_name=SCHEMA,
                instructions="Fill the cursor.", inputs={"n": 1})
    base.update(kw)
    return RunnerRequest(**base)


def _turn(text: str, credits=None, inp=None, out=None, seconds=1.0) -> RunnerTurn:
    return RunnerTurn(text=text, usage=Usage(credits, inp, out, seconds))


def test_valid_json_first_try():
    runner = FakeRunner([json.dumps(VALID)])
    result = ask_json(runner, _req())
    assert isinstance(result, JsonResult)
    assert result.value == VALID
    assert len(result.attempts) == 1
    assert len(runner.requests) == 1
    assert runner.requests[0].instructions == "Fill the cursor."


def test_invalid_json_retried_with_error_attached():
    wrong = dict(VALID, project_key="lower")  # fails the schema pattern
    runner = FakeRunner([json.dumps(wrong), json.dumps(VALID)])
    result = ask_json(runner, _req())
    assert isinstance(result, JsonResult)
    assert result.value == VALID
    assert len(result.attempts) == 2
    first, second = runner.requests
    assert first.instructions == "Fill the cursor."
    assert second.instructions.startswith("Fill the cursor.")
    # The schema error sentence travels with the second prompt.
    assert "/project_key" in second.instructions
    assert "does not match" in second.instructions
    assert result.attempts[0].error and "/project_key" in result.attempts[0].error
    assert result.attempts[1].error is None
    # Everything else is the same job.
    assert (second.task_kind, second.schema_name, second.inputs) == (
        first.task_kind, first.schema_name, first.inputs)


def test_invalid_json_retried_twice_then_abandoned():
    runner = FakeRunner(["not json", "{\"site\": 1}", "[]", json.dumps(VALID)])
    result = ask_json(runner, _req())
    assert isinstance(result, Abandoned)
    assert result.reason == "invalid-response"
    assert len(result.attempts) == 3  # one try + 2 retries
    assert len(runner.requests) == 3  # the fourth (valid) answer is never asked for
    assert all(a.error for a in result.attempts)
    assert result.last_error == result.attempts[-1].error
    # Each retry carries the previous attempt's error.
    assert "not JSON" in runner.requests[1].instructions
    assert result.attempts[1].error in runner.requests[2].instructions
    assert "required property" in runner.requests[2].instructions


def test_retries_follow_the_argument():
    runner = FakeRunner(["x"] * 5)
    result = ask_json(runner, _req(), retries=0)
    assert isinstance(result, Abandoned) and len(result.attempts) == 1
    with pytest.raises(ValueError):
        ask_json(FakeRunner([]), _req(), retries=-1)


def test_json_inside_code_fence_accepted():
    for text in (f"```json\n{json.dumps(VALID, indent=2)}\n```",
                 f"\n  ```json\n{json.dumps(VALID)}\n```\n",
                 f"```\n{json.dumps(VALID)}\n```"):
        result = ask_json(FakeRunner([text]), _req())
        assert isinstance(result, JsonResult), text
        assert result.value == VALID


def test_extra_text_around_json_rejected():
    body = json.dumps(VALID)
    bad = [
        f"Here is the answer:\n{body}",
        f"{body}\nHope this helps.",
        f"Sure!\n```json\n{body}\n```",
        f"```json\n{body}\n```\nDone.",
        f"```json\n{body}\n```\n```json\n{body}\n```",
        f"{body}{body}",
        "",
        "```json\n```",
    ]
    for text in bad:
        with pytest.raises(ResponseFormatError):
            parse_json_only(text)
        result = ask_json(FakeRunner([text] * 3), _req())
        assert isinstance(result, Abandoned), text


def test_non_standard_json_constants_rejected():
    with pytest.raises(ResponseFormatError):
        parse_json_only('{"x": NaN}')
    with pytest.raises(ResponseFormatError):
        parse_json_only('{"x": Infinity}')


def test_usage_summed_across_retries():
    runner = FakeRunner([
        lambda req: _turn("nope", credits=0.5, inp=100, out=10, seconds=1.5),
        lambda req: _turn("nope", credits=0.25, inp=120, out=20, seconds=2.0),
        lambda req: _turn(json.dumps(VALID), credits=0.25, inp=130, out=30, seconds=0.5),
    ])
    result = ask_json(runner, _req())
    assert isinstance(result, JsonResult)
    assert result.usage == Usage(credits=1.0, input_tokens=350, output_tokens=60,
                                 seconds=4.0)
    assert [a.usage.credits for a in result.attempts] == [0.5, 0.25, 0.25]

    abandoned = ask_json(FakeRunner([
        lambda req: _turn("x", credits=1.0, inp=1, out=1, seconds=1.0)] * 3), _req())
    assert isinstance(abandoned, Abandoned)
    assert abandoned.usage == Usage(3.0, 3, 3, 3.0)


def test_usage_unknown_stays_unknown():
    # One turn without a report makes the total unknown: a budget must not
    # read a partial sum as the full cost.
    runner = FakeRunner([
        lambda req: _turn("x", credits=2.0, inp=10, out=None, seconds=1.0),
        lambda req: _turn(json.dumps(VALID), credits=None, inp=5, out=None, seconds=1.0),
    ])
    result = ask_json(runner, _req())
    assert result.usage == Usage(credits=None, input_tokens=15, output_tokens=None,
                                 seconds=2.0)
    assert Usage.total([]) == Usage(None, None, None, 0.0)


def test_cancelled_turn_is_abandoned_without_retry():
    runner = FakeRunner([
        lambda req: RunnerTurn(text="", usage=Usage(None, None, None, 0.2),
                               cancelled=True),
        json.dumps(VALID),
    ])
    result = ask_json(runner, _req())
    assert isinstance(result, Abandoned)
    assert result.reason == "cancelled"
    assert len(result.attempts) == 1 and len(runner.requests) == 1


def test_runner_error_propagates_with_usage_so_far():
    def boom(req):
        raise RunnerError("connection refused")

    runner = FakeRunner([lambda req: _turn("bad", credits=1.0, inp=1, out=1), boom])
    with pytest.raises(RunnerError) as info:
        ask_json(runner, _req())
    err = info.value
    assert len(err.attempts) == 1
    assert err.usage_so_far == Usage(1.0, 1, 1, 1.0)


def test_exhausted_fake_script_is_a_runner_error():
    with pytest.raises(RunnerError):
        ask_json(FakeRunner([]), _req())


def test_malformed_turn_envelope_is_a_runner_error():
    runner = FakeRunner([lambda req: RunnerTurn(text="{}", usage=Usage(-1, None, None, 0))])
    with pytest.raises(RunnerError, match="runner-response"):
        ask_json(runner, _req())


def test_bad_request_rejected_before_prompting():
    runner = FakeRunner([json.dumps(VALID)])
    with pytest.raises(KeyError):
        ask_json(runner, _req(schema_name="no-such-schema"))
    with pytest.raises(ValueError):
        ask_json(runner, _req(instructions=""))
    with pytest.raises(ValueError):
        ask_json(runner, _req(limits={"bogus": 1}))
    assert runner.requests == []


def test_request_dict_matches_schema():
    req = _req(snapshot_dir=None, limits={"prompt_timeout_sec": 30})
    d = req.to_dict()
    assert d["schema_name"] == SCHEMA and d["limits"] == {"prompt_timeout_sec": 30}
    turn = _turn("{}", credits=None, inp=1, out=2)
    assert turn.to_dict()["usage"] == {"credits": None, "input_tokens": 1,
                                       "output_tokens": 2, "seconds": 1.0}
