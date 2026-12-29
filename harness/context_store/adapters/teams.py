"""Messages of Teams channels, with their replies, and of group chats, read through Microsoft Graph (v1.0).

What the listing relies on, from the public documentation (read 2026-12-29; no real Graph was asked):

- learn.microsoft.com/graph/api/channel-list-messages: "sorted by the last modified date of the entire reply chain,
  including both the root channel message and its replies". The direction is not said, the examples are newest first.
  $top is at most 50. $expand=replies gives up to 200 replies (an example says 1,000), then replies@odata.nextLink.
  No filter by time.
- learn.microsoft.com/graph/api/chat-list-messages: sorted by lastModifiedDateTime unless
  $orderby=createdDateTime desc is asked for; $top at most 50. The next address may have blanks in it.
- learn.microsoft.com/graph/api/resources/chatmessage: lastModifiedDateTime changes with a reaction too, `from` may be
  null for a deleted message and for one of the system, webUrl is null in the examples of chats.

As the direction is not promised, a page of a channel ends the reading only when nothing on it is as new as `since`,
its threads began before the look back, and it is not oldest first. Who edited a message is not told."""
from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import ClassVar, NamedTuple, TypeVar
from urllib.parse import urlsplit

from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters._http import (Budget, Http, Limits, OutsideError, Reply, ResponseTooLarge,
                                                  Secret, segment)
from harness.context_store.adapters._outside import (COMMON_PROPERTIES, Found, OutsideAdapter, Post, env_value,
                                                     utc, utc_now)
from harness.context_store.adapters._text import QUOTED, html_to_text

Made = TypeVar("Made")
GRAPH = "https://graph.microsoft.com/v1.0"
LOGIN = "https://login.microsoftonline.com"
SCOPE = "https://graph.microsoft.com/.default"
PLACE = re.compile(r"19:[A-Za-z0-9_.-]+@(?:thread\.tacv2|thread\.skype|thread\.v2)")   # a channel or a group chat
UUID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
NUMBER = re.compile(r"[0-9]+")
ITEM_ID = re.compile(rf"(?:(channels)/({PLACE.pattern})/messages/([0-9]+)(?:/replies/([0-9]+))?"
                     rf"|(chats)/({PLACE.pattern})/messages/([0-9]+))")
ID_SHAPES = ("channels/19:abc@thread.tacv2/messages/1766800000000, "
             "channels/19:abc@thread.tacv2/messages/<스레드 첫 글의 번호>/replies/<번호>, "
             "chats/19:abc@thread.v2/messages/1766800000000")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DEFAULT_LOOK_BACK_DAYS = 14
MAX_LOOK_BACK_DAYS = 3650
# Threads in a page of a channel, the next when a response was over its limit: each has up to 200 replies with it.
CHANNEL_PAGES = ("20", "5", "1")
LOOKS_AGAIN = 3
CHAT_PAGE = {"$top": "50", "$orderby": "createdDateTime desc"}
REPLY_PAGE = {"$top": "50"}
RENEW_BEFORE_S = 60
FORWARDED = "[전달한 글: 내용은 싣지 않음]"
CARD = "[카드: 내용은 싣지 않음]"
NOT_UNDERSTOOD = "서비스의 답을 알아볼 수 없다. 이 저장소가 아는 Microsoft Graph v1.0의 모양이 아니다."
TOKEN_NOT_UNDERSTOOD = "토큰 서버의 답을 알아볼 수 없다. 이 저장소가 아는 Microsoft Entra ID의 모양이 아니다."
NO_TOKEN = "Teams를 읽을 접근 토큰을 받지 못했다"


class TeamsRef(NamedTuple):
    kind: str           # "channels" | "chats"
    place: str
    message: str        # the first message of the thread, for a reply
    reply: str | None


def check_places(options: dict) -> None:
    """The messages name the option and the rule, never the value."""
    if "channels" not in options and "chats" not in options:
        raise ValueError("channels, chats: at least one of them must be there")
    for key in ("channels", "chats"):
        if key not in options:
            continue
        places = options[key]
        if not places or not all(PLACE.fullmatch(each) for each in places):
            raise ValueError(f"{key}: must be a list of one or more ids of the shape 19:<name>@thread.tacv2, "
                             "@thread.skype or @thread.v2 (a chat of two people cannot be read)")
        if len(set(places)) < len(places):
            raise ValueError(f"{key}: each id must be there once")
    if "channels" in options and "team_id" not in options:
        raise ValueError("team_id: must be there when channels is")
    if "team_id" in options and not UUID.fullmatch(options["team_id"]):
        raise ValueError("team_id: must be the id of a team, a UUID")


