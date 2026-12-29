from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePath

from . import contract

SLUG = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
TITLE = re.compile(r"^[A-Za-z0-9 ,()&-]+$")
START_ENTRY = re.compile(r"^[A-Za-z0-9._=:-]+$")
COLOUR = re.compile(r"^#[0-9a-fA-F]{6}$")
TITLE_LIMITS = {"title": 40, "short_name": 12}

REQUIRED_KEYS = (
    "id",
    "title",
    "short_name",
    "health",
    "theme_color",
    "background_color",
    "start",
)
DEFAULTS: dict[str, object] = {
    "dependencies": [],
    "health_failures_before_restart": 3,
    "poll_interval_seconds": 30,
    "max_backoff_seconds": 300,
}
INTEGER_RANGES = {
    "health_failures_before_restart": (1, 10),
    "poll_interval_seconds": (5, 3600),
    "max_backoff_seconds": (5, 3600),
}
DECLARATION_KEYS = frozenset((*REQUIRED_KEYS, *DEFAULTS))

ROW_REQUIRED = ("app", "port", "machines", "repo_path", "alert_command")
ROW_OPTIONAL = (
    "environment",
    "exec_wrapper",
    "environment_file",
    "enabled",
    "root",
    "front_port",
)
ROW_KEYS = frozenset((*ROW_REQUIRED, *ROW_OPTIONAL))
HOST_KEYS = frozenset(("state_root", "registry"))


class DeclarationError(ValueError):
    def __init__(self, key: str, message: str) -> None:
        super().__init__(f"{key}: {message}")
        self.key = key


class BindingError(ValueError):
    pass


@dataclass(frozen=True)
class Declaration:
    id: str
    title: str
    short_name: str
    health: str
    theme_color: str
    background_color: str
    start: tuple[str, ...]
    dependencies: tuple[str, ...] = ()
    health_failures_before_restart: int = 3
    poll_interval_seconds: int = 30
    max_backoff_seconds: int = 300


@dataclass(frozen=True)
class AppRow:
    app: str
    port: int
    machines: tuple[str, ...]
    repo_path: str
    alert_command: str
    environment: tuple[tuple[str, str], ...] = ()
    exec_wrapper: str = ""
    environment_file: str = ""
    enabled: bool = True
    root: bool = False
    front_port: int | None = None

    @property
    def serve_port(self) -> int:
        return self.port if self.front_port is None else self.front_port

    @property
    def route(self) -> str:
        return contract.ROOT_PATH if self.root else f"/{self.app}"


@dataclass(frozen=True)
class Binding:
    path: Path
    rows: tuple[AppRow, ...]
    state_roots: dict[str, str] = field(default_factory=dict)
    registries: dict[str, str] = field(default_factory=dict)

    def row(self, app: str, machine: str) -> AppRow:
        for row in self.rows:
            if row.app == app and machine in row.machines:
                return row
        raise BindingError(f"no [[app]] row for app {app!r} on machine {machine!r}")

    def state_root(self, machine: str) -> Path:
        root = self.state_roots.get(machine)
        if root is None:
            raise BindingError(f"[host.{machine}] state_root is missing")
        return Path(root)

    def app_state_dir(self, app: str, machine: str) -> Path:
        return self.state_root(machine) / app

    def lock_path(self, machine: str) -> Path:
        return self.state_root(machine) / "serve.lock"

    def registry_path(self, machine: str) -> Path:
        path = self.registries.get(machine)
        if path is None:
            raise BindingError(
                f"[host.{machine}] registry is missing: name the portal registry file the shell reads"
            )
        return Path(path)


def _title(key: str, value: object, limit: int) -> str:
    if not isinstance(value, str) or not value:
        raise DeclarationError(key, "must be a non-empty string")
    if len(value) > limit:
        raise DeclarationError(key, f"must be at most {limit} characters")
    if not TITLE.match(value):
        raise DeclarationError(key, "may hold only letters, digits, spaces and -,()&")
    return value


def _slug(key: str, value: object) -> str:
    if not isinstance(value, str) or not SLUG.match(value):
        raise DeclarationError(key, f"{value!r} is not a slug matching {SLUG.pattern}")
    return value


