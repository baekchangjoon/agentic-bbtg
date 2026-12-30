"""A request that reads more than one way: the agent decides how to read it, goes on, and says so (REQ-145).

Only what the declarations say is pinned; what an agent does with them is for the judgement tests."""
import pytest

from tests.harness.test_context_declarations import MAIN_DECLARATIONS, read, section


@pytest.mark.parametrize("path", MAIN_DECLARATIONS)
def test_req145_an_ambiguous_request_is_read_by_the_agent_and_the_run_goes_on(path):
    instructions = section(read(path), "## 사람의 지시")
    assert "요청이 둘 이상으로 읽히면 묻지 않고 스스로 해석해 진행한다." in instructions
    assert "최종 응답에 밝힌다" in instructions


@pytest.mark.parametrize("path", MAIN_DECLARATIONS)
def test_req145_the_final_response_says_how_the_request_was_read(path):
    [line] = [line for line in section(read(path), "## 끝맺음").splitlines() if "요청의 해석" in line]
    for part in ("어떻게 읽었는지", "까닭", "달리 읽으면", "다루지 않은 것"):
        assert part in line, (path, part)
