"""The common layer every context store goes through: which stores there are, their listings and their items.

This is the execution part of the context tools. It does not decide what the agent reads or writes, or when: it
checks ids, orders and pages listings, reads formats, cuts long texts, builds the envelope (design 4.3), enforces the
policy and the agreed formats on writes, keeps a writer from overwriting what it has not seen, and turns every failure
into an answer with nothing secret in it. Adapters hand over raw text only.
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
from harness.context_store.adapter import (Item, ItemSummary, NoSuchItem, StoreAdapter, StoreBusy, StoreConfig,
                                           StoreRuntime)
from harness.context_store.limits import LIST_PAGE, READ_LIMIT
from harness.context_store.locks import LockBusy, store_lock
from harness.context_store.paths import check_item_id, slot
from harness.policy import Policy
from harness.records import RecordStore, mask, now_iso

RETRY_AFTER_S = 10
BUSY_TEXT = "다른 세션이 쓰는 중이다. 잠시 뒤에 다시 부르면 된다."
BODY_KEYS = ("data", "text")
_MIN_PIECE = 3   # parts of an address shorter than this are not hidden on their own (the whole value always is)
_SAFE_AGENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
ATTRIBUTE_KEYS = ("edited_at", "edited_by", "author_kind", "url", "author_name", "state", "labels", "attachments")
ATTRIBUTE_TEXT_LIMIT = 2000
ATTRIBUTE_LIST_LIMIT = 50
_ATTRIBUTE_LISTS = ("labels", "attachments")
_ATTRIBUTES_KEPT_IN_RECORD = ("edited_at", "edited_by", "author_kind", "url")   # the others become measures
_RECORD_TEXT_LIMIT = 200   # characters of an error's place or problem the decisions record keeps
_WRITE_ARG_KEYS = ("store", "kind", "id", "based_on")
_WRITE_RESULT_KEYS = ("ok", "written", "id", "revision", "conflict", "permitted", "notified", "rejections_for_item",
                      "retry_after_s", "error")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)


def body_text(value: object) -> str:
    """The text a body is measured by: a string as it is, anything else as compact, key-sorted JSON."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: object) -> dict:
    text = body_text(value)
    return {"length": len(text), "sha256": hashlib.sha256(text.encode("utf-8", errors="backslashreplace")).hexdigest()}


def _short(value: object, redact: Callable) -> object:
    """A place or problem as the record keeps it: secrets hidden first (a cut must not split one), then cut."""
    return redact(value)[:_RECORD_TEXT_LIMIT] if isinstance(value, str) else value


def _errors_view(errors: object, redact: Callable, keep_problem: bool = False) -> object:
    """Where each format error is (key names come from the body, so hidden and cut), and with keep_problem its
    problem as well (also hidden and cut): a problem can quote the body or a value under an unknown key."""
    if not isinstance(errors, list):
        return errors
    view = []
    for error in errors:
        found = error if isinstance(error, dict) else {}
        entry = {"at": _short(found.get("at"), redact)}
        if keep_problem:
            entry["problem"] = _short(found.get("problem"), redact)
        view.append(entry)
    return view


def _measured(value: object) -> object:
    return value if value is None else _digest(value)


def _outside_view(found: dict) -> dict:
    """An item (envelope or listing entry) of an outside store as the record keeps it: the text a person wrote in the
    outside service (title, a display name, state, labels, attachment names) only as a measure."""
    view = dict(found)
    if "title" in view:
        view["title"] = _measured(view["title"])
    if view.get("author_is_name") is True and "author" in view:
        view["author"] = _measured(view["author"])
    if isinstance(view.get("attributes"), dict):
        view["attributes"] = {key: value if key in _ATTRIBUTES_KEPT_IN_RECORD else _measured(value)
                              for key, value in view["attributes"].items()}
    return view


def _current_view(envelope: dict) -> dict:
    """The current item of a conflict as the record keeps it: where it is, its revision, and its body's measure."""
    source = envelope.get("source") if isinstance(envelope.get("source"), dict) else {}
    view = {"store": envelope.get("store"), "id": envelope.get("id"), "revision": source.get("revision")}
    for key in BODY_KEYS:
        if envelope.get(key) is not None:
            view.update(_digest(envelope[key]))
            break
    return view


