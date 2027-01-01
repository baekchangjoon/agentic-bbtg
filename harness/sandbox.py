"""The isolated containers an agent's commands run in.

One working container per run, and one reading container when a judging or reading agent runs
a command: the working folder read-only, nothing else attached, no network.
"""
from __future__ import annotations

import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from evaluator import procgroup
from harness import safe_fs
from harness.signals import signals_held_back

OUTPUT_LIMIT = 20000
ARCHIVE_LIMIT = 1 << 30   # bytes of what would be committed that the clean run takes
LABEL = "bbtg-run"
DOCKER_CLEANUP_TIMEOUT_S = 60
"""Seconds each docker call of a run's container removal may take. `docker rm -f` of a few containers takes seconds
even on a loaded Docker Desktop; a minute leaves room for a slow VM, and keeps a stop signal held back during the
run's end (harness.entry) from waiting more than two minutes on a Docker that does not answer."""
STREAM_GRACE_S = 10
"""Seconds past a streamed command's in-container limit before the host ends its docker exec client."""
HOST_OUTPUT_CAP_BYTES = 100_000_000
"""A host command that writes more than this is ended."""
LISTING_LIMIT = 1 << 28   # bytes of one list of paths
LISTING_ERROR_SHOWN = 500   # characters of what a failed listing said that are told

# Runs a listing with its standard error caught apart. When it fails or says anything there, that text follows the
# paths after one more NUL and the exit code is not 0.
_LISTING_WRAPPER = (
    '{ said=$(eval "$1" 2>&1 >&3); code=$?; } 3>&1; '
    'if [ "$code" -eq 0 ] && [ -z "$said" ]; then exit 0; fi; '
    'printf "\\0%s" "${said:0:4000}"; [ "$code" -ne 0 ] || code=1; exit "$code"'
)

# How the harness runs git in a container.
GIT_BASE = (
    # replace refs (refs/replace/, which a shell in the sandbox can write) would show objects other than the ones a
    # commit stores: never followed, by the option and by the environment
    "env", "GIT_NO_REPLACE_OBJECTS=1", "git", "--no-replace-objects", "-C", "/work",
    "-c", "safe.directory=/work",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "diff.ignoreSubmodules=all",   # never step into a repository nested in the working folder
    "-c", "submodule.recurse=false",
    "-c", "user.name=bbtg",
    "-c", "user.email=bbtg@localhost",
)

# Runs the command with its output sent to a file, so that a process the command leaves
# running in the background cannot hold the exec open. Prints the tail of that file and a
# trailer with the exit code and the full output size.
_WRAPPER = (
    'timeout -k 5 "$1" bash -lc "$2" >"$3" 2>&1 </dev/null; code=$?; '
    'size=$(stat -c %s "$3" 2>/dev/null); tail -c "$4" "$3" 2>/dev/null; rm -f "$3"; '
    'printf "\\n__BBTG_TRAILER__ %s %s" "$code" "${size:-0}"'
)


class ArchiveError(Exception):
    """One state of the repository could not be written out. The message says why."""


class ListingError(RuntimeError):
    """A list of paths could not be taken out of the container whole. The message says why."""


@dataclass
class CommandResult:
    exit_code: int | None
    output: str
    timed_out: bool
    truncated: bool
    setup_failed: bool = False   # the place to run it could not be laid out: the command did not run
    left_behind: str = ""        # a copy on the host that could not be removed, and why


def _docker(*args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout,
                          errors="replace")


def require_image(image: str) -> None:
    """Returns when the image the commands run in is on this machine, pulling it if it is not. Otherwise raises
    ValueError: without it no command of a run could start, so the run is refused before a session is paid for."""
    try:
        if _docker("image", "inspect", image).returncode == 0:
            return
        daemon = _docker("version")   # fails when the daemon does not answer: then nothing is known of the image
        if daemon.returncode != 0:
            raise ValueError(f"Docker is needed to run the agent's commands and does not answer: {_said(daemon)}")
        print(f"The sandbox image {image} is not on this machine. Trying to pull it.", file=sys.stderr, flush=True)
        pulled = _docker("pull", image)
    except OSError as failure:
        raise ValueError("Docker is needed to run the agent's commands, and the docker command could not be started: "
                         f"{failure}") from None
    if pulled.returncode != 0:
        raise ValueError(f"the sandbox image {image} (execution.image of the policy) is not on this machine and could "
                         f"not be pulled: {_said(pulled)}. To build it, run this in the folder of this tool: "
                         f"docker build -f sandbox/Dockerfile -t {image} .")


