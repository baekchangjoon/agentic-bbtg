"""A runner that returns scripted answers, for offline tests.

Each prompt takes the next entry of ``script``: a string becomes the turn's
text (with ``usage``), a callable gets the request and returns a string or a
:class:`RunnerTurn` (or raises, e.g. :class:`RunnerError`). Every request sent
is kept in ``requests``. A prompt past the end of the script raises
:class:`RunnerError`.
"""

from __future__ import annotations

from typing import Callable

from agentic_bbtg.runners.base import (ProgressCallback, RunnerError,
                                       RunnerRequest, RunnerTurn, Usage)

ScriptEntry = str | Callable[[RunnerRequest], "str | RunnerTurn"]


class FakeRunner:
    def __init__(self, script: list[ScriptEntry],
                 usage: Usage = Usage(credits=0.0, input_tokens=0, output_tokens=0,
                                      seconds=0.0)) -> None:
        self._script = list(script)
        self._usage = usage
        self.requests: list[RunnerRequest] = []

    def start(self) -> None:
        pass

    def prompt(self, req: RunnerRequest,
               on_progress: ProgressCallback | None = None) -> RunnerTurn:
        if len(self.requests) >= len(self._script):
            raise RunnerError("fake runner script exhausted")
        entry = self._script[len(self.requests)]
        self.requests.append(req)
        answer = entry(req) if callable(entry) else entry
        if isinstance(answer, RunnerTurn):
            return answer
        return RunnerTurn(text=answer, usage=self._usage)

    def cancel(self) -> None:
        pass

    def close(self) -> None:
        pass
