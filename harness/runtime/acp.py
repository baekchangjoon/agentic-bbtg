"""A connection to an agent CLI that speaks JSON-RPC over its standard input and output, one message per line (ACP).

It carries messages and knows nothing of what they mean. Three threads do the reading and writing, so that a peer that
does not read, or fills its standard error, never blocks the caller.
"""
from __future__ import annotations

import itertools
import json
import queue
import subprocess
import threading
import time
from pathlib import Path

ENDED_WAIT_S = 0.5
"""Seconds the output is still read once the process has ended (a child that inherited it may keep it open) or can no
longer be written to."""
POLL_S = 0.1
TAIL_BYTES = 64 * 1024
TAIL_WAIT_S = 1.0

_END = object()


class Closed(Exception):
    """Nothing more will come from the peer, or it can no longer be written to."""


class Connection:
    def __init__(self, argv: list[str], env: dict[str, str], cwd: Path, *, new_session: bool):
        """new_session: the process leads a session, and so a process group, of its own."""
        self.process = subprocess.Popen(argv, env=env, cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, start_new_session=new_session)
        # Not a SimpleQueue: a get with a timeout can wait for ever there when a signal arrives right at the deadline
        self._incoming: queue.Queue = queue.Queue()
        # A SimpleQueue: a put never blocks, also when a signal handler raised out of an earlier one
        self._outgoing: queue.SimpleQueue = queue.SimpleQueue()
        self._numbers = itertools.count(1)
        self._closed = False
        self._ended_at: float | None = None
        self._errors = b""
        self.stderr_cut = False   # stderr_tail is not all there was
        self._error_reader = threading.Thread(target=self._read_errors, daemon=True)
        for thread in (threading.Thread(target=self._read, daemon=True),
                       threading.Thread(target=self._write, daemon=True), self._error_reader):
            thread.start()

    # --- sending: each only puts the message into the queue ----------------------------------------------------------

    def request(self, method: str, params: dict) -> int:
        """Returns the number the answer will carry as its id."""
        number = next(self._numbers)
        self._send({"id": number, "method": method, "params": params})
        return number

    def notify(self, method: str, params: dict) -> None:
        self._send({"method": method, "params": params})

    def reply(self, number, result) -> None:
        self._send({"id": number, "result": result})

    def reply_error(self, number, code: int, message: str) -> None:
        self._send({"id": number, "error": {"code": code, "message": message}})

    def close_input(self) -> None:
        """Closes the peer's input once what was sent has been written. Never blocks and never raises; a peer that
        does not read its input does not get to see the end of it."""
        self._outgoing.put(_END)

    def _send(self, message: dict) -> None:
        self._outgoing.put(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8") + b"\n")

    # --- receiving ---------------------------------------------------------------------------------------------------

    def next(self, timeout_s: float) -> dict | None:
        """The next message, or None when none came in time. Raises Closed once there is nothing left to come:
        what had arrived before is returned first."""
        deadline = time.monotonic() + timeout_s
        while not self._closed:
            left = deadline - time.monotonic()
            try:
                message = self._incoming.get(timeout=max(0.0, min(left, POLL_S)))
            except queue.Empty:
                if self._ended():
                    self._closed = True
                elif left <= 0:
                    return None
                continue
            if message is not _END:
                return message
            self._closed = True
        raise Closed

    def _ended(self) -> bool:
        if self._ended_at is None and self.process.poll() is not None:
            self._ended_at = time.monotonic()
        return self._ended_at is not None and time.monotonic() - self._ended_at >= ENDED_WAIT_S

    def stderr_tail(self) -> str:
        """The end of what the process wrote to its standard error. Asked for after the process and its children have
        ended, it is complete; otherwise it is what has come within a second."""
        self._error_reader.join(TAIL_WAIT_S)
        return self._errors.decode("utf-8", errors="replace")

    # --- the threads -------------------------------------------------------------------------------------------------

    def _read(self) -> None:
        with self.process.stdout as output:
            for line in output:
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(message, dict):
                    self._incoming.put(message)
        self._incoming.put(_END)

    def _read_errors(self) -> None:
        with self.process.stderr as errors:
            while chunk := errors.read1(TAIL_BYTES):
                errors_so_far = self._errors + chunk
                self.stderr_cut = self.stderr_cut or len(errors_so_far) > TAIL_BYTES
                self._errors = errors_so_far[-TAIL_BYTES:]

    def _write(self) -> None:
        try:
            with self.process.stdin as given:
                while (line := self._outgoing.get()) is not _END:
                    given.write(line)
                    given.flush()
        except OSError:   # the peer has closed its input or is gone; what it still sends soon after is received
            time.sleep(ENDED_WAIT_S)
            self._incoming.put(_END)
