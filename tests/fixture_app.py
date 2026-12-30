from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from tailnet_app_kit.live import CachedReader, attach_live
from tailnet_app_kit.member import attach_member, run_member


def create_app(
    declaration: Path,
    *,
    dependency_file: Path | None = None,
    allowlist=None,
    static_dir: Path | None = None,
    health_app: str | None = None,
    drop_header: str | None = None,
) -> FastAPI:
    app = FastAPI()

    if static_dir is None:

        @app.get("/")
        def index() -> HTMLResponse:
            return HTMLResponse(
                "<!doctype html><title>fixture</title><p>fixture app</p>"
            )

    if health_app is not None:

        @app.get("/healthz")
        def wrong_health() -> dict[str, str]:
            return {
                "app": health_app,
                "revision": os.environ.get("TAILNET_APP_REVISION", ""),
                "status": "ok",
            }

    @app.get("/api/state")
    def state() -> dict[str, int]:
        return {"value": 1}

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("fixture error")

    checks = {}
    if dependency_file is not None:
        checks["pr-cache"] = dependency_file.exists
    attach_member(app, declaration, dependency_checks=checks, allowlist=allowlist)
    if os.environ.get("FIXTURE_LIVE"):
        attach_live(app, CachedReader(lambda: {"value": 1}, interval_seconds=5))
    if drop_header is not None:

        @app.middleware("http")
        async def strip(request, call_next):
            response = await call_next(request)
            if request.url.path == "/healthz":
                del response.headers[drop_header]
            return response

    if static_dir is not None:
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    return app


def main() -> None:
    declaration = Path(os.environ["FIXTURE_DECLARATION"])
    dependency = os.environ.get("FIXTURE_DEPENDENCY_FILE")
    static = os.environ.get("FIXTURE_STATIC")
    if os.environ.get("FIXTURE_IGNORE_SIGTERM"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    app = create_app(
        declaration,
        dependency_file=Path(dependency) if dependency else None,
        static_dir=Path(static) if static else None,
        health_app=os.environ.get("FIXTURE_HEALTH_APP"),
        drop_header=os.environ.get("FIXTURE_DROP_HEADER"),
    )
    if os.environ.get("FIXTURE_UNSAFE_BIND"):
        import uvicorn

        uvicorn.run(
            app,
            host="0.0.0.0",
            port=int(os.environ["TAILNET_APP_PORT"]),
            log_level="warning",
        )
        return
    run_member(app)


if __name__ == "__main__":
    sys.exit(main())
