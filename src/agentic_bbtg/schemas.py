"""JSON Schemas (draft 2020-12) for data passed between tools.

The schema files ship as package data in ``agentic_bbtg/schemas/<name>.json``
and are read with :mod:`importlib.resources`, so they load from an installed
package regardless of the working directory.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import re
from functools import lru_cache
from importlib import resources
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

_NAME = re.compile(r"^[a-z][a-z0-9-]*$")


class SchemaError(ValueError):
    """An object does not match the named schema.

    ``path`` is a JSON Pointer to the offending value ("" for the root).
    """

    def __init__(self, name: str, path: str, message: str) -> None:
        super().__init__(f"{name}: {path or '/'}: {message}")
        self.name = name
        self.path = path
        self.message = message


def _check_name(name: object) -> None:
    # Before any lru_cache call: an unhashable name must be a KeyError too.
    if not isinstance(name, str) or not _NAME.match(name):
        raise KeyError(f"unknown schema: {name!r}")


def _schema_file(name: str):
    _check_name(name)
    path = resources.files("agentic_bbtg") / "schemas" / f"{name}.json"
    if not path.is_file():
        raise KeyError(f"unknown schema: {name!r}")
    return path


@lru_cache(maxsize=None)
def _raw(name: str) -> dict:
    return json.loads(_schema_file(name).read_text(encoding="utf-8"))


@lru_cache(maxsize=None)
def _validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(_raw(name))


def load(name: str) -> dict:
    """Return the schema ``name`` (a copy; callers may modify it)."""
    _check_name(name)
    return copy.deepcopy(_raw(name))


def _normalize(obj: Any) -> Any:
    """Copy ``obj`` with YAML timestamps turned into ISO 8601 strings.

    PyYAML parses ``2026-12-17T21:40:00+09:00`` into a ``datetime``; the
    schemas describe the serialized form, which is a string.
    """
    if isinstance(obj, dt.datetime | dt.date):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: _normalize(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_normalize(v) for v in obj]
    return obj


def _pointer(parts) -> str:
    return "".join(
        "/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts
    )


def validate(name: str, obj: Any) -> None:
    """Raise :class:`SchemaError` unless ``obj`` matches schema ``name``.

    Unknown schema names raise ``KeyError``. ``obj`` is not modified.
    """
    _check_name(name)
    validator = _validator(name)
    error = best_match(validator.iter_errors(_normalize(obj)))
    if error is not None:
        raise SchemaError(name, _pointer(error.absolute_path), error.message)