def _said(done: subprocess.CompletedProcess) -> str:
    return " ".join(done.stderr.split()) or f"exit code {done.returncode}"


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

    def archive(self, tree: str, into, timeout_s: int = 300, history: bool = False) -> int:
        """Writes one state of the repository into the open binary file as a tar stream.

        Laid out as a checkout would lay it out. Not git archive: that leaves out what the
        attributes mark export-ignore, so the copy would differ from the commit. Goes to a file
        and stops at ARCHIVE_LIMIT, so that a large repository cannot use up the memory of the
        harness. Returns the number of files in it. Raises ArchiveError when it cannot be made.
        With history, the stream also holds a .git of a new repository whose one commit is that
        state, made here in the container (no template, no hooks): git is never run on the host for
        it. The number of files does not count that .git.
        """
        if not (len(tree) in (40, 64) and all(char in "0123456789abcdef" for char in tree)):
            raise ArchiveError("no state to write out")
        self.ensure()
        out = f"/run/.bbtg-export-{uuid.uuid4().hex[:8]}"
        # replace refs (refs/replace/) would show other objects than the ones the commit stores: not followed
        git = ("git --no-replace-objects -C /work -c safe.directory=/work -c core.hooksPath=/dev/null "
               "-c core.fsmonitor=false")
        copy_git = (f"git -C {out} -c core.hooksPath=/dev/null -c core.fsmonitor=false -c commit.gpgSign=false "
                    "-c user.name=bbtg -c user.email=bbtg@localhost")
        one_commit = (f"unset GIT_INDEX_FILE; mkdir {out}.template; git init -q --template={out}.template {out}; "
                      f"{copy_git} add -A -f; {copy_git} commit -q --allow-empty --no-verify -m state; "
                      ) if history else ""
        script = (f"exec 3>&2 2>/dev/null; set -eo pipefail; export GIT_NO_REPLACE_OBJECTS=1; mkdir -p {out}; "
                  f"export GIT_INDEX_FILE={out}.index; "
                  f"{git} read-tree {tree}; {git} checkout-index -a -f --prefix={out}/; "
                  f"files=$(find {out} -mindepth 1 ! -type d -printf x | wc -c); {one_commit}"
                  f"tar -c -C {out} . | head -c {ARCHIVE_LIMIT + 1}; echo \"__BBTG_FILES__ $files\" >&3")
        try:
            done = subprocess.run(["docker", "exec", "-w", "/work", self.name, "bash", "-c", script],
                                  stdout=into, stderr=subprocess.PIPE, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            raise ArchiveError("writing it out took too long") from None
        finally:
            _docker("exec", self.name, "rm", "-rf", out, f"{out}.index", f"{out}.template")
        into.flush()
        size = into.seek(0, 2)
        if size > ARCHIVE_LIMIT:
            raise ArchiveError(f"it is larger than {ARCHIVE_LIMIT} bytes")
        _, _, count = done.stderr.decode("utf-8", errors="replace").rpartition("__BBTG_FILES__ ")
        if done.returncode != 0 or size == 0 or not count.strip().isdigit():
            raise ArchiveError("it could not be written out")
        return int(count.strip())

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

    def exec_stream(self, argv: list[str], *, stdin: bytes | None, out, limit: int, timeout: float,
                    env: dict[str, str] | None = None) -> tuple[int | None, bool]:
        """Runs argv in the container (no shell) and streams its raw standard output into the open binary file `out`.

        Nothing is staged in the container on the way, and nothing is cut at OUTPUT_LIMIT. `stdin` is the input.
        Returns (exit code, whether the output passed `limit` bytes): past the limit, or past the time, the command is
        ended and the exit code is None. Standard error is dropped.

        Ending the docker exec client does not end what it started in the container, so the command runs there under
        `timeout -s KILL` (the in-container limit `exec` uses through _WRAPPER; without --foreground it kills the
        command's whole process group). That limit comes first: the host waits STREAM_GRACE_S longer before it ends the
        client. Past the size bound the client is ended at once and the command, which may be blocked before it
        writes, is ended in the container at the latest when its limit runs out.
        """
        self.ensure()
        extra = [part for key, value in (env or {}).items() for part in ("-e", f"{key}={value}")]
        limit_s = max(1, math.ceil(timeout))
        code, over = stream_process(["docker", "exec", "-i", "-w", "/work", *extra, self.name,
                                     "timeout", "-s", "KILL", str(limit_s), *argv],
                                    stdin=stdin, out=out, limit=limit, timeout=limit_s + STREAM_GRACE_S)
        if code == 137:   # ended by the in-container limit (128 + SIGKILL)
            return None, over
        return code, over

    def paths(self, command: str, timeout_s: int = 300) -> list[str]:
        """Every path a shell command prints, each ended by NUL. Not cut at OUTPUT_LIMIT, unlike exec.

        Raises ListingError when the command fails, writes anything to standard error, takes too long or prints more
        than LISTING_LIMIT, or when the last path is cut: there is no partial answer. Standard error counts because
        git only warns about a folder it cannot read and ends with 0. A command made of several must itself fail when
        one of them does. A name that is not UTF-8 is kept through surrogateescape.
        """
        with tempfile.TemporaryFile() as out:
            code, over = self.exec_stream(["bash", "-c", _LISTING_WRAPPER, "_", command], stdin=None, out=out,
                                          limit=LISTING_LIMIT, timeout=timeout_s)
            if over:
                raise ListingError(f"the list of paths is larger than {LISTING_LIMIT} bytes")
            if code is None:
                raise ListingError(f"listing the paths was ended before it was done (its limit is {timeout_s} s)")
            out.seek(0)
            listed = out.read()
        if code != 0:
            said = listed.rpartition(b"\0")[2].decode("utf-8", errors="replace").strip()[:LISTING_ERROR_SHOWN]
            raise ListingError(f"listing the paths failed: {said or f'exit code {code}'}")
        if listed and not listed.endswith(b"\0"):
            raise ListingError("the list of paths is cut")
        return [path.decode("utf-8", errors="surrogateescape") for path in listed.split(b"\0")[:-1]]

    def remove(self) -> None:
        Sandbox.remove_for_run(self.run_id)

    @staticmethod
    def remove_for_run(run_id: str) -> None:
        """Removes only the containers labelled with this run.

        Each docker call has DOCKER_CLEANUP_TIMEOUT_S: the run's end calls this with the stop signals held back, so a
        Docker that does not answer must not keep the run from its sweep and its record. Past the cap the docker
        command is killed and RuntimeError is raised (the containers may still be there).
        """
        ids = _docker_capped("ps", "-aq", "--filter", f"label={LABEL}={run_id}").stdout.split()
        if ids:
            _docker_capped("rm", "-f", *ids)


def stream_process(argv: list[str], *, stdin: bytes | None, out, limit: int,
                   timeout: float) -> tuple[int | None, bool]:
    """Runs argv and copies its standard output into `out`, at most `limit` bytes. (exit code, passed the limit).

    The process is killed past the limit or past `timeout` seconds; then the exit code is None.
    """
    import threading

    process = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    timer = threading.Timer(timeout, process.kill)
    timer.start()

    def feed():
        try:
            process.stdin.write(stdin)
            process.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    feeder = threading.Thread(target=feed, daemon=True) if stdin is not None else None
    if feeder:
        feeder.start()
    written, over = 0, False
    try:
        while True:
            chunk = process.stdout.read(65536)
            if not chunk:
                break
            if written + len(chunk) > limit:
                over = True
                process.kill()
                break
            out.write(chunk)
            written += len(chunk)
        code = process.wait()
    finally:
        timer.cancel()
        if process.poll() is None:   # left by an error while copying: not left running
            process.kill()
            process.wait()
        process.stdout.close()
        if feeder:
            feeder.join(5)
    out.flush()
    if over or (code is not None and code < 0):
        return None, over
    return code, False


def _docker_capped(*args: str) -> subprocess.CompletedProcess:
    try:
        return _docker(*args, timeout=DOCKER_CLEANUP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"docker did not answer within {DOCKER_CLEANUP_TIMEOUT_S} s (docker {args[0]}); the "
                           "run's containers may still be there") from None


def run_on_host(command: str, cwd: Path, timeout_s: int = 600, env: dict[str, str] | None = None) -> CommandResult:
    """Runs the command in a login shell of its own process group, on the host.

    The folder of this installation's console scripts is put first on PATH after the login shell has
    rebuilt it. Past the time limit the whole group is ended; so is anything of the group still running
    once the shell has returned. The output goes to a file outside the working folder (which belongs
    to the agent) that is read back through a descriptor held from the start, never by name again, and
    removed on every path. After a timeout, or when survivors must be ended, the call can exceed the
    requested limit by up to about 2 x GRACE_S plus the process-table read; background processes that
    the user's login profile starts inside the command's group are reported and ended like the command's own.
    env is the command's environment; without it, the harness's own.
    """
    scripts = shlex.quote(sysconfig.get_path("scripts"))
    shell_command = f'export PATH={scripts}:"$PATH"; {command}'
    descriptor, name = tempfile.mkstemp(prefix="bbtg-host-", suffix=".log")
    log = Path(name)
    try:
        environment = dict(os.environ if env is None else env)
        result = procgroup.run_group(shell_command, Path(cwd), environment, timeout_s, log,
                                     login_shell=True, max_output_bytes=HOST_OUTPUT_CAP_BYTES)
        text, truncated = _tail_of(descriptor)
    finally:
        os.close(descriptor)
        try:
            log.unlink()   # the name only, never what it may have been turned into
        except OSError:
            pass
    notes = []
    if result.output_limit_hit:
        notes.append("[output limit reached: the command was ended]")
        truncated = True
    if result.survivors:
        notes.append(f"[{_count_phrase(result.survivors)} of the command were still running "
                     "after it returned and were ended]")
    if notes:
        text = text.rstrip("\n") + "\n" + "\n".join(notes)
        text = text[-OUTPUT_LIMIT:]
    return CommandResult(result.exit_code, text, result.timed_out, truncated)


def _count_phrase(survivors: tuple[str, ...]) -> str:
    if survivors[0].startswith("?"):
        return "an unknown number of processes"
    if len(survivors) >= procgroup.MAX_SURVIVORS:
        return f"at least {procgroup.MAX_SURVIVORS} processes"
    return f"{len(survivors)} process(es)"


def _tail_of(descriptor: int) -> tuple[str, bool]:
    """The last OUTPUT_LIMIT characters of the file behind the descriptor, and whether there was more."""
    size = os.fstat(descriptor).st_size
    window = OUTPUT_LIMIT * 4   # a character takes at most four bytes
    start = max(0, size - window)
    os.lseek(descriptor, start, os.SEEK_SET)
    chunks = []
    remaining = size - start
    while remaining > 0:
        chunk = os.read(descriptor, min(remaining, 1 << 20))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    return text[-OUTPUT_LIMIT:], start > 0 or len(text) > OUTPUT_LIMIT


SETUP_MARK = "__BBTG_SETUP_FAILED__"   # printed only when the clean copy could not be laid out


def run_on_a_copy(run_id: str, image: str, archive, files: int, command: str, timeout_s: int = 1800) -> CommandResult:
    """Runs a command in a new container that holds one state of the repository and nothing else.

    archive is that state as a tar stream in an open binary file, and files the number of files
    in it. It is handed in over standard input: nothing of the host is attached, so the command
    cannot reach the working folder, its ignored files or its .git. It sees the state unpacked at
    /work as a repository with one commit. No folder of the policy is attached, no process of the
    run is there, and what it writes is gone with the container. setup_failed in the result means
    the copy could not be laid out: any step of that failing, or a different number of files than
    was sent, ends there and the command is not run. It is told by a mark and not by an exit code,
    so a command that ends with any code is still reported as the command.
    """
    name = f"bbtg-{run_id}-clean-{uuid.uuid4().hex[:8]}"
    identity = "git -c user.name=bbtg -c user.email=bbtg@localhost"
    # Chained with &&: set -e does nothing in a list that is followed by ||.
    script = (
        "exec 2>&1; "
        "( mkdir -p /work && tar -x -C /work && cd /work "
        '&& [ "$(find . -mindepth 1 ! -type d -printf x | wc -c)" = "$5" ] '
        f"&& git init -q . && {identity} add -A -f && {identity} commit -q --allow-empty -m state ) >/dev/null 2>&1 "
        f"|| {{ echo '{SETUP_MARK} could not lay out the clean copy'; exit 1; }}; "
        "cd /work; " + _WRAPPER
    )
    archive.seek(0)
    try:
        done = subprocess.run(
            ["docker", "run", "--rm", "-i", "--name", name, "--label", f"{LABEL}={run_id}", "--cap-drop", "MKNOD",
             "-w", "/", image, "bash", "-c", script, "_", str(timeout_s), command,
             f"/run/.bbtg-out-{uuid.uuid4().hex[:8]}", str(OUTPUT_LIMIT), str(files)],
            stdin=archive, capture_output=True, timeout=timeout_s + 120)
    except subprocess.TimeoutExpired:
        _docker("rm", "-f", name)
        return CommandResult(None, "", True, False)
    # The output was bounded in the container: what comes back is at most OUTPUT_LIMIT and a trailer.
    text = done.stdout.decode("utf-8", errors="replace")
    body, _, trailer = text.rpartition("\n__BBTG_TRAILER__ ")
    fields = trailer.split()
    if not fields or not fields[0].lstrip("-").isdigit():
        # No result of the command came back: the copy was not laid out, or the container ended early.
        failed = (text + done.stderr.decode("utf-8", errors="replace"))[-OUTPUT_LIMIT:]
        return CommandResult(done.returncode or 1, failed, False, False, setup_failed=SETUP_MARK in text)
    code = int(fields[0])
    size = int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else 0
    return CommandResult(code, body, code in (124, 137), size > OUTPUT_LIMIT)


COPY_PREFIX = "bbtg-clean-copy-"


def host_copy_registry(state_dir: Path) -> Path:
    """Where the copies of a run are listed: in the run's state folder, which no container of the run is given."""
    return Path(state_dir) / "host-copies"


def _copy_prefix(run_id: str) -> str:
    return COPY_PREFIX + re.sub(r"[^A-Za-z0-9._-]", "_", run_id) + "-"


def _is_copy_of(name: str, run_id: str) -> bool:
    """The name mkdtemp gives a copy of this run: the prefix, then exactly its eight random characters.

    So a run whose id only starts like this one's (run "a" and run "a-b") is told apart.
    """
    return re.fullmatch(re.escape(_copy_prefix(run_id)) + r"[a-z0-9_]{8}", name) is not None


def run_on_a_host_copy(archive, files: int, command: str, timeout_s: int, keep_out: tuple[Path, ...],
                       run_id: str = "", registry: Path | None = None,
                       extra_env: dict[str, str] | None = None, without: Collection[str] = ()) -> CommandResult:
    """Runs a command on the host, in a new folder that holds one state of the repository and nothing else.

    archive is that state as a tar stream with a history of one commit (Sandbox.archive with history), files
    the number of files in it outside that history. The folder is made the way mkdtemp makes one (a name
    nobody can guess, mode 0700, the harness's user) in the system's temporary folder, with the run id in its
    name, and refused when that lies inside any of keep_out. With a registry (host_copy_registry of the run),
    the folder is listed there before anything is laid out in it, and taken off the list once it is gone, so
    that the main harness process can find it again at the end of the run (remove_host_copies_for_run). It
    is laid out without following a link, and only plain files, folders and links go in: a link is written
    as a link, whatever it points at. The command runs through run_on_host, without the GIT_ variables of the
    harness's environment and those named in without, and with extra_env on top of it.

    Who removes the folder: this function, on every path it gets to the end of, an exception included; on
    the main thread also after a SIGTERM (raised as procgroup.Terminated) or another signal its caller turns
    into an exception (harness.cli.stop_signals_raise: SIGHUP; SIGINT). A process that is killed before that (a
    tool server, whose tools run on a worker thread where signals keep their default action) removes nothing:
    then the main harness process removes it at the end of the run (remove_host_copies_for_run). setup_failed
    in the result means the copy could not be laid out and the command did not run.
    """
    folder, left, listed = None, None, None
    with procgroup.sigterm_raises():
        try:
            folder = Path(tempfile.mkdtemp(prefix=_copy_prefix(run_id))).resolve()
            listed = _list_copy(registry, folder) if registry is not None else None
            problem = _lay_out_copy(archive, folder, files, keep_out)
            if problem:
                result = CommandResult(1, f"{SETUP_MARK} {problem}", False, False, setup_failed=True)
            else:
                environment = {key: value for key, value in os.environ.items()
                               if not key.startswith("GIT_") and key not in without}
                environment.update(extra_env or {})
                result = run_on_host(command, folder, timeout_s, env=environment)
        except BaseException as failure:   # also Terminated and KeyboardInterrupt: the folder still goes, or is told
            left = _remove_copy(folder) if folder is not None else None
            if folder is not None and os.path.lexists(folder):
                failure.bbtg_left_behind = f"{folder}: {left or 'it is still there'}"
                failure.add_note(f"the clean copy on the host could not be removed: {failure.bbtg_left_behind}")
            else:
                _unlist_copy(listed)
            raise
        left = _remove_copy(folder)
    if os.path.lexists(folder):
        result.left_behind = f"{folder}: {left or 'it is still there'}"
    else:
        _unlist_copy(listed)
    return result


def _list_copy(registry: Path, folder: Path) -> Path:
    """Writes the folder's path into a new entry of the registry. Raises when it cannot: no copy goes unlisted."""
    registry.mkdir(mode=0o700, parents=True, exist_ok=True)
    entry = registry / f"{uuid.uuid4().hex}.path"
    descriptor = os.open(entry, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(str(folder))
    return entry


def _unlist_copy(entry: Path | None) -> None:
    if entry is not None:
        try:
            entry.unlink()
        except OSError:
            pass


ENTRY_LIMIT = 4096   # bytes of one entry of the list of copies that are read


def _read_entry(entry: Path) -> str:
    """The path one entry of the list holds. Opened without following a link and without waiting (a FIFO put
    in its place does not hang the caller), read only when it is a regular file, at most ENTRY_LIMIT bytes."""
    descriptor = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("not a regular file")
        data = os.read(descriptor, ENTRY_LIMIT + 1)
    finally:
        os.close(descriptor)
    if len(data) > ENTRY_LIMIT:
        raise ValueError(f"longer than {ENTRY_LIMIT} bytes")
    return data.decode("utf-8").strip()


def _copy_key(path: str) -> str:
    """One name for one copy, whichever way its folder was reached: the real path of the folder it is in, and
    its own name (never followed)."""
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path)) if os.path.isabs(path) \
        else path


