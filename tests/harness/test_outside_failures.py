"""A store that fails gives an answer that says so, and the other stores are still read."""
from __future__ import annotations

import pytest

from tests.harness.outside_support import SECOND_STORE, SINCE, STORE, each_http_case

BODY = "본문에 실려 온 긴 글 " * 50


@pytest.mark.parametrize("failure", [401, 403, 404, "unreachable", 429])
@each_http_case
def test_req273_one_store_fails_and_the_other_is_read(open_store, fakes, second_fakes, unused_port, case, failure):
    if failure == "unreachable":
        fakes.outside.url = f"http://127.0.0.1:{unused_port}"
    else:
        fakes.outside.always = (failure, {"Retry-After": "30"} if failure == 429 else {}, {"message": BODY})
    store = open_store(case, fakes, second=second_fakes)
    for reading, ask in ((False, lambda name: store.list(name, f"since:{SINCE}", None)),
                         (True, lambda name: store.read(name, case.main_id))):
        fakes.outside.requests.clear()
        answer = ask(STORE)
        assert answer["ok"] is False and answer["error"] and BODY[:10] not in str(answer)
        assert answer.get("retry_after_s") == (30 if failure == 429 else None)
        asked = case.reads_of_a_missing_item if reading and failure == 404 else 1
        assert len(fakes.outside.requests) == (0 if failure == "unreachable" else asked)   # not tried again
        assert ask(SECOND_STORE)["ok"] is True
