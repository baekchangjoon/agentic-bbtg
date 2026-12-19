"""ACP runner: an agent over the Agent Client Protocol (JSON-RPC on stdio).

Ported from the 0단계 PoC ``acp_probe.py`` (``AcpClient``). Spec '연결 방식:
ACP' and '가드레일 다섯 겹' 3: the agent only reads the snapshot and answers
JSON; the orchestrator never relies on the runtime's own settings.

* **Messages.** ``initialize`` (the client offers no ``fs`` and no
  ``terminal``), then per prompt a new ``session/new`` with ``cwd`` = the
  request's snapshot (real path) and one ``session/prompt``. ``session/update``
  carries the answer text (``agent_message_chunk``) and tool calls (read
  counting). ``session/cancel`` stops a turn. ``_kiro.dev/metadata`` carries
  kiro's credits in ``meteringUsage``.
* **Permissions** (:class:`PermissionPolicy`, deny by default, judged on the
  shape of the whole request). Only a tool call of kind ``read`` is allowed,
  once (``allow_once``; never ``allow_always``), and only when its
  ``locations`` and ``rawInput`` hold nothing but known keys
  (:data:`PATH_KEYS`, whole-number keys :data:`NUMBER_KEYS`, ``mode`` in
  :data:`READ_MODES`, and kiro's ``operations`` list of the same) and every
  path resolves inside the snapshot. Any other key (``command``, ``cwd``,
  ``pattern``, an unknown path key), a string where a number belongs, a glob,
  ``~``, ``$``, ``%``, a backslash or a drive letter is rejected. A relative
  path is resolved against the snapshot, and only when the session's ``cwd``
  is the snapshot; the runner always opens the session there. Writes,
  commands, fetches and unknown kinds are rejected. The agent's calls to client
  methods (``fs/*``, ``terminal/*``, anything else) get JSON-RPC error -32601.
  Every refusal is guardrail-block material: it goes to ``on_block`` (called
  in the thread that runs :meth:`AcpRunner.prompt`) and to the turn's
  ``denied_requests``. If ``on_block`` raises, the turn is cancelled and
  :class:`RunnerError` is raised (records fail closed).
* **Tools run without asking** (:func:`unasked_tool_problem`). A runtime may
  run some tools without ``session/request_permission`` (kiro-cli 2.37.1 runs
  its ``read`` and ``search`` tools so). They cannot be refused (the container
  is the defence there), so they are judged from the session updates: a read
  whose ``locations``/``rawInput`` fail the strict read shape of a permission
  request (unknown key or mode, ``image_paths``, ``uri``, ``directory``...;
  only a text ``summary`` is allowed beside it), whose paths lie outside the
  snapshot, or which shows none; a search whose ``rawInput`` is not shown,
  holds a key other than :data:`SEARCH_KEYS`, whose ``path`` (the session's
  ``cwd`` when left out) or a ``locations`` path lies outside, or whose
  ``include`` glob is rooted (``/``, ``~`` or a drive at its start or after
  ``{ , ( | @ ! +``) or holds ``..``; and any other kind (edit, execute,
  fetch, delete, move, think, other, unknown or no kind) run without asking at
  all. A call counts as run without asking when no permission request settled
  it, or when a later update shows another kind or input than its permission
  request did. It is judged on every revision of its kind and input once any
  update shows it ran (any status but ``pending``, ``failed`` included, or
  output with no status), whole at a final status, and whole at the end of the
  turn whatever status it reached; a reused call id is judged again. A tool
  update with no usable ``toolCallId`` is recorded too. Each is
  guardrail-block material and drops the turn (fail closed).
* **Snapshot required.** Every prompt is judged against a snapshot: the
  runner's fixed ``policy`` or the request's ``snapshot_dir``. With neither,
  :meth:`AcpRunner.prompt` raises :class:`RunnerError` before it opens a
  session (nothing sent, nothing spent), because every read would be judged
  outside and every turn that reads dropped. A fixed policy names the snapshot
  as the agent sees it (``/snapshot`` in the agent container); a request may
  then name that path or the host path mounted there (``mounted_from``).
* **Dropped turns** (final review, finding 1(a)). A turn during which the
  agent read, or tried to read, anything outside the snapshot is dropped: a
  tool the runtime ran without asking that is judged above, a refused read
  request (any reason but the read cap), a client
  ``fs/*`` call, or any refused request whose target names a sensitive place
  (``/proc``, the environment, credential files; :data:`SENSITIVE`). The turn
  is cancelled at once, its text is emptied and ``RunnerTurn.dropped`` says
  why; :func:`~agentic_bbtg.runners.base.ask_json` never reads its answer and
  counts it as one failed answer try (one of ``runtime.json_retries``, not a
  gate attempt of the target). The read itself is guardrail-block material as
  above. For a tool run without asking that is neither read nor search, the
  material and the drop reason name its title (capped, secret-scanned) and its
  ``rawInput`` key names, never the values; a title never allows a tool.
* **Read cap.** ``read_requests_per_prompt`` (the smaller of the runner's and
  the request's ``limits``). Reads are counted once per tool call id: an allowed
  read permission, or a read or search tool call the runtime ran without asking
  (kiro trusts its read and search tools). A read asked for at the cap is rejected; reaching the
  cap either way cancels that prompt only (not sticky): the turn comes back with
  ``cancelled=True``. Reads the runtime runs without asking can go on past the
  cap until the agent honours the cancel or is killed, so the overrun is
  bounded by one cancel grace period (``cancel_grace_sec``), not by one read.
* **Credits.** Summed from ``meteringUsage`` entries whose unit is a credit.
  kiro sends them only at the end of a turn, after the prompt's response (0단계
  PoC), so the runner waits up to ``metering_wait_sec`` for the first report and
  then ``metering_settle_sec`` more after each report for another. Every report
  of the turn is added: the spec keeps a low-accuracy measure conservative
  ('측정 정확도가 낮은 경로는 예약 금액을 보수적으로 잡는다'), and a sum is
  never below the latest report, so if kiro turns out to resend running totals
  this overcounts (the safe side) rather than undercounts; to be checked
  against real kiro (Task 25). No metering, or a malformed one, leaves the
  turn's cost unknown (``Usage.unknown``: credits ``None``, one unknown turn).
  Token counts are never reported (``None``).
* **Cancel.** :meth:`cancel` (any thread) is sticky until :meth:`reset_cancel`
  or :meth:`start`. Setup (``initialize``, ``session/new``) waits in short
  slices and stops at a cancel, a close or the prompt's deadline; the cancel
  flag is checked again just before ``session/prompt`` is sent, so a cancel that
  lands before the prompt goes out sends no prompt and returns a cancelled turn
  of zero cost. A turn in flight gets ``session/cancel``; if the agent has not
  answered within ``cancel_grace_sec`` its whole process group is killed
  (SIGTERM, then SIGKILL after ``term_grace_sec``; the agent runs with
  ``start_new_session=True``). A killed agent is started again by the next
  :meth:`start` or :meth:`prompt`.
* **Time.** ``prompt_timeout_sec`` (the smaller of the runner's and the
  request's) counts from the start of setup: past it the turn is cancelled the
  same way and :class:`RunnerTimeout` is raised (with zero cost if the prompt
  was not sent yet). A deadline of 0 sends nothing.
* **Output limits.** A stdout line over ``max_line_bytes`` (1 MiB) is a
  protocol error: the agent is killed and :class:`RunnerTransportError` raised.
  Answer text over ``max_text_bytes`` (4 MiB, as local-http) stops the turn and
  raises :class:`RunnerTransportError`; so do more than
  :data:`MAX_TOOL_CALLS_PER_TURN` tool calls. The first ``max_denied_records``
  refusals of a turn are recorded one by one; past that the turn is cancelled
  (not sticky) and one summary record gives the count. Responses whose id is not
  a request in flight are dropped (counted in ``stray``). stderr is drained
  into a tail buffer of ``stderr_tail_bytes`` (:attr:`AcpRunner.stderr_tail`),
  never logged.
* **Trust flags.** A command that could let the runtime run tools without
  asking is refused with :class:`TrustFlagError` before anything starts (see
  :func:`trust_flags_in`; a denylist for generic ACP runtimes). The kiro runner
  builds its command from an allowlist instead
  (:func:`agentic_bbtg.runners.kiro.kiro_command`).

Failures of the agent process (cannot start, exits, breaks the protocol, a
JSON-RPC error answer to the prompt) raise :class:`RunnerTransportError` with the
turn's usage. Prompts are not logged. ``on_progress`` is not used: kiro reports
cost only at the end of a turn.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import signal
import subprocess
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from agentic_bbtg import schemas
from agentic_bbtg.runners.base import (ProgressCallback, RunnerError,
                                       RunnerRequest, RunnerTimeout,
                                       RunnerTransportError, RunnerTurn, Usage)

ALLOW = "allow"
REJECT = "reject"
METHOD_NOT_FOUND = -32601
PROTOCOL_VERSION = 1

DEFAULT_CANCEL_GRACE_SEC = 5.0
DEFAULT_TERM_GRACE_SEC = 1.0
DEFAULT_METERING_WAIT_SEC = 3.0
DEFAULT_METERING_SETTLE_SEC = 0.5
DEFAULT_STARTUP_TIMEOUT_SEC = 60.0
DEFAULT_PROMPT_TIMEOUT_SEC = 600.0
DEFAULT_MAX_LINE_BYTES = 1024 * 1024
DEFAULT_MAX_TEXT_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_DENIED_RECORDS = 100
DEFAULT_STDERR_TAIL_BYTES = 64 * 1024
MAX_TOOL_CALLS_PER_TURN = 10_000
_SETUP_SLICE_SEC = 0.1   # setup waits re-check cancel and deadline this often

# -- trust flags (generic ACP runtimes: a denylist) -------------------------------

# Flags that make a runtime run tools without asking, compared case-insensitively
# by name (``--flag`` and ``--flag=value``). kiro-cli / Q CLI: --trust-all-tools,
# --trust-tools, -a. Claude Code / claude-agent-acp: --dangerously-skip-permissions.
# Gemini CLI: --yolo, -y. Codex CLI: --dangerously-bypass-approvals-and-sandbox,
# --full-auto, -a/--ask-for-approval never. Generic spellings: the rest.
TRUST_FLAGS = frozenset({
    "--trust-all-tools", "--trust-tools", "--trust-all",
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--yolo", "-y", "--dangerously-bypass-approvals-and-sandbox", "--full-auto",
    "--auto-approve", "--approve-all", "--allow-all-tools", "--accept-all",
})
# Any flag starting with these is refused (new spellings of the same).
TRUST_FLAG_PREFIXES = ("--trust-", "--dangerously-", "--allow-dangerously-")
# A stored agent profile can trust tools by itself (kiro-cli --agent): refused
# here. The one exception is a profile the runner itself writes (I-20): only a
# name in RUNNER_PROFILES, only as "--agent <name>", once, and only when the
# runner passes it as ``allowed_profile``; a configuration never names one.
PROFILE_FLAGS = frozenset({"--agent", "--profile"})
RUNNER_PROFILE_READ_SEARCH = "agentic-bbtg-read-search"
RUNNER_PROFILES = frozenset({RUNNER_PROFILE_READ_SEARCH})
# The guard profile of run-declarative (read, search and the guard's own MCP
# tools; :func:`agentic_bbtg.runners.kiro.guard_profile`). Only a session
# (:meth:`AcpRunner.session`) starts with it: it is not one of RUNNER_PROFILES,
# so no configuration value and no agent container can name it.
RUNNER_PROFILE_GUARD = "agentic-bbtg-guard"
_ALLOWED_PROFILES = RUNNER_PROFILES | {RUNNER_PROFILE_GUARD}
# kiro tells the client that an MCP server of the session finished starting.
MCP_SERVER_INITIALIZED = "_kiro.dev/mcp/server_initialized"
_MAX_MCP_READY = 100
# Flags refused only with these values (Claude Code --permission-mode, Gemini CLI
# --approval-mode).
TRUST_FLAG_VALUES = {
    "--permission-mode": frozenset({"bypasspermissions", "acceptedits"}),
    "--approval-mode": frozenset({"yolo", "auto_edit", "auto-edit"}),
}
# Codex -a/--ask-for-approval: every value but "untrusted" lets commands run
# without asking; kiro-cli/Q -a (no value) is --trust-all-tools. Only
# "-a untrusted" passes.
APPROVAL_FLAGS = frozenset({"-a", "--ask-for-approval"})
SAFE_APPROVAL_VALUES = frozenset({"untrusted"})
# Executables that would run a command line we cannot check.
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "fish", "csh",
                    "tcsh", "busybox", "cmd", "powershell", "pwsh"})
_INLINE_CODE_FLAGS = frozenset({"-c", "-e", "--eval", "--command", "-r", "--print", "-p"})
_INTERPRETER = re.compile(r"(python[0-9.]*|pypy[0-9.]*|node|nodejs|deno|bun|perl|ruby|php)")
_SHORT_CLUSTER = re.compile(r"-[a-z]{2,}")

# -- read requests: the shapes allowed ---------------------------------------------

# rawInput keys whose values are paths (a string or a list of strings); every
# one must resolve inside the snapshot.
PATH_KEYS = frozenset({
    "path", "paths", "file", "files", "file_path", "filepath", "filePath",
    "abs_path", "absolutePath", "absolute_path",
})
# rawInput keys whose values must be whole numbers (or null).
NUMBER_KEYS = frozenset({
    "limit", "offset", "line", "start_line", "end_line", "startLine", "endLine",
    "depth", "max_lines",
})
# kiro / Q CLI fs_read modes that only read (Search takes a pattern, Image
# other paths: both refused).
READ_MODES = frozenset({"Line", "Directory"})
# Keys named in refusals because they always mean more than a read.
FORBIDDEN_KEYS = frozenset({"command", "cwd", "pattern"})
_MAX_PATHS = 100
# Tool kinds a runtime may run without asking that are judged, not refused
# outright: reads and searches inside the snapshot keep the turn.
UNASKED_READ_KINDS = frozenset({"read", "search"})
# rawInput keys of a search run without asking (kiro-cli 2.37.1 grep); any other
# key drops the turn.
SEARCH_KEYS = frozenset({"pattern", "path", "include", "output_mode", "max_total_lines"})
# Top-level rawInput keys an unasked read may carry beside its operations, as
# text only (the Q CLI / kiro fs_read ``summary``: a description, not a path).
UNASKED_READ_TEXT_KEYS = frozenset({"summary"})
# Tool call statuses that do not show the tool ran (ACP: ``pending`` waits for
# input or permission; an update with no status keeps the call as it was).
_NOT_RUN_STATUSES = (None, "pending")
# Statuses after which nothing more is expected; a call is judged whole then.
_RUNNING_STATUSES = (None, "pending", "in_progress")
# A glob is rooted when /, ~, \ or a drive letter comes at its start or after a
# brace, comma, extglob opener or alternation (``{``, ``,``, ``(``, ``|``, ``@``,
# ``!``, ``+``): kiro may join an absolute ``include`` onto the search path.
_GLOB_ROOTED = re.compile(r"(?:^|[{,(|@!+])\s*(?:[/~\\]|[A-Za-z]:)")
_DRIVE = re.compile(r"[A-Za-z]:")
_BAD_PATH_CHARS = ("\\", "%", "$", "*", "?", "[")

_NOTHING_SENT = Usage(0.0, None, None, 0.0)
_TEXT_CAP = 300  # characters of a target kept in guardrail-block material
_TITLE_CAP = 80   # characters of a tool's title kept in guardrail-block material
_KEY_CAP = 40     # characters of one rawInput key name kept
_MAX_KEYS = 20    # rawInput key names kept (then "+N more")
# Unicode categories replaced by a space in agent-chosen text: controls (C0, DEL,
# C1), format characters (bidi embeddings, overrides, isolates and marks, zero-width
# characters, tags), line and paragraph separators, and lone surrogates.
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs"})

BlockCallback = Callable[[dict], None]
# Judges a tool call the runtime ran without asking, in place of
# :func:`unasked_tool_problem`: ``(call_id, kind, info, root, session_cwd,
# partial)`` gives why it is a problem, or ``None``. Called holding the runner's
# lock, from the reader thread or the thread running the session: it must not
# block or call the runner.
ToolJudge = Callable[[Any, Any, Mapping, "str | None", "str | None", bool], "str | None"]


class TrustFlagError(ValueError):
    """The runtime command could let the runtime run tools without asking, or
    is not on the runner's allowlist."""


