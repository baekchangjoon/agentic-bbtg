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
* **Permissions** (:class:`PermissionPolicy`, deny by default). Only a tool call
  of kind ``read`` whose every path resolves inside the snapshot is allowed, once
  (``allow_once``; never ``allow_always``). Writes, commands, fetches, unknown
  kinds, reads with no path and reads outside the snapshot are rejected. The
  agent's calls to client methods (``fs/*``, ``terminal/*``, anything else) get
  JSON-RPC error -32601. Every refusal is guardrail-block material: it goes to
  ``on_block`` (called in the thread that runs :meth:`AcpRunner.prompt`) and to
  the turn's ``denied_requests``. If ``on_block`` raises, the turn is cancelled
  and :class:`RunnerError` is raised (records fail closed).
* **Read cap.** ``read_requests_per_prompt`` (the smaller of the runner's and
  the request's ``limits``). Reads are counted once per tool call id: an allowed
  read permission, or a read tool call the runtime ran without asking (kiro
  trusts its read tool). A read asked for at the cap is rejected; reaching the
  cap either way cancels that prompt only (not sticky): the turn comes back with
  ``cancelled=True``. A read the runtime ran without asking can pass the cap by
  one before the cancel lands.
* **Credits.** Summed from ``meteringUsage`` entries whose unit is a credit.
  kiro sends them only at the end of a turn, after the prompt's response (0단계
  PoC), so the runner waits up to ``metering_wait_sec`` for them. No metering, or
  a malformed one, leaves the turn's cost unknown (``Usage.unknown``: credits
  ``None``, one unknown turn). Token counts are never reported (``None``).
* **Cancel.** :meth:`cancel` (any thread) is sticky until :meth:`reset_cancel`
  or :meth:`start`. A turn in flight gets ``session/cancel``; if the agent has
  not answered within ``cancel_grace_sec`` its whole process group is killed
  (SIGTERM, then SIGKILL after ``term_grace_sec``; the agent runs with
  ``start_new_session=True``). A killed agent is started again by the next
  :meth:`start` or :meth:`prompt`.