def remove_host_copies_for_run(run_id: str, registry: Path) -> list[str]:
    """Removes every copy of this run that is still there; returns what it could not remove, and why.

    Called by the main harness process when the run ends, with SIGTERM, SIGINT and SIGHUP held back
    (harness.entry), so that a signal does not cut it short; if that process is killed with no chance to run,
    nobody calls it. A copy is found in the run's registry (the tool server may have had another temporary
    folder) and, as a second source, by its name in this process's temporary folder; both are brought to one key,
    so each copy is tried once. Only a real folder (lstat) whose name is a copy name of this run is removed, with
    the same removal as the tool's own; nothing is followed. A link or a file with such a name is left as it is
    and told; so is a listed path that is not a copy name of this run, and an entry of the list that cannot be
    read. Never raises.
    """
    told: list[str] = []
    found: dict[str, list[Path]] = {}
    try:
        names = sorted(os.listdir(registry)) if stat.S_ISDIR(os.lstat(registry).st_mode) else []
    except FileNotFoundError:
        names = []
    except OSError as error:
        names = []
        told.append(f"{registry}: the list of copies could not be read: {type(error).__name__}: {error}")
    for name in names:
        if not name.endswith(".path"):
            continue
        entry = registry / name
        try:
            found.setdefault(_copy_key(_read_entry(entry)), []).append(entry)
        except FileNotFoundError:
            continue   # taken off the list meanwhile (the tool's own end removed its copy)
        except Exception as error:
            told.append(f"{entry}: this entry of the list of copies could not be read: {type(error).__name__}: {error}")
    try:
        temporary = tempfile.gettempdir()
        for name in sorted(os.listdir(temporary)):
            if _is_copy_of(name, run_id):
                found.setdefault(_copy_key(os.path.join(temporary, name)), [])
    except OSError:
        pass
    for path, listed in found.items():
        try:
            told.extend(_remove_found_copy(path, listed, run_id))
        except Exception as error:   # whatever it was: told, and the other copies are still tried
            told.append(f"{path}: {type(error).__name__}: {error}")
    return told


