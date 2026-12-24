"""Holds the stop signals back while the harness does what must not be cut short."""
from __future__ import annotations

import signal
import threading

HELD = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class signals_held_back:
    """While active, SIGTERM, SIGINT and SIGHUP are noted, not acted on.

    When it ends, the handlers that were there before are back and the signals noted are sent to this process again,
    in order, so that it gets what it would have got without the holding back, only later: an enclosing
    signals_held_back notes it, procgroup.sigterm_raises (or harness.cli.stop_signals_raise) raises Terminated,
    Python's own SIGINT handler raises KeyboardInterrupt, the default action ends the process. A handler that raises
    ends the sending there: the caller gets the first such signal. `arrived` lists every signal noted, in order, by
    name.

    A signal that is ignored when it starts is not hooked: it stays ignored and is not noted.

    Only on the main thread: signal handlers can be set nowhere else, so on a worker thread (where a tool server runs
    its tools) it holds nothing back and a signal keeps its usual action.
    """

    def __enter__(self):
        self.arrived: list[str] = []
        self.previous = {}
        if threading.current_thread() is threading.main_thread():
            for number in HELD:
                if signal.getsignal(number) is not signal.SIG_IGN:   # ignored stays ignored (nohup), and unnoted
                    self.previous[number] = signal.signal(number, self._note)
        return self

    def _note(self, number, _frame) -> None:
        self.arrived.append(signal.Signals(number).name)

    def __exit__(self, *_details) -> None:
        for number, handler in self.previous.items():
            signal.signal(number, handler if handler is not None else signal.SIG_DFL)
        for name in self.arrived:
            signal.raise_signal(getattr(signal, name))
