"""The one way the store adapters talk to an outside service over HTTP. It carries the user's tokens, so its rules are
kept here for all of them: only GET (and one POST, to the token address), nothing followed, next pages only at the
same service, limits, and no address, header or response body in an error."""
from __future__ import annotations

import json
import math
import re
import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection, IncompleteRead
from urllib.error import URLError
from urllib.parse import SplitResult, quote, unquote, urlencode, urlsplit
from urllib.request import HTTPHandler, HTTPSHandler, OpenerDirector, ProxyHandler, Request

from harness.context_store.adapter import StoreBusy

class Secret(str):
    """A value that must not be printed: a token, an account, a derived header. A failing test shows the arguments and
    locals of the frames, and with this class they show "<secret>". str(), format and concatenation give a plain str,
    so a derived value is made as `Secret(f"Bearer {token}")`, with no plain value in a named local."""
    __slots__ = ()

    def __repr__(self) -> str:
        return "<secret>"


class SecretBytes(bytes):
    """The same for a body that carries a secret (the request for a token, its answer)."""
    __slots__ = ()

    def __repr__(self) -> str:
        return "<secret>"


THIS_COMPUTER = ("127.0.0.1", "localhost", "::1")
DEFAULT_PORTS = {"http": 80, "https": 443}
CHUNK = 65_536
HEAD_BYTES = 1_048_576       # the most that may come before a body, interim answers included
HEAD_LINES = 100             # of each interim answer; http.client has the same limit for the final one
HEADER_ROOM = 16_384         # a head up to this size is not charged to the budget
LINK_LENGTH = 8192
HEADER_LINE = re.compile(rb"(?:(?:[!-9;-~]+:|[ \t])[^\r\n]*)?\r?\n?")   # also a folded line, and the empty one
INTERIM_STATUS = re.compile(rb"HTTP/[0-9.]+ +1(?!01)[0-9][0-9]\b")   # 100, 103: the real answer comes after it
MAX_INTERIM = 5


@dataclass(frozen=True)
class Limits:
    call_s: float = 150.0
    request_s: float = 20.0
    response_bytes: int = 5_242_880
    total_bytes: int = 20_971_520
    requests: int = 200
    items: int = 1000
    cache_s: float = 120.0