def _remove_found_copy(path: str, listed: list[Path], run_id: str) -> list[str]:
    place = Path(path)
    if not place.is_absolute() or not _is_copy_of(place.name, run_id):
        return [f"{path}: not a copy of this run: left as it is"]
    try:
        info = os.lstat(place)
    except FileNotFoundError:
        for entry in listed:
            _unlist_copy(entry)
        return []
    if not stat.S_ISDIR(info.st_mode):
        return [f"{path}: not a folder: left as it is"]
    left = _remove_copy(place)
    if os.path.lexists(place):
        return [f"{path}: {left or 'it is still there'}"]
    for entry in listed:
        _unlist_copy(entry)
    return []


def _lay_out_copy(archive, folder: Path, files: int, keep_out: tuple[Path, ...]) -> str | None:
    """Unpacks the archive into the empty folder. None when it is laid out whole, else what went wrong."""
    for place in keep_out:
        place = Path(place).resolve()
        if folder == place or place in folder.parents:
            return f"the temporary folder ({folder}) is not outside {place}"
    archive.seek(0)
    try:
        with tarfile.open(fileobj=archive, mode="r:") as tar:
            tar.errorlevel = 2   # every error raises: nothing may be left out quietly
            tar.extractall(folder, filter=_copy_member)
    except (tarfile.TarError, OSError, ValueError) as error:
        return f"could not unpack it: {type(error).__name__}: {error}"
    history = folder / ".git"
    if history.is_symlink() or not history.is_dir():
        return "it holds no history"
    laid_out = 0
    for root, folders, names in os.walk(folder):
        if Path(root) == folder:
            folders.remove(".git")
        laid_out += len(names) + sum(1 for name in folders if os.path.islink(os.path.join(root, name)))
    if laid_out != files:
        return f"{laid_out} files were laid out, {files} were sent"
    return None


