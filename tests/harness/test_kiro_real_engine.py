"""The start of a session against the installed, logged-in kiro-cli, as far as it goes without a request to a model.

It costs nothing: `session/prompt` is never sent. Run it after kiro-cli was updated. When it fails though the adapter is
right, the stand-in (kiro_standin.py) no longer answers as the real engine does.

    BBTG_KIRO_CLI=1 uv run pytest tests/harness/test_kiro_real_engine.py -q

What a failure prints must tell nothing of the user: command lines, messages of kiro-cli, file names and paths stay in
`look`, which returns fixed words, numbers and booleans.
"""
import hashlib
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from evaluator.procgroup import Terminated
from harness.runtime import acp
from harness.runtime.kiro_cli import RUN_FOLDER_ENV, KiroCliRuntime
from harness.runtime.proctree import Process, process_table
from tests.harness.conftest import REPO_ROOT
from tests.harness.test_kiro_adapter import make_spec

USERS = Path.home() / ".kiro"
FREE = ["initialize", "session/new"]   # what calls no model
PROBLEMS = {"was not found on PATH": "not installed", "Not logged in": "not logged in",
            "not as expected": "not as expected", "took longer than": "too slow"}


class Watched(acp.Connection):
    """Notes what is sent, and sends nothing that could cost something, whatever the adapter does."""
    made: list["Watched"] = []

    def __init__(self, argv, env, cwd, **options):
        self.folder, self.sent, self.kept, self.table = cwd.parent, [], [], {}
        self.made.append(self)
        super().__init__(argv, env, cwd, **options)

    def _send(self, message):
        self.sent.append(message.get("method"))
        if message.get("method") not in FREE:
            raise acp.Closed   # which ends the session; any other error would show the adapter's variables
        super()._send(message)

    def close_input(self):
        """The first thing of the cleanup: the processes run, and what the engine has kept of the session is there."""
        try:
            self.table = process_table()
            self.kept = [path.name for path in self.folder.glob("home/sessions/*/*")]
        finally:
            super().close_input()


@dataclass(frozen=True)
class Seen:
    """What came of the start, in values that may be printed."""
    problem: str | None
    sent: list[str | None]
    auto_is_offered: bool
    collection_is_disabled: bool
    layers: set[str]   # that ran when the input was closed
    still_running: int
    own_folder_is_gone: bool
    users_files_are_unchanged: bool
    kept_under_its_id: bool          # in the session's own home, so this is what to look for in the user's
    in_the_users_sessions: bool


def look(make_ctx, monkeypatch) -> Seen | str:
    """The name of the error when one was raised: its text and its traceback would show too much."""
    try:
        return _look(make_ctx, monkeypatch)
    except (Exception, Terminated) as error:   # Terminated is no Exception
        return type(error).__name__


def _look(make_ctx, monkeypatch) -> Seen:
    for name in ("KIRO_HOME", RUN_FOLDER_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Watched, "made", [])
    monkeypatch.setattr(acp, "Connection", Watched)
    before = hashes()
    check = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).check_start()
    problem = None if check.problem is None else \
        next((kind for text, kind in PROBLEMS.items() if text in check.problem), "other")
    connection = Watched.made[0] if Watched.made else None   # None: not installed
    return Seen(problem=problem,
                sent=connection.sent if connection else [],
                auto_is_offered="auto" in check.models,
                collection_is_disabled=check.content_collection == "disabled",
                layers={layer(one.command) for one in running(check.processes, connection.table)} - {None}
                if connection else set(),
                still_running=len(running(check.processes, process_table())),
                own_folder_is_gone=connection is None or not connection.folder.parent.exists(),
                users_files_are_unchanged=hashes() == before,
                kept_under_its_id=connection is not None and check.session_id in connection.kept,
                in_the_users_sessions=bool(check.session_id) and any(
                    check.session_id.removeprefix("sess_") in path.name for path in (USERS / "sessions").rglob("*")))


def hashes() -> dict[Path, str]:
    """Of the user's settings and agents. Other folders change while the user's own kiro runs."""
    return {path: hashlib.sha256(path.read_bytes()).hexdigest()
            for name in ("settings", "agents") for path in (USERS / name).rglob("*") if path.is_file()}


def running(processes: list[Process], table: dict) -> list[Process]:
    return [one for one in processes if one.pid in table and table[one.pid][1] == one.started]


def layer(command: str) -> str | None:
    if command.endswith("-m harness.runtime.mcp_server"):
        return "tool server"
    if "/node " in command:
        return "engine"
    return "kiro-cli" if command and Path(command.split()[0]).name == "kiro-cli" else None


@pytest.mark.kiro_cli
@pytest.mark.skipif(os.environ.get("BBTG_KIRO_CLI") != "1",
                    reason="needs an installed, logged-in kiro-cli; set BBTG_KIRO_CLI=1")
def test_req295_the_real_engine_starts_as_expected_and_leaves_nothing(make_ctx, monkeypatch):
    seen = look(make_ctx, monkeypatch)
    assert isinstance(seen, Seen)
    assert seen.problem is None
    assert seen.sent == FREE
    assert seen.auto_is_offered
    assert seen.collection_is_disabled
    assert seen.layers == {"kiro-cli", "engine", "tool server"}
    assert seen.still_running == 0
    assert seen.own_folder_is_gone
    assert seen.users_files_are_unchanged
    assert seen.kept_under_its_id
    assert not seen.in_the_users_sessions


def test_a_failure_of_the_real_check_tells_nothing_of_the_user():
    """Nothing real is started: all it sees is made up."""
    from tests.harness import kiro_real_engine_failures as failures   # not at the top: it imports this module

    done = subprocess.run([sys.executable, "-m", "pytest", failures.__file__, "-l", "-vv", "-p", "no:cacheprovider"],
                          cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
    assert f"{len(failures.CASES)} failed in" in done.stdout
    told = {line.split("assert ", 1)[1] for line in done.stdout.splitlines() if line.startswith(">")}
    assert len(told) == 11   # each of the assertions
    assert failures.MARK not in done.stdout + done.stderr
