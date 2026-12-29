"""How long, how much and how often one tool call may ask an outside service."""
from __future__ import annotations

import socket
import time

import pytest

from harness.context_store.adapters._http import Budget, Http, Limits, OutsideError, Reply, link_next
from harness.context_store.adapters._outside import Found
from tests.harness.outside_support import SINCE, STORE, Drip, FakeClock, each_http_case


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def client(service) -> Http:
    return Http(service.url, lambda budget: {})


def json_of(size: int) -> bytes:
    return b'"' + b"a" * (size - 2) + b'"'


def test_req177_the_call_ends_at_its_deadline_and_sends_no_more(outside, clock):
    def slow(seen):
        clock.now += 60
        return 200, {}, {}

    outside.on("GET", "/x", slow)
    budget = Budget(Limits(), clock)
    for _ in range(3):
        client(outside).get(budget, "/x")
    with pytest.raises(OutsideError, match="150초"):
        client(outside).get(budget, "/x")
    assert len(outside.requests) == 3


def test_req177_a_request_gets_twenty_seconds_or_what_is_left(clock):
    budget = Budget(Limits(), clock)
    assert (budget.next_request(), budget.time_left()) == (20, 20)
    clock.now += 140
    assert (budget.next_request(), budget.time_left()) == (10, 10)
    clock.now += 10
    for ask in (budget.next_request, budget.time_left):
        with pytest.raises(OutsideError):
            ask()


def test_req177_a_response_of_exactly_the_limit_is_read_and_one_byte_more_is_not(outside):
    outside.on("GET", "/fits", (200, {}, json_of(5_242_880)))
    outside.on("GET", "/over", (200, {}, json_of(5_242_881)))
    assert len(client(outside).get(Budget(Limits()), "/fits").data) == 5_242_878
    with pytest.raises(OutsideError, match="5242880바이트"):
        client(outside).get(Budget(Limits()), "/over")


def test_req177_the_responses_together_have_a_limit(outside):
    outside.on("GET", "/big", (200, {}, json_of(5_242_880)))
    outside.on("GET", "/one", (200, {}, b"1"))
    budget = Budget(Limits())
    for _ in range(4):
        client(outside).get(budget, "/big")
    with pytest.raises(OutsideError, match="20971520바이트"):
        client(outside).get(budget, "/one")


def test_req177_the_two_hundredth_request_goes_and_the_next_does_not(clock):
    budget = Budget(Limits(), clock)
    for _ in range(200):
        budget.next_request()
        budget.time_left()   # does not count
    with pytest.raises(OutsideError, match="200번"):
        budget.next_request()


def test_req177_a_next_page_counts_like_any_request(outside):
    outside.on("GET", "/x", (200, {}, {}))
    budget = Budget(Limits(requests=1))
    client(outside).get(budget, "/x")
    with pytest.raises(OutsideError):
        client(outside).get_next(budget, outside.url + "/x?page=2")
    assert len(outside.requests) == 1


@pytest.mark.parametrize("dripping", ["headers", "body", "body of unknown length"])
def test_req177_a_server_that_drips_is_cut_off_at_the_request_limit(outside, dripping):
    ok = b"HTTP/1.1 200 OK\r\n"
    reply = {"headers": Drip(ok, b"X-Slow: " + b"a" * 200),
             "body": Drip(ok + b"Content-Length: 200\r\n\r\n", b"1" * 200),
             "body of unknown length": Drip(ok + b"\r\n", b"1" * 200)}[dripping]   # what came is JSON, and not all of it
    outside.on("GET", "/x", reply)
    started = time.monotonic()
    with pytest.raises(OutsideError, match="0.5초"):
        client(outside).get(Budget(Limits(request_s=0.5)), "/x")
    assert 0.4 < time.monotonic() - started < 2


def test_req177_a_server_that_never_shakes_hands_is_cut_off_at_the_request_limit():
    with socket.create_server(("127.0.0.1", 0)) as silent:
        started = time.monotonic()
        with pytest.raises(OutsideError, match="0.5초"):
            Http(f"https://127.0.0.1:{silent.getsockname()[1]}", lambda budget: {}).get(
                Budget(Limits(request_s=0.5)), "/x")
        assert 0.4 < time.monotonic() - started < 2


def test_req177_a_long_link_header_takes_no_time(outside):
    outside.on("GET", "/x", (200, {"Link": "<" * 65_000}, []))
    started = time.monotonic()
    for reply in (Reply(200, {"link": "<" * 65_000}, []), client(outside).get(Budget(Limits()), "/x")):
        with pytest.raises(OutsideError, match="알아볼 수 없다"):   # the listing would end short, and not say so
            link_next(reply)
    assert time.monotonic() - started < 1


def test_req177_a_link_header_is_read_up_to_its_limit():
    def linked(size: int) -> Reply:
        end = '>; rel="next"'
        return Reply(200, {"link": "<" + "a" * (size - 1 - len(end)) + end}, [])

    assert link_next(linked(8192))
    with pytest.raises(OutsideError, match="알아볼 수 없다"):
        link_next(linked(8193))


