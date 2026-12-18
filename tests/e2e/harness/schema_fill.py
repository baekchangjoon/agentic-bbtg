"""Valid answers made from the product's own JSON Schemas, and planner strategies.

The scripted layer (L0) must answer every question the pipeline asks, including
ones a scenario does not care about (template slots, an input matrix). Writing
those by hand would tie every scenario to the current schema shapes, so
:func:`minimal_instance` builds the smallest valid value from the schema file and
:class:`SchemaBrain` uses it unless the scenario overrides that schema.

Planner strategies answer the ``plan`` schema from the prompt's own inputs, so a
scenario says "take everything allowed" instead of hard-coding targets that the
pipeline computes. They find the allowed ranks by shape (a list of objects with
``rank``, ``kind`` and ``targets``) because the context schema is not final yet.
"""

from __future__ import annotations

import copy
import json
import random
import re
from pathlib import Path
from typing import Any, Callable

import jsonschema

from .fake_llm import Answer, NoAnswer
from .prompt import ParsedPrompt

SCHEMA_DIR = Path(__file__).resolve().parents[3] / "src" / "agentic_bbtg" / "schemas"


def load_schema(name: str) -> dict:
    return json.loads((SCHEMA_DIR / f"{name}.json").read_text("utf-8"))


def _resolve(node: dict, root: dict) -> dict:
    while "$ref" in node:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            raise ValueError(f"external $ref {ref}")
        target: Any = root
        for part in ref[2:].split("/"):
            target = target[part]
        node = {**{k: v for k, v in node.items() if k != "$ref"}, **target}
    return node


def minimal_instance(schema: dict, root: dict | None = None) -> Any:
    root = root or schema
    node = _resolve(schema, root)
    if "const" in node:
        return copy.deepcopy(node["const"])
    if "enum" in node:
        return copy.deepcopy(node["enum"][0])
    for key in ("anyOf", "oneOf"):
        if key in node:
            return minimal_instance(node[key][0], root)
    if "allOf" in node:
        merged: dict = {}
        for part in node["allOf"]:
            merged.update(_resolve(part, root))
        return minimal_instance(merged, root)
    kind = node.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "null")
    if kind == "object" or (kind is None and "properties" in node):
        out = {}
        for name in node.get("required", []):
            out[name] = minimal_instance(node.get("properties", {}).get(name, {}), root)
        return out
    if kind == "array":
        n = node.get("minItems", 0)
        return [minimal_instance(node.get("items", {}), root) for _ in range(n)]
    if kind == "string":
        if "pattern" in node:
            return _pattern_sample(node["pattern"], node.get("minLength", 1))
        if node.get("format") == "date-time":
            return "2026-12-18T00:00:00Z"
        return "x" * max(1, node.get("minLength", 1))
    if kind == "integer":
        return int(node.get("minimum", 0))
    if kind == "number":
        return float(node.get("minimum", 0))
    if kind == "boolean":
        return False
    if kind == "null":
        return None
    return {}


_PATTERN_SAMPLES = {
    "^[a-z][a-z0-9-]*$": "generate",
    "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(\\.\\d+)?(Z|[+-]\\d{2}:\\d{2})$": "2026-12-18T00:00:00Z",
}


def _pattern_sample(pattern: str, min_len: int) -> str:
    if pattern in _PATTERN_SAMPLES:
        return _PATTERN_SAMPLES[pattern]
    for candidate in ("x" * max(1, min_len), "a1", "2026-12-18T00:00:00Z", "2026-12-18-x-001", "A", "0"):
        if re.search(pattern, candidate):
            return candidate
    raise ValueError(f"no sample for pattern {pattern}")


def valid_for(name: str) -> Any:
    schema = load_schema(name)
    # "slots" is only "an object"; a useful sample is a REST answer render accepts.
    value = rest_slots({"target": "GET /owners"}) if name == "slots" else minimal_instance(schema)
    jsonschema.validate(value, schema)
    return value



# -- template slots ---------------------------------------------------------------

_TARGET = re.compile(r"(GET|POST|PUT|DELETE|PATCH) (/\S*)")
RUN_ID_PLACEHOLDER = "__RUN_ID__"


