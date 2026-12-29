"""Waiting for a record to settle, and reading a whole collection."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from rail0 import Rail0ApiError, Rail0Client, UnexpectedResponseError, WaitTimeoutError

from .conftest import BASE

BUSY = {"id": "p", "in_flight": True}
DONE = {"id": "p", "in_flight": False, "status": "captured"}


class Clock:
    """A clock that only the sleeps move."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr("rail0.core.polling.time", fake)
    return fake


@respx.mock
def test_a_payment_settles(client: Rail0Client, clock: Clock) -> None:
    limited = httpx.Response(429, json={"code": "rate_limited"}, headers={"Retry-After": "20"})
    route = respx.get(f"{BASE}/payments/p").mock(
        side_effect=[
            httpx.Response(200, json=BUSY),
            httpx.ConnectError("down"),
            httpx.Response(503, html="<h1>"),
            limited,
            httpx.Response(200, json=DONE),
        ]
    )
    assert client.payments.wait_until_settled("p") == DONE
    assert route.call_count == 5
    assert clock.sleeps == [3, 3, 3, 20]


@respx.mock
def test_a_settled_payment_is_read_once(client: Rail0Client, clock: Clock) -> None:
    respx.get(f"{BASE}/payments/p").respond(json=DONE)
    assert client.payments.wait_until_settled("p", timeout=0) == DONE
    assert clock.sleeps == []


@pytest.mark.parametrize("status", ["confirmed", "failed"])
@respx.mock
def test_a_payout_settles(client: Rail0Client, clock: Clock, status: str) -> None:
    respx.get(f"{BASE}/payouts/o").mock(
        side_effect=[
            httpx.Response(200, json={"id": "o", "status": s})
            for s in ("pending", "submitted", status)
        ]
    )
    assert client.payouts.wait_until_settled("o", interval=0.5)["status"] == status
    assert clock.sleeps == [0.5, 0.5]


@respx.mock
def test_the_deadline(client: Rail0Client, clock: Clock) -> None:
    respx.get(f"{BASE}/payments/p").respond(json=BUSY)
    with pytest.raises(WaitTimeoutError, match="may still complete") as info:
        client.payments.wait_until_settled("p", timeout=7)
    assert (info.value.id, info.value.last, info.value.__cause__) == ("p", BUSY, None)
    assert clock.sleeps == [3, 3, 1]
    assert isinstance(info.value, TimeoutError)


@respx.mock
def test_the_deadline_without_an_answer(client: Rail0Client, clock: Clock) -> None:
    respx.get(f"{BASE}/payouts/o").respond(500)
    with pytest.raises(WaitTimeoutError) as info:
        client.payouts.wait_until_settled("o", timeout=2)
    assert info.value.last is None
    assert isinstance(info.value.__cause__, Rail0ApiError)


@respx.mock
def test_nothing_is_read_before_a_long_retry_after(client: Rail0Client, clock: Clock) -> None:
    route = respx.get(f"{BASE}/payments/p").respond(429, headers={"Retry-After": "60"})
    with pytest.raises(WaitTimeoutError):
        client.payments.wait_until_settled("p", timeout=10)
    assert (route.call_count, clock.sleeps) == (1, [10])


@respx.mock
def test_other_errors_end_the_wait(client: Rail0Client, clock: Clock) -> None:
    route = respx.get(f"{BASE}/payments/p")
    route.respond(404, json={"code": "not_found"})
    with pytest.raises(Rail0ApiError):
        client.payments.wait_until_settled("p")
    for body in ({"id": "p"}, {"id": "p", "in_flight": None}):  # absent is not "settled"
        route.respond(json=body)
        with pytest.raises(UnexpectedResponseError, match="in_flight"):
            client.payments.wait_until_settled("p")
    assert clock.sleeps == []


@respx.mock
def test_one_read_does_not_outlast_the_deadline() -> None:
    seen: list[float] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json=BUSY)

    respx.get(f"{BASE}/payments/p").mock(side_effect=answer)
    start = time.monotonic()
    with pytest.raises(WaitTimeoutError):
        Rail0Client(BASE, max_retries=3).payments.wait_until_settled(
            "p", timeout=0.05, interval=0.02
        )
    assert time.monotonic() - start < 1
    assert max(seen) <= 1


@pytest.mark.parametrize("interval", [0, -1, float("nan")])
def test_the_interval_is_positive(client: Rail0Client, interval: float) -> None:
    with pytest.raises(ValueError, match="interval"):
        client.payments.wait_until_settled("p", interval=interval)


# ── Whole collections ────────────────────────────────────────────────


def serve(pages: dict[str | None, tuple[list[str], str | None]]) -> list[dict[str, list[str]]]:
    """Like the gateway: a cursor comes back only when `after` was sent, except for events."""
    seen: list[dict[str, list[str]]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        params = parse_qs(request.url.query.decode(), keep_blank_values=True)
        seen.append(params)
        ids, following = pages[params["after"][0] if "after" in params else None]
        headers = {"x-next-cursor": following} if following else {}
        return httpx.Response(200, json=[{"id": i} for i in ids], headers=headers)

    respx.route().mock(side_effect=answer)
    return seen


@respx.mock
def test_list_all(client: Rail0Client) -> None:
    calls: list[Callable[[], Any]] = [
        lambda: client.payments.list_all(status=["authorized", "captured"], per_page=2),
        lambda: client.payouts.list_all(status=["pending", "submitted"], per_page=2),
    ]
    for call in calls:
        seen = serve({"": (["a", "b"], "c1"), "c1": ([], "c2"), "c2": (["c"], None)})
        rows = call()
        assert seen == []  # nothing is read before the first row is asked for
        assert next(rows)["id"] == "a"
        assert len(seen) == 1
        assert [row["id"] for row in rows] == ["b", "c"]
        assert [s["after"] for s in seen] == [[""], ["c1"], ["c2"]]
        assert all(s["per_page"] == ["2"] and len(s["status"][0].split(",")) == 2 for s in seen)


@respx.mock
def test_list_all_events(client: Rail0Client) -> None:
    seen = serve({None: (["a"], "a"), "a": (["b"], None)})
    assert [e["id"] for e in client.events.list_all(since="2026-01-01")] == ["a", "b"]
    assert "after" not in seen[0]  # blank is not an event id
    assert [e["id"] for e in client.events.list_all(after="a")] == ["b"]


@respx.mock
def test_a_repeated_cursor_ends_the_walk_with_an_error(client: Rail0Client) -> None:
    serve({"": (["a"], "c1"), "c1": (["b"], "c2"), "c2": (["c"], "c1")})
    ids = []
    with pytest.raises(UnexpectedResponseError, match="same cursor"):
        for payment in client.payments.list_all():
            ids.append(payment["id"])
    assert ids == ["a", "b", "c"]


def test_list_all_takes_no_page(client: Rail0Client) -> None:
    calls: list[Any] = [client.payments.list_all, client.payouts.list_all]
    for call in calls:
        with pytest.raises(ValueError, match="takes no page"):
            call(page=2)
