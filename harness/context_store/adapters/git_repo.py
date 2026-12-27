"""A git repository kept by several services together. The run works on a copy in its state folder,
state_dir/context/<store>/, made on the first touch and shared by every session of the run.

git runs on the host, so nothing agent-controlled may become an option or reach a shell: every call is an argument
list, ids are checked by paths.check_item_id first and come after `--`, pathspecs are literal (GIT_LITERAL_PATHSPECS),
and the settings that keep the repository's content from running on the host are passed with `-c` on every call (a
config planted in the copy cannot turn them off) and written into the copy. Each call has a time limit; past it its
whole process group is ended (evaluator/procgroup.end_group).

Locks: the common layer holds the store lock around read and write (and the baseline of a write); this class never
takes it. Making the copy takes a lock of its own, store_lock(state_dir, "<store>.clone"), which nothing else takes
and which is never held while waiting for the store lock, so the two cannot deadlock. The copy is cloned into
<store>.tmp-<pid>-<hex> and renamed into place: no half copy is ever seen.

What the run first saw: the head commit right after the clone, in state_dir/context/<store>.first (empty if the branch
did not exist). `revision` is always the git blob id of the item at the copy's HEAD."""
from __future__ import annotations

import os
import random as random_module
import re
import secrets
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable, ClassVar

from evaluator import procgroup
from harness import safe_fs
from harness.context_store import formats
from harness.context_store.adapter import Item, ItemSummary, StoreConfig, StoreDescription, StoreRuntime, WriteResult
from harness.context_store.adapters._files import check_query, glob_matches, walk_ids
from harness.context_store.limits import READ_LIMIT
from harness.context_store.locks import store_lock
from harness.context_store.paths import check_item_id

GIT_TIMEOUT_S = 60.0     # one git command
WRITE_DEADLINE_S = 180.0  # one write call, retries included
PUSH_RETRIES = 3
BACKOFF_S = (1, 2, 4)
_READ_BYTES = (READ_LIMIT + 1) * 4   # safe_fs counts bytes; a Korean character takes 3
_ERROR_CHARS = 1500
_REGULAR_MODES = ("100644", "100755")
SETTINGS = (("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false"), ("core.symlinks", "false"),
            ("protocol.allow", "never"), ("protocol.ssh.allow", "always"), ("protocol.https.allow", "always"),
            ("protocol.file.allow", "always"), ("user.name", "bbtg"), ("user.email", "bbtg@localhost"),
            # not in the brief: a host that signs commits would wait for a passphrase, and a detached background gc
            # would outlive the call's process group
            ("commit.gpgSign", "false"), ("gc.auto", "0"), ("maintenance.auto", "false"))
# Variables that would point git at another repository, index or configuration than the copy's.
_DROPPED_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES", "GIT_CONFIG_PARAMETERS",
                "GIT_CONFIG_COUNT", "GIT_EXTERNAL_DIFF", "GIT_PAGER", "GIT_EDITOR")
BRANCH = re.compile(r"^[A-Za-z0-9._/-]+$")
_NAME = r"[A-Za-z0-9_][A-Za-z0-9._-]*"            # a user or host name: never starts with "-"
_SSH_URL = re.compile(rf"^ssh://(?:{_NAME}@)?{_NAME}(?::[0-9]+)?/\S+$")
_HTTPS_URL = re.compile(rf"^https://{_NAME}(?::[0-9]+)?/\S+$")
_SCP = re.compile(rf"^{_NAME}@{_NAME}:\S+$")
_COMMIT = re.compile(r"^[0-9a-f]{40,64}$")


class GitError(RuntimeError):
    """A git command failed or did not finish in time. Its text may quote git's stderr (the location is hidden)."""


