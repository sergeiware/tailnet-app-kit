from __future__ import annotations

import http.client
import json
import os
import pwd
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from . import contract, receipts, registry, serve
from .declaration import (
    AppRow,
    Binding,
    BindingError,
    Declaration,
    load_row_declaration,
)
from .generate import Context, registry_entry, render

FETCH_TIMEOUT = 10.0
RECOVERY_SECONDS = 15.0
REFUSAL_SECONDS = 30.0
PROC_ROOT = Path("/proc")
CGROUP_ROOT = Path("/sys/fs/cgroup")
UNIT_PROPERTIES = {
    "Restart": "on-failure",
    "RestartUSec": "5s",
    "StartLimitBurst": "5",
    "StartLimitIntervalUSec": "5min",
    "TimeoutStopUSec": "15s",
}


class FetchError(Exception):
    pass


class ServiceError(Exception):
    pass


def outcome(passed: bool, detail: str) -> dict[str, str]:
    return {"result": "pass" if passed else "fail", "detail": detail}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes
    seconds: float


def fetch(
    url: str, headers: Mapping[str, str] | None = None, timeout: float = FETCH_TIMEOUT
) -> Response:
    request = urllib.request.Request(url, headers=dict(headers or {}))
    started = time.monotonic()
    try:
        with _OPENER.open(request, timeout=timeout) as answer:
            status, raw_headers, body = answer.status, answer.headers, answer.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except http.client.IncompleteRead as cut:
            raise FetchError(f"{url}: the answer was cut off: {cut}") from cut
        status, raw_headers = exc.code, exc.headers
    except http.client.IncompleteRead as exc:
        raise FetchError(f"{url}: the answer was cut off: {exc}") from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise FetchError(f"{url}: {exc}") from exc
    return Response(
        status,
        {k.lower(): v for k, v in raw_headers.items()},
        body,
        time.monotonic() - started,
    )


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.assets: list[str] = []
        self.scripts: list[str] = []
        self.anchors: list[str] = []
        self.manifest: str | None = None
        self.manifest_credentials = False
        self.password = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        if tag == "input" and values.get("type", "").lower() == "password":
            self.password = True
        if tag == "link" and "manifest" in values.get("rel", "").split():
            self.manifest = values.get("href")
            self.manifest_credentials = values.get("crossorigin") == "use-credentials"
        if tag == "script" and values.get("src"):
            self.scripts.append(values["src"])
            self.assets.append(values["src"])
        if tag in ("link", "img") and values.get("href" if tag == "link" else "src"):
            self.assets.append(values["href" if tag == "link" else "src"])
        if tag == "a" and values.get("href"):
            self.anchors.append(values["href"])


def _image_size(body: bytes) -> tuple[int, int] | None:
    if body[:8] == b"\x89PNG\r\n\x1a\n" and len(body) >= 24:
        return struct.unpack(">II", body[16:24])
    if body[:4] == b"\x00\x00\x01\x00" and len(body) >= 8:
        width, height = body[6] or 256, body[7] or 256
        return width, height
    return None


@dataclass
class Site:
    base: str
    app_id: str
    headers: Mapping[str, str] = field(default_factory=dict)
    pages: dict[str, Response] = field(default_factory=dict)

    def get(self, path: str) -> Response:
        url = urljoin(self.base, path)
        if url not in self.pages:
            self.pages[url] = (
                fetch(url, headers=self.headers) if self.headers else fetch(url)
            )
        return self.pages[url]

    def links(self) -> _Links:
        parser = _Links()
        parser.feed(self.get(self.base).body.decode("utf-8", "replace"))
        return parser

    def manifest(self) -> tuple[dict, str] | None:
        href = self.links().manifest
        if not href:
            return None
        url = urljoin(self.base, href)
        try:
            return json.loads(self.get(url).body), url
        except ValueError:
            return None


def _guard(check: Callable[[Site], dict[str, str]], site: Site) -> dict[str, str]:
    try:
        return check(site)
    except FetchError as exc:
        return outcome(False, str(exc))