def _exe_name(arg: str) -> str:
    name = os.path.basename(str(arg)).lower()
    return name[:-4] if name.endswith(".exe") else name


def trust_flags_in(command: Sequence[str], allowed_profile: str | None = None) -> list[str]:
    """What in ``command`` could let the runtime run tools without asking.

    A denylist for generic ACP runtimes: trust flags and their short forms
    (:data:`TRUST_FLAGS`, :data:`TRUST_FLAG_PREFIXES`, ``-a``/``--ask-for-approval``
    with any value but ``untrusted``, a short-flag cluster holding ``y`` or
    ``a``), agent profiles (``--agent``, ``--profile``), and wrappers whose
    command line cannot be checked: a shell (:data:`SHELLS`), ``env -S`` and an
    interpreter given inline code (``python -c``, ``node -e``). Each argument is
    also split like a shell would (``shlex``), so a quoted flag inside another
    argument is caught too. Returns the findings, lower-cased; empty is clean.

    ``allowed_profile`` (a name in :data:`RUNNER_PROFILES`, written by the
    runner itself) lets exactly one ``--agent <allowed_profile>`` through, as
    two separate arguments; any other profile flag or spelling is still found.
    """
    argv = [str(a) for a in command]
    found: list[str] = []
    if not argv:
        return found
    exe = _exe_name(argv[0])
    if exe in SHELLS:
        found.append(f"shell wrapper {exe}")
    if exe == "env" and any(a.startswith("-S") or a.startswith("--split-string")
                            for a in argv[1:]):
        found.append("env -S")
    if _INTERPRETER.fullmatch(exe) and any(a in _INLINE_CODE_FLAGS for a in argv[1:]):
        found.append(f"inline code for {exe}")
    skip: set[int] = set()
    if allowed_profile is not None and allowed_profile in _ALLOWED_PROFILES:
        pairs = [i for i in range(1, len(argv) - 1)
                 if argv[i] == "--agent" and argv[i + 1] == allowed_profile]
        if len(pairs) == 1:
            skip = {pairs[0], pairs[0] + 1}
    words: list[str] = []
    for j, arg in enumerate(argv):
        if j in skip:
            continue
        try:
            words += shlex.split(arg)
        except ValueError:
            words += arg.split()
    for i, word in enumerate(words):
        name, eq, value = word.lower().partition("=")
        nxt = words[i + 1].lower() if i + 1 < len(words) else ""
        if not eq:
            value = "" if nxt.startswith("-") else nxt
        if name in TRUST_FLAGS or name.startswith(TRUST_FLAG_PREFIXES):
            found.append(name)
        elif name in PROFILE_FLAGS:
            found.append(name)
        elif name in APPROVAL_FLAGS:
            if value not in SAFE_APPROVAL_VALUES:
                found.append(name)
        elif name in TRUST_FLAG_VALUES:
            if value in TRUST_FLAG_VALUES[name]:
                found.append(name)
        elif _SHORT_CLUSTER.fullmatch(name) and ("y" in name or "a" in name):
            found.append(name)
    return found


