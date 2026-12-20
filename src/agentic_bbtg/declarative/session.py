"""One agent session of run-declarative: profile check, one prompt, watching, cancel.

The agent (kiro-cli over ACP) is started with the guard profile
(:func:`agentic_bbtg.runners.kiro.guard_profile`): kiro's read and search tools
plus the guard tools of the MCP server ``bbtg-guard``, which kiro itself starts
as a child (the proxy). :func:`run_session` owns the whole life of that agent:

* **Process directory.** A new temporary directory holds
  ``.kiro/agents/agentic-bbtg-guard.json``; the agent process runs there. The ACP
  session's ``cwd`` is the snapshot, and ``session/new`` passes no MCP server.
* **Two checks before the prompt** (kiro's ``agent validate`` accepts almost
  anything, so the profile is checked on the live session): ``session/new`` must
  answer ``modes.currentModeId == agentic-bbtg-guard``, and the ``/tools``
  command (``_kiro.dev/commands/execute``) must list exactly ``read``, ``grep``,
  ``glob`` (built in) and the guard tools (from ``mcp:bbtg-guard``), all
  ``allowed``. Anything else ends the session as ``profile-mismatch`` with no
  prompt sent. MCP servers start after ``session/new``: instead of a fixed
  sleep the session waits for kiro's ``_kiro.dev/mcp/server_initialized`` for
  ``bbtg-guard`` (bounded by ``mcp_ready_wait_sec``), then asks for the list;
  while only guard tools are missing it asks again for ``tools_settle_sec``.
* **One prompt**, sent as given (no JSON instruction, no schema appended).
* **Tool calls** are judged from the session updates (kiro runs its tools
  without asking). Reads: the per-prompt runner's snapshot check, unchanged.
  Searches: the same check, except that an input key the runner does not know
  is not a problem by itself (see :func:`_search_problem`). Any other kind:
  allowed only when :func:`is_guard_call` finds the guard server and one guard
  tool in it. A violation is reported to ``on_block``, the session is cancelled
  and ends as ``violation``. There is no read cap.
* **Time.** Past ``timeout_sec`` (counted from the start of the agent) the
  session gets ``session/cancel``; an agent that does not answer within
  ``cancel_grace_sec`` has its process group killed. Status ``cancelled``.
* **Cleanup on every path.** The agent runs in its own process group; its MCP
  proxy is its child and stays in that group. At the end the group is killed
  (whatever is left of it) and checked to be empty, and the process directory
  is removed.

Connection, cancel, kill and metering are :class:`~agentic_bbtg.runners.acp.AcpRunner`'s
(:meth:`~agentic_bbtg.runners.acp.AcpRunner.session`). A failure of the agent
process or of ``on_block`` raises as it does there (``RunnerTransportError``,
``RunnerError``), after cleanup. This module knows nothing of the guard or its
server: the caller builds ``profile`` (with the proxy command) and names the
guard tools.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Callable, Literal, Mapping, Sequence

from agentic_bbtg.runners import acp, kiro
from agentic_bbtg.runners.base import RunnerError, RunnerTimeout, RunnerTransportError

TOOLS_METHOD = "_kiro.dev/commands/execute"
BUILT_IN_SOURCE = "built-in"
DEFAULT_MCP_READY_WAIT_SEC = 15.0
DEFAULT_TOOLS_SETTLE_SEC = 2.0
_TOOLS_POLL_SEC = 0.25
_GROUP_GONE_WAIT_SEC = 5.0
_NAME_CAP = 60    # characters of a tool or mode name kept in a reason
_MAX_NAMES = 40   # names kept in a reason
_MAX_DEPTH = 5

# How a tool call's title may name the guard server and one tool, and nothing
# else: "bbtg-guard/facts", "@bbtg-guard/facts", "mcp:bbtg-guard/facts",
# "bbtg-guard___facts", ... The tool part is checked against the guard tools.
# kiro-cli 2.37.1 was measured to send "Running: @bbtg-guard/<tool>" (run
# decl-live-2), so that fixed prefix is accepted too.
_GUARD_TITLE = re.compile(
    rf"(?:Running: )?(?:@|mcp:)?{re.escape(kiro.GUARD_MCP_SERVER)}"
    rf"(?:/|___|__|::|:|\.)([A-Za-z0-9][A-Za-z0-9_-]*)")
_SERVER_KEYS = ("server", "serverName", "server_name", "mcpServer", "mcp_server")
_TOOL_KEYS = ("tool", "toolName", "tool_name", "name")
# ACP tool kinds that say the tool itself changes or reaches something. A guard
# tool is an MCP tool; a call that shows one of these kinds is not taken for one.
_DIRECT_EFFECT_KINDS = frozenset({"execute", "edit", "delete", "move", "fetch"})
_MAX_TITLE = 500


@dataclass(frozen=True)
class SessionResult:
    """How one agent session ended.

    ``ended``: the agent finished its turn. ``cancelled``: the time limit passed
    (or the agent stopped as cancelled). ``profile-mismatch``: the live session
    is not the guard profile; no prompt was sent. ``violation``: a tool call
    outside the snapshot or outside the guard ran; the session was cancelled.
    ``credits`` is ``None`` when the agent did not report its cost (killed, or
    no metering); ``tool_calls`` counts the guard tool calls the agent reported.
    """

    status: Literal["ended", "cancelled", "profile-mismatch", "violation"]
    reason: str
    prompts_sent: int
    credits: float | None
    seconds: float
    tool_calls: int


def is_guard_call(update: Mapping, guard_tools: Sequence[str]) -> bool:
    """Whether a tool call (``kind``, ``title``, ``_meta`` as the session updates
    showed them) is a call of one guard tool of the guard's MCP server.

    A call of any kind but read and search is allowed when this says yes, so
    nothing the agent writes freely may decide it:

    * ``rawInput`` (the tool's arguments, chosen by the agent) is never read,
      at any depth, for the server or the tool.
    * ``kind`` ``execute``, ``edit``, ``delete``, ``move`` or ``fetch``: never a
      guard call, whatever the title or ``_meta`` say. No kind, ``other``,
      ``think`` or a kind not known here leaves the answer to the two rules
      below. (``read`` and ``search`` are judged before this is asked.)
    * the whole ``title`` (without surrounding blanks) is one reference and
      nothing else: an optional ``@`` or ``mcp:``, the server name, one of
      ``/``, ``___``, ``__``, ``::``, ``:``, ``.``, and a name in
      ``guard_tools``. A title with any other text around it does not count.
    * or the update's own top-level fields, or its ``_meta`` object, hold a
      server under ``server``/``serverName``/``server_name``/``mcpServer``/
      ``mcp_server`` and a tool under ``tool``/``toolName``/``tool_name``/
      ``name``; every such key present there must equal the guard server, or
      be a name in ``guard_tools``. Objects nested deeper are not read.

    A tool name alone, or the server name alone, is not enough.

    Not verified against real kiro (no prompt was ever sent with the guard
    profile), so these are guesses that the first real session must confirm:

    * the title kiro gives an MCP tool call. If it is not exactly one
      reference (say ``Running @bbtg-guard/facts``), every guard call ends the
      session as a violation: the rule fails closed, it does not let a call by.
    * the ``kind`` kiro gives an MCP tool call (``other`` is assumed). If kiro
      reports one of the five kinds above for a guard tool, the same happens.
    * whether kiro puts the server and tool in ``_meta`` or in top-level
      fields at all, and under which keys. The runner hands the judge only
      ``title``, ``locations`` and ``rawInput`` of a call today
      (``AcpRunner``), so this second source is not reached in a real session
      until the runner keeps ``_meta`` too.
    * whether the title is the runtime's own text. ACP lets the agent side
      write it; the rule assumes kiro builds an MCP call's title from the
      server and tool it really called."""
    if not isinstance(update, Mapping):
        return False
    kind = update.get("kind")
    if isinstance(kind, str) and kind in _DIRECT_EFFECT_KINDS:
        return False
    names = {name for name in guard_tools if isinstance(name, str) and name}
    title = update.get("title")
    if isinstance(title, str) and len(title) <= _MAX_TITLE:
        exact = _GUARD_TITLE.fullmatch(title.strip())
        if exact is not None and exact.group(1) in names:
            return True
    for holder in (update, update.get("_meta")):  # never rawInput: the agent writes it
        if not isinstance(holder, Mapping):
            continue
        servers = [holder[key] for key in _SERVER_KEYS if key in holder]
        tools = [holder[key] for key in _TOOL_KEYS if key in holder]
        if servers and tools and all(s == kiro.GUARD_MCP_SERVER for s in servers) and \
                all(isinstance(t, str) and t in names for t in tools):
            return True
    return False


def _extra_value_problem(value: Any, root: str, session_cwd: str | None,
                         is_path: bool, depth: int = 0) -> str | None:
    """Why the value of a search input key the runner does not know may reach
    outside the snapshot (``None``: it cannot)."""
    if value is None or isinstance(value, (bool, int, float)):
        return None
    if depth > _MAX_DEPTH:
        return "nested too deep"
    if isinstance(value, str):
        if any(c in value for c in "*?[{"):
            return acp._glob_problem(value)
        looks_like_path = is_path or value.startswith(("~", ".")) or \
            any(c in value for c in ("/", "\\", "$", "%")) or "://" in value
        return acp._path_problem(value, root, session_cwd) if looks_like_path else None
    if isinstance(value, (list, tuple)):
        if len(value) > acp._MAX_PATHS:
            return "too many values"
        for item in value:
            why = _extra_value_problem(item, root, session_cwd, is_path, depth + 1)
            if why is not None:
                return why
        return None
    if isinstance(value, Mapping):
        if len(value) > acp._MAX_PATHS:
            return "too many values"
        for key, item in value.items():
            why = _extra_value_problem(item, root, session_cwd,
                                       is_path or key in acp.PATH_KEYS, depth + 1)
            if why is not None:
                return why
        return None
    return "a value that is not JSON"


# kiro-cli 2.37.1 was measured (run decl-live-3) to add this key to the input of
# its own read tool: free text saying why the model reads. The tool does not act
# on it, so it is not judged as a path; it must be text of a bounded length.
PURPOSE_KEY = "__tool_use_purpose"
_MAX_PURPOSE = 4000


def _without_purpose(info: Mapping) -> Mapping:
    """``info`` with the runtime's purpose note taken out of ``rawInput``."""
    raw = info.get("rawInput")
    if not isinstance(raw, Mapping) or PURPOSE_KEY not in raw:
        return info
    note = raw[PURPOSE_KEY]
    if not isinstance(note, str) or len(note) > _MAX_PURPOSE:
        return info   # left in: the runner's check refuses the unknown key
    return {**info, "rawInput": {k: v for k, v in raw.items() if k != PURPOSE_KEY}}


def _search_problem(info: Mapping, root: str | None, session_cwd: str | None,
                    partial: bool) -> str | None:
    """A search run without asking, judged for a session.

    The per-prompt runner drops a turn for any search input key outside
    :data:`~agentic_bbtg.runners.acp.SEARCH_KEYS` (kiro's grep sends
    ``max_matches_per_file``, so real turns are dropped). A session keeps the
    runner's check of the known keys and of ``locations``, and lets an unknown
    key pass when its value cannot reach outside the snapshot: a number, a
    boolean, text that is not a path, or a path or glob that stays inside."""
    info = _without_purpose(info)
    raw = info.get("rawInput")
    if root is not None and isinstance(raw, Mapping) and all(isinstance(k, str) for k in raw):
        known = {key: value for key, value in raw.items() if key in acp.SEARCH_KEYS}
        for key, value in raw.items():
            if key in known:
                continue
            why = _extra_value_problem(value, root, session_cwd, key in acp.PATH_KEYS)
            if why is not None:
                return (f"search run without asking: input key "
                        f"{acp._shown_text(key, acp._KEY_CAP)} may reach outside the "
                        f"snapshot ({why})")
        info = {**info, "rawInput": known}
    return acp.unasked_tool_problem("search", info, root, session_cwd, partial=partial)


class _Judge:
    """The session's judge of tools the runtime ran without asking
    (:data:`~agentic_bbtg.runners.acp.ToolJudge`)."""

    def __init__(self, guard_tools: Sequence[str]) -> None:
        self.guard_tools = tuple(guard_tools)
        self.guard_calls: set = set()   # tool call ids judged to be guard calls

    def __call__(self, call_id: Any, kind: Any, info: Mapping, root: str | None,
                 session_cwd: str | None, partial: bool) -> str | None:
        if kind == "read":
            return acp.unasked_tool_problem(kind, _without_purpose(info), root, session_cwd,
                                            partial=partial)
        if kind == "search":
            return _search_problem(info, root, session_cwd, partial)
        if is_guard_call({**info, "kind": kind}, self.guard_tools):
            self.guard_calls.add(call_id)
            return None
        self.guard_calls.discard(call_id)
        # A call still in flight may not have shown its kind or its name yet
        # (kiro often sends the first update bare); it is judged whole at its
        # final status and at the end of the turn.
        if partial and (kind is None or
                        (info.get("title") is None and info.get("rawInput") is None)):
            return None
        name = kind[:100] if isinstance(kind, str) and kind else "unknown"
        return f"{name} tool run without asking, and it is not a guard tool"


def _shown(name: Any) -> str:
    return acp._shown_text(name, _NAME_CAP) if isinstance(name, str) else f"<{type(name).__name__}>"


def _shown_list(names: Sequence[Any]) -> str:
    shown = [_shown(name) for name in list(names)[:_MAX_NAMES]]
    if len(names) > _MAX_NAMES:
        shown.append(f"+{len(names) - _MAX_NAMES} more")
    return ", ".join(shown) or "none"


def tools_problem(reply: Any, guard_tools: Sequence[str]) -> tuple[str | None, bool]:
    """Compare the ``/tools`` answer with the guard profile.

    Returns ``(why, only_missing)``: ``why`` is ``None`` when the session offers
    exactly ``read``, ``grep``, ``glob`` (built in) and ``guard_tools`` (from the
    guard's MCP server), each once and each ``allowed``; ``only_missing`` is true
    when the one difference is guard tools not listed yet (the MCP server may
    still be starting). The shape is kiro-cli 2.37.1's:
    ``{"success": true, "data": {"tools": [{"name", "source", "status"}]}}``."""
    data = reply.get("data") if isinstance(reply, Mapping) else None
    tools = data.get("tools") if isinstance(data, Mapping) else None
    if not isinstance(reply, Mapping) or reply.get("success") is not True or \
            not isinstance(tools, list):
        return "the agent gave no tool list for the session", False
    if not all(isinstance(tool, Mapping) and isinstance(tool.get("name"), str)
               for tool in tools):
        return "the agent's tool list holds an entry without a name", False
    expected = {name: BUILT_IN_SOURCE for name in kiro.KIRO_READ_SEARCH_TOOLS}
    expected.update({name: f"mcp:{kiro.GUARD_MCP_SERVER}" for name in guard_tools})
    actual = [tool["name"] for tool in tools]
    unexpected = sorted({name for name in actual if name not in expected})
    missing = sorted(name for name in expected if name not in actual)
    twice = sorted({name for name in actual if actual.count(name) > 1})
    wrong_source = sorted(tool["name"] for tool in tools
                          if tool["name"] in expected and tool.get("source") != expected[tool["name"]])
    not_allowed = sorted(tool["name"] for tool in tools
                         if tool["name"] in expected and tool.get("status") != "allowed")
    parts = [f"{label}: {_shown_list(names)}" for label, names in (
        ("unexpected", unexpected), ("missing", missing), ("listed twice", twice),
        ("from another source", wrong_source), ("not allowed without asking", not_allowed))
        if names]
    if not parts:
        return None, False
    only_missing = bool(missing) and len(parts) == 1 and \
        all(name not in kiro.KIRO_READ_SEARCH_TOOLS for name in missing)
    why = ("session tools differ from the guard profile (" + "; ".join(parts)
           + f"); expected: {_shown_list(sorted(expected))}; "
           + f"actual: {_shown_list(sorted(actual))}")
    return why, only_missing


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # the id was reused by a group that is not ours
        return False
    return True


def _reap_group(pgid: int) -> bool:
    """Kill what is left of the agent's process group (the agent, its MCP proxy)
    and wait until the group is empty. True when it is."""
    end = time.monotonic() + _GROUP_GONE_WAIT_SEC
    while _group_alive(pgid):
        acp._killpg(pgid, signal.SIGKILL)
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)
    return True


