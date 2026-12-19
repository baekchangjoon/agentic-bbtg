"""kiro runner: ``kiro-cli acp`` behind :class:`~agentic_bbtg.runners.acp.AcpRunner`.

Spec '에이전트 런타임: kiro-cli 기본, 공급자 독립'. The command is built from
config with an allowlist (:func:`kiro_command`), not checked against a
denylist: ``runtime.runners.kiro.command`` must be ``[<path>/kiro-cli, "acp"]``
plus only the options in :data:`ALLOWED_OPTIONS` (today ``--model <name>``),
and ``runtime.runners.kiro.model`` adds ``--model <model>``. Anything else
(``--trust-all-tools``, ``-a``, ``--agent <profile>``, a shell wrapper, another
binary, a value starting with ``-``) is refused with
:class:`~agentic_bbtg.runners.acp.TrustFlagError` before anything starts; the
ACP runner's generic denylist then runs on the result as well.

Pending owner approval: the allowlist is written from kiro-cli's documented
options; a real ``kiro-cli acp --help`` check (Task 25, with the repository owner's approval)
must confirm that ``--model`` exists for ``acp`` and that no default turns on
trusted tools. A configured ``--agent`` stays refused, because a stored profile
can trust tools by itself.

Tool profile (I-20). ``runtime.runners.kiro.tool_profile`` is ``none`` (the
default: kiro's own default agent) or ``read-search``: the runner then writes
its own agent profile (:func:`read_search_profile`: only
:data:`KIRO_READ_SEARCH_TOOLS`, no MCP servers, resources or hooks, nothing
trusted but those tools) to ``<process dir>/.kiro/agents/agentic-bbtg-read-search.json``
and adds ``--agent agentic-bbtg-read-search``. That pair is the only
``--agent`` the ACP runner lets through (``allowed_profile``); the user cannot
name a profile. With a profile the process always runs in a new empty
temporary directory of its own, never the directory it was given (the
snapshot); in the agent container the profile is mounted read-only at
``/agent/.kiro/agents`` and the process starts in ``/agent``. It is off by
default until a real kiro-cli 2.37.1 confirms the tool names, where kiro looks
for a local agent (and whether it also looks in parent directories of the
process or the session cwd), that kiro resolves relative tool paths from the
ACP session cwd, not the process cwd (with a profile they differ: the temporary
directory or ``/agent`` against the snapshot or ``/snapshot``), and that kiro
then offers no other tool.

Measured on kiro-cli 2.37.1 (``acp``): it sent no ``session/request_permission``
at all in a whole real run (rerun on phase1 eeacaa8: 11 tool calls, 4 read, 6
search and 1 ``other``, all run without asking). It runs its ``read`` and
``search`` tools so, and also a tool of no kind and no status titled "Goal
complete" (``rawInput`` keys ``command`` and ``summary``), completed 8 ms later
as kind ``other``: the runner dropped that turn (fail closed), though it was a
normal answer. So with kiro the defence is dropping a turn after the tool ran,
not refusing it before; the agent container is what actually stops a tool, and
``containers.allow_host_agent`` is for development only. A dropped turn uses one
answer retry (``runtime.json_retries``), not a gate attempt. Reads carry their paths in both
``locations`` and ``rawInput.operations[].path``; a search's ``rawInput`` keys
are ``pattern``, ``path``, ``include``, ``output_mode`` and
``max_total_lines``. Such calls cannot be refused, so the ACP runner judges
them from the session updates and drops the turn of any that reaches outside
the snapshot, and of any other tool kind run without asking
(:func:`~agentic_bbtg.runners.acp.unasked_tool_problem`); searches count
toward the read cap like reads. Every prompt therefore needs a snapshot: the
request's ``snapshot_dir`` on the host, ``/snapshot`` in the agent container.
Credits arrive only at the end of a turn.

The per-prompt read cap and time limit default to
``limits.read_requests_per_prompt`` and ``limits.prompt_timeout_sec``; a
request's ``limits`` can only lower them. Everything else (deny-by-default
permissions, credits from ``_kiro.dev/metadata``, cancel then process-group
kill, output limits) is the ACP runner's.

The agent process runs in ``cwd``; without one, a new empty temporary
directory (removed on :meth:`close`), so no ``.kiro/`` settings of a target
repository are picked up from the process directory. Authentication is the
runtime's own: a stored login or the variable named by
``runtime.runners.kiro.api_key_env`` in the environment the runner inherits.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from agentic_bbtg.runners.acp import (DEFAULT_CANCEL_GRACE_SEC,
                                      DEFAULT_METERING_WAIT_SEC,
                                      RUNNER_PROFILE_GUARD,
                                      RUNNER_PROFILE_READ_SEARCH, AcpRunner,
                                      BlockCallback, TrustFlagError)

KIRO_BINARY = "kiro-cli"
ACP_SUBCOMMAND = "acp"
# Options allowed after ``kiro-cli acp``; each takes one value.
ALLOWED_OPTIONS = frozenset({"--model"})
_SAFE_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}")

# runtime.runners.kiro.tool_profile values. "none" (default): kiro starts with
# its own default agent. "read-search": the runner writes READ_SEARCH_PROFILE
# and starts kiro with --agent READ_SEARCH_PROFILE.
TOOL_PROFILES = ("none", "read-search")
DEFAULT_TOOL_PROFILE = "none"
READ_SEARCH_PROFILE = RUNNER_PROFILE_READ_SEARCH
# kiro's built-in read and search tools, the only tools the read-search profile
# enables (and the only ones it lists as allowed: kiro 2.37.1 runs them without
# asking anyway, and the ACP runner still judges every call after it ran).
# TO CONFIRM on kiro-cli 2.37.1 before tool_profile is turned on anywhere: these
# names (kiro's file read tool, and the tools behind the ACP kind "search"),
# that kiro finds a local agent at <process cwd>/.kiro/agents/<name>.json for
# "acp --agent <name>", that a local agent wins over a global one of the same
# name (~/.kiro/agents), and that the profile's keys are accepted as written.
KIRO_READ_SEARCH_TOOLS = ("read", "grep", "glob")
# Where kiro-cli looks for a local agent profile, under the process directory.
AGENT_DIR = (".kiro", "agents")
# run-declarative's profile: the read and search tools plus the guard's own MCP
# tools, each named one by one. Not a ``tool_profile`` value: only a session of
# run-declarative starts with it (``kiro_command(kiro, profile=...)``).
GUARD_PROFILE_NAME = RUNNER_PROFILE_GUARD
# The MCP server kiro starts for the guard (the proxy), as the profile names it.
GUARD_MCP_SERVER = "bbtg-guard"
_GUARD_TOOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")


def tool_profile(kiro: Mapping[str, Any]) -> str:
    """``runtime.runners.kiro.tool_profile`` (``none`` when absent); any other
    value than :data:`TOOL_PROFILES` is refused."""
    value = kiro.get("tool_profile", DEFAULT_TOOL_PROFILE)
    if not isinstance(value, str) or value not in TOOL_PROFILES:
        raise ValueError(f"runtime.runners.kiro.tool_profile must be one of "
                         f"{', '.join(TOOL_PROFILES)}, not {str(value)[:40]!r}")
    return value


def profile_name(kiro: Mapping[str, Any]) -> str | None:
    """The agent profile the runner writes for this configuration, or None."""
    return READ_SEARCH_PROFILE if tool_profile(kiro) == "read-search" else None


def read_search_profile() -> dict:
    """The kiro agent profile with only kiro's read and search tools: no MCP
    servers, no resources, no hooks (they run commands), nothing trusted but
    those tools."""
    return {
        "name": READ_SEARCH_PROFILE,
        "description": "agentic-bbtg: read and search only, made by the runner",
        "tools": list(KIRO_READ_SEARCH_TOOLS),
        "allowedTools": list(KIRO_READ_SEARCH_TOOLS),
        "mcpServers": {},
        "resources": [],
        "hooks": {},
        "includeMcpJson": False,
    }


def guard_profile(tool_names: Sequence[str], proxy_command: Sequence[str]) -> dict:
    """The kiro agent profile of run-declarative: kiro's read and search tools
    and the guard tools ``tool_names`` of the MCP server :data:`GUARD_MCP_SERVER`,
    which kiro starts as ``proxy_command``. Each tool is named one by one
    (``@bbtg-guard/<tool>``), in ``tools`` (shown) and ``allowedTools`` (run
    without asking), so a tool the server adds later is not offered. Measured on
    kiro-cli 2.37.1 without a prompt (0단계): with this form ``/tools`` lists
    exactly these tools, all ``allowed``; ``@bbtg-guard___<tool>`` lists none."""
    if isinstance(tool_names, (str, bytes)) or not tool_names:
        raise ValueError("guard profile needs the guard tool names")
    names = list(tool_names)
    for name in names:
        if not isinstance(name, str) or not _GUARD_TOOL_NAME.fullmatch(name):
            raise ValueError(f"guard tool name not allowed: {str(name)[:60]!r}")
    if len(set(names)) != len(names):
        raise ValueError("guard tool named twice")
    if isinstance(proxy_command, (str, bytes)) or not proxy_command or \
            not all(isinstance(c, str) and c for c in proxy_command):
        raise ValueError("guard proxy command must be a non-empty list of strings")
    tools = list(KIRO_READ_SEARCH_TOOLS) + [f"@{GUARD_MCP_SERVER}/{name}" for name in names]
    return {
        "name": GUARD_PROFILE_NAME,
        "description": "agentic-bbtg: read, search and the guard tools, made by the runner",
        "tools": tools,
        "allowedTools": list(tools),
        "mcpServers": {GUARD_MCP_SERVER: {"command": proxy_command[0],
                                          "args": list(proxy_command[1:])}},
        "resources": [],
        "hooks": {},
        "includeMcpJson": False,
    }


def guard_profile_tools(profile: Mapping[str, Any]) -> list[str]:
    """The guard tool names of ``profile``, after checking that it is what
    :func:`guard_profile` builds and nothing more (:class:`ValueError`
    otherwise): a profile handed in from outside is never written as it is."""
    try:
        server = profile["mcpServers"][GUARD_MCP_SERVER]
        command = [server["command"], *server["args"]]
        prefix = f"@{GUARD_MCP_SERVER}/"
        mcp_tools = profile["tools"][len(KIRO_READ_SEARCH_TOOLS):]
        names = [tool[len(prefix):] if tool.startswith(prefix) else None
                 for tool in mcp_tools]
        expected = guard_profile(names, command)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError(f"not a guard profile: {type(exc).__name__}") from None
    if dict(profile) != expected:
        raise ValueError("not a guard profile: it holds more than guard_profile() builds")
    return names


def profile_json(name: str) -> str:
    if name != READ_SEARCH_PROFILE:
        raise ValueError(f"unknown runner profile {name[:60]!r}")
    return json.dumps(read_search_profile(), indent=2) + "\n"


def write_profile(directory: str | os.PathLike, name: str) -> Path:
    """Write the runner's profile ``name`` to ``<directory>/.kiro/agents/<name>.json``.

    ``directory`` must exist (the runner's own new temporary directory). ``.kiro``
    and ``agents`` are created one at a time, must not exist yet (a file, a
    directory or a link there raises :class:`FileExistsError`), are opened
    without following links and set to 0700 explicitly (not left to the umask);
    the file is created new, 0444, never through a link. Nothing is written
    outside ``directory``."""
    text = profile_json(name)  # refuses an unknown profile before anything is made
    return _write_profile_text(directory, name, text)


def write_guard_profile(directory: str | os.PathLike, profile: Mapping[str, Any]) -> Path:
    """Write the guard profile ``profile`` (checked: :func:`guard_profile_tools`)
    to ``<directory>/.kiro/agents/agentic-bbtg-guard.json``, as
    :func:`write_profile` writes the runner's own."""
    guard_profile_tools(profile)  # refuses anything else before anything is made
    text = json.dumps(dict(profile), indent=2) + "\n"
    return _write_profile_text(directory, GUARD_PROFILE_NAME, text)


def _write_profile_text(directory: str | os.PathLike, name: str, text: str) -> Path:
    flags_dir = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fds: list[int] = []
    try:
        parent = os.open(os.fspath(directory), flags_dir)
        fds.append(parent)
        for part in AGENT_DIR:
            os.mkdir(part, 0o700, dir_fd=parent)
            child = os.open(part, flags_dir, dir_fd=parent)
            fds.append(child)
            os.fchmod(child, 0o700)
            parent = child
        filename = f"{name}.json"
        fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), 0o444, dir_fd=parent)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    finally:
        for fd in reversed(fds):
            os.close(fd)
    return Path(directory, *AGENT_DIR, filename)