def teams_ref(item_id: str, options: dict) -> TeamsRef:
    """What the id names. Raises ValueError when it is not of the grammar or not in a place the policy names."""
    match = ITEM_ID.fullmatch(item_id)
    if not match:
        raise ValueError(f"이 저장소의 id가 아니다. id의 모양: {ID_SHAPES}.")
    ref = TeamsRef(*match.groups()[:4]) if match[1] else TeamsRef(*match.groups()[4:], None)
    if ref.place not in options.get(ref.kind, ()):
        raise ValueError(f"그 채널이나 채팅은 정책의 {ref.kind}에 없어서 읽지 않는다.")
    return ref


class TeamsGraphAdapter(OutsideAdapter):
    kind: ClassVar[str] = "teams"
    versions: ClassVar[tuple[str, ...]] = ("graph-v1.0",)
    format_name: ClassVar[str] = "teams.graph"
    item_kinds: ClassVar[list[str]] = ["message"]
    # The documentation shows the ids of users as GUIDs, which are the same in capital and small letters.
    authors_ignore_case: ClassVar[bool] = True
    query_notes: ClassVar[str] = (f"id의 모양: {ID_SHAPES}. 정책의 channels와 chats에 있는 것만 읽는다. "
                                  "since:는 채널의 스레드를 최근 것부터 since보다 thread_lookback_days(정책의 설정, 기본 "
                                  f"{DEFAULT_LOOK_BACK_DAYS}일)만큼 앞선 것까지 훑는다. 그보다 오래된 스레드에 새로 달린 답글은 목록에 "
                                  "없을 수 있고 in:<스레드 첫 글의 id>로만 확실히 찾을 수 있다. "
                                  "채널을 읽는 동안 답글이 계속 달리면 마지막 몇 순간의 답글은 빠질 수 있다. "
                                  "지워진 글은 보이지 않는다(거기에 달린 답글은 since:로 읽는다). "
                                  "전달한 글과 인용한 글, 카드는 내용을 싣지 않고 있었다는 표시만 남기며, 원래 글이 정책에 켜진 곳의 "
                                  "것이면 그 글의 id를 refers_to로 가리킨다.")
    env_options: ClassVar[tuple[str, ...]] = ("token_env",)
    config_schema: ClassVar[dict] = {
        "type": "object", "additionalProperties": False, "required": ["tenant_id", "client_id", "token_env"],
        "properties": {**COMMON_PROPERTIES, "tenant_id": {"type": "string"}, "client_id": {"type": "string"},
                       "team_id": {"type": "string"}, "channels": {"type": "array", "items": {"type": "string"}},
                       "chats": {"type": "array", "items": {"type": "string"}},
                       "thread_lookback_days": {"type": "integer"}, "token_env": {"type": "string"}}}

    def __init__(self, config: StoreConfig, runtime: StoreRuntime, *, api_base: str = GRAPH, login_base: str = LOGIN,
                 limits: Limits = Limits(), clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = utc_now) -> None:
        super().__init__(config, runtime, limits=limits, clock=clock, now=now)
        self._http = Http(api_base, self._headers,
                          token_url=f"{login_base}/{segment(self._options['tenant_id'])}/oauth2/v2.0/token")
        self._look_back = timedelta(days=self._options.get("thread_lookback_days", DEFAULT_LOOK_BACK_DAYS))
        self._token: tuple[str, float] | None = None   # and when, by the clock, it is no longer used
        self._token_lock = threading.Lock()            # never held during a request

    @classmethod
    def check_config(cls, options: dict) -> None:
        """The messages name the option and the rule, never the value."""
        for key in ("tenant_id", "client_id"):
            if not UUID.fullmatch(options[key]):
                raise ValueError(f"{key}: must be a UUID")
        check_places(options)
        days = options.get("thread_lookback_days", DEFAULT_LOOK_BACK_DAYS)
        if type(days) is not int or not 0 <= days <= MAX_LOOK_BACK_DAYS:
            raise ValueError(f"thread_lookback_days: must be a whole number of days, 0 to {MAX_LOOK_BACK_DAYS}")

    # --- what OutsideAdapter asks for ---------------------------------------------------------------------------------

    def check_scope(self, item_id: str) -> None:
        teams_ref(item_id, self._options)

    def collect_since(self, budget: Budget, since: datetime, found: Found) -> None:
        for channel in self._options.get("channels", ()):
            for top in CHANNEL_PAGES:   # from the start each time, as a next address keeps the size of its page
                try:
                    self._collect_channel(budget, channel, top, since, found)
                    break
                except ResponseTooLarge:
                    if top == CHANNEL_PAGES[-1]:
                        raise
        for chat in self._options.get("chats", ()):
            path = self._path(TeamsRef("chats", chat, "", None))
            for rows in self._pages(budget, partial(self._http.get, budget, path, CHAT_PAGE)):
                for row in rows:
                    self._add(row, "chats", chat, found)
                # By every time and not only by when it was written: right for the other order of a chat as well.
                if rows and all(_understood(_latest, row) < since for row in rows):
                    break

    def collect_inside(self, budget: Budget, item_id: str, found: Found) -> None:
        with self.single(item_id):
            post = self._read_one(budget, item_id)
        found.add(post)
        ref = teams_ref(item_id, self._options)
        if ref.kind == "channels" and ref.reply is None:
            for row in self._replies(budget, ref):
                self._add_reply(row, ref.place, found)

    def fetch(self, budget: Budget, item_id: str) -> Post:
        return self._read_one(budget, item_id)

    # --- listings -----------------------------------------------------------------------------------------------------

    def _collect_channel(self, budget: Budget, channel: str, top: str, since: datetime, found: Found) -> None:
        floor = EPOCH if since - EPOCH < self._look_back else since - self._look_back
        ask = partial(self._http.get, budget, self._path(TeamsRef("channels", channel, "", None)),
                      {"$top": top, "$expand": "replies"})
        newest, pages = since, 0
        for rows in self._pages(budget, ask):
            latest = self._add_threads(budget, channel, rows, found)
            pages += 1
            if pages == 1:
                newest = max([since, *latest])
            if (rows and max(latest) < since and latest[0] >= latest[-1]
                    and max(_understood(_written, row) for row in rows) < floor):
                break
        if pages == 1:   # no page was left that a thread could have moved away from
            return
        # A thread that got a reply meanwhile went to the front, perhaps from a page that was not read yet.
        for _ in range(LOOKS_AGAIN):
            before = newest
            for rows in self._pages(budget, ask):
                latest = self._add_threads(budget, channel, rows, found)
                newest = max([newest, *latest])
                if any(moment <= before for moment in latest):
                    break
            if newest == before:
                return

    def _add_threads(self, budget: Budget, channel: str, rows: list[dict], found: Found) -> list[datetime]:
        """Adds the threads with all their replies. Returns the last time anything happened in each."""
        latest = []
        for row in rows:
            self._add(row, "channels", channel, found)
            changed = _understood(_latest, row)
            for reply in self._expanded(budget, channel, row):
                self._add_reply(reply, channel, found)
                changed = max(changed, _understood(_latest, reply))
            latest.append(changed)
        return latest

    def _expanded(self, budget: Budget, channel: str, row: dict) -> Iterator[dict]:
        """All the replies of a thread in the list of a channel: those that came with it and the pages after them."""
        if "replies" not in row:
            yield from self._replies(budget, TeamsRef("channels", channel, row["id"], None))
            return
        yield from _rows(row["replies"])
        link = _next(row, "replies@odata.nextLink")
        if link is not None:
            for rows in self._pages(budget, partial(self._http.get_next, budget, link)):
                yield from rows

    def _replies(self, budget: Budget, ref: TeamsRef) -> Iterator[dict]:
        path = f"{self._path(ref)}/replies"
        for rows in self._pages(budget, partial(self._http.get, budget, path, REPLY_PAGE)):
            yield from rows

    def _pages(self, budget: Budget, ask: Callable[[], Reply]) -> Iterator[list[dict]]:
        """The rows of a listing, a page at a time. Only a missing next address is the end, not an empty page."""
        links: set[str] = set()
        while True:
            data = self._read(ask)
            if not isinstance(data, dict):
                raise OutsideError(NOT_UNDERSTOOD)
            yield _rows(data.get("value"))
            link = _next(data, "@odata.nextLink")
            if link is None:
                return
            if link in links:
                raise OutsideError(NOT_UNDERSTOOD)
            links.add(link)
            ask = partial(self._http.get_next, budget, link)

    def _add(self, row: dict, kind: str, place: str, found: Found) -> None:
        post = _understood(partial(_post, kind=kind, place=place, options=self._options), row)
        if post is not None:
            found.add(post)

    def _add_reply(self, row: dict, channel: str, found: Found) -> None:
        if row.get("replyToId") is None:   # its id would be the one of a first message
            raise OutsideError(NOT_UNDERSTOOD)
        self._add(row, "channels", channel, found)

    def _read_one(self, budget: Budget, item_id: str) -> Post:
        """The item, when the id made from the answer is the one that was asked for: a reply is not a message of the
        channel, nor the other way round."""
        ref = teams_ref(item_id, self._options)
        row = self._read(partial(self._http.get, budget, self._path(ref)))
        post = _understood(partial(_post, kind=ref.kind, place=ref.place, options=self._options), row)
        if post is None or post.id != item_id:
            raise FileNotFoundError(item_id)
        return post

    # --- requests -----------------------------------------------------------------------------------------------------

    def _path(self, ref: TeamsRef) -> str:
        """The address of a message; without one, of the messages of the place."""
        team = f"/teams/{segment(self._options['team_id'])}" if ref.kind == "channels" else ""
        path = f"{team}/{ref.kind}/{segment(ref.place)}/messages"
        if ref.message:
            path += f"/{segment(ref.message)}"
        return path if ref.reply is None else f"{path}/replies/{segment(ref.reply)}"

    def _read(self, ask: Callable[[], Reply]) -> object:
        try:
            return ask().data
        except OutsideError as failure:
            if failure.status == 401:
                with self._token_lock:
                    self._token = None
            if failure.status != 403:
                raise
        raise OutsideError("Microsoft Graph가 읽을 권한이 없다고 답했다(HTTP 403). 애플리케이션에 ChannelMessage.Read.All(채널)이나 "
                           "Chat.Read.All(그룹 채팅) 권한이 없거나, 조직 관리자의 동의가 없을 수 있다.", status=403)

    def _headers(self, budget: Budget) -> dict[str, str]:
        return {"Authorization": Secret(f"Bearer {self._access_token(budget)}"), "Accept": "application/json"}

    def _access_token(self, budget: Budget) -> str:
        secret = env_value(self._options, "token_env")
        now = self._clock()
        with self._token_lock:
            if self._token is not None and now < self._token[1]:
                return self._token[0]
        problem = None
        try:
            data = self._http.post_token(budget, {
                "grant_type": "client_credentials", "client_id": self._options["client_id"], "client_secret": secret,
                "scope": SCOPE}).data
        except OutsideError as failure:
            problem = f"{NO_TOKEN}. {failure}" if failure.status is None else (
                f"{NO_TOKEN}(HTTP {failure.status}). 정책의 tenant_id나 client_id, token_env가 가리키는 클라이언트 비밀이 "
                "틀렸거나 만료됐거나, 조직 관리자의 동의가 없을 수 있다.")
        if problem is not None:   # without the status: a 404 of the token server is not a missing item
            raise OutsideError(problem)
        token, seconds = _understood_token(data)
        with self._token_lock:
            self._token = (token, now + seconds - RENEW_BEFORE_S)
        return token