def _wa3(site: Site) -> dict[str, str]:
    page = site.get(site.base)
    if page.status in (301, 302, 303, 307, 308):
        return outcome(
            False, f"/{site.app_id}/ redirects to {page.headers.get('location')}"
        )
    if page.status == 401 and "www-authenticate" in page.headers:
        return outcome(False, f"/{site.app_id}/ asks for credentials")
    if site.links().password:
        return outcome(False, f"/{site.app_id}/ shows a password field")
    return outcome(
        page.status == 200, f"/{site.app_id}/ answered {page.status} with no sign-in"
    )


def _wa4(site: Site) -> dict[str, str]:
    prefix = urlsplit(site.base).path
    links = site.links()
    local = [href for href in links.assets if not urlsplit(href).netloc]
    if not local:
        return outcome(False, "the page links no asset")
    for href in local:
        path = urlsplit(urljoin(site.base, href)).path
        if not path.startswith(prefix):
            return outcome(False, f"asset {href} lacks the {prefix} prefix")
        status = site.get(href).status
        if status != 200:
            return outcome(False, f"asset {href} answered {status}")
    deep = next(
        (
            h
            for h in links.anchors
            if urlsplit(urljoin(site.base, h)).path.startswith(prefix)
        ),
        None,
    )
    if deep is not None and site.get(deep).status != 200:
        return outcome(False, f"deep link {deep} answered {site.get(deep).status}")
    return outcome(True, f"{len(local)} assets carry {prefix} and answer 200")


def _wa5(site: Site) -> dict[str, str]:
    assets = [href for href in site.links().assets if not urlsplit(href).netloc]
    paths = [site.base, "healthz", *assets[:1], "__tailnet_app_kit_missing__"]
    for path in paths:
        response = site.get(path)
        for name, value in contract.SECURITY_HEADERS.items():
            if response.headers.get(name.lower()) != value:
                return outcome(
                    False,
                    f"{urljoin(site.base, path)} ({response.status}) {name}: {response.headers.get(name.lower())!r}",
                )
    return outcome(True, f"{len(paths)} responses carry the four headers")


def _wa6(site: Site) -> dict[str, str]:
    response = site.get("healthz")
    if response.seconds > contract.HEALTH_TIMEOUT_SECONDS:
        return outcome(False, f"/healthz took {response.seconds:.2f} s")
    try:
        body = json.loads(response.body)
    except ValueError:
        return outcome(False, "/healthz body is not JSON")
    if not isinstance(body, dict) or not {"app", "revision", "status"} <= set(body):
        return outcome(False, "/healthz lacks app, revision or status")
    if body["app"] != site.app_id:
        return outcome(False, f"/healthz names app {body['app']!r}")
    return outcome(
        response.status == 200 and body["status"] == "ok",
        f"/healthz answered {response.status} {body['status']}",
    )


def _wa10(site: Site) -> dict[str, str]:
    found = site.manifest()
    if found is None:
        return outcome(False, 'no <link rel="manifest"> with a JSON manifest')
    manifest, url = found
    if not site.links().manifest_credentials:
        return outcome(False, 'the manifest link needs crossorigin="use-credentials"')
    expected = {"start_url": ".", "scope": ".", "display": "standalone"}
    for key in ("name", "short_name", "theme_color", "background_color"):
        if not manifest.get(key):
            return outcome(False, f"manifest lacks {key}")
    for key, value in expected.items():
        if manifest.get(key) != value:
            return outcome(
                False, f"manifest {key} is {manifest.get(key)!r}, not {value!r}"
            )
    icons = manifest.get("icons") or []
    wanted = {("192x192", False), ("512x512", False), ("512x512", True)}
    have = set()
    for icon in icons:
        size = icon.get("sizes", "")
        maskable = "maskable" in icon.get("purpose", "")
        response = site.get(urljoin(url, icon.get("src", "")))
        pixels = _image_size(response.body)
        if (
            response.status != 200
            or pixels is None
            or f"{pixels[0]}x{pixels[1]}" != size
        ):
            return outcome(False, f"icon {icon.get('src')} is not a {size} image")
        have.add((size, maskable))
    missing = wanted - have
    if missing:
        return outcome(False, f"manifest lacks icons {sorted(missing)}")
    return outcome(True, "manifest fields and icons match")


