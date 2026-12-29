"""A tab in the browser that the user started with a debug port and signed in with. Whoever holds such a port can do all
that the user can there, so what a tab can be told is fixed here: the commands of COMMANDS, the scripts of SCRIPTS and
the addresses of Teams. Anything else is refused before it is sent. No error quotes the page or the browser."""
from __future__ import annotations

import json
import re
import socket
import time
from collections.abc import Callable, Mapping
from itertools import count
from types import MappingProxyType
from urllib.request import ProxyHandler, Request

import websocket

from harness.context_store.adapters._http import (Budget, Limits, OutsideError, ResponseTooLarge, _Cutoff, _HttpHandler,
                                                  _opener, _origin, _read)

NAVIGATED, LOADED = "Page.frameNavigated", "Page.loadEventFired"
COMMANDS = frozenset({"Page.enable", "Page.navigate", "Runtime.evaluate"})
SCRIPTS: Mapping[str, str] = MappingProxyType({
    "where": "location.href",
    "scroll_up": """(() => {
  const page = document.scrollingElement;
  page.scrollTop -= page.clientHeight;
  return {at_top: page.scrollTop <= 0};
})()""",
    # For now what any page has: the head of a closed <details>, which the browser unfolds. click() also runs whatever
    # the page itself has attached to it, so what is pressed here must be known to be a button that unfolds replies.
    "expand_replies": """(() => {
  const folded = document.querySelectorAll("details:not([open]) > summary");
  folded.forEach(each => each.click());
  return folded.length;
})()""",
    "html": "document.documentElement.outerHTML",
})
# Around every script but "where". A page can move elsewhere at any time (a login, a redirect, a script of its own), so
# the script itself looks where it is, in the same evaluation. It uses nothing that the page can replace to let itself
# in: no method of an array. self.origin is "null" in a sandboxed page, whose location.origin still looks right.
_AT_HOME = """(() => {
  const homes = %s;
  let home = false;
  for (let i = 0; i < homes.length; i++) if (homes[i] === location.origin && homes[i] === self.origin) home = true;
  if (!home) return {elsewhere: true};
  return {value: %s};
})()"""
_SHAPES: Mapping[str, Callable[[object], bool]] = {
    "where": lambda value: isinstance(value, str),
    "scroll_up": lambda value: isinstance(value, dict) and isinstance(value.get("at_top"), bool),
    "expand_replies": lambda value: type(value) is int,
    "html": lambda value: isinstance(value, str),
}
_EVALUATE = {"returnByValue": True, "awaitPromise": False}
TEAMS = ("https://teams.microsoft.com", "https://teams.cloud.microsoft")
ORIGIN = re.compile(r"https?://(?:[a-z0-9.-]+|\[[0-9a-f:]+\])(?::[0-9]+)?")
DEBUG_URL = re.compile(r"(http://(?:127\.0\.0\.1|\[::1\]):([1-9][0-9]{0,4}))/?")
TAB_ID = re.compile(r"[A-Za-z0-9-]+")
HTTP_BYTES = 1_048_576
CLOSE_S = 5.0
NO_BROWSER = ("브라우저에 붙지 못했다. 디버그 포트로 띄운 브라우저가 있는지 본다. "
              "있으면 그 포트가 정책의 debug_url과 같은지 본다.")
_OPENER = _opener(ProxyHandler({}), _HttpHandler())


class PageElsewhere(OutsideError):
    """The page is not at one of the allowed origins, so nothing was read or pressed."""


def check_debug_url(value: str) -> str:
    match = DEBUG_URL.fullmatch(value)
    if match is None or int(match[2]) > 65_535:
        raise ValueError("the debug address must be http://127.0.0.1:<port> or http://[::1]:<port>")
    return match[1]


def _ask(method: str, url: str, seconds: float) -> bytes:
    """One request to the debug port. It has limits of its own, so that a tab can be closed when the call has none left."""
    budget = Budget(Limits(call_s=seconds, request_s=seconds, response_bytes=HTTP_BYTES))
    with _Cutoff(seconds) as cutoff:
        request = Request(url, method=method)
        request.cutoff, request.budget = cutoff, budget
        with _OPENER.open(request, timeout=seconds) as response:
            if response.status != 200:
                raise ValueError("not the answer of a browser")
            answer = _read(response, budget)
    if cutoff.passed:   # an answer that does not say its length looks whole when it is cut off
        raise TimeoutError
    return answer


def _scripts_for(origins: tuple[str, ...]) -> dict[str, str]:
    for origin in origins:
        if not ORIGIN.fullmatch(origin) or _origin(origin) is None:
            raise ValueError("an allowed origin must be <scheme>://<host>[:<port>] in lower case, and nothing else")
    homes = json.dumps(origins)
    return {name: text if name == "where" else _AT_HOME % (homes, text) for name, text in SCRIPTS.items()}