def validate_declaration(data: Mapping[str, object]) -> Declaration:
    if "id" not in data:
        raise DeclarationError("id", "is required")
    unknown = sorted(set(data) - DECLARATION_KEYS)
    if unknown:
        raise DeclarationError(unknown[0], "is not a declaration key")
    for key in REQUIRED_KEYS:
        if key not in data:
            raise DeclarationError(key, "is required")
    values = {**DEFAULTS, **data}
    app_id = _slug("id", values["id"])
    title = _title("title", values["title"], TITLE_LIMITS["title"])
    short_name = _title("short_name", values["short_name"], TITLE_LIMITS["short_name"])
    if values["health"] != contract.HEALTH_PATH:
        raise DeclarationError("health", f"must be exactly {contract.HEALTH_PATH}")
    for key in ("theme_color", "background_color"):
        if not isinstance(values[key], str) or not COLOUR.match(values[key]):
            raise DeclarationError(key, "must be #rrggbb")
    dependencies = values["dependencies"]
    if not isinstance(dependencies, list):
        raise DeclarationError("dependencies", "must be a list")
    for entry in dependencies:
        _slug("dependencies", entry)
    start = values["start"]
    if not isinstance(start, list) or not start:
        raise DeclarationError("start", "must be a non-empty list")
    for entry in start:
        if not isinstance(entry, str) or not START_ENTRY.match(entry):
            raise DeclarationError(
                "start", f"entry {entry!r} must match {START_ENTRY.pattern}"
            )
    for key, (low, high) in INTEGER_RANGES.items():
        value = values[key]
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not low <= value <= high
        ):
            raise DeclarationError(key, f"must be an integer from {low} to {high}")
    return Declaration(
        id=app_id,
        title=title,
        short_name=short_name,
        health=contract.HEALTH_PATH,
        theme_color=values["theme_color"],
        background_color=values["background_color"],
        start=tuple(start),
        dependencies=tuple(dependencies),
        health_failures_before_restart=values["health_failures_before_restart"],
        poll_interval_seconds=values["poll_interval_seconds"],
        max_backoff_seconds=values["max_backoff_seconds"],
    )


