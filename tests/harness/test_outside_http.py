"""What the store adapters may send to an outside service, and what they say when it goes wrong."""
from __future__ import annotations

import socket
import threading
import time
from email.utils import formatdate
from urllib.parse import parse_qsl

import pytest

from harness.context_store.adapter import StoreBusy
from harness.context_store.adapters._http import (Budget, Http, Limits, OutsideError, Reply, check_base_url, link_next,
                                                  segment)
from tests.harness.outside_support import SINCE, STORE, THREAD_PREFIX, Drip, FakeOutside, each_case, each_http_case

TOKEN = "fake-token-value-0001"


def client(service: FakeOutside, **more) -> Http:
    return Http(service.url, lambda budget: {"Authorization": f"Bearer {TOKEN}"}, **more)


@pytest.fixture
def budget() -> Budget:
    return Budget(Limits())


@pytest.fixture
def other():
    with FakeOutside() as service:
        yield service


@pytest.fixture
def login():
    with FakeOutside() as service:
        service.on("POST", "/token", (200, {}, {"access_token": "fake-access-token"}))
        yield service


def test_a_get_carries_the_query_and_the_headers_and_gives_the_json(outside, budget):
    outside.on("GET", "/projects/a%2Fb", (200, {"X-Total": "1"}, [{"id": 1}]))
    reply = client(outside).get(budget, "/projects/" + segment("a/b"), {"state": "열림 & 닫힘"})
    assert (reply.status, reply.headers["x-total"], reply.data) == (200, "1", [{"id": 1}])
    [seen] = outside.requests
    assert (seen.path, seen.query) == ("/projects/a%2Fb", {"state": "열림 & 닫힘"})
    assert seen.headers["authorization"] == f"Bearer {TOKEN}" and seen.headers["user-agent"] == "bbtg"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_req162_anything_but_get_is_refused_before_it_is_sent(outside, budget, method):
    outside.on(method, "/x", (200, {}, {}))
    with pytest.raises(OutsideError, match="GET"):
        client(outside).request(budget, method, outside.url + "/x", b"a=1")
    assert outside.requests == []


def test_req162_a_post_goes_to_the_token_address_only(outside, login, budget):
    with_token = client(outside, token_url=login.url + "/token")
    for url in (outside.url + "/x", login.url + "/token/more", login.url + "/token?x=1"):
        with pytest.raises(OutsideError, match="GET"):
            with_token.request(budget, "POST", url, b"a=1")
    with pytest.raises(OutsideError):
        client(outside).post_token(budget, {"a": "1"})
    assert outside.requests == login.requests == []


def test_req176_the_token_request_carries_no_other_token(outside, login, budget):
    fields = {"client_id": "me", "client_secret": "a&b=c"}
    reply = client(outside, token_url=login.url + "/token").post_token(budget, fields)
    assert reply.data == {"access_token": "fake-access-token"} and "fake-access-token" not in repr(reply)
    [seen] = login.requests
    assert "authorization" not in seen.headers and TOKEN not in str(seen)
    assert seen.headers["content-type"] == "application/x-www-form-urlencoded"
    assert dict(parse_qsl(seen.body.decode())) == fields
    assert outside.requests == []


def test_the_headers_may_fetch_a_token_with_the_same_budget(outside, login):
    outside.on("GET", "/x", (200, {}, {}))
    limits = Budget(Limits(requests=2))
    http = Http(outside.url, lambda budget: {"Authorization": http.post_token(budget, {}).data["access_token"]},
                token_url=login.url + "/token")
    http.get(limits, "/x")
    assert outside.requests[0].headers["authorization"] == "fake-access-token"
    with pytest.raises(OutsideError):
        limits.next_request()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_req176_a_redirect_is_not_followed_even_on_the_same_host(outside, budget, status):
    outside.on("GET", "/old", (status, {"Location": outside.url + "/new"}, {}))
    outside.on("GET", "/new", (200, {}, {}))
    with pytest.raises(OutsideError, match="다른 주소") as raised:
        client(outside).get(budget, "/old")
    assert [seen.path for seen in outside.requests] == ["/old"]
    assert "/new" not in str(raised.value)


def test_req176_a_redirect_to_another_host_sends_nothing_there(outside, other, budget):
    outside.on("GET", "/old", (302, {"Location": other.url + "/new"}, {}))
    with pytest.raises(OutsideError):
        client(outside).get(budget, "/old")
    assert other.requests == []