def _wa11(site: Site) -> dict[str, str]:
    for path, size in (("favicon.ico", (48, 48)), ("apple-touch-icon.png", (180, 180))):
        response = site.get(path)
        if response.status != 200 or _image_size(response.body) != size:
            return outcome(False, f"{path} is not a {size[0]} px image")
    svg = site.get("favicon.svg")
    if svg.status != 200 or b"<svg" not in svg.body:
        return outcome(False, "favicon.svg is missing or not SVG")
    return outcome(
        True, "favicon.ico, favicon.svg and apple-touch-icon.png answer at their sizes"
    )


def _wa12(site: Site) -> dict[str, str]:
    parts = urlsplit(site.base)
    if parts.port is not None and parts.hostname not in (
        "127.0.0.1",
        "localhost",
        "::1",
    ):
        return outcome(False, f"the URL carries port {parts.port}")
    if parts.path not in ("/", f"/{site.app_id}/"):
        return outcome(False, f"the URL path is {parts.path}, not /{site.app_id}/")
    found = site.manifest()
    if (
        found is None
        or found[0].get("start_url") != "."
        or found[0].get("scope") != "."
    ):
        return outcome(False, "the manifest start_url or scope is not '.'")
    return outcome(
        site.get(site.base).status == 200,
        f"the URL is stable at {parts.path} and the manifest scope is '.'",
    )


def _wa13(site: Site) -> dict[str, str]:
    for href in site.links().scripts:
        if b"serviceWorker.register" in site.get(href).body:
            return outcome(False, f"{href} registers a service worker")
    worker = site.get("sw.js")
    if worker.status == 200 and "javascript" in worker.headers.get("content-type", ""):
        return outcome(False, f"/{site.app_id}/sw.js is served as a script")
    return outcome(True, "no response registers or serves a worker")


def _wa18(site: Site) -> dict[str, str]:
    bodies = {site.base: site.get(site.base).body}
    for href in site.links().scripts:
        bodies[href] = site.get(href).body
    for where, body in bodies.items():
        for marker in contract.OLD_SHELL_MARKERS:
            if marker.encode() in body:
                return outcome(
                    False, f"{where} carries the old shell page ({marker!r})"
                )
    return outcome(True, f"{len(bodies)} responses carry none of the old shell's text")


REMOTE_CHECKS: dict[str, Callable[[Site], dict[str, str]]] = {
    "WA-3": _wa3,
    "WA-4": _wa4,
    "WA-5": _wa5,
    "WA-6": _wa6,
    "WA-10": _wa10,
    "WA-11": _wa11,
    "WA-12": _wa12,
    "WA-13": _wa13,
    "WA-18": _wa18,
}


def _print(results: Mapping[str, Mapping[str, str]]) -> None:
    for clause, result in results.items():
        print(f"{clause} {result['result']}: {result.get('detail', '')}")


