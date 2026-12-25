from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from . import contract

logger = logging.getLogger(__name__)


KEEPALIVE_SECONDS = 15.0


class UpstreamError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    data: object
    version: int
    read_at: float


class CachedReader:
    def __init__(
        self,
        read: Callable[[], object] | Callable[[], Awaitable[object]],
        *,
        interval_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError(
                f"interval_seconds must be positive, got {interval_seconds}"
            )
        self.read = read
        self.interval_seconds = interval_seconds
        self.clock = clock
        self._pending: asyncio.Task[None] | None = None
        self._snapshot: Snapshot | None = None
        self._error: str | None = None
        self._attempted_at: float | None = None
        self._version = 0

    def _fresh(self) -> bool:
        return (
            self._attempted_at is not None
            and self.clock() - self._attempted_at < self.interval_seconds
        )

    async def _refresh(self) -> None:
        self._attempted_at = self.clock()
        try:
            if inspect.iscoroutinefunction(self.read):
                data = await self.read()
            else:
                data = await asyncio.to_thread(self.read)
        except Exception as exc:
            logger.exception("upstream read failed")
            self._error = f"{type(exc).__name__}: the read failed"
        else:
            self._error = None
            self._version += 1
            self._snapshot = Snapshot(data, self._version, self._attempted_at)
        finally:
            self._pending = None

    async def get(self, *, force: bool = False) -> Snapshot:
        if self._pending is None and (force or not self._fresh()):
            self._pending = asyncio.ensure_future(self._refresh())
        if self._pending is not None:
            await asyncio.shield(self._pending)
        if self._error is not None:
            raise UpstreamError(self._error)
        assert self._snapshot is not None
        return self._snapshot

    def age_seconds(self, snapshot: Snapshot) -> float:
        return max(self.clock() - snapshot.read_at, 0.0)


def _json(payload: object) -> str:
    return json.dumps(payload, default=str)


def _event(name: str, payload: object) -> str:
    return f"event: {name}\ndata: {_json(payload)}\n\n"


def _state_payload(reader: CachedReader, snapshot: Snapshot) -> dict[str, object]:
    return {
        "data": snapshot.data,
        "version": snapshot.version,
        "age_seconds": round(reader.age_seconds(snapshot), 3),
    }


async def event_stream(reader: CachedReader) -> AsyncIterator[str]:
    sent = None
    while True:
        try:
            snapshot = await reader.get()
        except UpstreamError as exc:
            sent = None
            yield _event(contract.SSE_ERROR_EVENT, {"error": str(exc), "stale": True})
        else:
            if snapshot.version != sent:
                sent = snapshot.version
                yield _event(contract.SSE_STATE_EVENT, _state_payload(reader, snapshot))
            else:
                yield ": ping\n\n"
        await asyncio.sleep(min(reader.interval_seconds, KEEPALIVE_SECONDS))


def attach_live(app: object, reader: CachedReader) -> CachedReader:
    from fastapi.responses import Response, StreamingResponse

    async def state(refresh: bool = False) -> object:
        try:
            snapshot = await reader.get(force=refresh)
        except UpstreamError as exc:
            return Response(
                _json({"error": str(exc), "stale": True}),
                status_code=503,
                media_type="application/json",
            )
        return Response(
            _json(_state_payload(reader, snapshot)), media_type="application/json"
        )

    async def events() -> object:
        return StreamingResponse(event_stream(reader), media_type="text/event-stream")

    app.add_api_route(contract.STATE_PATH, state)
    app.add_api_route(contract.EVENTS_PATH, events)
    return reader
