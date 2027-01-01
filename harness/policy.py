"""Reads the policy file. Nothing here decides what the agent does."""
from __future__ import annotations

import datetime
import json
import os
import posixpath
import re
import stat
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from harness.context_store.adapter import StoreConfig
from harness.context_store.paths import fold

ACTION_MODES = ("execute", "notify_only")
EVALUATION_SCOPES = ("full", "format")
SKILL_EXPOSURES = ("delegate", "skill_tool", "native_skill", "preload")
OLD_EXPOSURE_KEY = "module_exposure"   # still read, so that a policy written before the rename keeps working
MAIN_ROLES = ("judge_only", "judge_and_work")
DEFAULT_TESTS_DIR = "src/bbtg"   # relative to the root of the target module


@dataclass(frozen=True)
class Limits:
    max_cost: float | None = None
    max_sessions: int | None = None
    max_delegate_depth: int | None = None
    max_wall_minutes: float | None = None
    max_credits: float | None = None


@dataclass(frozen=True)
class Mount:
    """A host folder attached to the container besides the working folder."""
    host: Path
    container: str
    read_only: bool = False


TRACES_STORE = StoreConfig("traces", "repo_folder", None, "read_write", {}, None)


@dataclass(frozen=True)
class ContextPolicy:
    """Where the agent finds and keeps what lasts beyond a run (the `context` item of the policy)."""
    service: str | None = None
    format_check: str = "enforce"
    on_invalid_traces: str = "refuse_commit"
    stores: tuple[StoreConfig, ...] = (TRACES_STORE,)
    adapter_folders: tuple[Path, ...] = ()   # resolved, checked once at load; adapters are imported from these only
    service_source: str = "policy"   # "policy", or "manifest" / "folder" when the policy names none (see load_policy)
    secret_env_names: tuple[str, ...] = ()   # of every entry, those switched off too: the value is in the environment

    def store(self, name: str) -> StoreConfig:
        for store in self.stores:
            if store.name == name:
                return store
        raise KeyError(name)


@dataclass(frozen=True)
class Policy:
    actions: dict[str, str]
    notify_channel: str
    notify_options: dict
    final_check_enabled: bool
    host_commands: bool
    image: str
    limits: Limits
    format_rules: list[str] = field(default_factory=list)
    secret_env_names: list[str] = field(default_factory=list)
    skill_exposure: str = "delegate"
    evaluation_before_commit: str = "full"
    evaluation_repeats: int = 2
    mounts: list[Mount] = field(default_factory=list)
    main_role: str = "judge_only"
    final_check_clean_run: bool = True
    context: ContextPolicy = field(default_factory=ContextPolicy)
    tests_dir: str = DEFAULT_TESTS_DIR
    model: str = "auto"

    def action_mode(self, kind: str) -> str:
        return self.actions.get(kind, self.actions.get("default", "execute"))

    def secret_values(self) -> list[str]:
        values = [os.environ.get(name, "") for name in self.secret_env_names]
        return [value for value in values if value]

    def summary(self) -> str:
        lines = [
            "되돌리기 어려운 행위 (execute = 실행, notify_only = 알림만):",
            *[f"  - {kind}: {mode}" for kind, mode in self.actions.items()],
            f"알림 통로 (notify.channel): {self.notify_channel}",
            f"커밋 전 최종 확인 (final_check.enabled): {self.final_check_enabled}",
            f"깨끗한 컨테이너에서 한 번 더 확인 (final_check.clean_run): {self.final_check_clean_run}",
            f"메인 에이전트의 역할 (agent.main_role): {self.main_role}",
            f"테스트와 딸린 파일을 두는 폴더 (tests.dir, 대상 모듈의 루트 기준): {self.tests_dir}",
            f"호스트 명령 실행 (execution.host_commands): {self.host_commands}",
            "커밋 전 평가 (evaluation, 만들거나 고친 모든 테스트에 해당한다): "
            f"before_commit={self.evaluation_before_commit}, repeats={self.evaluation_repeats}",
            "상한 (limits, 비어 있으면 제한 없음): "
            f"max_cost={self.limits.max_cost}, max_credits={self.limits.max_credits}, "
            f"max_sessions={self.limits.max_sessions}, "
            f"max_delegate_depth={self.limits.max_delegate_depth}, "
            f"max_wall_minutes={self.limits.max_wall_minutes}",
        ]
        if self.mounts:   # the agent is told where they are in the container, not where they come from
            places = ", ".join(f"{mount.container} ({'읽기 전용' if mount.read_only else '쓰기 가능'})"
                               for mount in self.mounts)
            lines.append(f"컨테이너에 더 붙인 폴더 (execution.mounts): {places}")
        # names, kinds and access only: where a store is (its location) is not for the agent to read here
        stores = ", ".join(f"{store.name} ({store.kind}, {'쓰기 가능' if store.access == 'read_write' else '읽기 전용'})"
                           for store in self.context.stores)
        lines.append(f"맥락 저장소 (context.stores): {stores}")
        lines.append(f"맥락 포맷 검사 (context.format_check): {self.context.format_check}")
        lines.append(f"커밋 때 어긋난 흔적 (context.on_invalid_traces): {self.context.on_invalid_traces}")
        if self.context.service:   # the name the agent has to write in a manifest's service
            origin = {"manifest": " (정책에 없어 대상 저장소의 .bbtg/manifest.json에서 읽은 이름)",
                      "folder": " (정책에 없어 대상 저장소의 폴더 이름)"}.get(self.context.service_source, "")
            lines.append(f"맥락의 서비스 이름 (context.service): {self.context.service}{origin}")
        return "\n".join(lines)


