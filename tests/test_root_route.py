from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from localapi_stub import WEB_KEY, LocalAPIStub, config_with
from tailnet_app_kit import check, contract
from tailnet_app_kit.declaration import BindingError, load_binding
from tailnet_app_kit_test_helpers import (
    EXAMPLE_DECLARATION,
    binding_text,
    run_cli,
    write_declaration,
)

SHELL = contract.SHELL_APP
SHELL_PORT = 8501
MEMBERS = {
    "/beads": "http://127.0.0.1:4810",
    "/fleet-ops": "http://127.0.0.1:8520",
}
SHELL_DECLARATION = (
    EXAMPLE_DECLARATION.replace('id = "fleet-ops"', f'id = "{SHELL}"')
    .replace('title = "Fleet operations"', 'title = "App portal"')
    .replace('short_name = "Fleet ops"', 'short_name = "Portal"')
    .replace('dependencies = ["pr-cache"]', "dependencies = []")
    .replace('"fleet-ops", "serve"', '"app-shell", "serve"')
)


def _binding(tmp_path: Path, *, app: str = SHELL, root: bool = True) -> Path:
    path = tmp_path / "web-apps.toml"
    repo = tmp_path / "repo"
    write_declaration(repo, SHELL_DECLARATION if app == SHELL else EXAMPLE_DECLARATION)
    path.write_text(
        binding_text(
            state_root=tmp_path / "state",
            repo_path=repo,
            port=SHELL_PORT if app == SHELL else 8520,
            app=app,
            extra_keys="root = true" if root else "",
        )
    )
    return path


def _serve(stub: LocalAPIStub, binding: Path, action: str = "apply", app: str = SHELL):
    return run_cli(
        "serve",
        action,
        "--app",
        app,
        "--binding",
        str(binding),
        "--machine",
        "example-host",
        "--socket",
        stub.socket_path,
    )


@pytest.fixture
def stub():
    server = LocalAPIStub(config_with(MEMBERS)).start()
    yield server
    server.stop()


def _handlers(stub: LocalAPIStub) -> dict:
    return stub.config["Web"][WEB_KEY]["Handlers"]


def test_given_the_shell_row_marked_root_when_applied_then_it_writes_the_root_route_and_leaves_members(
    stub, tmp_path
):
    result = _serve(stub, _binding(tmp_path))
    assert result.returncode == 0, result.stderr
    assert _handlers(stub) == {
        "/": {"Proxy": f"http://127.0.0.1:{SHELL_PORT}"},
        **{path: {"Proxy": proxy} for path, proxy in MEMBERS.items()},
    }
    assert len([r for r in stub.requests if r[0] == "POST"]) == 1


