from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from . import contract
from .declaration import (
    Declaration,
    DeclarationError,
    load_declaration,
    validate_declaration,
)
from .request_guard import RequestGuard


def security_headers(kind: str) -> dict[str, str]:
    if kind not in contract.RESPONSE_KINDS:
        raise ValueError(
            f"unknown response kind {kind!r}; known kinds: {', '.join(contract.RESPONSE_KINDS)}"
        )
    return dict(contract.SECURITY_HEADERS)


def _as_declaration(
    declaration: Declaration | Mapping[str, object] | Path | str,
) -> Declaration:
    if isinstance(declaration, Declaration):
        return declaration
    if isinstance(declaration, (str, Path)):
        return load_declaration(Path(declaration))
    return validate_declaration(declaration)


def _revision(cwd: Path | None = None) -> str:
    value = os.environ.get(contract.REVISION_ENV)
    if value:
        return value
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return (
        completed.stdout.strip()
        if completed.returncode == 0 and completed.stdout.strip()
        else "unknown"
    )


def healthz_handler(
    declaration: Declaration | Mapping[str, object] | Path | str,
    *,
    revision: str | None = None,
    dependency_checks: Mapping[str, Callable[[], bool]] | None = None,
) -> Callable[[], object]:
    from fastapi.responses import JSONResponse

    parsed = _as_declaration(declaration)
    checks = dict(dependency_checks or {})
    unknown = sorted(set(checks) - set(parsed.dependencies))
    if unknown:
        raise DeclarationError(
            "dependencies", f"{unknown[0]!r} is checked but not declared"
        )
    rev = revision or _revision()

    def healthz() -> JSONResponse:
        down = []
        for name in parsed.dependencies:
            check = checks.get(name)
            try:
                healthy = True if check is None else bool(check())
            except Exception:
                healthy = False
            if not healthy:
                down.append(name)
        body: dict[str, object] = {"app": parsed.id, "revision": rev, "status": "ok"}
        if down:
            body["status"] = "degraded"
            body["down"] = down
            return JSONResponse(body, status_code=503, headers=security_headers("api"))
        return JSONResponse(body, headers=security_headers("api"))

    return healthz


class _HeadersMiddleware:
    def __init__(
        self, app: object, allowlist: frozenset[str] | None, open_paths: frozenset[str]
    ) -> None:
        self.app = app
        self.allowlist = allowlist
        self.open_paths = open_paths

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        extra = [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in contract.SECURITY_HEADERS.items()
        ]
        names = {name for name, _ in extra}

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                kept = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() not in names
                ]
                message = {**message, "headers": kept + extra}
            await send(message)

        root_path = scope.get("root_path", "")
        raw_path = scope.get("path", "")
        path = raw_path.removeprefix(root_path) if root_path else raw_path
        gateway_key_file = os.environ.get("AIH_GATEWAY_KEY_FILE", "").strip()
        if gateway_key_file and path not in self.open_paths:
            provided = ""
            for key, value in scope.get("headers", []):
                if key.lower() == b"x-aih-gateway":
                    provided = value.decode("latin-1").strip()
            try:
                expected = (
                    Path(gateway_key_file)
                    .expanduser()
                    .read_text(encoding="utf-8")
                    .strip()
                )
            except OSError:
                expected = ""
            if not expected or not hmac.compare_digest(provided, expected):
                await send_with_headers(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": b"forbidden: gateway key is required\n",
                    }
                )
                return

        if self.allowlist is not None and path not in self.open_paths:
            login = None
            for key, value in scope.get("headers", []):
                if key.lower() == contract.IDENTITY_HEADER.lower().encode("latin-1"):
                    login = value.decode("latin-1")
            if login is None or login not in self.allowlist:
                await send_with_headers(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": b"forbidden: tailnet login not allowed\n",
                    }
                )
                return
        await self.app(scope, receive, send_with_headers)