# Places in the container a mount may not take, hide or sit under: the working folder, where the
# harness keeps each command's output, the static checkers the agent is told to use, and the
# kernel's own folders (a container with one of those replaced does not start).
RESERVED_PLACES = ("/work", "/run", "/opt/quality-skills", "/proc", "/sys", "/dev")
MOUNT_KEYS = {"host", "container", "read_only"}


def _overlaps(one: str, other: str) -> bool:
    return one == other or one.startswith(other + "/") or other.startswith(one + "/")


def _identity(path) -> tuple[int, int] | None:
    """Device and inode of what the kernel reaches at `path` (links followed); None when nothing is there."""
    try:
        status = os.stat(path)
    except (OSError, ValueError):
        return None
    return status.st_dev, status.st_ino


def _lies_in(place, folder) -> bool:
    """Whether `place` lies in or equals `folder`, judged by identity, not by spelling: a folder spelled in another
    letter case (a case-insensitive file system), through a link or through macOS's /System/Volumes/Data form is the
    same folder. `place` must name its parents by their real folders (as the walk and Path.resolve give it); `folder`
    may be spelled any way. The part of `folder` that does not exist yet is compared by its letters (case ignored)."""
    base = str(folder)
    missing: list[str] = []
    while _identity(base) is None and base != "/":   # the kernel takes '..' in what exists; mkdir -p in what does not
        base, name = posixpath.split(base.rstrip("/"))
        missing.insert(0, name)
        base = base or "/"
    rest: list[str] = []
    for name in missing:
        if name == "..":
            if rest:
                rest.pop()
        elif name not in ("", "."):
            rest.append(name.casefold())
    base_identity = _identity(base)
    place = Path(place)
    for step in (place, *place.parents):
        if _identity(step) == base_identity:
            tail = [name.casefold() for name in place.parts[len(step.parts):]]
            return tail[:len(rest)] == rest and len(tail) >= len(rest)
    return False


def _nested(one: Path, other: Path) -> bool:
    """One of the two lies in or equals the other (by identity, see _lies_in); both name their parents by real folders."""
    return _lies_in(one, other) or _lies_in(other, one)


def _read_mounts(entries) -> list[Mount]:
    """Refuses anything that is not a plain folder-to-folder mount clear of the reserved places."""
    mounts: list[Mount] = []
    if entries is not None and not isinstance(entries, list):
        raise ValueError(f"execution.mounts must be a list, got {type(entries).__name__}")
    for entry in entries or []:
        if not isinstance(entry, dict) or "host" not in entry:
            raise ValueError(f"execution.mounts entries need host and container, got {entry!r}")
        unknown = set(entry) - MOUNT_KEYS   # "readonly: true" must not quietly become a writable mount
        if unknown:
            raise ValueError(f"execution.mounts entry has unknown keys {sorted(unknown)}; "
                             f"the keys are {sorted(MOUNT_KEYS)}")
        container = entry.get("container")
        if not isinstance(container, str) or not container:
            raise ValueError(f"execution.mounts entry has no container path: {entry!r}")
        read_only = entry.get("read_only", False)
        if not isinstance(read_only, bool):
            raise ValueError(f"execution.mounts read_only must be true or false, got {read_only!r}")
        host = Path(str(entry["host"])).expanduser()
        if not host.is_absolute() or not container.startswith("/"):
            raise ValueError(f"execution.mounts paths must be absolute: {entry!r}")
        for mark, name in ((",", "comma"), ('"', "quote")):   # either would break the --mount argument
            if mark in str(host) or mark in container:
                raise ValueError(f"execution.mounts paths cannot hold a {name}: {entry!r}")
        # docker reads --mount as one CSV record: a line break would cut the rest off, read-only included
        if any(ord(char) < 32 or ord(char) == 127 for char in str(host) + container):
            raise ValueError(f"execution.mounts paths cannot hold a control character: {entry!r}")
        # judged as Docker will place it: ".." resolved, repeated slashes folded ("//work" is "/work")
        place = posixpath.normpath("/" + container.lstrip("/"))
        if place == "/":
            raise ValueError("execution.mounts cannot replace the root of the container")
        for reserved in RESERVED_PLACES:
            if _overlaps(place, reserved):
                raise ValueError(f"execution.mounts cannot be placed at, under or over {reserved}: {container}")
        if not host.is_dir():   # a socket or a file is not a folder; a missing folder is a mistake
            raise ValueError(f"execution.mounts host must be an existing folder: {host}")
        host = host.resolve()   # links are followed here; what is checked and attached is the real folder
        for earlier in mounts:
            if _overlaps(place, earlier.container):
                raise ValueError(f"execution.mounts places overlap: {earlier.container} and {place}")
            if _nested(host, earlier.host):
                raise ValueError(f"execution.mounts host folders overlap: {earlier.host} and {host}")
        mounts.append(Mount(host, place, read_only))
    return mounts


