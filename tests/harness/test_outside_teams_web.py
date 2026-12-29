"""The browser's tab that the page store of Teams reads through. The browser is faked in two ways: an object in the place
of the websocket library's connection, and, where the library itself matters, bytes that a server writes to it."""
import base64
import hashlib
import json
import struct
import time

import pytest

from harness.context_store.adapters import _browser
from harness.context_store.adapters._browser import COMMANDS, SCRIPTS, PageElsewhere, Tab, check_debug_url
from harness.context_store.adapters._http import Budget, Limits, OutsideError
from tests.harness.outside_support import Drip, FakeClock, FakeOutside

TAB_ID = "0A1B-c2"
PAGE = "https://teams.microsoft.com/l/channel/x"
SECRET = "페이지의 글 0001"
LOADED = {"method": "Page.loadEventFired", "params": {"timestamp": 1}}


class FakeSocket:
    """In the place of `connect` and of the connection it gives. A command is answered with what `answers` has for it: a
    result, or a function from the command's id to all the messages that come. A page it goes to loads at once."""

    def __init__(self) -> None:
        self.connected: list[tuple[str, dict]] = []
        self.commands: list[dict] = []
        self.answers: dict = {"Page.enable": {},
                              "Page.navigate": lambda id: [{"id": id, "result": {"loaderId": "L"}}, LOADED]}
        self.coming: list = []

    def connect(self, url: str, **options) -> "FakeSocket":
        self.connected.append((url, options))
        return self

    def send(self, text: str) -> None:
        command = json.loads(text)
        self.commands.append(command)
        answer = self.answers[command["method"]]
        self.coming += answer(command["id"]) if callable(answer) else [{"id": command["id"], "result": answer}]

    def recv(self) -> str:
        if not self.coming:
            raise TimeoutError
        message = self.coming.pop(0)
        if isinstance(message, BaseException):
            raise message
        return message if isinstance(message, str) else json.dumps(message)

    def evaluates_to(self, value) -> None:
        self.answers["Runtime.evaluate"] = {"result": {"type": "any", "value": value}}

    def connection(self):
        return self.connected[0][1]["socket"]


def serve(service: FakeOutside, **changes) -> None:
    address = f"{service.url.replace('http', 'ws', 1)}/devtools/page/{TAB_ID}"
    service.on("PUT", "/json/new", (200, {}, {"id": TAB_ID, "webSocketDebuggerUrl": address, **changes}))
    service.on("GET", f"/json/close/{TAB_ID}", (200, {}, b"Target is closing"))


@pytest.fixture
def browser(outside) -> FakeOutside:
    serve(outside)
    return outside


@pytest.fixture
def fake() -> FakeSocket:
    return FakeSocket()


def open_tab(browser: FakeOutside, fake: FakeSocket, budget: Budget | None = None, **more) -> Tab:
    return Tab(browser.url, budget or Budget(Limits()), connect=fake.connect, **more)


def asked(browser: FakeOutside) -> list[tuple[str, str]]:
    return [(seen.method, seen.path) for seen in browser.requests]


OPENED = ("PUT", "/json/new")
CLOSED = ("GET", f"/json/close/{TAB_ID}")


# --- the address of the browser ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [
    "http://localhost:9222", "http://10.0.0.5:9222", "https://127.0.0.1:9222", "http://127.0.0.1",
    "http://127.0.0.1:9222/x", "http://u@127.0.0.1:9222", "http://127.0.0.1.example.com:9222", "http://127.0.0.1:0",
    "http://127.0.0.1:65536", "http://127.0.0.1:９２２２", "http://127.0.0.1:9222//", "http://127.0.0.1:9222?x",
    "http://127.0.0.1:9222\n", "http://[::2]:9222", "http://::1:9222", ""])
def test_req170_addresses_that_are_not_this_computer(value):
    with pytest.raises(ValueError) as refused:
        check_debug_url(value)
    assert str(refused.value) == "the debug address must be http://127.0.0.1:<port> or http://[::1]:<port>"


