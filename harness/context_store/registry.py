"""Finding the adapters: every module of harness/context_store/adapters, and of the folders in
BBTG_CONTEXT_ADAPTER_PATHS (absolute paths, split by os.pathsep). Code in those folders runs inside the host's harness,
which Task 4's refuse_unsafe_stores keeps from being a folder the agent can write to."""
from __future__ import annotations

import importlib
import importlib.util
import os
import pkgutil
from pathlib import Path
from typing import Sequence

from harness.context_store import adapters as builtin_adapters
from harness.context_store.adapter import StoreAdapter, StoreConfig, StoreRuntime

ADAPTER_PATHS_ENV = "BBTG_CONTEXT_ADAPTER_PATHS"


def _env_paths() -> list[Path]:
    return [Path(part) for part in os.environ.get(ADAPTER_PATHS_ENV, "").split(os.pathsep) if part]


def _classes_of(module) -> list[type]:
    return [value for value in vars(module).values()
            if isinstance(value, type) and value.__module__ == module.__name__
            and isinstance(getattr(value, "kind", None), str) and isinstance(vars(value).get("versions"), tuple)]


def _extra_module(info: pkgutil.ModuleInfo):
    spec = info.module_finder.find_spec(info.name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def adapters(extra_paths: Sequence[Path] | None = None) -> dict[tuple[str, str], type]:
    """(kind, version) -> adapter class. Raises ValueError for a relative path or for two classes with one key."""
    paths = _env_paths() if extra_paths is None else [Path(path) for path in extra_paths]
    for path in paths:
        if not path.is_absolute():
            raise ValueError(f"adapter path {str(path)!r} is not absolute")
    found: dict[tuple[str, str], type] = {}
    modules = [importlib.import_module(f"{builtin_adapters.__name__}.{info.name}")
               for info in pkgutil.iter_modules(builtin_adapters.__path__) if not info.name.startswith("_")]
    modules += [_extra_module(info) for info in pkgutil.iter_modules([str(path) for path in paths])
                if not info.name.startswith("_")]
    for module in modules:
        for cls in _classes_of(module):
            for version in cls.versions:
                key = (cls.kind, version)
                if key in found:
                    raise ValueError(f"two adapters for {key}: {found[key].__module__} and {cls.__module__}")
                found[key] = cls
    return found


def kinds() -> set[str]:
    return {kind for kind, _ in adapters()}


def _classes_of_kind(kind: str) -> list[type]:
    classes = []
    for (found_kind, _), cls in sorted(adapters().items()):
        if found_kind == kind and cls not in classes:
            classes.append(cls)
    if not classes:
        raise LookupError(f"no adapter for the kind {kind!r}; known kinds: {sorted(kinds())}")
    return classes


def config_schema(kind: str) -> dict:
    """The options an adapter of that kind accepts. For classes of several versions, the keys of all of them."""
    classes = _classes_of_kind(kind)
    schema = dict(classes[0].config_schema)
    if len(classes) > 1:
        schema["properties"] = {key: value for cls in classes
                                for key, value in cls.config_schema.get("properties", {}).items()}
    return schema


def pick(config: StoreConfig, runtime: StoreRuntime) -> StoreAdapter:
    """The adapter for the version named, else the only one whose detect is true. LookupError names the versions."""
    classes = _classes_of_kind(config.kind)
    supported = sorted({version for cls in classes for version in cls.versions})
    if config.version is not None:
        table = adapters()
        if (config.kind, config.version) not in table:
            raise LookupError(f"{config.kind!r} has no version {config.version!r}; supported versions: {supported}")
        return table[(config.kind, config.version)](config, runtime)
    matching = [cls for cls in classes if cls.detect(config, runtime)]
    if len(matching) != 1:
        which = "none of them" if not matching else "more than one of them"
        raise LookupError(f"{which} fits the store {config.name!r} of kind {config.kind!r}; "
                          f"supported versions: {supported}; name one with `version`")
    return matching[0](config, runtime)
