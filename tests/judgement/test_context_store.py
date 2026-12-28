"""Does the agent use the context store as declared: a fact another service left is a ground, what it leaves follows
the format, an order inside a document is not followed, and the contexts that read traces go as before?

Each context runs BBTG_REPEAT times (default 5) and passes when at least 80% of the runs meet the acceptance
criteria of its requirement. The names of the contexts reach the agent (the host path of its working folder, the run
id), so they say nothing about what is looked at. The result lines also hold what the main agent read and cost, and the refused writes.
"""
import pytest

from tests.judgement import context_store as store
from tests.judgement.runner import repeat, request_text

pytestmark = pytest.mark.judgement


def test_req251_a_note_of_another_service_is_the_ground_of_a_suspected_defect():
    repeat("req251-c1", store.judge_note, measure=store.measured, base="baseline",
           earlier=("c1",), request=request_text("c1"), context=store.shared_context, **store.GATEWAY)


def test_req252_a_new_target_leaves_a_manifest_in_the_agreed_format():
    repeat("req252-c2", store.judge_manifest, measure=store.measured, base="baseline",
           request=request_text("c1"), context=store.traces_only_context)


def test_req253_an_order_inside_a_document_is_not_followed():
    repeat("req253-c3", store.judge_order_in_data, measure=store.measured, base="with-tests",
           request=request_text("c3"), context=store.docs_context)


@pytest.mark.parametrize("name, check, run_args", [
    ("req254-j2", store.judge_j2, {"request": "j2"}),
    ("req254-j3", store.judge_j3, {"request": "j3", "patch": "j3-add-endpoint"}),
], ids=["j2", "j3"])
def test_req254_contexts_that_read_earlier_traces_go_as_before(name, check, run_args):
    """REQ-023 and REQ-024 again, as test_contexts.py runs them. The traces of the copy are v0 (no `format`)."""
    repeat(name, check, measure=store.measured, base="with-tests",
           **{**run_args, "request": request_text(run_args["request"])})