def test_req170_addresses_of_this_computer():
    assert check_debug_url("http://127.0.0.1:9222/") == check_debug_url("http://127.0.0.1:9222")
    assert check_debug_url("http://[::1]:65535") == "http://[::1]:65535"


@pytest.mark.parametrize("given", [
    "ws://10.0.0.5:{port}/devtools/page/{id}", "ws://127.0.0.1:1/devtools/page/{id}",
    "wss://127.0.0.1:{port}/devtools/page/{id}", "ws://localhost:{port}/devtools/page/{id}",
    "ws://u@127.0.0.1:{port}/devtools/page/{id}", "ws://127.0.0.1:{port}/devtools/page/OTHER",
    "ws://127.0.0.1:{port}/devtools/browser/{id}", "ws://127.0.0.1:{port}/devtools/page/{id}?x", None])
def test_req170_a_connection_address_elsewhere_is_not_used(browser, fake, given):
    port = browser.url.rpartition(":")[2]
    serve(browser, webSocketDebuggerUrl=given and given.format(port=port, id=TAB_ID))
    with pytest.raises(OutsideError, match="연결 주소"):
        with open_tab(browser, fake):
            pass
    assert fake.connected == []
    assert asked(browser) == [OPENED, CLOSED]


@pytest.mark.parametrize("id", ["../new", "a/b", "a?b", "", "ａ", "a\n", 7, None])
def test_an_id_that_is_none_goes_into_no_address(browser, fake, id):
    serve(browser, id=id)
    with pytest.raises(OutsideError):
        with open_tab(browser, fake):
            pass
    assert fake.connected == [] and asked(browser) == [OPENED]


# --- what it can be told ----------------------------------------------------------------------------------------------

FIXED = {"returnByValue": True, "awaitPromise": False}


@pytest.mark.parametrize("method, params", [
    ("Network.getCookies", {}), ("Target.getTargets", {}), ("Input.insertText", {"text": "x"}),
    ("Page.enable", {"x": 1}),
    ("Runtime.evaluate", {"expression": "document.cookie"}),
    ("Runtime.evaluate", {"expression": "document.cookie", **FIXED}),
    ("Runtime.evaluate", {"expression": SCRIPTS["where"] + " ", **FIXED}),
    ("Runtime.evaluate", {"expression": SCRIPTS["html"], **FIXED}),   # without the look at where the page is
    ("Runtime.evaluate", {"expression": SCRIPTS["where"]}),
    ("Runtime.evaluate", {"expression": SCRIPTS["where"], **FIXED, "userGesture": True}),
    ("Runtime.evaluate", {"expression": SCRIPTS["where"], **FIXED, "awaitPromise": True}),
    ("Page.navigate", {}), ("Page.navigate", {"url": None}), ("Page.navigate", {"url": PAGE, "referrer": "x"}),
    ("Page.navigate", {"url": "http://teams.microsoft.com/"}), ("Page.navigate", {"url": "javascript:alert(1)"}),
    ("Page.navigate", {"url": "file:///etc/passwd"}), ("Page.navigate", {"url": "https://example.com/"}),
    ("Page.navigate", {"url": "https://teams.microsoft.com@example.com/"}),
    ("Page.navigate", {"url": "https://teams.microsoft.com.example.com/"}),
    ("Page.navigate", {"url": "https://teams.microsoft.com\\@example.com/"})])
def test_req170_commands_off_the_list_are_refused_before_sending(browser, fake, method, params):
    with open_tab(browser, fake) as tab:
        with pytest.raises(OutsideError, match="보내지 않았다"):
            tab.send(method, params)
        assert tab.sent == [] and fake.commands == []