def _docker_sockets() -> list[Path]:
    """Where the Docker daemon listens on this host. Reaching it from the container is host access."""
    named = [Path("/var/run/docker.sock"), Path("/run/docker.sock"), Path.home() / ".docker/run/docker.sock"]
    if os.environ.get("XDG_RUNTIME_DIR"):   # rootless Docker
        named.append(Path(os.environ["XDG_RUNTIME_DIR"]) / "docker.sock")
    address = os.environ.get("DOCKER_HOST", "")
    if address.startswith("unix://"):
        named.append(Path(address[len("unix://"):]))
    found = []
    for path in named:
        found.append(path)
        try:   # the socket may be a link: both the folder the link is in and the folder it points into count
            found.append(path.parent.resolve() / path.name)
            found.append(path.resolve())
        except OSError:
            pass
    return found


def _refused_places(ctx) -> tuple[dict[str, Path], dict[str, Path]]:
    """(holds, overlaps) for refuse_mounts_over: what no folder handed to the agent may contain or overlap."""
    code_root = Path(__file__).resolve().parents[1]
    holds = {"project root": ctx.project_root, "policy file": ctx.policy_path, "harness repository": code_root}
    overlaps = {"working folder": ctx.workdir, "run state": ctx.state_dir,
                "harness code": code_root / "harness", "agent declarations": ctx.project_root / "agent",
                "skills": ctx.project_root / "skills",
                "policy folder": ctx.policy_path.parent, "harness repository data": code_root / ".git",
                "harness environment": code_root / ".venv"}
    return holds, overlaps


def _env_adapter_entries() -> list[str]:
    """The non-empty entries of BBTG_CONTEXT_ADAPTER_PATHS. A value with no entry (":") counts as unset."""
    return [part for part in os.environ.get("BBTG_CONTEXT_ADAPTER_PATHS", "").split(os.pathsep) if part]


MAX_LINK_HOPS = 40


def _walk(path: str) -> tuple[list[Path], Path]:
    """Walks an absolute path the way the kernel does: component by component from /, a link read one level and its
    target put in front of what is left (an absolute target starts again from /), '..' taken from the real folder
    reached so far, so after the link before it is followed. Returns every place a component sits (a link judged where
    the link itself is, then each place along its target) and the real folder the walk ends in. That end is THE path:
    it is what is checked, imported from or handed to an adapter. Components that do not exist yet are kept as written.
    Raises ValueError, with no path in the message (a store's location is not to be shown), for more than
    MAX_LINK_HOPS links (a loop of links too), a component that cannot be read, or a file in the middle."""
    if not path.startswith("/"):
        raise ValueError("the path is not absolute")
    pending = [name for name in path.split("/") if name not in ("", ".")]
    pending.reverse()   # a stack: the next component is at the end
    current = Path("/")
    places: list[Path] = []
    hops = 0
    while pending:
        name = pending.pop()
        if name == "..":
            current = current.parent
            continue
        candidate = current / name
        places.append(candidate)
        try:
            status = os.lstat(candidate)
        except FileNotFoundError:
            current = candidate   # not there yet: judged by where it will be
            continue
        except NotADirectoryError:
            raise ValueError("a component on the way is a file, not a folder") from None
        except (OSError, ValueError) as problem:
            raise ValueError(f"a component on the way cannot be read ({type(problem).__name__})") from None
        if stat.S_ISLNK(status.st_mode):
            hops += 1
            if hops > MAX_LINK_HOPS:
                raise ValueError(f"the path goes through more than {MAX_LINK_HOPS} links (or a loop of links)")
            try:
                target = os.readlink(candidate)
            except OSError as problem:
                raise ValueError(f"a link on the way cannot be read ({type(problem).__name__})") from None
            if target.startswith("/"):
                current = Path("/")
            pending.extend(reversed([part for part in target.split("/") if part not in ("", ".")]))
        elif not stat.S_ISDIR(status.st_mode) and pending:
            raise ValueError("a component on the way is a file, not a folder")
        else:
            current = candidate
    return places, current


