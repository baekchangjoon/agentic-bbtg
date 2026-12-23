"""The isolated container an agent's commands run in. One container per run."""
from __future__ import annotations

import os
import shlex
import subprocess
import sysconfig
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from evaluator import procgroup

OUTPUT_LIMIT = 20000
LABEL = "bbtg-run"
HOST_OUTPUT_CAP_BYTES = 100_000_000
"""A host command that writes more than this is ended."""

# Runs the command with its output sent to a file, so that a process the command leaves
# running in the background cannot hold the exec open. Prints the tail of that file and a
# trailer with the exit code and the full output size.
_WRAPPER = (
    'timeout -k 5 "$1" bash -lc "$2" >"$3" 2>&1 </dev/null; code=$?; '
    'size=$(stat -c %s "$3" 2>/dev/null); tail -c "$4" "$3" 2>/dev/null; rm -f "$3"; '
    'printf "\\n__BBTG_TRAILER__ %s %s" "$code" "${size:-0}"'
)


@dataclass
class CommandResult:
    exit_code: int | None
    output: str
    timed_out: bool
    truncated: bool


def _docker(*args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout,
                          errors="replace")


class Sandbox:
    def __init__(self, run_id: str, workdir: Path, image: str, mounts=()):
        self.run_id = run_id
        self.workdir = Path(workdir).resolve()
        self.image = image
        self.mounts = list(mounts)   # policy.Mount: host folder, place in the container, read_only
        self.name = f"bbtg-{run_id}"

    def _running(self) -> bool:
        out = _docker("inspect", "-f", "{{.State.Running}}", self.name)
        return out.returncode == 0 and out.stdout.strip() == "true"

    def ensure(self) -> None:
        if self._running():
            return
        extra = []
        for mount in self.mounts:
            spec = f"type=bind,source={mount.host},target={mount.container}"
            extra += ["--mount", spec + (",readonly" if mount.read_only else "")]
        started = _docker(
            "run", "-d", "--name", self.name, "--label", f"{LABEL}={self.run_id}",
            "--cap-drop", "MKNOD", *extra,
            "-v", f"{self.workdir}:/work", "-w", "/work", self.image, "sleep", "infinity",
        )
        # Another session of the same run may have started it between the check and here.
        if started.returncode != 0 and not self._running():
            raise RuntimeError(f"could not start container: {started.stderr.strip()}")

    def exec(self, command: str, timeout_s: int = 600) -> CommandResult:
        self.ensure()
        # Not under /tmp: commands clean that up. If the file is removed anyway, the exit code
        # still comes back, with the output missing.
        out_file = f"/run/.bbtg-out-{uuid.uuid4().hex[:8]}"
        try:
            done = _docker(
                "exec", "-w", "/work", self.name, "bash", "-c", _WRAPPER, "_",
                str(timeout_s), command, out_file, str(OUTPUT_LIMIT),
                timeout=timeout_s + 30,
            )
        except subprocess.TimeoutExpired:
            return CommandResult(None, "", True, False)
        body, _, trailer = done.stdout.rpartition("\n__BBTG_TRAILER__ ")
        if not trailer.strip():
            return CommandResult(done.returncode, (done.stdout + done.stderr)[-OUTPUT_LIMIT:], False, False)
        fields = trailer.split()
        code = int(fields[0])
        size = int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else 0
        return CommandResult(code, body, code in (124, 137), size > OUTPUT_LIMIT)

    def remove(self) -> None:
        Sandbox.remove_for_run(self.run_id)

    @staticmethod
    def remove_for_run(run_id: str) -> None:
        """Removes only the containers labelled with this run."""
        listed = _docker("ps", "-aq", "--filter", f"label={LABEL}={run_id}")
        ids = listed.stdout.split()
        if ids:
            _docker("rm", "-f", *ids)


def run_on_host(command: str, cwd: Path, timeout_s: int = 600) -> CommandResult:
    """Runs the command in a login shell of its own process group, on the host.

    The folder of this installation's console scripts is put first on PATH after the login shell has
    rebuilt it. Past the time limit the whole group is ended; so is anything of the group still running
    once the shell has returned. The output goes to a file outside the working folder (which belongs
    to the agent), and the file is removed on every path.
    """
    scripts = shlex.quote(sysconfig.get_path("scripts"))
    shell_command = f'export PATH={scripts}:"$PATH"; {command}'
    descriptor, name = tempfile.mkstemp(prefix="bbtg-host-", suffix=".log")
    os.close(descriptor)
    log = Path(name)
    try:
        result = procgroup.run_group(shell_command, Path(cwd), dict(os.environ), timeout_s, log,
                                     login_shell=True, max_output_bytes=HOST_OUTPUT_CAP_BYTES)
        text, truncated = _tail_of(log)
    finally:
        log.unlink(missing_ok=True)
    notes = []
    if result.output_limit_hit:
        notes.append("[output limit reached: the command was ended]")
        truncated = True
    if result.survivors:
        notes.append(f"[{len(result.survivors)} process(es) of the command were still running "
                     "after it returned and were ended]")
    if notes:
        text = text.rstrip("\n") + "\n" + "\n".join(notes)
        text = text[-OUTPUT_LIMIT:]
    return CommandResult(result.exit_code, text, result.timed_out, truncated)


def _tail_of(log: Path) -> tuple[str, bool]:
    """The last OUTPUT_LIMIT characters of the file, and whether there was more."""
    with log.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        window = OUTPUT_LIMIT * 4   # a character takes at most four bytes
        handle.seek(max(0, size - window))
        text = handle.read().decode("utf-8", errors="replace")
    return text[-OUTPUT_LIMIT:], size > window or len(text) > OUTPUT_LIMIT
