from __future__ import annotations

import pytest

from tailnet_app_kit_test_helpers import binding_text, example_declaration_data
from tailnet_app_kit.declaration import (
    BindingError,
    DeclarationError,
    check_against_binding,
    load_binding,
    validate_declaration,
)

NEGATIVE_VECTORS = [
    ("id", "Fleet"),
    ("id", "fleet/ops"),
    *[
        (key, value)
        for key in ("title", "short_name")
        for value in (
            "/" + "home/x/app",
            "app.example." + "ts.net",
            "10.0.0.1",
            "https://x",
            "user@host",
            "$HOME",
        )
    ],
    ("health", "/health"),
    ("health", "/healthz/"),
    ("dependencies", ["a/b"]),
    ("dependencies", ["http://x"]),
    *[("start", ["uv", value]) for value in ("/usr/bin/x", "~/x", "$X", "a;b")],
    ("theme_color", "red"),
    ("background_color", "red"),
    ("health_failures_before_restart", 0),
    ("health_failures_before_restart", 11),
    ("poll_interval_seconds", 4),
    ("poll_interval_seconds", 3601),
    ("max_backoff_seconds", 4),
    ("max_backoff_seconds", 3601),
]


def test_given_the_standards_example_declaration_when_validated_then_it_passes():
    parsed = validate_declaration(example_declaration_data())
    assert parsed.id == "fleet-ops"
    assert parsed.start == ("uv", "run", "fleet-ops", "serve")


@pytest.mark.parametrize(("key", "value"), NEGATIVE_VECTORS)
def test_given_a_negative_vector_when_validated_then_it_fails_naming_the_field(
    key, value
):
    with pytest.raises(DeclarationError) as raised:
        validate_declaration({**example_declaration_data(), key: value})
    assert raised.value.key == key


@pytest.mark.parametrize("key", ["port", "working_directory", "state_dir"])
def test_given_a_key_outside_the_schema_when_validated_then_it_fails_naming_it(key):
    with pytest.raises(DeclarationError) as raised:
        validate_declaration({**example_declaration_data(), key: "x"})
    assert raised.value.key == key


def test_given_a_title_over_forty_characters_when_validated_then_it_fails():
    with pytest.raises(DeclarationError, match="title"):
        validate_declaration({**example_declaration_data(), "title": "a" * 41})


def _binding(tmp_path, **kwargs):
    path = tmp_path / "web-apps.toml"
    path.write_text(
        binding_text(
            state_root=tmp_path / "state", repo_path="/srv/user/src/fleetbox", **kwargs
        )
    )
    return load_binding(path)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("title", "example-host board"),
        ("short_name", "example-host"),
        ("dependencies", ["example-host"]),
        ("start", ["uv", "run", "example-host"]),
        ("start", ["uv", "run", "secrets-run"]),
        ("id", "fleetbox-ui"),
        ("title", "Fleetbox board"),
        ("dependencies", ["fleetbox"]),
    ],
)
def test_given_a_value_naming_a_binding_word_when_deployed_then_it_fails_naming_the_field(
    tmp_path, key, value
):
    binding = _binding(
        tmp_path, extra_keys='exec_wrapper = "/srv/user/bin/secrets-run"'
    )
    declaration = validate_declaration({**example_declaration_data(), key: value})
    with pytest.raises(DeclarationError) as raised:
        check_against_binding(
            declaration, binding.row("fleet-ops", "example-host"), binding
        )
    assert raised.value.key == key


@pytest.mark.parametrize("key", ["title", "short_name"])
def test_given_a_product_named_like_its_checkout_when_deployed_then_it_passes(
    tmp_path, key
):
    binding = _binding(tmp_path)
    declaration = validate_declaration({**example_declaration_data(), key: "Fleetbox"})
    row = binding.row("fleet-ops", "example-host")
    assert check_against_binding(declaration, row, binding) is None


def test_given_a_checkout_named_like_the_host_when_titled_so_then_it_fails(tmp_path):
    path = tmp_path / "web-apps.toml"
    path.write_text(
        binding_text(
            state_root=tmp_path / "state", repo_path="/srv/user/src/example-host"
        )
    )
    binding = load_binding(path)
    declaration = validate_declaration(
        {**example_declaration_data(), "title": "example-host"}
    )
    with pytest.raises(DeclarationError) as raised:
        check_against_binding(
            declaration, binding.row("fleet-ops", "example-host"), binding
        )
    assert raised.value.key == "title"


def test_given_an_id_equal_to_its_checkout_name_when_deployed_then_it_passes(tmp_path):
    path = tmp_path / "web-apps.toml"
    path.write_text(
        binding_text(
            state_root=tmp_path / "state", repo_path="/srv/user/src/fleet-ops"
        )
    )
    binding = load_binding(path)
    declaration = validate_declaration(example_declaration_data())
    row = binding.row("fleet-ops", "example-host")
    assert row.repo_path.endswith(f"/{declaration.id}")
    assert check_against_binding(declaration, row, binding) is None


def test_given_a_row_with_state_dir_when_loaded_then_it_is_refused_naming_the_row(
    tmp_path,
):
    with pytest.raises(BindingError, match="'fleet-ops' sets state_dir"):
        _binding(tmp_path, extra_keys='state_dir = "/srv/user/state"')


def test_given_two_apps_on_one_port_when_loaded_then_it_fails_naming_both(tmp_path):
    other = '[[app]]\napp = "other"\nport = 8520\nmachines = ["example-host"]\nrepo_path = "/srv/user/o"\nalert_command = "x"\n'
    with pytest.raises(BindingError, match="'fleet-ops' and 'other'"):
        _binding(tmp_path, extra_rows=other)


def test_given_the_same_port_on_different_hosts_when_loaded_then_it_passes(tmp_path):
    other = '[[app]]\napp = "other"\nport = 8520\nmachines = ["second-host"]\nrepo_path = "/srv/user/o"\nalert_command = "x"\n'
    binding = _binding(tmp_path, extra_rows=other)
    assert binding.row("other", "second-host").port == 8520


@pytest.mark.parametrize("key", ["port", "machines", "repo_path", "alert_command"])
def test_given_a_row_missing_a_required_key_when_loaded_then_it_fails_naming_it(
    tmp_path, key
):
    text = binding_text(
        state_root=tmp_path / "state", repo_path=tmp_path / "src" / "fleetbox"
    )
    kept = "\n".join(
        line for line in text.splitlines() if not line.startswith(f"{key} =")
    )
    path = tmp_path / "web-apps.toml"
    path.write_text(kept)
    with pytest.raises(BindingError, match=repr(key)):
        load_binding(path)


def test_given_a_state_root_under_home_when_loaded_then_it_expands_to_an_absolute_path(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", "/srv/user")
    path = tmp_path / "web-apps.toml"
    path.write_text('[host.example-host]\nstate_root = "~/.local/state/tak"\n')
    assert (
        str(load_binding(path).state_root("example-host"))
        == "/srv/user/.local/state/tak"
    )


def test_given_a_relative_state_root_when_loaded_then_it_is_refused(tmp_path):
    path = tmp_path / "web-apps.toml"
    path.write_text('[host.example-host]\nstate_root = "state"\n')
    with pytest.raises(BindingError, match="state_root must be an absolute path"):
        load_binding(path)