def refuse_unsafe_mounts(policy: "Policy", ctx) -> None:
    """Checked wherever a container may be made, not only when the run starts: the tools run in a
    process of their own that reads the policy again, and a link may have been moved in between."""
    holds, overlaps = _refused_places(ctx)
    overlaps = {**overlaps, **{f"adapter folder {index}": folder
                               for index, folder in enumerate(policy.context.adapter_folders)}}
    refuse_mounts_over(policy.mounts, holds=holds, overlaps=overlaps)


def refuse_unsafe_adapter_folders(ctx, mounts: list[Mount] = ()) -> tuple[Path, ...]:
    """Reads BBTG_CONTEXT_ADAPTER_PATHS (the environment only; nothing is imported), refuses an entry that is not an
    absolute existing folder, that has a place on the kernel's way to it (see _walk) in a place the agent can reach, or
    whose end overlaps a protected place (compared by identity, see _lies_in), and returns the ends of the walks.
    Adapters are imported from exactly these, never from the entry again: a link cannot be re-pointed between the check
    and the import. Every entry the registry would import from the end is looked at with lstat (registry.checked_specs,
    the same function the import uses): a link, or a regular file with more than one name, refuses the folder. Adapter
    code runs inside the harness."""
    from harness.context_store import registry
    holds, overlaps = _refused_places(ctx)
    checked: list[Path] = []
    reachable = {"working folder": Path(ctx.workdir), "run state": Path(ctx.state_dir),
                 **{f"mounted folder {index}": mount.host for index, mount in enumerate(mounts)}}
    for entry in _env_adapter_entries():
        if not os.path.isabs(entry):
            raise ValueError(f"adapter folder {entry!r} is not an absolute path")
        try:
            places, resolved = _walk(entry)
        except ValueError as problem:
            raise ValueError(f"adapter folder ({entry}): {problem}") from None
        if not os.path.isdir(resolved):   # the end of the walk, the very folder that is imported from
            raise ValueError(f"adapter folder {entry!r} is not an existing folder")
        try:
            for place in places:
                for name, other in reachable.items():
                    if _lies_in(place, other):
                        raise ValueError(f"{place} lies in the {name} ({other})")
            refuse_mounts_over([Mount(resolved, "", False)], holds=holds, overlaps=overlaps)
            for mount in mounts:   # a mount there, even a read-only one, is a way to put a file in or take it out
                if _nested(resolved, mount.host):
                    raise ValueError(f"the folder overlaps the mounted folder ({mount.host})")
            # what the registry imports from the folder: a link or a second hard link there may lead anywhere
            registry.checked_specs(resolved)
        except ValueError as problem:
            raise ValueError(f"adapter folder ({entry}): {problem}") from None
        checked.append(resolved)
    return tuple(dict.fromkeys(checked))


def refuse_unsafe_stores(policy: "Policy", ctx) -> None:
    """The folders a store reads are checked against the same places as a mounted folder, against the writable
    mounts and against the adapter folders: a store folder is the agent's to read (and, with read_write, to write),
    and a writable folder over adapter code would let it plant code the harness runs."""
    from harness.context_store import registry
    folders = policy.context.adapter_folders
    holds, overlaps = _refused_places(ctx)
    overlaps = {**overlaps, **{f"adapter folder {index}": folder for index, folder in enumerate(folders)}}
    table = registry.adapters(folders)
    for store in policy.context.stores:
        for cls in _classes_for(table, store.kind, store.version):
            for option in cls.secret_options:
                value = store.options.get(option)
                if not (isinstance(value, str) and os.path.isabs(value)):
                    continue
                try:   # walked again: a link on the way may have been re-pointed since the policy was read
                    folder = _checked_location(value, option, ctx, policy.mounts)
                    refuse_mounts_over([Mount(folder, "", False)], holds=holds, overlaps=overlaps)
                    for mount in policy.mounts:
                        if not mount.read_only and _nested(folder, mount.host):
                            raise ValueError(f"the folder overlaps the writable mounted folder ({mount.host})")
                except ValueError as problem:
                    raise ValueError(f"context store {store.name!r}: {problem}") from None


def _resolve_locations(store: StoreConfig, classes: list[type], ctx, mounts: list[Mount]) -> StoreConfig:
    """The adapter is handed the resolved path of each folder-like secret option (a link cannot be re-pointed after the
    check). A path that, as written, lies in the working folder or a writable mount is the agent's to re-point: refused."""
    options = dict(store.options)
    for option in {name for cls in classes for name in cls.secret_options}:
        value = options.get(option)
        if not (isinstance(value, str) and os.path.isabs(value)):
            continue
        try:
            options[option] = str(_checked_location(value, option, ctx, mounts))
        except ValueError as problem:
            raise ValueError(f"context store {store.name!r}: {problem}") from None
    return replace(store, options=options)