def run_remote(url: str, out: Path, app_id: str | None = None) -> int:
    base = url if url.endswith("/") else f"{url}/"
    segments = [part for part in urlsplit(base).path.split("/") if part]
    if not segments and app_id is None:
        print(f"check: {url} names no /<id>/ path", file=sys.stderr)
        return 2
    if segments and app_id is not None and segments[-1] != app_id:
        print(
            f"check: URL app id {segments[-1]!r} does not match --app {app_id}",
            file=sys.stderr,
        )
        return 2
    site = Site(base, app_id if app_id is not None else segments[-1])
    try:
        health = site.get("healthz")
        live = json.loads(health.body).get("revision", "")
    except FetchError as exc:
        print(f"check: {url} is unreachable: {exc}", file=sys.stderr)
        return 2
    except (ValueError, AttributeError):
        live = ""
    try:
        served = fetch(urljoin(base, contract.RECEIPTS_ROUTE.lstrip("/")))
        if served.status != 200:
            raise FetchError(f"the receipts fetch answered {served.status}")
        found = json.loads(served.body)
        if not isinstance(found, dict):
            raise FetchError("the receipts fetch returned no object")
    except (FetchError, ValueError) as exc:
        print(
            f"check: the receipts fetch failed: {exc}; no record written",
            file=sys.stderr,
        )
        return 2
    remote = receipts.make_receipt(
        app=site.app_id,
        kind="remote",
        revision=live,
        clauses={
            clause: _guard(check, site) for clause, check in REMOTE_CHECKS.items()
        },
    )
    receipts.write_json(out.parent / "remote-receipt.json", remote)
    every = {"repo": found.get("repo"), "host": found.get("host"), "remote": remote}
    present = {kind: value for kind, value in every.items() if isinstance(value, dict)}
    time.sleep(0.000002)
    record = {
        "app": site.app_id,
        "revision": live,
        "check_version": contract.CHECK_VERSION,
        "checked_at": receipts.now(),
        "receipts": {
            kind: (present.get(kind) or {}).get("digest")
            for kind in contract.RECEIPT_KINDS
        },
        "clauses": receipts.merge(present),
    }
    receipts.write_json(out, record)
    problems = receipts.wa17_problems(record, present, live)
    _print(record["clauses"])
    print(
        f"WA-17 {'fail' if problems else 'pass'}: {'; '.join(problems) or 'the record and its three receipts agree'}"
    )
    failed = problems or any(
        value["result"] != "pass" for value in record["clauses"].values()
    )
    return 1 if failed else 0


def _revision(directory: Path) -> str:
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return completed.stdout.strip() if completed.returncode == 0 else "unknown"


def run_repo(
    *,
    declaration: Declaration,
    directory: Path,
    state_dir: Path,
    test_command: list[str],
) -> int:
    with tempfile.TemporaryDirectory(prefix="tak-repo-") as scratch:
        report = Path(scratch) / "clauses.json"
        environment = {**os.environ, contract.REPORT_ENV: str(report)}
        completed = subprocess.run(
            test_command, cwd=directory, env=environment, check=False, timeout=3600
        )
        try:
            reported = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            reported = {}
    results = {}
    for clause in contract.clauses_of_kind("repo"):
        value = reported.get(clause)
        if value is None:
            results[clause] = outcome(
                False, "no test in the app's suite is marked for this clause"
            )
        else:
            results[clause] = outcome(
                value["result"] == "pass", value.get("detail", "")
            )
    revision = os.environ.get(contract.REVISION_ENV) or _revision(directory)
    receipt = receipts.make_receipt(
        app=declaration.id, kind="repo", revision=revision, clauses=results
    )
    receipts.write_json(state_dir / "repo-receipt.json", receipt)
    _print(results)
    if completed.returncode:
        print(f"check: the test command exited {completed.returncode}", file=sys.stderr)
        return 1
    return 0 if all(value["result"] == "pass" for value in results.values()) else 1


@dataclass
class HostTarget:
    declaration: Declaration
    row: AppRow
    binding: Binding
    machine: str
    api: serve.LocalAPI
    systemd_dir: Path
    kit_command: str
    user: str

    @property
    def app_id(self) -> str:
        return self.declaration.id

    @property
    def state_dir(self) -> Path:
        return self.binding.app_state_dir(self.app_id, self.machine)

    @property
    def unit(self) -> str:
        return f"{self.app_id}.service"

    @property
    def upstream(self) -> str:
        return f"http://127.0.0.1:{self.row.serve_port}"


def _systemctl(*args: str) -> str:
    completed = subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if args[0] in {"reset-failed", "restart", "start"} and completed.returncode:
        raise ServiceError(f"systemctl --user {shlex.join(args)} failed")
    return completed.stdout.strip()


def _main_pid(target: HostTarget) -> int:
    value = _systemctl("show", target.unit, "-p", "MainPID", "--value")
    return int(value) if value.isdigit() else 0


