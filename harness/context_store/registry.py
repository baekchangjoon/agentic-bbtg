"""Finding the adapters: every module of harness/context_store/adapters, and of the folders handed in. The registry never
reads the environment: the folders are the ones harness/policy.py checked (BBTG_CONTEXT_ADAPTER_PATHS, resolved), kept on
`ContextPolicy.adapter_folders`. Code in those folders runs inside the host's harness."""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import os
import pkgutil
import stat
import sys
import threading
import types
from pathlib import Path
from typing import Sequence

from harness.context_store import adapters as builtin_adapters
from harness.context_store.adapter import StoreAdapter, StoreConfig, StoreRuntime

ADAPTER_PATHS_ENV = "BBTG_CONTEXT_ADAPTER_PATHS"
_EXTRA_PREFIX = "_bbtg_context_adapters_"
_LOADING = threading.RLock()


def _classes_of(module) -> list[type]:
    """The adapter classes the module defines, and for a package those it takes from its own submodules."""
    return [value for value in vars(module).values()
            if isinstance(value, type) and f"{value.__module__}.".startswith(f"{module.__name__}.")
            and isinstance(getattr(value, "kind", None), str) and isinstance(vars(value).get("versions"), tuple)]


def _refuse_link(folder: Path, path: Path, *, whole_tree: bool = False) -> None:
    """lstat of every component from `folder` (exclusive) down to `path`, and with whole_tree of everything below `path`
    too. A symlink, or a regular file with more than one name (a hard link), is refused: either can lead to a file in a
    place the agent writes, and its code would run on the host."""
    relative = path.relative_to(folder)
    current = folder
    for part in relative.parts:
        current = current / part
        _refuse_one(folder, current)
    if whole_tree and stat.S_ISDIR(os.lstat(path).st_mode):
        for entry in sorted(os.listdir(path)):
            try:
                _refuse_link(folder, path / entry, whole_tree=True)
            except FileNotFoundError:   # gone since it was listed (another process writing bytecode): nothing to import
                continue


def _refuse_one(folder: Path, path: Path) -> None:
    status = os.lstat(path)
    shown = path.relative_to(folder).as_posix()
    if stat.S_ISLNK(status.st_mode):
        raise ValueError(f"{shown} in the adapter folder is a link")
    if stat.S_ISREG(status.st_mode) and status.st_nlink > 1:
        raise ValueError(f"{shown} in the adapter folder has more than one name (a hard link)")


def checked_specs(folder: Path, skip: frozenset[str] = frozenset()) -> list:
    """The specs of the modules and packages the registry imports from `folder` (names not starting with "_"), each
    checked by _refuse_link: the module file, its cached file, and a package's whole folder. The registry imports
    exactly these specs; harness/policy.py calls this when it accepts a folder. `skip`: names an earlier folder already
gave (the first folder that has a name wins, as with pkgutil.iter_modules over several folders). Raises ValueError."""
    specs = []
    for info in pkgutil.iter_modules([str(folder)]):
        if info.name.startswith("_") or info.name in skip:
            continue
        spec = info.module_finder.find_spec(info.name)
        if spec is None or spec.origin is None:
            raise ValueError(f"{info.name} in the adapter folder cannot be imported")
        origin = Path(spec.origin)
        if spec.submodule_search_locations is not None:   # a package: everything it may import sits below it
            _refuse_link(folder, folder / info.name, whole_tree=True)
        _refuse_link(folder, origin)
        if spec.cached and os.path.lexists(Path(spec.cached).parent):
            _refuse_link(folder, Path(spec.cached).parent)
            if os.path.lexists(spec.cached):
                _refuse_link(folder, Path(spec.cached))
        specs.append(spec)
    return specs


def _forget(name: str) -> None:
    for known in list(sys.modules):
        if known == name or known.startswith(f"{name}."):
            del sys.modules[known]


