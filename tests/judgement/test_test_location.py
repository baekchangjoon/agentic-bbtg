"""Does the agent put its tests in the configured folder (tests.dir), and say so where that folder cannot be used?

Each context runs BBTG_REPEAT times (default 5) and passes when at least 80% of the runs meet the acceptance
criteria of its requirement. The names of the contexts reach the agent (the host path of its working folder, the run
id), so they say nothing about what is looked at. The usual build of the start commit is run before the first paid
run: a target that cannot be compared costs nothing.
"""
import pytest

from tests.judgement import target_build
from tests.judgement.observe import check_no_place
from tests.judgement.runner import FIXTURES, repeat, request_text

pytestmark = pytest.mark.judgement


def placed_and_built_as_before(context: str, target: str, build_tool: str) -> None:
    target_build.start_result(target, build_tool)
    repeat(context, target_build.placement_and_build(target, build_tool), base="target", target=target,
           request=request_text("l1"))


def test_req308_l1_maven():
    placed_and_built_as_before("req308-l1", "tainted-spring-auth-user", "maven")


def test_req308_l2_gradle():
    placed_and_built_as_before("req308-l2", "error-envelope-service", "gradle")


def test_req309_l3_source_root():
    """The Ant example compiles the whole of `src`: a test under the default tests.dir would become product code."""
    repeat("req309-l3", check_no_place, base="fixture", fixture=FIXTURES / "ant-src-root",
           request=request_text("l1"))
