"""Messages of Slack channels, with the replies of their threads, read over the Web API.

As with the other services, the id of a post is made from what Slack answered, never from what was asked for. Slack
answers a failure with 200 and `ok: false`, so every answer is checked for `ok` before it is read; a wrong token is
told as such and is never taken for an empty channel."""
from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import ClassVar, TypeVar
from urllib.parse import parse_qs, urlsplit

from harness.context_store.adapter import StoreBusy, StoreConfig, StoreRuntime
from harness.context_store.adapters._http import Budget, Http, Limits, OutsideError, Secret
from harness.context_store.adapters._outside import (COMMON_PROPERTIES, UNKNOWN_EDITOR, Found, OutsideAdapter, Post,
                                                     env_value)

Made = TypeVar("Made")
API = "https://slack.com/api"
CHANNEL = re.compile(r"[CG][A-Z0-9]+")
TS = re.compile(r"[0-9]{10}\.[0-9]{6}")
ITEM_ID = re.compile(rf"channels/({CHANNEL.pattern})/messages/({TS.pattern})(?:/replies/({TS.pattern}))?")
ID_SHAPES = "channels/C0123ABCD/messages/1766800000.000100, channels/C0123ABCD/messages/<스레드의 ts>/replies/<ts>"
WORKSPACE_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.slack\.com")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
ONE_MICROSECOND = timedelta(microseconds=1)
DEFAULT_LOOK_BACK_DAYS = 14
MAX_LOOK_BACK_DAYS = 3650
PERSON_SUBTYPES = {"file_share", "me_message", "thread_broadcast", "reply_broadcast"}
FORWARDED = "[전달한 글: 내용은 싣지 않음]"
NOT_UNDERSTOOD = "서비스의 답을 알아볼 수 없다. 이 저장소가 아는 Slack Web API의 모양이 아니다."
NOT_AUTHENTICATED = {"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive",
                     "missing_scope", "no_permission", "access_denied", "not_allowed_token_type",
                     "team_access_not_granted", "ekm_access_denied", "org_login_required"}
NO_CHANNEL = {"channel_not_found", "not_in_channel"}
NO_SUCH_ITEM = {"thread_not_found", "message_not_found"}
TEXT_OBJECTS = {"mrkdwn", "plain_text"}
MAX_BLOCK_DEPTH = 20


def moment_of(ts: str) -> datetime:
    """The time of a ts, in whole microseconds: the two halves are numbers of their own, never a float."""
    if not isinstance(ts, str) or not TS.fullmatch(ts):
        raise ValueError("not a ts")
    seconds, _, micro = ts.partition(".")
    return EPOCH + timedelta(seconds=int(seconds), microseconds=int(micro))