def kiro_command(kiro: Mapping[str, Any], *, profile: str | None = None) -> list[str]:
    """The argv for ``runtime.runners.kiro``, built from the allowlist only, plus
    ``--agent <profile>`` when ``tool_profile`` asks for the runner's profile.

    ``profile`` is given only by run-declarative and can only be
    :data:`GUARD_PROFILE_NAME`: the command then ends in ``--agent
    agentic-bbtg-guard`` whatever ``tool_profile`` says. A configured ``--agent``
    stays refused."""
    if profile is not None and profile != GUARD_PROFILE_NAME:
        raise TrustFlagError(f"kiro runner starts no agent profile {str(profile)[:60]!r}")
    command = kiro.get("command") or []
    if not isinstance(command, list) or not command:
        raise ValueError("runtime.runners.kiro.command is empty")
    if not all(isinstance(c, str) and c for c in command):
        raise ValueError("runtime.runners.kiro.command must be a list of strings")
    binary = command[0]
    if os.path.basename(binary) != KIRO_BINARY:
        raise TrustFlagError(f"kiro runner runs only {KIRO_BINARY}, not "
                             f"{os.path.basename(binary)[:100]!r}")
    if command[1:2] != [ACP_SUBCOMMAND]:
        raise TrustFlagError(f"kiro runner runs only '{KIRO_BINARY} {ACP_SUBCOMMAND}'")
    options: dict[str, str] = {}
    rest = command[2:]
    i = 0
    while i < len(rest):
        opt = rest[i]
        if opt not in ALLOWED_OPTIONS:
            raise TrustFlagError(f"kiro option not on the allowlist: {opt[:100]!r}")
        if i + 1 >= len(rest):
            raise TrustFlagError(f"kiro option {opt} has no value")
        if opt in options:
            raise TrustFlagError(f"kiro option {opt} given twice")
        options[opt] = rest[i + 1]
        i += 2
    model = kiro.get("model") or ""
    if model:
        if not isinstance(model, str):
            raise TrustFlagError("runtime.runners.kiro.model must be text")
        if options.get("--model", model) != model:
            raise TrustFlagError("kiro model set both in command and in model, differently")
        options["--model"] = model
    argv = [binary, ACP_SUBCOMMAND]
    for opt, value in options.items():
        if not _SAFE_VALUE.fullmatch(value):
            raise TrustFlagError(f"value for kiro option {opt} not allowed: {value[:100]!r}")
        argv += [opt, value]
    if profile is None:
        profile = profile_name(kiro)
    else:
        tool_profile(kiro)  # a bad tool_profile is still refused
    if profile is not None:
        # added by the runner, after the user's part passed the allowlist
        argv += ["--agent", profile]
    return argv


