from __future__ import annotations

import json
import os
import shutil
import struct
import sys
import threading
import urllib.error
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from localapi_stub import LocalAPIStub, config_with
from tailnet_app_kit import contract, receipts
from tailnet_app_kit_test_helpers import (
    EXAMPLE_DECLARATION,
    TESTS,
    binding_text,
    free_port,
    managed_spawn,
    run_cli,
    stop_process,
    wait_healthz,
)

APP = "fleet-ops"
REPO_CLAUSES = contract.clauses_of_kind("repo")
DECLARATION = EXAMPLE_DECLARATION.replace(
    '["uv", "run", "fleet-ops", "serve"]', '["python", "-m", "fixture_app"]'
)


def _png(size: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    pixels = zlib.compress(
        b"".join(b"\x00" + b"\x00\x00\x00" * size for _ in range(size))
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", pixels)
        + chunk(b"IEND", b"")
    )


def _ico(size: int) -> bytes:
    image = _png(size)
    return (
        struct.pack("<HHH", 0, 1, 1)
        + struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(image), 22)
        + image
    )


def build_static(directory: Path, breaks: set[str]) -> Path:
    directory.mkdir(parents=True)
    extra = '<img src="/logo.png">' if "WA-4" in breaks else ""
    password = '<input type="password" name="p">' if "WA-3" in breaks else ""
    (directory / "index.html").write_text(
        "<!doctype html><html><head>"
        f'<link rel="manifest" href="/{APP}/manifest.webmanifest" crossorigin="use-credentials">'
        f'<link rel="icon" href="/{APP}/favicon.svg">'
        f'<script src="/{APP}/app.js"></script></head>'
        f"<body><p>fixture</p>{password}{extra}</body></html>"
    )
    script = (
        "navigator.serviceWorker.register('sw.js');"
        if "WA-13" in breaks
        else "document.title='This page could not be displayed.';"
        if "WA-18" in breaks
        else "console.log('ok');"
    )
    (directory / "app.js").write_text(script)
    icons = [
        {"src": "pwa-192x192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "pwa-512x512.png", "sizes": "512x512", "type": "image/png"},
    ]
    if "WA-10" not in breaks:
        icons.append(
            {
                "src": "maskable-icon-512x512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            }
        )
    manifest = {
        "name": "Fleet operations",
        "short_name": "Fleet ops",
        "start_url": ".",
        "scope": ".",
        "display": "standalone",
        "theme_color": "#0f172a",
        "background_color": "#0f172a",
        "icons": icons,
    }
    (directory / "manifest.webmanifest").write_text(json.dumps(manifest))
    for name, size in (
        ("pwa-192x192.png", 192),
        ("pwa-512x512.png", 512),
        ("maskable-icon-512x512.png", 512),
    ):
        (directory / name).write_bytes(_png(size))
    (directory / "apple-touch-icon.png").write_bytes(_png(180))
    (directory / "favicon.ico").write_bytes(_ico(32 if "WA-11" in breaks else 48))
    (directory / "favicon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    return directory


REPO_TESTS = """\
import os
import pytest

@pytest.mark.parametrize("clause", {clauses!r})
def test_clause(clause):
    assert clause != os.environ.get("FIXTURE_FAIL_CLAUSE")
"""

CONFTEST = """\
import pytest

def pytest_collection_modifyitems(items):
    for item in items:
        clause = item.callspec.params["clause"]
        item.add_marker(pytest.mark.tailnet_app_kit_clause(clause))
"""

SYSTEMCTL = """#!/bin/sh
state="{state}"
case "$*" in
  *"show"*"MainPID"*) cat "$state/pid" ;;
  *"show"*) cat "$state/props" ;;
  *"is-enabled"*"-health.timer"*) cat "$state/timer-enabled" ;;
  *"is-active"*"-health.timer"*) cat "$state/timer-active" ;;
  *"is-enabled"*) echo enabled ;;
  *"restart"*) touch "$state/restart"; kill "$(cat "$state/pid")" ;;
esac
"""


class Supervisor:
    def __init__(
        self, command: list[str], cwd: Path, env: dict[str, str], state: Path
    ) -> None:
        self.command, self.cwd, self.env, self.state = command, cwd, env, state
        self.process: Any = None
        self._stop_event = threading.Event()
        self.restart_hold = 0.0
        self.poll_interval = 0.1
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _spawn(self) -> None:
        self.process = managed_spawn(
            self.command, cwd=self.cwd, env=self.env, capture_output=False
        )
        (self.state / "pid").write_text(f"{self.process.pid}\n")

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            if self.process is None or self.process.poll() is not None:
                if self.process is not None:
                    stop_process(self.process)
                    self.process = None
                    if (self.state / "restart").exists() and self.restart_hold:
                        (self.state / "restart").unlink()
                        self._stop_event.wait(self.restart_hold)
                if not self._stop_event.is_set():
                    self._spawn()
            self._stop_event.wait(self.poll_interval)

    def start(self) -> None:
        self._spawn()
        self.thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.thread.join(timeout=10)
        if self.process is not None:
            stop_process(self.process)
            self.process = None


class Proxy:
    def __init__(self, upstream: int) -> None:
        self.mode = "pass"
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def do_GET(self) -> None:
                prefix = f"/{APP}"
                if not self.path.startswith(prefix):
                    self.send_response(404)
                    self.end_headers()
                    return
                path = self.path[len(prefix) :] or "/"
                if path == contract.RECEIPTS_ROUTE and proxy.mode == "fail":
                    self.send_response(502)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{upstream}{path}", timeout=10
                    ) as answer:
                        status, headers, body = (
                            answer.status,
                            answer.headers,
                            answer.read(),
                        )
                except urllib.error.HTTPError as exc:
                    status, headers, body = exc.code, exc.headers, exc.read()
                self.send_response(status)
                for name, value in headers.items():
                    if name.lower() not in (
                        "content-length",
                        "transfer-encoding",
                        "connection",
                        "date",
                        "server",
                    ):
                        self.send_header(name, value)
                cut = path == contract.RECEIPTS_ROUTE and proxy.mode == "cut"
                self.send_header("Content-Length", str(len(body) + (100 if cut else 0)))
                self.end_headers()
                self.wfile.write(body)
                if cut:
                    self.wfile.flush()
                    self.connection.shutdown(1)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/{APP}/"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Shell:
    def __init__(self, registry: Path) -> None:
        self.forced: str | None = None
        shell = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path != contract.SHELL_APPS_PATH:
                    self.send_response(404)
                    self.end_headers()
                    return
                listed = [
                    {**row, "health": shell.forced or shell.probe(row)}
                    for row in yaml.safe_load(registry.read_text())
                ]
                body = json.dumps(listed).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @staticmethod
    def probe(row: dict) -> str:
        if not row.get("health"):
            return "unknown"
        try:
            with urllib.request.urlopen(
                f"{row['upstream'].rstrip('/')}{row['health']}", timeout=2
            ):
                return "healthy"
        except (urllib.error.URLError, OSError):
            return "unhealthy"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Deployment:
    def __init__(self, tmp_path: Path, breaks: set[str]) -> None:
        self.tmp = tmp_path
        self.breaks = breaks
        self.port = free_port()
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        (self.repo / "webapp.toml").write_text(DECLARATION)
        shutil.copy(TESTS / "fixture_app.py", self.repo / "fixture_app.py")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_clauses.py").write_text(
            REPO_TESTS.format(clauses=list(REPO_CLAUSES))
        )
        (self.repo / "tests" / "conftest.py").write_text(CONFTEST)
        static = build_static(tmp_path / "static", breaks)
        self.state_root = tmp_path / "state"
        self.state = self.state_root / APP
        self.state.mkdir(parents=True)
        self.stubs = tmp_path / "stubs"
        self.stubs.mkdir()
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name, body in (
            ("systemctl", SYSTEMCTL.format(state=self.stubs)),
            ("loginctl", "#!/bin/sh\necho yes\n"),
            ("python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'),
        ):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        restart = "always" if "WA-7" in breaks else "on-failure"
        (self.stubs / "props").write_text(
            f"Restart={restart}\nRestartUSec=5s\nStartLimitBurst=5\nStartLimitIntervalUSec=5min\nTimeoutStopUSec=15s\n"
        )
        (self.stubs / "timer-enabled").write_text("enabled\n")
        (self.stubs / "timer-active").write_text(
            "inactive\n" if "WA-8" in breaks else "active\n"
        )
        environment = {
            "FIXTURE_DECLARATION": str(self.repo / "webapp.toml"),
            "FIXTURE_STATIC": str(static),
        }
        if "WA-6" in breaks:
            environment["FIXTURE_HEALTH_APP"] = "other-app"
        if "WA-5" in breaks:
            environment["FIXTURE_DROP_HEADER"] = "Referrer-Policy"
        if "WA-1" in breaks:
            environment["FIXTURE_UNSAFE_BIND"] = "1"
        env_lines = ", ".join(
            f'{key} = "{value}"' for key, value in environment.items()
        )
        self.registry = tmp_path / "portal" / "apps.yaml"
        self.registry.parent.mkdir()
        self.registry.write_text(
            "- id: beads\n  title: Beads\n  path: /beads\n"
            "  upstream: http://127.0.0.1:4810\n  kind: portal\n  health: /healthz\n"
        )
        self.binding = tmp_path / "web-apps.toml"
        self.binding.write_text(
            binding_text(
                state_root=self.state_root,
                repo_path=self.repo,
                port=self.port,
                extra_keys=f"environment = {{ {env_lines} }}",
            ).replace(
                f'state_root = "{self.state_root}"\n',
                f'state_root = "{self.state_root}"\nregistry = "{self.registry}"\n',
            )
        )
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            contract.REVISION_ENV: "rev-1",
            "PYTHONPATH": str(TESTS.parent / "src"),
        }
        self.systemd_dir = tmp_path / "systemd"
        self.kit = f"{sys.executable} -m tailnet_app_kit"
        for out in (["--out", str(self.systemd_dir)], []):
            result = run_cli(
                "generate",
                "--declaration",
                str(self.repo / "webapp.toml"),
                "--binding",
                str(self.binding),
                "--machine",
                "example-host",
                "--kit-command",
                self.kit,
                "--user",
                os.environ.get("USER", "user"),
                *out,
            )
            assert result.returncode == 0, result.stderr
        if "WA-9" in breaks:
            unit = self.systemd_dir / f"{APP}.service"
            unit.write_text(unit.read_text() + "# edited by hand\n")
        merged = run_cli(
            "registry",
            "apply",
            "--app",
            APP,
            "--binding",
            str(self.binding),
            "--machine",
            "example-host",
        )
        assert merged.returncode == 0, merged.stderr
        if "host:WA-13" in breaks:
            rows = yaml.safe_load(self.registry.read_text())
            rows[-1]["kind"] = "widget"
            self.registry.write_text(yaml.safe_dump(rows, sort_keys=False))
        self.shell = Shell(self.registry)
        if "shell:WA-13" in breaks:
            self.shell.forced = "unhealthy"
        handlers = {
            "/": f"http://127.0.0.1:{self.shell.port}",
            f"/{APP}": f"http://127.0.0.1:{self.port}",
        }
        if "WA-2" in breaks:
            handlers["/alias"] = f"http://127.0.0.1:{self.port}"
        self.localapi = LocalAPIStub(config_with(handlers)).start()
        app_env = {
            **os.environ,
            **self.env,
            **environment,
            contract.PORT_ENV: str(self.port),
            contract.STATE_DIR_ENV: str(self.state),
        }
        self.supervisor = Supervisor(
            [sys.executable, "-m", "fixture_app"], self.repo, app_env, self.stubs
        )
        if "WA-12" in breaks:
            self.supervisor.restart_hold = 16.0
        self.supervisor.start()
        wait_healthz(self.port)
        self.proxy = Proxy(self.port)

    def repo_check(self, fail_clause: str | None = None):
        env = {
            **self.env,
            **({"FIXTURE_FAIL_CLAUSE": fail_clause} if fail_clause else {}),
        }
        command = f"{sys.executable} -m pytest -q -p tailnet_app_kit.pytest_plugin -p no:cacheprovider tests"
        return run_cli(
            "check",
            "--repo",
            "--dir",
            str(self.repo),
            "--binding",
            str(self.binding),
            "--machine",
            "example-host",
            "--test-command",
            command,
            env=env,
            timeout=300,
        )

    def host_check(self):
        return run_cli(
            "check",
            "--host",
            "--app",
            APP,
            "--binding",
            str(self.binding),
            "--machine",
            "example-host",
            "--socket",
            self.localapi.socket_path,
            "--systemd-dir",
            str(self.systemd_dir),
            "--kit-command",
            self.kit,
            "--user",
            os.environ.get("USER", "user"),
            env=self.env,
            timeout=300,
        )

    def remote_check(self, out: Path | None = None):
        return run_cli(
            "check",
            self.proxy.url,
            "--out",
            str(out or self.tmp / "remote" / "conformance.json"),
            timeout=120,
        )

    def all_checks(self, fail_clause: str | None = None):
        return self.repo_check(fail_clause), self.host_check(), self.remote_check()

    def stop(self) -> None:
        self.proxy.stop()
        self.supervisor.stop()
        self.localapi.stop()
        self.shell.stop()


@pytest.fixture
def deploy(tmp_path):
    made: list[Deployment] = []

    def build(breaks: set[str] = frozenset()) -> Deployment:
        deployment = Deployment(tmp_path, set(breaks))
        made.append(deployment)
        return deployment

    yield build
    for deployment in made:
        deployment.stop()


def _lines(result) -> dict[str, str]:
    found = {}
    for line in result.stdout.splitlines():
        clause, _, rest = line.partition(" ")
        if clause.startswith("WA-"):
            found[clause] = rest.split(":", 1)[0]
    return found


def test_given_a_conforming_deployment_when_all_three_checks_run_then_each_exits_0_and_the_record_holds_every_clause(
    deploy, tmp_path
):
    deployment = deploy()
    repo, host, remote = deployment.all_checks()
    assert repo.returncode == 0, repo.stdout + repo.stderr
    assert host.returncode == 0, host.stdout + host.stderr
    assert remote.returncode == 0, remote.stdout + remote.stderr
    assert set(_lines(repo)) == set(REPO_CLAUSES)
    assert set(_lines(host)) == set(contract.clauses_of_kind("host"))
    assert _lines(remote) == {
        clause: "pass" for clause in (*contract.RECORDED_CLAUSES, "WA-17")
    }
    record = json.loads((tmp_path / "remote" / "conformance.json").read_text())
    remote_receipt = json.loads(
        (tmp_path / "remote" / "remote-receipt.json").read_text()
    )
    assert set(record["clauses"]) == set(contract.RECORDED_CLAUSES)
    assert record["receipts"]["remote"] == remote_receipt["digest"]
    served = json.loads(
        urllib.request.urlopen(
            deployment.proxy.url + contract.RECEIPTS_ROUTE.lstrip("/")
        ).read()
    )
    assert record["receipts"]["repo"] == served["repo"]["digest"]
    assert record["receipts"]["host"] == served["host"]["digest"]
    direct = json.loads(
        urllib.request.urlopen(
            f"http://127.0.0.1:{deployment.port}{contract.RECEIPTS_ROUTE}"
        ).read()
    )
    assert direct == served
    assert receipts.parse_time(record["checked_at"]) > receipts.parse_time(
        remote_receipt["checked_at"]
    )


BREAKS = [
    ("WA-1", "host"),
    ("WA-2", "host"),
    ("WA-3", "remote"),
    ("WA-4", "remote"),
    ("WA-5", "remote"),
    ("WA-6", "remote"),
    ("WA-7", "host"),
    ("WA-8", "host"),
    ("WA-9", "host"),
    ("WA-10", "remote"),
    ("WA-11", "remote"),
    ("WA-12", "host"),
    ("WA-13", "remote"),
    ("WA-18", "remote"),
    ("host:WA-13", "host"),
    ("shell:WA-13", "host"),
    *[(f"repo:{clause}", "repo") for clause in REPO_CLAUSES],
]


@pytest.mark.parametrize(("broken", "kind"), BREAKS)
def test_given_a_fixture_breaking_one_clause_when_checked_then_only_that_clause_fails_and_the_record_stays_valid(
    deploy, tmp_path, broken, kind
):
    clause = broken.split(":")[-1]
    repo_fail = clause if broken.startswith("repo:") else None
    deployment = deploy(set() if repo_fail else {broken})
    repo, host, remote = deployment.all_checks(repo_fail)
    merged = _lines(remote)
    assert merged[clause] == "fail", remote.stdout
    assert {c: r for c, r in merged.items() if c != clause} == {
        c: "pass" for c in (*contract.RECORDED_CLAUSES, "WA-17") if c != clause
    }, remote.stdout + host.stdout + repo.stdout
    by_kind = {"repo": repo, "host": host, "remote": remote}
    assert _lines(by_kind[kind])[clause] == "fail"
    record = json.loads((tmp_path / "remote" / "conformance.json").read_text())
    assert record["clauses"][clause]["result"] == "fail"
    assert kind in record["clauses"][clause]["detail"]


def _restamp(receipt: dict, **changes: object) -> dict:
    changed = {**receipt, **changes}
    changed["digest"] = receipts.digest_of(changed)
    return changed


def _served_receipt(deployment: Deployment, kind: str) -> Path:
    return deployment.state / f"{kind}-receipt.json"


@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "revision",
        "check_version",
        "host_before_start",
        "future",
        "digest",
        "missing_clause",
        "schema",
    ],
)
def test_given_an_altered_receipt_when_checked_remotely_then_only_wa17_fails(
    deploy, tmp_path, mutation
):
    deployment = deploy()
    repo, host, _ = deployment.all_checks()
    assert repo.returncode == 0 and host.returncode == 0
    kind = "host" if mutation in ("missing", "host_before_start") else "repo"
    path = _served_receipt(deployment, kind)
    receipt = json.loads(path.read_text())
    if mutation == "missing":
        path.unlink()
    elif mutation == "revision":
        receipts.write_json(path, _restamp(receipt, revision="rev-0"))
    elif mutation == "check_version":
        receipts.write_json(path, _restamp(receipt, check_version="0"))
    elif mutation == "host_before_start":
        receipts.write_json(
            path, _restamp(receipt, started_at="2999-01-01T00:00:00.000000Z")
        )
    elif mutation == "future":
        receipts.write_json(
            path, _restamp(receipt, checked_at="2999-01-01T00:00:00.000000Z")
        )
    elif mutation == "digest":
        receipts.write_json(path, {**receipt, "revision": "rev-0"})
    elif mutation == "missing_clause":
        clauses = dict(receipt["clauses"])
        clauses.pop("WA-14")
        receipts.write_json(path, _restamp(receipt, clauses=clauses))
    else:
        receipts.write_json(path, _restamp(receipt, extra="x"))
    remote = deployment.remote_check()
    merged = _lines(remote)
    assert remote.returncode != 0
    assert merged["WA-17"] == "fail", remote.stdout
    assert [c for c, r in merged.items() if r == "fail"] == ["WA-17"], remote.stdout


