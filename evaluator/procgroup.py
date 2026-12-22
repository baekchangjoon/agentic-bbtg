"""Runs a shell command in a process group of its own and ends the whole group when needed.

Imports nothing from the evaluator: the harness uses it too.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

GRACE_S = 10.0
"""Seconds between SIGTERM and SIGKILL to the group. A constant on purpose (no environment variable)."""
POLL_S = 0.1
MAX_SURVIVORS = 200
PS_TIMEOUT_S = 10
MAX_COMMAND_CHARS = 100


class Terminated(BaseException):
    """The tool itself received SIGTERM while a group was running; raised after the group was ended."""


@dataclass(frozen=True)
class GroupResult:
    exit_code: int | None
    """The shell's exit status; None when it had to be ended (time limit, output limit)."""
    timed_out: bool
    output_limit_hit: bool = False
    survivors: tuple[str, ...] = ()
    """`<pid> <command name>` of the group's members still running after the shell exited by itself; the
    group was ended (like on a time limit) before this was returned. At most MAX_SURVIVORS entries."""


def run_group(command: str, cwd: Path, env: dict[str, str], timeout_s: float, output_path: Path,
              login_shell: bool = False, max_output_bytes: int | None = None) -> GroupResult:
    """Runs `bash -c command` (or `bash -lc`) in a new session, stdout and stderr into `output_path`.

    The output goes straight to the file, so nothing is held in memory and returning never waits
    for children that keep the file open. `output_path` is created without following a link. Past
    `timeout_s`, or once the file grows beyond `max_output_bytes`, the group gets SIGTERM and,
    still alive after GRACE_S, SIGKILL. KeyboardInterrupt or SIGTERM to this process ends the group
    the same way and is raised again (SIGTERM as `Terminated`).
    """
    descriptor = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(descriptor, "wb") as output, _sigterm_raises():
        process = subprocess.Popen(["bash", "-lc" if login_shell else "-c", command], cwd=cwd, env=env,
                                   stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    exit_code = process.wait(timeout=POLL_S)
                except subprocess.TimeoutExpired:
                    pass
                else:
                    survivors = _survivors(process.pid)
                    if survivors:
                        end_group(process)
                    return GroupResult(exit_code, timed_out=False, survivors=survivors)
                if time.monotonic() >= deadline:
                    end_group(process)
                    return GroupResult(None, timed_out=True)
                # The size is judged only while the shell runs. Members of the group that outlive the
                # shell may go on writing to the file after this returns; they are not ended here (the
                # leftover check reports them), and the evaluator only ever reads the file's tail.
                if max_output_bytes is not None and os.fstat(output.fileno()).st_size > max_output_bytes:
                    end_group(process)
                    return GroupResult(None, timed_out=False, output_limit_hit=True)
        except BaseException:
            end_group(process)
            raise


def _survivors(group_id: int) -> tuple[str, ...]:
    """Members of the process group that are still running, not zombies waiting to be reaped.

    The group is the evaluator's own (a session of its own), so every member belongs to the command.
    When the process table cannot be read but the group still answers signals, one unreadable entry is
    returned: the members cannot be told from zombies, and the group is ended to be safe.
    """
    try:
        os.killpg(group_id, 0)
    except ProcessLookupError:
        return ()
    except PermissionError:
        pass
    try:
        table = subprocess.run(["ps", "-ax", "-o", "pid=,pgid=,state=,comm="], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=PS_TIMEOUT_S, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return ("? (process table unreadable)",)
    members = []
    for line in table.splitlines():
        fields = line.split(None, 3)
        if len(fields) == 4 and fields[1] == str(group_id) and not fields[2].startswith("Z"):
            members.append(f"{fields[0]} {fields[3][:MAX_COMMAND_CHARS]}")
    return tuple(members[:MAX_SURVIVORS])


def end_group(process: subprocess.Popen) -> None:
    """SIGTERM to the process group, SIGKILL after GRACE_S if any member is still alive; reaps the leader.

    A KeyboardInterrupt or Terminated arriving meanwhile does not cut this short: it sends SIGKILL at
    once, the group is still waited for, and the first such interruption is raised at the end.
    """
    interruption: BaseException | None = None
    if not _signal_group(process, signal.SIGTERM):
        _reap(process)
        return
    killed = False
    deadline = time.monotonic() + GRACE_S
    while True:
        try:
            if _group_gone_within(process, max(0.0, deadline - time.monotonic())) or killed:
                break
            _signal_group(process, signal.SIGKILL)
            killed = True
            deadline = time.monotonic() + GRACE_S
        except (KeyboardInterrupt, Terminated) as error:
            interruption = interruption or error
            if not killed:
                _signal_group(process, signal.SIGKILL)
                killed = True
                deadline = time.monotonic() + GRACE_S
    _reap(process)
    if interruption is not None:
        raise interruption


def _reap(process: subprocess.Popen) -> None:
    """Waits for the leader; an interruption during the wait is raised only once it is reaped."""
    interruption: BaseException | None = None
    while True:
        try:
            process.wait()
            break
        except (KeyboardInterrupt, Terminated) as error:
            interruption = interruption or error
    if interruption is not None:
        raise interruption


def _group_gone_within(process: subprocess.Popen, seconds: float) -> bool:
    """Waits until no member of the process group is left, reaping the leader on the way."""
    deadline = time.monotonic() + seconds
    while True:
        process.poll()
        if not _signal_group(process, 0):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_S)


def _signal_group(process: subprocess.Popen, signal_number: int) -> bool:
    """False when no process of the group is left.

    EPERM counts as "still present", except in the one case macOS answers EPERM instead of ESRCH: the
    only member left is the unreaped zombie leader. That case is recognised by reaping the leader and
    asking once more.
    """
    try:
        os.killpg(process.pid, signal_number)
    except ProcessLookupError:
        return False
    except PermissionError:
        if process.returncode is None and process.poll() is not None:
            return _signal_group(process, signal_number)
        return True
    return True


class _sigterm_raises:
    """While active (main thread only), SIGTERM raises Terminated instead of killing the process outright."""

    def __enter__(self):
        self.installed = threading.current_thread() is threading.main_thread()
        if self.installed:
            self.previous = signal.signal(signal.SIGTERM, self._raise)
        return self

    def __exit__(self, *_details) -> None:
        if self.installed:
            # None means a handler not set from Python; the default action is the closest restore.
            signal.signal(signal.SIGTERM, self.previous if self.previous is not None else signal.SIG_DFL)

    @staticmethod
    def _raise(_signal_number, _frame) -> None:
        raise Terminated("SIGTERM")
