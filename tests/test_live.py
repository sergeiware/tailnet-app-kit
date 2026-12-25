from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tailnet_app_kit import contract, live
from tailnet_app_kit.live import CachedReader, attach_live, event_stream
from tailnet_app_kit.member import attach_member
from tailnet_app_kit_test_helpers import free_port, wait_until, write_declaration

INTERVAL = 0.5


class Upstream:
    def __init__(self) -> None:
        self.reads = 0
        self.failing = False
        self.lock = threading.Lock()

    def read(self) -> dict[str, int]:
        with self.lock:
            self.reads += 1
            if self.failing:
                raise ConnectionError("upstream is down")
            return {"value": self.reads}


@pytest.fixture
def served(
    request, tmp_path, monkeypatch
) -> Iterator[tuple[str, Upstream, CachedReader]]:
    interval = getattr(request, "param", INTERVAL)
    port = free_port()
    monkeypatch.setenv(contract.PORT_ENV, str(port))
    monkeypatch.setenv(contract.REVISION_ENV, "rev-1")
    monkeypatch.delenv(contract.STATE_DIR_ENV, raising=False)
    upstream = Upstream()
    app = FastAPI()
    attach_member(app, write_declaration(tmp_path / "app"))
    reader = attach_live(app, CachedReader(upstream.read, interval_seconds=interval))
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    assert wait_until(lambda: server.started, timeout=30.0), (
        "the live fixture server never started"
    )
    try:
        yield f"http://127.0.0.1:{port}", upstream, reader
    finally:
        server.should_exit = True
        thread.join(timeout=30)


def read_events(lines: Iterator[str], count: int) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    name = "message"
    for line in lines:
        if line.startswith("event: "):
            name = line.removeprefix("event: ")
        elif line.startswith("data: "):
            events.append((name, json.loads(line.removeprefix("data: "))))
            name = "message"
            if len(events) == count:
                break
    return events