def _checked_location(value: str, option: str, ctx, mounts: list[Mount]) -> Path:
    """The end of the kernel's walk to a store location, refused when a place on the way lies in the working folder
    or a writable mount (the agent's to re-point). Messages never carry the value."""
    places, folder = _walk(value)
    if ctx is not None:
        reachable = [("working folder", Path(ctx.workdir))] + [
            ("writable mounted folder", mount.host) for mount in mounts if not mount.read_only]
        for place in places:
            for name, other in reachable:
                if _lies_in(place, other):
                    raise ValueError(f"the {option} lies in the {name} ({other})")
    return folder


def refuse_mounts_over(mounts: list[Mount], holds: dict[str, Path], overlaps: dict[str, Path]) -> None:
    """A mounted folder is the agent's to read and, unless read-only, to write.

    holds: what no mounted folder may contain (the project, the policy file, the harness repository).
    overlaps: what no mounted folder may contain or lie inside. The harness package, the agent
    declarations and the run state are these: a mount inside them reaches them just as well. So is
    the working folder: a folder inside it is the agent's to replace with a link to anywhere, and
    the next run would attach where the link points.
    A folder that holds the Docker socket would hand over the host.
    """
    for mount in mounts:
        for socket_path in _docker_sockets():   # the list holds the resolved spellings as well
            if _lies_in(socket_path, mount.host):
                raise ValueError(f"the mounted folder ({mount.host}) holds the Docker socket ({socket_path})")
        for name, path in holds.items():
            path = Path(path).resolve()
            if _lies_in(path, mount.host):
                raise ValueError(f"the {name} ({path}) must lie outside the mounted folder ({mount.host})")
        for name, path in overlaps.items():
            path = Path(path).resolve()
            if _nested(path, mount.host):
                raise ValueError(f"the mounted folder ({mount.host}) overlaps the {name} ({path})")


FORMAT_CHECKS = ("enforce", "off")
INVALID_TRACES = ("refuse_commit", "leave_out")
ACCESS_MODES = ("read_only", "read_write")
CONTEXT_KEYS = {"service", "format_check", "on_invalid_traces", "stores"}
STORE_COMMON_KEYS = {"name", "kind", "version", "access", "write_needs_permission", "enabled"}
STORE_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")
SERVICE_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")


def _classes_for(table: dict, kind: str, version: str | None) -> list[type]:
    classes = [cls for (found_kind, found_version), cls in sorted(table.items())
               if found_kind == kind and (version is None or found_version == version)]
    return list(dict.fromkeys(classes))


def _default_version(table: dict, kind: str, where: str) -> str | None:
    """The version a kind has when the entry names none: what its classes declare (all alike), if anything."""
    declared = {getattr(cls, "default_version", None) for cls in _classes_for(table, kind, None)} - {None}
    if len(declared) > 1:
        raise ValueError(f"{where}: the classes of the kind {kind!r} declare different default versions "
                         f"{sorted(declared)}; name the version")
    if not declared:
        return None
    version = declared.pop()
    if (kind, version) not in table:
        supported = sorted(found for found_kind, found in table if found_kind == kind)
        raise ValueError(f"{where}: the default version {version!r} of the kind {kind!r} is not one it has; "
                         f"supported versions: {supported}")
    return version


def _env_names(table: dict, store: StoreConfig) -> list[str]:
    """The environment variables a store's options name, as its adapter classes say: the `env_options` keys, or
    `token_env` for an adapter that says nothing."""
    keys: list[str] = []
    for cls in _classes_for(table, store.kind, store.version):
        declared = getattr(cls, "env_options", ("token_env",))
        if not isinstance(declared, tuple) or not all(isinstance(key, str) for key in declared):
            raise ValueError(f"the adapter {cls.__name__} of the kind {store.kind!r}: env_options must be a tuple of "
                             "strings")   # a bare string would be read letter by letter, and nothing would be masked
        keys += declared
    names = (store.options.get(key) for key in dict.fromkeys(keys))
    return [name for name in names if isinstance(name, str) and name]


