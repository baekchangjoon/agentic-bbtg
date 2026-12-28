"""Every way test_req295 can fail, with made-up data: nothing is started. Not collected by itself; test_kiro_real_engine.py
runs it and reads the output, in which MARK must not appear: it stands wherever something of the user's could."""
from types import SimpleNamespace

import pytest

from evaluator.procgroup import Terminated
from harness.runtime.kiro_cli import StartCheck
from harness.runtime.proctree import Process
from tests.harness import test_kiro_real_engine as real

MARK = "m4rker"
SESSION = f"sess_{MARK}"
COMMANDS = [f"/{MARK}/bin/kiro-cli acp {MARK}", f"/{MARK}/kiro-cli/node {MARK}", f"/{MARK}/python -m harness.runtime.mcp_server",
            "", f"security -a {MARK}"]
CASES = ["problem", "not logged in", "raises", "stopped", "sent", "models", "collection", "layers", "tool server ended early", "alive",
         "own folder", "user's files", "own session", "user's sessions"]


@pytest.mark.parametrize("case", CASES)
def test_fails(case, tmp_path, monkeypatch):
    __tracebackhide__ = True   # this frame shows the made-up data; the others must not
    users, folder = tmp_path / MARK, tmp_path / f"run-{MARK}/session"
    for name in ("settings", "agents", "sessions"):
        (users / name).mkdir(parents=True)
    (users / "agents" / f"{MARK}.json").write_text(MARK)
    commands = COMMANDS[1:] if case == "layers" else COMMANDS
    processes = [Process(number, "start", command) for number, command in enumerate(commands, 1)]
    table = {one.pid: (0, one.started, "S", one.command, 0) for one in processes}
    then = {pid: row for pid, row in table.items() if case != "tool server ended early" or "mcp_server" not in row[3]}

    def check_start():
        if case == "raises":
            raise OSError(MARK)
        if case == "stopped":
            raise Terminated(MARK)
        real.Watched.made.append(SimpleNamespace(
            sent=[*real.FREE, *(["session/prompt"] if case == "sent" else [])], folder=folder, table=then,
            kept=[] if case == "own session" else [SESSION]))
        if case == "own folder":
            folder.mkdir(parents=True)
        if case == "user's files":
            (users / "settings" / f"{MARK}.json").write_text(MARK)
        if case == "user's sessions":
            (users / "sessions" / SESSION).mkdir()
        return StartCheck({"problem": MARK, "not logged in": f"Not logged in {MARK}"}.get(case), SESSION, processes,
                          [MARK] if case == "models" else ["auto", MARK], MARK if case == "collection" else "disabled")

    monkeypatch.setattr(real, "USERS", users)
    monkeypatch.setattr(real, "process_table", lambda: table if case == "alive" else {})
    monkeypatch.setattr(real, "KiroCliRuntime", lambda **_: SimpleNamespace(
        start_session=lambda spec: SimpleNamespace(check_start=check_start)))
    real.test_req295_the_real_engine_starts_as_expected_and_leaves_nothing(
        lambda: SimpleNamespace(workdir=MARK), monkeypatch)
