from __future__ import annotations

import asyncio
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fixture_app import create_app
from tailnet_app_kit import contract
from tailnet_app_kit.declaration import DeclarationError
from tailnet_app_kit.live import CachedReader, attach_live
from tailnet_app_kit.member import (
    assert_member_headers,
    attach_member,
    security_headers,
)
from tailnet_app_kit_test_helpers import (
    TESTS,
    example_declaration_data,
    free_port,
    managed_spawn,
    port_listening,
    stop_process,
    wait_healthz,
    wait_until,
    write_declaration,
)


@pytest.fixture
def port_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv(contract.PORT_ENV, "8520")
    monkeypatch.setenv(contract.REVISION_ENV, "rev-1")
    state = tmp_path / "state" / "fleet-ops"
    monkeypatch.setenv(contract.STATE_DIR_ENV, str(state))
    return state


def test_given_attached_app_when_headers_asserted_then_every_route_404_and_500_carry_them(
    declaration_path, port_env
):
    app = create_app(declaration_path)
    checked = assert_member_headers(app)
    assert "/ 200" in checked
    assert "/api/state 200" in checked
    assert "/__tailnet_app_kit_missing__ 404" in checked
    assert "/__tailnet_app_kit_forced_500__ 500" in checked
    assert "/boom 500" in checked


def test_given_an_app_with_a_live_stream_when_headers_asserted_then_it_returns_with_the_stream_checked(
    declaration_path, port_env
):
    app = create_app(declaration_path)
    attach_live(app, CachedReader(lambda: {"value": 1}, interval_seconds=5))
    result: list[list[str]] = []
    worker = threading.Thread(
        target=lambda: result.append(assert_member_headers(app)), daemon=True
    )
    worker.start()
    worker.join(timeout=30)
    assert not worker.is_alive(), "assert_member_headers never returned"
    assert f"{contract.EVENTS_PATH} 200" in result[0]
    assert f"{contract.STATE_PATH} 200" in result[0]


def test_given_a_stream_without_the_headers_when_asserted_then_it_fails_naming_the_stream(
    port_env,
):
    from fastapi.responses import StreamingResponse

    app = FastAPI()

    async def forever():
        while True:
            yield "data: 1\n\n"
            await asyncio.sleep(1)

    @app.get("/stream")
    def stream() -> StreamingResponse:
        return StreamingResponse(forever(), media_type="text/event-stream")

    with pytest.raises(AssertionError, match=r"/stream \(200\) Cache-Control"):
        assert_member_headers(app)


def test_given_an_app_with_a_catch_all_mount_when_headers_asserted_then_the_forced_error_still_answers_500(
    declaration_path, port_env, tmp_path
):
    from fastapi.staticfiles import StaticFiles

    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><title>page</title>")
    app = FastAPI()
    attach_member(app, declaration_path)
    app.mount("/", StaticFiles(directory=static, html=True), name="static")
    checked = assert_member_headers(app)
    assert "/__tailnet_app_kit_forced_500__ 500" in checked
    assert "/__tailnet_app_kit_missing__ 404" in checked
    assert [getattr(route, "path", None) for route in app.router.routes].count(
        "/__tailnet_app_kit_forced_500__"
    ) == 0


def test_given_bare_app_when_headers_asserted_then_it_fails_naming_the_header():
    app = FastAPI()

    @app.get("/")
    def index() -> dict[str, int]:
        return {}

    with pytest.raises(AssertionError, match="Cache-Control"):
        assert_member_headers(app)


def test_given_attached_app_when_healthz_requested_then_it_answers_wa6_json(
    declaration_path, port_env
):
    client = TestClient(create_app(declaration_path))
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"app": "fleet-ops", "revision": "rev-1", "status": "ok"}


def test_given_declared_dependency_down_when_healthz_requested_then_503_names_it(
    declaration_path, port_env, tmp_path
):
    client = TestClient(
        create_app(declaration_path, dependency_file=tmp_path / "absent")
    )
    response = client.get("/healthz")
    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["down"] == ["pr-cache"]
    assert response.headers["Cache-Control"] == "no-store"


def test_given_attached_app_when_started_then_pid_file_is_written(
    declaration_path, port_env
):
    create_app(declaration_path)
    assert (port_env / "app.pid").read_text().strip() == str(os.getpid())


@pytest.mark.parametrize("missing", ["id"])
def test_given_declaration_without_key_when_attached_then_it_raises_naming_it(
    missing, port_env
):
    data = example_declaration_data()
    del data[missing]
    with pytest.raises(DeclarationError, match=missing):
        attach_member(FastAPI(), data)


def test_given_declaration_with_unknown_key_when_attached_then_it_raises_naming_it(
    port_env,
):
    data = {**example_declaration_data(), "port": 8520}
    with pytest.raises(DeclarationError, match="port"):
        attach_member(FastAPI(), data)


def test_given_port_env_unset_when_attached_then_it_raises_naming_it(
    monkeypatch, declaration_path
):
    monkeypatch.delenv(contract.PORT_ENV, raising=False)
    with pytest.raises(DeclarationError, match=contract.PORT_ENV):
        attach_member(FastAPI(), declaration_path)


