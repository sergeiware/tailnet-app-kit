from __future__ import annotations

import fcntl
import json
import os
import sys
from pathlib import Path

import pytest

from localapi_stub import WEB_KEY, LocalAPIStub, config_with
from tailnet_app_kit_test_helpers import (
    binding_text,
    managed_spawn,
    run_cli,
    stop_process,
)

SHELL_AND_TWO = {
    "/": "http://127.0.0.1:8501",
    "/beads": "http://127.0.0.1:4810",
    "/jobs": "http://127.0.0.1:8081",
}
SECOND_APP = '[[app]]\napp = "board"\nport = 8530\nmachines = ["example-host"]\nrepo_path = "/srv/user/src/board"\nalert_command = "/srv/user/bin/alert"\n'


@pytest.fixture
def stub():
    server = LocalAPIStub(config_with(SHELL_AND_TWO)).start()
    yield server
    server.stop()


@pytest.fixture
def binding(tmp_path: Path) -> Path:
    path = tmp_path / "web-apps.toml"
    path.write_text(
        binding_text(
            state_root=tmp_path / "state",
            repo_path="/srv/user/src/fleet-ops",
            extra_rows=SECOND_APP,
        )
    )
    return path


def serve(
    stub: LocalAPIStub,
    binding: Path,
    action: str = "apply",
    app: str = "fleet-ops",
    *extra: str,
    allow_direct_serve: bool = True,
):
    direct_flag = (
        ("--allow-direct-serve",) if action == "apply" and allow_direct_serve else ()
    )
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
        *direct_flag,
        *extra,
    )


def _others(config: dict, path: str) -> dict:
    return {p: h for p, h in config["Web"][WEB_KEY]["Handlers"].items() if p != path}


def test_non_root_serve_apply_is_refused_by_default_without_writing(stub, binding):
    before = json.loads(stub.canonical())
    result = serve(stub, binding, "apply", "fleet-ops", allow_direct_serve=False)
    assert result.returncode == 3
    assert "sign-in gateway" in result.stderr
    assert stub.config == before
    assert stub.posts == 0


def test_given_two_apps_and_the_shell_when_applied_then_one_conditional_post_adds_only_the_path(
    stub, binding
):
    before = json.loads(stub.canonical())
    result = serve(stub, binding)
    assert result.returncode == 0, result.stderr
    posts = [r for r in stub.requests if r[0] == "POST"]
    assert len(posts) == 1
    assert posts[0][2] != ""
    assert stub.config["Web"][WEB_KEY]["Handlers"]["/fleet-ops"] == {
        "Proxy": "http://127.0.0.1:8520"
    }
    assert json.dumps(_others(stub.config, "/fleet-ops"), sort_keys=True) == json.dumps(
        _others(before, "/fleet-ops"), sort_keys=True
    )
    snapshot = json.loads(
        (binding.parent / "state" / "fleet-ops" / "serve-before.json").read_text()
    )
    assert snapshot["config"] == before


def test_given_an_applied_path_when_applied_again_then_nothing_changes(stub, binding):
    assert serve(stub, binding).returncode == 0
    canonical = stub.canonical()
    second = serve(stub, binding)
    assert second.returncode == 0
    assert "nothing was changed" in second.stdout
    assert stub.canonical() == canonical
    assert stub.posts == 1


def test_given_an_empty_config_when_applied_then_the_web_key_comes_from_status(
    tmp_path, binding
):
    server = LocalAPIStub({}).start()
    try:
        assert serve(server, binding).returncode == 0
        assert server.config == config_with({"/fleet-ops": "http://127.0.0.1:8520"})
    finally:
        server.stop()


def test_given_the_path_on_another_upstream_when_applied_then_exit_3_names_both(
    binding,
):
    server = LocalAPIStub(
        config_with({**SHELL_AND_TWO, "/fleet-ops": "http://127.0.0.1:9999"})
    ).start()
    try:
        canonical = server.canonical()
        result = serve(server, binding)
        assert result.returncode == 3
        assert result.stderr == (
            "serve apply: /fleet-ops maps to 'http://127.0.0.1:9999', not"
            " http://127.0.0.1:8520; nothing was changed\n"
        )
        assert server.canonical() == canonical
        assert server.posts == 0
    finally:
        server.stop()


@pytest.mark.parametrize("proxy", ["http://127.0.0.1:8520", "127.0.0.1:8520"])
def test_given_another_path_on_the_port_when_applied_then_exit_3_names_it(
    binding, proxy
):
    server = LocalAPIStub(config_with({**SHELL_AND_TWO, "/other": proxy})).start()
    try:
        result = serve(server, binding)
        assert result.returncode == 3
        assert result.stderr == (
            f"serve apply: {WEB_KEY}/other maps to port 8520, which /fleet-ops needs"
            " for http://127.0.0.1:8520; nothing was changed\n"
        )
        assert server.posts == 0
    finally:
        server.stop()


