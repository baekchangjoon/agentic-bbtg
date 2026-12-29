"""A git repository kept by several services together. The run keeps a copy in its state folder,
state_dir/context/<store>/, made on the first touch and shared by every session of the run.

The copy has no working tree: it is a bare object store holding the fetched branch as refs/remotes/origin/<branch>
and nothing else. Items are read from git objects (ls-tree, cat-file) and written by building a commit from objects
(hash-object, a private index file, commit-tree) and pushing it. Nothing of the repository's content is ever checked
out, so its attributes, filters, links, submodules and case-colliding names never touch the host's file system.

git runs on the host against content that is not trusted, so:
- every command names the copy with --git-dir (git never searches for a repository), runs inside it, and runs only
  after the copy was checked to be a real folder holding git data (not a link, not an emptied folder);
- nothing agent-controlled becomes an option or reaches a shell: arguments are lists, ids are checked by
  paths.check_item_id first and come after `--` or as a value, pathspecs are literal;
- the settings in SETTINGS are passed with -c on every command (a config planted in the copy cannot turn them off)
  and written into the copy; variables that would point git at other data are dropped from the environment;
- each command gets min(git_timeout_s, what is left of the call's deadline) and is not started when nothing is left;
  past its limit its whole process group is ended (evaluator/procgroup.end_group).

Locks: the common layer holds the store lock around read (read_write stores), write and baseline; list runs without
it, which is safe as the copy only ever gains objects and moves one ref atomically. This class never takes the store
lock. Making the copy takes store_lock(state_dir, "<store>.clone"), which nothing else takes and which is never held
while waiting for the store lock, so the two cannot deadlock. The copy is made in <store>.tmp-<pid>-<hex> and renamed.

What the run first saw: the head commit right after the copy was made, in state_dir/context/<store>.first (empty if
the branch did not exist). `revision` is the git blob id of the item, the same object its text was read from.

git 2.29 or later is needed (`fetch --no-write-fetch-head`, `init --object-format`); an older git is refused with a
clear error, checked once per adapter instance."""
from __future__ import annotations

import os
import random as random_module
import re
import secrets
import selectors
import shutil
import stat
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, ClassVar

from evaluator import procgroup
from harness.context_store import formats
from harness.context_store.adapter import Item, ItemSummary, StoreConfig, StoreDescription, StoreRuntime, WriteResult
from harness.context_store.adapters._files import _TEMPORARY, check_query, glob_matches
from harness.context_store.limits import READ_LIMIT, WALK_MAX_DEPTH, WALK_MAX_FILES
from harness.context_store.locks import store_lock
from harness.context_store.paths import check_item_id

GIT_TIMEOUT_S = 60.0      # one git command
WRITE_DEADLINE_S = 180.0  # one call (list, read, baseline, or write with its retries), the first fetch included
PAUSE_CAP_S = 8.0         # a push that lost a race waits uniform(0, min(8, 2 ** (n - 1))) s before attempt n
RETRY_AFTER_S = 10.0      # told to the agent when a write gave up and nothing was written
LOG_COMMITS = 2000        # how far back the listing looks for the last change of each item
LISTING_BYTES = 16 * 1024 * 1024   # the most of ls-tree or log output a listing reads (ls-tree: more is an error)
MIN_GIT = (2, 29)
_LOOKUP_BYTES = 64 * 1024  # the most a single-entry lookup (ls-tree of one path, log -1) reads
VERIFY_RESERVE_S = 15.0   # kept back from a push's time for checking an unclear outcome (at most a quarter of a call)
_READ_BYTES = (READ_LIMIT + 1) * 4   # bytes; a Korean character takes 3
_ERROR_CHARS = 1500
_REGULAR_MODES = ("100644", "100755")
SETTINGS = (("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false"), ("core.symlinks", "false"),
            ("core.bare", "true"), ("core.ignorecase", "false"), ("core.precomposeunicode", "false"),
            ("core.splitIndex", "false"),
            ("core.askPass", ""), ("protocol.allow", "never"), ("protocol.ssh.allow", "always"),
            ("protocol.https.allow", "always"), ("protocol.file.allow", "always"), ("submodule.recurse", "false"),
            ("fetch.recurseSubmodules", "false"), ("push.recurseSubmodules", "no"), ("filter.lfs.smudge", ""),
            ("filter.lfs.clean", ""), ("filter.lfs.process", ""), ("filter.lfs.required", "false"),
            ("commit.gpgSign", "false"), ("push.gpgSign", "false"), ("log.showSignature", "false"),
            ("log.follow", "false"), ("color.ui", "false"), ("i18n.logOutputEncoding", "UTF-8"),
            ("gc.auto", "0"), ("maintenance.auto", "false"), ("credential.interactive", "false"),
            ("user.name", "bbtg"), ("user.email", "bbtg@localhost"))