def attach_member(
    app: object,
    declaration: Declaration | Mapping[str, object] | Path | str,
    *,
    revision: str | None = None,
    dependency_checks: Mapping[str, Callable[[], bool]] | None = None,
    allowlist: Iterable[str] | None = None,
) -> Declaration:
    from fastapi.responses import JSONResponse, PlainTextResponse

    parsed = _as_declaration(declaration)
    if not os.environ.get(contract.PORT_ENV):
        raise DeclarationError(
            contract.PORT_ENV, "is not set; the host binding passes the port"
        )
    state_dir_value = os.environ.get(contract.STATE_DIR_ENV)
    state_dir = Path(state_dir_value) if state_dir_value else None

    app.add_api_route(
        contract.HEALTH_PATH,
        healthz_handler(parsed, revision=revision, dependency_checks=dependency_checks),
        methods=["GET"],
        include_in_schema=False,
    )

    def receipts() -> object:
        found: dict[str, object] = {}
        if state_dir is not None:
            for kind in ("repo", "host"):
                path = state_dir / f"{kind}-receipt.json"
                try:
                    found[kind] = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
        return JSONResponse(found, headers=security_headers("api"))

    app.add_api_route(
        contract.RECEIPTS_ROUTE, receipts, methods=["GET"], include_in_schema=False
    )

    async def server_error(_request: object, _exc: Exception) -> object:
        return PlainTextResponse(
            "internal server error\n",
            status_code=500,
            headers=security_headers("error"),
        )

    app.add_exception_handler(Exception, server_error)
    app.add_middleware(RequestGuard)
    allowed = None if allowlist is None else frozenset(allowlist)
    app.add_middleware(
        _HeadersMiddleware,
        allowlist=allowed,
        open_paths=frozenset({contract.HEALTH_PATH, contract.RECEIPTS_ROUTE}),
    )
    if state_dir is not None:
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "app.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    return parsed


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


GRACEFUL_SHUTDOWN_SECONDS = 5


def run_member(
    app: object,
    *,
    host: str | None = None,
    timeout_graceful_shutdown: int = GRACEFUL_SHUTDOWN_SECONDS,
) -> None:
    bind = host or os.environ.get(contract.HOST_ENV) or "127.0.0.1"
    if not _is_loopback(bind):
        print(
            f"tailnet-app-kit: refusing to bind non-loopback address {bind}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    port_value = os.environ.get(contract.PORT_ENV)
    if not port_value or not port_value.isdigit():
        print(
            f"tailnet-app-kit: {contract.PORT_ENV} is not set to a port",
            file=sys.stderr,
        )
        raise SystemExit(2)
    import uvicorn

    uvicorn.run(
        app,
        host=bind,
        port=int(port_value),
        log_level="warning",
        timeout_graceful_shutdown=timeout_graceful_shutdown,
    )


def _route_paths(app: object) -> list[str]:
    paths = []
    for route in getattr(app, "routes", []):
        methods = getattr(route, "methods", None) or set()
        path = getattr(route, "path", None)
        if path is None or "GET" not in methods:
            continue
        paths.append(path.replace("{", "").replace("}", "").replace(":path", ""))
    return sorted(set(paths))


RESPONSE_START_SECONDS = 10.0


async def _response_start(
    app: object, path: str, headers: Mapping[str, str]
) -> tuple[int, dict[str, str]] | None:
    started: dict[str, object] = {}
    ready = asyncio.Event()
    requested = False
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in {"host": "testserver", **headers}.items()
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "state": {},
    }

    async def receive() -> dict[str, object]:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await ready.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.start" and not ready.is_set():
            started.update(message)
            ready.set()

    async def call() -> None:
        try:
            await app(scope, receive, send)
        except Exception:
            pass
        finally:
            ready.set()

    task = asyncio.ensure_future(call())
    try:
        await asyncio.wait_for(ready.wait(), RESPONSE_START_SECONDS)
    except TimeoutError:
        return None
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    if not started:
        return None
    return int(started["status"]), {
        name.decode("latin-1").lower(): value.decode("latin-1")
        for name, value in started.get("headers", [])
    }


def assert_member_headers(
    app: object, *, headers: Mapping[str, str] | None = None
) -> list[str]:
    forced = "/__tailnet_app_kit_forced_500__"

    def boom() -> None:
        raise RuntimeError("forced 500 from assert_member_headers")

    app.add_api_route(forced, boom, methods=["GET"], include_in_schema=False)
    app.router.routes.insert(0, app.router.routes.pop())
    checked: list[str] = []
    failures: list[str] = []
    try:
        paths = [path for path in _route_paths(app) if path != forced]
        paths += ["/__tailnet_app_kit_missing__", forced]
        for path in paths:
            answer = asyncio.run(_response_start(app, path, dict(headers or {})))
            if answer is None:
                failures.append(
                    f"{path} sent no response within {RESPONSE_START_SECONDS:g} s"
                )
                continue
            status, sent = answer
            checked.append(f"{path} {status}")
            for name, value in contract.SECURITY_HEADERS.items():
                if sent.get(name.lower()) != value:
                    failures.append(
                        f"{path} ({status}) {name}: {sent.get(name.lower())!r}"
                    )
        if not any(c.startswith("/__tailnet_app_kit_missing__ 404") for c in checked):
            failures.append("the missing route did not answer 404")
        if not any(c.startswith(f"{forced} 500") for c in checked):
            failures.append("the forced error did not answer 500")
    finally:
        app.router.routes[:] = [
            r for r in app.router.routes if getattr(r, "path", None) != forced
        ]
    if failures:
        raise AssertionError("member headers missing or wrong: " + "; ".join(failures))
    return checked