def ts_of(moment: datetime) -> str:
    """The ts of a time, with six decimals; nothing before 1970 is asked for."""
    micro = max(0, (moment - EPOCH) // ONE_MICROSECOND)
    return f"{micro // 1_000_000}.{micro % 1_000_000:06d}"


class SlackAdapter(OutsideAdapter):
    kind: ClassVar[str] = "slack"
    versions: ClassVar[tuple[str, ...]] = ("web-api",)
    format_name: ClassVar[str] = "slack.web"
    item_kinds: ClassVar[list[str]] = ["message"]
    query_notes: ClassVar[str] = (f"id의 모양: {ID_SHAPES}. 채널은 정책의 channels에 있는 것만 읽는다. "
                                  "since:는 채널의 글을 since보다 thread_lookback_days(정책의 설정, 기본 "
                                  f"{DEFAULT_LOOK_BACK_DAYS}일)만큼 앞서부터 훑어 그 가운데 마지막 답글이 since 뒤인 스레드의 답글을 읽는다. "
                                  "그래서 그보다 오래된 스레드에 새로 달린 답글은 in:<스레드 첫 글의 id>로만 찾을 수 있다. "
                                  "지워진 글은 보이지 않는다(거기에 달린 답글은 읽는다). "
                                  "무료 워크스페이스는 오래된 글을 숨기므로, 먼 과거의 빈 목록은 글이 없다는 증거가 아니다. "
                                  "전달한 글이나 인용한 글은 내용을 싣지 않고 전달한 글이 있다는 표시만 남기며, "
                                  "원래 글의 채널이 정책에 켜져 있으면 그 글의 id를 refers_to로 가리킨다. "
                                  "원래 글이 답글인데 Slack이 스레드를 알려 주지 않으면 그 id는 채널의 글로 적히고, "
                                  "읽으면 \"항목이 없다\"가 나올 수 있다.")
    env_options: ClassVar[tuple[str, ...]] = ("token_env",)
    config_schema: ClassVar[dict] = {
        "type": "object", "additionalProperties": False, "required": ["channels", "token_env"],
        "properties": {**COMMON_PROPERTIES, "channels": {"type": "array", "items": {"type": "string"}},
                       "thread_lookback_days": {"type": "integer"}, "token_env": {"type": "string"}}}

    def __init__(self, config: StoreConfig, runtime: StoreRuntime, *, api_base: str = API, limits: Limits = Limits(),
                 clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(config, runtime, limits=limits, clock=clock)
        self._http = Http(api_base, self._headers)
        self._channels: list[str] = self._options["channels"]
        self._look_back = timedelta(days=self._options.get("thread_lookback_days", DEFAULT_LOOK_BACK_DAYS))
        self._workspace: str | None = None   # the address of the workspace, once Slack has told it

    @classmethod
    def check_config(cls, options: dict) -> None:
        """The messages name the option and the rule, never the value."""
        channels = options["channels"]
        if not isinstance(channels, list) or not channels or not all(
                isinstance(each, str) and CHANNEL.fullmatch(each) for each in channels):
            raise ValueError("channels: must be a list of one or more channel ids: C or G, then capital letters and "
                             "digits")
        if len(set(channels)) < len(channels):
            raise ValueError("channels: each channel must be there once")
        days = options.get("thread_lookback_days", DEFAULT_LOOK_BACK_DAYS)
        if type(days) is not int or not 0 <= days <= MAX_LOOK_BACK_DAYS:
            raise ValueError(f"thread_lookback_days: must be a whole number of days, 0 to {MAX_LOOK_BACK_DAYS}")

    def _headers(self, budget: Budget) -> dict[str, str]:
        return {"Authorization": Secret(f"Bearer {env_value(self._options, 'token_env')}"),
                "Accept": "application/json"}

    # --- what OutsideAdapter asks for ---------------------------------------------------------------------------------

    def check_scope(self, item_id: str) -> None:
        found = ITEM_ID.fullmatch(item_id)
        if not found:
            raise ValueError(f"이 저장소의 id가 아니다. id의 모양: {ID_SHAPES}.")
        if found[1] not in self._channels:
            raise ValueError("그 채널은 정책의 channels에 없어서 읽지 않는다.")

    def collect_since(self, budget: Budget, since: datetime, found: Found) -> None:
        for channel in self._channels:
            oldest = ts_of(EPOCH if since - EPOCH < self._look_back else since - self._look_back)
            query = {"channel": channel, "oldest": oldest, "inclusive": "true", "limit": "200"}
            for rows in self._pages(budget, "conversations.history", query):
                for row in rows:
                    post = _understood(partial(_post, channel=channel, channels=self._channels), row)
                    if post is not None:
                        found.add(post)
                    opened, latest = _understood(_thread, row)
                    if opened and (latest is None or latest >= since):
                        self._add_replies(budget, channel, row["ts"], ts_of(since), found)

    def collect_inside(self, budget: Budget, item_id: str, found: Found) -> None:
        post, row = self._read_one(budget, item_id)
        found.add(post)
        channel, ts, reply = ITEM_ID.fullmatch(item_id).groups()
        if reply is None and _understood(_thread, row)[0]:
            self._add_replies(budget, channel, ts, None, found)

    def fetch(self, budget: Budget, item_id: str) -> Post:
        post, _ = self._read_one(budget, item_id)
        channel, ts, reply = ITEM_ID.fullmatch(item_id).groups()
        return replace(post, author_name=self._author_name(budget, post),
                       url=self._url(budget, channel, ts if reply is None else reply, None if reply is None else ts))

    # --- shared -------------------------------------------------------------------------------------------------------

    def _call(self, budget: Budget, method: str, query: dict[str, str]) -> dict:
        reply = self._http.get(budget, f"/{method}", query)
        data = reply.data
        if not isinstance(data, dict) or type(data.get("ok")) is not bool:
            raise OutsideError(NOT_UNDERSTOOD)
        if not data["ok"]:
            raise _failure(data.get("error"), reply.headers.get("retry-after", ""))
        return data

    def _pages(self, budget: Budget, method: str, query: dict[str, str]) -> Iterator[list[dict]]:
        """The messages of a listing, a page at a time. The next page is the one the cursor names, also after an empty
        page; no cursor is the end, and an answer that says there is more without one is not understood."""
        cursors: set[str] = set()
        query = dict(query)
        while True:
            data = self._call(budget, method, query)
            rows = data.get("messages")
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise OutsideError(NOT_UNDERSTOOD)
            yield rows
            metadata = data.get("response_metadata")
            cursor = metadata.get("next_cursor") if isinstance(metadata, dict) else None
            if cursor is None or cursor == "":
                if data.get("has_more") is True:
                    raise OutsideError(NOT_UNDERSTOOD)
                return
            if not isinstance(cursor, str) or cursor in cursors:
                raise OutsideError(NOT_UNDERSTOOD)
            cursors.add(cursor)
            query["cursor"] = cursor

    def _add_replies(self, budget: Budget, channel: str, thread: str, oldest: str | None, found: Found) -> None:
        """The replies of a thread, as they come: the first message of the thread can come at the head of a page, and
        that is not a reply to itself."""
        query = {"channel": channel, "ts": thread, "inclusive": "true", "limit": "200"}
        if oldest is not None:
            query["oldest"] = oldest
        for rows in self._pages(budget, "conversations.replies", query):
            for row in rows:
                post = _understood(partial(_post, channel=channel, channels=self._channels), row)
                if post is not None and row["ts"] != thread:
                    found.add(post)

    def _read_one(self, budget: Budget, item_id: str) -> tuple[Post, dict]:
        """The message the id names and its row. It is the one with that ts in the answer, and only when the id made
        from it is the one that was asked for: a reply is not a message of the channel, nor the other way round."""
        channel, ts, reply = ITEM_ID.fullmatch(item_id).groups()
        if reply == ts:
            raise FileNotFoundError(item_id)
        if reply is None:
            method, wanted = "conversations.history", ts
            query = {"channel": channel, "latest": ts, "oldest": ts, "inclusive": "true", "limit": "1"}
        else:
            method, wanted = "conversations.replies", reply
            query = {"channel": channel, "ts": ts, "oldest": reply, "latest": reply, "inclusive": "true"}
        try:
            for rows in self._pages(budget, method, query):
                for row in rows:
                    if row.get("ts") == wanted:
                        post = _understood(partial(_post, channel=channel, channels=self._channels), row)
                        if post is None or post.id != item_id:
                            raise FileNotFoundError(item_id)
                        return post, row
        except OutsideError as failure:
            if failure.status == 404:
                raise FileNotFoundError(item_id) from None
            raise
        raise FileNotFoundError(item_id)

    def _author_name(self, budget: Budget, post: Post) -> str | None:
        """Only for the message that is read, and without it when Slack does not say, for whatever reason."""
        if post.writer != "person" or post.author is None:
            return None
        try:
            user = self._call(budget, "users.info", {"user": post.author}).get("user")
        except (OutsideError, StoreBusy):
            return None
        return _name_of(user) if isinstance(user, dict) else None

    def _url(self, budget: Budget, channel: str, ts: str, thread: str | None) -> str | None:
        if not self._options.get("item_urls", True):
            return None
        if self._workspace is None:
            try:
                self._workspace = _workspace_of(self._call(budget, "auth.test", {}).get("url"))
            except (OutsideError, StoreBusy):
                pass
        if self._workspace is None:
            return None
        link = f"{self._workspace}archives/{channel}/p{ts.replace('.', '')}"
        return link if thread is None else f"{link}?thread_ts={thread}&cid={channel}"


# --- Slack's JSON as posts --------------------------------------------------------------------------------------------

def _failure(word: object, retry_after: str) -> Exception:
    """What an answer with `ok: false` is. The word is not repeated: it is Slack's, and the text is for the agent."""
    word = word if isinstance(word, str) else None
    if word == "ratelimited":
        after = retry_after.strip()
        return StoreBusy("Slack이 요청의 한도를 넘었다고 답했다. 잠시 뒤에 다시 부르면 된다.",
                         int(after) if re.fullmatch(r"[0-9]{1,12}", after) else None)
    if word in NOT_AUTHENTICATED:
        return OutsideError("Slack이 토큰을 받아들이지 않았다. 토큰이 틀렸거나, 취소됐거나, 만료됐거나, "
                            "앱에 이 읽기를 할 권한(scope)이 없다.", status=401)
    if word in NO_CHANNEL:
        return OutsideError("Slack 채널에 닿지 못했다. 채널의 id가 틀렸거나, 앱이 그 채널에 들어 있지 않다.")
    if word in NO_SUCH_ITEM:
        return OutsideError("Slack이 그 글이나 스레드를 찾지 못했다고 답했다.", status=404)
    return OutsideError("Slack이 오류로 답했다.")


def _understood(make: Callable[..., Made], row: object) -> Made:
    try:
        return make(row)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise OutsideError(NOT_UNDERSTOOD) from None


def _text(row: dict, key: str) -> str | None:
    value = row.get(key)
    if value is not None and not isinstance(value, str):
        raise TypeError
    return value


def _thread(row: dict) -> tuple[bool, datetime | None]:
    """Whether the message is the first of a thread that has replies, and when the last of them came, if it is said."""
    moment_of(row["ts"])
    count, thread = row.get("reply_count"), row.get("thread_ts")
    if count is not None and type(count) is not int:
        raise TypeError
    if thread not in (None, row["ts"]) or (count is None and thread is None) or (count is not None and count <= 0):
        return False, None
    latest = row.get("latest_reply")
    return True, None if latest is None else moment_of(latest)


def _post(row: dict, channel: str, channels: list[str]) -> Post | None:
    """None for a message that was deleted: it is no item, and it may still have replies."""
    ts, thread, subtype = row["ts"], row.get("thread_ts"), _text(row, "subtype")
    written_at = moment_of(ts)
    if subtype == "tombstone":
        return None
    if thread is not None:
        moment_of(thread)
    is_reply = thread not in (None, ts)
    user, bot = _text(row, "user"), _text(row, "bot_id")
    if subtype is not None and subtype.startswith(("channel_", "group_")):
        writer, author = "service", user
    elif bot is not None:
        writer, author = "bot", bot
    elif subtype is None or subtype in PERSON_SUBTYPES:
        writer, author = "person", user
    else:   # what Slack wrote itself (a pin, a reminder), whatever it adds later
        writer, author = "service", user
    edited, edited_at, edited_by = row.get("edited"), None, None
    if edited is not None:
        edited_at = moment_of(edited["ts"])
        editor = _text(edited, "user")
        edited_by = UNKNOWN_EDITOR if editor is None else editor if editor != author else None
    files = row.get("files")
    names = (each.get("name") for each in files if isinstance(each, dict)) if isinstance(files, list) else ()
    base = f"channels/{channel}/messages"
    forwarded = _forwarded(row, channels)
    own = _text(row, "text") or (_text_of_parts(row) if writer != "person" else "")
    text = "\n".join(part for part in (own, *[FORWARDED] * len(forwarded)) if part)
    return Post(id=f"{base}/{thread}/replies/{ts}" if is_reply else f"{base}/{ts}", kind="message", author=author,
                written_at=written_at, text=text, edited_at=edited_at, changed_at=edited_at, edited_by=edited_by,
                parent=f"{base}/{thread}" if is_reply else None, writer=writer,
                attachments=tuple(name for name in names if isinstance(name, str)),
                refers_to=tuple(dict.fromkeys(link for link in forwarded if link)))


def _is_forwarded(attachment: object) -> bool:
    return isinstance(attachment, dict) and (attachment.get("is_share") is True
                                             or attachment.get("is_msg_unfurl") is True)


def _forwarded(row: dict, channels: list[str]) -> list[str]:
    """One entry for each forwarded or quoted message: the id of the original when its channel is one of the policy's
    and its ts is a ts, else an empty text. The content of the original is never read."""
    attachments = row.get("attachments")
    found = []
    for each in attachments if isinstance(attachments, list) else ():
        if not _is_forwarded(each):
            continue
        channel, ts = each.get("channel_id"), each.get("ts")
        thread = each.get("thread_ts") or _thread_of_link(each.get("from_url"), channel)
        link = ""
        if channel in channels and isinstance(ts, str) and TS.fullmatch(ts):
            base = f"channels/{channel}/messages"
            link = f"{base}/{thread}/replies/{ts}" if isinstance(thread, str) and TS.fullmatch(thread) \
                and thread != ts else f"{base}/{ts}"
        found.append(link)
    return found


def _thread_of_link(address: object, channel: object) -> str | None:
    """The thread a forwarded reply belongs to, from `?thread_ts=<ts>&cid=<C>` of the link to it, when each of the two
    is there once, the ts is a ts and the channel is the one of the attachment."""
    if not isinstance(address, str):
        return None
    try:
        query = parse_qs(urlsplit(address).query)
    except ValueError:
        return None
    thread, cid = query.get("thread_ts", []), query.get("cid", [])
    return thread[0] if len(thread) == 1 and len(cid) == 1 and cid[0] == channel and TS.fullmatch(thread[0]) else None


def _text_of_parts(row: dict) -> str:
    """What a message of a bot or of Slack with no text of its own says: its attachments (each one's text, else its
    fallback), and when those say nothing the text objects of its blocks. A forwarded message is left out."""
    attachments = row.get("attachments")
    pieces = []
    for each in attachments if isinstance(attachments, list) else ():
        if _is_forwarded(each):
            continue
        for key in ("text", "fallback"):
            value = each.get(key) if isinstance(each, dict) else None
            if isinstance(value, str) and value.strip():
                pieces.append(value)
                break
    return "\n".join(pieces) if pieces else "\n".join(_block_texts(row.get("blocks"), 0))


def _block_texts(node: object, depth: int) -> Iterator[str]:
    if depth > MAX_BLOCK_DEPTH:
        return
    if isinstance(node, dict):
        if node.get("type") in TEXT_OBJECTS and isinstance(node.get("text"), str):
            if node["text"].strip():
                yield node["text"]
            return
        node = list(node.values())
    if isinstance(node, list):
        for each in node:
            yield from _block_texts(each, depth + 1)


def _name_of(user: dict) -> str | None:
    profile = user.get("profile")
    for name in (profile.get("real_name") if isinstance(profile, dict) else None, user.get("real_name"),
                 user.get("name")):
        if isinstance(name, str) and name.strip():
            return name
    return None


def _workspace_of(address: object) -> str | None:
    """`https://<host>/` for the address that auth.test gave, when it is an https address at slack.com; nothing else of
    it is used, and an address of another kind is left out."""
    if not isinstance(address, str):
        return None
    try:
        parts = urlsplit(address)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme != "https" or port is not None or "@" in parts.netloc or not WORKSPACE_HOST.fullmatch(host):
        return None
    return f"https://{host}/"