# Variables that would point git at other data than the copy's, change the identity, or start a prompt program.
_DROPPED_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES", "GIT_CONFIG",
                "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_ASKPASS", "SSH_ASKPASS", "GIT_EXTERNAL_DIFF",
                "GIT_PAGER", "GIT_EDITOR", "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_REPLACE_REF_BASE",
                "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_ALLOW_PROTOCOL", "GIT_ICASE_PATHSPECS", "GIT_GLOB_PATHSPECS",
                "GIT_NOGLOB_PATHSPECS", "GIT_DEFAULT_HASH", "GIT_QUARANTINE_PATH", "GIT_PROXY_COMMAND",
                "GIT_EXEC_PATH", "GIT_CURL_VERBOSE", "GIT_CURL_FTP_NO_EPSV")
# GIT_TRACE covers GIT_TRACE2* (trace2) as well; GIT_REDACT_COOKIES is kept.
_DROPPED_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_", "GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_TRACE", "GIT_TR2")
_VERSION = re.compile(r"^git version (\d+)\.(\d+)")
BRANCH = re.compile(r"^[A-Za-z0-9._/-]+$")
_NAME = r"[A-Za-z0-9_][A-Za-z0-9._-]*"            # a user or host name: never starts with "-"
_SSH_URL = re.compile(rf"^ssh://(?:{_NAME}@)?{_NAME}(?::[0-9]+)?/\S+$")
_HTTPS_URL = re.compile(rf"^https://{_NAME}(?::[0-9]+)?/\S+$")
_SCP = re.compile(rf"^{_NAME}@{_NAME}:\S+$")
_OID = re.compile(r"^[0-9a-f]{40,64}$")


class GitError(RuntimeError):
    """A git command failed or did not finish in time. Its text may quote git's stderr (the location is hidden)."""


class GitTimeout(GitError):
    """A git command was ended at its time limit, or was not started as the call's time had run out."""


class GitNotStarted(GitTimeout):
    """A git command was not started: the call's time had run out."""


def _kind_of(item_id: str) -> str:
    nodes = item_id.split("/")
    if len(nodes) == 2 and nodes[1] == "manifest.json":
        return "manifest"
    if len(nodes) == 2 and nodes[0] == "notes" and nodes[1].endswith(".json"):
        return "note"
    return "document"


def _tree_lines(text: str) -> list[tuple[str, str, str, str]]:
    """(mode, type, oid, path) of `ls-tree -z` output."""
    found = []
    for line in text.split("\0"):
        header, tab, path = line.partition("\t")
        fields = header.split(" ")
        if tab and len(fields) == 3:
            found.append((fields[0], fields[1], fields[2], path))
    return found


def _time_or_none(text: str) -> str | None:
    """The ISO 8601 time git printed, or None when it is not one (a commit whose author header git could not read)."""
    try:
        return text if datetime.fromisoformat(text).tzinfo is not None else None
    except ValueError:
        return None


class _TreeWatch:
    """Reads `ls-tree -r -z` output as it arrives and tells when the listing cannot be complete."""

    def __init__(self) -> None:
        self.entries = 0
        self.at = 0

    def __call__(self, out: bytearray) -> str | None:
        while True:
            end = out.find(b"\0", self.at)
            if end < 0:
                return None
            entry = bytes(out[self.at:end])
            self.at = end + 1
            self.entries += 1
            if self.entries > WALK_MAX_FILES:
                return f"the store holds more than {WALK_MAX_FILES} files; a listing of it cannot be complete"
            if entry.partition(b"\t")[2].count(b"/") > WALK_MAX_DEPTH:
                return (f"the store is nested deeper than {WALK_MAX_DEPTH} folders; a listing of it cannot be "
                        "complete")


