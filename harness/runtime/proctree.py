"""Follows a process's descendants by their parent links and groups and ends them all, whatever group they are in.

For a runtime whose engine and tool servers start process groups of their own, so that
procgroup.end_group misses them. A parent link is lost when the parent dies, so the descendants are
collected while they run. What was born and orphaned between two looks is still found when it is in a
group that a listed process leads, or led at a look not long ago; in a group of its own it is not. Each is
known by its PID and start time: a PID whose start time has changed belongs to another process, which is
neither signalled nor followed. A group has no start time: one that emptied, and whose number went to
another group whose leader ended too, all between two looks at most GROUP_KEPT_S apart, is taken for ours.
"""
from __future__ import annotations

import math
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from evaluator.procgroup import GRACE_S, MAX_COMMAND_CHARS, POLL_S, PS_TIMEOUT_S, Terminated

KILL_WAIT_S = 5.0
"""Seconds to wait after SIGKILL before what is left is given up."""
GROUP_KEPT_S = 10.0
"""Seconds without a look at the process table after which a group is followed only when its listed leader is there."""
SURVIVORS_FILE = "survivors.txt"
HELD = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

Row = tuple[int, str, str, str, int]
Table = Callable[[], dict[int, Row]]


@dataclass(frozen=True)
class Process:
    pid: int
    started: str
    command: str = field(repr=False)   # its arguments may hold what should not be read


UNREADABLE = Process(0, "", "(process table unreadable)")
"""In what `end` returns when the table could not be read at its last look: what is left is not known."""


def process_table() -> dict[int, Row]:
    """PID -> (parent PID, start time, state, command, process group) of every process.

    Raises OSError or subprocess.SubprocessError when `ps` cannot tell.
    """
    output = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,lstart=,state=,command="], capture_output=True, text=True,
                            errors="replace", stdin=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"},
                            timeout=PS_TIMEOUT_S, check=True).stdout
    table = {}
    for line in output.splitlines():
        # lstart is five words ("Thu Dec  3 03:30:47 2026")
        fields = line.split(None, 9)
        if len(fields) >= 9 and all(field.isdigit() for field in fields[:3]):
            command = fields[9] if len(fields) == 10 else ""
            table[int(fields[0])] = (int(fields[1]), " ".join(fields[3:8]), fields[8], command, int(fields[2]))
    return table


class Descendants:
    """A process and everything found below it so far. The calling process is never listed."""

    def __init__(self, root_pid: int, table: Table = process_table,
                 clock: Callable[[], float] = time.monotonic):
        """Made right after the root was started, so that its PID is still its own."""
        self.root_pid = root_pid
        self.table = table
        self.clock = clock
        self._looked = -math.inf   # when the table was last read
        self._known: dict[tuple[int, str], Process] = {}
        self._groups: set[int] = set()   # led by a listed process, which may have ended since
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
        return self.others() if running is None else running

    def listed(self) -> list[Process]:
        """Everything found so far, whether it still runs or not."""
        return list(self._known.values())

    def others(self) -> list[Process]:
        """Everything found so far but the calling process. Does not look at the process table."""
        return [process for process in self._known.values() if process.pid != os.getpid()]

    def _running(self) -> list[Process] | None:
        """Like alive, but None when the process table cannot be read: then nothing may be signalled by PID."""
        began = self.clock()
        try:
            table = self.table()
        except (OSError, subprocess.SubprocessError):
            return None
        lately = self.clock() - self._looked <= GROUP_KEPT_S
        self._looked = began
        self._take_root(table)
        below: dict[int, list[int]] = {}
        members: dict[int, list[int]] = {}
        for pid, (parent, _, _, _, group) in table.items():
            below.setdefault(parent, []).append(pid)
            members.setdefault(group, []).append(pid)
        same = {pid for pid, started in self._known if pid in table and table[pid][1] == started}
        # The system gives no process the number of a group that still has members. So the group is another one only
        # when it was empty in between, or when its number is now the PID of a process that is not listed. What cannot
        # be seen is that all of this happened since the last look: it was emptied, its number was reused and the new
        # leader ended. That takes a while, so after a long time without a look only a listed leader proves it is ours.
        self._groups = {group for group in self._groups
                        if group in members and (group in same or (lately and group not in table))}
        pending = list(same)

        def take(pids: list[int]) -> None:
            for pid in pids:
                if pid != os.getpid() and pid not in same:
                    self._add(pid, table[pid])
                    same.add(pid)
                    pending.append(pid)

        for group in self._groups:
            take(members[group])
        while pending:
            pid = pending.pop()
            take(below.get(pid, []))
            if table[pid][4] == pid:
                self._groups.add(pid)
                take(members[pid])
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

    def _add(self, pid: int, entry: Row) -> None:
        _, started, _, command, _ = entry
        self._known[(pid, started)] = Process(pid, started, command)


