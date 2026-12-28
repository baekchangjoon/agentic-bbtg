"""The start of a session against the installed, logged-in kiro-cli, as far as it goes without a request to a model.

It costs nothing: `session/prompt` is never sent. Run it after kiro-cli was updated. When it fails though the adapter is
right, the stand-in (kiro_standin.py) no longer answers as the real engine does.

    BBTG_KIRO_CLI=1 uv run pytest tests/harness/test_kiro_real_engine.py -q
"""
import hashlib
import os
from pathlib import Path

import pytest

from harness.runtime import acp
from harness.runtime.kiro_cli import RUN_FOLDER_ENV, KiroCliRuntime
from harness.runtime.proctree import process_table
from tests.harness.test_kiro_adapter import make_spec

pytestmark = [pytest.mark.kiro_cli, pytest.mark.skipif(
    os.environ.get("BBTG_KIRO_CLI") != "1", reason="needs an installed, logged-in kiro-cli; set BBTG_KIRO_CLI=1")]
USERS = Path.home() / ".kiro"
FREE = ["initialize", "session/new"]   # what calls no model


class Watched(acp.Connection):
    """Notes what is sent, and sends nothing that could cost something, whatever the adapter does."""
    made: list["Watched"] = []

    def __init__(self, argv, env, cwd, **options):
        self.folder, self.sent, self.kept = cwd.parent, [], []
        self.made.append(self)
        super().__init__(argv, env, cwd, **options)

    def _send(self, message):
        self.sent.append(message.get("method"))
        assert message.get("method") in FREE, message.get("method")
        super()._send(message)

    def close_input(self):
        """The first thing of the cleanup: what the engine has kept of the session is still there."""
        self.kept = [path.name for path in self.folder.glob("home/sessions/*/*")]
        super().close_input()


def hashes() -> dict[str, str]:
    """Of the user's settings and agents. Other folders change while the user's own kiro runs."""
    return {str(path.relative_to(USERS)): hashlib.sha256(path.read_bytes()).hexdigest()
            for name in ("settings", "agents") for path in (USERS / name).rglob("*") if path.is_file()}


def named_after(session_id: str, folder: Path) -> list[Path]:
    return [path for path in folder.rglob("*") if session_id.removeprefix("sess_") in path.name]


def test_req295_the_real_engine_starts_as_expected_and_leaves_nothing(make_ctx, monkeypatch):
    for name in ("KIRO_HOME", RUN_FOLDER_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Watched, "made", [])
    monkeypatch.setattr(acp, "Connection", Watched)
    before = hashes()

    check = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).check_start()

    (connection,) = Watched.made
    assert connection.sent == FREE
    assert check.problem is None
    assert "auto" in check.models and check.content_collection == "disabled"
    commands = [one.command for one in check.processes]
    assert any(command.split()[0].endswith("kiro-cli") for command in commands), commands
    assert any("/node " in command for command in commands), commands   # the engine
    assert any(command.endswith("-m harness.runtime.mcp_server") for command in commands), commands
    table = process_table()
    assert [one for one in check.processes if one.pid in table and table[one.pid][1] == one.started] == []
    assert not connection.folder.parent.exists()
    assert hashes() == before
    assert check.session_id in connection.kept   # so this is what it would be called in the user's folder
    assert named_after(check.session_id, USERS / "sessions") == []
