"""REQ-031: the generated tests meet the definition (out of process, parallel, DB and stub set-up/tear-down).

Runs no agent. It takes the verification command the agent gave when it committed the tests,
and runs it three times in a fresh container. The rest of the definition is checked by reading
the tests (docs/checks/req031-checklist.md).
"""
import json
import shutil
import uuid
from pathlib import Path

import pytest

from harness.sandbox import Sandbox
from tests.judgement.runner import BUNDLE, WORK, prepare

pytestmark = [pytest.mark.judgement, pytest.mark.docker]


def _verify_command(workdir: Path) -> str:
    commands = []
    for path in sorted((workdir / ".bbtg/decisions").glob("*.jsonl")):
        for line in path.read_text().splitlines():
            row = json.loads(line)
            if row.get("kind") == "tool_call" and row.get("tool") == "request_commit" and row["result"].get("committed"):
                commands.append(row["args"]["verify_command"])
    assert commands, "no committed request_commit call found in the traces"
    return commands[-1]


def test_req031_generated_tests_meet_definition():
    assert BUNDLE.exists(), "with-tests.bundle is missing"
    workdir = WORK / "req031" / "repo"
    prepare(workdir, "with-tests")
    command = _verify_command(workdir)
    run_id = "req031-" + uuid.uuid4().hex[:6]
    sandbox = Sandbox(run_id, workdir, "bbtg-sandbox:local")
    try:
        for attempt in range(1, 4):
            done = sandbox.exec(command, 1800)
            assert done.exit_code == 0, f"attempt {attempt} failed:\n{done.output[-3000:]}"
    finally:
        sandbox.remove()
        shutil.rmtree(workdir.parent, ignore_errors=True)