def test_req176_a_token_request_is_not_redirected_either(outside, other, budget):
    outside.on("POST", "/token", (307, {"Location": other.url + "/token"}, {}))
    with pytest.raises(OutsideError):
        client(outside, token_url=outside.url + "/token").post_token(budget, {"client_secret": "x"})
    assert other.requests == []


def test_req176_a_next_page_of_the_same_service_is_called(outside, budget):
    outside.on("GET", "/items", (200, {}, ["second"]))
    assert client(outside).get_next(budget, outside.url + "/items?page=2").data == ["second"]
    assert outside.requests[0].query == {"page": "2"}


@pytest.mark.parametrize("base, url", [("https://example.com/api", "https://EXAMPLE.com:443/x"),
                                       ("https://example.com:443", "https://example.com/x")])
def test_req176_the_default_port_counts_as_written(monkeypatch, unused_port, base, url):
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{unused_port}")   # so that nothing leaves this computer
    monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{unused_port}")
    with pytest.raises(OutsideError, match="닿지 못했다"):   # it was tried
        Http(base, lambda budget: {}).get_next(Budget(Limits()), url)


@pytest.mark.parametrize("change", ["scheme", "host", "port", "user", "line break", "backslash", "no host"])
def test_req176_a_next_page_elsewhere_is_not_called(outside, other, budget, change):
    port = outside.url.rpartition(":")[2]
    url = {"scheme": f"https://127.0.0.1:{port}/x", "host": f"http://localhost:{port}/x", "port": other.url + "/x",
           "user": f"http://u:p4ss@127.0.0.1:{port}/x", "line break": f"http://127.0.0.1\n:{port}/x",
           "backslash": f"http://127.0.0.1:{port}\\@localhost/x", "no host": "/x"}[change]
    with pytest.raises(OutsideError) as raised:
        client(outside).get_next(budget, url)
    assert outside.requests == other.requests == []
    assert url not in str(raised.value) and "p4ss" not in str(raised.value)


def test_req176_a_path_cannot_lead_to_another_host(budget):
    for path in (".evil.example/x", "@evil.example/x", ":81/x"):
        with pytest.raises(OutsideError, match="정책에 적은 서비스"):
            Http("https://example.com", lambda budget: {}).get(budget, path)


@pytest.mark.parametrize("path", ["/items/../admin", "/items/./x", "/items/..", "/%2e%2e/admin", "/items/.%2E",
                                  "/items/..%2fadmin", "/items/a%2F..%2Fb", "/items/..%5Cadmin"])
def test_req176_a_path_that_climbs_is_refused_before_it_is_sent(outside, login, budget, path):
    http = Http(outside.url, lambda budget: http.post_token(budget, {}).data, token_url=login.url + "/token")
    for ask in (lambda: http.get(budget, path, {"a": "1"}), lambda: http.get_next(budget, outside.url + path)):
        with pytest.raises(OutsideError, match="경로"):
            ask()
    assert outside.requests == login.requests == []   # not even a token was fetched for it


@pytest.mark.parametrize("path", ["/projects/group%2Fname", "/files/a..b/.git/...", "/search"])
def test_req176_a_path_that_only_looks_like_it_goes_through_unchanged(outside, budget, path):
    outside.on("GET", path, (200, {}, {}))
    client(outside).get(budget, path, {"q": "a/../b"})
    assert outside.requests[0].path == path


@pytest.mark.parametrize("text", ["", ".", ".."])
def test_req176_a_segment_that_is_no_name_is_refused(text):
    with pytest.raises(ValueError):
        segment(text)
    assert segment("group/../name") == "group%2F..%2Fname"


@pytest.mark.parametrize("value", ["http://example.com", "https://u:p4ss@example.com", "https://u@example.com",
                                   "ftp://example.com", "https://", "https://example.com?x=1", "https://example.com#f",
                                   "https://example.com?", "https://example.com:port", "https://[::1",
                                   "https://exam ple.com", "https://example.com%2Fx", "http://127.0.0.1.example.com"])
def test_req176_addresses_that_are_refused_and_not_repeated(value):
    with pytest.raises(ValueError) as raised:
        check_base_url(value)
    assert value not in str(raised.value) and "p4ss" not in str(raised.value)
    with pytest.raises(ValueError):
        Http("https://example.com", lambda budget: {}, token_url=value)