def _read_store(entry, table: dict, service: str | None) -> tuple[StoreConfig, bool]:
    """The store the entry describes, checked to the end, and whether it is switched on (`enabled`)."""
    if not isinstance(entry, dict):
        raise ValueError(f"context.stores entries must be mappings, got {entry!r}")
    name = entry.get("name")
    if not isinstance(name, str) or not STORE_NAME.fullmatch(name):
        raise ValueError(f"context.stores name must match {STORE_NAME.pattern}, got {name!r}")
    if name in ("locks", "rejections", "seen"):   # folders of state_dir/context/, where a store's copy would also go
        raise ValueError(f"context.stores name {name!r} is used by the run's own context state; choose another name")
    where = f"context.stores[{name}]"
    if "enabled" in entry and name == "traces":
        raise ValueError(f"{where}.enabled: the store traces cannot be switched off")
    enabled = entry.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{where}.enabled must be true or false, got {enabled!r}")
    kind = entry.get("kind")
    if not isinstance(kind, str) or not any(found == kind for found, _ in table):
        raise ValueError(f"{where}.kind {kind!r} is not a known kind; known kinds: {sorted({k for k, _ in table})}")
    version = entry.get("version")
    if type(version) is datetime.date:   # `version: 2022-11-28` written without quotes is read as a date
        version = version.isoformat()
    if version is None:
        version = _default_version(table, kind, where)
    if version is not None and (not isinstance(version, str) or (kind, version) not in table):
        supported = sorted(found for found_kind, found in table if found_kind == kind)
        raise ValueError(f"{where}.version {version!r} is not one the kind {kind!r} has; supported versions: {supported}")
    if "access" not in entry and name != "traces":   # only traces has a default; no other store is quietly read_only
        raise ValueError(f"{where}.access must be written ({' or '.join(ACCESS_MODES)})")
    access = entry.get("access", "read_write")
    if access not in ACCESS_MODES:
        raise ValueError(f"{where}.access must be one of {ACCESS_MODES}, got {access!r}")
    needs_permission = entry.get("write_needs_permission", False)
    if not isinstance(needs_permission, bool):
        raise ValueError(f"{where}.write_needs_permission must be true or false, got {needs_permission!r}")
    classes = _classes_for(table, kind, version)
    if access == "read_write" and not any(cls.writable for cls in classes):
        raise ValueError(f"{where}.access: the kind {kind!r} cannot be written to, so it cannot be read_write")
    options = {key: value for key, value in entry.items() if key not in STORE_COMMON_KEYS}
    secret_keys = {option for cls in classes for option in cls.secret_options}
    secrets = [value for key, value in options.items() if key in secret_keys and isinstance(value, str) and value]

    def hidden(text: str) -> str:   # a load-time error is shown to the agent: no location in it
        for value in sorted(secrets, key=len, reverse=True):
            text = text.replace(value, "***")
        return text

    schema = _schema_for(classes)
    for problem in sorted(Draft202012Validator(schema).iter_errors(options), key=lambda found: list(found.path)):
        place = ".".join(str(node) for node in problem.path)
        if problem.path and problem.path[0] in secret_keys:   # the message would quote the value
            raise ValueError(f"{where}.{place}: does not fit the schema (rule {problem.validator!r})")
        raise ValueError(f"{where}{'.' + place if place else ''}: {hidden(problem.message)}")
    for cls in classes:
        check = getattr(cls, "check_config", None)
        if check is not None:
            try:
                check(options)
            except ValueError as problem:
                raise ValueError(f"{where}: {hidden(str(problem))}") from None
    if name != "traces" and kind == "repo_folder":   # one store over .bbtg/: two would not share a lock or a snapshot
        raise ValueError(f"{where}: the target repository's .bbtg/ is the store named traces; "
                         "a store of kind repo_folder may not have another name")
    if name == "traces" and kind != "repo_folder":
        raise ValueError("context.stores[traces] is the store of the traces folder: its kind must be repo_folder")
    return StoreConfig(name, kind, version, access, options, service, needs_permission), enabled


def _schema_for(classes: list[type]) -> dict:
    schema = dict(classes[0].config_schema)
    if len(classes) > 1:
        schema["properties"] = {key: value for cls in classes
                                for key, value in cls.config_schema.get("properties", {}).items()}
    return schema


def _read_context(raw, ctx, mounts: list[Mount], folders: tuple[Path, ...]) -> ContextPolicy:
    from harness.context_store import registry
    if raw is None:
        return ContextPolicy(adapter_folders=folders)
    if ctx is None and _env_adapter_entries():
        raise ValueError("adapter folders are named, and they cannot be checked without a run context: "
                         "pass the run context to load_policy")
    if not isinstance(raw, dict):
        raise ValueError(f"context must be a mapping, got {type(raw).__name__}")
    unknown = set(raw) - CONTEXT_KEYS
    if unknown:
        raise ValueError(f"context has unknown keys {sorted(unknown)}; the keys are {sorted(CONTEXT_KEYS)}")
    format_check = raw.get("format_check", "enforce")
    if format_check not in FORMAT_CHECKS:
        raise ValueError(f"context.format_check must be one of {FORMAT_CHECKS}, got {format_check!r}")
    on_invalid = raw.get("on_invalid_traces", "refuse_commit")
    if on_invalid not in INVALID_TRACES:
        raise ValueError(f"context.on_invalid_traces must be one of {INVALID_TRACES}, got {on_invalid!r}")
    service = raw.get("service")
    if service is not None and (not isinstance(service, str) or not SERVICE_NAME.fullmatch(service)):
        raise ValueError(f"context.service must match {SERVICE_NAME.pattern}, got {service!r}")
    entries = raw.get("stores")
    if entries is not None and not isinstance(entries, list):
        raise ValueError(f"context.stores must be a list, got {type(entries).__name__}")
    table = registry.adapters(folders)
    stores: list[StoreConfig] = []   # every entry, to check the whole list; the ones switched off are left out below
    switched_off: set[str] = set()
    env_names: list[str] = []
    for entry in entries or []:
        store, enabled = _read_store(entry, table, service)
        store = _resolve_locations(store, _classes_for(table, store.kind, store.version), ctx, mounts)
        if any(earlier.name == store.name for earlier in stores):
            raise ValueError(f"context.stores has the name {store.name!r} twice")
        stores.append(store)
        env_names += _env_names(table, store)
        if not enabled:
            switched_off.add(store.name)
    if not any(store.name == "traces" for store in stores):
        stores.insert(0, replace(TRACES_STORE, service=service))
    shared = [store for store in stores
              if any(cls.shared for cls in _classes_for(table, store.kind, store.version))]
    if shared and service is None:
        raise ValueError(f"context.service is needed because the store {shared[0].name!r} is kept by several "
                         "services together; name this service in it")
    on = tuple(store for store in stores if store.name not in switched_off)
    return ContextPolicy(service, format_check, on_invalid, on, folders,
                         secret_env_names=tuple(dict.fromkeys(env_names)))