def test_given_a_stale_read_after_post_when_applied_then_it_undoes_and_exits_6(
    stub, binding
):
    before = stub.canonical()
    stub.stale_gets = 1
    result = serve(stub, binding)
    assert result.returncode == 6
    assert result.stderr == (
        "serve apply: step 5: the post-apply read does not show the mapping for"
        " /fleet-ops; undid /fleet-ops\n"
    )
    assert stub.canonical() == before
    assert stub.posts == 2


def test_given_a_failed_write_when_applied_then_it_undoes_and_exits_6(stub, binding):
    before = stub.canonical()
    stub.fail_posts = {1}
    result = serve(stub, binding)
    assert result.returncode == 6
    assert "step 4" in result.stderr and "500" in result.stderr
    assert stub.canonical() == before


def test_given_an_outside_write_after_the_snapshot_when_applied_then_412_exits_5_and_it_remains(
    stub, binding
):
    def outside(server: LocalAPIStub) -> None:
        server.config["Web"][WEB_KEY]["Handlers"]["/outside"] = {
            "Proxy": "http://127.0.0.1:7000"
        }

    stub.after_first_get = outside
    result = serve(stub, binding)
    assert result.returncode == 5
    assert result.stderr == (
        "serve apply: step 4: the Serve config changed since the snapshot (412);"
        " nothing was written\n"
    )
    handlers = stub.config["Web"][WEB_KEY]["Handlers"]
    assert handlers["/outside"] == {"Proxy": "http://127.0.0.1:7000"}
    assert "/fleet-ops" not in handlers


def test_given_another_handler_changed_after_the_post_when_applied_then_it_undoes_its_own_and_exits_5(
    stub, binding
):
    def outside(server: LocalAPIStub) -> None:
        server.config["Web"][WEB_KEY]["Handlers"]["/beads"] = {
            "Proxy": "http://127.0.0.1:4811"
        }
        server.config["Web"][WEB_KEY]["Handlers"]["/jobs"] = {
            "Proxy": "http://127.0.0.1:8082"
        }

    stub.after_post = lambda server: (
        outside(server),
        setattr(server, "after_post", None),
    )
    result = serve(stub, binding)
    assert result.returncode == 5
    assert (
        f"step 7: handler {WEB_KEY}/beads, {WEB_KEY}/jobs changed outside this command"
        " and was left as found" in result.stderr
    )
    handlers = stub.config["Web"][WEB_KEY]["Handlers"]
    assert handlers["/beads"] == {"Proxy": "http://127.0.0.1:4811"}
    assert "/fleet-ops" not in handlers


def test_given_a_failing_undo_when_applied_then_exit_7_keeps_both_recovery_files(
    stub, binding
):
    stub.stale_gets = 1
    stub.fail_posts = {2}
    result = serve(stub, binding)
    assert result.returncode == 7
    assert result.stderr.startswith(
        "serve apply: step 5: the post-apply read does not show the mapping for"
        " /fleet-ops; undo POST answered 500; recover from "
    )
    state = binding.parent / "state" / "fleet-ops"
    assert str(state / "serve-before.json") in result.stderr
    assert str(state / "serve-after.json") in result.stderr
    assert (state / "serve-before.json").exists()
    assert json.loads((state / "serve-after.json").read_text()) == {
        "etag": stub.etag,
        "config": stub.config,
    }


def test_given_a_missing_socket_when_applied_then_exit_8_names_it(tmp_path, binding):
    socket_path = tmp_path / "absent.sock"
    result = run_cli(
        "serve",
        "apply",
        "--app",
        "fleet-ops",
        "--binding",
        str(binding),
        "--machine",
        "example-host",
        "--socket",
        str(socket_path),
        "--allow-direct-serve",
    )
    assert result.returncode == 8
    assert f"LocalAPI socket {socket_path} does not exist" in result.stderr


def test_given_an_unwritable_socket_when_applied_then_exit_8_names_it(stub, binding):
    if os.geteuid() == 0:
        pytest.skip("root can write any socket")
    os.chmod(stub.socket_path, 0o400)
    result = serve(stub, binding)
    assert result.returncode == 8
    assert (
        f"LocalAPI socket {stub.socket_path} is not writable by this account"
        in result.stderr
    )
    assert stub.requests == []