def _kind_of(item_id: str) -> str:
    nodes = item_id.split("/")
    if len(nodes) == 2 and nodes[1] == "manifest.json":
        return "manifest"
    if len(nodes) == 2 and nodes[0] == "notes" and nodes[1].endswith(".json"):
        return "note"
    return "document"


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
                 random=random_module) -> None:
        self._name = config.name
        self._location = config.options["location"]
        self._branch = config.options.get("branch", "main")
        self._runtime = runtime
        self._git_timeout_s = git_timeout_s
        self._deadline_s = deadline_s
        self._sleep = sleep
        self._random = random
        self._context = Path(runtime.state_dir) / "context"
        self._copy = self._context / config.name
        self._env: dict[str, str] | None = None
        self._ready = False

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

    def _base_env(self) -> dict[str, str]:
        env = {key: value for key, value in os.environ.items()
               if key not in _DROPPED_ENV and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_LITERAL_PATHSPECS="1")
        return env

    def _git_env(self) -> dict[str, str]:
        """The user's ssh command (GIT_SSH_COMMAND, else core.sshCommand, else ssh) with BatchMode added, never
        replaced: asking for a password or passphrase fails instead of waiting."""
        if self._env is None:
            env = self._base_env()
            ssh = os.environ.get("GIT_SSH_COMMAND")
            if not ssh:
                found = self._run(["config", "--get", "core.sshCommand"], cwd=Path("/"), env=env, check=False)
                ssh = found.stdout.strip() if found.returncode == 0 and found.stdout.strip() else "ssh"
            env["GIT_SSH_COMMAND"] = f"{ssh} -o BatchMode=yes"
            self._env = env
        return self._env

    def _timeout(self, deadline: float | None) -> float:
        limit = self._git_timeout_s if self._git_timeout_s is not None else GIT_TIMEOUT_S
        if deadline is not None:
            limit = min(limit, max(0.5, deadline - time.monotonic()))
        return limit

    def _run(self, args: list[str], *, cwd: Path, env: dict[str, str], check: bool = True, stdin: str | None = None,
             deadline: float | None = None) -> subprocess.CompletedProcess:
        flags = [part for key, value in SETTINGS for part in ("-c", f"{key}={value}")]
        argv = ["git", "--no-pager", *flags, *args]
        timeout = self._timeout(deadline)
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE if stdin is not None else
                                   subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True)
        try:
            out, err = process.communicate(None if stdin is None else stdin.encode("utf-8"), timeout=timeout)
        except subprocess.TimeoutExpired:
            procgroup.end_group(process)
            self._drain(process)
            raise GitError(f"git {args[0]} did not finish within {timeout:g} s and was ended") from None
        except BaseException:
            procgroup.end_group(process)
            self._drain(process)
            raise
        done = subprocess.CompletedProcess(argv, process.returncode, out.decode("utf-8", "replace"),
                                           err.decode("utf-8", "replace"))
        if check and done.returncode != 0:
            raise GitError(f"git {args[0]} failed: {self._hide(done.stderr.strip())[-_ERROR_CHARS:]}")
        return done

    @staticmethod
    def _drain(process: subprocess.Popen) -> None:
        try:
            process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            pass
        for stream in (process.stdout, process.stderr, process.stdin):
            if stream is not None:
                stream.close()

    def _git(self, *args: str, check: bool = True, stdin: str | None = None,
             deadline: float | None = None) -> subprocess.CompletedProcess:
        return self._run(list(args), cwd=self._copy, env=self._git_env(), check=check, stdin=stdin, deadline=deadline)

    # --- the copy ----------------------------------------------------------------------------------------------------

    def _first_path(self) -> Path:
        return self._context / f"{self._name}.first"

    def _remote_ref(self) -> str:
        return f"refs/remotes/origin/{self._branch}"

    def _has(self, ref: str) -> bool:
        return self._git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False).returncode == 0

    def _ensure_copy(self) -> None:
        if self._ready:
            return
        timeout = self._timeout(None)
        with store_lock(self._runtime.state_dir, f"{self._name}.clone", wait_s=3 * timeout + 30):
            if not (self._copy / ".git").is_dir():
                self._clone()
        self._ready = True

    def _clone(self) -> None:
        self._context.mkdir(parents=True, exist_ok=True)
        temporary = self._context / f"{self._name}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
        env = self._git_env()
        try:
            self._run(["clone", "-q", "--no-checkout", "--no-hardlinks", "--", self._location, str(temporary)], cwd=self._context,
                      env=env)
            for key, value in SETTINGS:
                self._run(["config", "--local", key, value], cwd=temporary, env=env)
            remote = self._run(["rev-parse", "--verify", "-q", f"{self._remote_ref()}^{{commit}}"], cwd=temporary,
                               env=env, check=False)
            if remote.returncode == 0:
                self._run(["checkout", "-q", "-B", self._branch, self._remote_ref()], cwd=temporary, env=env)
                first = remote.stdout.strip()
            else:   # the branch does not exist yet: the first write makes it
                self._run(["symbolic-ref", "HEAD", f"refs/heads/{self._branch}"], cwd=temporary, env=env)
                first = ""
            if not self._first_path().exists():
                self._first_path().write_text(first, encoding="utf-8")
            os.rename(temporary, self._copy)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary, ignore_errors=True)

    def _reset(self, deadline: float | None = None) -> None:
        """The copy as the remote branch was at the last fetch, with nothing else in it."""
        if self._has(self._remote_ref()):
            self._git("reset", "-q", "--hard", self._remote_ref(), deadline=deadline)
        else:
            self._git("symbolic-ref", "HEAD", f"refs/heads/{self._branch}", deadline=deadline)
            if self._has("HEAD"):
                self._git("update-ref", "-d", f"refs/heads/{self._branch}", deadline=deadline)
            self._git("read-tree", "--empty", deadline=deadline)
        self._git("clean", "-q", "-ffdx", deadline=deadline)

    def _entry(self, item_id: str, commit: str = "HEAD") -> str | None:
        """The blob id of the item in that commit, None if it is not there. PermissionError if the item, or a folder on
        its way, is a committed link, a submodule or a file."""
        if commit == "HEAD" and not self._has("HEAD"):
            return None
        listed = self._git("ls-tree", "-z", commit, "--", item_id).stdout.split("\0")
        for line in listed:
            if not line:
                continue
            header, _, path = line.partition("\t")
            mode, _, oid = header.split(" ")
            if path != item_id:
                continue
            if mode not in _REGULAR_MODES:
                raise PermissionError(f"the item {item_id!r} is a committed link or submodule, not a file; "
                                      "it is not followed")
            return oid
        nodes = item_id.split("/")
        if len(nodes) > 1:
            asked = "".join(f"{commit}:{'/'.join(nodes[:count])}\n" for count in range(1, len(nodes)))
            for line in self._git("cat-file", "--batch-check", stdin=asked).stdout.splitlines():
                if line.endswith(" missing"):
                    break
                if line.split(" ")[1] != "tree":
                    raise PermissionError(f"a folder on the way to {item_id!r} is a committed link or a file; "
                                          "it is not followed")
        return None

    def _last_change(self, item_id: str) -> tuple[str | None, str | None]:
        found = self._git("log", "-1", "--format=%an%x00%aI", "HEAD", "--", item_id).stdout.strip()
        author, _, written_at = found.partition("\0")
        return (author or None, written_at or None)

    def _last_changes(self) -> dict[str, tuple[str, str]]:
        """{path: (author, time)} of the last commit that touched each path, from one pass over the history."""
        found: dict[str, tuple[str, str]] = {}
        text = self._git("log", "--no-renames", "-z", "--format=%x1e%an%x1f%aI", "--name-only", "HEAD", "--").stdout
        for chunk in text.split("\x1e")[1:]:
            header, _, names = chunk.partition("\0")
            author, _, written_at = header.partition("\x1f")
            for name in names.lstrip("\n").split("\0"):
                if name and name not in found:
                    found[name] = (author, written_at.strip())
        return found

    def _item(self, item_id: str, oid: str) -> Item:
        raw = safe_fs.read_text(self._copy, item_id, _READ_BYTES)
        author, written_at = self._last_change(item_id)
        return Item(id=item_id, kind=_kind_of(item_id), title=None, author=author, written_at=written_at,
                    revision=oid, raw=raw)

    # --- the adapter's promise ---------------------------------------------------------------------------------------

    def list(self, query: str | None) -> list[ItemSummary]:
        if query:
            check_query(query)
        self._ensure_copy()
        if not self._has("HEAD"):
            return []
        regular = set()
        for line in self._git("ls-tree", "-r", "-z", "--full-tree", "HEAD").stdout.split("\0"):
            header, _, path = line.partition("\t")
            if header.split(" ")[0] in _REGULAR_MODES:
                regular.add(path)   # committed links and submodules are left out
        base = safe_fs._open_dir(self._copy, [], create=False)
        try:
            ids = sorted(walk_ids(base, ""))
        finally:
            os.close(base)
        changes = self._last_changes()
        summaries = []
        for item_id in ids:
            if item_id not in regular or (query and not glob_matches(query, item_id)):
                continue
            author, written_at = changes.get(item_id, (None, None))
            summaries.append(ItemSummary(id=item_id, kind=_kind_of(item_id), title=None, author=author,
                                         written_at=written_at))
        return summaries

    def read(self, item_id: str) -> Item:
        check_item_id(item_id)
        self._ensure_copy()
        oid = self._entry(item_id)
        if oid is None:
            raise FileNotFoundError(item_id)
        return self._item(item_id, oid)

    def baseline(self, item_id: str) -> str | None:
        check_item_id(item_id)
        self._ensure_copy()
        first = self._first_path().read_text(encoding="utf-8").strip()
        if not first:
            return "absent"   # the branch did not exist when the run first saw the store
        if not _COMMIT.match(first):
            raise GitError("the record of what the run first saw is damaged")
        return self._entry(item_id, first) or "absent"

    def write(self, item_id: str, text: str, based_on: str | None) -> WriteResult:
        """Inside the store lock (the common layer's). One attempt: fetch, reset to the remote, compare with based_on,
        write, commit, push. A refused push starts the attempt over on the new remote head (the text is kept here);
        an item changed meanwhile then becomes a conflict. Whatever ends the call, the copy is left as the remote."""
        check_item_id(item_id)
        deadline = time.monotonic() + (self._deadline_s if self._deadline_s is not None else WRITE_DEADLINE_S)
        self._ensure_copy()
        problem = "no attempt was made"
        in_sync = False
        try:
            for attempt in range(PUSH_RETRIES + 1):
                if attempt:
                    pause = BACKOFF_S[attempt - 1] * (1 + self._random.uniform(0, 0.5))
                    if time.monotonic() + pause >= deadline:
                        problem = f"the time for this call ran out after {attempt} refused push(es): {problem}"
                        break
                    self._sleep(pause)
                elif time.monotonic() >= deadline:
                    break
                in_sync = False
                self._git("fetch", "-q", "--prune", "origin", deadline=deadline)
                self._reset(deadline)
                in_sync = True
                current = self._entry(item_id)
                if based_on is not None and (current is not None if based_on == "absent" else current != based_on):
                    return WriteResult(written=False, id=item_id, conflict=True,
                                       current=None if current is None else self._item(item_id, current))
                in_sync = False
                safe_fs.replace_text(self._copy, item_id, text)
                self._git("add", "--", item_id, deadline=deadline)
                self._git("commit", "-q", "--no-verify", "-m", f"bbtg: write {item_id} (run {self._runtime.run_id})",
                          deadline=deadline)
                pushed = self._git("push", "-q", "--no-verify", "origin", "--", f"HEAD:refs/heads/{self._branch}",
                                   check=False, deadline=deadline)
                if pushed.returncode == 0:
                    in_sync = True
                    return WriteResult(written=True, id=item_id, revision=self._entry(item_id))
                problem = f"the push was refused: {self._hide(pushed.stderr.strip())[-_ERROR_CHARS:]}"
            return WriteResult(written=False, id=item_id, error=f"the item was not written; {problem}")
        except GitError as failure:
            return WriteResult(written=False, id=item_id, error=f"the item was not written; {failure}")
        finally:
            if not in_sync:
                try:
                    self._reset()
                except GitError:
                    pass   # the next write fetches and resets again before it compares
