"""One lock per store, shared by every process of a run (a session's tool server is a process of its own)."""
from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path

_RETRY_S = 0.1


class LockBusy(Exception):
    """Another process held the lock for the whole wait."""


@contextmanager
def store_lock(state_dir: Path, store: str, wait_s: float = 30.0):
    if not store or "/" in store or "\\" in store or store.startswith("."):
        raise ValueError(f"not usable as a lock name: {store!r}")
    folder = Path(state_dir) / "context" / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    # Not re-entrant: a second store_lock on the same store in one process waits for the first (and times out).
    fd = os.open(folder / f"{store}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockBusy(f"the store {store!r} is being written by another session") from None
                time.sleep(_RETRY_S)
        yield
    finally:
        os.close(fd)   # closing the descriptor drops the flock