class KiroRunner(AcpRunner):
    #: kiro reports credits (``_kiro.dev/metadata``) at the end of a turn.
    metered_units = ("credits",)

    def __init__(self, cfg: Mapping[str, Any], *, cwd: str | os.PathLike | None = None,
                 on_block: BlockCallback | None = None,
                 cancel_grace_sec: float = DEFAULT_CANCEL_GRACE_SEC,
                 metering_wait_sec: float = DEFAULT_METERING_WAIT_SEC,
                 env: Mapping[str, str] | None = None, **kwargs: Any) -> None:
        kiro = cfg["runtime"]["runners"]["kiro"]
        command = kiro_command(kiro)
        profile = profile_name(kiro)
        limits = cfg.get("limits") or {}
        kwargs.setdefault("read_requests_per_prompt", limits.get("read_requests_per_prompt"))
        if limits.get("prompt_timeout_sec") is not None:
            kwargs.setdefault("prompt_timeout_sec", limits["prompt_timeout_sec"])
        super().__init__(command, "." if cwd is None else cwd, on_block=on_block,
                         cancel_grace_sec=cancel_grace_sec,
                         metering_wait_sec=metering_wait_sec, env=env,
                         allowed_profile=profile, **kwargs)
        # Made only after the command passed the checks, so a refusal leaves nothing.
        # With a profile the process always runs in its own directory: the profile
        # is never written into a directory the runner was given (the snapshot).
        self._own_cwd: str | None = None
        if cwd is None or profile is not None:
            self._own_cwd = tempfile.mkdtemp(prefix="agentic-bbtg-kiro-")
            self.cwd = Path(self._own_cwd)
        if profile is not None:
            try:
                write_profile(self.cwd, profile)
            except BaseException:
                self.close()
                raise

    def close(self) -> None:
        super().close()
        if self._own_cwd is not None:
            shutil.rmtree(self._own_cwd, ignore_errors=True)
            self._own_cwd = None