def _write_view(args: dict, result: dict, redact: Callable) -> tuple[dict, dict]:
    args_view = {key: args[key] for key in _WRITE_ARG_KEYS if key in args}
    if "data" in args:
        args_view["data"] = _digest(args["data"])
    view = {key: result[key] for key in _WRITE_RESULT_KEYS if key in result}
    if "errors" in result:
        view["errors"] = _errors_view(result["errors"], redact, keep_problem=True)
    if isinstance(result.get("current"), dict):
        view["current"] = _current_view(result["current"])
    elif "current" in result:
        view["current"] = None
    return args_view, view


def _store_view(store):
    """A store of the `context_stores` answer without the Schemas of its write formats (large, and constant)."""
    if not isinstance(store, dict) or not isinstance(store.get("write_formats"), list):
        return store
    return {**store, "write_formats": [{key: value for key, value in found.items() if key != "schema"}
                                       if isinstance(found, dict) else found for found in store["write_formats"]]}


def _envelope_view(envelope: dict, redact: Callable) -> dict:
    view = {key: value for key, value in envelope.items() if key not in BODY_KEYS and key != "current"}
    if "author_listed" in view:   # only an outside store's envelope has it
        view = _outside_view(view)
    if isinstance(view.get("items"), list):
        view["items"] = [_outside_view(found) if isinstance(found, dict) and "author_listed" in found else found
                         for found in view["items"]]
    format_ = envelope.get("format")
    if isinstance(format_, dict) and "errors" in format_:
        view["format"] = {**format_, "errors": _errors_view(format_["errors"], redact),
                          "error_count": len(format_["errors"]) if isinstance(format_["errors"], list) else 0}
    for key in BODY_KEYS:
        if envelope.get(key) is not None:
            view.update(_digest(envelope[key]))
            break
    source = envelope.get("source")
    if "revision" not in view and isinstance(source, dict) and "revision" in source:
        view["revision"] = source["revision"]
    if isinstance(envelope.get("current"), dict):
        view["current"] = _envelope_view(envelope["current"], redact)
    return view


def record_view(tool: str, args: dict, result: dict, *, redact: Callable) -> tuple[dict, dict]:
    """What the decisions record keeps of a context tool call: everything but the bodies (`data`, `text`, `current`),
    which are replaced by their length in characters and the SHA-256 of their UTF-8 bytes.

    The places (and, of a refused write, the problems) of format errors are passed through `redact` (the caller
    hands in `RecordStore.redact`) and cut to 200 characters; the answer the agent gets keeps them in full.
    A write keeps only the agreed keys of its arguments and answer; a conflict's `current` becomes
    {store, id, revision, length, sha256}. `redact` is required: cutting without hiding could split a secret.
    `length` and `sha256` in the record are of the body after secret masking, so they can differ from the stored
    bytes when the body held a secret. Whatever the tool name (a misspelled one included), `data` and `text` in the
    arguments become their measure and `_raw` is dropped."""
    if tool == "context_write":
        return _write_view(args, result, redact)
    args_view = {key: value for key, value in args.items() if key != "_raw"}
    for key in BODY_KEYS:
        if key in args_view:
            args_view[key] = _digest(args_view[key])
    view = _envelope_view(result, redact)
    if tool == "context_stores" and isinstance(view.get("stores"), list):
        view["stores"] = [_store_view(store) for store in view["stores"]]
    if isinstance(view.get("error"), str):
        view["error"] = view["error"][:_RECORD_TEXT_LIMIT]
    return args_view, view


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
        try:
            long_enough, always = _url_pieces(value)
        except ValueError:   # e.g. "Invalid IPv6 URL": the whole value is hidden, as always
            return [value]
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