def load_declaration(path: Path) -> Declaration:
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise DeclarationError("webapp.toml", f"cannot read {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise DeclarationError("webapp.toml", f"invalid TOML in {path}: {exc}") from exc
    return validate_declaration(data)


def load_row_declaration(row: AppRow) -> Declaration:
    declaration = load_declaration(Path(row.repo_path) / "webapp.toml")
    if declaration.id != row.app:
        raise DeclarationError(
            "id",
            f"{row.repo_path} declares {declaration.id!r}, but its binding row is for {row.app!r}",
        )
    return declaration


def _row(index: int, raw: object) -> AppRow:
    if not isinstance(raw, dict):
        raise BindingError(f"[[app]] row {index} must be a table")
    name = raw.get("app", f"#{index}")
    if "state_dir" in raw:
        raise BindingError(
            f"[[app]] row {name!r} sets state_dir; every app on a host uses [host.<machine>] state_root"
        )
    unknown = sorted(set(raw) - ROW_KEYS)
    if unknown:
        raise BindingError(f"[[app]] row {name!r} has unknown key {unknown[0]!r}")
    for key in ROW_REQUIRED:
        if key not in raw:
            raise BindingError(f"[[app]] row {name!r} is missing required key {key!r}")
    port = raw["port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise BindingError(
            f"[[app]] row {name!r} port must be an integer from 1024 to 65535"
        )
    machines = raw["machines"]
    if (
        not isinstance(machines, list)
        or not machines
        or not all(isinstance(m, str) and m for m in machines)
    ):
        raise BindingError(
            f"[[app]] row {name!r} machines must be a non-empty list of names"
        )
    for key in ("app", "repo_path", "alert_command"):
        if not isinstance(raw[key], str) or not raw[key]:
            raise BindingError(
                f"[[app]] row {name!r} key {key!r} must be a non-empty string"
            )
    for key in ("exec_wrapper", "environment_file"):
        if not isinstance(raw.get(key, ""), str):
            raise BindingError(f"[[app]] row {name!r} key {key!r} must be a string")
    environment = raw.get("environment", {})
    if not isinstance(environment, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in environment.items()
    ):
        raise BindingError(
            f"[[app]] row {name!r} environment must map names to strings"
        )
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise BindingError(f"[[app]] row {name!r} enabled must be true or false")
    root = raw.get("root", False)
    if not isinstance(root, bool):
        raise BindingError(f"[[app]] row {name!r} root must be true or false")
    if root and raw["app"] != contract.SHELL_APP:
        raise BindingError(
            f"[[app]] row {name!r} sets root; only the {contract.SHELL_APP!r} shell's row may own {contract.ROOT_PATH}"
        )
    front_port = raw.get("front_port")
    if front_port is not None:
        if not root:
            raise BindingError(
                f"[[app]] row {name!r} sets front_port; only the row that sets root may put a gateway before {contract.ROOT_PATH}"
            )
        if (
            isinstance(front_port, bool)
            or not isinstance(front_port, int)
            or not 1024 <= front_port <= 65535
            or front_port == port
        ):
            raise BindingError(
                f"[[app]] row {name!r} front_port must be an integer from 1024 to 65535 other than port"
            )
    return AppRow(
        app=raw["app"],
        port=port,
        machines=tuple(machines),
        repo_path=raw["repo_path"],
        alert_command=raw["alert_command"],
        environment=tuple(sorted(environment.items())),
        exec_wrapper=raw.get("exec_wrapper", ""),
        environment_file=raw.get("environment_file", ""),
        enabled=enabled,
        root=root,
        front_port=front_port,
    )


def validate_binding(data: Mapping[str, object], path: Path) -> Binding:
    unknown = sorted(set(data) - {"app", "host"})
    if unknown:
        raise BindingError(f"binding has unknown top-level key {unknown[0]!r}")
    raw_rows = data.get("app", [])
    if not isinstance(raw_rows, list):
        raise BindingError("binding [[app]] must be an array of tables")
    rows = tuple(_row(index, raw) for index, raw in enumerate(raw_rows, start=1))
    hosts = data.get("host", {})
    if not isinstance(hosts, dict):
        raise BindingError("binding [host] must be a table")
    state_roots: dict[str, str] = {}
    registries: dict[str, str] = {}
    for machine, table in hosts.items():
        if (
            not isinstance(table, dict)
            or "state_root" not in table
            or not set(table) <= HOST_KEYS
        ):
            raise BindingError(
                f"[host.{machine}] must hold state_root and may hold registry, and no other key"
            )
        for key, found in (("state_root", state_roots), ("registry", registries)):
            if key not in table:
                continue
            value = table[key]
            if isinstance(value, str):
                value = os.path.expanduser(value)
            if not isinstance(value, str) or not PurePath(value).is_absolute():
                raise BindingError(
                    f"[host.{machine}] {key} must be an absolute path or start with ~"
                )
            found[machine] = value
    seen: dict[tuple[str, int], str] = {}
    for row in rows:
        for machine in row.machines:
            other = seen.get((machine, row.port))
            if other is not None and other != row.app:
                raise BindingError(
                    f"port {row.port} on machine {machine!r} is used by both {other!r} and {row.app!r}"
                )
            seen[(machine, row.port)] = row.app
    return Binding(
        path=Path(path), rows=rows, state_roots=state_roots, registries=registries
    )


def load_binding(path: Path) -> Binding:
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise BindingError(f"cannot read binding {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise BindingError(f"invalid TOML in binding {path}: {exc}") from exc
    return validate_binding(data, Path(path))


def _private_words(row: AppRow, binding: Binding, own_id: str) -> list[str]:
    words = {machine for other in binding.rows for machine in other.machines}
    words.update(binding.state_roots)
    segments = [PurePath(row.repo_path).name]
    if row.exec_wrapper:
        segments.append(PurePath(row.exec_wrapper.split()[0]).name)
    segments.extend(PurePath(root).name for root in binding.state_roots.values())
    segments.extend(PurePath(path).parent.name for path in binding.registries.values())
    words.update(segment for segment in segments if segment and segment != own_id)
    return sorted(word for word in words if word)


def check_against_binding(
    declaration: Declaration, row: AppRow, binding: Binding
) -> None:
    fields: list[tuple[str, str]] = [
        ("id", declaration.id),
        ("title", declaration.title),
        ("short_name", declaration.short_name),
        *(("dependencies", entry) for entry in declaration.dependencies),
        *(("start", entry) for entry in declaration.start),
    ]
    hosts = {machine for other in binding.rows for machine in other.machines}
    product_names = {PurePath(row.repo_path).name} - hosts - set(binding.state_roots)
    for word in _private_words(row, binding, declaration.id):
        pattern = re.compile(
            rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", re.IGNORECASE
        )
        for key, value in fields:
            if word in product_names and key in {"title", "short_name"}:
                if value.casefold() == word.casefold():
                    continue
            if pattern.search(value):
                raise DeclarationError(
                    key, f"{value!r} names the host binding value {word!r}"
                )