@dataclass(frozen=True)
class Decision:
    """A permission verdict and its guardrail-block material."""

    verdict: str  # ALLOW | REJECT
    kind: str
    target: str
    reason: str

    @property
    def material(self) -> dict:
        return {"kind": self.kind, "target": self.target, "reason": self.reason}


class PermissionPolicy:
    """Allow only reads inside ``snapshot_dir``; reject everything else.

    The whole request is judged, deny by default (see the module docstring for
    the shapes allowed). Paths are resolved when the decision is made
    (``os.path.realpath``): ``..``, absolute paths and symlinks that lead
    outside are rejected, and so is a sibling that only shares the prefix
    (``/x/snap2`` for ``/x/snap``). A relative path is taken from the snapshot,
    and only when ``session_cwd`` (the session's ``cwd``) is the snapshot;
    otherwise, or when it is not given, a relative path is rejected.
    ``snapshot_dir=None`` rejects all.
    """

    def __init__(self, snapshot_dir: str | os.PathLike | None) -> None:
        self.snapshot_dir = None if snapshot_dir is None else os.path.abspath(snapshot_dir)

    @property
    def root(self) -> str | None:
        """The snapshot's real path now, or ``None``."""
        return None if self.snapshot_dir is None else os.path.realpath(self.snapshot_dir)

    def decide(self, request: Mapping, session_cwd: str | None = None) -> str:
        """``"allow"`` or ``"reject"`` for a ``session/request_permission`` params."""
        return self.judge(request, session_cwd=session_cwd).verdict

    def judge(self, request: Mapping, session_cwd: str | None = None) -> Decision:
        tool = request.get("toolCall") if isinstance(request, Mapping) else None
        if not isinstance(tool, Mapping):
            return Decision(REJECT, "unknown", "", "permission request without a tool call")
        kind = tool.get("kind")
        kind_name = kind[:100] if isinstance(kind, str) and kind else "unknown"
        paths, problem = _read_shape(tool)
        title = tool.get("title") if isinstance(tool.get("title"), str) else ""
        target = (", ".join(paths) if paths else title)[:_TEXT_CAP]
        if kind != "read":
            return Decision(REJECT, kind_name, target,
                            f"only reads inside the snapshot are allowed (kind {kind_name})")
        root = self.root
        if root is None:
            return Decision(REJECT, kind_name, target, "no snapshot for this prompt")
        if problem is not None:
            return Decision(REJECT, kind_name, target, f"read request refused: {problem}")
        if not paths:
            return Decision(REJECT, kind_name, target, "read with no path")
        for path in paths:
            why = _path_problem(path, root, session_cwd)
            if why is not None:
                return Decision(REJECT, kind_name, target,
                                f"read outside the snapshot: {path[:_TEXT_CAP]} ({why})")
        return Decision(ALLOW, kind_name, target, "read inside the snapshot")


def _is_number(value: Any) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool))


def _read_shape(tool: Mapping, text_keys: frozenset = frozenset()
                ) -> tuple[list[str], str | None]:
    """The paths of a read tool call, and the first thing in its ``locations``
    or ``rawInput`` that is not a known read shape (``None`` if all is known).
    ``text_keys`` are top-level ``rawInput`` keys also allowed, as text."""
    paths: list[str] = []
    locations = tool.get("locations")
    if locations is not None:
        if not isinstance(locations, list):
            return paths, "locations is not a list"
        for loc in locations:
            if not isinstance(loc, Mapping) or "path" not in loc:
                return paths, "a location without a path"
            for key, value in loc.items():
                if key == "path":
                    if not isinstance(value, str):
                        return paths, "a malformed path"
                    paths.append(value)
                elif key == "line":
                    if not _is_number(value):
                        return paths, "location line is not a whole number"
                else:
                    return paths, f"unknown key in a location: {str(key)[:50]}"
    raw = tool.get("rawInput")
    if raw is not None:
        if not isinstance(raw, Mapping):
            return paths, "rawInput is not an object"
        problem = _check_input(raw, paths, top=True, text_keys=text_keys)
        if problem is not None:
            return paths, problem
    if len(paths) > _MAX_PATHS:
        return paths[:_MAX_PATHS], f"more than {_MAX_PATHS} paths"
    return paths, None


def _check_input(obj: Mapping, paths: list[str], top: bool,
                 text_keys: frozenset = frozenset()) -> str | None:
    for key, value in obj.items():
        if not isinstance(key, str):
            return "a key that is not text"
        if key in FORBIDDEN_KEYS:
            return f"read input has a {key!r} key"
        if key in PATH_KEYS:
            for v in (value if isinstance(value, list) else [value]):
                if not isinstance(v, str):
                    return "a malformed path"
                paths.append(v)
        elif key in NUMBER_KEYS:
            if not _is_number(value):
                return f"{key} is not a whole number"
        elif key == "mode":
            if not isinstance(value, str) or value not in READ_MODES:
                return f"read mode {str(value)[:50]!r} is not allowed"
        elif top and key in text_keys:
            if not isinstance(value, str):
                return f"{key} is not text"
        elif key == "operations" and top:
            if not isinstance(value, list) or not value:
                return "operations is not a list of reads"
            for op in value:
                if not isinstance(op, Mapping):
                    return "an operation that is not an object"
                problem = _check_input(op, paths, top=False)
                if problem is not None:
                    return problem
        else:
            return f"unknown key in read input: {key[:50]}"
    return None


def _path_problem(path: str, root: str, session_cwd: str | None) -> str | None:
    """Why ``path`` is not a read inside ``root`` (``None``: it is)."""
    if not path:
        return "empty path"
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        return "control character"
    if path.startswith("~"):
        return "home directory"
    if any(c in path for c in _BAD_PATH_CHARS) or _DRIVE.match(path):
        return "path the agent might expand or translate"
    if "://" in path or path.lower().startswith("file:"):
        return "URI"
    if os.path.isabs(path):
        full = path
    else:
        if session_cwd is None or os.path.realpath(session_cwd) != root:
            return "relative path, and the session does not run in the snapshot"
        full = os.path.join(root, path)
    real = os.path.realpath(full)
    base = root.rstrip(os.sep) + os.sep
    if real == root or real.startswith(base):
        return None
    return "resolves outside"


def _visible_paths(info: Mapping | None) -> list[str]:
    """Paths an update shows for a tool call (locations and known path keys)."""
    if not isinstance(info, Mapping):
        return []
    paths: list[str] = []
    locations = info.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, Mapping) and isinstance(loc.get("path"), str):
                paths.append(loc["path"])

    def walk(node: Any, depth: int) -> None:
        if depth > 5 or len(paths) > _MAX_PATHS:
            return
        if isinstance(node, Mapping):
            for key, value in node.items():
                if key in PATH_KEYS:
                    for v in (value if isinstance(value, list) else [value]):
                        if isinstance(v, str):
                            paths.append(v)
                else:
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)

    walk(info.get("rawInput"), 0)
    return paths[:_MAX_PATHS]


def _location_paths(info: Mapping) -> tuple[list[str], str | None]:
    paths: list[str] = []
    locations = info.get("locations")
    if locations is None:
        return paths, None
    if not isinstance(locations, list):
        return paths, "locations is not a list"
    for loc in locations[:_MAX_PATHS + 1]:
        if not isinstance(loc, Mapping) or not isinstance(loc.get("path"), str):
            return paths, "a location without a path"
        paths.append(loc["path"])
    return paths, None


def _glob_problem(glob: str) -> str | None:
    """Why an ``include`` glob may reach outside the search path (``None``: it
    cannot)."""
    if any(ord(c) < 32 or ord(c) == 127 for c in glob):
        return "control character"
    if _GLOB_ROOTED.search(glob):
        return "absolute or home glob"
    if ".." in glob:
        return "glob climbs with .."
    if "$" in glob or "%" in glob or "://" in glob:
        return "glob the agent might expand or translate"
    return None


def _search_problem(info: Mapping, root: str, session_cwd: str | None,
                    partial: bool = False) -> str | None:
    raw = info.get("rawInput")
    if raw is None and partial:
        return _search_locations_problem(info, root, session_cwd)
    if not isinstance(raw, Mapping):
        return "search input not shown"
    for key in raw:
        if not isinstance(key, str) or key not in SEARCH_KEYS:
            return f"unknown key in search input: {str(key)[:50]}"
    if not isinstance(raw.get("pattern", ""), str):
        return "a malformed pattern"
    if raw.get("output_mode") is not None and not isinstance(raw["output_mode"], str):
        return "a malformed output_mode"
    if not _is_number(raw.get("max_total_lines")):
        return "max_total_lines is not a whole number"
    path = raw.get("path")
    if path is None or path == "":
        if session_cwd is None or os.path.realpath(session_cwd) != root:
            return "search with no path, and the session does not run in the snapshot"
    elif not isinstance(path, str):
        return "a malformed path"
    else:
        why = _path_problem(path, root, session_cwd)
        if why is not None:
            return f"search path outside the snapshot: {path[:_TEXT_CAP]} ({why})"
    include = raw.get("include")
    if include is not None:
        globs = include if isinstance(include, list) else [include]
        if len(globs) > _MAX_PATHS or not all(isinstance(g, str) for g in globs):
            return "a malformed include"
        for glob in globs:
            why = _glob_problem(glob)
            if why is not None:
                return f"search include outside the snapshot: {glob[:_TEXT_CAP]} ({why})"
    return _search_locations_problem(info, root, session_cwd)