* **Time.** ``prompt_timeout_sec`` (the smaller of the runner's and the
  request's): past it the turn is cancelled the same way and
  :class:`RunnerTimeout` is raised. A deadline of 0 sends nothing.
* **Trust flags.** A command with a flag that makes the runtime run tools
  without asking (:data:`TRUST_FLAGS`, :data:`TRUST_FLAG_VALUES`) is refused
  with :class:`TrustFlagError` before anything starts.

Failures of the agent process (cannot start, exits, breaks the protocol, a
JSON-RPC error answer to the prompt) raise :class:`RunnerTransportError` with the
turn's usage. The agent's stderr is discarded; prompts are not logged.
``on_progress`` is not used: kiro reports cost only at the end of a turn.
"""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import threading
import time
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
DEFAULT_STARTUP_TIMEOUT_SEC = 60.0
DEFAULT_PROMPT_TIMEOUT_SEC = 600.0

# Flags that make a runtime run tools without asking, compared case-insensitively
# by name (``--flag`` and ``--flag=value``). kiro-cli: --trust-all-tools,
# --trust-tools. Claude Code / claude-agent-acp: --dangerously-skip-permissions,
# --allow-dangerously-skip-permissions. Gemini CLI: --yolo. Codex CLI:
# --dangerously-bypass-approvals-and-sandbox, --full-auto. Generic spellings:
# the rest.
TRUST_FLAGS = frozenset({
    "--trust-all-tools", "--trust-tools", "--trust-all",
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--yolo", "--dangerously-bypass-approvals-and-sandbox", "--full-auto",
    "--auto-approve", "--approve-all", "--allow-all-tools", "--accept-all",
})
# Flags refused only with these values (Claude Code --permission-mode, Gemini CLI
# --approval-mode).
TRUST_FLAG_VALUES = {
    "--permission-mode": frozenset({"bypasspermissions", "acceptedits"}),
    "--approval-mode": frozenset({"yolo", "auto_edit", "auto-edit"}),
}

# rawInput keys whose values are paths; every one must be inside the snapshot.
_PATH_KEYS = frozenset({
    "path", "paths", "file", "files", "file_path", "filepath", "filePath",
    "abs_path", "absolutePath", "absolute_path", "dir", "dir_path", "directory",
    "target", "uri",
})
_NOTHING_SENT = Usage(0.0, None, None, 0.0)
_TEXT_CAP = 300  # characters of a target kept in guardrail-block material

BlockCallback = Callable[[dict], None]


class TrustFlagError(ValueError):
    """The runtime command turns off the runtime's permission prompts."""


def trust_flags_in(command: Sequence[str]) -> list[str]:
    """The trust/auto-approve flags found in ``command`` (lower-cased names).

    Each argument is also split on whitespace, so ``sh -c "kiro-cli acp
    --trust-all-tools"`` is caught too.
    """
    words = [w for arg in command for w in str(arg).split()]
    found = []
    for i, word in enumerate(words):
        name, eq, value = word.lower().partition("=")
        if name in TRUST_FLAGS:
            found.append(name)
        elif name in TRUST_FLAG_VALUES:
            if not eq:
                value = words[i + 1].lower() if i + 1 < len(words) else ""
            if value in TRUST_FLAG_VALUES[name]:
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

    Paths are resolved when the decision is made (``os.path.realpath``): ``..``,
    absolute paths and symlinks that lead outside are rejected, and so is a
    sibling that only shares the prefix (``/x/snap2`` for ``/x/snap``). A
    relative path is taken from the snapshot, which is the session's ``cwd``.
    Paths starting with ``~``, holding ``$``, a NUL byte or a URI scheme are
    rejected as the agent might expand them. ``snapshot_dir=None`` rejects all.
    """

    def __init__(self, snapshot_dir: str | os.PathLike | None) -> None:
        self.snapshot_dir = None if snapshot_dir is None else os.path.abspath(snapshot_dir)

    @property
    def root(self) -> str | None:
        """The snapshot's real path now, or ``None``."""
        return None if self.snapshot_dir is None else os.path.realpath(self.snapshot_dir)

    def decide(self, request: Mapping) -> str:
        """``"allow"`` or ``"reject"`` for a ``session/request_permission`` params."""
        return self.judge(request).verdict

    def judge(self, request: Mapping) -> Decision:
        tool = request.get("toolCall") if isinstance(request, Mapping) else None
        if not isinstance(tool, Mapping):
            return Decision(REJECT, "unknown", "", "permission request without a tool call")
        kind = tool.get("kind")
        kind_name = kind[:100] if isinstance(kind, str) and kind else "unknown"
        paths, bad = _tool_paths(tool)
        title = tool.get("title") if isinstance(tool.get("title"), str) else ""
        target = (", ".join(paths) if paths else title)[:_TEXT_CAP]
        if kind != "read":
            return Decision(REJECT, kind_name, target,
                            f"only reads inside the snapshot are allowed (kind {kind_name})")
        root = self.root
        if root is None:
            return Decision(REJECT, kind_name, target, "no snapshot for this prompt")
        if bad:
            return Decision(REJECT, kind_name, target, "read with a malformed path")
        if not paths:
            return Decision(REJECT, kind_name, target, "read with no path")
        for path in paths:
            if not _inside(path, root):
                return Decision(REJECT, kind_name, target,
                                f"read outside the snapshot: {path[:_TEXT_CAP]}")
        return Decision(ALLOW, kind_name, target, "read inside the snapshot")


def _tool_paths(tool: Mapping) -> tuple[list[str], bool]:
    """Paths named by a tool call (locations and rawInput); ``bad`` if any is not text."""
    paths: list[str] = []
    bad = False
    locations = tool.get("locations")
    if locations is not None:
        if not isinstance(locations, list):
            bad = True
        else:
            for loc in locations:
                p = loc.get("path") if isinstance(loc, Mapping) else None
                if isinstance(p, str):
                    paths.append(p)
                else:
                    bad = True

    def walk(node: Any, depth: int) -> None:
        nonlocal bad
        if depth > 20:
            bad = True
            return
        if isinstance(node, Mapping):
            for key, value in node.items():
                if key in _PATH_KEYS:
                    for v in (value if isinstance(value, list) else [value]):
                        if isinstance(v, str):
                            paths.append(v)
                        elif v is not None:
                            bad = True
                else:
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)

    walk(tool.get("rawInput"), 0)
    return paths, bad