def _valid_set():
    repo = receipts.make_receipt(
        app=APP,
        kind="repo",
        revision="rev-1",
        checked_at="2026-01-01T00:00:01.000000Z",
        clauses={
            c: {"result": "pass", "detail": ""}
            for c in contract.clauses_of_kind("repo")
        },
    )
    host = receipts.make_receipt(
        app=APP,
        kind="host",
        revision="rev-1",
        checked_at="2026-01-01T00:00:02.000000Z",
        started_at="2026-01-01T00:00:00.000000Z",
        clauses={
            c: {"result": "pass", "detail": ""}
            for c in contract.clauses_of_kind("host")
        },
    )
    remote = receipts.make_receipt(
        app=APP,
        kind="remote",
        revision="rev-1",
        checked_at="2026-01-01T00:00:03.000000Z",
        clauses={
            c: {"result": "pass", "detail": ""}
            for c in contract.clauses_of_kind("remote")
        },
    )
    found = {"repo": repo, "host": host, "remote": remote}
    record = receipts.make_record(
        app=APP,
        revision="rev-1",
        receipts=found,
        checked_at="2026-01-01T00:00:04.000000Z",
    )
    return record, found


def test_given_a_valid_record_when_judged_then_wa17_has_no_problem():
    record, found = _valid_set()
    assert receipts.wa17_problems(record, found, "rev-1") == []


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            lambda r, f: r.update(checked_at="2026-01-01T00:00:02.500000Z"),
            "remote receipt checked_at is not earlier",
        ),
        (lambda r, f: r["clauses"].pop("WA-9"), "no merged result for WA-9"),
        (lambda r, f: r.update(extra=1), "record schema"),
        (lambda r, f: r.update(revision="rev-0"), "record names revision"),
        (lambda r, f: r["receipts"].update(host="0" * 64), "record's host digest"),
    ],
)
def test_given_an_altered_record_when_judged_then_wa17_names_the_problem(
    change, expected
):
    record, found = _valid_set()
    change(record, found)
    assert any(
        expected in problem
        for problem in receipts.wa17_problems(record, found, "rev-1")
    )