def test_req170_scripts_off_the_list_are_refused_before_sending(browser, fake):
    with open_tab(browser, fake) as tab:
        with pytest.raises(OutsideError, match="보내지 않았다"):
            tab.run("cookies")
        with pytest.raises(OutsideError, match="보내지 않았다"):
            tab.go("https://example.com/")
        assert "Page.navigate" not in tab.sent


def test_req170_the_lists_are_fixed():
    assert COMMANDS == {"Page.enable", "Page.navigate", "Runtime.evaluate"}
    assert set(SCRIPTS) == {"where", "scroll_up", "expand_replies", "html"}
    with pytest.raises(TypeError):
        SCRIPTS["cookies"] = "document.cookie"


@pytest.mark.parametrize("name", SCRIPTS)
def test_req170_the_scripts_touch_nothing_but_the_page(name):
    words = ("cookie", "localStorage", "sessionStorage", "indexedDB", "caches", "fetch", "XMLHttpRequest", "sendBeacon",
             "WebSocket", ".value", "submit", "eval", "Function", "import", "innerHTML", "location =", "location=")
    assert [word for word in words if word in SCRIPTS[name]] == []


def test_a_page_of_a_test_is_reached_when_its_origin_is_given(browser, fake):
    with open_tab(browser, fake, allowed_origins=("http://127.0.0.1:8123",)) as tab:
        tab.go("http://127.0.0.1:8123/channel")
        for elsewhere in ("http://127.0.0.1:8124/channel", PAGE):
            with pytest.raises(OutsideError):
                tab.go(elsewhere)


@pytest.mark.parametrize("name", ["scroll_up", "expand_replies", "html"])
def test_req170_a_script_looks_where_it_is_before_anything_else(browser, fake, name):
    fake.evaluates_to({"value": None})
    with open_tab(browser, fake, allowed_origins=("http://127.0.0.1:8123", "https://a.example")) as tab:
        with pytest.raises(OutsideError):
            tab.run(name)
    text = fake.commands[0]["params"]["expression"]
    before, _, after = text.partition("return {elsewhere: true};")
    assert '["http://127.0.0.1:8123", "https://a.example"]' in before
    assert "=== location.origin" in before and "=== self.origin" in before   # the second is "null" when sandboxed
    assert SCRIPTS[name] not in before and SCRIPTS[name] in after


@pytest.mark.parametrize("name", ["scroll_up", "expand_replies", "html"])
def test_req170_a_page_that_is_elsewhere_gives_nothing(browser, fake, name):
    fake.evaluates_to({"elsewhere": True})
    with open_tab(browser, fake) as tab:
        with pytest.raises(PageElsewhere, match="Teams의 화면이 아니다. 로그인이 필요할 수 있다"):
            tab.run(name)


def test_req170_scripts_of_another_tab_are_refused(browser, fake):
    fake.evaluates_to({"value": "x"})
    with open_tab(browser, fake, allowed_origins=("https://a.example",)) as tab:
        tab.run("html")
    with open_tab(browser, fake) as other:
        with pytest.raises(OutsideError, match="보내지 않았다"):
            other.send("Runtime.evaluate", fake.commands[0]["params"])


@pytest.mark.parametrize("origin", [
    "null", "", "https://", "https://a.example/", "https://a.example/x", 'https://a.example"]', "https://a.example\n",
    "https://a.example\\", "https://u@a.example", "ftp://a.example", "file://", "https://ａ.example",
    "https://a.example:x", "https://a.example:99999", "https://A.example", "*"])
def test_req170_an_allowed_origin_that_is_none_is_refused(origin):
    with pytest.raises(ValueError):
        Tab("http://127.0.0.1:9222", Budget(Limits()), allowed_origins=(origin,))


# --- opening and closing ----------------------------------------------------------------------------------------------

def test_req170_no_browser_is_an_answer_not_a_crash(unused_port, fake):
    with pytest.raises(OutsideError, match="브라우저에 붙지 못했다.*디버그 포트로 띄운 브라우저가 있는지 본다"):
        with Tab(f"http://127.0.0.1:{unused_port}", Budget(Limits()), connect=fake.connect):
            pass
    assert fake.connected == []