class GitRepoAdapter:
    kind: ClassVar[str] = "git_repo"
    versions: ClassVar[tuple[str, ...]] = ("-",)
    writable: ClassVar[bool] = True
    shared: ClassVar[bool] = True
    secret_options: ClassVar[tuple[str, ...]] = ("location",)
    config_schema: ClassVar[dict] = {"type": "object", "additionalProperties": False, "required": ["location"],
                                     "properties": {"location": {"type": "string"}, "branch": {"type": "string"}}}
    adapter_version: ClassVar[str] = "1"

    def __init__(self, config: StoreConfig, runtime: StoreRuntime, *, git_timeout_s: float | None = None,
                 deadline_s: float | None = None, sleep: Callable[[float], None] = time.sleep,
                 random=random_module, before_push: Callable[[], None] | None = None,
                 listing_bytes: int | None = None) -> None:
        self._name = config.name
        self._location = config.options["location"]
        self._branch = config.options.get("branch", "main")
        self._runtime = runtime
        own = {config.options.get(key) for key in getattr(self, "env_options", ("token_env",))}
        self._secrets_of_others = set(runtime.secret_env_names) - own   # names of environment variables
        self._git_timeout_s = git_timeout_s
        self._deadline_s = deadline_s
        self._sleep = sleep
        self._random = random
        self._before_push = before_push   # a test's hook point: called right before each push
        self._listing_bytes = listing_bytes if listing_bytes is not None else LISTING_BYTES
        self._version_checked = False
        self._context = Path(runtime.state_dir) / "context"
        self._copy = self._context / config.name
        self._ref = f"refs/remotes/origin/{self._branch}"
        self._env: dict[str, str] | None = None

    # --- policy ------------------------------------------------------------------------------------------------------

    @classmethod
    def check_config(cls, options: dict) -> None:
        """The messages name the option and the rule, never the value (a load error is shown to the agent)."""
        location = options.get("location")
        rule = ("location: must be ssh://[user@]host/path, user@host:path, https://host/path (no user name or "
                "token in it) or an absolute host path")
        if not isinstance(location, str) or not location or location.startswith(("-", "~")):
            raise ValueError(rule)
        if any(ord(char) < 32 or ord(char) == 127 for char in location):
            raise ValueError("location: must not hold control characters")
        if location.startswith("/"):
            pass   # a host path: the policy walks and checks it (not in the working folder, mounts, protected places)
        elif location.startswith("https://"):
            if "@" in location.split("/", 3)[2]:
                raise ValueError("location: an https address must not carry a user name, password or token "
                                 "(the host's git credentials are used)")
            if not _HTTPS_URL.match(location):
                raise ValueError(rule)
        elif location.startswith("ssh://"):
            if not _SSH_URL.match(location):
                raise ValueError(rule)
        elif "::" in location or "://" in location or not _SCP.match(location):
            raise ValueError(rule)   # ext::, fd::, file://, http://, git://, relative paths
        branch = options.get("branch", "main")
        if (not isinstance(branch, str) or not BRANCH.match(branch) or branch.startswith("-") or ".." in branch):
            raise ValueError(f"branch: must match {BRANCH.pattern}, not start with '-' and hold no '..'")

    @classmethod
    def detect(cls, config: StoreConfig, runtime: StoreRuntime) -> bool:
        return True

    def describe(self) -> StoreDescription:
        write_formats = [{"kind": kind, "name": formats.CURRENT[kind][0], "version": formats.CURRENT[kind][1]}
                         for kind in formats.AGENT_KINDS]
        return StoreDescription(
            item_kinds=["manifest", "note", "document"],
            query_help="질의는 저장소 안의 경로에 거는 glob이다 (예: notes/*.json, **/manifest.json). *는 한 폴더 안에서만 "
                       "맞고, **는 폴더를 넘어 맞는다. 비우면 모두.",
            write_formats=write_formats)

    # --- running git -------------------------------------------------------------------------------------------------

    def _hide(self, text: str) -> str:
        for value in sorted({self._location, os.path.realpath(self._location)}, key=len, reverse=True):
            if value and value != "/":
                text = text.replace(value, "***")
        return text

    def _git_env(self, deadline: float | None = None) -> dict[str, str]:
        """The user's environment without what would redirect git and without the tokens of the other stores (a hook of a
        repository on this computer gets it too), plus the user's ssh command with BatchMode added,
        never replaced (GIT_SSH_COMMAND, else a set GIT_SSH left alone, else core.sshCommand, else ssh)."""
        if self._env is None:
            env = {key: value for key, value in os.environ.items()
                   if key not in _DROPPED_ENV and not key.startswith(_DROPPED_PREFIXES)
                   and key not in self._secrets_of_others}
            env.update(GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1", GIT_LITERAL_PATHSPECS="1",
                       GIT_ATTR_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1", GIT_CEILING_DIRECTORIES=str(self._context),
                       LC_ALL="C")   # git's messages untranslated: a missing branch is told from them
            if env.get("GIT_SSH_COMMAND"):
                env["GIT_SSH_COMMAND"] = f"{env['GIT_SSH_COMMAND']} -o BatchMode=yes"
            elif not env.get("GIT_SSH"):
                env["GIT_SSH_COMMAND"] = f"{self._ssh_command(env, deadline)} -o BatchMode=yes"
            self._env = env
        return self._env

    def _ssh_command(self, env: dict[str, str], deadline: float | None) -> str:
        """core.sshCommand of the user's global, else system, configuration: read from files only, no repository."""
        for scope in ("--global", "--system"):
            found = self._spawn(["git", "config", scope, "--get", "core.sshCommand"], cwd=Path("/"), env=env,
                                timeout=self._limit(deadline, "git config"), what="git config")
            if found.returncode == 0 and found.stdout.strip():
                return found.stdout.decode("utf-8", "replace").strip()
        return "ssh"

    def _check_version(self, deadline: float) -> None:
        """Once per instance: git is at least MIN_GIT, else a clear GitError (nothing else is run)."""
        if self._version_checked:
            return
        env = self._git_env(deadline)
        found = self._spawn(["git", "--version"], cwd=Path("/"), env=env,
                            timeout=self._limit(deadline, "git --version"), limit=_LOOKUP_BYTES, what="git --version")
        text = found.stdout.decode("utf-8", "replace").strip()
        match = _VERSION.match(text)
        need = ".".join(map(str, MIN_GIT))
        if match is None:
            raise GitError(f"the version of git on this host could not be told; git {need} or later is needed")
        if (int(match.group(1)), int(match.group(2))) < MIN_GIT:
            raise GitError(f"git {need} or later is needed; this host has {match.group(1)}.{match.group(2)}")
        self._version_checked = True

    def _deadline(self) -> float:
        return time.monotonic() + (self._deadline_s if self._deadline_s is not None else WRITE_DEADLINE_S)

    def _limit(self, deadline: float | None, what: str = "git") -> float:
        limit = self._git_timeout_s if self._git_timeout_s is not None else GIT_TIMEOUT_S
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise GitNotStarted(f"the time for this call ran out before {what}")
            limit = min(limit, left)
        return limit

    def _spawn(self, argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float, stdin: bytes | None = None,
               limit: int | None = None, watch: Callable[[bytearray], str | None] | None = None,
               what: str = "git") -> subprocess.CompletedProcess:
        """Runs one process in a group of its own. With `limit`, stdout is read as it arrives up to that many bytes
        and the group is ended there; the result's `cut` tells whether that happened, and each caller decides what a
        cut means. `watch` sees stdout as it grows; a text it returns ends the group and is raised as ValueError. On
        timeout the group is ended and GitTimeout raised."""
        try:
            process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE if stdin is not None else
                                       subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True)
        except OSError as failure:   # e.g. the copy vanished between the check and the start
            raise GitError(f"git could not be started: {type(failure).__name__}") from None
        try:
            cut = False
            if limit is None:
                out, err = process.communicate(stdin, timeout=timeout)
            else:
                out, err, cut = self._read_limited(process, timeout, limit, watch)
        except subprocess.TimeoutExpired:
            procgroup.end_group(process)
            self._drain(process)
            raise GitTimeout(f"{what} did not finish within {timeout:.3g} s and was ended") from None
        except BaseException:
            procgroup.end_group(process)
            self._drain(process)
            raise
        # a process ended by us once `limit` bytes were read did what was asked of it, as far as it went
        done = subprocess.CompletedProcess(argv, 0 if cut else process.returncode, out, err)
        done.cut = cut
        return done

    @staticmethod
    def _read_limited(process: subprocess.Popen, timeout: float, limit: int,
                      watch: Callable[[bytearray], str | None] | None) -> tuple[bytes, bytes, bool]:
        end = time.monotonic() + timeout
        out, err = bytearray(), bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, out)
            selector.register(process.stderr, selectors.EVENT_READ, err)
            while selector.get_map():
                left = end - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(process.args, timeout)
                for key, _ in selector.select(left):
                    chunk = os.read(key.fd, 1 << 16)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    key.data.extend(chunk)
                    problem = watch(out) if watch is not None and key.data is out else None
                    if problem:
                        procgroup.end_group(process)
                        GitRepoAdapter._drain(process)
                        raise ValueError(problem)
                    if key.data is out and len(out) >= limit:   # enough: the rest is never read
                        procgroup.end_group(process)
                        GitRepoAdapter._drain(process)
                        return bytes(out[:limit]), bytes(err), True
                    del err[:-_ERROR_CHARS * 4]
        try:
            process.wait(max(0.1, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired(process.args, timeout) from None
        return bytes(out), bytes(err), False

    @staticmethod
    def _drain(process: subprocess.Popen) -> None:
        for stream in (process.stdout, process.stderr, process.stdin):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def _check_copy(self, git_dir: Path) -> None:
        """The copy is a real folder (not a link) with git data in it; otherwise nothing is run."""
        try:
            folder = os.lstat(git_dir)
            head = os.lstat(git_dir / "HEAD")
        except OSError:
            raise GitError("the run's copy of the store is missing or emptied (was the run's state removed?); "
                           "nothing was run") from None
        if not stat.S_ISDIR(folder.st_mode) or not stat.S_ISREG(head.st_mode):
            raise GitError("the run's copy of the store is not a folder holding git data; nothing was run")

    def _run(self, git_dir: Path, *args: str, deadline: float | None, check: bool = True, stdin: bytes | None = None,
             limit: int | None = None, watch: Callable[[bytearray], str | None] | None = None,
             env: dict[str, str] | None = None, cwd: Path | None = None,
             checked: bool = True) -> subprocess.CompletedProcess:
        """git with --git-dir=<git_dir>, inside it; `checked` first checks that it holds git data."""
        if checked:
            self._check_copy(git_dir)
        flags = [part for key, value in SETTINGS for part in ("-c", f"{key}={value}")]
        argv = ["git", "--no-pager", f"--git-dir={git_dir}", *flags, *args]
        env = env or self._git_env(deadline)
        timeout = self._limit(deadline, f"git {args[0]}")
        done = self._spawn(argv, cwd=cwd or git_dir, env=env, timeout=timeout, stdin=stdin,
                           limit=limit, watch=watch, what=f"git {args[0]}")
        if check and done.returncode != 0:
            raise GitError(f"git {args[0]} failed: {self._stderr(done)}")
        return done

    def _stderr(self, done: subprocess.CompletedProcess) -> str:
        return self._hide(done.stderr.decode("utf-8", "replace").strip())[-_ERROR_CHARS:]

    def _git(self, *args: str, deadline: float | None, **options) -> subprocess.CompletedProcess:
        return self._run(self._copy, *args, deadline=deadline, **options)

    def _lookup(self, *args: str, deadline: float | None) -> tuple[str, bool]:
        """(output, whether it was cut) of a single-entry lookup, read up to _LOOKUP_BYTES: a crafted tree may name one
        path millions of times."""
        done = self._git(*args, deadline=deadline, limit=_LOOKUP_BYTES)
        return done.stdout.decode("utf-8", "surrogateescape"), done.cut

    def _listing(self, *args: str, deadline: float, watch: Callable[[bytearray], str | None] | None = None) -> str:
        """Output of a command a listing is made from, never cut: past the listing byte limit it is an error."""
        done = self._git(*args, deadline=deadline, limit=self._listing_bytes, watch=watch)
        if done.cut:
            raise ValueError(f"the store's listing is larger than {self._listing_bytes} bytes; it cannot be complete")
        return done.stdout.decode("utf-8", "surrogateescape")

    # --- the copy ----------------------------------------------------------------------------------------------------

    def _first_path(self) -> Path:
        return self._context / f"{self._name}.first"

    def _ensure_copy(self, deadline: float) -> None:
        self._check_version(deadline)
        if os.path.lexists(self._copy):
            self._check_copy(self._copy)
            return
        self._limit(deadline, "the copy was made")
        with store_lock(self._runtime.state_dir, f"{self._name}.clone", wait_s=deadline - time.monotonic()):
            if os.path.lexists(self._copy):
                self._check_copy(self._copy)
                return
            self._make_copy(deadline)

    def _make_copy(self, deadline: float) -> None:
        self._context.mkdir(parents=True, exist_ok=True)
        temporary = self._context / f"{self._name}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
        try:
            first = None
            for object_format in ("sha1", "sha256"):   # the remote's: a sha256 default of the user's plays no part
                self._run(temporary, "init", "-q", "--bare", "--template=", f"--object-format={object_format}",
                          deadline=deadline, cwd=self._context, checked=False)
                for key, value in (*SETTINGS, ("remote.origin.url", self._location)):
                    self._run(temporary, "config", "--local", key, value, deadline=deadline)
                try:
                    first = self._fetch(temporary, deadline)
                except GitError as failure:
                    if object_format != "sha1" or "mismatched algorithms" not in str(failure):
                        raise
                    shutil.rmtree(temporary)
                    continue
                if first is None and object_format == "sha1" and self._remote_format(temporary,
                                                                                      deadline) == "sha256":
                    shutil.rmtree(temporary)   # a sha256 remote without the branch: the fetch does not tell
                    continue
                first = first or ""
                break
            if not self._first_path().exists():
                self._first_path().write_text(first, encoding="utf-8")
            os.rename(temporary, self._copy)
        finally:
            if os.path.lexists(temporary):
                shutil.rmtree(temporary, ignore_errors=True)

    def _remote_format(self, git_dir: Path, deadline: float) -> str | None:
        """The object format of a remote that does not have the branch, None if it cannot be told. Any ref it has tells
        it by the length of its object id. With no refs at all, a bare clone of an empty repository takes the remote's format (git 2.45 tells it over both protocols); it holds
        no objects and is removed at once."""
        refs = self._run(git_dir, "ls-remote", "--", "origin", deadline=deadline, limit=128, check=False)
        if refs.stdout:
            return {40: "sha1", 64: "sha256"}.get(len(refs.stdout.split(maxsplit=1)[0]))
        if refs.returncode != 0:
            return None
        probe = self._context / f"{self._name}.tmp-probe-{os.getpid()}-{secrets.token_hex(4)}"
        flags = [part for key, value in (*SETTINGS, ("init.defaultObjectFormat", "sha1"))
                 for part in ("-c", f"{key}={value}")]
        try:
            cloned = self._spawn(["git", "--no-pager", *flags, "clone", "-q", "--bare", "--template=", "--no-tags",
                                  "--no-hardlinks", "--", self._location, str(probe)], cwd=self._context,
                                 env=self._git_env(deadline), timeout=self._limit(deadline, "git clone"),
                                 what="git clone")
            if cloned.returncode != 0:
                return None
            found = self._run(probe, "rev-parse", "--show-object-format", deadline=deadline, check=False)
            return found.stdout.decode("ascii", "replace").strip() or None
        finally:
            shutil.rmtree(probe, ignore_errors=True)

    def _fetch(self, git_dir: Path, deadline: float) -> str | None:
        """Fetches the one branch into refs/remotes/origin/<branch>; its head commit, or None if it does not exist
        (the remote-tracking ref is then removed)."""
        fetched = self._run(git_dir, "fetch", "-q", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                            "--", "origin", f"+refs/heads/{self._branch}:{self._ref}", deadline=deadline, check=False)
        if fetched.returncode != 0:
            if "couldn't find remote ref" not in fetched.stderr.decode("utf-8", "replace"):
                raise GitError(f"git fetch failed: {self._stderr(fetched)}")
            self._run(git_dir, "update-ref", "-d", self._ref, deadline=deadline)
            return None
        return self._head(git_dir, deadline)

    def _head(self, git_dir: Path, deadline: float) -> str | None:
        found = self._run(git_dir, "rev-parse", "--verify", "-q", f"{self._ref}^{{commit}}", deadline=deadline,
                          check=False)
        head = found.stdout.decode("ascii", "replace").strip()
        return head if found.returncode == 0 and _OID.match(head) else None

    # --- reading objects ---------------------------------------------------------------------------------------------

    def _ls(self, commit: str, path: str, deadline: float) -> tuple[str, str, str] | None:
        text, cut = self._lookup("ls-tree", "-z", commit, "--", path, deadline=deadline)
        if cut:
            text = text[:text.rfind("\0") + 1]   # only whole entries
        for mode, kind, oid, found in _tree_lines(text):
            if found == path:
                return mode, kind, oid
        return None

    def _entry(self, item_id: str, commit: str, deadline: float) -> str | None:
        found = self._file(item_id, commit, deadline)
        return None if found is None else found[1]

    def _file(self, item_id: str, commit: str, deadline: float) -> tuple[str, str] | None:
        """(mode, blob id) of the item in that commit, None if it is not there. Refuses (PermissionError,
        IsADirectoryError, NotADirectoryError) an item, or a folder on its way, that is a committed link, a submodule,
        a folder or a file."""
        found = self._ls(commit, item_id, deadline)
        if found is not None:
            mode, kind, oid = found
            if mode in _REGULAR_MODES and kind == "blob":
                return mode, oid
            if mode == "120000":
                raise PermissionError(f"the item {item_id!r} is a committed link, not a file; it is not followed")
            if mode == "160000":
                raise PermissionError(f"the item {item_id!r} is a submodule, not a file; it is not followed")
            if kind == "tree":
                raise IsADirectoryError(f"{item_id!r} is a folder in the store, not an item")
            raise PermissionError(f"the item {item_id!r} is not a regular file (mode {mode})")
        nodes = item_id.split("/")
        for count in range(1, len(nodes)):
            prefix = "/".join(nodes[:count])
            found = self._ls(commit, prefix, deadline)
            if found is None:
                return None
            mode, kind, _ = found
            if kind == "tree":
                continue
            if mode == "120000":
                raise PermissionError(f"the folder {prefix!r} on the way to {item_id!r} is a committed link; "
                                      "it is not followed")
            if mode == "160000":
                raise PermissionError(f"the folder {prefix!r} on the way to {item_id!r} is a submodule; "
                                      "it is not followed")
            raise NotADirectoryError(f"{prefix!r} on the way to {item_id!r} is a file, not a folder")
        return None

    def _last_change(self, commit: str, item_id: str, deadline: float) -> tuple[str | None, str | None]:
        found, cut = self._lookup("log", "-1", "--no-renames", "--format=%aI%x00%an", commit, "--", item_id,
                                  deadline=deadline)
        written_at, _, author = found.rstrip("\n").partition("\0")
        written_at = _time_or_none(written_at)
        if cut:
            author = ""   # a name longer than a lookup reads is not shown cut
        return (author or None, written_at) if written_at else (None, None)

    def _last_changes(self, commit: str, deadline: float) -> dict[str, tuple[str | None, str | None]]:
        """{path: (author, time)} of the newest commit that touched each path, among the newest LOG_COMMITS. One pass;
        commits are marked by \\x01 and fields split by NUL, which no author name or listed id holds. The log is only
        metadata: past the listing byte limit it is cut (the group ended), the last, incomplete commit is dropped, and
        paths not seen keep no author or time."""
        done = self._git("log", "-z", "--no-renames", "--format=%x01%H%x00%aI%x00%an", "--name-only",
                         f"-n{LOG_COMMITS}", commit, "--", deadline=deadline, limit=self._listing_bytes)
        text = done.stdout.decode("utf-8", "surrogateescape")
        if done.cut:
            text = text[:max(text.rfind("\x01"), 0)]
        found: dict[str, tuple[str | None, str | None]] = {}
        tokens = text.split("\0")
        index = 0
        current: tuple[str, str] | None = None
        while index < len(tokens):
            token = tokens[index]
            if token.startswith("\x01") and index + 2 < len(tokens):
                written_at = _time_or_none(tokens[index + 1])
                current = (tokens[index + 2] or None, written_at) if written_at else (None, None)
                index += 3
                continue
            name = token[1:] if token.startswith("\n") else token
            if name and current is not None and name not in found:
                found[name] = current
            index += 1
        return found

    def _item(self, commit: str, item_id: str, oid: str, deadline: float) -> Item:
        data = self._git("cat-file", "blob", oid, deadline=deadline, limit=_READ_BYTES).stdout
        author, written_at = self._last_change(commit, item_id, deadline)
        return Item(id=item_id, kind=_kind_of(item_id), title=None, author=author, written_at=written_at,
                    revision=oid, raw=data.decode("utf-8", errors="replace"))

    # --- the adapter's promise ---------------------------------------------------------------------------------------

    def list(self, query: str | None) -> list[ItemSummary]:
        if query:
            check_query(query)
        deadline = self._deadline()
        self._ensure_copy(deadline)
        head = self._head(self._copy, deadline)
        if head is None:
            return []
        ids: dict[str, None] = {}   # a crafted tree may name a path twice
        tree = self._listing("ls-tree", "-r", "-z", "--full-tree", head, deadline=deadline, watch=_TreeWatch())
        for mode, kind, _, path in _tree_lines(tree):
            if mode not in _REGULAR_MODES or kind != "blob" or _TEMPORARY.match(path.rsplit("/", 1)[-1]):
                continue   # committed links, submodules, and the names the folder walk leaves out
            try:
                check_item_id(path)
                path.encode("utf-8")
            except (ValueError, UnicodeEncodeError):
                continue   # read would refuse it (or no tool could name it), so it is not an item
            if not query or glob_matches(query, path):
                ids[path] = None
        changes = self._last_changes(head, deadline) if ids else {}
        summaries = []
        for item_id in sorted(ids):
            author, written_at = changes.get(item_id, (None, None))
            summaries.append(ItemSummary(id=item_id, kind=_kind_of(item_id), title=None, author=author,
                                         written_at=written_at))
        return summaries

    def read(self, item_id: str) -> Item:
        check_item_id(item_id)
        deadline = self._deadline()
        self._ensure_copy(deadline)
        head = self._head(self._copy, deadline)
        oid = None if head is None else self._entry(item_id, head, deadline)
        if oid is None:
            raise FileNotFoundError(item_id)
        return self._item(head, item_id, oid, deadline)

    def baseline(self, item_id: str) -> str | None:
        check_item_id(item_id)
        deadline = self._deadline()
        self._ensure_copy(deadline)
        first = self._first_path().read_text(encoding="utf-8").strip()
        if not first:
            return "absent"   # the branch did not exist when the run first saw the store
        if not _OID.match(first):
            raise GitError("the record of what the run first saw is damaged")
        return self._entry(item_id, first, deadline) or "absent"

    def write(self, item_id: str, text: str, based_on: str | None) -> WriteResult:
        """Inside the store lock (the common layer's). One attempt: fetch, compare the item with based_on, build a
        commit on the fetched head from objects, push it. A push that lost a race to another writer (the branch moved)
        starts the attempt over on the new head (the text is kept here), after a pause of uniform(0, min(8, 2^(n-1)))
        seconds before attempt n, for as long as the call's time minus the reserve for checking allows; an item changed
        meanwhile then becomes a conflict. A refusal with the branch unmoved is final at once. A rejected push whose
        commit the branch holds afterwards landed. Nothing is ever reset: the copy holds only objects and the
        remote-tracking ref."""
        check_item_id(item_id)
        deadline = self._deadline()
        reserve = min(VERIFY_RESERVE_S, (deadline - time.monotonic()) / 4)
        retries_end = deadline - reserve
        data = text.encode("utf-8")

        def failed(problem: str, retry_after_s: float | None = None) -> WriteResult:
            return WriteResult(written=False, id=item_id, error=f"the item was not written; {problem}",
                               retry_after_s=retry_after_s)

        def gave_up(lost: int, problem: str) -> WriteResult:
            return failed(f"the push lost a race to another writer {lost} time(s) and the time for this call ran out "
                          f"({problem}); nothing was written, and it can be written again", RETRY_AFTER_S)

        # The store lock (held by the common layer) is held across these retries: at most WRITE_DEADLINE_S (~180 s).
        # The retries themselves stop by retries_end = deadline - reserve (~165 s), the rest checks an unclear push.
        lost = 0
        problem = "no attempt was made"
        try:
            try:
                self._ensure_copy(deadline)
            except GitTimeout as failure:   # making the first copy only fetches: nothing was sent
                return failed(f"{failure}; the run's copy of the store could not be made in time, so nothing was "
                              "sent and nothing was written, and it can be written again", RETRY_AFTER_S)
            attempt = 0
            while True:
                attempt += 1
                if attempt > 1:
                    pause = self._random.uniform(0, min(PAUSE_CAP_S, 2 ** (attempt - 1)))
                    if time.monotonic() + pause >= retries_end:
                        return gave_up(lost, problem)
                    self._sleep(pause)
                try:
                    head = self._fetch(self._copy, deadline)
                    found = None if head is None else self._file(item_id, head, deadline)
                    mode, current = found if found is not None else ("100644", None)
                    if based_on is not None and (current is not None if based_on == "absent" else current != based_on):
                        return WriteResult(written=False, id=item_id, conflict=True,
                                           current=None if current is None else self._item(head, item_id, current,
                                                                                           deadline))
                    blob = self._git("hash-object", "-w", "--no-filters", "--stdin", stdin=data,
                                     deadline=deadline).stdout.decode("ascii").strip()
                    if current == blob:
                        return WriteResult(written=True, id=item_id, revision=blob)   # the same text: no commit
                    commit = self._commit(head, item_id, mode, blob, deadline)
                    if self._before_push is not None:
                        self._before_push()
                    outcome, problem = self._push(commit, retries_end)
                except GitNotStarted as failure:
                    # nothing was sent in this attempt (and any earlier push was refused): settled, not written
                    if lost:
                        return gave_up(lost, problem)
                    return failed(f"{failure}; nothing was sent, so nothing was written, and it can be written again",
                                  RETRY_AFTER_S)
                if outcome == "unclear":
                    landed = self._landed(commit, deadline)
                    after = f" (after losing a race to another writer {lost} time(s))" if lost else ""
                    if landed is None:
                        return failed(f"the write could not be confirmed: the push{after} did not finish and whether "
                                      f"the store took it could not be checked in time; read the item before writing "
                                      f"it again ({problem})", RETRY_AFTER_S)
                    if not landed:
                        return failed(f"the push{after} did not finish in the time it had and the store does not hold "
                                      f"it now ({problem}); it can be written again", RETRY_AFTER_S)
                    outcome = "pushed"
                if outcome == "pushed":
                    self._note_pushed(commit, head, deadline)
                    return WriteResult(written=True, id=item_id, revision=blob)
                # rejected: landed if the branch holds the commit after all; a race if it moved; else a refusal
                try:
                    moved = self._fetch(self._copy, deadline)
                    if moved is not None and moved != head and self._holds(commit, deadline):
                        return WriteResult(written=True, id=item_id, revision=blob)
                except GitError as failure:
                    return failed(f"the push was refused: {problem}; and the store could not be reached afterwards: "
                                  f"{failure}")
                if moved == head:
                    return failed(f"the push was refused: {problem}")
                lost += 1
        except GitError as failure:
            return failed(str(failure))

    def _holds(self, commit: str, deadline: float) -> bool:
        """Whether the fetched branch is the commit or has it as an ancestor."""
        return self._git("merge-base", "--is-ancestor", commit, self._ref, deadline=deadline,
                         check=False).returncode == 0

    def _commit(self, head: str | None, item_id: str, mode: str, blob: str, deadline: float) -> str:
        """A commit whose tree is the head's with the item set to the blob (its mode kept), its parent the head (none
        if unborn)."""
        index = self._copy / f"bbtg-index-{os.getpid()}-{secrets.token_hex(4)}"
        env = {**self._git_env(deadline), "GIT_INDEX_FILE": str(index)}
        try:
            self._git("read-tree", *((head,) if head else ("--empty",)), deadline=deadline, env=env)
            self._git("update-index", "--add", "--cacheinfo", mode, blob, item_id, deadline=deadline, env=env)
            tree = self._git("write-tree", deadline=deadline, env=env).stdout.decode("ascii").strip()
            parent = ("-p", head) if head else ()
            message = f"bbtg: write {item_id} (run {self._runtime.run_id})"
            return self._git("commit-tree", tree, *parent, "-m", message, deadline=deadline,
                             env=env).stdout.decode("ascii").strip()
        finally:
            for leftover in (index, index.with_name(index.name + ".lock")):
                try:
                    leftover.unlink()
                except FileNotFoundError:
                    pass

    def _push(self, commit: str, deadline: float) -> tuple[str, str]:
        """("pushed" | "rejected" | "unclear", the reason). Never a force push. A rejection is not told apart by its
        text (a lost race at the remote reads "failed to update ref", hosted remotes word it otherwise): the caller
        tells a race from a refusal by whether the branch moved."""
        target = f"refs/heads/{self._branch}"
        try:
            pushed = self._git("push", "--porcelain", "--no-verify", "origin", f"{commit}:{target}",
                               deadline=deadline, check=False)
        except GitNotStarted:
            raise   # nothing was sent
        except GitTimeout as failure:
            return "unclear", str(failure)
        status = None
        for line in pushed.stdout.decode("utf-8", "replace").splitlines():
            fields = line.split("\t")
            if len(fields) == 3 and fields[1].endswith(f":{target}") and len(fields[0]) == 1:
                status = (fields[0], fields[2])
        reason = self._hide(" ".join(filter(None, (status[1] if status else "",
                                                   self._stderr(pushed)))))[-_ERROR_CHARS:]
        if status is None:
            return "unclear", reason or f"git push ended with {pushed.returncode}"
        if pushed.returncode == 0 and status[0] in (" ", "*", "=", "+"):
            return "pushed", ""
        if status[0] == "!":
            return "rejected", reason
        return "unclear", reason

    def _note_pushed(self, commit: str, head: str | None, deadline: float) -> None:
        """The remote-tracking ref moves to the pushed commit, so later reads of this run see the write. Only from the
        head it was built on: a ref another session already moved on is left alone. A failure here (or no time left)
        changes nothing the store holds; the next write fetches again."""
        try:
            self._git("update-ref", self._ref, commit, head or "", deadline=deadline, check=False)
        except GitError:
            pass

    def _landed(self, commit: str, deadline: float) -> bool | None:
        """After a push whose outcome is unknown: whether the remote branch now holds the commit; None if that could
        not be checked (no time left, the fetch failed)."""
        try:
            if self._fetch(self._copy, deadline) is None:
                return False
            return self._holds(commit, deadline)
        except GitError:
            return None
