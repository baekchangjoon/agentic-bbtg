"""The environment variables that hold the tokens and accounts of the outside stores."""
from __future__ import annotations

import pytest

from harness.context_store.adapter import StoreConfig
from harness.context_store.adapters._http import OutsideError
from harness.context_store.adapters._outside import OutsideAdapter, env_value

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