def test_given_allowlist_when_login_missing_or_not_listed_then_403_else_200(
    declaration_path, port_env
):
    client = TestClient(create_app(declaration_path, allowlist=["ok@tailnet.example"]))
    assert (
        client.get(
            "/", headers={contract.IDENTITY_HEADER: "ok@tailnet.example"}
        ).status_code
        == 200
    )
    denied = client.get("/", headers={contract.IDENTITY_HEADER: "other@tailnet.example"})
    assert denied.status_code == 403
    assert "password" not in denied.text
    assert denied.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get("/").status_code == 403
    assert client.get("/healthz").status_code == 200


def test_given_no_allowlist_when_login_missing_then_page_is_served(
    declaration_path, port_env
):
    response = TestClient(create_app(declaration_path)).get("/", follow_redirects=False)
    assert response.status_code == 200


def test_given_unknown_kind_when_security_headers_called_then_it_raises_naming_it():
    with pytest.raises(ValueError, match="'stream'"):
        security_headers("stream")
    assert security_headers("api") == contract.SECURITY_HEADERS


def test_given_attached_app_when_receipts_requested_then_written_receipts_are_served(
    declaration_path, port_env
):
    client = TestClient(create_app(declaration_path))
    assert client.get(contract.RECEIPTS_ROUTE).json() == {}
    (port_env / "repo-receipt.json").write_text('{"kind": "repo"}')
    assert client.get(contract.RECEIPTS_ROUTE).json() == {"repo": {"kind": "repo"}}


def _start(declaration: Path, port: int, host: str | None, tmp_path: Path) -> Any:
    env = {
        **os.environ,
        "FIXTURE_DECLARATION": str(declaration),
        contract.PORT_ENV: str(port),
        contract.STATE_DIR_ENV: str(tmp_path / "state"),
        contract.REVISION_ENV: "rev-1",
    }
    if host is not None:
        env[contract.HOST_ENV] = host
    return managed_spawn(  # fleet-testkit: allow process boundary is the subject: tests real process bind refusal and loopback startup
        [sys.executable, str(TESTS / "fixture_app.py")],
        env=env,
        capture_output=True,
    )


@pytest.mark.parametrize("address", ["0.0.0.0", "100.64.0.0"])
def test_given_non_loopback_bind_when_app_starts_then_it_exits_naming_it_with_no_listener(
    address, tmp_path
):
    declaration = write_declaration(tmp_path / "app")
    port = free_port()
    process = _start(declaration, port, address, tmp_path)
    try:
        _, stderr = process.communicate(timeout=60)
        assert process.returncode != 0
        assert address in stderr
        assert not port_listening(port)
    finally:
        stop_process(process)


def test_given_loopback_bind_when_app_starts_then_it_answers_healthz(tmp_path):
    declaration = write_declaration(tmp_path / "app")
    port = free_port()
    process = _start(declaration, port, None, tmp_path)
    try:
        assert wait_healthz(port)["status"] == "ok"
    finally:
        stop_process(process)
    assert wait_until(lambda: not port_listening(port), timeout=5.0)


def test_gateway_key_file_enforces_header_on_member_routes(
    declaration_path, port_env, tmp_path, monkeypatch
):
    key_file = tmp_path / "gateway-key"
    key_file.write_text("secret-gateway-token-123\n", encoding="utf-8")
    monkeypatch.setenv("AIH_GATEWAY_KEY_FILE", str(key_file))
    client = TestClient(create_app(declaration_path))
    assert client.get(contract.HEALTH_PATH).status_code == 200
    assert client.get("/").status_code == 403
    assert client.get("/", headers={"X-Aih-Gateway": "wrong"}).status_code == 403
    assert (
        client.get("/", headers={"X-Aih-Gateway": "secret-gateway-token-123"}).status_code
        == 200
    )


def test_gateway_key_file_keeps_healthz_open_under_root_path(
    declaration_path, port_env, tmp_path, monkeypatch
):
    key_file = tmp_path / "gateway-key"
    key_file.write_text("secret-gateway-token-123\n", encoding="utf-8")
    monkeypatch.setenv("AIH_GATEWAY_KEY_FILE", str(key_file))
    client = TestClient(create_app(declaration_path), root_path="/app")
    assert client.get(contract.HEALTH_PATH).status_code == 200
    assert client.get("/").status_code == 403


def test_given_open_live_stream_when_member_receives_sigterm_then_it_exits_within_limit(
    tmp_path,
):
    import signal
    import time
    import urllib.request

    declaration = write_declaration(tmp_path / "app")
    port = free_port()
    env = {
        **os.environ,
        "FIXTURE_DECLARATION": str(declaration),
        "FIXTURE_LIVE": "1",
        contract.PORT_ENV: str(port),
        contract.STATE_DIR_ENV: str(tmp_path / "state"),
        contract.REVISION_ENV: "rev-1",
    }
    process = managed_spawn(  # fleet-testkit: allow process boundary is the subject: verifies real uvicorn graceful shutdown with an open SSE stream
        [sys.executable, str(TESTS / "fixture_app.py")],
        env=env,
        capture_output=True,
    )
    stream = None
    try:
        assert wait_healthz(port)["status"] == "ok"
        stream = urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/events", timeout=5
        )
        first_line = stream.readline()
        assert first_line.startswith(b"event:")
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=10)
        elapsed = time.monotonic() - started
        assert process.returncode in {0, -signal.SIGTERM}
        assert elapsed < 10.0
    finally:
        if stream is not None:
            stream.close()
        stop_process(process)
    assert wait_until(lambda: not port_listening(port), timeout=5.0)