def test_given_the_root_route_already_on_the_shell_when_applied_then_nothing_changes(
    tmp_path,
):
    stub = LocalAPIStub(
        config_with({"/": f"http://127.0.0.1:{SHELL_PORT}", **MEMBERS})
    ).start()
    try:
        result = _serve(stub, _binding(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "already maps" in result.stdout
        assert [r for r in stub.requests if r[0] == "POST"] == []
    finally:
        stub.stop()


def test_given_the_root_route_on_another_upstream_when_applied_then_exit_3_changes_nothing(
    tmp_path,
):
    stub = LocalAPIStub(config_with({"/": "http://127.0.0.1:9999", **MEMBERS})).start()
    try:
        before = stub.canonical()
        result = _serve(stub, _binding(tmp_path))
        assert result.returncode == 3
        assert "http://127.0.0.1:9999" in result.stderr
        assert stub.canonical() == before
    finally:
        stub.stop()


def test_given_the_shell_root_route_when_removed_then_only_the_root_route_goes(
    tmp_path,
):
    stub = LocalAPIStub(
        config_with({"/": f"http://127.0.0.1:{SHELL_PORT}", **MEMBERS})
    ).start()
    try:
        result = _serve(stub, _binding(tmp_path), "remove")
        assert result.returncode == 0, result.stderr
        assert _handlers(stub) == {
            path: {"Proxy": proxy} for path, proxy in MEMBERS.items()
        }
    finally:
        stub.stop()


@pytest.mark.parametrize("action", ["apply", "remove"])
def test_given_a_member_row_marked_root_when_served_then_validation_refuses_it_and_nothing_is_posted(
    stub, tmp_path, action
):
    before = stub.canonical()
    result = _serve(stub, _binding(tmp_path, app="fleet-ops"), action, app="fleet-ops")
    assert result.returncode == 2
    assert "'fleet-ops'" in result.stderr
    assert "root" in result.stderr
    assert SHELL in result.stderr
    assert stub.requests == []
    assert stub.canonical() == before


def test_given_a_root_value_that_is_not_a_boolean_when_loaded_then_validation_refuses_it(
    tmp_path,
):
    path = _binding(tmp_path, root=False)
    path.write_text(
        path.read_text().replace("alert_command", 'root = "yes"\nalert_command')
    )
    result = run_cli(
        "serve",
        "apply",
        "--app",
        SHELL,
        "--binding",
        str(path),
        "--machine",
        "example-host",
    )
    assert result.returncode == 2
    assert "root must be true or false" in result.stderr


def test_given_the_shell_row_marked_root_when_generated_then_it_writes_no_registry_row(
    tmp_path,
):
    out = tmp_path / "out"
    result = run_cli(
        "generate",
        "--declaration",
        str(tmp_path / "repo" / "webapp.toml"),
        "--binding",
        str(_binding(tmp_path)),
        "--machine",
        "example-host",
        "--out",
        str(out),
        "--kit-command",
        f"{sys.executable} -m tailnet_app_kit",
        "--user",
        os.environ.get("USER", "user"),
    )
    assert result.returncode == 0, result.stderr
    assert (out / f"{SHELL}.service").is_file()
    assert not (out / "registry-row.json").exists()


@pytest.mark.parametrize(
    ("handlers", "passed"),
    [
        ({"/": f"http://127.0.0.1:{SHELL_PORT}", **MEMBERS}, True),
        ({f"/{SHELL}": f"http://127.0.0.1:{SHELL_PORT}", **MEMBERS}, False),
    ],
)
def test_given_the_shell_row_marked_root_when_host_wa2_runs_then_it_judges_the_root_route(
    tmp_path, handlers, passed
):
    stub = LocalAPIStub(config_with(handlers)).start()
    try:
        target = check.load_host_target(
            load_binding(_binding(tmp_path)),
            SHELL,
            "example-host",
            stub.socket_path,
            tmp_path / "systemd",
            "tailnet-app-kit",
            "user",
        )
        result = check.HOST_CHECKS["WA-2"](target)
        assert (result["result"] == "pass") is passed, result
    finally:
        stub.stop()


GATEWAY_PORT = 8098
OTHER_LISTENERS = {
    f"{WEB_KEY.rsplit(':', 1)[0]}:8095": {
        "Handlers": {"/": {"Proxy": f"http://127.0.0.1:{GATEWAY_PORT}"}}
    },
    f"{WEB_KEY.rsplit(':', 1)[0]}:8446": {
        "Handlers": {"/": {"Proxy": "http://127.0.0.1:13773"}}
    },
}


def _fronted(tmp_path: Path) -> Path:
    path = _binding(tmp_path)
    path.write_text(
        path.read_text().replace(
            "root = true", f"root = true\nfront_port = {GATEWAY_PORT}"
        )
    )
    return path


def _with_other_listeners(handlers: dict[str, str]) -> dict:
    config = config_with(handlers)
    config["Web"] = {**OTHER_LISTENERS, **config["Web"]}
    return config


def _host(tmp_path: Path, stub: LocalAPIStub, binding: Path):
    return check.load_host_target(
        load_binding(binding),
        SHELL,
        "example-host",
        stub.socket_path,
        tmp_path / "systemd",
        "tailnet-app-kit",
        "user",
    )


def test_given_a_gateway_before_the_shell_when_applied_then_the_root_route_maps_to_the_gateway(
    tmp_path,
):
    stub = LocalAPIStub(_with_other_listeners(MEMBERS)).start()
    try:
        binding = _fronted(tmp_path)
        assert _serve(stub, binding).returncode == 0
        assert _handlers(stub)["/"] == {"Proxy": f"http://127.0.0.1:{GATEWAY_PORT}"}
        again = _serve(stub, binding)
        assert "already maps" in again.stdout
        assert len([r for r in stub.requests if r[0] == "POST"]) == 1
    finally:
        stub.stop()


@pytest.mark.parametrize("action", ["apply", "remove"])
def test_given_a_root_on_other_listeners_when_the_shell_route_changes_then_they_stay(
    tmp_path, action
):
    members = (
        MEMBERS
        if action == "apply"
        else {"/": f"http://127.0.0.1:{SHELL_PORT}", **MEMBERS}
    )
    stub = LocalAPIStub(_with_other_listeners(members)).start()
    try:
        result = _serve(stub, _binding(tmp_path), action)
        assert result.returncode == 0, result.stderr
        assert ("/" in _handlers(stub)) is (action == "apply")
        web = stub.config["Web"]
        assert {key: web.get(key) for key in OTHER_LISTENERS} == OTHER_LISTENERS
    finally:
        stub.stop()


@pytest.mark.parametrize(
    ("root_port", "extra", "passed"),
    [
        (GATEWAY_PORT, {}, True),
        (SHELL_PORT, {}, False),
        (GATEWAY_PORT, {"/open": f"http://127.0.0.1:{SHELL_PORT}"}, False),
    ],
    ids=["through-the-gateway", "around-the-gateway", "second-direct-route"],
)
def test_given_a_gateway_before_the_shell_when_host_wa2_runs_then_only_the_gateway_passes(
    tmp_path, root_port, extra, passed
):
    stub = LocalAPIStub(
        _with_other_listeners(
            {"/": f"http://127.0.0.1:{root_port}", **extra, **MEMBERS}
        )
    ).start()
    try:
        found = check._host_wa2(_host(tmp_path, stub, _fronted(tmp_path)))
        assert (found["result"] == "pass") is passed, found
    finally:
        stub.stop()


@pytest.mark.parametrize(
    ("keys", "problem"),
    [
        ("front_port = 8098", "only the row that sets root"),
        ("root = true\nfront_port = 80", "front_port must be"),
        (f"root = true\nfront_port = {SHELL_PORT}", "front_port must be"),
        ("root = true\nfront_port = true", "front_port must be"),
    ],
)
def test_given_a_wrong_front_port_when_loaded_then_validation_refuses_it(
    tmp_path, keys, problem
):
    path = _binding(tmp_path, root=False)
    path.write_text(path.read_text().replace("alert_command", f"{keys}\nalert_command"))
    with pytest.raises(BindingError, match=problem):
        load_binding(path)


@pytest.mark.parametrize(
    ("handlers", "wa2_passed"),
    [
        ({"/": f"http://127.0.0.1:{GATEWAY_PORT}"}, True),
        ({"/": f"http://127.0.0.1:{GATEWAY_PORT}", f"/{SHELL}": f"http://127.0.0.1:{SHELL_PORT}"}, False),
        ({"/": f"http://127.0.0.1:{GATEWAY_PORT}", "/alias": f"http://127.0.0.1:{SHELL_PORT}"}, False),
        ({}, False),
    ],
    ids=["gateway-only", "direct-app-path-fails", "direct-port-alias-fails", "no-root-gateway-fails"],
)
def test_given_non_root_app_when_host_wa2_runs_then_direct_serve_path_fails(
    tmp_path, handlers, wa2_passed
):
    stub = LocalAPIStub(config_with(handlers)).start()
    try:
        target = check.load_host_target(
            load_binding(_binding(tmp_path, root=False)),
            SHELL,
            "example-host",
            stub.socket_path,
            tmp_path / "systemd",
            "tailnet-app-kit",
            "user",
        )
        result = check.HOST_CHECKS["WA-2"](target)
        assert (result["result"] == "pass") is wa2_passed, result
    finally:
        stub.stop()