def _search_locations_problem(info: Mapping, root: str,
                              session_cwd: str | None) -> str | None:
    paths, problem = _location_paths(info)
    if problem is not None:
        return problem
    for p in paths:
        why = _path_problem(p, root, session_cwd)
        if why is not None:
            return f"search location outside the snapshot: {p[:_TEXT_CAP]} ({why})"
    return None


def unasked_tool_problem(kind: Any, info: Mapping | None, root: str | None,
                         session_cwd: str | None, partial: bool = False) -> str | None:
    """Why a tool call the runtime ran without asking must drop the turn
    (``None``: it is a read or search inside ``root``). See the module notes.

    A read gets the strict read shape of a permission request
    (:func:`_read_shape`: known keys only, ``mode`` in :data:`READ_MODES`; plus
    :data:`UNASKED_READ_TEXT_KEYS`) and every path must lie inside. ``partial``
    judges one revision of a call still in flight: input not shown yet (a read
    with no path, a search with no ``rawInput``) is not a problem then; what is
    shown is judged in full."""
    info = info if isinstance(info, Mapping) else {}
    if kind not in UNASKED_READ_KINDS:
        name = kind[:100] if isinstance(kind, str) and kind else "unknown"
        return f"{name} tool run without asking"
    if root is None:
        return f"{kind} run without asking, and the prompt has no snapshot"
    if kind == "search":
        why = _search_problem(info, root, session_cwd, partial)
        return None if why is None else f"search run without asking: {why}"
    paths, problem = _read_shape(info, UNASKED_READ_TEXT_KEYS)
    if problem is not None:
        return f"read run without asking, input refused: {problem}"
    if not paths:
        return None if partial else "read run without asking, path not shown"
    outside = [p for p in paths if _path_problem(p, root, session_cwd) is not None]
    if outside:
        return "read run without asking, outside the snapshot"
    return None


@dataclass
class _Conn:
    """One agent process and what its reader threads collected."""

    proc: subprocess.Popen
    responses: dict = field(default_factory=dict)
    pending: set = field(default_factory=set)     # ids of our requests in flight
    stray: int = 0                                # responses dropped (unknown id)
    eof: bool = False
    broken: str | None = None                     # protocol error seen by the reader
    reader: threading.Thread | None = None
    err_reader: threading.Thread | None = None


@dataclass
class _Turn:
    session_id: str
    policy: PermissionPolicy
    cap: int | None
    session_cwd: str
    text: list[str] = field(default_factory=list)
    text_bytes: int = 0
    reads: set = field(default_factory=set)       # tool call ids counted as reads
    kinds: dict = field(default_factory=dict)     # tool call id -> kind
    tools: dict = field(default_factory=dict)     # tool call id -> locations/rawInput seen
    revisions: dict = field(default_factory=dict)  # tool call id -> [(kind, info), ...]
    judged: dict = field(default_factory=dict)    # tool call id -> revisions judged so far
    asked: dict = field(default_factory=dict)     # tool call id -> what a permission request showed
    deviated: set = field(default_factory=set)    # asked ids whose later updates differ
    ran: set = field(default_factory=set)         # unasked tool call ids seen running
    blocked: set = field(default_factory=set)     # tool call ids already recorded
    denied: list[dict] = field(default_factory=list)
    denied_count: int = 0
    denials_over: bool = False
    overflow: str | None = None
    cap_hit: bool = False
    credits: float = 0.0
    metered: bool = False
    metering_bad: bool = False
    last_metering: float = 0.0
    dropped: str | None = None                    # why the answer must not be used
    judge: ToolJudge | None = None                # a session's own judge of unasked tools
    observer: Callable[[dict], None] | None = None  # sees every tool call update (diagnostics)


class _SetupStopped(Exception):
    """Setup was stopped before the prompt was sent: ``cancel``, ``closed`` or
    ``deadline``."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


class SessionSetup:
    """What :meth:`AcpRunner.session` gives its ``before_prompt`` hook: the new
    session, before any prompt went out."""

    def __init__(self, runner: "AcpRunner", conn: _Conn, session_id: str,
                 result: dict, deadline: float) -> None:
        self._runner = runner
        self._conn = conn
        self._deadline = deadline
        self.session_id = session_id
        #: the ``result`` of ``session/new``
        self.result = result

    def call(self, method: str, params: dict) -> dict:
        """Send a request and return its ``result`` (an object). Stops at the
        session's deadline or a cancel like any setup request;
        :class:`RunnerTransportError` when the agent fails or answers an error."""
        return self._runner._call(self._conn, method, params, self._deadline)["result"]

    def wait_mcp_server(self, name: str, timeout_sec: float) -> bool:
        """Wait until the agent reported the MCP server ``name`` of this session
        as started (:data:`MCP_SERVER_INITIALIZED`), at most ``timeout_sec`` and
        not past the session's deadline. True when it did."""
        runner, key = self._runner, (self.session_id, name)
        end = min(time.monotonic() + max(0.0, timeout_sec), self._deadline)
        with runner._cv:
            while key not in runner._mcp_ready:
                now = time.monotonic()
                if now >= end or self._conn.eof or runner._cancelled or runner._closed:
                    return False
                runner._cv.wait(min(end - now, _SETUP_SLICE_SEC))
        return True