def test_given_ten_sse_clients_when_they_stream_then_upstream_reads_once_per_interval(
    served,
):
    base, upstream, _ = served
    received: list[list[tuple[str, dict]]] = []
    errors: list[BaseException] = []
    start = threading.Barrier(10)

    def client() -> None:
        try:
            start.wait(timeout=30)
            with httpx.stream("GET", f"{base}/api/events", timeout=30) as response:
                received.append(read_events(response.iter_lines(), 3))
        except BaseException as exc:
            errors.append(exc)

    began = time.monotonic()
    threads = [threading.Thread(target=client) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    elapsed = time.monotonic() - began
    assert not errors
    assert len(received) == 10
    assert all(
        [name for name, _ in events] == ["state", "state", "state"]
        for events in received
    )
    intervals = elapsed / INTERVAL
    assert 2 <= upstream.reads <= intervals + 2, (upstream.reads, intervals)


def test_given_event_stream_when_opened_then_it_is_event_stream_with_member_headers(
    served,
):
    base, _, _ = served
    with httpx.stream("GET", f"{base}/api/events", timeout=30) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        for name, value in contract.SECURITY_HEADERS.items():
            assert response.headers[name] == value
        [(name, payload)] = read_events(response.iter_lines(), 1)
    assert name == "state"
    assert payload["data"] == {"value": 1}
    assert payload["version"] == 1
    assert 0 <= payload["age_seconds"] < INTERVAL


def test_given_reader_raises_when_streaming_then_error_event_and_stream_stays_open(
    served,
):
    base, upstream, _ = served
    with httpx.stream("GET", f"{base}/api/events", timeout=30) as response:
        lines = response.iter_lines()
        first = read_events(lines, 1)
        upstream.failing = True
        failed = read_events(lines, 1)
        upstream.failing = False
        recovered = read_events(lines, 1)
    assert first[0][0] == contract.SSE_STATE_EVENT
    assert failed == [
        (
            contract.SSE_ERROR_EVENT,
            {"error": "ConnectionError: the read failed", "stale": True},
        )
    ]
    assert recovered[0][0] == contract.SSE_STATE_EVENT
    assert recovered[0][1]["version"] == 2


def test_given_cached_state_when_polled_then_cache_serves_and_refresh_rereads(
    served,
):
    base, upstream, _ = served
    first = httpx.get(f"{base}/api/state", timeout=10)
    second = httpx.get(f"{base}/api/state", timeout=10)
    assert first.status_code == second.status_code == 200
    assert first.json()["data"] == second.json()["data"] == {"value": 1}
    assert upstream.reads == 1
    refreshed = httpx.get(f"{base}/api/state", params={"refresh": "1"}, timeout=10)
    assert refreshed.json()["data"] == {"value": 2}
    assert refreshed.json()["age_seconds"] < 0.1
    assert upstream.reads == 2
    for name, value in contract.SECURITY_HEADERS.items():
        assert refreshed.headers[name] == value


def test_given_upstream_fails_when_state_polled_then_503_names_only_the_error_type(
    served,
):
    base, upstream, _ = served
    upstream.failing = True
    response = httpx.get(f"{base}/api/state", timeout=10)
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {
        "error": "ConnectionError: the read failed",
        "stale": True,
    }
    assert "upstream is down" not in response.text
    assert response.headers["Cache-Control"] == "no-store"


def test_given_concurrent_forced_refreshes_when_one_is_reading_then_they_share_it():
    reads = 0

    async def read() -> int:
        nonlocal reads
        reads += 1
        await asyncio.sleep(0.05)
        return reads

    reader = CachedReader(read, interval_seconds=60)

    async def together() -> list:
        return await asyncio.gather(*(reader.get(force=True) for _ in range(5)))

    results = asyncio.run(together())
    assert reads == 1
    assert {snapshot.data for snapshot in results} == {1}


def test_given_non_positive_interval_when_reader_built_then_it_raises_naming_it():
    with pytest.raises(ValueError, match="interval_seconds"):
        CachedReader(lambda: None, interval_seconds=0)


@pytest.mark.parametrize("served", [60.0], indirect=True)
def test_given_a_fresh_cache_when_the_stream_ticks_then_it_sends_a_keepalive_not_a_repeat(
    served, monkeypatch
):
    monkeypatch.setattr(live, "KEEPALIVE_SECONDS", 0.2)
    base, upstream, _ = served
    with httpx.stream("GET", f"{base}/api/events", timeout=30) as response:
        lines = []
        for line in response.iter_lines():
            if line:
                lines.append(line)
            if len(lines) == 3:
                break
    assert lines[0] == f"event: {contract.SSE_STATE_EVENT}"
    assert lines[1].startswith("data: ")
    assert lines[2] == ": ping"
    assert upstream.reads == 1


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_given_a_fake_clock_when_the_interval_elapses_exactly_then_the_reader_rereads():
    clock = Clock()
    reads: list[float] = []

    def read() -> int:
        reads.append(clock.now)
        return len(reads)

    reader = CachedReader(read, interval_seconds=30, clock=clock)

    async def run() -> list[int]:
        seen = [(await reader.get()).data]
        clock.now = 129.999
        seen.append((await reader.get()).data)
        clock.now = 130.0
        seen.append((await reader.get()).data)
        return seen

    assert asyncio.run(run()) == [1, 1, 2]
    assert reads == [100.0, 130.0]


def test_given_data_json_cannot_encode_when_polled_and_streamed_then_both_send_it_as_text(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(contract.PORT_ENV, "8520")
    monkeypatch.delenv(contract.STATE_DIR_ENV, raising=False)
    clock = Clock()
    at = datetime(2026, 1, 1, tzinfo=UTC)
    reader = CachedReader(lambda: {"at": at}, interval_seconds=30, clock=clock)
    app = FastAPI()
    attach_member(app, write_declaration(tmp_path / "app"))
    attach_live(app, reader)
    with TestClient(app) as client:
        first = client.get("/api/state")
        clock.now = 102.71828
        second = client.get("/api/state")
    assert first.status_code == 200
    assert first.headers["content-type"] == "application/json"
    assert first.json() == {"data": {"at": str(at)}, "version": 1, "age_seconds": 0.0}
    assert second.json()["age_seconds"] == 2.718

    async def first_event() -> str:
        stream = event_stream(reader)
        try:
            return await anext(stream)
        finally:
            await stream.aclose()

    assert asyncio.run(first_event()) == (
        "event: state\n"
        f'data: {{"data": {{"at": "{at}"}}, "version": 1, "age_seconds": 2.718}}\n\n'
    )
