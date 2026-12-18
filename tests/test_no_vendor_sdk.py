"""Global constraint: no model-vendor SDK may be imported by orchestrator code.

Every .py under src/ is parsed with ast; static imports and literal dynamic
imports (importlib.import_module / __import__) are checked.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"

BANNED = (
    "anthropic",
    "openai",
    "boto3",
    "botocore",
    "google.generativeai",
    "litellm",
)


def _is_banned(module: str) -> bool:
    return any(module == b or module.startswith(b + ".") for b in BANNED)


def _imported_modules(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level or not node.module:
                continue  # relative imports stay inside the package
            yield node.lineno, node.module
            for alias in node.names:
                yield node.lineno, f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            name = (
                func.attr if isinstance(func, ast.Attribute)
                else func.id if isinstance(func, ast.Name)
                else None
            )
            first = node.args[0]
            if name in ("import_module", "__import__") and isinstance(
                first, ast.Constant
            ) and isinstance(first.value, str):
                yield node.lineno, first.value


def find_vendor_imports(source: str, filename: str = "<string>"):
    tree = ast.parse(source, filename=filename)
    return [(line, mod) for line, mod in _imported_modules(tree) if _is_banned(mod)]


def test_detector_catches_vendor_imports():
    samples = [
        "import anthropic",
        "import openai.types",
        "from boto3 import client",
        "import botocore.session",
        "from google import generativeai",
        "import google.generativeai as genai",
        "from litellm import completion",
        "import importlib\nimportlib.import_module('openai')",
        "__import__('anthropic')",
    ]
    for src in samples:
        assert find_vendor_imports(src), src


def test_detector_allows_lookalikes():
    for src in ["import openai_compat_shim", "from google import protobuf",
                "import json, urllib.request", "from . import anthropic"]:
        assert find_vendor_imports(src) == [], src


def test_no_vendor_sdk_imports():
    files = sorted(SRC.rglob("*.py"))
    assert files, f"no python sources under {SRC}"
    offenders = []
    for path in files:
        for line, mod in find_vendor_imports(path.read_text(encoding="utf-8"), str(path)):
            offenders.append(f"{path.relative_to(SRC)}:{line}: {mod}")
    assert offenders == []
