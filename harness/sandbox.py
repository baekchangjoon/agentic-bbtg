"""The isolated containers an agent's commands run in.

One working container per run, and one reading container when a judging or reading agent runs
a command: the working folder read-only, nothing else attached, no network.
"""
from __future__ import annotations

import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

OUTPUT_LIMIT = 20000
LABEL = "bbtg-run"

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


# git configuration a repository can carry that makes git run a program. A judging or reading
# agent runs git on a repository other sessions wrote to; these are switched off for it.
_QUIET_GIT = {"core.fsmonitor": "false", "core.hooksPath": "/dev/null", "diff.external": "",
              "core.pager": "cat", "safe.directory": "/work"}


class Sandbox:
    """One container of a run. kind says what it is for.

    work   the working sessions' container: the working folder writable, the policy's mounts.
           With git_read_only, the repository's .git folder is attached read-only on top, so that
           nothing run there can commit or move a branch: the harness does that elsewhere.
    read   a judging or reading agent's container: the working folder read-only, nothing else
           attached, no network, a read-only root file system. One per agent, so that what one
           session leaves in it cannot change what another one sees.
    git    where the harness itself runs git: the working folder writable, no network. No tool an
           agent has runs a command here.
    """

    def __init__(self, run_id: str, workdir: Path, image: str, mounts=(), kind: str = "work",
                 owner: str = "", git_read_only: bool = False):
        if kind not in ("work", "read", "git"):
            raise ValueError(kind)
        self.run_id = run_id
        self.workdir = Path(workdir).resolve()
        self.image = image
        self.kind = kind
        self.mounts = list(mounts) if kind == "work" else []   # policy.Mount
        self.git_read_only = git_read_only and kind == "work"
        suffix = {"work": "", "read": f"-ro-{owner}" if owner else "-ro", "git": "-git"}[kind]
        self.name = f"bbtg-{run_id}{suffix}"

    @property
    def read_only(self) -> bool:
        return self.kind == "read"

    def _running(self) -> bool:
        out = _docker("inspect", "-f", "{{.State.Running}}", self.name)
        return out.returncode == 0 and out.stdout.strip() == "true"

    def ensure(self) -> None:
        if self._running():
            return
        extra = []
        if self.kind in ("read", "git"):
            extra += ["--network", "none"]   # reaches nothing the working sessions started
        if self.kind == "read":
            extra += ["--read-only", "--tmpfs", "/tmp", "--tmpfs", "/run", "--cap-drop", "ALL",
                      "--security-opt", "no-new-privileges",
                      "-e", f"GIT_CONFIG_COUNT={len(_QUIET_GIT)}"]
            for index, (key, value) in enumerate(_QUIET_GIT.items()):
                extra += ["-e", f"GIT_CONFIG_KEY_{index}={key}", "-e", f"GIT_CONFIG_VALUE_{index}={value}"]
        for mount in self.mounts:
            spec = f"type=bind,source={mount.host},target={mount.container}"
            extra += ["--mount", spec + (",readonly" if mount.read_only else "")]
        volumes = ["-v", f"{self.workdir}:/work{':ro' if self.kind == 'read' else ''}"]
        git_folder = self.workdir / ".git"
        if self.git_read_only:
            # Without a real .git folder there is nothing to attach read-only, and a repository made
            # during the run would be writable. Refuse instead of running unprotected.
            if git_folder.is_symlink() or not git_folder.is_dir():
                raise RuntimeError("the working folder's .git is not a folder: with agent.main_role judge_only "
                                   "the working folder must be an ordinary clone")
            volumes += ["-v", f"{git_folder}:/work/.git:ro"]
        started = _docker(
            "run", "-d", "--name", self.name, "--label", f"{LABEL}={self.run_id}",
            "--cap-drop", "MKNOD", *extra, *volumes, "-w", "/work",
            self.image, "sleep", "infinity",
        )
        # Another session of the same run may have started it between the check and here.
        if started.returncode != 0 and not self._running():
            raise RuntimeError(f"could not start container: {started.stderr.strip()}")

    def archive(self, tree: str, timeout_s: int = 300) -> bytes | None:
        """One state of the repository as a tar stream, laid out as a checkout would lay it out.

        Not git archive: that leaves out what the attributes mark export-ignore, so the copy would
        differ from the commit. None when it cannot be made.
        """
        if not (len(tree) in (40, 64) and all(char in "0123456789abcdef" for char in tree)):
            return None
        self.ensure()
        out = f"/run/.bbtg-export-{uuid.uuid4().hex[:8]}"
        git = "git -C /work -c safe.directory=/work -c core.hooksPath=/dev/null -c core.fsmonitor=false"
        script = (f"set -eo pipefail; mkdir -p {out}; export GIT_INDEX_FILE={out}.index; "
                  f"{git} read-tree {tree}; {git} checkout-index -a -f --prefix={out}/; "
                  f"tar -c -C {out} .; rm -rf {out} {out}.index")
        try:
            done = subprocess.run(["docker", "exec", "-w", "/work", self.name, "bash", "-c", script],
                                  capture_output=True, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return None
        finally:
            _docker("exec", self.name, "rm", "-rf", out, f"{out}.index")
        return done.stdout if done.returncode == 0 and done.stdout else None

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
    try:
        done = subprocess.run(["bash", "-lc", command], cwd=str(cwd), capture_output=True,
                              text=True, timeout=timeout_s, errors="replace")
    except subprocess.TimeoutExpired as expired:
        partial = (expired.stdout or b"")
        text = partial.decode(errors="replace") if isinstance(partial, bytes) else partial
        return CommandResult(None, text[-OUTPUT_LIMIT:], True, len(text) > OUTPUT_LIMIT)
    text = done.stdout + done.stderr
    return CommandResult(done.returncode, text[-OUTPUT_LIMIT:], False, len(text) > OUTPUT_LIMIT)


SETUP_FAILED = 97   # the clean copy could not be laid out: not a verdict on the command


def run_on_a_copy(run_id: str, image: str, archive: bytes, command: str, timeout_s: int = 1800) -> CommandResult:
    """Runs a command in a new container that holds one state of the repository and nothing else.

    archive is that state as a tar stream. It is handed in over standard input: nothing of the
    host is attached, so the command cannot reach the working folder, its ignored files or its
    .git. It sees the state unpacked at /work as a repository with one commit. No folder of the
    policy is attached, no process of the run is there, and what it writes is gone with the
    container. Exit code SETUP_FAILED means the copy could not be laid out.
    """
    name = f"bbtg-{run_id}-clean-{uuid.uuid4().hex[:8]}"
    script = (
        "exec 2>&1; "
        "( set -e; mkdir -p /work; tar -x -C /work; cd /work; git init -q . ; "
        "git -c user.name=bbtg -c user.email=bbtg@localhost add -A -f >/dev/null; "
        "git -c user.name=bbtg -c user.email=bbtg@localhost commit -q --allow-empty -m state >/dev/null ) "
        f"|| {{ echo 'could not lay out the clean copy'; exit {SETUP_FAILED}; }}; "
        'cd /work; timeout -k 5 "$1" bash -lc "$2" </dev/null'
    )
    try:
        done = subprocess.run(
            ["docker", "run", "--rm", "-i", "--name", name, "--label", f"{LABEL}={run_id}", "--cap-drop", "MKNOD",
             "-w", "/", image, "bash", "-c", script, "_", str(timeout_s), command],
            input=archive, capture_output=True, timeout=timeout_s + 120)
    except subprocess.TimeoutExpired:
        _docker("rm", "-f", name)
        return CommandResult(None, "", True, False)
    text = (done.stdout + done.stderr).decode("utf-8", errors="replace")
    return CommandResult(done.returncode, text[-OUTPUT_LIMIT:], done.returncode in (124, 137), len(text) > OUTPUT_LIMIT)