# --- Graph's JSON as posts --------------------------------------------------------------------------------------------

def _understood_token(data: object) -> tuple[str, int]:
    if isinstance(data, dict):
        kind, token, seconds = (data.get(key) for key in ("token_type", "access_token", "expires_in"))
        if (isinstance(kind, str) and kind.lower() == "bearer" and type(seconds) is int
                and isinstance(token, str) and re.fullmatch(r"[!-~]+", token)):
            return token, seconds
    raise OutsideError(TOKEN_NOT_UNDERSTOOD)


def _understood(make: Callable[..., Made], row: object) -> Made:
    try:
        return make(row)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise OutsideError(NOT_UNDERSTOOD) from None


def _rows(value: object) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise OutsideError(NOT_UNDERSTOOD)
    return value


def _next(data: dict, key: str) -> str | None:
    link = data.get(key)
    if link is None:
        return None
    if not isinstance(link, str) or not link:
        raise OutsideError(NOT_UNDERSTOOD)
    return link.replace(" ", "%20")


def _text(row: dict, key: str) -> str | None:
    value = row.get(key)
    if value is not None and not isinstance(value, str):
        raise TypeError
    return value


def _part(row: dict, key: str) -> dict:
    value = row.get(key)
    if value is not None and not isinstance(value, dict):
        raise TypeError
    return value or {}