def _extra_module(folder: Path, spec):
    """The module of a checked spec, loaded once in a process and kept in sys.modules, where a package's own submodules
    look for it. Its name there starts with a node made from the folder, so it neither hides nor is hidden by a module
    of the same name, here or in another folder. That node is an empty package: nothing else is found through it."""
    parent = _EXTRA_PREFIX + hashlib.sha256(os.fsencode(folder)).hexdigest()[:32]
    name = f"{parent}.{spec.name}"
    with _LOADING:
        if name in sys.modules:
            return sys.modules[name]
        if parent not in sys.modules:
            holder = types.ModuleType(parent)
            holder.__path__ = []
            sys.modules[parent] = holder
        named = importlib.util.spec_from_file_location(name, spec.origin, loader=type(spec.loader)(name, spec.origin),
                                                       submodule_search_locations=spec.submodule_search_locations)
        module = importlib.util.module_from_spec(named)
        sys.modules[name] = module
        try:
            named.loader.exec_module(module)
        except BaseException:
            _forget(name)
            raise
        return module


def adapters(folders: Sequence[Path] = ()) -> dict[tuple[str, str], type]:
    """(kind, version) -> adapter class; `folders` are absolute (resolved) paths, none by default (built-in adapters
    only). Raises ValueError for a relative path or for two classes with one key."""
    paths = [Path(path) for path in folders]
    for path in paths:
        if not path.is_absolute():
            raise ValueError(f"adapter path {str(path)!r} is not absolute")
    found: dict[tuple[str, str], type] = {}
    modules = [importlib.import_module(f"{builtin_adapters.__name__}.{info.name}")
               for info in pkgutil.iter_modules(builtin_adapters.__path__) if not info.name.startswith("_")]
    specs: list = []   # (folder, spec); every folder is checked before any code runs
    for path in paths:
        specs += [(path, spec) for spec in checked_specs(path, frozenset(spec.name for _, spec in specs))]
    modules += [_extra_module(folder, spec) for folder, spec in specs]
    for module in modules:
        for cls in _classes_of(module):
            for version in cls.versions:
                key = (cls.kind, version)
                if key in found:
                    raise ValueError(f"two adapters for {key}: {found[key].__module__} and {cls.__module__}")
                found[key] = cls
    return found


def kinds(folders: Sequence[Path] = ()) -> set[str]:
    return {kind for kind, _ in adapters(folders)}


def _classes_of_kind(kind: str, folders: Sequence[Path]) -> list[type]:
    classes = []
    for (found_kind, _), cls in sorted(adapters(folders).items()):
        if found_kind == kind and cls not in classes:
            classes.append(cls)
    if not classes:
        raise LookupError(f"no adapter for the kind {kind!r}; known kinds: {sorted(kinds(folders))}")
    return classes


def config_schema(kind: str, folders: Sequence[Path] = ()) -> dict:
    """The options an adapter of that kind accepts. For classes of several versions, the keys of all of them."""
    classes = _classes_of_kind(kind, folders)
    schema = dict(classes[0].config_schema)
    if len(classes) > 1:
        schema["properties"] = {key: value for cls in classes
                                for key, value in cls.config_schema.get("properties", {}).items()}
    return schema


def pick(config: StoreConfig, runtime: StoreRuntime, folders: Sequence[Path] = ()) -> StoreAdapter:
    """The adapter for the version named, else the only one whose detect is true. LookupError names the versions."""
    classes = _classes_of_kind(config.kind, folders)
    supported = sorted({version for cls in classes for version in cls.versions})
    if config.version is not None:
        table = adapters(folders)
        if (config.kind, config.version) not in table:
            raise LookupError(f"{config.kind!r} has no version {config.version!r}; supported versions: {supported}")
        return table[(config.kind, config.version)](config, runtime)
    matching = [cls for cls in classes if cls.detect(config, runtime)]
    if len(matching) != 1:
        which = "none of them" if not matching else "more than one of them"
        raise LookupError(f"{which} fits the store {config.name!r} of kind {config.kind!r}; "
                          f"supported versions: {supported}; name one with `version`")
    return matching[0](config, runtime)
