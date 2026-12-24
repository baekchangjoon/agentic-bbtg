"""The isolated containers an agent's commands run in.

One working container per run, and one reading container when a judging or reading agent runs
a command: the working folder read-only, nothing else attached, no network.
"""
from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from evaluator import procgroup
from harness import safe_fs

OUTPUT_LIMIT = 20000
ARCHIVE_LIMIT = 1 << 30   # bytes of what would be committed that the clean run takes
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


class ArchiveError(Exception):
    """One state of the repository could not be written out. The message says why."""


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
        git = "git -C /work -c safe.directory=/work -c core.hooksPath=/dev/null -c core.fsmonitor=false"
        copy_git = (f"git -C {out} -c core.hooksPath=/dev/null -c core.fsmonitor=false -c commit.gpgSign=false "
                    "-c user.name=bbtg -c user.email=bbtg@localhost")
        one_commit = (f"unset GIT_INDEX_FILE; mkdir {out}.template; git init -q --template={out}.template {out}; "
                      f"{copy_git} add -A -f; {copy_git} commit -q --allow-empty --no-verify -m state; "
                      ) if history else ""
        script = (f"exec 3>&2 2>/dev/null; set -eo pipefail; mkdir -p {out}; export GIT_INDEX_FILE={out}.index; "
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

    def remove(self) -> None:
        Sandbox.remove_for_run(self.run_id)

    @staticmethod
    def remove_for_run(run_id: str) -> None:
        """Removes only the containers labelled with this run."""
        listed = _docker("ps", "-aq", "--filter", f"label={LABEL}={run_id}")
        ids = listed.stdout.split()
        if ids:
            _docker("rm", "-f", *ids)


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


def run_on_a_host_copy(archive, files: int, command: str, timeout_s: int,
                       keep_out: tuple[Path, ...]) -> CommandResult:
    """Runs a command on the host, in a new folder that holds one state of the repository and nothing else.

    archive is that state as a tar stream with a history of one commit (Sandbox.archive with history), files
    the number of files in it outside that history. The folder is made the way mkdtemp makes one (a name
    nobody can guess, mode 0700, the harness's user) in the system's temporary folder, and refused when that
    lies inside any of keep_out. It is laid out without following a link, and only plain files, folders and
    links go in: a link is written as a link, whatever it points at. The command runs through run_on_host,
    without the GIT_ variables of the harness's environment. The folder is removed on every path, also when
    the harness is told to stop (SIGTERM, raised as procgroup.Terminated). setup_failed in the result means
    the copy could not be laid out and the command did not run.
    """
    folder = None
    with procgroup.sigterm_raises():
        try:
            folder = Path(tempfile.mkdtemp(prefix="bbtg-clean-copy-")).resolve()
            problem = _lay_out_copy(archive, folder, files, keep_out)
            if problem:
                result = CommandResult(1, f"{SETUP_MARK} {problem}", False, False, setup_failed=True)
            else:
                environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
                result = run_on_host(command, folder, timeout_s, env=environment)
        finally:
            left = _remove_copy(folder) if folder is not None else None
    if left:
        result.left_behind = f"{folder}: {left}"
    return result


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


def _copy_member(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
    """What of the archive goes into the copy: plain files, folders and links, nowhere outside the copy."""
    parts = [part for part in PurePosixPath(member.name).parts if part != "."]
    if not parts:
        return None   # the copy's own folder: its mode stays 0700
    if ".." in parts:
        raise tarfile.OutsideDestinationError(member, member.name)
    member = tarfile.tar_filter(member, path)   # no absolute path, nothing that resolves outside the copy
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

    The command may have taken rights away from the copy's folders: they are given back first, to folders
    only (removing a file needs rights on its folder, not on the file), inside the copy and never through a
    link. A file is never changed: it can be a hard link the command made to a file outside the copy. Only
    a file that could not be removed and has no other link gets its flags cleared (macOS: marked
    unchangeable) before a second try; the second try also takes the folders' access control lists off on
    macOS. A link put in the folder's place is removed, not what it points at.
    """
    try:
        for attempt in range(2):
            if os.path.islink(folder):
                os.unlink(folder)
                return None
            if not os.path.lexists(folder):
                return None
            stuck = _open_up_folders(folder, clear_acls=attempt == 1)
            if attempt == 1:
                for path in stuck:
                    _clear_flags_of_a_lone_file(path)
            shutil.rmtree(folder, ignore_errors=True)
        if os.path.lexists(folder):
            return "it is still there: something in it keeps the harness from removing it"
        return None
    except Exception as error:   # whatever it was, the caller is told and does not commit
        return f"{type(error).__name__}: {error}"


def _open_up_folders(folder: Path, clear_acls: bool) -> list[str]:
    """Gives the owner back the rights to every folder of the copy; returns the files found in it.

    A folder is opened up before it is read. Only real folders are changed (lstat): folders cannot be
    hard links, and a link is never followed.
    """
    def open_up(path: str) -> None:
        try:
            if not stat.S_ISDIR(os.lstat(path).st_mode):
                return
            if hasattr(os, "chflags"):
                os.chflags(path, 0, follow_symlinks=False)
            os.chmod(path, 0o700, **({"follow_symlinks": False} if os.chmod in os.supports_follow_symlinks else {}))
            if clear_acls and sys.platform == "darwin":
                subprocess.run(["/bin/chmod", "-N", path], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            pass

    files = []
    open_up(str(folder))
    for root, folders, names in os.walk(folder):
        for name in folders:
            open_up(os.path.join(root, name))
        files += [os.path.join(root, name) for name in names]
    return files


def _clear_flags_of_a_lone_file(path: str) -> None:
    """Clears the flags of a file that has no other link, so that it can be removed (macOS)."""
    try:
        info = os.lstat(path)
        if hasattr(os, "chflags") and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_flags:
            os.chflags(path, 0, follow_symlinks=False)
    except OSError:
        pass
