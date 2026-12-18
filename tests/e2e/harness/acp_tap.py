"""ACP tap: a transparent stdio proxy that logs every JSON-RPC line.

Used only to *record* a live kiro run for a cassette (with the owner's approval, it
spends credits). The org policy for the recording run sets::

    runtime:
      runners:
        kiro:
          command: [python, -I, <path>/acp_tap.py, --log, <file>, --, kiro-cli, acp]

The orchestrator still talks to the real ``kiro-cli acp`` and still applies its
permission policy; the tap only copies lines. Signals and exit codes pass through
because the child shares the tap's process group (the adapter kills the group).
Logs contain prompts: keep them out of the repository (``*.taplog`` is git-ignored
in tests/e2e/.gitignore).
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time


def _pump(src, dst, log, direction: str, lock: threading.Lock) -> None:
    for line in iter(src.readline, b""):
        dst.write(line)
        dst.flush()
        try:
            msg = json.loads(line)
        except ValueError:
            msg = {"unparsed": line.decode("utf-8", "replace")}
        with lock:
            log.write(json.dumps({"t": time.time(), "dir": direction, "msg": msg},
                                 ensure_ascii=False) + "\n")
            log.flush()
    try:
        dst.close()
    except OSError:
        pass


def main(argv: list[str]) -> int:
    if "--log" not in argv or "--" not in argv:
        print("usage: acp_tap.py --log FILE -- COMMAND...", file=sys.stderr)
        return 2
    log_path = argv[argv.index("--log") + 1]
    command = argv[argv.index("--") + 1:]
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    lock = threading.Lock()
    with open(log_path, "a", encoding="utf-8") as log:
        t1 = threading.Thread(target=_pump, args=(sys.stdin.buffer, child.stdin, log, "c2a", lock),
                              daemon=True)
        t2 = threading.Thread(target=_pump, args=(child.stdout, sys.stdout.buffer, log, "a2c", lock),
                              daemon=True)
        t1.start()
        t2.start()
        code = child.wait()
        t2.join(timeout=5)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