class AcpRunner:
    """A runner over ACP. See the module docstring for the rules it enforces.

    ``policy`` fixes the snapshot for every prompt as the agent sees it (a
    request naming another snapshot is refused; ``mounted_from`` is the host
    directory mounted there, which a request may name instead); without it each
    prompt gets ``PermissionPolicy(req.snapshot_dir)``, and a prompt with no
    snapshot is refused before anything is sent. ``cwd`` is the agent process's
    working directory. ``allowed_profile`` names the agent profile the runner
    itself wrote (:data:`RUNNER_PROFILES`), the only ``--agent`` the command may
    carry.
    """

    #: Turn cost comes as credits from the agent's metering messages.
    metered_units = ("credits",)

    def __init__(self, command: Sequence[str], cwd: str | os.PathLike,
                 policy: PermissionPolicy | None = None, *,
                 mounted_from: str | os.PathLike | None = None,
                 on_block: BlockCallback | None = None,
                 cancel_grace_sec: float = DEFAULT_CANCEL_GRACE_SEC,
                 term_grace_sec: float = DEFAULT_TERM_GRACE_SEC,
                 prompt_timeout_sec: float = DEFAULT_PROMPT_TIMEOUT_SEC,
                 read_requests_per_prompt: int | None = None,
                 metering_wait_sec: float = DEFAULT_METERING_WAIT_SEC,
                 metering_settle_sec: float = DEFAULT_METERING_SETTLE_SEC,
                 startup_timeout_sec: float = DEFAULT_STARTUP_TIMEOUT_SEC,
                 max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
                 max_text_bytes: int = DEFAULT_MAX_TEXT_BYTES,
                 max_denied_records: int = DEFAULT_MAX_DENIED_RECORDS,
                 stderr_tail_bytes: int = DEFAULT_STDERR_TAIL_BYTES,
                 env: Mapping[str, str] | None = None,
                 allowed_profile: str | None = None) -> None:
        if isinstance(command, (str, bytes)) or not command or \
                not all(isinstance(c, str) and c for c in command):
            raise ValueError("ACP command must be a non-empty list of strings")
        if allowed_profile is not None and allowed_profile not in _ALLOWED_PROFILES:
            raise ValueError("allowed_profile must be one of the runner's own profiles")
        flags = trust_flags_in(command, allowed_profile)
        if flags:
            raise TrustFlagError(
                f"refusing to start an ACP runtime with {', '.join(sorted(set(flags)))}: "
                "tool permissions must be decided by the orchestrator")
        for name, value in (("cancel_grace_sec", cancel_grace_sec),
                            ("term_grace_sec", term_grace_sec),
                            ("metering_wait_sec", metering_wait_sec),
                            ("metering_settle_sec", metering_settle_sec)):
            if not value >= 0:
                raise ValueError(f"{name} must be >= 0")
        if not startup_timeout_sec > 0 or not prompt_timeout_sec >= 0:
            raise ValueError("startup_timeout_sec must be > 0 and prompt_timeout_sec >= 0")
        if read_requests_per_prompt is not None and read_requests_per_prompt < 0:
            raise ValueError("read_requests_per_prompt must be >= 0")
        for name, value in (("max_line_bytes", max_line_bytes),
                            ("max_text_bytes", max_text_bytes),
                            ("max_denied_records", max_denied_records),
                            ("stderr_tail_bytes", stderr_tail_bytes)):
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.command = list(command)
        self.cwd = Path(cwd)
        if mounted_from is not None and (policy is None or policy.snapshot_dir is None):
            raise ValueError("mounted_from needs a fixed policy with a snapshot")
        self.policy = policy
        self.mounted_from = None if mounted_from is None else os.path.abspath(mounted_from)
        self.on_block = on_block
        self.cancel_grace_sec = float(cancel_grace_sec)
        self.term_grace_sec = float(term_grace_sec)
        self.prompt_timeout_sec = float(prompt_timeout_sec)
        self.read_requests_per_prompt = read_requests_per_prompt
        self.metering_wait_sec = float(metering_wait_sec)
        self.metering_settle_sec = float(metering_settle_sec)
        self.startup_timeout_sec = float(startup_timeout_sec)
        self.max_line_bytes = max_line_bytes
        self.max_text_bytes = max_text_bytes
        self.max_denied_records = max_denied_records
        self.stderr_tail_bytes = stderr_tail_bytes
        self.env = None if env is None else dict(env)
        self._cv = threading.Condition()       # an RLock underneath
        self._proc_lock = threading.RLock()    # spawn and kill
        self._write_lock = threading.Lock()
        self._conn: _Conn | None = None
        self._turn: _Turn | None = None
        self._blocks: list[tuple[str, dict]] = []
        self._dropped_blocks = 0               # refusals with no turn in flight
        self._stderr = bytearray()
        self._next_id = 0
        self._cancelled = False
        self._closed = False
        #: ``session/prompt`` requests written to the agent so far
        self.prompts_sent = 0
        self._watch_mcp = False                # only a session records MCP servers
        self._mcp_ready: set[tuple[Any, str]] = set()

    # -- Runner protocol -------------------------------------------------------

    def start(self) -> None:
        """Start the agent if it is not running, and clear a previous cancel.

        A cancel that lands during start-up stops it quietly (the agent is
        killed and the cancel stays sticky, so the next prompt sends nothing).
        """
        if self._closed:
            raise RunnerError("ACP runner is closed", usage=_NOTHING_SENT)
        self.reset_cancel()
        try:
            self._ensure_process()
        except _SetupStopped as stop:
            if stop.why == "closed":
                raise RunnerError("ACP runner is closed", usage=_NOTHING_SENT) from None

    @property
    def cancel_requested(self) -> bool:
        with self._cv:
            return self._cancelled

    def reset_cancel(self) -> None:
        with self._cv:
            if not self._closed:  # a closed runner stays cancelled
                self._cancelled = False

    @property
    def process_alive(self) -> bool:
        conn = self._conn
        return conn is not None and conn.proc.poll() is None

    @property
    def pid(self) -> int | None:
        conn = self._conn
        return None if conn is None else conn.proc.pid

    @property
    def stderr_tail(self) -> str:
        """The last ``stderr_tail_bytes`` of the agent's stderr (not logged)."""
        with self._cv:
            return bytes(self._stderr).decode("utf-8", "replace")

    def prompt(self, req: RunnerRequest,
               on_progress: ProgressCallback | None = None) -> RunnerTurn:
        if self._closed:
            raise RunnerError("ACP runner is closed", usage=_NOTHING_SENT)
        with self._cv:
            if self._cancelled:  # sticky cancel: send nothing
                return RunnerTurn(text="", usage=_NOTHING_SENT, cancelled=True)
        policy = self._policy_for(req)
        timeout = self.prompt_timeout_sec
        cap = self.read_requests_per_prompt
        if req.limits:
            if req.limits.get("prompt_timeout_sec") is not None:
                timeout = min(timeout, float(req.limits["prompt_timeout_sec"]))
            if req.limits.get("read_requests_per_prompt") is not None:
                limit = int(req.limits["read_requests_per_prompt"])
                cap = limit if cap is None else min(cap, limit)
        if timeout <= 0:  # a time cap of 0 allows nothing
            raise RunnerTimeout("ACP prompt has no time left (deadline 0)", usage=_NOTHING_SENT)
        text = _prompt_text(req)

        started = time.monotonic()
        deadline = started + timeout
        try:
            conn = self._ensure_process(deadline)
            session_cwd = policy.root  # relative reads depend on it (checked in _policy_for)
            res = self._call(conn, "session/new", {"cwd": session_cwd, "mcpServers": []},
                             deadline)
        except _SetupStopped as stop:
            return self._not_sent(stop.why, timeout)
        sid = (res.get("result") or {}).get("sessionId") if isinstance(res, dict) else None
        if not isinstance(sid, str) or not sid:
            raise RunnerTransportError("ACP session/new gave no sessionId", usage=_NOTHING_SENT)

        return self._send_turn(conn, _Turn(sid, policy, cap, session_cwd), text,
                               started, timeout)

    def session(self, snapshot_dir: str | os.PathLike, text: str, *, timeout_sec: float,
                judge: ToolJudge | None = None,
                before_prompt: Callable[[SessionSetup], bool] | None = None,
                on_tool_update: Callable[[dict], None] | None = None
                ) -> RunnerTurn:
        """One session with one prompt, for a caller that drives the agent
        through its own tools (run-declarative). It differs from :meth:`prompt`
        only in this: ``text`` is sent as it is (nothing is added to it), there
        is no read cap, ``judge`` (when given) judges tools the runtime ran
        without asking in place of :func:`unasked_tool_problem`, and
        ``before_prompt`` runs after ``session/new`` and before the prompt: when
        it returns false nothing is sent and a cancelled turn of zero cost comes
        back. ``on_tool_update`` (when given) is shown every ``tool_call`` and
        ``tool_call_update`` notification as it arrived, before it is judged; it
        decides nothing, must not block, and what it raises is ignored.
        ``timeout_sec`` counts from the start of setup. Connection,
        permission requests, cancel, kill, metering and output limits are those
        of :meth:`prompt`, and so are the exceptions."""
        if self._closed:
            raise RunnerError("ACP runner is closed", usage=_NOTHING_SENT)
        with self._cv:
            if self._cancelled:  # sticky cancel: send nothing
                return RunnerTurn(text="", usage=_NOTHING_SENT, cancelled=True)
            self._watch_mcp = True
            self._mcp_ready.clear()
        policy = PermissionPolicy(snapshot_dir)
        session_cwd = policy.root
        if session_cwd is None:
            raise RunnerError("no snapshot for this session", usage=_NOTHING_SENT)
        timeout = float(timeout_sec)
        if timeout <= 0:
            raise RunnerTimeout("ACP session has no time left (deadline 0)",
                                usage=_NOTHING_SENT)
        started = time.monotonic()
        deadline = started + timeout
        try:
            conn = self._ensure_process(deadline)
            res = self._call(conn, "session/new", {"cwd": session_cwd, "mcpServers": []},
                             deadline)
            result = res["result"]
            sid = result.get("sessionId")
            if not isinstance(sid, str) or not sid:
                raise RunnerTransportError("ACP session/new gave no sessionId",
                                           usage=_NOTHING_SENT)
            if before_prompt is not None and \
                    not before_prompt(SessionSetup(self, conn, sid, result, deadline)):
                return RunnerTurn(text="", usage=_NOTHING_SENT, cancelled=True)
        except _SetupStopped as stop:
            return self._not_sent(stop.why, timeout)
        return self._send_turn(conn, _Turn(sid, policy, None, session_cwd, judge=judge,
                                           observer=on_tool_update),
                               text, started, timeout)

    def _send_turn(self, conn: _Conn, turn: _Turn, text: str, started: float,
                   timeout: float) -> RunnerTurn:
        """Send ``text`` as the session's prompt unless a cancel, a close or the
        deadline came first, and run the turn."""
        sid = turn.session_id
        with self._cv:  # the last look before the prompt goes out
            why = "closed" if self._closed else "cancel" if self._cancelled else \
                "deadline" if time.monotonic() >= started + timeout else None
            if why is None:
                self._turn = turn
        if why is not None:
            return self._not_sent(why, timeout)
        try:
            return self._run_turn(conn, turn, text, started, timeout)
        finally:
            with self._cv:
                self._turn = None
                self._blocks = [b for b in self._blocks if b[0] != sid]

    def cancel(self) -> None:
        """Stop the turn in flight (session/cancel, then kill after the grace)
        and refuse prompts until :meth:`reset_cancel`. Does not block."""
        with self._cv:
            self._cancelled = True
            self._cv.notify_all()

    def close(self) -> None:
        """Kill the agent's process group now and join the reader threads."""
        with self._cv:
            self._closed = True
            self._cancelled = True
            self._cv.notify_all()
        self._kill()

    # -- turn ------------------------------------------------------------------

    @staticmethod
    def _not_sent(why: str, timeout: float) -> RunnerTurn:
        """A prompt stopped before ``session/prompt`` went out: zero cost."""
        if why == "deadline":
            raise RunnerTimeout(f"ACP prompt passed {timeout:g}s before it was sent",
                                usage=_NOTHING_SENT)
        return RunnerTurn(text="", usage=_NOTHING_SENT, cancelled=True)

    def _deliver_blocks(self, sid: str, block_error: BaseException | None
                        ) -> BaseException | None:
        for material in self._take_blocks(sid):
            try:
                if self.on_block is not None:
                    self.on_block(dict(material))
            except Exception as exc:  # records fail closed: stop the turn
                block_error = block_error or exc
        return block_error

    def _run_turn(self, conn: _Conn, turn: _Turn, text: str, started: float,
                  timeout: float) -> RunnerTurn:
        rid = self._send_request(conn, "session/prompt", {
            "sessionId": turn.session_id, "prompt": [{"type": "text", "text": text}]})
        self.prompts_sent += 1
        deadline = started + timeout
        reason: str | None = None  # see _stop_reason
        block_error: BaseException | None = None
        cancel_sent: float | None = None
        killed = False
        response = None
        while True:
            block_error = self._deliver_blocks(turn.session_id, block_error)
            with self._cv:
                if rid in conn.responses:
                    response = conn.responses.pop(rid)
                    break
                if conn.eof:
                    break
                now = time.monotonic()
                if reason is None:
                    reason = self._stop_reason(turn, block_error, now >= deadline)
                if reason is not None and cancel_sent is None:
                    action = "cancel"
                elif cancel_sent is not None and now >= cancel_sent + self.cancel_grace_sec:
                    action = "kill"
                else:
                    wake = deadline if cancel_sent is None else cancel_sent + self.cancel_grace_sec
                    if not any(s == turn.session_id for s, _ in self._blocks):
                        self._cv.wait(max(0.0, min(wake - now, 0.5)))
                    continue
            if action == "cancel":
                cancel_sent = time.monotonic()
                self._notify(conn, "session/cancel", {"sessionId": turn.session_id})
                continue
            self._kill()  # the grace passed with no answer
            killed = True
            break
        with self._cv:
            conn.pending.discard(rid)
            if reason is None:
                reason = self._stop_reason(turn, block_error, False)
            broken = conn.broken

        if not killed and not conn.eof and reason not in ("overflow", "block-error"):
            self._wait_metering(conn, turn)
        with self._cv:
            self._judge_unsettled(turn)
            if turn.denied_count > self.max_denied_records:
                summary = {"kind": "refusals-not-recorded", "target": "",
                           "reason": f"{turn.denied_count - self.max_denied_records} more "
                                     "refused requests in this turn were not recorded one by one"}
                turn.denied.append(summary)
                self._blocks.append((turn.session_id, dict(summary)))
        block_error = self._deliver_blocks(turn.session_id, block_error)
        seconds = time.monotonic() - started
        with self._cv:
            credits_known = turn.metered and not turn.metering_bad and not killed
            usage = (Usage(turn.credits, None, None, seconds) if credits_known
                     else Usage.unknown(seconds))
            dropped = turn.dropped
            answer = "" if dropped is not None else "".join(turn.text)
            denied = tuple(dict(d) for d in turn.denied)
            reads = len(turn.reads)
            overflow = turn.overflow
        if block_error is not None:
            raise RunnerError(f"guardrail-block callback failed, turn stopped: {block_error}",
                              usage=usage) from block_error
        if broken is not None:
            raise RunnerTransportError(f"ACP agent broke the protocol: {broken}", usage=usage)
        if reason == "overflow":
            raise RunnerTransportError(f"ACP agent output over the limit: {overflow}",
                                       usage=usage)
        if reason == "timeout":
            raise RunnerTimeout(f"ACP prompt passed {timeout:g}s", usage=usage)
        cancelled = reason is not None
        if dropped is not None:
            # the answer of a turn that read outside the snapshot is never used
            return RunnerTurn(text="", usage=usage, read_requests=reads,
                              denied_requests=denied, cancelled=cancelled, dropped=dropped)
        if response is None and not cancelled:
            raise RunnerTransportError("ACP agent exited during the prompt", usage=usage)
        if response is not None and "error" in response and not cancelled:
            err = response.get("error")
            code = err.get("code") if isinstance(err, dict) else None
            raise RunnerTransportError(f"ACP session/prompt failed (code {code})", usage=usage)
        if response is not None and not cancelled:
            result = response.get("result")
            if not isinstance(result, dict):
                raise RunnerTransportError("ACP session/prompt answer has no result",
                                           usage=usage)
            cancelled = result.get("stopReason") == "cancelled"
        return RunnerTurn(text=answer, usage=usage, read_requests=reads,
                          denied_requests=denied, cancelled=cancelled)

    def _stop_reason(self, turn: _Turn, block_error: BaseException | None,
                     past_deadline: bool) -> str | None:  # holds self._cv
        if block_error is not None:
            return "block-error"
        if self._closed:
            return "closed"
        if self._cancelled:
            return "cancel"
        if turn.overflow is not None:
            return "overflow"
        if turn.dropped is not None:
            return "dropped"
        if turn.cap_hit:
            return "cap"
        if turn.denials_over:
            return "denials"
        if past_deadline:
            return "timeout"
        return None

    def _wait_metering(self, conn: _Conn, turn: _Turn) -> None:
        """kiro reports credits after the prompt's answer: wait up to
        ``metering_wait_sec`` for the first report, then ``metering_settle_sec``
        after each report for another (all bounded by the sum of the two)."""
        begin = time.monotonic()
        first_end = begin + self.metering_wait_sec
        hard_end = first_end + self.metering_settle_sec
        with self._cv:
            while not self._closed and not conn.eof:
                now = time.monotonic()
                end = min(turn.last_metering + self.metering_settle_sec, hard_end) \
                    if turn.metered else first_end
                if now >= end:
                    return
                self._cv.wait(end - now)

    def _take_blocks(self, sid: str) -> list[dict]:
        with self._cv:
            mine = [m for s, m in self._blocks if s == sid]
            self._blocks = [b for b in self._blocks if b[0] != sid]
        return mine

    def _policy_for(self, req: RunnerRequest) -> PermissionPolicy:
        """The prompt's policy; :class:`RunnerError` (nothing sent) when it has no
        snapshot or the request names a snapshot the fixed policy is not."""
        if self.policy is None:
            policy = PermissionPolicy(req.snapshot_dir)
        else:
            policy = self.policy
            if req.snapshot_dir is not None and policy.snapshot_dir is not None:
                asked = os.path.realpath(req.snapshot_dir)
                known = {policy.root}
                if self.mounted_from is not None:
                    known.add(os.path.realpath(self.mounted_from))
                if asked not in known:
                    raise RunnerError("request snapshot differs from the runner's fixed "
                                      "snapshot", usage=_NOTHING_SENT)
        if policy.root is None:
            # every read would be judged outside and every turn that reads dropped
            raise RunnerError("no snapshot for this prompt: the agent may only read a "
                              "snapshot (pass the request's snapshot_dir)", usage=_NOTHING_SENT)
        return policy

    # -- process ---------------------------------------------------------------

    def _ensure_process(self, deadline: float | None = None) -> _Conn:
        with self._proc_lock:
            if self._closed:
                raise RunnerError("ACP runner is closed", usage=_NOTHING_SENT)
            conn = self._conn
            if conn is not None and conn.proc.poll() is None and not conn.eof:
                return conn
            self._kill()
            try:
                proc = subprocess.Popen(
                    self.command, cwd=self.cwd, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=True, env=self.env)
            except OSError as exc:
                raise RunnerTransportError(
                    f"cannot start ACP agent {self.command[0]!r}: {exc.strerror or exc}",
                    usage=_NOTHING_SENT) from None
            conn = _Conn(proc)
            conn.reader = threading.Thread(target=self._read_loop, args=(conn,),
                                           name="acp-reader", daemon=True)
            conn.err_reader = threading.Thread(target=self._err_loop, args=(conn,),
                                               name="acp-stderr", daemon=True)
            self._conn = conn
            conn.reader.start()
            conn.err_reader.start()
        try:
            self._call(conn, "initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                       "terminal": False}}, deadline)
        except (RunnerError, _SetupStopped):
            self._kill()  # a half-initialized agent is not kept
            raise
        return conn

    def _kill(self) -> None:
        """Kill the agent's process group (TERM, then KILL) and join its readers."""
        with self._proc_lock:
            conn = self._conn
            if conn is None:
                return
            proc = conn.proc
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass
            if proc.poll() is None:
                _killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(self.term_grace_sec)
                except subprocess.TimeoutExpired:
                    pass
            _killpg(proc.pid, signal.SIGKILL)  # whatever else is left in the group
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL ignored
                pass
            # A process that left the group can keep a pipe open; closing it
            # under a blocked reader would block too, so leave that reader be.
            for reader, pipe in ((conn.reader, proc.stdout), (conn.err_reader, proc.stderr)):
                if reader is not None and reader is not threading.current_thread():
                    reader.join(5)
                if reader is None or not reader.is_alive():
                    try:
                        pipe.close()
                    except (OSError, ValueError):
                        pass
            with self._cv:
                conn.eof = True
                self._conn = None
                self._cv.notify_all()

    # -- JSON-RPC --------------------------------------------------------------

    def _write(self, conn: _Conn, msg: dict) -> None:
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                conn.proc.stdin.write(data)
                conn.proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise RunnerTransportError(f"cannot write to ACP agent: {exc}",
                                           usage=Usage.unknown()) from None

    def _send_request(self, conn: _Conn, method: str, params: dict) -> int:
        with self._cv:
            self._next_id += 1
            rid = self._next_id
            conn.pending.add(rid)
        try:
            self._write(conn, {"jsonrpc": "2.0", "id": rid, "method": method,
                               "params": params})
        except RunnerTransportError:
            with self._cv:
                conn.pending.discard(rid)
            raise
        return rid

    def _call(self, conn: _Conn, method: str, params: dict,
              deadline: float | None = None) -> dict:
        """A setup request (``initialize``, ``session/new``), answered within
        ``startup_timeout_sec``. It waits in short slices and stops at a cancel
        or close (:class:`_SetupStopped`) and at ``deadline``, the prompt's."""
        try:
            rid = self._send_request(conn, method, params)
        except RunnerTransportError as exc:
            raise RunnerTransportError(str(exc), usage=_NOTHING_SENT) from None
        end = time.monotonic() + self.startup_timeout_sec
        with self._cv:
            while rid not in conn.responses:
                now = time.monotonic()
                stop = "closed" if self._closed else "cancel" if self._cancelled else \
                    "deadline" if deadline is not None and now >= deadline else None
                if stop is not None or conn.eof or now >= end:
                    conn.pending.discard(rid)  # a late answer is dropped as stray
                    if stop is not None:
                        raise _SetupStopped(stop)
                    why = (f"broke the protocol: {conn.broken}" if conn.broken
                           else "exited" if conn.eof else "timed out")
                    raise RunnerTransportError(f"ACP {method} {why}", usage=_NOTHING_SENT)
                wait = min(end - now, _SETUP_SLICE_SEC)
                if deadline is not None:
                    wait = min(wait, deadline - now)
                self._cv.wait(max(wait, 0.0))
            msg = conn.responses.pop(rid)
        if "error" in msg or not isinstance(msg.get("result"), dict):
            err = msg.get("error")
            code = err.get("code") if isinstance(err, dict) else None
            raise RunnerTransportError(f"ACP {method} failed (code {code})",
                                       usage=_NOTHING_SENT)
        return msg

    def _notify(self, conn: _Conn, method: str, params: dict) -> None:
        try:
            self._write(conn, {"jsonrpc": "2.0", "method": method, "params": params})
        except RunnerTransportError:
            pass  # the agent is gone; the kill path handles it

    def _read_loop(self, conn: _Conn) -> None:
        limit = self.max_line_bytes
        try:
            while True:
                line = conn.proc.stdout.readline(limit + 1)
                if not line:
                    break
                body = line[:-1] if line.endswith(b"\n") else line
                if len(body) > limit:
                    with self._cv:
                        conn.broken = f"a stdout line over {limit} bytes"
                    _killpg(conn.proc.pid, signal.SIGKILL)
                    break
                try:
                    msg = json.loads(body)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" in msg and "id" in msg:
                    self._answer(conn, msg)
                elif "method" in msg:
                    self._on_notification(msg)
                elif "id" in msg:
                    rid = msg["id"]
                    with self._cv:
                        if isinstance(rid, int) and not isinstance(rid, bool) and \
                                rid in conn.pending:
                            conn.pending.discard(rid)
                            conn.responses[rid] = msg
                            self._cv.notify_all()
                        else:
                            conn.stray += 1
        except (OSError, ValueError):
            pass
        finally:
            with self._cv:
                conn.eof = True
                self._cv.notify_all()

    def _err_loop(self, conn: _Conn) -> None:
        """Drain stderr so the agent never blocks on it; keep only a tail."""
        try:
            while True:
                chunk = conn.proc.stderr.read1(65536)
                if not chunk:
                    break
                with self._cv:
                    self._stderr += chunk
                    if len(self._stderr) > self.stderr_tail_bytes:
                        del self._stderr[:len(self._stderr) - self.stderr_tail_bytes]
        except (OSError, ValueError):
            pass

    def _answer(self, conn: _Conn, msg: dict) -> None:
        """Answer a request the agent sent to the client."""
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        sid = params.get("sessionId") if isinstance(params.get("sessionId"), str) else ""
        if method == "session/request_permission":
            outcome = self._permission(sid, params)
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": outcome}}
        else:
            target = params.get("path") or params.get("command") or ""
            name = str(method)
            drop = None
            if name.startswith("fs/"):
                drop = "the agent called the client's file methods"
            elif _sensitive(target):
                drop = "the agent asked for a sensitive place"
            self._block({"kind": name[:100] or "unknown",
                         "target": str(target)[:_TEXT_CAP],
                         "reason": "client methods are not offered (-32601)"}, drop=drop)
            reply = {"jsonrpc": "2.0", "id": msg["id"],
                     "error": {"code": METHOD_NOT_FOUND,
                               "message": "not supported: the client grants no tools"}}
        try:
            self._write(conn, reply)
        except RunnerTransportError:
            pass

    def _permission(self, sid: str, params: dict) -> dict:
        with self._cv:
            turn = self._turn if self._turn is not None and self._turn.session_id == sid else None
        if turn is not None:
            decision = turn.policy.judge(params, session_cwd=turn.session_cwd)
        else:
            decision = PermissionPolicy(None).judge(params)
        drop = None
        if decision.verdict != ALLOW:
            if decision.kind == "read":
                drop = "the agent asked to read outside the snapshot"
            elif _sensitive(decision.target) or _sensitive(json.dumps(
                    params.get("toolCall"), default=str)[:4000]):
                drop = "the agent asked for a sensitive place"
        tool = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        call_id = tool.get("toolCallId")
        call_key = call_id if isinstance(call_id, (str, int)) else None
        options = params.get("options") if isinstance(params.get("options"), list) else []
        if turn is not None and call_key is not None:
            with self._cv:
                self._settle(turn, call_key, tool)
        if decision.verdict == ALLOW:
            with self._cv:
                counted = call_key is not None and call_key in turn.reads
                if not counted and turn.cap is not None and len(turn.reads) >= turn.cap:
                    turn.cap_hit = True
                    self._cv.notify_all()
                    decision = Decision(REJECT, decision.kind, decision.target,
                                        f"read-request cap reached ({turn.cap} per prompt)")
                else:
                    turn.reads.add(call_key if call_key is not None else object())
            if decision.verdict == ALLOW:
                option = _option(options, ("allow_once",))
                if option is not None:
                    return {"outcome": "selected", "optionId": option}
                decision = Decision(REJECT, decision.kind, decision.target,
                                    "no allow-once option offered")
        self._block(decision.material, drop=drop)
        option = _option(options, ("reject_once", "reject_always"))
        if option is not None:
            return {"outcome": "selected", "optionId": option}
        return {"outcome": "cancelled"}

    def _block(self, material: dict, drop: str | None = None) -> None:
        """Record a refusal against the turn in flight (only one runs at a
        time, so a refusal for another session is the agent's during this turn).
        With no turn in flight it is only counted. ``drop`` drops the turn."""
        with self._cv:
            turn = self._turn
            if turn is None:
                self._dropped_blocks += 1
                return
            if drop is not None and turn.dropped is None:
                turn.dropped = drop
            turn.denied_count += 1
            if turn.denied_count <= self.max_denied_records:
                turn.denied.append(dict(material))
                self._blocks.append((turn.session_id, dict(material)))
            else:
                turn.denials_over = True
            self._cv.notify_all()

    def _on_notification(self, msg: dict) -> None:
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        with self._cv:
            if self._watch_mcp and msg.get("method") == MCP_SERVER_INITIALIZED:
                name, sid = params.get("serverName"), params.get("sessionId")
                if isinstance(name, str) and isinstance(sid, str) and \
                        len(self._mcp_ready) < _MAX_MCP_READY:
                    self._mcp_ready.add((sid, name))
                    self._cv.notify_all()
                return
            turn = self._turn
            if turn is None or params.get("sessionId") != turn.session_id:
                return
            if msg.get("method") == "session/update":
                self._on_update(turn, params.get("update"))
            elif msg.get("method") == "_kiro.dev/metadata":
                self._on_metering(turn, params.get("meteringUsage"))
            self._cv.notify_all()

    def _on_update(self, turn: _Turn, update: Any) -> None:  # holds self._cv
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content")
            if isinstance(content, dict) and content.get("type") == "text" and \
                    isinstance(content.get("text"), str) and turn.overflow is None:
                size = len(content["text"].encode("utf-8", "replace"))
                if turn.text_bytes + size > self.max_text_bytes:
                    turn.overflow = f"answer text over {self.max_text_bytes} bytes"
                else:
                    turn.text.append(content["text"])
                    turn.text_bytes += size
        elif kind in ("tool_call", "tool_call_update"):
            if turn.observer is not None:
                try:
                    turn.observer(update)
                except Exception:  # noqa: BLE001 - diagnostics never decide a turn
                    pass
            self._on_tool_update(turn, update)

    def _settle(self, turn: _Turn, call_id: Any, tool: Mapping) -> None:  # holds self._cv
        """A permission request settles a tool call: what it showed (over what
        updates showed before) is the baseline later updates are compared with."""
        if call_id not in turn.asked and len(turn.asked) >= MAX_TOOL_CALLS_PER_TURN:
            return  # not settled: judged as run without asking (fail closed)
        base = {"kind": turn.kinds.get(call_id), **(turn.tools.get(call_id) or {})}
        for key in ("kind", "locations", "rawInput"):
            if key in tool:
                base[key] = tool[key]
        base.pop("title", None)
        turn.asked[call_id] = base
        turn.deviated.discard(call_id)
        turn.judged[call_id] = len(turn.revisions.get(call_id, ()))

    def _on_tool_update(self, turn: _Turn, update: dict) -> None:  # holds self._cv
        """Track a tool call. One the runtime runs without asking (no permission
        request settled it, or an update shows other input than the request
        did) is judged on every revision of its kind and input once it shows it
        ran (any status but ``pending``, or output), and whole at a final status
        and at the end of the turn."""
        call_id = update.get("toolCallId")
        if not isinstance(call_id, (str, int)) or isinstance(call_id, bool):
            kind_name = update.get("kind") if isinstance(update.get("kind"), str) else ""
            title = _shown_text(update.get("title"), _TITLE_CAP)
            self._block({"kind": kind_name[:100] or "unknown", "target": title,
                         "reason": "tool call update without a tool call id",
                         "title": title, "input_keys": _input_keys(update)},
                        drop="the runtime reported a tool call it did not identify")
            return
        if call_id not in turn.kinds and len(turn.kinds) >= MAX_TOOL_CALLS_PER_TURN:
            if turn.overflow is None:
                turn.overflow = f"more than {MAX_TOOL_CALLS_PER_TURN} tool calls"
            return
        settled = call_id in turn.asked and call_id not in turn.deviated
        if settled:
            base = turn.asked[call_id]
            if any(key in update and update[key] != base.get(key)
                   for key in ("kind", "locations", "rawInput")):
                # the call shows other input than the permission request did
                turn.deviated.add(call_id)
                turn.judged[call_id] = len(turn.revisions.get(call_id, ()))
                settled = False
        before_kind = turn.kinds.get(call_id)
        if isinstance(update.get("kind"), str):
            turn.kinds[call_id] = update["kind"]
        else:
            turn.kinds.setdefault(call_id, None)
        kind_now = turn.kinds[call_id]
        info = turn.tools.setdefault(call_id, {})
        changed = kind_now != before_kind
        for key in ("locations", "rawInput", "title"):
            if key in update:
                if key != "title" and (key not in info or info[key] != update[key]):
                    changed = True
                info[key] = update[key]
        if changed:
            revisions = turn.revisions.setdefault(call_id, [])
            if len(revisions) < _MAX_PATHS:
                revisions.append((kind_now, dict(info)))
            else:  # too many rewrites to keep: judge the latest in place of one
                revisions[-1] = (kind_now, dict(info))
                turn.judged[call_id] = min(turn.judged.get(call_id, 0), len(revisions) - 1)
        if settled:
            return
        status = update.get("status")
        ran = status not in _NOT_RUN_STATUSES or bool(update.get("content")) or \
            update.get("rawOutput") is not None
        if ran and call_id not in turn.ran:
            turn.ran.add(call_id)
            if kind_now in UNASKED_READ_KINDS and call_id not in turn.reads:
                turn.reads.add(call_id)  # the runtime read or searched without asking
                if turn.cap is not None and len(turn.reads) > turn.cap:
                    turn.cap_hit = True
        if call_id in turn.ran:
            self._judge_revisions(turn, call_id)
            if status not in _RUNNING_STATUSES:
                self._judge(turn, call_id, kind_now, info, partial=False)

    def _judge_unsettled(self, turn: _Turn) -> None:  # holds self._cv
        """End of the turn: every tool call no permission request settled is
        judged whole, whatever status it reached (fail closed)."""
        for call_id in list(turn.kinds):
            if call_id in turn.asked and call_id not in turn.deviated:
                continue
            self._judge_revisions(turn, call_id)
            self._judge(turn, call_id, turn.kinds.get(call_id),
                        turn.tools.get(call_id) or {}, partial=False)

    def _judge_revisions(self, turn: _Turn, call_id: Any) -> None:  # holds self._cv
        revisions = turn.revisions.get(call_id, ())
        for kind, info in revisions[turn.judged.get(call_id, 0):]:
            self._judge(turn, call_id, kind, info, partial=True)
        turn.judged[call_id] = len(revisions)

    def _judge(self, turn: _Turn, call_id: Any, kind: Any, info: Mapping,
               partial: bool) -> None:  # holds self._cv
        """A tool the runtime ran without asking cannot be refused; unless it is
        a read or search inside the snapshot, record it (once per call) and drop
        the turn."""
        if call_id in turn.blocked:
            return
        if turn.judge is not None:
            why = turn.judge(call_id, kind, info, turn.policy.root, turn.session_cwd,
                             partial)
        else:
            why = unasked_tool_problem(kind, info, turn.policy.root, turn.session_cwd,
                                       partial=partial)
        if why is None:
            return
        turn.blocked.add(call_id)
        kind_name = kind[:100] if isinstance(kind, str) and kind else "unknown"
        if kind == "read":
            root = turn.policy.root
            shown = [p for p in _visible_paths(info)
                     if root is None or _path_problem(p, root, turn.session_cwd) is not None]
            if shown:
                drop = "the runtime read outside the snapshot"
            elif "input refused" in why:
                drop = "the runtime read with input that is not a plain read"
                shown = [json.dumps(info.get("rawInput"), default=str)]
            else:
                drop = "the runtime read a file it did not name"
        elif kind == "search":
            shown = _visible_paths(info)
            raw = info.get("rawInput")
            if isinstance(raw, Mapping) and isinstance(raw.get("include"), (str, list)):
                inc = raw["include"]
                shown += [g for g in (inc if isinstance(inc, list) else [inc])
                          if isinstance(g, str)]
            drop = "the runtime searched outside the snapshot"
        else:
            # A title is agent-chosen text: it names the call in the record and
            # never allows it ("Goal complete" of kind other is dropped too).
            shown = _visible_paths(info)
            title = _shown_text(info.get("title"), _TITLE_CAP)
            if not shown and title:
                shown = [title]
            keys = _input_keys(info)
            drop = (f"the runtime ran a tool without asking (kind {kind_name}, title "
                    f"{title!r}, input keys: {', '.join(keys) or 'none'})")
        self._block({"kind": kind_name, "target": ", ".join(shown)[:_TEXT_CAP],
                     "reason": why[:_TEXT_CAP],
                     "title": _shown_text(info.get("title"), _TITLE_CAP),
                     "input_keys": _input_keys(info)}, drop=drop)

    def _on_metering(self, turn: _Turn, usage: Any) -> None:  # holds self._cv
        if usage is None:
            return  # contextUsagePercentage only: not a cost report
        if not isinstance(usage, list):
            turn.metering_bad = True
            return
        for entry in usage:
            unit = entry.get("unit") if isinstance(entry, dict) else None
            if not isinstance(unit, str) or not unit.lower().startswith("credit"):
                continue
            value = entry.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float)) or \
                    not math.isfinite(value) or value < 0:
                turn.metering_bad = True
                continue
            turn.credits += float(value)
            turn.metered = True
            turn.last_metering = time.monotonic()


