"""L2 at the runner boundary: hostile model output against the real local-http
runner and ask_json, runnable today.

For every answer schema the pipeline uses, a seeded chaos model answers with
mutations of a valid value (prose around JSON, two values, truncation, NaN,
duplicate keys, extra or missing fields, injection strings in valid slots ...).
Whatever it answers:

* a value that ask_json accepts is always valid against the schema;
* ask_json accepts exactly at the first answer the harness labels acceptable;
* it never sends more than json_retries + 1 prompts for one question;
* after json_retries + 1 bad answers it gives up with ``invalid-response``.

Seeds: ``AGENTIC_BBTG_E2E_CHAOS_SEEDS`` (default 25 per schema). A failing seed
is printed so it can be replayed exactly.
"""

from __future__ import annotations

import os

import jsonschema
import pytest

from .harness.fake_llm import ChaosBrain, FakeModelServer
from .harness.schema_fill import load_schema, valid_for

ANSWER_SCHEMAS = ["plan", "rca-output", "template", "input-matrix", "batch-map"]
SEEDS = int(os.environ.get("AGENTIC_BBTG_E2E_CHAOS_SEEDS", "25"))
RETRIES = 2


def _ask(url: str, schema: str):
    from agentic_bbtg.runners.base import RunnerRequest, ask_json
    from agentic_bbtg.runners.local_http import LocalHttpRunner
    runner = LocalHttpRunner(base_url=url, model="e2e", timeout=10)
    req = RunnerRequest(task_kind="e2e-chaos", schema_name=schema,
                        instructions="Answer with one JSON value.", inputs={"case": schema})
    return ask_json(runner, req, retries=RETRIES)


@pytest.mark.parametrize("schema", ANSWER_SCHEMAS)
def test_hostile_answers_never_pass_the_runner_boundary(schema):
    from agentic_bbtg.runners.base import Abandoned, JsonResult
    valid = valid_for(schema)
    schema_doc = load_schema(schema)
    problems = []
    for seed in range(SEEDS):
        brain = ChaosBrain({schema: valid}, seed, schemas={schema: schema_doc})
        with FakeModelServer(brain) as srv:
            result = _ask(srv.url, schema)
        labels = [label for _, label, _ in brain.served]
        acceptable = [ok for _, _, ok in brain.served]
        where = f"seed {seed} served {labels}"
        if len(srv.calls) > RETRIES + 1:
            problems.append(f"{where}: {len(srv.calls)} prompts")
        if isinstance(result, JsonResult):
            try:
                jsonschema.validate(result.value, schema_doc)
            except jsonschema.ValidationError as exc:
                problems.append(f"{where}: accepted an invalid value ({exc.message})")
            if not acceptable[-1]:
                problems.append(f"{where}: accepted {labels[-1]}")
            if any(acceptable[:-1]):
                problems.append(f"{where}: rejected an acceptable answer first")
        elif isinstance(result, Abandoned):
            if any(acceptable):
                problems.append(f"{where}: abandoned although an answer was acceptable")
            if result.reason != "invalid-response" or len(labels) != RETRIES + 1:
                problems.append(f"{where}: abandoned with {result.reason} after {len(labels)}")
    assert not problems, "\n".join(problems[:20])