def _inside(path: str, root: str) -> bool:
    if not path or "\x00" in path or path.startswith("~") or "$" in path:
        return False
    if "://" in path or path.lower().startswith("file:"):
        return False
    full = path if os.path.isabs(path) else os.path.join(root, path)
    real = os.path.realpath(full)
    base = root.rstrip(os.sep) + os.sep
    return real == root or real.startswith(base)


@dataclass
class _Conn:
    """One agent process and what its reader thread collected."""

    proc: subprocess.Popen
    responses: dict = field(default_factory=dict)
    eof: bool = False
    reader: threading.Thread | None = None


@dataclass
class _Turn:
    session_id: str
    policy: PermissionPolicy
    cap: int | None
    text: list[str] = field(default_factory=list)
    reads: set = field(default_factory=set)       # tool call ids counted as reads
    kinds: dict = field(default_factory=dict)     # tool call id -> kind
    denied_ids: set = field(default_factory=set)
    denied: list[dict] = field(default_factory=list)
    cap_hit: bool = False
    credits: float = 0.0
    metered: bool = False
    metering_bad: bool = False


class AcpRunner:
    """A runner over ACP. See the module docstring for the rules it enforces.

    ``policy`` fixes the snapshot for every prompt (a request naming another
    snapshot is refused); without it each prompt gets
    ``PermissionPolicy(req.snapshot_dir)``. ``cwd`` is the agent process's
    working directory, and the session's when the request has no snapshot.
    """

    def __init__(self, command: Sequence[str], cwd: str | os.PathLike,
                 policy: PermissionPolicy | None = None, *,
                 on_block: BlockCallback | None = None,
                 cancel_grace_sec: float = DEFAULT_CANCEL_GRACE_SEC,
                 term_grace_sec: float = DEFAULT_TERM_GRACE_SEC,
                 prompt_timeout_sec: float = DEFAULT_PROMPT_TIMEOUT_SEC,
                 read_requests_per_prompt: int | None = None,
                 metering_wait_sec: float = DEFAULT_METERING_WAIT_SEC,
                 startup_timeout_sec: float = DEFAULT_STARTUP_TIMEOUT_SEC,
                 env: Mapping[str, str] | None = None) -> None:
        if isinstance(command, (str, bytes)) or not command or \
                not all(isinstance(c, str) and c for c in command):
            raise ValueError("ACP command must be a non-empty list of strings")
        flags = trust_flags_in(command)
        if flags:
            raise TrustFlagError(
                f"refusing to start an ACP runtime with {', '.join(sorted(set(flags)))}: "
                "tool permissions must be decided by the orchestrator")
        for name, value in (("cancel_grace_sec", cancel_grace_sec),
                            ("term_grace_sec", term_grace_sec),
                            ("metering_wait_sec", metering_wait_sec)):
            if not value >= 0:
                raise ValueError(f"{name} must be >= 0")
        if not startup_timeout_sec > 0 or not prompt_timeout_sec >= 0:
            raise ValueError("startup_timeout_sec must be > 0 and prompt_timeout_sec >= 0")
        if read_requests_per_prompt is not None and read_requests_per_prompt < 0:
            raise ValueError("read_requests_per_prompt must be >= 0")
        self.command = list(command)
        self.cwd = Path(cwd)
        self.policy = policy
        self.on_block = on_block
        self.cancel_grace_sec = float(cancel_grace_sec)
        self.term_grace_sec = float(term_grace_sec)
        self.prompt_timeout_sec = float(prompt_timeout_sec)
        self.read_requests_per_prompt = read_requests_per_prompt
        self.metering_wait_sec = float(metering_wait_sec)
        self.startup_timeout_sec = float(startup_timeout_sec)
        self.env = None if env is None else dict(env)
        self._cv = threading.Condition()
        self._proc_lock = threading.RLock()   # spawn and kill
        self._write_lock = threading.Lock()
        self._conn: _Conn | None = None
        self._turn: _Turn | None = None
        self._blocks: list[tuple[str, dict]] = []
        self._next_id = 0
        self._cancelled = False
        self._closed = False

    # -- Runner protocol -------------------------------------------------------

    def start(self) -> None:
        """Start the agent if it is not running, and clear a previous cancel."""
        if self._closed:
            raise RunnerError("ACP runner is closed", usage=_NOTHING_SENT)
        self.reset_cancel()
        self._ensure_process()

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

        conn = self._ensure_process()
        started = time.monotonic()
        session_cwd = policy.root or os.path.realpath(self.cwd)
        res = self._call(conn, "session/new", {"cwd": session_cwd, "mcpServers": []})
        sid = (res.get("result") or {}).get("sessionId") if isinstance(res, dict) else None
        if not isinstance(sid, str) or not sid:
            raise RunnerTransportError("ACP session/new gave no sessionId", usage=_NOTHING_SENT)

        turn = _Turn(sid, policy, cap)
        with self._cv:
            self._turn = turn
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
        """Kill the agent's process group now and join the reader thread."""
        with self._cv:
            self._closed = True
            self._cancelled = True
            self._cv.notify_all()
        self._kill()

    # -- turn ------------------------------------------------------------------

    def _run_turn(self, conn: _Conn, turn: _Turn, text: str, started: float,
                  timeout: float) -> RunnerTurn:
        rid = self._send_request(conn, "session/prompt", {
            "sessionId": turn.session_id, "prompt": [{"type": "text", "text": text}]})
        deadline = started + timeout
        reason: str | None = None  # block-error | closed | cancel | cap | timeout
        block_error: BaseException | None = None
        cancel_sent: float | None = None
        killed = False
        response = None
        while True:
            for material in self._take_blocks(turn.session_id):
                try:
                    if self.on_block is not None:
                        self.on_block(dict(material))
                except Exception as exc:  # records fail closed: stop the turn
                    block_error = block_error or exc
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
            if reason is None:
                reason = self._stop_reason(turn, block_error, False)

        if not killed and not conn.eof:
            self._wait_metering(conn, turn)
        for material in self._take_blocks(turn.session_id):
            try:
                if self.on_block is not None:
                    self.on_block(dict(material))
            except Exception as exc:
                block_error = block_error or exc
        seconds = time.monotonic() - started
        with self._cv:
            credits_known = turn.metered and not turn.metering_bad and not killed
            usage = (Usage(turn.credits, None, None, seconds) if credits_known
                     else Usage.unknown(seconds))
            answer = "".join(turn.text)
            denied = tuple(dict(d) for d in turn.denied)
            reads = len(turn.reads)
        if block_error is not None:
            raise RunnerError(f"guardrail-block callback failed, turn stopped: {block_error}",
                              usage=usage) from block_error
        if reason == "timeout":
            raise RunnerTimeout(f"ACP prompt passed {timeout:g}s", usage=usage)
        cancelled = reason is not None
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
        if turn.cap_hit:
            return "cap"
        if past_deadline:
            return "timeout"
        return None

    def _wait_metering(self, conn: _Conn, turn: _Turn) -> None:
        """kiro reports credits after the prompt's answer: wait a little for them."""
        end = time.monotonic() + self.metering_wait_sec
        with self._cv:
            while not turn.metered and not self._closed and not conn.eof:
                left = end - time.monotonic()
                if left <= 0:
                    return
                self._cv.wait(left)

    def _take_blocks(self, sid: str) -> list[dict]:
        with self._cv:
            mine = [m for s, m in self._blocks if s == sid]
            self._blocks = [b for b in self._blocks if b[0] != sid]
        return mine

    def _policy_for(self, req: RunnerRequest) -> PermissionPolicy:
        if self.policy is None:
            return PermissionPolicy(req.snapshot_dir)
        if req.snapshot_dir is not None and self.policy.snapshot_dir is not None and \
                os.path.realpath(req.snapshot_dir) != self.policy.root:
            raise RunnerError("request snapshot differs from the runner's fixed snapshot",
                              usage=_NOTHING_SENT)
        return self.policy

    # -- process ---------------------------------------------------------------

    def _ensure_process(self) -> _Conn:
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
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    start_new_session=True, env=self.env)
            except OSError as exc:
                raise RunnerTransportError(
                    f"cannot start ACP agent {self.command[0]!r}: {exc.strerror or exc}",
                    usage=_NOTHING_SENT) from None
            conn = _Conn(proc)
            conn.reader = threading.Thread(target=self._read_loop, args=(conn,),
                                           name="acp-reader", daemon=True)
            self._conn = conn
            conn.reader.start()
        try:
            self._call(conn, "initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                       "terminal": False}})
        except RunnerError:
            self._kill()
            raise
        return conn

    def _kill(self) -> None:
        """Kill the agent's process group (TERM, then KILL) and join its reader."""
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
            reader = conn.reader
            if reader is not None and reader is not threading.current_thread():
                reader.join(5)
            # A process that left the group can keep the pipe open; closing it
            # under a blocked reader would block too, so leave that reader be.
            if reader is None or not reader.is_alive():
                try:
                    proc.stdout.close()
                except (OSError, ValueError):
                    pass
            with self._cv:
                conn.eof = True
                self._conn = None
                self._cv.notify_all()

    # -- JSON-RPC --------------------------------------------------------------

    def _write(self, conn: _Conn, msg: dict) -> None:
        line = json.dumps(msg, ensure_ascii=False)
        with self._write_lock:
            try:
                conn.proc.stdin.write(line + "\n")
                conn.proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise RunnerTransportError(f"cannot write to ACP agent: {exc}",
                                           usage=Usage.unknown()) from None

    def _send_request(self, conn: _Conn, method: str, params: dict) -> int:
        with self._cv:
            self._next_id += 1
            rid = self._next_id
        self._write(conn, {"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return rid

    def _call(self, conn: _Conn, method: str, params: dict) -> dict:
        """A request answered within ``startup_timeout_sec`` (setup calls only)."""
        try:
            rid = self._send_request(conn, method, params)
        except RunnerTransportError as exc:
            raise RunnerTransportError(str(exc), usage=_NOTHING_SENT) from None
        end = time.monotonic() + self.startup_timeout_sec
        with self._cv:
            while rid not in conn.responses:
                left = end - time.monotonic()
                if conn.eof or self._closed or left <= 0:
                    why = "exited" if conn.eof else "closed" if self._closed else "timed out"
                    raise RunnerTransportError(f"ACP {method} {why}", usage=_NOTHING_SENT)
                self._cv.wait(left)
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
        try:
            for line in conn.proc.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" in msg and "id" in msg:
                    self._answer(conn, msg)
                elif "method" in msg:
                    self._on_notification(msg)
                elif "id" in msg:
                    with self._cv:
                        conn.responses[msg["id"]] = msg
                        self._cv.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with self._cv:
                conn.eof = True
                self._cv.notify_all()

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
            self._block(sid, {"kind": str(method)[:100] or "unknown",
                              "target": str(target)[:_TEXT_CAP],
                              "reason": "client methods are not offered (-32601)"})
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
        decision = (turn.policy if turn is not None else PermissionPolicy(None)).judge(params)
        tool = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        call_id = tool.get("toolCallId")
        call_key = call_id if isinstance(call_id, (str, int)) else None
        options = params.get("options") if isinstance(params.get("options"), list) else []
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
        if turn is not None and call_key is not None:
            with self._cv:
                turn.denied_ids.add(call_key)
        self._block(sid, decision.material)
        option = _option(options, ("reject_once", "reject_always"))
        if option is not None:
            return {"outcome": "selected", "optionId": option}
        return {"outcome": "cancelled"}

    def _block(self, sid: str, material: dict) -> None:
        with self._cv:
            if self._turn is not None and self._turn.session_id == sid:
                self._turn.denied.append(dict(material))
            self._blocks.append((sid, dict(material)))
            self._cv.notify_all()

    def _on_notification(self, msg: dict) -> None:
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        with self._cv:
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
                    isinstance(content.get("text"), str):
                turn.text.append(content["text"])
        elif kind in ("tool_call", "tool_call_update"):
            call_id = update.get("toolCallId")
            if not isinstance(call_id, (str, int)):
                return
            if isinstance(update.get("kind"), str):
                turn.kinds[call_id] = update["kind"]
            ran = update.get("status") in ("in_progress", "completed")
            if ran and turn.kinds.get(call_id) == "read" and call_id not in turn.reads \
                    and call_id not in turn.denied_ids:
                turn.reads.add(call_id)  # the runtime read without asking
                if turn.cap is not None and len(turn.reads) > turn.cap:
                    turn.cap_hit = True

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