class _GitFolderInCopy(tarfile.FilterError):
    def __init__(self, tarinfo: tarfile.TarInfo):
        self.tarinfo = tarinfo
        super().__init__(f"{tarinfo.name!r} goes through a git folder that is not the copy's own history")


def _refuse_a_way_through_a_link(member: tarfile.TarInfo, path: str, parts: list[str]) -> None:
    """Refuses a member whose place in the copy goes through a link, or already holds anything but a folder.

    Looked at in the copy with lstat, one component after another: a link may only be the last component
    of its own member. Does not lean on realpath (tarfile.tar_filter had bypasses before Python 3.12.11).
    """
    place = path
    for part in parts[:-1]:
        place = os.path.join(place, part)
        try:
            info = os.lstat(place)
        except FileNotFoundError:
            return   # nothing further down exists yet: the folders are made fresh
        if not stat.S_ISDIR(info.st_mode):
            raise tarfile.OutsideDestinationError(member, place)
    try:
        info = os.lstat(os.path.join(place, parts[-1]))
    except FileNotFoundError:
        return
    if not (member.isdir() and stat.S_ISDIR(info.st_mode)):
        raise tarfile.OutsideDestinationError(member, os.path.join(place, parts[-1]))


def _copy_member(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
    """What of the archive goes into the copy: plain files, folders and links, nowhere outside the copy."""
    parts = [part for part in PurePosixPath(member.name).parts if part != "."]
    if not parts:
        return None   # the copy's own folder: its mode stays 0700
    if ".." in parts:
        raise tarfile.OutsideDestinationError(member, member.name)
    _refuse_a_way_through_a_link(member, path, parts)
    member = tarfile.tar_filter(member, path)   # second layer: no absolute path, nothing that resolves outside
    if not (member.isreg() or member.isdir() or member.issym()):
        raise tarfile.SpecialFileError(member)
    ours = parts[0] == ".git"   # the history made in the container
    if (ours and member.issym()) or any(safe_fs.names_git_folder(part) for part in parts[1 if ours else 0:]):
        raise _GitFolderInCopy(member)
    if member.isdir():
        return member.replace(mode=(member.mode or 0) | 0o700, deep=False)
    if member.isreg():
        return member.replace(mode=(member.mode or 0) | 0o600, deep=False)
    return member


def _remove_copy(folder: Path) -> str | None:
    """Removes the copy whatever the command did to it. None when it is gone, else why it is not; never raises.

    On the main thread, SIGTERM, SIGINT and SIGHUP that arrive meanwhile are held back until the removal is over,
    then delivered (harness.signals); on another thread (a tool server's) they keep their default action and the
    run's end removes it. The command may have taken rights away from the copy's folders: they are given back
    first, to folders only (removing a file needs rights on its folder, not on the file; a file can be a hard link
    to a file outside the copy, so no file is changed). Each folder is reached through the descriptor of its
    parent and changed through its own descriptor or without following a link, so a folder swapped for a link is
    never followed. The second try also takes the folders' access control lists off on macOS. A link put in the
    folder's place is removed, not what it points at.
    """
    with signals_held_back():
        try:
            for attempt in range(2):
                if os.path.islink(folder):
                    os.unlink(folder)
                    return None
                if not os.path.lexists(folder):
                    return None
                _open_up_folders(folder, clear_acls=attempt == 1)
                shutil.rmtree(folder, ignore_errors=True)
            if os.path.lexists(folder):
                return "it is still there: something in it keeps the harness from removing it"
            return None
        except Exception as error:   # whatever it was, the caller is told and does not commit
            return f"{type(error).__name__}: {error}"


_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _lstat_at(parent_fd: int, name: str) -> os.stat_result:
    return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)