def _healthy(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if fetch(f"http://127.0.0.1:{port}/healthz", timeout=2).status in (
                200,
                503,
            ):
                return True
        except FetchError:
            pass
        time.sleep(0.25)
    return False


def _replaced(target: HostTarget, previous: int) -> bool:
    deadline = time.monotonic() + RECOVERY_SECONDS
    while time.monotonic() < deadline:
        if _main_pid(target) not in (0, previous):
            return _healthy(target.row.port, max(deadline - time.monotonic(), 0.5))
        time.sleep(0.1)
    return False


def _listeners(pid: int) -> set[tuple[str, int]]:
    inodes = set()
    try:
        for entry in os.scandir(f"/proc/{pid}/fd"):
            target = os.readlink(entry.path)
            if target.startswith("socket:["):
                inodes.add(target[8:-1])
    except OSError:
        return set()
    found = set()
    for table, width in (("/proc/net/tcp", 4), ("/proc/net/tcp6", 16)):
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if fields[3] != "0A" or fields[9] not in inodes:
                continue
            address, port = fields[1].split(":")
            raw = bytes.fromhex(address)
            if width == 4:
                host = socket.inet_ntop(socket.AF_INET, raw[::-1])
            else:
                host = socket.inet_ntop(
                    socket.AF_INET6,
                    b"".join(raw[i : i + 4][::-1] for i in range(0, 16, 4)),
                )
            found.add((host, int(port, 16)))
    return found


def _unit_pids(pid: int, unit: str) -> set[int]:
    try:
        lines = (PROC_ROOT / str(pid) / "cgroup").read_text().splitlines()
        group = next(line[3:] for line in lines if line.startswith("0::"))
        parts = Path(group.lstrip("/")).parts
        root = CGROUP_ROOT.joinpath(*parts[: parts.index(unit) + 1])
        members = {
            int(member)
            for listing in root.rglob("cgroup.procs")
            for member in listing.read_text().split()
        }
    except (OSError, StopIteration, ValueError):
        return {pid}
    return members | {pid}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _start_command(target: HostTarget) -> list[str]:
    return [*shlex.split(target.row.exec_wrapper), *target.declaration.start]


def _host_wa1(target: HostTarget) -> dict[str, str]:
    pid = _main_pid(target)
    listening = set().union(
        *(_listeners(member) for member in _unit_pids(pid, target.unit))
    )
    if listening != {("127.0.0.1", target.row.port)}:
        return outcome(
            False,
            f"{target.unit} (pid {pid}) listens on {sorted(listening)}, not only 127.0.0.1:{target.row.port}",
        )
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="tak-refusal-") as scratch:
        environment = {
            **os.environ,
            **dict(target.row.environment),
            contract.PORT_ENV: str(port),
            contract.HOST_ENV: "0.0.0.0",
            contract.STATE_DIR_ENV: scratch,
        }
        try:
            refused = subprocess.run(
                _start_command(target),
                cwd=target.row.repo_path,
                env=environment,
                capture_output=True,
                text=True,
                timeout=REFUSAL_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return outcome(False, "started with 0.0.0.0 the app stayed up")
    with socket.socket() as probe:
        probe.settimeout(0.5)
        opened = probe.connect_ex(("127.0.0.1", port)) == 0
    if refused.returncode == 0 or "0.0.0.0" not in refused.stderr or opened:
        return outcome(False, "started with 0.0.0.0 the app did not exit naming it")
    return outcome(
        True, f"only 127.0.0.1:{target.row.port} listens; 0.0.0.0 is refused"
    )


def _gateway_headers(row: AppRow) -> dict[str, str]:
    key_file = dict(row.environment).get("AIH_GATEWAY_KEY_FILE", "").strip()
    if not key_file:
        return {}
    try:
        key = Path(key_file).expanduser().read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    return {"X-Aih-Gateway": key} if key else {}


def _host_wa2(target: HostTarget) -> dict[str, str]:
    try:
        config, _ = target.api.get_config()
    except serve.Unreachable as exc:
        return outcome(False, str(exc))
    if any((config.get("AllowFunnel") or {}).values()):
        return outcome(False, "Funnel is on for this origin")
    path = target.row.route
    handler = serve.handler_at(config, path)
    if target.row.root:
        if handler != {"Proxy": target.upstream}:
            return outcome(False, f"{path} maps to {handler!r}, not {target.upstream}")
        for (web_key, other), value in serve.handlers(config).items():
            mapped = other == path and web_key.endswith(serve.APPS_LISTENER)
            if not mapped and serve._port_of(value.get("Proxy")) == target.row.port:
                return outcome(
                    False, f"{web_key}{other} also maps to port {target.row.port}"
                )
        return outcome(True, f"{path} -> {target.upstream} only, Funnel off")
    if handler is not None:
        return outcome(
            False,
            f"direct Serve path {path} is open without sign-in ({handler!r}); route through apps-gateway only",
        )
    for (web_key, other), value in serve.handlers(config).items():
        if serve._port_of(value.get("Proxy")) == target.row.port:
            return outcome(
                False,
                f"{web_key}{other} maps directly to port {target.row.port} without sign-in",
            )
    if serve.handler_at(config, contract.ROOT_PATH) is None:
        return outcome(
            False,
            f"no root gateway mapping at {contract.ROOT_PATH}; {path} is not reachable through apps-gateway",
        )
    return outcome(
        True,
        f"no direct Serve path for {path} or port {target.row.port}; routed through gateway, Funnel off",
    )


def _host_wa7(target: HostTarget) -> dict[str, str]:
    if _systemctl("is-enabled", target.unit) != "enabled":
        return outcome(False, f"{target.unit} is not enabled")
    shown = _systemctl("show", target.unit, *(f"-p{name}" for name in UNIT_PROPERTIES))
    values = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
    for name, wanted in UNIT_PROPERTIES.items():
        if values.get(name) != wanted:
            return outcome(
                False, f"{target.unit} {name}={values.get(name)!r}, not {wanted}"
            )
    linger = subprocess.run(
        ["loginctl", "show-user", target.user, "-p", "Linger", "--value"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    ).stdout.strip()
    if linger != "yes":
        return outcome(False, f"linger is {linger or 'unknown'} for {target.user}")
    if not _healthy(target.row.port, RECOVERY_SECONDS):
        return outcome(False, "the app does not answer /healthz")
    pid = _main_pid(target)
    try:
        owner = pwd.getpwuid(os.stat(f"/proc/{pid}").st_uid).pw_name
    except (OSError, KeyError):
        owner = "unknown"
    if owner != target.user:
        return outcome(False, f"pid {pid} runs as {owner}, not {target.user}")
    _systemctl("reset-failed", target.unit)
    os.kill(pid, 9)
    if not _replaced(target, pid):
        return outcome(
            False, f"after kill -9 the app was not back within {RECOVERY_SECONDS:g} s"
        )
    return outcome(
        True, f"{target.unit} enabled with the WA-7 directives and back after kill -9"
    )


def _host_wa8(target: HostTarget) -> dict[str, str]:
    timer = f"{target.app_id}-health.timer"
    enabled, active = _systemctl("is-enabled", timer), _systemctl("is-active", timer)
    return outcome(
        enabled == "enabled" and active == "active",
        f"{timer} is {enabled} and {active}",
    )


def _context(target: HostTarget) -> Context:
    return Context(
        target.declaration,
        target.row,
        target.binding,
        target.machine,
        target.kit_command,
        target.user,
    )


def _host_wa9(target: HostTarget) -> dict[str, str]:
    files = render(_context(target))
    for name in (
        target.unit,
        f"{target.app_id}-health.service",
        f"{target.app_id}-health.timer",
    ):
        installed = target.systemd_dir / name
        try:
            if installed.read_bytes() != files[name]:
                return outcome(False, f"{installed} differs from a fresh generation")
        except OSError:
            return outcome(False, f"{installed} is not installed")
    try:
        config, _ = target.api.get_config()
    except serve.Unreachable as exc:
        return outcome(False, str(exc))
    if target.row.root:
        if serve.handler_at(config, target.row.route) != {"Proxy": target.upstream}:
            return outcome(
                False, "the live Serve mapping differs from the generated one"
            )
        return outcome(
            True, "the installed units and the live mapping match a fresh generation"
        )
    if serve.handler_at(config, target.row.route) is not None:
        return outcome(
            False,
            f"direct Serve mapping at {target.row.route} exists; non-root apps must route through apps-gateway only",
        )
    return outcome(
        True,
        "the installed units and gateway-only Serve state match a fresh generation",
    )


def _upstream_scope(
    port: int, app_id: str, headers: Mapping[str, str] | None = None
) -> tuple[object, object] | None:
    site = Site(f"http://127.0.0.1:{port}/", app_id, headers=dict(headers or {}))
    try:
        href = site.links().manifest
        if not href:
            return None
        path = urlsplit(urljoin(f"/{app_id}/", href)).path.removeprefix(f"/{app_id}")
        manifest = json.loads(site.get(path.lstrip("/")).body)
    except (FetchError, ValueError):
        return None
    return manifest.get("start_url"), manifest.get("scope")


def _host_wa12(target: HostTarget) -> dict[str, str]:
    headers = _gateway_headers(target.row)
    before = _upstream_scope(target.row.port, target.app_id, headers=headers)
    if before is None:
        return outcome(False, "the upstream serves no manifest")
    previous = _main_pid(target)
    _systemctl("reset-failed", target.unit)
    _systemctl("restart", target.unit)
    if not _replaced(target, previous):
        return outcome(False, "the app did not answer after a restart")
    after = _upstream_scope(target.row.port, target.app_id, headers=headers)
    if after != before:
        return outcome(
            False,
            f"the manifest scope changed from {before} to {after} after a restart",
        )
    if render(_context(target)) != render(_context(target)):
        return outcome(
            False, "a redeploy of the same declaration changes the generated files"
        )
    return outcome(
        True, f"start_url and scope stay {before} across a restart and a redeploy"
    )


def _shell_health(target: HostTarget) -> tuple[str | None, str]:
    root_row = next(
        (
            row
            for row in target.binding.rows
            if row.root and target.machine in row.machines
        ),
        None,
    )
    if root_row is not None:
        shell = f"http://127.0.0.1:{root_row.port}"
        headers = _gateway_headers(root_row)
    else:
        try:
            config, _ = target.api.get_config()
        except serve.Unreachable as exc:
            return None, str(exc)
        shell = (serve.handler_at(config, contract.ROOT_PATH) or {}).get("Proxy")
        if not shell:
            return None, f"no shell is served at {contract.ROOT_PATH}"
        headers = {}
    url = f"{shell.rstrip('/')}{contract.SHELL_APPS_PATH}"
    try:
        listed = json.loads(fetch(url, headers=headers).body)
        row = next(item for item in listed if item.get("id") == target.app_id)
    except (FetchError, ValueError, TypeError, AttributeError) as exc:
        return None, f"{url} gave no app list: {exc}"
    except StopIteration:
        return None, f"{url} does not list {target.app_id}"
    return str(row.get("health")), url


def _host_wa13(target: HostTarget) -> dict[str, str]:
    if target.row.root:
        return outcome(
            True,
            "the root app is the shell: it serves the registry and owns the one service worker",
        )
    try:
        path = target.binding.registry_path(target.machine)
        row = registry.find(registry.load(path), target.app_id)
    except (BindingError, registry.RegistryError) as exc:
        return outcome(False, str(exc))
    if row is None:
        return outcome(False, f"{path} has no {target.app_id} row")
    problem = registry.validate_row(row)
    if problem is not None:
        return outcome(False, f"the {target.app_id} row in {path} {problem}")
    if row != registry_entry(target.declaration, target.row):
        return outcome(
            False, f"the {target.app_id} row in {path} differs from the generated row"
        )
    health, source = _shell_health(target)
    if health != "healthy":
        detail = (
            source if health is None else f"{source} reports {target.app_id} {health}"
        )
        return outcome(False, detail)
    return outcome(
        True, f"{path} holds the generated row and {source} reports it healthy"
    )


HOST_CHECKS: dict[str, Callable[[HostTarget], dict[str, str]]] = {
    "WA-1": _host_wa1,
    "WA-2": _host_wa2,
    "WA-9": _host_wa9,
    "WA-13": _host_wa13,
    "WA-8": _host_wa8,
    "WA-12": _host_wa12,
    "WA-7": _host_wa7,
}


def _started_at(pid: int) -> str | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        boot = next(
            int(line.split()[1])
            for line in Path("/proc/stat").read_text().splitlines()
            if line.startswith("btime")
        )
    except (OSError, IndexError, StopIteration, ValueError):
        return None
    seconds = boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _recover_service(target: HostTarget) -> None:
    repair = (
        f"systemctl --user reset-failed {target.unit} && "
        f"systemctl --user start {target.unit}"
    )
    try:
        if _systemctl("is-active", target.unit) == "active":
            return
        _systemctl("reset-failed", target.unit)
        _systemctl("start", target.unit)
        if _systemctl("is-active", target.unit) != "active":
            raise ServiceError("the unit is still down")
    except (OSError, subprocess.SubprocessError, ServiceError) as exc:
        raise ServiceError(
            f"{target.unit} could not be restored; repair with: {repair}"
        ) from exc


def _host_probes(target: HostTarget, lock_timeout: float) -> dict[str, dict[str, str]]:
    clauses = ("WA-12", "WA-7")
    lock = Path("/tmp") / f"tailnet-app-kit-{os.getuid()}" / f"{target.unit}.check.lock"
    with serve.host_lock(lock, lock_timeout) as acquired:
        if not acquired:
            return {
                clause: outcome(
                    False,
                    f"another check holds the lock for {target.unit}; "
                    f"timed out after {lock_timeout:g} s; nothing was changed",
                )
                for clause in clauses
            }
        if _systemctl("is-active", target.unit) != "active":
            return {
                clause: outcome(False, f"{target.unit} was already down; not started")
                for clause in clauses
            }
        results = {}
        for clause in clauses:
            try:
                try:
                    results[clause] = HOST_CHECKS[clause](target)
                finally:
                    _recover_service(target)
            except (ServiceError, OSError, subprocess.SubprocessError) as exc:
                detail = (
                    str(exc) if isinstance(exc, ServiceError) else type(exc).__name__
                )
                results[clause] = outcome(False, f"{target.unit}: {detail}")
            if _systemctl("is-active", target.unit) != "active":
                for remaining in clauses:
                    results.setdefault(remaining, results[clause])
                break
        return results


def run_host(target: HostTarget, *, lock_timeout: float = 60.0) -> int:
    results = _host_probes(target, lock_timeout)
    results.update(
        (clause, check(target))
        for clause, check in HOST_CHECKS.items()
        if clause not in results
    )
    ordered = {clause: results[clause] for clause in contract.clauses_of_kind("host")}
    pid = _main_pid(target)
    started = _started_at(pid) if pid else None
    if started is None:
        try:
            mtime = (target.state_dir / "app.pid").stat().st_mtime
            started = datetime.fromtimestamp(mtime, UTC).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            )
        except OSError:
            started = receipts.now()
    try:
        health = fetch(f"http://127.0.0.1:{target.row.port}/healthz")
        revision = str(json.loads(health.body).get("revision", "unknown"))
    except (FetchError, ValueError, AttributeError):
        revision = "unknown"
    receipt = receipts.make_receipt(
        app=target.app_id,
        kind="host",
        revision=revision,
        clauses=ordered,
        started_at=started,
    )
    receipts.write_json(target.state_dir / "host-receipt.json", receipt)
    _print(ordered)
    return 0 if all(value["result"] == "pass" for value in ordered.values()) else 1


def load_host_target(
    binding: Binding,
    app_id: str,
    machine: str,
    socket_path: str,
    systemd_dir: Path,
    kit_command: str,
    user: str,
) -> HostTarget:
    row = binding.row(app_id, machine)
    declaration = load_row_declaration(row)
    return HostTarget(
        declaration,
        row,
        binding,
        machine,
        serve.LocalAPI(socket_path),
        systemd_dir,
        kit_command,
        user,
    )