@pytest.mark.parametrize("reply", [
    (404, {}, {"id": TAB_ID}), (200, {}, b"<html>" + SECRET.encode()), (200, {}, [1]), (200, {}, b"[" * 100_000),
    (302, {"Location": "/json/other"}, {}), (200, {}, b" " * 1_048_577), Drip(b"nonsense\r\n\r\n", b"")])
def test_an_answer_that_is_not_of_a_browser(browser, fake, reply):
    browser.on("PUT", "/json/new", reply)
    with pytest.raises(OutsideError, match="브라우저에 붙지 못했다") as failure:
        with open_tab(browser, fake):
            pass
    assert SECRET not in str(failure.value)
    assert failure.value.__context__ is None
    assert asked(browser) == [OPENED]


def test_an_answer_that_was_cut_off_by_the_time_limit_is_none(browser, fake):
    _, _, made = browser.replies[OPENED]
    whole = b"HTTP/1.1 200 OK\r\n\r\n" + json.dumps(made).encode()   # nothing says how long it is
    browser.on(*OPENED, Drip(whole, b" " * 1000))
    with pytest.raises(OutsideError, match="브라우저에 붙지 못했다"):
        with open_tab(browser, fake, Budget(Limits(request_s=0.3))):
            pass
    assert fake.connected == []


def test_a_new_tab_is_opened_and_only_it_is_closed(browser, fake):
    with open_tab(browser, fake):
        assert asked(browser) == [OPENED]
        assert fake.connection().fileno() != -1
    assert asked(browser) == [OPENED, CLOSED]
    assert fake.connection().fileno() == -1


@pytest.mark.parametrize("problem", [RuntimeError, KeyboardInterrupt])
def test_the_tab_is_closed_when_reading_fails(browser, fake, problem):
    with pytest.raises(problem):
        with open_tab(browser, fake):
            raise problem
    assert asked(browser)[-1] == CLOSED
    assert fake.connection().fileno() == -1


def test_the_tab_is_closed_when_the_deadline_has_passed(browser, fake):
    clock = FakeClock()
    with pytest.raises(OutsideError, match="150초"):
        with open_tab(browser, fake, Budget(Limits(), clock)) as tab:
            clock.now += 151
            tab.run("html")
    assert tab.sent == []
    assert asked(browser)[-1] == CLOSED


@pytest.mark.parametrize("problem", [OSError(SECRET), KeyboardInterrupt()])
def test_the_tab_is_closed_when_connecting_fails(browser, problem):
    given = []

    def connect(url, **options):
        given.append(options["socket"])
        raise problem

    with pytest.raises(OutsideError if isinstance(problem, OSError) else KeyboardInterrupt) as failure:
        with Tab(browser.url, Budget(Limits()), connect=connect):
            pass
    assert SECRET not in str(failure.value)
    assert asked(browser)[-1] == CLOSED
    assert given[0].fileno() == -1


def test_a_tab_that_cannot_be_closed_does_not_hide_the_first_error(browser, fake):
    browser.on("GET", f"/json/close/{TAB_ID}", (500, {}, {}))
    with pytest.raises(RuntimeError, match="first"):
        with open_tab(browser, fake):
            raise RuntimeError("first")


def test_a_close_that_never_finishes_ends_in_its_own_time(browser, fake, monkeypatch):
    monkeypatch.setattr(_browser, "CLOSE_S", 0.3)
    browser.on("GET", f"/json/close/{TAB_ID}",
               Drip(b"HTTP/1.1 200 OK\r\nContent-Length: 5000\r\n\r\n", b"x" * 5000, 0.02))
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="first"):
        with open_tab(browser, fake):
            raise RuntimeError("first")
    assert 0.2 < time.monotonic() - started < 2