# Places whose mere mention in a refused request drops the turn: the process
# table and environment, and where credentials are usually kept.
SENSITIVE = re.compile(
    r"/proc(?:/|\b)|/sys/|environ|\bprintenv\b|\benv\b|\.aws\b|\.ssh\b|"
    r"\.netrc|\.git-credentials|\.config/gh|\.docker/config|\.kiro\b|credential|"
    r"/run/secrets|\$\{?[A-Za-z_]*(?:KEY|TOKEN|SECRET|PASSWORD)",
    re.IGNORECASE)


def _unhide(text: str) -> str:
    """``text`` with every run of characters in :data:`_HIDDEN_CATEGORIES` made
    one space, so a record cannot hold a line break or reorder how it reads."""
    out: list[str] = []
    hidden = False
    for ch in text:
        if unicodedata.category(ch) in _HIDDEN_CATEGORIES:
            if not hidden:
                out.append(" ")
            hidden = True
        else:
            out.append(ch)
            hidden = False
    return "".join(out)


def _shown_text(text: Any, cap: int) -> str:
    """Agent-chosen text (a tool's title, a rawInput key name) for a record:
    control, format (bidi, zero-width) and separator characters become spaces
    (:func:`_unhide`), URL credentials are removed, it is cut to
    ``cap`` characters, and if the secret scan (the run's scanner, or the token
    shapes when none is active) finds anything in it, whole or cut, only the
    kind of secret is kept. Records are scanned again when written; withholding
    here keeps an agent from stopping the run by putting a token in a title."""
    from agentic_bbtg.guardrails import secrets
    if not isinstance(text, str):
        return ""
    scanner = secrets.current() or secrets.Scanner()
    kind = scanner.find(text)
    shown = secrets.redact_urls(_unhide(text)).strip()
    if len(shown) > cap:
        shown = shown[:cap] + "\u2026"
    kind = kind or scanner.find(shown)
    if kind is not None:
        return f"[withheld: holds a {kind}]"
    return shown