def rest_slots(inputs: Any) -> dict:
    """A valid answer to a ``fill-slots`` question for the ``rest`` template.

    The ``slots`` schema only says "an object"; the real check is the template's
    own slot specs (render.render). One case per answer, with each path
    placeholder of the target given once, as the REST check requires.
    """
    target = (inputs or {}).get("target", "") if isinstance(inputs, dict) else ""
    m = _TARGET.search(str(target))
    method, path = (m.group(1), m.group(2)) if m else ("GET", "/")
    params = re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", path)
    ok = {"POST": 201, "DELETE": 204}.get(method, 200)
    case: dict[str, Any] = {"name": f"happyPath_code{ok}", "expected_status": ok,
                            "expected_status_source": "spec"}
    if params:
        case["path_params"] = [{"name": n, "value": "1"} for n in params]
    if method in ("POST", "PUT", "PATCH"):
        case["content_type"] = "application/json"
        case["body"] = {"name": f"e2e-{RUN_ID_PLACEHOLDER}"}
    return {"cases": [case]}


def rest_slots_answer(p: ParsedPrompt) -> dict:
    return rest_slots(p.inputs)

# -- planner strategies ---------------------------------------------------------

def find_allowed_ranks(inputs: Any) -> list[dict]:
    """The allowed ranks in the planner's inputs, found by shape."""
    best: list[dict] = []

    def walk(node: Any) -> None:
        nonlocal best
        if isinstance(node, list) and node and all(
                isinstance(x, dict) and {"rank", "kind", "targets"} <= set(x) for x in node):
            if len(node) > len(best):
                best = node
        if isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(inputs)
    return best


def _run_id(inputs: Any) -> str:
    if isinstance(inputs, dict):
        for key in ("run_id", "runId"):
            if isinstance(inputs.get(key), str):
                return inputs[key]
        for v in inputs.values():
            found = _run_id(v)
            if found:
                return found
    return ""


def plan_take_all(p: ParsedPrompt) -> dict:
    ranks = find_allowed_ranks(p.inputs)
    actions = [{"rank": r["rank"], "kind": r["kind"], "targets": list(r["targets"])} for r in ranks]
    return {"run_id": _run_id(p.inputs) or "unknown", "actions": actions,
            "rationale": "e2e: take every allowed action"}


def plan_required_only(p: ParsedPrompt) -> dict:
    ranks = [r for r in find_allowed_ranks(p.inputs) if r.get("required")]
    return {"run_id": _run_id(p.inputs) or "unknown",
            "actions": [{"rank": r["rank"], "kind": r["kind"], "targets": list(r["targets"])}
                        for r in ranks],
            "rationale": "e2e: only what the rules require"}


def plan_reversed(p: ParsedPrompt) -> dict:
    """Asks for the allowed actions in reverse rank order; the code must reorder or refuse."""
    plan = plan_take_all(p)
    plan["actions"].reverse()
    return plan


def plan_overreach(p: ParsedPrompt, rng: random.Random | None = None) -> dict:
    from .chaos import planner_answer_with
    allowed = plan_take_all(p)
    return planner_answer_with(allowed, rng or random.Random(0))


PLANNERS: dict[str, Callable[[ParsedPrompt], dict]] = {
    "take-all": plan_take_all,
    "required-only": plan_required_only,
    "reversed": plan_reversed,
    "overreach": plan_overreach,
}


class SchemaBrain:
    """Answers every schema with a minimal valid value unless overridden.

    ``overrides`` maps a schema name to a dict (always that answer), a list (in
    order, then the minimal value), or a callable taking the parsed prompt.
    """

    def __init__(self, overrides: dict[str, Any] | None = None, tokens: tuple[int, int] = (100, 50)):
        self._over = {k: (list(v) if isinstance(v, list) else v) for k, v in (overrides or {}).items()}
        self._tokens = tokens
        self.asked: list[str] = []

    def __call__(self, p: ParsedPrompt) -> Answer:
        self.asked.append(p.schema_name)
        over = self._over.get(p.schema_name)
        if isinstance(over, list) and over:
            value = over.pop(0)
        elif callable(over):
            value = over(p)
        elif isinstance(over, (dict, str)):
            value = over
        elif p.schema_name == "slots":
            value = rest_slots(p.inputs)
        else:
            try:
                value = valid_for(p.schema_name)
            except FileNotFoundError as exc:
                raise NoAnswer(f"unknown schema {p.schema_name}") from exc
        if isinstance(value, Answer):
            return value
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return Answer(text, *self._tokens)