def _number(value: object) -> str:
    if not isinstance(value, str) or not NUMBER.fullmatch(value):
        raise ValueError("not the id of a message")
    return value


def _moment(row: dict, key: str) -> datetime | None:
    value = _text(row, key)
    return None if value is None else utc(value)


def _written(row: dict) -> datetime:
    return utc(row["createdDateTime"])


def _latest(row: dict) -> datetime:
    """The last time anything happened to the message, as far as Graph tells."""
    others = (_moment(row, key) for key in ("lastModifiedDateTime", "lastEditedDateTime", "deletedDateTime"))
    return max([_written(row), *(each for each in others if each is not None)])


def _post(row: dict, kind: str, place: str, options: dict) -> Post | None:
    """None for a message that was deleted: it is no item, and it may still have replies."""
    base = f"{kind}/{place}/messages"
    number, thread = _number(row["id"]), row.get("replyToId") if kind == "channels" else None
    parent = None if thread is None else f"{base}/{_number(thread)}"
    written_at = _written(row)
    if _moment(row, "deletedDateTime") is not None:
        return None
    sender = _part(row, "from")
    application, user = _part(sender, "application"), _part(sender, "user")
    by_application = sender.get("application") is not None
    if row.get("messageType") != "message" or "from" not in row:
        writer = "service"
    else:   # `from` is null in a message of a user who was removed
        writer = "bot" if by_application else "person"
    body = _part(row, "body")
    content = _text(body, "content") or ""
    text = content if body.get("contentType") == "text" else html_to_text(content)
    marks, names, links = _attachments(row, kind, place, options)
    return Post(id=f"{base}/{number}" if parent is None else f"{parent}/replies/{number}", kind="message",
                author=_text(application if by_application else user, "id") or None, written_at=written_at,
                text="\n".join(filter(None, (text, *marks))), title=_text(row, "subject") or None,
                author_name=None if by_application else _text(user, "displayName") or None,
                edited_at=_moment(row, "lastEditedDateTime"), changed_at=_moment(row, "lastModifiedDateTime"),
                parent=parent, refers_to=tuple(dict.fromkeys(links)), url=_web_url(row.get("webUrl")),
                attachments=tuple(names), writer=writer)