def _has_loaded(events: list[dict], loader: object) -> bool:
    """Whether the page of that loader is loaded already. The event of a load does not name its page: it is the one
    the tab last went to."""
    current = None
    for event in events:
        if event["method"] == LOADED:
            if current is not None and current == loader:
                return True
            continue
        params = event.get("params")
        frame = params.get("frame") if isinstance(params, dict) else None
        if isinstance(frame, dict) and "parentId" not in frame:   # not a frame inside the page
            current = frame.get("loaderId")
    return False


class _Line(socket.socket):
    """The connection under the websocket. The library has a time limit for each read only and none for sizes, so both
    are kept here, where the bytes arrive."""

    def allow(self, seconds: float, size: int) -> None:
        """From now on. `size` is for what arrives, the heads of the frames included."""
        self._ends = time.monotonic() + seconds
        self.next_message(size)

    def next_message(self, size: int) -> None:
        self._size = self._room = size

    def within_a_message(self) -> bool:
        return self._room < self._size

    def recv(self, size: int, flags: int = 0) -> bytes:
        self._hurry()
        data = super().recv(size, flags)
        self._room -= len(data)
        if self._room < 0:
            raise ResponseTooLarge(f"브라우저의 답 하나가 {self._size}바이트를 넘었다. 범위를 좁혀야 한다.")
        return data

    def send(self, data: bytes, flags: int = 0) -> int:
        self._hurry()
        return super().send(data, flags)

    def _hurry(self) -> None:
        left = self._ends - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self.settimeout(left)