RECORDED_MANIFEST_MAX_BYTES = 1024 * 1024
MAX_DEFAULT_SERVICE_LENGTH = 64


def _usable_default(name) -> bool:
    return isinstance(name, str) and len(name) <= MAX_DEFAULT_SERVICE_LENGTH and bool(SERVICE_NAME.fullmatch(name))


def _recorded_service(workdir: Path) -> str | None:
    """The `service` of the target's `.bbtg/manifest.json`, or None when there is none that can be used (missing, a link
    or not a regular file, over the size bound, not a JSON object, no usable `service`). Never raises."""
    from harness import safe_fs
    try:
        text = safe_fs.read_text(workdir, ".bbtg/manifest.json", RECORDED_MANIFEST_MAX_BYTES + 1)
        if len(text.encode("utf-8")) > RECORDED_MANIFEST_MAX_BYTES:
            return None
        data = json.loads(text)
    except (OSError, ValueError, RecursionError):
        return None
    service = data.get("service") if isinstance(data, dict) else None
    return service if _usable_default(service) else None


def settle_default_service(ctx):
    """The run context with the service for a policy that names none: the name recorded in the target's manifest, else
    the target folder's name, else none. The entry point calls this once, before any session; every session gets the
    result in the context, so a later change to the working tree does not move it. A settled context is returned as is."""
    if ctx.default_service_source is not None:
        return ctx
    workdir = Path(ctx.workdir)
    service, source = _recorded_service(workdir), "manifest"
    if service is None:
        service, source = (workdir.name, "folder") if _usable_default(workdir.name) else (None, "none")
    return replace(ctx, default_service=service, default_service_source=source)


def read_tests_dir(tests: object) -> str:
    """The folder of the `tests` item, without a trailing slash; the default when the item or its `dir` is left out.
    Anything that is not a plain relative folder, clear of git's and the harness's own folders and of product code, is
    refused: a mistake must not quietly become the default."""
    from harness import safe_fs
    if tests is None:
        return DEFAULT_TESTS_DIR
    if not isinstance(tests, dict):
        raise ValueError(f"tests must be a mapping, got {tests!r}")
    unknown = [key for key in tests if key != "dir"]
    if unknown:
        raise ValueError(f"tests has unknown keys {unknown}; the key is 'dir'")
    if "dir" not in tests:
        return DEFAULT_TESTS_DIR
    value = tests["dir"]

    def refused(why: str) -> ValueError:
        return ValueError(f"tests.dir {why}, got {value!r}")

    if not isinstance(value, str) or not value.strip():
        raise refused("must be a folder path")
    if value.startswith("/"):
        raise refused("must be relative")
    if "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise refused("cannot hold a backslash or a control character")
    folder = value.removesuffix("/")
    parts = folder.split("/")
    names = [fold(part) for part in parts]   # as the host may read them (macOS folds case, for one)
    if any(name in ("", ".", "..") for name in (*parts, *names)):
        raise refused("cannot hold an empty, '.' or '..' part")
    if safe_fs.names_git_folder(folder) or ".bbtg" in names or ".bbtg-eval" in names:
        raise refused("cannot lie in a folder of git or of the harness")
    if names == ["src"] or ("src", "main") in zip(names, names[1:]):
        raise refused("cannot be where product code is (src, src/main)")
    return folder