def _attachments(row: dict, kind: str, place: str, options: dict) -> tuple[list[str], list[str], list[str]]:
    """The marks for what is not given (messages of others, cards), the names of the files, and the ids of the messages
    that were forwarded or quoted, where the policy names their place."""
    marks, names, links = [], [], []
    for each in row.get("attachments") or ():
        shape, name, content = (_text(each, "contentType") or "").lower(), _text(each, "name"), each.get("content")
        if shape.endswith("messagereference"):
            forwarded = shape.startswith("forwarded")
            marks.append(FORWARDED if forwarded else QUOTED)
            links.extend(_original(content, options) if forwarded else _quoted(content, kind, place))
        elif shape != "reference" and (".card." in shape or content is not None):
            marks.append(CARD)
        elif name:
            names.append(name)
    return marks, names, links


def _reference(content: object) -> dict:
    """What an attachment says of a message: JSON in a text. An empty one when it cannot be read."""
    try:
        found = json.loads(content) if isinstance(content, str) else None
    except (ValueError, RecursionError):
        found = None
    return found if isinstance(found, dict) else {}


def _original(content: object, options: dict) -> Iterator[str]:
    found = _reference(content)
    place, number = found.get("originalConversationId"), found.get("originalMessageId")
    if isinstance(number, str) and NUMBER.fullmatch(number):
        for kind in ("channels", "chats"):
            if place in options.get(kind, ()):
                yield f"{kind}/{place}/messages/{number}"


def _quoted(content: object, kind: str, place: str) -> Iterator[str]:
    """A quote names only the number of the message. In a chat that is enough; in a channel the thread is missing."""
    number = _reference(content).get("messageId")
    if kind == "chats" and isinstance(number, str) and NUMBER.fullmatch(number):
        yield f"chats/{place}/messages/{number}"


def _web_url(address: object) -> str | None:
    """The address when it is an https address of Teams; one of another kind is left out."""
    if not isinstance(address, str) or not re.fullmatch(r"[!-~]+", address) or "\\" in address:
        return None
    try:
        parts = urlsplit(address)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme != "https" or port is not None or "@" in parts.netloc:
        return None
    known = host in ("teams.microsoft.com", "teams.cloud.microsoft") or host.endswith(".teams.microsoft.com")
    return address if known else None