def test_given_two_receipts_disagreeing_on_a_clause_when_merged_then_it_fails_naming_both_kinds():
    _, found = _valid_set()
    found["remote"] = _restamp(
        found["remote"],
        clauses={
            **found["remote"]["clauses"],
            "WA-5": {"result": "fail", "detail": "x"},
        },
    )
    merged = receipts.merge(found)
    assert merged["WA-5"]["result"] == "fail"
    assert merged["WA-5"]["detail"] == "repo=pass, remote=fail"


@pytest.mark.parametrize("mode", ["fail", "cut"])
def test_given_a_failed_or_cut_receipts_fetch_when_checked_remotely_then_it_exits_nonzero_and_writes_no_record(
    deploy, tmp_path, mode
):
    deployment = deploy()
    deployment.proxy.mode = mode
    out = tmp_path / "remote" / "conformance.json"
    result = deployment.remote_check(out)
    assert result.returncode != 0
    assert "receipts fetch" in result.stderr
    assert not out.exists()


def test_given_an_unreachable_url_when_checked_remotely_then_it_says_unreachable_and_writes_no_record(
    tmp_path,
):
    out = tmp_path / "conformance.json"
    result = run_cli(
        "check", f"http://127.0.0.1:{free_port()}/{APP}/", "--out", str(out)
    )
    assert result.returncode != 0
    assert "unreachable" in result.stderr
    assert not out.exists()


def test_given_a_manifest_link_without_credentials_when_parsed_then_it_is_flagged():
    from tailnet_app_kit.check import _Links

    plain = _Links()
    plain.feed('<link rel="manifest" href="/a/manifest.webmanifest">')
    assert plain.manifest == "/a/manifest.webmanifest"
    assert plain.manifest_credentials is False
    sent = _Links()
    sent.feed('<link rel="manifest" href="/a/m.webmanifest" crossorigin="use-credentials">')
    assert sent.manifest_credentials is True
