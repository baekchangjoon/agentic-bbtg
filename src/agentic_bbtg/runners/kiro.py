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
trusted tools. ``--agent`` stays refused until a reviewed agent profile can be
allowed (Task 19), because a stored profile can trust tools by itself.

Measured on kiro-cli 2.37.1 (``acp``): it runs its ``read`` and ``search``
tools without ``session/request_permission``. Reads carry their paths in both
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

import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Mapping

from agentic_bbtg.runners.acp import (DEFAULT_CANCEL_GRACE_SEC,
                                      DEFAULT_METERING_WAIT_SEC, AcpRunner,
                                      BlockCallback, TrustFlagError)

KIRO_BINARY = "kiro-cli"
ACP_SUBCOMMAND = "acp"
# Options allowed after ``kiro-cli acp``; each takes one value.
ALLOWED_OPTIONS = frozenset({"--model"})
_SAFE_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}")


def kiro_command(kiro: Mapping[str, Any]) -> list[str]:
    """The argv for ``runtime.runners.kiro``, built from the allowlist only."""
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
    return argv


class KiroRunner(AcpRunner):
    #: kiro reports credits (``_kiro.dev/metadata``) at the end of a turn.
    metered_units = ("credits",)

    def __init__(self, cfg: Mapping[str, Any], *, cwd: str | os.PathLike | None = None,
                 on_block: BlockCallback | None = None,
                 cancel_grace_sec: float = DEFAULT_CANCEL_GRACE_SEC,
                 metering_wait_sec: float = DEFAULT_METERING_WAIT_SEC,
                 env: Mapping[str, str] | None = None, **kwargs: Any) -> None:
        command = kiro_command(cfg["runtime"]["runners"]["kiro"])
        limits = cfg.get("limits") or {}
        kwargs.setdefault("read_requests_per_prompt", limits.get("read_requests_per_prompt"))
        if limits.get("prompt_timeout_sec") is not None:
            kwargs.setdefault("prompt_timeout_sec", limits["prompt_timeout_sec"])
        super().__init__(command, "." if cwd is None else cwd, on_block=on_block,
                         cancel_grace_sec=cancel_grace_sec,
                         metering_wait_sec=metering_wait_sec, env=env, **kwargs)
        # Made only after the command passed the checks, so a refusal leaves nothing.
        self._own_cwd: str | None = None
        if cwd is None:
            self._own_cwd = tempfile.mkdtemp(prefix="agentic-bbtg-kiro-")
            self.cwd = Path(self._own_cwd)

    def close(self) -> None:
        super().close()
        if self._own_cwd is not None:
            shutil.rmtree(self._own_cwd, ignore_errors=True)
            self._own_cwd = None