def _summary_dict(summary: ItemSummary, outside: bool = False) -> dict:
    entry = {"id": summary.id, "kind": summary.kind, "title": summary.title, "author": summary.author,
             "written_at": summary.written_at}
    if outside:
        entry["author_listed"] = summary.author_listed
        if summary.author_is_name:
            entry["author_is_name"] = True
    return entry


def _attributes(raw: dict) -> dict:
    """The agreed attributes of an item from an outside service, each of its agreed type and cut; the rest is left
    out, and so is a value of the wrong type (a list with a member that is not text goes whole). `raw` is not changed."""
    found: dict = {}
    for key in ATTRIBUTE_KEYS:
        value = raw.get(key)
        if key == "edited_at" and value is None and key in raw:
            found[key] = None
        elif key in _ATTRIBUTE_LISTS:
            if isinstance(value, list) and all(isinstance(member, str) for member in value):
                found[key] = [member[:ATTRIBUTE_TEXT_LIMIT] for member in value[:ATTRIBUTE_LIST_LIMIT]]
        elif isinstance(value, str):
            found[key] = value[:ATTRIBUTE_TEXT_LIMIT]
    return found


def _write_json(path: Path, value: object) -> None:
    """Whole or not at all: a temporary file in the same folder, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _not_replaceable(kind: str, raw: str, place: str) -> str | None:
    """Why a stored item of an agreed kind must not be overwritten, or None. Fails closed: an item that was cut on
    reading, or whose version cannot be told, is not replaced; it may be someone's half-written work. An empty
    stored file has nothing to lose and is replaced. A v0 manifest (a JSON object without `format`) is too; no other
    agreed kind has an unmarked form, so of such an item the version cannot be told."""
    name = formats.CURRENT[kind][0]
    unreadable = (f"cannot be read as {name}. context_write neither overwrites nor removes such an item, "
                  f"so a person has to fix or remove the item {place!r}")
    if len(raw) > READ_LIMIT:   # first: what was cut off may hold more than the blanks that were kept
        return f"is too long to be read whole, so it {unreadable}"
    if not raw.strip():
        return None
    reading = formats.read(kind, raw)
    if reading.newer_than_known:
        return (f"is of a newer version of {name} than this harness knows. A newer harness is needed to write it "
                "(or a person decides); it is not overwritten")
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return f"is not JSON, so it {unreadable}"
    if not isinstance(parsed, dict):
        return f"is not a JSON object, so it {unreadable}"
    if reading.version is None:
        return f"has no format or version that can be told, so it {unreadable}"
    return None


def _refused(problem: str) -> dict:
    return {"ok": False, "written": False, "error": problem}


class ContextService:
    def __init__(self, ctx: RunContext, agent: AgentRef, policy: Policy, records: RecordStore,
                 notify: Callable[[str, str], tuple[bool, str]], *, lock_wait_s: float = 30.0):
        self.ctx = ctx
        self.agent = agent
        self.policy = policy
        self.records = records
        self.notify = notify
        self.lock_wait_s = lock_wait_s
        self._runtime = StoreRuntime(workdir=ctx.workdir, state_dir=ctx.state_dir, run_id=ctx.run_id,
                                     secret_env_names=policy.context.secret_env_names)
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

    def _host_places(self) -> set[str]:
        """The run-state folder and the working folder as the host names them (as given and resolved): an OSError
        about a file under them would otherwise show the host's layout to the agent."""
        places = set()
        for folder in (self.ctx.state_dir, self.ctx.workdir):
            places.add(str(folder))
            try:
                places.add(str(Path(folder).resolve()))
            except OSError:
                pass
        return {place for place in places if place not in ("", "/", ".")}

    def _hide(self, text: str, config: StoreConfig | None) -> str:
        """The policy's secret values and the store's location pieces, hidden together over the original text
        (records.mask merges overlapping matches): two passes would let one piece split another. The host's
        run-state and working folders are among the pieces (see _host_places)."""
        pieces = set(self.records.secrets) | self._host_places()
        if config is not None:
            pieces.update(self._secret_values(config))
        return mask(text, pieces)

    def _failure(self, failure: BaseException, config: StoreConfig | None, item_id: str | None = None) -> dict:
        if isinstance(failure, LockBusy):
            return {"ok": False, "error": BUSY_TEXT, "retry_after_s": RETRY_AFTER_S}
        if isinstance(failure, StoreBusy):
            after = RETRY_AFTER_S if failure.retry_after_s is None else failure.retry_after_s
            return {"ok": False, "error": self._hide(str(failure), config), "retry_after_s": after}
        if isinstance(failure, NoSuchItem) and config is not None:
            return {"ok": False, "error": f"the store {config.name!r}: {self._hide(str(failure), config)}"}
        if isinstance(failure, FileNotFoundError) and item_id is not None and config is not None:
            return {"ok": False, "error": self._hide(f"there is no item {item_id!r} in the store {config.name!r}",
                                                     config)}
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
        _write_json(path, seen)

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
                         "version": found["version"],
                         **({"schema": formats.schema_of(found["kind"])} if found["kind"] in formats.AGENT_KINDS
                            else {})}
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
            outside = bool(getattr(adapter, "outside", False))
            listed_at = None
            list_page = getattr(adapter, "list_page", None)
            if callable(list_page):
                page = list_page(query, cursor)
                items, next_cursor = list(page.items), page.next_cursor
                if len(items) > LIST_PAGE:   # cutting it would lose the rest, as the adapter's cursor is past them
                    raise ValueError(f"the adapter gave a page of {len(items)} items; a page holds at most "
                                     f"{LIST_PAGE}")
            else:
                after = _decode_cursor(cursor) if cursor else None
                found_items = adapter.list(query)
                listed_at = getattr(found_items, "listed_at", None) if outside else None
                ordered = sorted(found_items, key=lambda found: _order_key(found.written_at, found.id))
                if after is not None:
                    ordered = [found for found in ordered if _order_key(found.written_at, found.id) > after]
                items = ordered[:LIST_PAGE]
                next_cursor = _encode_cursor(items[-1]) if len(ordered) > LIST_PAGE else None
            return {"ok": True, "store": config.name, "items": [_summary_dict(found, outside) for found in items],
                    "next_cursor": next_cursor, **({} if listed_at is None else {"listed_at": listed_at})}
        except Exception as failure:
            return self._failure(failure, config)

    def read(self, store: str, item_id: str) -> dict:
        config = None
        try:
            config = self._config(store)
            try:
                check_item_id(item_id)
            except ValueError as refused:
                return {"ok": False, "error": self._hide(f"the id is refused: {refused}", config)}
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
        if item.kind == "decisions":
            # JSON lines whose format the run record of the same id names: always given as text
            format_ = self._decisions_format(adapter, item.id)
            if truncated:   # a cut text is never read as data of a version
                format_ = {**format_, "read_as": None}
            body = {"text": raw[:READ_LIMIT] if truncated else raw}
        elif truncated:
            format_, body = unmarked, {"text": raw[:READ_LIMIT]}
        elif item.kind in formats.CURRENT:
            reading = formats.read(item.kind, raw)
            format_ = {"name": reading.name, "version": reading.version, "read_as": reading.read_as,
                       "incomplete": reading.incomplete, "newer_than_known": reading.newer_than_known,
                       "errors": [{"at": error.at, "problem": error.problem} for error in reading.errors]}
            body = {"data": reading.data} if reading.data is not None else {"text": reading.text}
        else:
            format_, body = unmarked, {"text": raw}
        outside_keys: dict = {}
        if getattr(adapter, "outside", False):
            outside_keys["author_listed"] = item.author_listed
            if item.author_is_name:
                outside_keys["author_is_name"] = True
            outside_keys["attributes"] = _attributes(item.attributes or {})
        return {
            "store": config.name,
            "id": item.id,
            "kind": item.kind,
            "title": item.title,
            "author": item.author,
            "written_at": item.written_at,
            **outside_keys,
            "format": format_,
            "source": {"adapter": config.kind, "adapter_version": getattr(adapter, "adapter_version", None),
                       "revision": item.revision},
            "links": list(item.links),
            "trust": "data",
            "truncated": truncated,
            **body,
        }

    @staticmethod
    def _decisions_format(adapter: StoreAdapter, item_id: str) -> dict:
        """What the run record of the same id says its decisions are written in: version 0 when there is no run record
        (an older harness wrote it); an error entry, never version 0, when the record is there but cannot be used."""
        name_known, current = formats.CURRENT["decisions"]

        def unreadable(problem: str) -> dict:
            return {"name": name_known, "version": None, "read_as": None,
                    "errors": [{"at": "decisions_format", "problem": problem}]}

        try:
            run_item = adapter.read("runs/" + item_id.split("/", 1)[1].removesuffix(".jsonl") + ".json")
        except FileNotFoundError:
            return {"name": name_known, "version": 0, "read_as": 0}
        except Exception:
            return unreadable("the run record could not be read")
        try:
            record = json.loads(run_item.raw)
        except ValueError:
            return unreadable("the run record is not JSON")
        if not isinstance(record, dict):
            return unreadable("the run record is not a JSON object")
        if "decisions_format" not in record:
            return {"name": name_known, "version": 0, "read_as": 0}   # an older harness wrote the run record
        named = record["decisions_format"]
        if not isinstance(named, dict):
            return unreadable("decisions_format is not an object")
        name, version = named.get("name"), named.get("version")
        if not isinstance(name, str) or isinstance(version, bool) or not isinstance(version, int) or version < 0:
            return unreadable("decisions_format needs a name (text) and a version (a whole number)")
        if version > current:
            return {"name": name, "version": version, "read_as": None, "newer_than_known": True}
        return {"name": name, "version": version, "read_as": version}

    # --- writing --------------------------------------------------------------------------------------------------------

    def write(self, store: str, kind: str, item_id: str | None, data: object, based_on: str | None) -> dict:
        """Checks, in this order: the store, its access, the kind, the id and its place, `format_check: off` on a shared
        store, `write_needs_permission`; then stamps who wrote it, hides secrets and (under `enforce`) checks the
        format. Inside the store lock: an item of a newer version than known is not overwritten, the version to
        compare against is chosen, the adapter writes, and what this session saw is updated. Never raises."""
        config = None
        try:
            config = self._config(store)
            return self._write(config, kind, item_id, data, based_on)
        except Exception as failure:
            return {**self._failure(failure, config), "written": False}

    def _write(self, config: StoreConfig, kind: str, item_id: str | None, data: object,
               based_on: str | None) -> dict:
        if config.access != "read_write":
            return _refused(f"the store {config.name!r} is read_only: nothing is written to it")
        if kind not in formats.AGENT_KINDS:
            return _refused(f"the kind {kind!r} is not written with this tool; it writes {list(formats.AGENT_KINDS)} "
                            "(run and decisions are the records the code writes)")
        if based_on is not None and not isinstance(based_on, str):
            return _refused("based_on must be a revision (a string) or left out")
        try:
            if item_id is not None:
                check_item_id(item_id)
            adapter = self._adapter(config)
            shared = bool(getattr(type(adapter), "shared", False))
            place = slot(kind, config.service, shared, item_id)
        except ValueError as refused:
            return _refused(self._hide(f"the id is refused: {refused}", config))
        if self.records.redact(place) != place:   # it would become a file name or a path in the store
            return _refused("the id holds a secret value: it is not used as a place, and is not repeated here")
        if shared and self.policy.context.format_check == "off":
            return _refused(f"context.format_check is off, and the store {config.name!r} is shared (kept by several "
                            "services together): its format is kept, so it is not written to while the check is off")
        if config.write_needs_permission:
            mode = self.policy.action_mode("write_context")
            if mode != "execute":
                notice = (f"context_write to the store {config.name!r}, item {place!r}, was not done: the store has "
                          f"write_needs_permission and actions.write_context is {mode}")
                notified, _ = self.notify("write_context", self._hide(notice, config))
                return {"ok": True, "written": False, "permitted": False, "notified": bool(notified)}
        if not isinstance(data, dict):
            return self._rejected(config, place, [formats.FormatError("", "must be a JSON object")])
        expected = self.policy.context.service
        if expected and kind == "manifest" and isinstance(data.get("service"), str) and data["service"] != expected:
            return self._rejected(config, place, [formats.FormatError(
                "service", f"must be the policy's context.service: {expected}")])
        stamped = self.records.redact(formats.stamp(kind, data, self.ctx.run_id, self.agent.agent_id, now_iso()))
        if self.policy.context.format_check == "enforce":
            errors = formats.validate(kind, stamped)
            if errors:
                return self._rejected(config, place, errors)
        text = json.dumps(stamped, ensure_ascii=False, indent=2) + "\n"
        if len(text) > READ_LIMIT:   # an item that long could never be read whole, so never be replaced
            return self._rejected(config, place, [formats.FormatError(
                "", f"the item is {len(text)} characters, the limit is {READ_LIMIT}")])
        return self._write_locked(config, adapter, kind, place, text, based_on)

    def _rejected(self, config: StoreConfig, place: str, errors: list) -> dict:
        """A refused write of the format: the count of refusals of (store, id) in this run goes up, under the store's
        lock, in the store's own file (state_dir/context/rejections/<store>.json, {id: n})."""
        answer = {"ok": True, "written": False,
                  "errors": [{"at": error.at, "problem": error.problem} for error in errors]}
        path = Path(self.ctx.state_dir) / "context" / "rejections" / f"{config.name}.json"
        try:
            with store_lock(self.ctx.state_dir, config.name, self.lock_wait_s):
                try:
                    counts = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    counts = {}
                if not isinstance(counts, dict):
                    counts = {}
                previous = counts.get(place)
                count = (previous if isinstance(previous, int) and not isinstance(previous, bool) else 0) + 1
                counts[place] = count
                _write_json(path, counts)
        except LockBusy:   # the refusal of the format stands; only its count is missing
            return {**answer, "rejections_for_item": None,
                    "count_not_recorded": "another session held the store's lock, so this refusal was not counted"}
        except OSError as failure:
            return {**answer, "rejections_for_item": None,
                    "count_not_recorded": "the count could not be written, so this refusal was not counted: "
                                          + self._hide(f"{type(failure).__name__}: {failure}", config)}
        return {**answer, "rejections_for_item": count}

    def _remember(self, store: str, place: str, revision: str | None) -> bool:
        try:
            self.remember_seen(store, place, revision)
        except OSError:   # the write itself is done; a later write then compares with the baseline
            return False
        return True

    def _write_locked(self, config: StoreConfig, adapter: StoreAdapter, kind: str, place: str, text: str,
                      based_on: str | None) -> dict:
        with store_lock(self.ctx.state_dir, config.name, self.lock_wait_s):
            try:
                stored = adapter.read(place)
            except FileNotFoundError:
                stored = None
            if stored is not None:
                problem = _not_replaceable(kind, stored.raw, place)
                if problem:
                    return _refused(f"the item {place!r} {problem}")
            # what the writer saw: its own based_on, else what this session last read or wrote, else the store's
            # baseline; None compares with nothing
            compare = based_on if based_on is not None else self.seen_revision(config.name, place)
            if compare is None:
                compare = adapter.baseline(place)
            result = adapter.write(place, text, compare)
            if result.written:
                answer = {"ok": True, "written": True, "id": result.id or place, "revision": result.revision}
                recorded = self._remember(config.name, place, result.revision)
            elif result.conflict:
                current = result.current
                answer = {"ok": True, "written": False, "conflict": True, "id": place,
                          "current": None if current is None else self.envelope(config, adapter, current)}
                # what the writer was handed counts as read, so it can merge and write again
                recorded = self._remember(config.name, place, "absent" if current is None else current.revision)
            else:
                refused = _refused(self._hide(f"the store {config.name!r} did not write the item: "
                                              f"{result.error or 'no reason given'}", config))
                if getattr(result, "retry_after_s", None) is not None:
                    refused["retry_after_s"] = result.retry_after_s
                return refused
        if not recorded:
            answer["seen_not_recorded"] = True
        return answer