class Tab:
    """`with Tab(debug_url, budget) as tab:` opens a new tab and closes it again, whatever happens in between. The tabs
    the user has open are not touched. `allowed_origins` is for tests: neither policy nor environment sets it."""

    def __init__(self, debug_url: str, budget: Budget, *, connect=websocket.create_connection,
                 allowed_origins: tuple[str, ...] = TEAMS) -> None:
        self.sent: list[str] = []   # the names of the commands, for tests
        self._debug_url = check_debug_url(debug_url)
        self._budget = budget
        self._connect = connect
        self._scripts = _scripts_for(allowed_origins)
        self._origins = {_origin(each) for each in allowed_origins}
        self._numbers = count(1)
        self._id: str | None = None
        self._line: _Line | None = None
        self._socket = None
        self._broken: OutsideError | None = None   # why the connection can not be used any more

    def __enter__(self) -> "Tab":
        try:
            self._open()
        except BaseException:   # Ctrl-C as well: __exit__ is not called when this fails
            self._close()
            raise
        return self

    def __exit__(self, *_) -> None:
        self._close()

    def go(self, url: str) -> None:
        """Opens the address and comes back when the page has loaded."""
        self.send("Page.enable", {})   # without it the browser does not tell that a page has loaded
        before: list[dict] = []
        answer = self.send("Page.navigate", {"url": url}, before)
        if "errorText" in answer:
            raise OutsideError("브라우저가 그 주소를 열지 못했다. 네트워크와, 브라우저에서 Teams가 열리는지를 본다.")
        # Without a loaderId only the part after "#" was another, and nothing loads.
        if "loaderId" in answer and not _has_loaded(before, answer["loaderId"]):
            self._wait(lambda message: message.get("method") == LOADED)

    def run(self, script: str) -> object:
        """The value of the script of that name:

        - "where": str, the address the tab is at now
        - "scroll_up": {"at_top": bool}, whether the top is reached after scrolling up by one screen
        - "expand_replies": int, how many buttons it pressed
        - "html": str

        All but "where" do nothing on a page that is not at an allowed origin: PageElsewhere."""
        if script not in self._scripts:
            raise OutsideError("정해 둔 스크립트가 아니다. 보내지 않았다.")
        answer = self.send("Runtime.evaluate", {"expression": self._scripts[script], **_EVALUATE})
        found = answer.get("result")
        value = found.get("value") if isinstance(found, dict) else None
        if script != "where":
            if value == {"elsewhere": True}:
                raise PageElsewhere("Teams의 화면이 아니다. 로그인이 필요할 수 있다. 브라우저에서 Teams에 로그인돼 있는지 본다.")
            value = value["value"] if isinstance(value, dict) and value.keys() == {"value"} else None
        if not _SHAPES[script](value):
            raise OutsideError(f"브라우저가 {script}의 값을 알아볼 수 없는 모양으로 답했다. "
                               "디버그 포트의 상대가 Chrome이나 Edge인지 본다.")
        return value

    def send(self, method: str, params: dict, before: list[dict] | None = None) -> dict:
        """`before` gets what the browser told of pages before it answered."""
        self._check(method, params)
        number = next(self._numbers)

        def is_answer(message: dict) -> bool:
            if before is not None and message.get("method") in (NAVIGATED, LOADED):
                before.append(message)
            return message.get("id") == number

        answer = self._wait(is_answer, {"id": number, "method": method, "params": params})
        result = answer.get("result")
        if "error" in answer or not isinstance(result, dict) or "exceptionDetails" in result:
            raise OutsideError(f"브라우저가 시킨 일({method})을 하지 못했다고 답했다. "
                               "브라우저에서 Teams 화면이 제대로 열리는지 본다.")
        return result

    def _check(self, method: str, params: dict) -> None:
        if method == "Page.enable":
            known = params == {}
        elif method == "Page.navigate":
            url = params.get("url")
            known = params.keys() == {"url"} and isinstance(url, str) and _origin(url) in self._origins
        elif method == "Runtime.evaluate":
            known = any(params == {"expression": script, **_EVALUATE} for script in self._scripts.values())
        else:
            known = False
        if method not in COMMANDS or not known:
            raise OutsideError("브라우저에 시킬 수 있는 일로 정해 둔 것이 아니다. 보내지 않았다.")

    def _wait(self, wanted: Callable[[dict], bool], command: dict | None = None) -> dict:
        """Sends the command, if there is one, and gives the first message that is wanted. The others are passed over:
        the browser also tells what nobody asked. The time limit is for all of it together."""
        if self._broken is not None:
            raise type(self._broken)(str(self._broken))
        seconds = self._budget.time_left()
        size = self._budget.limits.response_bytes
        self._line.allow(seconds, size)
        sending = command is not None
        try:
            if command is not None:
                self.sent.append(command["method"])
                self._socket.send(json.dumps(command))
                sending = False
            while True:
                self._line.next_message(size)
                message = json.loads(self._socket.recv())
                if not isinstance(message, dict):
                    raise ValueError("not a message of the protocol")
                if wanted(message):
                    return message
        except (TimeoutError, websocket.WebSocketTimeoutException):
            problem = OutsideError(f"브라우저가 제한 시간 {seconds:g}초 안에 답을 다 하지 않았다. 브라우저가 멈추지 않았는지, "
                                   "그 화면에 열린 대화 상자가 없는지 본다.")
            broken = sending or self._line.within_a_message()   # else the late answer is passed over
        except ResponseTooLarge as failure:
            problem, broken = ResponseTooLarge(str(failure)), True
        except (OSError, websocket.WebSocketException, ValueError, RecursionError):
            problem = OutsideError("브라우저와의 연결이 끊겼거나 답을 알아볼 수 없다. 브라우저나 그 탭이 닫히지 않았는지 본다.")
            broken = True
        if broken:
            self._broken = problem
        # Raised out here so that the library's own error, which may quote what was read, is not its context.
        raise problem

    def _open(self) -> None:
        seconds = self._budget.time_left()
        try:
            made = json.loads(_ask("PUT", f"{self._debug_url}/json/new?about:blank", seconds))   # Chrome refuses a GET
        except Exception:   # whatever has the port may answer anything
            made = None
        if not isinstance(made, dict) or not isinstance(made.get("id"), str) or not TAB_ID.fullmatch(made["id"]):
            raise OutsideError(NO_BROWSER)
        self._id = made["id"]
        address = f"{self._debug_url.replace('http', 'ws', 1)}/devtools/page/{self._id}"
        if made.get("webSocketDebuggerUrl") != address:
            raise OutsideError("브라우저가 알려 준 연결 주소가 정책의 debug_url과 맞지 않는다. 붙지 않았다. "
                               "그 포트를 다른 프로그램이 쓰고 있지 않은지 본다.")
        seconds = self._budget.time_left()
        host, _, port = self._debug_url.removeprefix("http://").rpartition(":")
        try:
            plain = socket.create_connection((host.strip("[]"), int(port)), seconds)
            self._line = _Line(fileno=plain.detach())
            self._line.allow(seconds, HTTP_BYTES)
            # - socket: the library would go through the proxy of the environment.
            # - suppress_origin: Chrome refuses a connection with an Origin it was not started to allow.
            # - redirect_limit: the library would follow to any host.
            # - skip_utf8_validation: its check takes over half a second for 5 MB, and recv decodes strictly anyway.
            self._socket = self._connect(address, timeout=seconds, socket=self._line, suppress_origin=True,
                                         redirect_limit=0, skip_utf8_validation=True)
        except Exception:
            pass
        if self._socket is None:
            raise OutsideError(NO_BROWSER)

    def _close(self) -> None:
        try:
            if self._line is not None:
                self._line.close()
        finally:
            if self._id is not None:
                try:
                    _ask("GET", f"{self._debug_url}/json/close/{self._id}", CLOSE_S)
                except Exception:   # the user may have closed it; what was read, or the first error, matters more
                    pass
