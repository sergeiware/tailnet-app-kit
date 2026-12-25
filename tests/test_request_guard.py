"""A hostile web page can neither read a member app nor write to it (AIH-oyybl7)."""

from __future__ import annotations

import http.client
import os
import sys
from pathlib import Path

import pytest
from fastapi import WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from fixture_app import create_app
from localapi_stub import LocalAPIStub
from tailnet_app_kit import contract, serve
from tailnet_app_kit_test_helpers import (
    TESTS,
    free_port,
    managed_spawn,
    stop_process,
    wait_healthz,
)

LOOPBACK = "127.0.0.1:8520"
MACHINE = "example-host.tailnet.example"


@pytest.fixture
def tailscaled(monkeypatch):
    server = LocalAPIStub().start()
    monkeypatch.setattr(serve, "DEFAULT_SOCKET", server.socket_path)
    yield server
    server.stop()


@pytest.fixture
def make_client(declaration_path, monkeypatch, tmp_path, tailscaled):
    monkeypatch.setenv(contract.PORT_ENV, "8520")
    monkeypatch.setenv(contract.STATE_DIR_ENV, str(tmp_path / "state"))

    def make() -> TestClient:
        app = create_app(declaration_path)

        @app.post("/write")
        def write() -> dict[str, bool]:
            return {"written": True}

        @app.websocket("/socket")
        async def talk(websocket: WebSocket) -> None:
            await websocket.accept()
            await websocket.send_text("open")
            await websocket.close()

        return TestClient(app, base_url=f"http://{LOOPBACK}")

    return make


@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        "evil.example:8520",
        "localhost.evil.example",
        f"{MACHINE}.evil.example",
        "other-host.tailnet.example",
        "[::1",
    ],
)
def test_given_a_rebound_name_when_a_page_reads_the_app_then_it_is_refused(
    host, make_client
):
    response = make_client().get("/", headers={"Host": host})
    assert response.status_code == 403
    assert "fixture app" not in response.text
    assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize(
    "host",
    [
        LOOPBACK,
        "localhost:8520",
        "[::1]:8520",
        MACHINE,
        f"{MACHINE.upper()}.:8444",
        "example-host:8095",
        "100.64.0.1:8520",
    ],
)
def test_given_a_name_of_this_machine_when_the_app_is_read_then_it_answers(
    host, make_client
):
    assert make_client().get("/", headers={"Host": host}).status_code == 200


def test_given_tailscaled_starts_after_the_app_when_the_gateway_asks_again_then_it_answers(
    make_client, monkeypatch, tailscaled
):
    monkeypatch.setattr("tailnet_app_kit.request_guard.LOOKUP_INTERVAL_SECONDS", 0)
    client = make_client()
    monkeypatch.setattr(serve, "DEFAULT_SOCKET", "/nonexistent/tailscaled.sock")
    assert client.get("/", headers={"Host": MACHINE}).status_code == 403
    monkeypatch.setattr(serve, "DEFAULT_SOCKET", tailscaled.socket_path)
    assert client.get("/", headers={"Host": MACHINE}).status_code == 200


def test_given_a_name_in_the_environment_when_it_is_used_then_reads_and_writes_answer(
    make_client, monkeypatch
):
    monkeypatch.setenv(
        "TAILNET_APP_ALLOWED_HOSTS", "apps.public.example, other.example"
    )
    client = make_client()
    assert client.get("/", headers={"Host": "apps.public.example"}).status_code == 200
    headers = {"Host": MACHINE, "Origin": "https://apps.public.example"}
    assert client.post("/write", headers=headers).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        {"Origin": "null"},
        {"Origin": "http://203.0.113.9"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
def test_given_another_site_when_it_writes_then_it_is_refused(headers, make_client):
    client = make_client()
    assert client.post("/write", headers=headers).status_code == 403
    assert client.get("/", headers=headers).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": f"http://{LOOPBACK}"},
        {"Origin": "http://localhost:5173"},
        {"Host": MACHINE, "Origin": f"https://{MACHINE}"},
        {"Host": "100.64.0.1:8520", "Origin": "http://100.64.0.1:8520"},
        # The sign-in gateway rewrites Host and leaves the public Origin.
        {
            "Host": MACHINE,
            "Origin": "https://apps.public.example",
            "Sec-Fetch-Site": "same-origin",
        },
        {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
    ],
)
def test_given_the_app_itself_or_a_program_when_it_writes_then_it_answers(
    headers, make_client
):
    assert make_client().post("/write", headers=headers).status_code == 200


def test_given_another_site_when_it_opens_a_websocket_then_only_the_app_itself_may(
    make_client,
):
    client = make_client()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            f"ws://{LOOPBACK}/socket", headers={"Origin": "https://evil.example"}
        ):
            pass
    with client.websocket_connect(
        f"ws://{LOOPBACK}/socket", headers={"Origin": f"http://{LOOPBACK}"}
    ) as socket:
        assert socket.receive_text() == "open"


def test_given_a_running_app_when_a_rebound_name_reaches_its_port_then_it_is_refused(
    declaration_path: Path, tmp_path: Path
):
    port = free_port()
    process = managed_spawn(  # fleet-testkit: allow process boundary is the subject: the guard reads the socket address the real server reports
        [sys.executable, str(TESTS / "fixture_app.py")],
        env={
            **os.environ,
            "FIXTURE_DECLARATION": str(declaration_path),
            contract.PORT_ENV: str(port),
            contract.STATE_DIR_ENV: str(tmp_path / "state"),
        },
        capture_output=True,
    )

    def status(host: str) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        try:
            connection.request("GET", "/", headers={"Host": host})
            return connection.getresponse().status
        finally:
            connection.close()

    try:
        assert wait_healthz(port)["status"] == "ok"
        assert status(f"127.0.0.1:{port}") == 200
        assert status(f"evil.example:{port}") == 403
    finally:
        stop_process(process)