def load_policy(path: Path, ctx=None) -> Policy:
    data = yaml.safe_load(Path(path).read_text()) or {}
    actions = dict(data.get("actions") or {})
    actions.setdefault("default", "execute")
    for kind, mode in actions.items():
        if mode not in ACTION_MODES:
            raise ValueError(f"actions.{kind} must be one of {ACTION_MODES}, got {mode!r}")
    notify = data.get("notify") or {}
    agent = data.get("agent") or {}
    if "skill_exposure" in agent and OLD_EXPOSURE_KEY in agent:
        raise ValueError(f"agent.{OLD_EXPOSURE_KEY} is the earlier name of agent.skill_exposure: give only one of them")
    key = OLD_EXPOSURE_KEY if OLD_EXPOSURE_KEY in agent else "skill_exposure"   # named as the policy wrote it
    exposure = agent.get(key, "delegate")
    if exposure not in SKILL_EXPOSURES:
        raise ValueError(f"agent.{key} must be one of {SKILL_EXPOSURES}, got {exposure!r}")
    main_role = agent.get("main_role", "judge_only")
    if main_role not in MAIN_ROLES:
        raise ValueError(f"agent.main_role must be one of {MAIN_ROLES}, got {main_role!r}")
    if main_role == "judge_only" and exposure != "delegate":
        # the other ways hand a skill's body to the main session, which then carries it out itself
        raise ValueError(f"agent.{key} must be 'delegate' while agent.main_role is 'judge_only', "
                         f"got {exposure!r}")
    model = agent.get("model", "auto")
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"agent.model must be the name of a model or auto, got {model!r}")
    given, known = data.get("limits") or {}, [limit.name for limit in fields(Limits)]
    if not isinstance(given, dict):
        raise ValueError(f"limits must hold values for {', '.join(known)}, got {given!r}")
    unknown = [str(key) for key in given if key not in known]
    if unknown:   # a mistyped limit must not be taken for none
        raise ValueError(f"limits has unknown keys {sorted(unknown)}; the keys are {', '.join(known)}")
    limits = Limits(**given)
    most = limits.max_credits
    if most is not None and (isinstance(most, bool) or not isinstance(most, (int, float))
                             or not 0 < most < float("inf")):
        raise ValueError(f"limits.max_credits must be a finite number above 0, got {most!r}")
    if main_role == "judge_only":
        # the main agent does no work itself: with no second session nothing could be done at all
        if limits.max_sessions is not None and limits.max_sessions < 2:
            raise ValueError("limits.max_sessions must be at least 2 while agent.main_role is 'judge_only'")
        if limits.max_delegate_depth is not None and limits.max_delegate_depth < 1:
            raise ValueError("limits.max_delegate_depth must be at least 1 while agent.main_role is 'judge_only'")
    evaluation = data.get("evaluation") or {}
    before_commit = evaluation.get("before_commit", "full")
    if before_commit not in EVALUATION_SCOPES:
        raise ValueError(f"evaluation.before_commit must be one of {EVALUATION_SCOPES}, got {before_commit!r}")
    repeats = evaluation.get("repeats", 2)
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise ValueError(f"evaluation.repeats must be an integer of at least 1, got {repeats!r}")
    tests_dir = read_tests_dir(data.get("tests"))
    execution = data.get("execution") or {}
    mounts = _read_mounts(execution.get("mounts"))
    # before the first registry.adapters(), which runs every module of the adapter folders; with or without a context item
    folders = refuse_unsafe_adapter_folders(ctx, mounts) if ctx is not None else ()
    context = _read_context(data.get("context"), ctx, mounts, folders)
    if ctx is not None and not context.service:
        # The policy names no service. A store shared by several services was refused above unless the policy named the
        # service, so nothing here weakens that. In a run the entry point has settled the value and it is only taken
        # over here; a context nobody settled (a caller outside entry.run) gets the default as it is at this load.
        settled = settle_default_service(ctx)
        if settled.default_service:
            context = replace(context, service=settled.default_service, service_source=settled.default_service_source,
                              stores=tuple(replace(store, service=settled.default_service)
                                           for store in context.stores))
    secret_env_names = list((data.get("secrets") or {}).get("env_names") or [])
    # a store names its tokens by environment variable; their values are hidden like any secret
    secret_env_names += [name for name in context.secret_env_names if name not in secret_env_names]
    image = execution.get("image", "bbtg-sandbox:local")
    if not isinstance(image, str) or not image.strip():
        raise ValueError(f"execution.image must be the name of an image, got {image!r}")
    return Policy(
        actions=actions,
        notify_channel=notify.get("channel", "github_comment"),
        notify_options=dict(notify.get("options") or {}),
        final_check_enabled=bool((data.get("final_check") or {}).get("enabled", True)),
        final_check_clean_run=bool((data.get("final_check") or {}).get("clean_run", True)),
        host_commands=bool(execution.get("host_commands", False)),
        image=image,
        limits=limits,
        format_rules=list(data.get("format_rules") or []),
        skill_exposure=exposure,
        evaluation_before_commit=before_commit,
        evaluation_repeats=repeats,
        secret_env_names=secret_env_names,
        context=context,
        mounts=mounts,
        main_role=main_role,
        tests_dir=tests_dir,
        model=model,
    )