@pytest.mark.parametrize("status", [200, 404])
def test_req177_what_the_headers_hold_counts_into_the_total(outside, status):
    outside.on("GET", "/x", Drip(b"HTTP/1.1 %d X\r\n" % status + (b"X-Big: " + b"a" * 60_000 + b"\r\n") * 10
                                 + b"Content-Length: 2\r\n\r\n{}", b""))
    budget = Budget(Limits(total_bytes=500_000))
    with pytest.raises(OutsideError, match="500000바이트"):
        client(outside).get(budget, "/x")


def interim(lines: int, size: int = 1) -> bytes:
    return b"HTTP/1.1 103 Early Hints\r\n" + (b"X-Big: " + b"a" * size + b"\r\n") * lines


FINAL = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]"


@pytest.mark.parametrize("head", [interim(101) + b"\r\n" + FINAL, interim(90, 60_000),
                                  (interim(5, 60_000) + b"\r\n") * 5 + FINAL,
                                  b"HTTP/1.1 200 OK\r\n" + interim(90, 60_000).partition(b"\r\n")[2]],
                         ids=["over 100 headers", "no end", "five together", "the final one"])
def test_req177_the_lines_before_an_answer_end_at_their_limit_and_not_at_the_timer(outside, head):
    outside.on("GET", "/x", Drip(head, b"a" * 1000))   # and the connection stays open
    started = time.monotonic()
    with pytest.raises(OutsideError, match="HeadTooLong"):
        client(outside).get(Budget(Limits(request_s=5)), "/x")
    assert time.monotonic() - started < 1


def test_an_interim_answer_may_have_as_many_headers_as_a_final_one(outside):
    outside.on("GET", "/x", Drip(interim(99) + b"\r\n" + FINAL, b""))
    assert client(outside).get(Budget(Limits()), "/x").data == []


def test_req177_a_head_that_fails_is_charged_as_well(outside):
    outside.on("GET", "/x", Drip(interim(10, 60_000) + b"no header\r\n", b""))
    budget = Budget(Limits(total_bytes=1_000_000))
    with pytest.raises(OutsideError, match="MalformedHeader"):
        client(outside).get(budget, "/x")
    with pytest.raises(OutsideError, match="1000000바이트"):
        client(outside).get(budget, "/x")


NESTED = b"Content-Type: multipart/mixed; boundary=b0\r\nbad\r\n" + b"".join(
    b"--b%d\rContent-Type: multipart/mixed; boundary=b%d\r\r" % (depth, depth + 1) for depth in range(160)
) + b"\r\n" + (b"-\r" * 32_000 + b"\r\n") * 20


@pytest.mark.parametrize("lines", [b"no colon\r\n", b"X-One: 1\rX-Two: 2\r\n", b"X One: 1\r\n", NESTED],
                         ids=["no colon", "a lone CR", "a space in the name", "nested parts of a mail"])
def test_req177_lines_that_are_no_headers_end_the_request_at_once(outside, lines):
    # http.client reads headers with the parser for mail, which would go on to read parts within parts: seconds a MB
    outside.on("GET", "/x", Drip(b"HTTP/1.1 200 OK\r\n" + lines + b"Content-Length: 2\r\n\r\n{}", b""))
    started = time.monotonic()
    with pytest.raises(OutsideError, match="MalformedHeader"):
        client(outside).get(Budget(Limits()), "/x")
    assert time.monotonic() - started < 1


def test_req177_a_host_with_several_silent_addresses_gets_one_limit(monkeypatch):
    def silent(address, timeout, source_address=None):
        time.sleep(timeout)
        raise TimeoutError

    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **_: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"127.0.0.{last}", port)) for last in range(1, 6)])
    monkeypatch.setattr(socket, "create_connection", silent)
    started = time.monotonic()
    with pytest.raises(OutsideError, match="0.3초"):
        Http("http://localhost:1", lambda budget: {}).get(Budget(Limits(request_s=0.3)), "/x")
    assert time.monotonic() - started < 1


@each_http_case
def test_req177_nothing_is_asked_for_after_the_item_past_the_limit(open_store, fakes, monkeypatch, case):
    query = f"since:{SINCE}"
    assert len(open_store(case, fakes).list(STORE, query, None)["items"]) > 3
    for_all = len(fakes.outside.requests)
    fakes.outside.requests.clear()
    at_refusal = []

    def watch(original):
        def watched(found, post):
            try:
                original(found, post)
            except ValueError:
                at_refusal.append(len(fakes.outside.requests))
                raise
        return watched

    monkeypatch.setattr(Found, "add", watch(Found.add))
    monkeypatch.setattr(Found, "check", watch(Found.check))   # an adapter that holds a ticket's posts back asks it
    answer = open_store(case, fakes, limits=Limits(items=2)).list(STORE, query, None)
    assert answer["ok"] is False and "2개" in answer["error"]
    assert at_refusal == [len(fakes.outside.requests)]
    assert at_refusal[0] < for_all


def test_a_connection_the_system_gives_up_on_earlier_is_not_told_as_our_limit(monkeypatch):
    def refused_by_the_system(address, timeout, source_address=None):
        raise TimeoutError   # the system's own limit of a connection, long before the 20 seconds

    monkeypatch.setattr(socket, "create_connection", refused_by_the_system)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **_: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))])
    with pytest.raises(OutsideError) as failure:
        Http("http://localhost:1", lambda budget: {}).get(Budget(Limits()), "/x")
    assert "제한 시간" not in str(failure.value)
    assert "닿지 못했다" in str(failure.value)