def test_given_the_host_lock_held_when_applied_then_exit_4_changes_nothing(
    stub, binding
):
    lock = binding.parent / "state" / "serve.lock"
    lock.parent.mkdir(parents=True)
    with open(lock, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        result = serve(stub, binding, "apply", "fleet-ops", "--lock-timeout", "0.5")
    assert result.returncode == 4
    assert str(lock) in result.stderr
    assert stub.requests == []


def test_given_two_applies_for_different_apps_together_when_run_then_both_routes_end_present(
    stub, binding
):
    stub.get_delay = 0.3
    before = json.loads(stub.canonical())
    command = [
        sys.executable,
        "-m",
        "tailnet_app_kit",
        "serve",
        "apply",
        "--allow-direct-serve",
        "--binding",
        str(binding),
        "--machine",
        "example-host",
        "--socket",
        stub.socket_path,
        "--app",
    ]
    first = managed_spawn([*command, "fleet-ops"], capture_output=True)
    second = managed_spawn([*command, "board"], capture_output=True)
    try:
        outputs = [first.communicate(timeout=120), second.communicate(timeout=120)]
    finally:
        stop_process(first)
        stop_process(second)
    assert (first.returncode, second.returncode) == (0, 0), outputs
    handlers = stub.config["Web"][WEB_KEY]["Handlers"]
    assert handlers["/fleet-ops"] == {"Proxy": "http://127.0.0.1:8520"}
    assert handlers["/board"] == {"Proxy": "http://127.0.0.1:8530"}
    for path, handler in before["Web"][WEB_KEY]["Handlers"].items():
        assert handlers[path] == handler
    assert (binding.parent / "state" / "serve.lock").exists()
    assert not (binding.parent / "state" / "fleet-ops" / "serve.lock").exists()


def test_given_a_row_with_state_dir_when_applied_then_validation_refuses_naming_the_row(
    stub, tmp_path
):
    path = tmp_path / "web-apps.toml"
    path.write_text(
        binding_text(
            state_root=tmp_path / "state",
            repo_path="/srv/user/src/fleet-ops",
            extra_keys='state_dir = "/srv/user/own"',
        )
    )
    result = serve(stub, path)
    assert result.returncode == 2
    assert "'fleet-ops' sets state_dir" in result.stderr
    assert stub.requests == []


def test_given_an_absent_path_when_removed_then_exit_0_and_nothing_changes(
    stub, binding
):
    canonical = stub.canonical()
    result = serve(stub, binding, "remove")
    assert result.returncode == 0
    assert (
        result.stdout == "serve remove: /fleet-ops is not mapped; nothing was changed\n"
    )
    assert stub.canonical() == canonical
    assert stub.posts == 0


def test_given_an_applied_path_when_removed_then_only_it_goes(stub, binding):
    before = json.loads(stub.canonical())
    assert serve(stub, binding).returncode == 0
    result = serve(stub, binding, "remove")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "serve remove: /fleet-ops -> removed\n"
    assert stub.config == before


def test_given_the_path_on_another_upstream_when_removed_then_exit_3_changes_nothing(
    binding,
):
    server = LocalAPIStub(
        config_with({**SHELL_AND_TWO, "/fleet-ops": "http://127.0.0.1:9999"})
    ).start()
    try:
        canonical = server.canonical()
        result = serve(server, binding, "remove")
        assert result.returncode == 3
        assert result.stderr == (
            "serve remove: /fleet-ops maps to 'http://127.0.0.1:9999', not"
            " http://127.0.0.1:8520; nothing was changed\n"
        )
        assert server.canonical() == canonical
    finally:
        server.stop()


def test_given_a_post_remove_read_still_showing_the_path_when_removed_then_exit_6_names_it(
    stub, binding
):
    assert serve(stub, binding).returncode == 0
    stub.stale_gets = 1
    result = serve(stub, binding, "remove")
    assert result.returncode == 6
    assert result.stderr == (
        "serve remove: step 5: the post-remove read still shows /fleet-ops; undid /fleet-ops\n"
    )
    assert stub.config["Web"][WEB_KEY]["Handlers"]["/fleet-ops"] == {
        "Proxy": "http://127.0.0.1:8520"
    }


def test_given_an_outside_write_before_remove_when_removed_then_412_exits_5(
    stub, binding
):
    assert serve(stub, binding).returncode == 0
    stub._gets = 0
    stub.after_first_get = lambda server: server.config["Web"][WEB_KEY][
        "Handlers"
    ].update({"/outside": {"Proxy": "http://127.0.0.1:7000"}})
    result = serve(stub, binding, "remove")
    assert result.returncode == 5
    assert "/fleet-ops" in stub.config["Web"][WEB_KEY]["Handlers"]


def test_given_a_failed_read_after_the_post_when_applied_then_it_undoes_and_exits_6(
    stub, binding
):
    before = stub.canonical()
    stub.fail_gets = {2}
    result = serve(stub, binding)
    assert result.returncode == 6
    assert result.stderr == (
        "serve apply: post-apply read failed: GET /localapi/v0/serve-config answered 500;"
        " undid /fleet-ops\n"
    )
    assert stub.canonical() == before
    state = binding.parent / "state" / "fleet-ops"
    assert json.loads((state / "serve-after.json").read_text()) == {
        "etag": stub.etag,
        "config": stub.config,
    }


def test_given_an_applied_path_when_applied_then_the_after_file_holds_the_read_back_config(
    stub, binding
):
    before, etag = json.loads(stub.canonical()), stub.etag
    result = serve(stub, binding)
    assert result.returncode == 0
    assert result.stdout == "serve apply: /fleet-ops -> http://127.0.0.1:8520\n"
    state = binding.parent / "state" / "fleet-ops"
    assert (state / "serve-before.json").read_text() == (
        json.dumps({"etag": etag, "config": before}, indent=2, sort_keys=True) + "\n"
    )
    assert json.loads((state / "serve-after.json").read_text()) == {
        "etag": stub.etag,
        "config": stub.config,
    }


@pytest.mark.parametrize(
    ("reply", "named"),
    [
        ((500, {}), "answered 500"),
        ((200, {"Self": {}}), "named no DNSName"),
        ((200, {}), "named no DNSName"),
    ],
)
def test_given_an_empty_config_and_a_bad_status_when_applied_then_exit_8_names_it(
    binding, reply, named
):
    server = LocalAPIStub({}).start()
    server.status_reply = reply
    try:
        result = serve(server, binding)
        assert result.returncode == 8
        assert result.stderr == (
            f"serve apply: GET /localapi/v0/status {named}; nothing was changed\n"
        )
        assert server.posts == 0
    finally:
        server.stop()


def test_given_a_post_dropped_without_a_reply_when_applied_then_it_undoes_and_exits_6(
    stub, binding
):
    before = stub.canonical()
    stub.drop_posts = {1}
    result = serve(stub, binding)
    assert result.returncode == 6
    assert result.stderr.startswith(
        f"serve apply: step 4: the post-apply write failed: LocalAPI socket {stub.socket_path}: "
    )
    assert result.stderr.endswith("; undid /fleet-ops\n")
    assert stub.canonical() == before


def test_given_a_handler_added_after_the_post_when_applied_then_it_undoes_its_own_and_exits_5(
    stub, binding
):
    def outside(server: LocalAPIStub) -> None:
        server.config["Web"][WEB_KEY]["Handlers"]["/added"] = {
            "Proxy": "http://127.0.0.1:7001"
        }
        server.after_post = None

    stub.after_post = outside
    result = serve(stub, binding)
    assert result.returncode == 5
    assert f"step 7: handler {WEB_KEY}/added changed outside" in result.stderr
    handlers = stub.config["Web"][WEB_KEY]["Handlers"]
    assert handlers["/added"] == {"Proxy": "http://127.0.0.1:7001"}
    assert "/fleet-ops" not in handlers


def test_given_a_failing_read_during_the_undo_when_applied_then_exit_7_names_both_steps(
    stub, binding
):
    stub.stale_gets = 1
    stub.fail_gets = {3}
    result = serve(stub, binding)
    assert result.returncode == 7
    assert result.stderr.startswith(
        "serve apply: step 5: the post-apply read does not show the mapping for"
        " /fleet-ops; undo failed: GET /localapi/v0/serve-config answered 500;"
        " recover from "
    )


def test_given_a_config_served_under_another_name_when_applied_then_the_route_joins_that_web_key(
    binding,
):
    other = "other-host.tailnet.example:443"
    server = LocalAPIStub(
        {
            "TCP": {"443": {"HTTPS": True}},
            "Web": {other: {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8501"}}}},
        }
    ).start()
    try:
        assert serve(server, binding).returncode == 0
        assert server.config["Web"] == {
            other: {
                "Handlers": {
                    "/": {"Proxy": "http://127.0.0.1:8501"},
                    "/fleet-ops": {"Proxy": "http://127.0.0.1:8520"},
                }
            }
        }
    finally:
        server.stop()


def test_given_the_only_route_when_removed_then_no_web_table_remains(binding):
    server = LocalAPIStub(config_with({"/fleet-ops": "http://127.0.0.1:8520"})).start()
    try:
        result = serve(server, binding, "remove")
        assert result.returncode == 0, result.stderr
        assert server.config == {"TCP": {"443": {"HTTPS": True}}}
    finally:
        server.stop()