def _input_keys(info: Mapping) -> list[str]:
    """The key names of a tool call's ``rawInput`` (never its values), each
    through :func:`_shown_text`; at most :data:`_MAX_KEYS`, then a count."""
    raw = info.get("rawInput") if isinstance(info, Mapping) else None
    if not isinstance(raw, Mapping):
        return []
    keys = [_shown_text(str(k), _KEY_CAP) for k in list(raw)[:_MAX_KEYS]]
    if len(raw) > _MAX_KEYS:
        keys.append(f"+{len(raw) - _MAX_KEYS} more")
    return keys


def _sensitive(text: Any) -> bool:
    return isinstance(text, str) and bool(SENSITIVE.search(text))


def _option(options: list, kinds: tuple[str, ...]) -> Any:
    for kind in kinds:
        for opt in options:
            if isinstance(opt, dict) and opt.get("kind") == kind and \
                    isinstance(opt.get("optionId"), str):
                return opt["optionId"]
    return None


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _prompt_text(req: RunnerRequest) -> str:
    schema = schemas.load(req.schema_name)
    return (
        f"{req.instructions}\n\nInputs (JSON):\n"
        + json.dumps(req.inputs, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n\nYou may only read files in the working directory. Do not write files, "
        "run commands or fetch anything. Answer with exactly one JSON value that "
        f"matches the JSON Schema '{req.schema_name}' below, with no text before or "
        "after it.\n\nJSON Schema:\n"
        + json.dumps(schema, ensure_ascii=False)
    )