class OutsideError(Exception):
    """Its text is for the agent: no token, no response body, no address, no name of an environment variable.
    `status` is the HTTP status when the service answered with an error."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ResponseTooLarge(OutsideError):
    """One response over its limit. A smaller page may still fit."""


class Budget:
    """What one tool call may still spend."""

    def __init__(self, limits: Limits, clock: Callable[[], float] = time.monotonic) -> None:
        self.limits = limits
        self._clock = clock
        self._deadline = clock() + limits.call_s
        self._requests = 0
        self._bytes = 0

    def next_request(self) -> float:
        """Counts a request and gives its time limit in seconds."""
        seconds = self.time_left()
        if self._requests >= self.limits.requests:
            raise OutsideError(f"호출 하나가 보낼 수 있는 요청 {self.limits.requests}번을 다 썼다. 범위를 좁혀야 한다.")
        self._requests += 1
        return seconds

    def time_left(self) -> float:
        """The time limit of the next piece of work, without counting a request."""
        left = self._deadline - self._clock()
        if left <= 0:
            raise OutsideError(f"호출 하나의 제한 시간 {self.limits.call_s:g}초가 지났다.")
        return min(self.limits.request_s, left)

    def received(self, size: int) -> None:
        self._bytes += size
        if self._bytes > self.limits.total_bytes:
            raise OutsideError(f"호출 하나가 받은 응답이 합쳐서 {self.limits.total_bytes}바이트를 넘었다. "
                               "범위를 좁혀야 한다.")


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Mapping[str, str]                  # names in lower case
    data: object = field(repr=False)            # the JSON that was read; of a token request it is the token


class _Cutoff:
    """Shuts a request's connection down at its time limit, in real time, whatever the request is waiting for. (The
    timeout of a socket is for each read, so a server that drips would never meet it.)

    It cannot cut off the resolution of the host's name: there is no connection yet, and the system's resolver ends
    that by its own limit."""

    def __init__(self, seconds: float) -> None:
        self.passed = False
        self._ends = time.monotonic() + seconds
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._timer = threading.Timer(seconds, self._cut)
        self._timer.daemon = True

    def __enter__(self) -> "_Cutoff":
        self._timer.start()
        return self

    def __exit__(self, *_) -> None:
        self._timer.cancel()
        with self._lock:
            if self._sock is not None:
                self._sock.close()
                self._sock = None

    def over(self) -> bool:
        """Whether the time limit has come (a timeout of a socket a hair early included)."""
        return self.passed or time.monotonic() >= self._ends - 0.05

    def _cut(self) -> None:
        with self._lock:
            self.passed = True
            if self._sock is not None:
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)
                except OSError:   # the other side has closed it already
                    pass

    def dial(self, address, timeout, source_address=None) -> socket.socket:
        """As socket.create_connection, with one limit for all the addresses of the host together."""
        problem = OSError("the host has no address")
        for *_, place in socket.getaddrinfo(*address, type=socket.SOCK_STREAM):
            left = self._ends - time.monotonic()
            if left <= 0:
                raise TimeoutError
            try:
                sock = socket.create_connection(place[:2], left, source_address)
            except OSError as failure:
                problem = failure
                continue
            with self._lock:
                if self.passed:
                    sock.close()
                    raise TimeoutError
                # A second handle on the same connection: it stays good when TLS takes the first one over.
                self._sock = sock.dup()
            return sock
        raise problem


class MalformedHeader(HTTPException):
    pass


class TooManyInterimAnswers(HTTPException):
    pass


class HeadTooLong(HTTPException):
    pass


class _Head:
    """The lines before the body, charged to the budget as they come, and refused at the first that is no header:
    http.client would hand the rest to the parser for mail, whose parts within parts take it minutes. Interim answers
    (1xx) are passed over. Has what HTTPResponse.begin uses of a file: readline and close."""

    def __init__(self, lines, budget: Budget) -> None:
        self._lines = lines
        self._budget = budget
        self._begun = False
        self._size = 0

    def readline(self, limit: int) -> bytes:
        if self._begun:
            return self._header(limit)
        self._begun = True
        for _ in range(MAX_INTERIM + 1):
            status = self._line(limit)
            if not INTERIM_STATUS.match(status):
                return status
            for _ in range(HEAD_LINES):
                if self._header(limit) in (b"\r\n", b"\n", b""):
                    break
            else:
                raise HeadTooLong
        raise TooManyInterimAnswers

    def close(self) -> None:
        self._lines.close()

    def _header(self, limit: int) -> bytes:
        line = self._line(limit)
        if not HEADER_LINE.fullmatch(line):
            raise MalformedHeader
        return line

    def _line(self, limit: int) -> bytes:
        line = self._lines.readline(limit)
        charged = max(self._size, HEADER_ROOM)
        self._size += len(line)
        self._budget.received(max(0, self._size - charged))
        if self._size > HEAD_BYTES:
            raise HeadTooLong
        return line


class _Response(HTTPResponse):
    def __init__(self, *args, budget: Budget, **more) -> None:
        super().__init__(*args, **more)
        self._budget = budget

    def begin(self) -> None:
        lines = self.fp
        self.fp = head = _Head(lines, self._budget)
        try:
            super().begin()
        finally:
            if self.fp is head:   # None when the status line was none: http.client has closed it
                self.fp = lines


class _Connection(HTTPConnection):
    def __init__(self, *args, cutoff: _Cutoff, budget: Budget, **more) -> None:
        super().__init__(*args, **more)
        self._create_connection = cutoff.dial
        self.response_class = partial(_Response, budget=budget)


class _TlsConnection(HTTPSConnection):
    def __init__(self, *args, cutoff: _Cutoff, budget: Budget, **more) -> None:
        super().__init__(*args, **more)
        self._create_connection = cutoff.dial
        self.response_class = partial(_Response, budget=budget)


class _HttpHandler(HTTPHandler):
    def http_open(self, request):
        return self.do_open(partial(_Connection, cutoff=request.cutoff, budget=request.budget), request)


class _HttpsHandler(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(partial(_TlsConnection, cutoff=request.cutoff, budget=request.budget), request,
                            context=self._context)


def _opener(*handlers) -> OpenerDirector:
    """Knows nothing but these handlers. build_opener would add the ones that follow redirects and open files."""
    opener = OpenerDirector()
    for handler in handlers:
        opener.add_handler(handler)
    return opener


def _parts(url: str) -> SplitResult | None:
    """None for an address that is not plain, which two readers of it could take for different hosts."""
    if not re.fullmatch(r"[!-~]+", url) or "\\" in url:
        return None
    try:
        parts = urlsplit(url)
        parts.port   # raises when it is not a number
    except ValueError:
        return None
    if parts.scheme not in DEFAULT_PORTS or not parts.hostname or "@" in parts.netloc or "%" in parts.netloc:
        return None
    return parts


def _origin(url: str) -> tuple[str, str, int] | None:
    parts = _parts(url)
    return parts and (parts.scheme, parts.hostname, parts.port or DEFAULT_PORTS[parts.scheme])


def check_base_url(value: str) -> str:
    parts = _parts(value)
    if parts is None or "?" in value or "#" in value:
        raise ValueError("the address must have the scheme https and a host, and no user, query, fragment or odd character")
    if parts.scheme == "http" and parts.hostname not in THIS_COMPUTER:
        raise ValueError(f"the scheme of the address must be https (http is for this computer only: {THIS_COMPUTER})")
    return value.rstrip("/")


def segment(text: str) -> str:
    """`text` as one segment of a path."""
    if text in ("", ".", ".."):
        raise ValueError(f"{text!r} is not the name of anything")
    return quote(text, safe="")


def _climbs(url: str) -> bool:
    """Whether a server that decodes the path could take a part of it for "here" or "one up"."""
    return any(node in (".", "..") for node in re.split(r"[/\\]", unquote(urlsplit(url).path)))


def link_next(reply: Reply) -> str | None:
    """The address of the next page in the Link header; None at the end of a listing. A header too long to be true is
    an error: taken for none, it would end the listing short."""
    header = reply.headers.get("link", "")
    if len(header) > LINK_LENGTH:
        raise OutsideError("서비스의 답을 알아볼 수 없다. 다음 쪽을 알려 주는 Link 헤더가 너무 길다.")
    for url, parameters in re.findall(r'<([^<>]*)>((?:"[^"]*"|[^",])*)', header):
        relation = re.search(r';\s*rel\s*=\s*"?([^";]*)', parameters, re.IGNORECASE)
        if relation and "next" in relation[1].lower().split():
            return url
    return None


def _retry_after_s(headers: Mapping[str, str]) -> float | None:
    after = headers.get("retry-after", "").strip()
    if re.fullmatch(r"[0-9]{1,12}", after):
        return int(after)
    try:
        until = parsedate_to_datetime(after).timestamp()
    except (ValueError, OverflowError):
        reset = headers.get("x-ratelimit-reset", "").strip()
        if not re.fullmatch(r"[0-9]{1,12}", reset):
            return None
        until = int(reset)
    return max(0, math.ceil(until - time.time()))


def _refusal(status: int, headers: Mapping[str, str]) -> Exception:
    if status == 429 or status == 403 and ("retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"):
        return StoreBusy(f"서비스가 요청의 한도를 넘었다고 답했다(HTTP {status}). 잠시 뒤에 다시 부르면 된다.",
                         _retry_after_s(headers))
    if status == 401:
        return OutsideError("서비스가 인증을 받아들이지 않았다(HTTP 401). 토큰이 틀렸거나 만료됐다.", status=status)
    if status == 403:
        return OutsideError("이 토큰으로는 볼 권한이 없다(HTTP 403).", status=status)
    if status == 404:
        return OutsideError("찾을 수 없다(HTTP 404). 없는 것이거나 이 토큰에게 보이지 않는 것이다.", status=status)
    if status in (301, 302, 303, 307, 308):
        return OutsideError(f"서비스가 다른 주소로 가라고 답했다(HTTP {status}). 따라가지 않는다. "
                            "이름이나 주소가 바뀌었으면 정책을 고쳐야 한다.", status=status)
    return OutsideError(f"서비스가 오류로 답했다(HTTP {status}).", status=status)


class Http:
    """The requests of one store. `headers` is called for every GET, with the budget of the call."""

    def __init__(self, base_url: str, headers: Callable[[Budget], Mapping[str, str]], *,
                 token_url: str | None = None) -> None:
        self._base_url = check_base_url(base_url)
        self._token_url = None if token_url is None else check_base_url(token_url)
        self._headers = headers
        self._openers = {"http": _opener(_HttpHandler()), "https": _opener(ProxyHandler(), _HttpsHandler())}

    def get(self, budget: Budget, path: str, query: Mapping[str, str] | None = None) -> Reply:
        """`path` comes after the base address and begins with "/"; its variable parts go through `segment`."""
        return self.request(budget, "GET", self._base_url + path + (f"?{urlencode(query)}" if query else ""))

    def get_next(self, budget: Budget, url: str) -> Reply:
        """The next page at the address the service gave."""
        return self.request(budget, "GET", url)

    def post_token(self, budget: Budget, fields: Mapping[str, str]) -> Reply:
        return self.request(budget, "POST", self._token_url or "", SecretBytes(urlencode(fields).encode()))

    def request(self, budget: Budget, method: str, url: str, body: bytes | None = None) -> Reply:
        for_token = method == "POST" and self._token_url is not None and url == self._token_url
        if not for_token:
            if method != "GET" or body is not None:
                raise OutsideError("바깥 서비스에는 본문이 없는 GET만 보낸다. 보내지 않았다.")
            if _origin(url) != _origin(self._base_url):
                raise OutsideError("요청할 주소가 정책에 적은 서비스의 주소가 아니다. 부르지 않았다.")
        if _climbs(url):
            raise OutsideError("요청할 주소의 경로에 . 또는 ..이 있다. 부르지 않았다.")
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if for_token else self._headers(budget)
        return self._send(budget, method, url, body, {"User-Agent": "bbtg", **headers}, for_token)

    def _send(self, budget: Budget, method: str, url: str, body: bytes | None, headers: Mapping[str, str],
              for_token: bool = False) -> Reply:
        seconds = budget.next_request()
        refused = None
        with _Cutoff(seconds) as cutoff:
            try:
                request = Request(url, data=body, headers=headers, method=method)
                request.cutoff, request.budget = cutoff, budget
                with self._openers[request.type].open(request, timeout=seconds) as response:
                    status = response.status
                    received = _headers_of(response)
                    data = _read(response, budget) if 200 <= status < 300 else None
                    if for_token and data is not None:   # holds the access token
                        data = SecretBytes(data)
                problem = None
            except OutsideError as failure:   # a limit; its frames hold what was read so far, perhaps a token
                refused = failure.with_traceback(None)
            except IncompleteRead:
                problem = "서비스의 답이 중간에 끊겼다."
            except (OSError, HTTPException) as failure:
                failure = failure.reason if isinstance(failure, URLError) else failure
                problem = f"서비스에 닿지 못했다({type(failure).__name__})."
                if isinstance(failure, TimeoutError) and cutoff.over():   # else the system gave up before our limit
                    cutoff.passed = True
            except ValueError:   # of http.client, and it quotes the header
                problem = "요청을 만들지 못했다. 토큰이나 주소에 줄바꿈처럼 쓸 수 없는 글자가 있는지 보아야 한다."
        # Raised out here so that the library's own error, which may quote an address or a header, is not its context.
        if refused is not None:
            raise refused
        if cutoff.passed:
            raise OutsideError(f"요청 하나의 제한 시간 {seconds:g}초 안에 답을 다 받지 못했다.")
        if problem is not None:
            raise OutsideError(problem)
        if data is None:
            raise _refusal(status, received)
        try:
            found = json.loads(data, object_pairs_hook=_hide_tokens if for_token else None)
        except (ValueError, RecursionError):
            problem = f"서비스의 답이 JSON이 아니다(HTTP {status})."
        if problem is not None:
            raise OutsideError(problem)
        return Reply(status, received, found)


def _hide_tokens(pairs: list[tuple[str, object]]) -> dict:
    """The answer of a token request: its strings `access_token` and `refresh_token` are made Secret, so that they
    stay out of any frame that shows them."""
    return {key: Secret(value) if isinstance(value, str) and key in ("access_token", "refresh_token") else value
            for key, value in pairs}


def _headers_of(response) -> dict[str, str]:
    values: dict[str, list[str]] = {}
    for name, value in response.headers.items():
        values.setdefault(name.lower(), []).append(value)
    return {name: ", ".join(found) for name, found in values.items()}


def _read(response, budget: Budget) -> bytes:
    limit = budget.limits.response_bytes
    data = bytearray()
    while piece := response.read1(min(CHUNK, limit + 1 - len(data))):
        data += piece
        if len(data) > limit:
            raise ResponseTooLarge(f"응답 하나가 {limit}바이트를 넘었다. 범위를 좁혀야 한다.")
        budget.received(len(piece))
    if response.length:   # the bytes of Content-Length that did not come; read1 does not say so
        raise IncompleteRead(b"")
    return bytes(data)
