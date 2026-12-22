"""Errors shared by the evaluator's modules."""
from __future__ import annotations


class ToolError(RuntimeError):
    """A tool the evaluation depends on cannot run or cannot be trusted; the result is exit code 2."""
