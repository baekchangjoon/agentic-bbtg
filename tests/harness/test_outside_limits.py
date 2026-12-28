"""How long, how much and how often one tool call may ask an outside service."""
from __future__ import annotations

import socket
import time

import pytest

from harness.context_store.adapters._http import Budget, Http, Limits, OutsideError
from tests.harness.outside_support import Drip, FakeClock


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
