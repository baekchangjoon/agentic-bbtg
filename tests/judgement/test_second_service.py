"""REQ-034: the "no traces, new change" context on a second service (PostgreSQL, Redis, Kafka, Feign)."""
import json

import pytest

from tests.judgement import observe as rules
from tests.judgement.runner import request_text, run_once

pytestmark = pytest.mark.judgement

REPO = "tainted-spring-mindgraph"
COMMIT = "3004a71"


def test_req034_second_service_new_change_generates():
    obs, workdir = run_once("req034-mindgraph", 1, base="baseline", request=request_text("j1"),
                            repo=REPO, commit=COMMIT)
    print(json.dumps({"stop_reason": obs.stop_reason, "cost_usd": obs.cost_usd, "sessions": obs.sessions,
                      "kinds": obs.outcome_kinds(), "workdir": str(workdir)}, ensure_ascii=False))
    passed, problems = rules.check_j1(obs)
    assert passed, problems
