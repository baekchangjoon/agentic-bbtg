"""Sends a notification as a comment on the pull request named by the trigger."""
from __future__ import annotations

import json
import subprocess
from typing import Callable

from harness.notify.base import NotifyResult

Transport = Callable[[list[str], str], tuple[int, str]]


def _gh(argv: list[str], stdin: str) -> tuple[int, str]:
    try:
        done = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as failure:
        return 1, f"{type(failure).__name__}: {failure}"
    return done.returncode, (done.stdout + done.stderr).strip()


class GithubCommentNotifier:
    def __init__(self, options: dict, transport: Transport | None = None):
        self.options = options or {}
        self.transport = transport or _gh

    def send(self, title: str, body: str, context: dict) -> NotifyResult:
        repo = self.options.get("repo") or context.get("repo")
        number = self.options.get("pr") or context.get("pr")
        if not repo or not number:
            return NotifyResult(False, "no pull request in trigger (need repo and pr)")
        argv = ["gh", "api", f"repos/{repo}/issues/{number}/comments", "--method", "POST",
                "--input", "-"]
        payload = json.dumps({"body": f"**{title}**\n\n{body}"}, ensure_ascii=False)
        code, output = self.transport(argv, payload)
        if code != 0:
            return NotifyResult(False, f"comment request failed ({code}): {output[:500]}")
        return NotifyResult(True, f"commented on {repo}#{number}")