def run_session(*, command: Sequence[str], profile: Mapping[str, Any],
                snapshot_dir: str | os.PathLike, prompt: str,
                guard_tools: Sequence[str], timeout_sec: float,
                on_block: Callable[[dict], None] | None,
                on_metering: Callable[[float], None] | None = None,
                env: Mapping[str, str] | None = None,
                on_tool_update: Callable[[dict], None] | None = None,
                cancel_grace_sec: float = acp.DEFAULT_CANCEL_GRACE_SEC,
                mcp_ready_wait_sec: float = DEFAULT_MCP_READY_WAIT_SEC,
                tools_settle_sec: float = DEFAULT_TOOLS_SETTLE_SEC,
                metering_wait_sec: float = acp.DEFAULT_METERING_WAIT_SEC,
                startup_timeout_sec: float = acp.DEFAULT_STARTUP_TIMEOUT_SEC,
                ) -> SessionResult:
    """Run one agent session with the guard profile and one prompt.

    ``command`` is the agent's argv ending in ``--agent agentic-bbtg-guard``
    (``kiro.kiro_command(cfg, profile=kiro.GUARD_PROFILE_NAME)``); ``profile`` is
    what :func:`~agentic_bbtg.runners.kiro.guard_profile` built for
    ``guard_tools`` and the proxy command. ``on_block`` gets every violation as
    guardrail-block material; ``on_metering`` gets the session's credits once,
    at its end, when the agent reported them. ``on_tool_update`` is shown every
    tool call notification as the agent sent it (diagnostics only; it decides
    nothing). See the module notes.

    :class:`ValueError` (nothing started) when the command, the profile and
    ``guard_tools`` do not agree."""
    command = list(command)
    guard_tools = list(guard_tools)
    if sorted(kiro.guard_profile_tools(profile)) != sorted(guard_tools):
        raise ValueError("the guard profile and guard_tools name different tools")
    if command[-2:] != ["--agent", kiro.GUARD_PROFILE_NAME]:
        raise ValueError(f"session command must end in '--agent {kiro.GUARD_PROFILE_NAME}'")
    if not isinstance(prompt, str) or not prompt:
        raise ValueError("session prompt is empty")
    if not os.path.isdir(snapshot_dir):
        raise ValueError("session snapshot is not a directory")

    started = time.monotonic()
    judge = _Judge(guard_tools)
    mismatch: list[str] = []

    def check_profile(setup: acp.SessionSetup) -> bool:
        why = _profile_problem(setup, guard_tools, mcp_ready_wait_sec, tools_settle_sec)
        if why is not None:
            mismatch.append(why)
        return why is None

    process_dir = tempfile.mkdtemp(prefix="agentic-bbtg-guard-")
    runner: acp.AcpRunner | None = None
    agent_pgid: int | None = None
    turn = None
    timed_out: RunnerTimeout | None = None
    failed = True
    try:
        kiro.write_guard_profile(process_dir, profile)
        runner = acp.AcpRunner(
            command, process_dir, on_block=on_block, cancel_grace_sec=cancel_grace_sec,
            read_requests_per_prompt=None, metering_wait_sec=metering_wait_sec,
            startup_timeout_sec=startup_timeout_sec, env=env,
            allowed_profile=kiro.GUARD_PROFILE_NAME)
        runner.start()
        agent_pgid = runner.pid  # the agent leads its own process group
        try:
            turn = runner.session(snapshot_dir, prompt,
                                  timeout_sec=timeout_sec - (time.monotonic() - started),
                                  judge=judge, before_prompt=check_profile,
                                  on_tool_update=on_tool_update)
        except RunnerTimeout as exc:
            timed_out = exc
        failed = False
    finally:
        prompts_sent = 0 if runner is None else runner.prompts_sent
        if runner is not None:
            runner.close()  # kills the agent's process group
        group_gone = agent_pgid is None or _reap_group(agent_pgid)
        shutil.rmtree(process_dir, ignore_errors=True)
        if not group_gone and not failed:
            raise RunnerError(f"agent process group {agent_pgid} is still running after "
                              "the session was closed", usage=None)

    seconds = time.monotonic() - started
    tool_calls = len(judge.guard_calls)
    if timed_out is not None:
        usage = timed_out.usage
        credits = usage.credits if usage is not None and usage.complete else None
        result = SessionResult("cancelled", f"session passed {timeout_sec:g}s",
                               prompts_sent, credits, seconds, tool_calls)
    elif mismatch:
        result = SessionResult("profile-mismatch", mismatch[0], prompts_sent, 0.0, seconds,
                               tool_calls)
    else:
        credits = turn.usage.credits if turn.usage.complete else None
        if turn.dropped is not None:
            status, reason = "violation", turn.dropped
        elif turn.cancelled:
            status, reason = "cancelled", "the session was cancelled"
        else:
            status, reason = "ended", ""
        result = SessionResult(status, reason, prompts_sent, credits, seconds, tool_calls)
    if on_metering is not None and prompts_sent and result.credits is not None:
        on_metering(result.credits)
    return result