def _open_up_folders(folder: Path, clear_acls: bool) -> None:
    """Gives the owner back the rights to every folder of the copy, the copy's own folder first."""
    parent = os.open(folder.parent, os.O_RDONLY | os.O_DIRECTORY)   # the system's temporary folder: not the copy's
    try:
        _open_up_folder(parent, folder.name, clear_acls)
    finally:
        os.close(parent)


def _open_up_folder(parent_fd: int, name: str, clear_acls: bool) -> None:
    """Opens up one folder, then the folders in it. Nothing reached by following a link is changed.

    Before it can be read, the folder's mode is set without following a link (macOS: fchmodat with
    AT_SYMLINK_NOFOLLOW; Linux: through an O_PATH descriptor and /proc/self/fd, where it exists). Then it
    is opened with O_NOFOLLOW, checked to be the folder that was looked at, and changed through that
    descriptor: flags and ACL (macOS) by a child process that starts in it (fchdir) and acts on ".".
    """
    try:
        checked = _lstat_at(parent_fd, name)
    except OSError:
        return
    if not stat.S_ISDIR(checked.st_mode):
        return
    _set_mode_without_following(parent_fd, name)
    try:
        fd = os.open(name, _DIRECTORY, dir_fd=parent_fd)
    except OSError:
        return
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino):
            return   # not the folder that was looked at
        macos = sys.platform == "darwin"
        if macos and (getattr(opened, "st_flags", 0) or clear_acls):
            commands = ([["/usr/bin/chflags", "0", "."]] if getattr(opened, "st_flags", 0) else []) \
                + ([["/bin/chmod", "-N", "."]] if clear_acls else [])
            for argv in commands:
                try:
                    subprocess.run(argv, preexec_fn=lambda: os.fchdir(fd), pass_fds=(fd,), capture_output=True,
                                   timeout=60)
                except (OSError, subprocess.SubprocessError):
                    pass   # this folder keeps its flags or ACL; the rest is still opened up and tried
        try:
            os.fchmod(fd, 0o700)
        except OSError:
            pass
        try:
            names = [entry.name for entry in os.scandir(fd) if entry.is_dir(follow_symlinks=False)]
        except OSError:
            return
        for child in names:
            _open_up_folder(fd, child, clear_acls)
    finally:
        os.close(fd)


def _set_mode_without_following(parent_fd: int, name: str) -> None:
    """Gives the owner rights to a folder it may not read yet, never through a link."""
    try:
        if os.chmod in os.supports_follow_symlinks and os.chmod in os.supports_dir_fd:
            os.chmod(name, 0o700, dir_fd=parent_fd, follow_symlinks=False)
        elif hasattr(os, "O_PATH") and os.path.isdir("/proc/self/fd"):
            pinned = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent_fd)
            try:
                os.chmod(f"/proc/self/fd/{pinned}", 0o700)   # the folder the descriptor holds, not a name
            finally:
                os.close(pinned)
    except (OSError, NotImplementedError):
        pass
