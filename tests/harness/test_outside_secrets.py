"""The environment variables that hold the tokens and accounts of the outside stores."""
from __future__ import annotations

import pytest

from harness.context_store.adapter import StoreConfig
from harness.context_store.adapters._http import OutsideError
from harness.context_store.adapters._outside import OutsideAdapter, env_value
from tests.harness.outside_support import SINCE, STORE, each_http_case

VARIABLE = "ghp_realTokenPastedHere"   # the mistake to expect: the token itself where the variable's name belongs


@pytest.mark.parametrize("value", [None, "", " \n"])
def test_req274_a_variable_that_is_empty_is_named_by_its_key_only(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(VARIABLE, raising=False)
    else:
        monkeypatch.setenv(VARIABLE, value)
    with pytest.raises(OutsideError) as refused:
        env_value({"token_env": VARIABLE}, "token_env")
    assert "token_env" in str(refused.value) and VARIABLE not in str(refused.value)


def test_req274_a_key_that_is_not_there_gives_no_value(monkeypatch):
    monkeypatch.setenv(VARIABLE, "fake-token-value-0001")
    assert env_value({}, "token_env") is None
    assert env_value({"token_env": VARIABLE}, "token_env") == "fake-token-value-0001"


def test_req274_a_store_whose_variable_is_empty_can_still_be_described(monkeypatch):
    monkeypatch.delenv(VARIABLE, raising=False)

    class Toy(OutsideAdapter):
        kind = "toy"
        versions = ("1",)
        format_name = "toy.rest"
        item_kinds = ["message"]

    config = StoreConfig("ext", "toy", None, "read_only", {"token_env": VARIABLE}, None)
    assert Toy(config, None).describe().item_kinds == ["message"]


@each_http_case
def test_req274_no_value_in_answers_records_or_the_run(open_run, fakes, case):
    executor = open_run(case, fakes)
    calls = [("context_list", {"store": STORE, "query": f"since:{SINCE}"}),
             ("context_read", {"store": STORE, "id": case.main_id})]
    answers = [executor.call(*call) for call in calls]
    assert all(answer["ok"] for answer in answers)
    calls[0][1]["query"] = f"in:{case.main_id}"   # not the listing that is kept
    for status in (401, 500):
        fakes.outside.always = (status, {}, {"message": f"refused: {list(case.env.values())}"})
        answers += [executor.call(*call) for call in calls]
    assert not any(answer["ok"] for answer in answers[2:])
    written = [path.read_text() for path in executor.ctx.state_dir.rglob("*") if path.is_file()]
    assert written and case.env
    for value in case.env.values():
        assert not [text for text in (*map(str, answers), *written) if value in text]


@each_http_case
def test_req274_an_empty_variable_sends_nothing(open_store, fakes, monkeypatch, case):
    store = open_store(case, fakes)
    for name in case.env:
        with monkeypatch.context() as changed:
            changed.setenv(name, "")
            for answer in (store.list(STORE, f"since:{SINCE}", None), store.read(STORE, case.main_id)):
                assert answer["ok"] is False and "환경 변수" in answer["error"] and name not in answer["error"]
    assert case.env and fakes.calls() == 0
