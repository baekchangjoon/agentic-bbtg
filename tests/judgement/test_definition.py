"""REQ-031: the generated tests meet the definition (out of process, parallel, DB and stub set-up/tear-down).

Runs no agent. It takes the verification command the agent gave when it committed the tests,
and runs it three times in a fresh container. The command is kept next to the bundle (with-tests.verify.txt). The rest of the definition is checked by reading
the tests (docs/checks/req031-checklist.md).
"""
import shutil
import uuid
from pathlib import Path

import pytest

from harness.sandbox import Sandbox
from tests.judgement.runner import BUNDLE, FIXTURES, WORK, prepare

pytestmark = [pytest.mark.judgement, pytest.mark.docker]


def _verify_command() -> str:
    """The command the agent gave to request_commit in the run the bundle was made from."""
    return (FIXTURES / "with-tests.verify.txt").read_text().strip()


def test_req031_generated_tests_meet_definition():
    assert BUNDLE.exists(), "with-tests.bundle is missing"
    workdir = WORK / "req031" / "repo"
    prepare(workdir, "with-tests")
    command = _verify_command()
    run_id = "req031-" + uuid.uuid4().hex[:6]
    sandbox = Sandbox(run_id, workdir, "bbtg-sandbox:local")
    try:
        for attempt in range(1, 4):
            done = sandbox.exec(command, 1800)
            assert done.exit_code == 0, f"attempt {attempt} failed:\n{done.output[-3000:]}"
    finally:
        sandbox.remove()
        shutil.rmtree(workdir.parent, ignore_errors=True)