def end(process: subprocess.Popen, found: Descendants, *, close_input: Callable[[], None], interrupted: bool,
        wait_s: float = 5.0, grace_s: float = GRACE_S) -> tuple[list[Process], BaseException | None]:
    """Ends `process` and its descendants and reaps it; returns what could not be ended and the first interruption.

    The input is closed and, unless the caller is `interrupted`, they get `wait_s` to end by themselves. Then
    SIGTERM, and after `grace_s` SIGKILL. A signal arriving meanwhile goes straight to SIGKILL. The
    interruption is returned, not raised: the caller raises it once it has cleaned up and recorded. What is
    returned as left always holds `process` when it could not be reaped, and UNREADABLE when the process
    table could not be read at the last look.

    `close_input` must not block: nothing cuts it short, a signal is only noted meanwhile.

    On the main thread SIGINT, SIGTERM and SIGHUP are only noted while this runs (an ignored one stays
    ignored), and are not sent again. One window remains: two of them arriving within a few instructions of
    each other before the noting handlers are in place (or while they are being put back) can still be
    raised out of here, because Python cannot hold back a handler that is already pending.
    """
    noted = signals_noted()
    try:
        noted.install()
        gently = True
        while True:
            try:
                if gently:
                    found.update()
                    try:
                        close_input()
                    except Exception:   # the callback must not be able to cancel the cleanup
                        pass
                    if not interrupted:
                        _wait(process, found, wait_s, cut=noted)
                    _wait(process, found, grace_s, signal.SIGTERM, cut=noted)
                left = _wait(process, found, KILL_WAIT_S, signal.SIGKILL)
                break
            except (KeyboardInterrupt, Terminated) as error:   # raised by close_input, the table or another handler
                noted.record(error)
                gently = False
    finally:
        noted.restore()
    return left, noted.first


class signals_noted:
    """Between install() and restore(), notes SIGINT, SIGTERM and SIGHUP instead of letting them raise.

    `first` is what the first of them would have raised; the caller raises it once it is done. An ignored signal
    stays ignored, and outside the main thread nothing is installed. It may be used inside another one, whose
    handlers it puts back: what the inner one noted is then not in the outer one unless it is recorded there.
    restore() belongs in a finally around install() too, which can be cut short (see `end`).
    """

    def __init__(self):
        self.first: BaseException | None = None
        self.previous = {}

    def record(self, error: BaseException) -> None:
        self.first = self.first or error

    def install(self) -> None:
        if threading.current_thread() is threading.main_thread():
            self._uncut(self._install)

    def restore(self) -> None:
        if self.previous:
            self._uncut(self._restore)

    def _install(self) -> None:
        for number in HELD:
            handler = signal.getsignal(number)
            if handler is signal.SIG_IGN:   # ignored stays ignored (nohup), and unnoted
                continue
            self.previous.setdefault(number, handler)   # kept first: a second try would read our own
            signal.signal(number, self._note)

    def _restore(self) -> None:
        for number, handler in self.previous.items():
            signal.signal(number, handler if handler is not None else signal.SIG_DFL)

    def _note(self, number: int, _frame) -> None:
        self.record(KeyboardInterrupt() if number == signal.SIGINT else Terminated(signal.Signals(number).name))

    def _uncut(self, step: Callable[[], None]) -> None:
        """Runs `step`, which may be run again, with the signals blocked; what is raised meanwhile is noted."""
        mask = None
        while True:
            try:
                if mask is None:
                    mask = signal.pthread_sigmask(signal.SIG_BLOCK, ())
                try:
                    signal.pthread_sigmask(signal.SIG_BLOCK, HELD)
                    step()
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                return
            except (KeyboardInterrupt, Terminated) as error:
                self.record(error)


def _wait(process: subprocess.Popen, found: Descendants, seconds: float, signal_number: int | None = None,
          cut: signals_noted | None = None) -> list[Process]:
    """Waits until all have ended, at most `seconds`; returns what is left, as `end` does.

    With a signal, each one gets it once, those born during the wait included. With `cut`, returns without
    doing anything more once something was noted.
    """
    deadline = time.monotonic() + seconds
    signalled: set[Process] = set()
    direct = False
    while True:
        if cut is not None and cut.first is not None:
            return []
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
        reaped = process.returncode is not None
        left = found.others() if running is None else running   # not read again: a `ps` that hangs takes long
        ended = running is not None and not left and reaped
        if ended or time.monotonic() >= deadline:
            break
        time.sleep(POLL_S)
    if process.poll() is not None:   # asked once more: it may have ended since
        left = [one for one in left if one.pid != process.pid]
    elif all(one.pid != process.pid for one in left):
        left = [*left, Process(process.pid, "", "(not reaped)")]
    return left if running is not None else [*left, UNREADABLE]


def _send(pid: int, signal_number: int) -> None:
    """A process that is gone needs nothing; one that may not be signalled stays listed as running."""
    try:
        os.kill(pid, signal_number)
    except (ProcessLookupError, PermissionError):
        pass


def note_survivors(state_dir: Path, left: list[Process]) -> None:
    """Appends `<pid> <program>` of what could not be ended to the run's list. Never the arguments: `ps` writes some
    characters in another way, so that a secret among them would not be found and masked."""
    _note_left(state_dir, [f"{one.pid or '?'} {_program(one)[:MAX_COMMAND_CHARS]}".rstrip() for one in left])


def _program(process: Process) -> str:
    """Its name without the folder: the first word of its command line, so of a path with a space only a part. What
    has no start time is not from the process table but one of the remarks made here."""
    if not process.started:
        return process.command
    return Path((process.command.split() or [""])[0]).name


def note_folder(state_dir: Path, folder: Path) -> None:
    """Appends a folder that could not be removed to the same list."""
    _note_left(state_dir, [f"folder left behind: {folder}"])


def _note_left(state_dir: Path, lines: list[str]) -> None:
    if not lines:
        return
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / SURVIVORS_FILE, "a", encoding="utf-8", errors="replace") as out:
        out.write("".join(f"{line}\n" for line in lines))


def read_survivors(state_dir: Path) -> list[str]:
    try:
        return (state_dir / SURVIVORS_FILE).read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