def _profile_problem(setup: acp.SessionSetup, guard_tools: Sequence[str],
                     mcp_ready_wait_sec: float, tools_settle_sec: float) -> str | None:
    """Why the live session is not the guard profile (``None``: it is)."""
    modes = setup.result.get("modes")
    mode = modes.get("currentModeId") if isinstance(modes, Mapping) else None
    if mode != kiro.GUARD_PROFILE_NAME:
        return (f"agent mode is {_shown(mode) if mode is not None else 'not given'}, "
                f"expected {kiro.GUARD_PROFILE_NAME}")
    reported = setup.wait_mcp_server(kiro.GUARD_MCP_SERVER, mcp_ready_wait_sec)
    settle_end = time.monotonic() + max(0.0, tools_settle_sec)
    while True:
        try:
            reply = setup.call(TOOLS_METHOD, {"sessionId": setup.session_id,
                                              "command": {"command": "tools", "args": {}}})
        except RunnerTransportError as exc:
            return f"cannot list the session's tools: {exc}"
        why, only_missing = tools_problem(reply, guard_tools)
        if why is None:
            return None
        if not only_missing or time.monotonic() >= settle_end:
            if not reported:
                why += (f"; the agent did not report MCP server {kiro.GUARD_MCP_SERVER} "
                        f"as started within {mcp_ready_wait_sec:g}s")
            return why
        time.sleep(_TOOLS_POLL_SEC)
