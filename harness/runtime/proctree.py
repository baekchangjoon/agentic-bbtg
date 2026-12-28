"""Follows a process's descendants by their parent links and ends them all, whatever group they are in.

For a runtime whose engine and tool servers start process groups of their own, so that
procgroup.end_group misses them. A parent link is lost when the parent dies, so the descendants are
collected while they run. Each is known by its PID and start time: a PID whose start time has changed
belongs to another process, which is neither signalled nor followed.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from evaluator.procgroup import GRACE_S, MAX_COMMAND_CHARS, POLL_S, PS_TIMEOUT_S, Terminated

KILL_WAIT_S = 5.0
"""Seconds to wait after SIGKILL before what is left is given up."""
SURVIVORS_FILE = "survivors.txt"

Table = Callable[[], dict[int, tuple[int, str, str, str]]]


@dataclass(frozen=True)
class Process:
    pid: int
    started: str
    command: str


def process_table() -> dict[int, tuple[int, str, str, str]]:
    """PID -> (parent PID, start time, state, command) of every process.

    Raises OSError or subprocess.SubprocessError when `ps` cannot tell.
    """
    output = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart=,state=,command="], capture_output=True, text=True,
                            errors="replace", stdin=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"},
                            timeout=PS_TIMEOUT_S, check=True).stdout
    table = {}
    for line in output.splitlines():
        # lstart is five words ("Thu Dec  3 03:30:47 2026")
        fields = line.split(None, 8)
        if len(fields) >= 8 and fields[0].isdigit() and fields[1].isdigit():
            command = fields[8] if len(fields) == 9 else ""
            table[int(fields[0])] = (int(fields[1]), " ".join(fields[2:7]), fields[7], command)
    return table


class Descendants:
    """A process and everything found below it so far. The calling process is never listed."""

    def __init__(self, root_pid: int, table: Table = process_table):
        """Made right after the root was started, so that its PID is still its own."""
        self.root_pid = root_pid
        self.table = table
        self._known: dict[tuple[int, str], Process] = {}
        self._root_seen = False
        self._late = False
        self.update()
        self._late = True

    def update(self) -> None:
        """Adds the descendants the process table shows now; keeps the list when it cannot be read."""
        self._running()

    def alive(self) -> list[Process]:
        """The listed processes still running; all of them when the process table cannot be read."""
        running = self._running()
        if running is None:
            return [process for process in self._known.values() if process.pid != os.getpid()]
        return running

    def _running(self) -> list[Process] | None:
        """Like alive, but None when the process table cannot be read: then nothing may be signalled by PID."""
        try:
            table = self.table()
        except (OSError, subprocess.SubprocessError):
            return None
        self._take_root(table)
        below: dict[int, list[int]] = {}
        for pid, (parent, *_) in table.items():
            below.setdefault(parent, []).append(pid)
        same = {pid for pid, started in self._known if pid in table and table[pid][1] == started}
        pending = list(same)
        while pending:
            for pid in below.get(pending.pop(), []):
                if pid != os.getpid() and pid not in same:
                    self._add(pid, table[pid])
                    same.add(pid)
                    pending.append(pid)
        return [process for (pid, started), process in self._known.items()
                if pid != os.getpid() and pid in table and table[pid][1] == started
                and not table[pid][2].startswith("Z")]

    def _take_root(self, table: dict) -> None:
        """The root is taken from the first table that could be read. When that is not the one read at
        construction, the PID may have been reused meanwhile: it is taken only if it is our own child.
        """
        if self._root_seen:
            return
        if self.root_pid in table and (not self._late or table[self.root_pid][0] == os.getpid()):
            self._add(self.root_pid, table[self.root_pid])
        self._root_seen = True

    def _add(self, pid: int, entry: tuple[int, str, str, str]) -> None:
        _, started, _, command = entry
        self._known[(pid, started)] = Process(pid, started, command)


def end(process: subprocess.Popen, found: Descendants, *, close_input: Callable[[], None], interrupted: bool,
        wait_s: float = 5.0, grace_s: float = GRACE_S) -> tuple[list[Process], BaseException | None]:
    """Ends `process` and its descendants and reaps it; returns what could not be ended and the first interruption.

    The input is closed and, unless the caller is `interrupted`, they get `wait_s` to end by themselves. Then
    SIGTERM, and after `grace_s` SIGKILL. A KeyboardInterrupt or Terminated arriving meanwhile goes straight
    to SIGKILL. It is returned, not raised: the caller raises it once it has cleaned up and recorded.
    """
    interruption: BaseException | None = None
    gently = True
    while True:
        try:
            if gently:
                found.update()
                try:
                    close_input()
                except OSError:
                    pass
                if not interrupted:
                    _wait(process, found, wait_s)
                _wait(process, found, grace_s, signal.SIGTERM)
            return _wait(process, found, KILL_WAIT_S, signal.SIGKILL), interruption
        except (KeyboardInterrupt, Terminated) as error:
            interruption = interruption or error
            gently = False


def _wait(process: subprocess.Popen, found: Descendants, seconds: float,
          signal_number: int | None = None) -> list[Process]:
    """Waits until all have ended, at most `seconds`; returns those still running.

    With a signal, each one gets it once, those born during the wait included.
    """
    deadline = time.monotonic() + seconds
    signalled: set[Process] = set()
    direct = False
    while True:
        process.poll()
        running = found._running()   # read right before signalling: only unchanged start times are listed
        if signal_number is not None:
            for one in running or []:
                if one not in signalled:
                    _send(one.pid, signal_number)
                    signalled.add(one)
            if running is None and not direct and all(one.pid != process.pid for one in signalled):
                process.send_signal(signal_number)   # safe without the table: our own unreaped child
                direct = True
        left = found.alive() if running is None else running
        if running is None and process.returncode is not None:
            left = [one for one in left if one.pid != process.pid]
        if (not left and process.returncode is not None) or time.monotonic() >= deadline:
            return left
        time.sleep(POLL_S)


def _send(pid: int, signal_number: int) -> None:
    """A process that is gone needs nothing; one that may not be signalled stays listed as running."""
    try:
        os.kill(pid, signal_number)
    except (ProcessLookupError, PermissionError):
        pass


def note_survivors(state_dir: Path, left: list[Process]) -> None:
    """Appends `<pid> <command>` of what could not be ended to the run's list."""
    if not left:
        return
    state_dir.mkdir(parents=True, exist_ok=True)
    lines = "".join(f"{one.pid} {' '.join(one.command.split())[:MAX_COMMAND_CHARS]}\n" for one in left)
    with open(state_dir / SURVIVORS_FILE, "a", encoding="utf-8", errors="replace") as out:
        out.write(lines)


def read_survivors(state_dir: Path) -> list[str]:
    try:
        return (state_dir / SURVIVORS_FILE).read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
