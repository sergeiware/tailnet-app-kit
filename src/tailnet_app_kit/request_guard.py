"""Refuse requests a hostile web page can send to an app on this machine.

A loopback app has no network door of its own. A page can reach it by pointing its own name at
127.0.0.1 (DNS rebinding), which the Host check stops, or by posting to it from another site,
which the origin check stops.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import time
from collections.abc import Iterable
from urllib.parse import urlsplit

from . import contract

LOOKUP_INTERVAL_SECONDS = 10.0
LOOKUP_TIMEOUT_SECONDS = 2.0
LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_log = logging.getLogger(__name__)


def _hostname(url: str) -> str | None:
    try:
        name = urlsplit(url).hostname
    except ValueError:
        return None
    return name.rstrip(".") if name else None


def _is_address(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _machine_names() -> frozenset[str]:
    """This machine's tailnet name, full and short, or nothing without tailscaled."""
    try:
        from . import serve
    except ImportError:  # No fcntl on Windows.
        return frozenset()
    try:
        api = serve.LocalAPI(serve.DEFAULT_SOCKET, timeout=LOOKUP_TIMEOUT_SECONDS)
        name = api.dns_name().lower()
    except (OSError, ValueError, serve.Unreachable):
        return frozenset()
    return frozenset({name, name.split(".", 1)[0]})


class RequestGuard:
    """ASGI middleware that answers 403 to a foreign Host, and to a write from another site.

    Allowed names are loopback, the address the connection arrived on, this machine's tailnet
    name, ``allowed_hosts`` and the comma-separated ``TAILNET_APP_ALLOWED_HOSTS``.
    """

    def __init__(self, app: object, allowed_hosts: Iterable[str] = ()) -> None:
        self.app = app
        configured = os.environ.get(contract.ALLOWED_HOSTS_ENV, "").split(",")
        self.names = LOOPBACK_NAMES | {
            name.strip().lower()
            for name in (*allowed_hosts, *configured)
            if name.strip()
        }
        self.machine_names: frozenset[str] = frozenset()
        self.next_lookup = 0.0

    async def _allowed(self, name: str, reached: str) -> bool:
        if name in self.names or name == reached or name in self.machine_names:
            return True
        if self.machine_names or time.monotonic() < self.next_lookup:
            return False
        # Requests that arrive during a lookup do their own, so none is refused early.
        self.machine_names = await asyncio.to_thread(_machine_names)
        self.next_lookup = time.monotonic() + LOOKUP_INTERVAL_SECONDS
        return name in self.machine_names

    async def _refusal(self, scope) -> str | None:
        server = scope.get("server")
        if server is None or server[1] is None:
            return None  # A Unix socket: no web page can open one.
        reached = server[0].lower()
        headers = {
            key.lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        host = None
        if b"host" in headers:
            host = _hostname(f"//{headers[b'host']}")
            # An address in Host was never looked up in DNS, so it cannot be a rebound name.
            if host is None or not (
                _is_address(host) or await self._allowed(host, reached)
            ):
                return f"host {headers[b'host']!r} is not a name of this app"

        if scope["type"] == "http" and scope["method"].upper() in SAFE_METHODS:
            return None
        site = headers.get(b"sec-fetch-site")
        if site == "same-origin":
            return None
        origin = headers.get(b"origin")
        if origin is None:
            if site in (None, "none"):
                return None
            return f"a {site} write is not same-origin"
        source = _hostname(origin)
        if source is not None and (
            source == host or await self._allowed(source, reached)
        ):
            return None
        return f"a write from {origin!r} is not same-origin"

    async def __call__(self, scope, receive, send):
        refusal = None
        if scope["type"] in ("http", "websocket"):
            refusal = await self._refusal(scope)
        if refusal is None:
            await self.app(scope, receive, send)
            return
        _log.warning("refused %r: %s", scope.get("path", ""), refusal)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = f"forbidden: {refusal}; allow a name with {contract.ALLOWED_HOSTS_ENV}\n"
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")],
            }
        )
        await send({"type": "http.response.body", "body": body.encode()})
