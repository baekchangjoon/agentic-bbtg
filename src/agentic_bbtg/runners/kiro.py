"""kiro runner: ``kiro-cli acp`` behind :class:`~agentic_bbtg.runners.acp.AcpRunner`.

Spec '에이전트 런타임: kiro-cli 기본, 공급자 독립'. The command comes from
``runtime.runners.kiro.command`` (default ``["kiro-cli", "acp"]``), with
``--model <model>`` added when ``runtime.runners.kiro.model`` is set. The
per-prompt read cap and time limit default to ``limits.read_requests_per_prompt``
and ``limits.prompt_timeout_sec``; a request's ``limits`` can only lower them.
Everything else (deny-by-default permissions, refusing ``--trust-all-tools``,
credits from ``_kiro.dev/metadata``, cancel then process-group kill) is the ACP
runner's.

The agent process runs in ``cwd``; without one, a new empty temporary
directory (removed on :meth:`close`), so no ``.kiro/`` settings of a target
repository are picked up from the process directory. Authentication is the
runtime's own: a stored login or the variable named by
``runtime.runners.kiro.api_key_env`` in the environment the runner inherits.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Mapping

from agentic_bbtg.runners.acp import (DEFAULT_CANCEL_GRACE_SEC,
                                      DEFAULT_METERING_WAIT_SEC, AcpRunner,
                                      BlockCallback)


class KiroRunner(AcpRunner):
    def __init__(self, cfg: Mapping[str, Any], *, cwd: str | os.PathLike | None = None,
                 on_block: BlockCallback | None = None,
                 cancel_grace_sec: float = DEFAULT_CANCEL_GRACE_SEC,
                 metering_wait_sec: float = DEFAULT_METERING_WAIT_SEC,
                 env: Mapping[str, str] | None = None, **kwargs: Any) -> None:
        kiro = cfg["runtime"]["runners"]["kiro"]
        command = list(kiro.get("command") or [])
        if not command:
            raise ValueError("runtime.runners.kiro.command is empty")
        model = kiro.get("model") or ""
        if model:
            command += ["--model", model]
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