@pytest.mark.parametrize("value", ["https://ghe.example.com/api/v3/", "http://127.0.0.1:1", "http://localhost:1",
                                   "http://[::1]:1"])
def test_req176_addresses_that_are_accepted(value):
    assert check_base_url(value) == value.rstrip("/")


def test_a_proxy_in_the_environment_is_not_used_for_this_computer(outside, other, budget, monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, other.url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    outside.on("GET", "/x", (200, {}, {}))
    client(outside).get(budget, "/x")
    assert len(outside.requests) == 1 and other.requests == []


def test_https_goes_through_the_proxy_of_the_environment_without_showing_it_the_token(other, budget, monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, other.url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(OutsideError, match="닿지 못했다"):   # the fake proxy opens no tunnel
        Http("https://service.example", lambda budget: {"Authorization": TOKEN}).get(budget, "/x")
    [seen] = other.requests
    assert (seen.method, seen.path) == ("CONNECT", "service.example:443") and TOKEN not in str(seen)


@pytest.mark.parametrize("status, word", [(401, "인증"), (403, "권한"), (404, "찾을 수 없"), (500, "500")])
def test_req273_a_failure_says_what_went_wrong_without_the_body(outside, budget, status, word):
    outside.on("GET", "/x", (status, {"X-Secret": "SECRET-HEADER"}, {"message": "SECRET-BODY"}))
    with pytest.raises(OutsideError, match=word) as raised:
        client(outside).get(budget, "/x", {"q": "SECRET-QUERY"})
    assert "SECRET" not in str(raised.value) and TOKEN not in str(raised.value)
    assert raised.value.status == status


def test_req273_a_service_that_cannot_be_reached(unused_port, budget):
    with pytest.raises(OutsideError, match="닿지 못했다") as raised:
        Http(f"http://127.0.0.1:{unused_port}", lambda budget: {}).get(budget, "/x")
    assert str(unused_port) not in str(raised.value) and raised.value.status is None


@pytest.mark.parametrize("body", [b"<html>SECRET-BODY</html>", b"", b"\xff\xfe\xfd", b"[" * 200_000])
def test_req273_an_answer_that_is_not_json_is_an_error_without_the_body(outside, budget, body):
    outside.on("GET", "/x", (200, {}, body))
    with pytest.raises(OutsideError, match="JSON") as raised:
        client(outside).get(budget, "/x")
    assert "SECRET" not in str(raised.value)


@pytest.mark.parametrize("first", [b"SSH-2.0-OpenSSH_9.6\r\n", b"<html>x</html>\r\n", b"\r\n", b"\x16\x03\x01\x00",
                                   b"HTTP/1.1 abc\r\n", b"HTTP/2 200 OK\r\n\r\n", b""])
def test_req273_an_answer_that_is_not_http_is_an_error(outside, budget, first):
    outside.on("GET", "/x", Drip(first, b""))
    with pytest.raises(OutsideError, match="닿지 못했다") as raised:
        client(outside).get(budget, "/x")
    assert "SSH" not in str(raised.value) and "html" not in str(raised.value)


INTERIM = b"HTTP/1.1 100 Continue\r\n\r\n"
FINAL = b"HTTP/1.1 200 OK\r\nX-Last: 1\r\nContent-Length: 2\r\n\r\n[]"


@pytest.mark.parametrize("interim", [INTERIM, b"HTTP/1.1 103 Early Hints\r\nLink: </a.css>; rel=preload\r\n\r\n",
                                     INTERIM * 5], ids=["100", "103 with a header", "five"])
def test_interim_answers_before_the_real_one_are_passed_over(outside, budget, interim):
    outside.on("GET", "/x", Drip(interim + FINAL, b""))
    reply = client(outside).get(budget, "/x")
    assert (reply.status, reply.data) == (200, [])
    assert reply.headers == {"x-last": "1", "content-length": "2"}


def test_req177_more_than_five_interim_answers_are_refused(outside, budget):
    outside.on("GET", "/x", Drip(INTERIM * 6 + FINAL, b""))
    with pytest.raises(OutsideError, match="TooManyInterimAnswers"):
        client(outside).get(budget, "/x")


@pytest.mark.parametrize("raw", [b"Content-Length: 200\r\n\r\n[]", b"Transfer-Encoding: chunked\r\n\r\n2\r\n[]\r\n",
                                 b"Transfer-Encoding: chunked\r\n\r\n9\r\n[]"],
                         ids=["length", "no last chunk", "half a chunk"])
def test_req273_a_body_that_ends_early_is_no_success(outside, budget, raw):
    outside.on("GET", "/x", Drip(b"HTTP/1.1 200 OK\r\n" + raw, b""))
    with pytest.raises(OutsideError, match="중간에 끊겼다"):
        client(outside).get(budget, "/x")


@pytest.mark.parametrize("token", [f"{TOKEN}\nX-More: 1", f"{TOKEN}가"])
def test_req273_a_token_that_cannot_be_a_header_is_not_in_the_error(outside, budget, token):
    with pytest.raises(OutsideError) as raised:
        Http(outside.url, lambda budget: {"Authorization": token}).get(budget, "/x")
    assert TOKEN not in str(raised.value)
    assert raised.value.__context__ is None   # the error of the library quotes the header
    assert outside.requests == []


def in_90_s(form: str) -> str:
    return formatdate(time.time() + 90, usegmt=True) if form == "date" else str(int(time.time()) + 90)


@pytest.mark.parametrize("status, headers, wait", [
    (429, {"Retry-After": "30"}, 30),
    (429, {"Retry-After": "date"}, 90),
    (429, {"Retry-After": "soon", "x-ratelimit-reset": "epoch"}, 90),
    (429, {"x-ratelimit-reset": "1000"}, 0),
    (429, {}, None),
    (403, {"Retry-After": "60"}, 60),
    (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "epoch"}, 90),
    (403, {"x-ratelimit-remaining": "0"}, None),
])
def test_req273_a_limit_of_the_service_is_store_busy_and_not_tried_again(outside, budget, status, headers, wait):
    headers = {name: in_90_s(value) if value in ("date", "epoch") else value for name, value in headers.items()}
    outside.on("GET", "/x", (status, headers, {"message": "SECRET-BODY"}))
    with pytest.raises(StoreBusy) as raised:
        client(outside).get(budget, "/x")
    assert raised.value.retry_after_s == (wait if wait is None else pytest.approx(wait, abs=3 if wait == 90 else 0))
    assert "SECRET" not in str(raised.value) and len(outside.requests) == 1


def test_req273_a_403_with_requests_remaining_is_a_matter_of_permission(outside, budget):
    outside.on("GET", "/x", (403, {"x-ratelimit-remaining": "12", "x-ratelimit-reset": "99"}, {}))
    with pytest.raises(OutsideError, match="권한"):
        client(outside).get(budget, "/x")


@pytest.mark.parametrize("header, found", [
    ('<https://e.com/x?a=1,2&page=2>; rel="next", <https://e.com/x?page=9>; rel="last"', "https://e.com/x?a=1,2&page=2"),
    ('<https://e.com/1>; rel="prev", <https://e.com/3>; title="a, b"; rel=next', "https://e.com/3"),
    ('<https://e.com/1>; rel="prev"', None),
    (None, None),
])
def test_the_next_page_in_a_link_header(header, found):
    assert link_next(Reply(200, {} if header is None else {"link": header}, [])) == found


def test_the_fake_service_leaves_nothing_behind_after_a_failure():
    with pytest.raises(RuntimeError), FakeOutside() as service:
        port = int(service.url.rpartition(":")[2])
        raise RuntimeError
    assert not [thread for thread in threading.enumerate() if thread.name.startswith(THREAD_PREFIX)]
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=1)


# --- the kinds of stores ----------------------------------------------------------------------------------------------

@each_http_case
def test_req162_everything_sent_was_a_get(open_store, fakes, case):
    store = open_store(case, fakes)
    for answer in (store.list(STORE, f"since:{SINCE}", None), store.list(STORE, f"in:{case.main_id}", None),
                   store.read(STORE, case.main_id), store.read(STORE, case.at_since_id)):
        assert answer["ok"] is True, answer
    assert {seen.method for seen in fakes.outside.requests} == {"GET"}


@each_case
def test_req162_context_write_writes_nothing(open_run, fakes, case):
    answer = open_run(case, fakes).call("context_write", {"store": STORE, "kind": "note", "id": "notes/a.json",
                                                          "data": {"title": "x"}})
    assert (answer["ok"], answer["written"]) == (False, False) and "read_only" in answer["error"]
    assert fakes.calls() == 0
