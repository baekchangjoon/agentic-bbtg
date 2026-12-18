"""A runner that returns scripted answers, for offline tests.

Each prompt takes the next entry of ``script``:

* a string becomes the turn's text, with the runner's ``usage``;
* a callable gets the request and returns a string or a :class:`RunnerTurn`
  (or raises, e.g. :class:`RunnerError`);
* :data:`FakeRunner.wait_for_cancel` blocks until :meth:`cancel` is called and
  then returns a cancelled turn of unknown cost (a slow model stopped at a cap).

Cancel is sticky, as the runner contract says: after :meth:`cancel` a prompt
returns a cancelled turn at once (zero usage, nothing recorded in ``requests``)
until :meth:`reset_cancel` or :meth:`start`.

Every request sent is kept in ``requests``. A prompt past the end of the script,
or after :meth:`close`, raises :class:`RunnerError`. ``progress`` events, if
given, are passed to ``on_progress`` at the start of every prompt; a
:class:`Usage` entry is sent as a running-usage event (:func:`usage_event`).
``metered_units`` is what the fake declares it meters (none by default).
"""

from __future__ import annotations

import threading
from typing import Callable

from agentic_bbtg.runners.base import (ProgressCallback, RunnerError,
                                       RunnerRequest, RunnerTurn, Usage, usage_event)

_WAIT_LIMIT_SEC = 30  # a wait_for_cancel entry nobody cancels fails the test


class _WaitForCancel:
    def __repr__(self) -> str:
        return "FakeRunner.wait_for_cancel"


ScriptEntry = str | Callable[[RunnerRequest], "str | RunnerTurn"] | _WaitForCancel


class FakeRunner:
    wait_for_cancel = _WaitForCancel()

    def __init__(self, script: list[ScriptEntry],
                 usage: Usage = Usage(credits=0.0, input_tokens=0, output_tokens=0,
                                      seconds=0.0),
                 progress: list[dict | Usage] | None = None,
                 metered_units: tuple[str, ...] = ()) -> None:
        self.metered_units = tuple(metered_units)
        self._script = list(script)
        self._usage = usage
        self._progress = list(progress or [])
        self._cancel = threading.Event()
        self.requests: list[RunnerRequest] = []
        self.prompting = threading.Event()  # set while a prompt is in flight
        self.started = False
        self.closed = False
        self.cancel_calls = 0

    def start(self) -> None:
        self.started = True
        self._cancel.clear()

    @property
    def cancel_requested(self) -> bool:
        return self._cancel.is_set()

    def reset_cancel(self) -> None:
        self._cancel.clear()

    def prompt(self, req: RunnerRequest,
               on_progress: ProgressCallback | None = None) -> RunnerTurn:
        if self.closed:
            raise RunnerError("fake runner is closed", usage=Usage(0.0, 0, 0, 0.0))
        if self._cancel.is_set():  # sticky cancel: nothing is sent
            return RunnerTurn(text="", usage=Usage(0.0, 0, 0, 0.0), cancelled=True)
        if len(self.requests) >= len(self._script):
            raise RunnerError("fake runner script exhausted", usage=Usage(0.0, 0, 0, 0.0))
        entry = self._script[len(self.requests)]
        self.requests.append(req)
        self.prompting.set()
        try:
            if on_progress is not None:
                for event in self._progress:
                    on_progress(usage_event(event) if isinstance(event, Usage)
                                else dict(event))
            if entry is FakeRunner.wait_for_cancel:
                if not self._cancel.wait(_WAIT_LIMIT_SEC):
                    raise RunnerError("fake runner waited for a cancel that never came")
                return RunnerTurn(text="", usage=Usage.unknown(), cancelled=True)
            answer = entry(req) if callable(entry) else entry
        finally:
            self.prompting.clear()
        if isinstance(answer, RunnerTurn):
            return answer
        return RunnerTurn(text=answer, usage=self._usage)

    def cancel(self) -> None:
        self.cancel_calls += 1
        self._cancel.set()

    def close(self) -> None:
        self.closed = True
        self._cancel.set()
