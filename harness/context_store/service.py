"""The common layer every context store goes through: which stores there are, their listings and their items.

This is the execution part of the context tools. It does not decide what the agent reads or writes, or when: it
checks ids, orders and pages listings, reads formats, cuts long texts, builds the envelope (design 4.3) and turns
every failure into an answer with nothing secret in it. Adapters hand over raw text only.
An entry of `stores()` for a store that cannot be reached carries an extra `error` key besides the six agreed ones.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, unquote, urlsplit

from harness.context import AgentRef, RunContext
from harness.context_store import formats, registry
from harness.context_store.adapter import Item, ItemSummary, StoreAdapter, StoreConfig, StoreRuntime
from harness.context_store.limits import LIST_PAGE, READ_LIMIT
from harness.context_store.locks import LockBusy, store_lock
from harness.context_store.paths import check_item_id
from harness.policy import Policy
from harness.records import MASK, RecordStore

RETRY_AFTER_S = 10
BUSY_TEXT = "다른 세션이 쓰는 중이다. 잠시 뒤에 다시 부르면 된다."
BODY_KEYS = ("data", "text")
_MIN_PIECE = 3   # parts of an address shorter than this are not hidden on their own (the whole value always is)
_SAFE_AGENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)


def body_text(value: object) -> str:
    """The text a body is measured by: a string as it is, anything else as compact, key-sorted JSON."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: object) -> dict:
    text = body_text(value)
    return {"length": len(text), "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def _errors_view(errors: object) -> object:
    """Where each format error is, not its text: a problem can quote the body or a value under an unknown key."""
    if not isinstance(errors, list):
        return errors
    return [{"at": error.get("at")} if isinstance(error, dict) else {"at": None} for error in errors]


def _envelope_view(envelope: dict) -> dict:
    view = {key: value for key, value in envelope.items() if key not in BODY_KEYS and key != "current"}
    format_ = envelope.get("format")
    if isinstance(format_, dict) and "errors" in format_:
        view["format"] = {**format_, "errors": _errors_view(format_["errors"]),
                          "error_count": len(format_["errors"]) if isinstance(format_["errors"], list) else 0}
    for key in BODY_KEYS:
        if envelope.get(key) is not None:
            view.update(_digest(envelope[key]))
            break
    source = envelope.get("source")
    if "revision" not in view and isinstance(source, dict) and "revision" in source:
        view["revision"] = source["revision"]
    if isinstance(envelope.get("current"), dict):
        view["current"] = _envelope_view(envelope["current"])
    return view


def record_view(tool: str, args: dict, result: dict) -> tuple[dict, dict]:
    """What the decisions record keeps of a context tool call: everything but the bodies (`data`, `text`, `current`),
    which are replaced by their length in characters and the SHA-256 of their UTF-8 bytes."""
    args_view = dict(args)
    if tool == "context_write" and "data" in args_view:
        args_view["data"] = _digest(args_view["data"])
    return args_view, _envelope_view(result)


def _url_pieces(value: str) -> tuple[list[str], list[str]]:
    """(pieces kept only when long enough, pieces hidden whatever their length) of a URL, raw and unquoted."""
    parts = urlsplit(value)
    userinfo, _, hostport = parts.netloc.rpartition("@")
    host = hostport[1:hostport.find("]")] if hostport.startswith("[") else hostport.split(":")[0]
    long_enough = [parts.netloc, hostport, host, parts.hostname or "", parts.path, parts.path.lstrip("/"),
                   userinfo, parts.username or "", parts.query, parts.fragment]
    always = [parts.password or ""] + [found for _, found in parse_qsl(parts.query, keep_blank_values=True)]
    raw_values = [found.split("=", 1)[1] for found in parts.query.split("&") if "=" in found]
    always += raw_values
    long_enough += [unquote(piece) for piece in long_enough]
    always += [unquote(piece) for piece in always]
    return long_enough, always


def _address_pieces(value: str) -> list[str]:
    """The value and, for an address, its host, path, user info, query and fragment, so that an error quoting any of
    them hides it. A password and query values are hidden however short they are."""
    pieces = [value]
    always: list[str] = []
    if "://" in value:
        long_enough, always = _url_pieces(value)
        pieces += long_enough
    else:
        scp = re.match(r"^(?:[^@/:]+@)?([^/:]+):(?!//)(.+)$", value)
        if scp and not re.match(r"^[A-Za-z]:[\\/]", value):
            pieces += [scp.group(1), scp.group(2), scp.group(2).lstrip("/")]
        elif os.path.isabs(value):
            pieces += [os.path.realpath(value)]
    return ([piece for index, piece in enumerate(pieces) if piece and (index == 0 or len(piece) >= _MIN_PIECE)]
            + [piece for piece in always if piece])


def _parse_time(value: str | None) -> datetime | None:
    """A time with an offset, in UTC. Anything else (missing, unreadable, without an offset) is not compared."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):   # e.g. 0001-01-01T00:00:00+14:00 has no UTC time
        return None


def _order_key(written_at: str | None, item_id: str) -> tuple:
    """Newest first, ties by id; items whose time is not known after them, by id."""
    moment = _parse_time(written_at)
    if moment is None:
        return (1, 0, item_id)
    return (0, -((moment - _EPOCH) // _MICROSECOND), item_id)



def _encode_cursor(summary: ItemSummary) -> str:
    moment = _parse_time(summary.written_at)
    payload = [None if moment is None else moment.isoformat(), summary.id]
    return base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str) -> tuple:
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeError, binascii.Error):
        raise ValueError("the cursor is not one this tool gave out") from None
    if (not isinstance(payload, list) or len(payload) != 2 or not isinstance(payload[1], str)
            or not (payload[0] is None or isinstance(payload[0], str))
            or (payload[0] is not None and _parse_time(payload[0]) is None)):
        raise ValueError("the cursor is not one this tool gave out")
    return _order_key(payload[0], payload[1])


def _summary_dict(summary: ItemSummary) -> dict:
    return {"id": summary.id, "kind": summary.kind, "title": summary.title, "author": summary.author,
            "written_at": summary.written_at}


class ContextService:
    def __init__(self, ctx: RunContext, agent: AgentRef, policy: Policy, records: RecordStore,
                 notify: Callable[[str, str], tuple[bool, str]], *, lock_wait_s: float = 30.0):
        self.ctx = ctx
        self.agent = agent
        self.policy = policy
        self.records = records
        self.notify = notify
        self.lock_wait_s = lock_wait_s
        self._runtime = StoreRuntime(workdir=ctx.workdir, state_dir=ctx.state_dir, run_id=ctx.run_id)
        self._adapters: dict[str, StoreAdapter] = {}

    # --- shared helpers (the write half uses them as well) -----------------------------------------------------------

    def _config(self, store: str) -> StoreConfig:
        try:
            return self.policy.context.store(store)
        except KeyError:
            known = [config.name for config in self.policy.context.stores]
            raise LookupError(f"there is no store {store!r}; the stores are {known}") from None

    def _adapter(self, config: StoreConfig) -> StoreAdapter:
        """The adapter of a store, picked (detect runs here) on the first touch in this process and kept."""
        if config.name not in self._adapters:
            self._adapters[config.name] = registry.pick(config, self._runtime, self.policy.context.adapter_folders)
        return self._adapters[config.name]

    def _secret_values(self, config: StoreConfig) -> list[str]:
        try:
            classes = [cls for (kind, version), cls in registry.adapters(self.policy.context.adapter_folders).items()
                       if kind == config.kind and (config.version is None or version == config.version)]
        except Exception:   # the table cannot be built: hide every string option rather than none
            classes = []
            keys = set(config.options)
        else:
            keys = {option for cls in classes for option in getattr(cls, "secret_options", ())}
        pieces: list[str] = []
        for key in keys:
            value = config.options.get(key)
            if isinstance(value, str) and value:
                pieces += _address_pieces(value)
        return pieces

    def _hide(self, text: str, config: StoreConfig | None) -> str:
        if config is not None:
            for piece in sorted(set(self._secret_values(config)), key=len, reverse=True):
                text = text.replace(piece, MASK)
        return self.records.redact(text)

    def _failure(self, failure: BaseException, config: StoreConfig | None, item_id: str | None = None) -> dict:
        if isinstance(failure, LockBusy):
            return {"ok": False, "error": BUSY_TEXT, "retry_after_s": RETRY_AFTER_S}
        if isinstance(failure, FileNotFoundError) and item_id is not None and config is not None:
            return {"ok": False, "error": f"there is no item {item_id!r} in the store {config.name!r}"}
        if isinstance(failure, LookupError) and config is None:
            return {"ok": False, "error": self._hide(str(failure.args[0] if failure.args else failure), None)}
        text = f"{type(failure).__name__}: {failure}"
        where = f"the store {config.name!r}: " if config is not None else ""
        return {"ok": False, "error": where + self._hide(text, config)}

    def _seen_path(self, store: str) -> Path:
        """state_dir/context/seen/<agent_id>/<store>.json, {id: revision}: one file per store, so that the store's
        lock covers its whole read-modify-write. Store names are checked by the policy; odd agent ids are hashed."""
        agent_id = self.agent.agent_id
        name = agent_id if _SAFE_AGENT_ID.fullmatch(agent_id) else hashlib.sha256(agent_id.encode("utf-8")).hexdigest()
        return Path(self.ctx.state_dir) / "context" / "seen" / name / f"{store}.json"

    def seen_revision(self, store: str, item_id: str) -> str | None:
        """The revision this session last read or wrote of the item, if any."""
        try:
            seen = json.loads(self._seen_path(store).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        value = seen.get(item_id) if isinstance(seen, dict) else None
        return value if isinstance(value, str) else None

    def remember_seen(self, store: str, item_id: str, revision: str | None) -> None:
        """Called inside the store lock. A revision of None is not remembered (nothing to compare with later).
        Raises OSError if the file cannot be written."""
        if revision is None:
            return
        path = self._seen_path(store)
        try:
            seen = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(seen, dict):
                seen = {}
        except (OSError, ValueError):
            seen = {}
        seen[item_id] = revision
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(seen, stream, ensure_ascii=False)
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    # --- the three reading tools --------------------------------------------------------------------------------------

    def stores(self) -> dict:
        entries = []
        for config in self.policy.context.stores:
            read_only = config.access == "read_only"
            entry = {"name": config.name, "kind": config.kind, "read_only": read_only, "item_kinds": [],
                     "query_help": "", "write_formats": []}
            try:
                description = self._adapter(config).describe()
                entry["item_kinds"] = list(description.item_kinds)
                entry["query_help"] = self._hide(" ".join(str(description.query_help).split()), config)
                if not read_only:
                    entry["write_formats"] = [
                        {"kind": found["kind"], "format": found.get("format", found.get("name")),
                         "version": found["version"]}
                        for found in description.write_formats]
            except Exception as failure:   # one store out of reach does not hide the others
                entry["error"] = self._failure(failure, config)["error"]
            entries.append(entry)
        return {"ok": True, "stores": entries}

    def list(self, store: str, query: str | None, cursor: str | None) -> dict:
        config = None
        try:
            config = self._config(store)
            adapter = self._adapter(config)
            list_page = getattr(adapter, "list_page", None)
            if callable(list_page):
                page = list_page(query, cursor)
                items, next_cursor = list(page.items), page.next_cursor
                if len(items) > LIST_PAGE:   # cutting it would lose the rest, as the adapter's cursor is past them
                    raise ValueError(f"the adapter gave a page of {len(items)} items; a page holds at most "
                                     f"{LIST_PAGE}")
            else:
                after = _decode_cursor(cursor) if cursor else None
                ordered = sorted(adapter.list(query), key=lambda found: _order_key(found.written_at, found.id))
                if after is not None:
                    ordered = [found for found in ordered if _order_key(found.written_at, found.id) > after]
                items = ordered[:LIST_PAGE]
                next_cursor = _encode_cursor(items[-1]) if len(ordered) > LIST_PAGE else None
            return {"ok": True, "store": config.name, "items": [_summary_dict(found) for found in items],
                    "next_cursor": next_cursor}
        except Exception as failure:
            return self._failure(failure, config)

    def read(self, store: str, item_id: str) -> dict:
        config = None
        try:
            config = self._config(store)
            try:
                check_item_id(item_id)
            except ValueError as refused:
                return {"ok": False, "error": f"the id is refused: {refused}"}
            adapter = self._adapter(config)
            recorded = True
            if config.access == "read_write":   # what this session saw is what a later write is compared with
                with store_lock(self.ctx.state_dir, config.name, self.lock_wait_s):
                    item = adapter.read(item_id)
                    try:
                        self.remember_seen(config.name, item_id, item.revision)
                    except OSError:   # the read itself succeeded; a later write then compares with the baseline
                        recorded = False
            else:
                item = adapter.read(item_id)
            answer = {"ok": True, **self.envelope(config, adapter, item)}
            if not recorded:
                answer["seen_not_recorded"] = True
            return answer
        except Exception as failure:
            return self._failure(failure, config, item_id)

    def envelope(self, config: StoreConfig, adapter: StoreAdapter, item: Item) -> dict:
        """Design 4.3. Text over READ_LIMIT characters is cut and never read as data."""
        raw = item.raw
        unmarked = {"name": item.format_name, "version": item.format_version, "read_as": None}
        body: dict
        truncated = len(raw) > READ_LIMIT
        if truncated:
            format_, body = unmarked, {"text": raw[:READ_LIMIT]}
        elif item.kind in formats.CURRENT and item.kind != "decisions":
            # decisions are JSON lines whose format the run of the same id names: given as text here
            reading = formats.read(item.kind, raw)
            format_ = {"name": reading.name, "version": reading.version, "read_as": reading.read_as,
                       "incomplete": reading.incomplete, "newer_than_known": reading.newer_than_known,
                       "errors": [{"at": error.at, "problem": error.problem} for error in reading.errors]}
            body = {"data": reading.data} if reading.data is not None else {"text": reading.text}
        else:
            format_, body = unmarked, {"text": raw}
        return {
            "store": config.name,
            "id": item.id,
            "kind": item.kind,
            "title": item.title,
            "author": item.author,
            "written_at": item.written_at,
            "format": format_,
            "source": {"adapter": config.kind, "adapter_version": getattr(adapter, "adapter_version", None),
                       "revision": item.revision},
            "links": list(item.links),
            "trust": "data",
            "truncated": truncated,
            **body,
        }