def test_opening_and_closing_spend_none_of_the_requests(browser, fake):
    budget = Budget(Limits(requests=1, total_bytes=1))
    with open_tab(browser, fake, budget):
        pass
    budget.next_request()


# --- the connection ---------------------------------------------------------------------------------------------------

def test_no_origin_header_is_sent(browser, fake):
    with open_tab(browser, fake):
        pass
    (url, options), = fake.connected
    assert url == f"{browser.url.replace('http', 'ws')}/devtools/page/{TAB_ID}"
    assert options["suppress_origin"] is True
    assert 0 < options["timeout"] <= 20


def frame(message, *, last: bool = True, opcode: int = 1) -> bytes:
    data = message if isinstance(message, bytes) else json.dumps(message).encode()
    size = len(data)
    head = bytes([last << 7 | opcode])
    if size < 126:
        return head + bytes([size]) + data
    return head + (struct.pack("!BH", 126, size) if size < 65_536 else struct.pack("!BQ", 127, size)) + data


PING = frame(b"", opcode=9)


def speaks(browser: FakeOutside, at_once: bytes = b"", slowly: bytes = PING * 1000, every_s: float = 0.05) -> None:
    """The browser takes the websocket and writes these bytes, whatever it is told. The commands count from 1."""
    def reply(seen) -> Drip:
        key = seen.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(key.encode()).digest())
        return Drip(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n" + at_once, slowly, every_s)
    browser.on("GET", f"/devtools/page/{TAB_ID}", reply)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_the_debug_port_is_not_reached_through_a_proxy(monkeypatch, host):
    with FakeOutside(host) as browser, FakeOutside() as proxy:
        serve(browser)
        speaks(browser, frame({"id": 1, "result": {}}))
        for name in ("HTTP_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, proxy.url)
            monkeypatch.setenv(name.lower(), proxy.url)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(name, "corp.example")
        with Tab(browser.url, Budget(Limits())) as tab:   # with the real library
            tab.send("Page.enable", {})
        assert proxy.requests == []
        assert asked(browser) == [OPENED, ("GET", f"/devtools/page/{TAB_ID}"), CLOSED]
        assert "origin" not in browser.requests[1].headers


def test_a_connection_that_is_sent_elsewhere_does_not_follow(browser):
    with FakeOutside() as elsewhere:
        browser.on("GET", f"/devtools/page/{TAB_ID}", (302, {"Location": elsewhere.url.replace("http", "ws")}, {}))
        with pytest.raises(OutsideError, match="브라우저에 붙지 못했다"):
            with Tab(browser.url, Budget(Limits())):
                pass
        assert elsewhere.requests == []
    assert asked(browser)[-1] == CLOSED


@pytest.mark.parametrize("frames", [
    frame(b"x" * 3000),
    frame(b"x" * 900, last=False) + frame(b"x" * 900, last=False, opcode=0) + frame(b"x" * 900, opcode=0),
    b"\x81\x7f" + struct.pack("!Q", 2 ** 40) + b"x" * 3000])   # says it is a terabyte, and is refused on the way
def test_a_message_is_bounded_while_it_arrives(browser, frames):
    speaks(browser, frames)
    with Tab(browser.url, Budget(Limits(response_bytes=2000))) as tab:
        with pytest.raises(OutsideError, match="2000바이트"):
            tab.send("Page.enable", {})


@pytest.mark.parametrize("at_once, slowly, first", [
    (frame(b"x" * 3000), PING * 1000, "2000바이트"),
    (frame(b"\x03\xe8", opcode=8), b"", "끊겼거나"),
    (frame(b"x" * 1000)[:500], b"", "끊겼거나"),
    (frame(b"x" * 1000)[:500], b"x" * 400, "0.4초")], ids=["too large", "closed", "ends in a frame", "late in a frame"])
def test_a_broken_connection_is_not_used_again(browser, at_once, slowly, first):
    speaks(browser, at_once, slowly)
    with Tab(browser.url, Budget(Limits(response_bytes=2000, request_s=0.4))) as tab:
        with pytest.raises(OutsideError, match=first) as failure:
            tab.send("Page.enable", {})
        started = time.monotonic()
        with pytest.raises(type(failure.value), match=first):
            tab.run("where")
        assert time.monotonic() - started < 0.2
        assert tab.sent == ["Page.enable"]


def test_a_late_answer_does_not_end_the_use_of_the_tab(browser, fake):
    fake.answers["Runtime.evaluate"] = lambda id: []
    with open_tab(browser, fake) as tab:
        with pytest.raises(OutsideError, match="초 안에"):
            tab.run("where")
        fake.coming.append({"id": 1, "result": {"result": {"value": "late"}}})
        fake.evaluates_to(PAGE)
        assert tab.run("where") == PAGE


def test_the_bound_is_for_each_message(browser):
    event = frame({"method": "Page.frameNavigated", "params": {"x": "y" * 1000}})
    speaks(browser, event * 5 + frame({"id": 1, "result": {"found": "글"}}))
    with Tab(browser.url, Budget(Limits(response_bytes=2000))) as tab:
        assert tab.send("Page.enable", {}) == {"found": "글"}


@pytest.mark.parametrize("flood", [frame({"method": "Page.x"}), PING, b"\x81\x7e\xff\xff" + b"x" * 60_000],
                         ids=["events", "pings", "one slow message"])
def test_a_flood_does_not_hold_the_call(browser, flood):
    speaks(browser, slowly=flood * (60_004 // len(flood)), every_s=0.001)
    with Tab(browser.url, Budget(Limits(request_s=0.4))) as tab:
        started = time.monotonic()
        with pytest.raises(OutsideError, match="0.4초"):
            tab.send("Page.enable", {})
        assert 0.3 < time.monotonic() - started < 2


def test_a_connection_that_ends(browser):
    speaks(browser, frame(b"\x03\xe8", opcode=8), slowly=b"")
    with Tab(browser.url, Budget(Limits())) as tab:
        with pytest.raises(OutsideError, match="끊겼거나"):
            tab.send("Page.enable", {})


# --- the answers ------------------------------------------------------------------------------------------------------

def test_events_between_the_answers_are_passed_over(browser, fake):
    fake.answers["Runtime.evaluate"] = lambda id: [
        {"method": "Page.frameNavigated", "params": {}}, {"id": id + 7, "result": {"result": {"value": "wrong"}}},
        LOADED, {"id": id, "result": {"result": {"value": PAGE}}}]
    with open_tab(browser, fake) as tab:
        assert tab.run("where") == PAGE


def test_go_comes_back_after_the_page_has_loaded(browser, fake):
    fake.answers["Page.navigate"] = lambda id: [
        LOADED, {"id": id, "result": {"loaderId": "L"}}, {"method": "Page.frameNavigated"}, LOADED, {"method": "after"}]
    with open_tab(browser, fake) as tab:
        tab.go(PAGE)
        assert tab.sent == ["Page.enable", "Page.navigate"]
        assert fake.commands[-1]["params"] == {"url": PAGE}
        assert fake.coming == [{"method": "after"}]


def test_a_load_from_before_does_not_count(browser, fake):
    fake.answers["Page.navigate"] = lambda id: [LOADED, {"id": id, "result": {"loaderId": "L"}}]
    with open_tab(browser, fake) as tab:
        with pytest.raises(OutsideError, match="초 안에.*대화 상자"):
            tab.go(PAGE)


def navigated(loader) -> dict:
    return {"method": "Page.frameNavigated", "params": {"frame": {"id": "F", "loaderId": loader}}}


def test_a_page_that_loads_before_its_answer_comes_is_not_waited_for(browser, fake):
    fake.answers["Page.navigate"] = lambda id: [
        navigated("OLD"), LOADED, navigated("L"), LOADED, {"id": id, "result": {"loaderId": "L"}}, {"method": "after"}]
    with open_tab(browser, fake) as tab:
        tab.go(PAGE)
    assert fake.coming == [{"method": "after"}]


@pytest.mark.parametrize("before", [
    [navigated("OLD"), LOADED], [LOADED, navigated("L")], [navigated(None), LOADED],
    [{"method": "Page.frameNavigated", "params": [SECRET]}, {"method": "Page.frameNavigated", "params": {"frame": 1}},
     LOADED]], ids=["another page", "before it began", "no loader", "odd shapes"])
def test_a_load_that_is_not_its_own_is_not_taken_for_it(browser, fake, before):
    fake.answers["Page.navigate"] = lambda id: [*before, {"id": id, "result": {"loaderId": "L"}}]
    with open_tab(browser, fake) as tab:
        with pytest.raises(OutsideError, match="초 안에"):
            tab.go(PAGE)


def test_an_address_of_the_same_page_loads_nothing(browser, fake):
    fake.answers["Page.navigate"] = {"frameId": "F"}   # no loaderId: only the part after "#" is another
    with open_tab(browser, fake) as tab:
        tab.go(PAGE + "#x")


def test_an_address_that_does_not_open(browser, fake):
    fake.answers["Page.navigate"] = {"errorText": SECRET}
    with open_tab(browser, fake) as tab:
        with pytest.raises(OutsideError, match="열지 못했다") as failure:
            tab.go(PAGE)
    assert SECRET not in str(failure.value)


@pytest.mark.parametrize("answer", [
    lambda id: [{"id": id, "error": {"code": 1, "message": SECRET}}],
    lambda id: [{"id": id, "result": {"result": {"value": "x"}, "exceptionDetails": {"text": SECRET}}}],
    lambda id: [{"id": id, "result": [SECRET]}], lambda id: [{"id": id}],
    lambda id: [SECRET], lambda id: [[SECRET]], lambda id: ["[" * 100_000], lambda id: [""],
    lambda id: [ConnectionResetError(SECRET)]])
def test_a_failed_answer_is_told_without_its_words(browser, fake, answer):
    fake.answers["Runtime.evaluate"] = answer
    with open_tab(browser, fake) as tab:
        with pytest.raises(OutsideError) as failure:
            tab.run("html")
    assert SECRET not in str(failure.value)
    assert failure.value.__context__ is None


@pytest.mark.parametrize("name, value", [("where", PAGE), ("html", f"<html>{SECRET}</html>"),
                                         ("scroll_up", {"at_top": False}), ("expand_replies", 3)])
def test_what_the_scripts_give(browser, fake, name, value):
    fake.evaluates_to(value if name == "where" else {"value": value})
    with open_tab(browser, fake) as tab:
        assert tab.run(name) == value
        assert tab.sent == ["Runtime.evaluate"]   # the name, not what was read
    params = fake.commands[0]["params"]
    assert SCRIPTS[name] in params.pop("expression") and params == FIXED


@pytest.mark.parametrize("name, value", [("where", None), ("html", {"x": SECRET}), ("scroll_up", {}), ("scroll_up", True),
                                         ("scroll_up", {"at_top": 1}), ("expand_replies", "3"),
                                         ("expand_replies", True)])
def test_a_value_of_another_shape_is_refused(browser, fake, name, value):
    fake.evaluates_to(value if name == "where" else {"value": value})
    with open_tab(browser, fake) as tab:
        with pytest.raises(OutsideError) as failure:
            tab.run(name)
    assert SECRET not in str(failure.value)


@pytest.mark.parametrize("value", [None, SECRET, [], {}, {"value": SECRET, "elsewhere": True}, {"elsewhere": 0}])
def test_a_script_that_does_not_say_where_it_was_is_refused(browser, fake, value):
    fake.evaluates_to(value)
    with open_tab(browser, fake) as tab:
        with pytest.raises(OutsideError) as failure:
            tab.run("html")
    assert SECRET not in str(failure.value)
