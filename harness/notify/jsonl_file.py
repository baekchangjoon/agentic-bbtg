"""Appends each notification as one JSON line to a file. Useful for tests and local runs."""
from __future__ import annotations

import json
from pathlib import Path

from harness.notify.base import NotifyResult
from harness.records import now_iso


class JsonlFileNotifier:
    def __init__(self, options: dict):
        self.path = (options or {}).get("path")

    def send(self, title: str, body: str, context: dict) -> NotifyResult:
        if not self.path:
            return NotifyResult(False, "notify.options.path is not set")
        target = Path(self.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": now_iso(), "title": title, "body": body, "context": context}
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        return NotifyResult(True, f"appended to {target}")
