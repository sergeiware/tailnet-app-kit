from __future__ import annotations

import contextlib
import copy
import fcntl
import http.client
import json
import os
import socket
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .contract import ROOT_PATH

DEFAULT_SOCKET = "/var/run/tailscale/tailscaled.sock"
CONFIG_PATH = "/localapi/v0/serve-config"
STATUS_PATH = "/localapi/v0/status"
LOCK_TIMEOUT_SECONDS = 60.0
APPS_LISTENER = ":443"

OK = 0
CONFLICT = 3
LOCKED = 4
CHANGED_OUTSIDE = 5
UNDONE = 6
UNDO_FAILED = 7
SOCKET_UNAVAILABLE = 8


class Unreachable(Exception):
    pass


@dataclass(frozen=True)
class Outcome:
    code: int
    message: str


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("local-tailscaled.sock", timeout=timeout)
        self.socket_path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


class LocalAPI:
    def __init__(self, socket_path: str, timeout: float = 10.0) -> None:
        self.socket_path = socket_path
        self.timeout = timeout

    def check_socket(self) -> str | None:
        if not os.path.exists(self.socket_path):
            return f"LocalAPI socket {self.socket_path} does not exist"
        if not os.access(self.socket_path, os.R_OK | os.W_OK):
            return f"LocalAPI socket {self.socket_path} is not writable by this account"
        return None

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = _UnixConnection(self.socket_path, self.timeout)
        try:
            connection.request(
                method,
                path,
                body=body,
                headers={"Sec-Tailscale": "localapi", **(headers or {})},
            )
            response = connection.getresponse()
            data = response.read()
            return (
                response.status,
                {k.lower(): v for k, v in response.getheaders()},
                data,
            )
        except OSError as exc:
            raise Unreachable(f"LocalAPI socket {self.socket_path}: {exc}") from exc
        finally:
            connection.close()

    def get_config(self) -> tuple[dict, str]:
        status, headers, data = self._request("GET", CONFIG_PATH)
        if status != 200:
            raise Unreachable(f"GET {CONFIG_PATH} answered {status}")
        try:
            config = json.loads(data or b"{}") or {}
        except ValueError as exc:
            raise Unreachable(
                f"GET {CONFIG_PATH} returned invalid JSON: {exc}"
            ) from exc
        return config, headers.get("etag", "")

    def post_config(self, config: dict, etag: str) -> int:
        body = json.dumps(config).encode()
        status, _, _ = self._request(
            "POST",
            CONFIG_PATH,
            body=body,
            headers={"Content-Type": "application/json", "If-Match": etag},
        )
        return status

    def dns_name(self) -> str:
        status, _, data = self._request("GET", STATUS_PATH)
        if status != 200:
            raise Unreachable(f"GET {STATUS_PATH} answered {status}")
        name = json.loads(data).get("Self", {}).get("DNSName", "")
        if not name:
            raise Unreachable(f"GET {STATUS_PATH} named no DNSName")
        return name.rstrip(".")


@contextlib.contextmanager
def host_lock(path: Path, timeout: float) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def handlers(config: dict) -> dict[tuple[str, str], dict]:
    found: dict[tuple[str, str], dict] = {}
    for web_key, web in (config.get("Web") or {}).items():
        for path, handler in ((web or {}).get("Handlers") or {}).items():
            found[(web_key, path)] = handler
    return found


def handler_at(config: dict, path: str) -> dict | None:
    for (web_key, handler_path), handler in handlers(config).items():
        if web_key.endswith(APPS_LISTENER) and handler_path == path:
            return handler
    return None


def _port_of(proxy: object) -> int | None:
    if not isinstance(proxy, str) or not proxy:
        return None
    target = proxy if "://" in proxy else f"http://{proxy}"
    try:
        return urlsplit(target).port
    except ValueError:
        return None


def _others(config: dict, path: str) -> dict[tuple[str, str], dict]:
    return {
        key: value
        for key, value in handlers(config).items()
        if key[1] != path or not key[0].endswith(APPS_LISTENER)
    }


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True)


def _changed_others(before: dict, after: dict, path: str) -> list[str]:
    old, new = _others(before, path), _others(after, path)
    return sorted(
        f"{key[0]}{key[1]}"
        for key in set(old) | set(new)
        if _canonical(old.get(key)) != _canonical(new.get(key))
    )


def _set_handler(
    config: dict, path: str, handler: dict | None, web_key: str | None
) -> dict:
    result = copy.deepcopy(config)
    webs = result.setdefault("Web", {})
    for key in [key for key in webs if key.endswith(APPS_LISTENER)]:
        current = (webs[key] or {}).get("Handlers") or {}
        if path in current:
            del current[path]
            if not current:
                del webs[key]
    if handler is not None and web_key is not None:
        webs.setdefault(web_key, {}).setdefault("Handlers", {})[path] = handler
        result.setdefault("TCP", {}).setdefault(web_key.rsplit(":", 1)[1], {})[
            "HTTPS"
        ] = True
    if not webs:
        del result["Web"]
    return result


def _key_of(config: dict, path: str) -> str | None:
    for web_key, handler_path in handlers(config):
        if web_key.endswith(APPS_LISTENER) and handler_path == path:
            return web_key
    return None


def _web_key(config: dict, api: LocalAPI) -> str:
    for key in config.get("Web") or {}:
        if key.endswith(APPS_LISTENER):
            return key
    return f"{api.dns_name()}{APPS_LISTENER}"


def _save(path: Path, config: dict, etag: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"etag": etag, "config": config}, indent=2, sort_keys=True) + "\n"
    )


class _Run:
    def __init__(
        self,
        api: LocalAPI,
        app_id: str,
        port: int,
        state_dir: Path,
        root: bool,
        front_port: int | None,
    ) -> None:
        self.api = api
        self.path = ROOT_PATH if root else f"/{app_id}"
        self.upstream = f"http://127.0.0.1:{port if front_port is None else front_port}"
        self.port = port
        self.before_file = state_dir / "serve-before.json"
        self.after_file = state_dir / "serve-after.json"
        self.state_dir = state_dir

    def snapshot(self) -> tuple[dict, str]:
        config, etag = self.api.get_config()
        _save(self.before_file, config, etag)
        return config, etag

    def conflicts(self, config: dict) -> str | None:
        current = handler_at(config, self.path)
        if current is not None and current.get("Proxy") != self.upstream:
            return f"{self.path} maps to {current.get('Proxy') or current!r}, not {self.upstream}"
        for (web_key, path), handler in _others(config, self.path).items():
            if _port_of(handler.get("Proxy")) == self.port:
                return f"{web_key}{path} maps to port {self.port}, which {self.path} needs for {self.upstream}"
        return None

    def undo(self, before: dict, step: str, code: int) -> Outcome:
        try:
            fresh, etag = self.api.get_config()
            original = handler_at(before, self.path)
            web_key = _key_of(before, self.path) if original is not None else None
            restored = _set_handler(fresh, self.path, original, web_key)
            status = self.api.post_config(restored, etag)
            final, final_etag = self.api.get_config()
            _save(self.after_file, final, final_etag)
        except Unreachable as exc:
            return self.undo_failed(f"{step}; undo failed: {exc}")
        if status // 100 != 2:
            return self.undo_failed(f"{step}; undo POST answered {status}")
        if _canonical(handler_at(final, self.path)) != _canonical(
            handler_at(before, self.path)
        ):
            return self.undo_failed(
                f"{step}; after the undo {self.path} still differs from the snapshot"
            )
        return Outcome(code, f"{step}; undid {self.path}")

    def undo_failed(self, message: str) -> Outcome:
        return Outcome(
            UNDO_FAILED,
            f"{message}; recover from {self.before_file} and {self.after_file}",
        )

    def verify(self, before: dict, expected: dict | None, label: str) -> Outcome:
        try:
            after, etag = self.api.get_config()
        except Unreachable as exc:
            return self.undo(before, f"{label} read failed: {exc}", UNDONE)
        _save(self.after_file, after, etag)
        if _canonical(handler_at(after, self.path)) != _canonical(expected):
            shown = (
                "still shows" if expected is None else "does not show the mapping for"
            )
            return self.undo(
                before, f"step 5: the {label} read {shown} {self.path}", UNDONE
            )
        changed = _changed_others(before, after, self.path)
        if changed:
            return self.undo(
                before,
                f"step 7: handler {', '.join(changed)} changed outside this command and was left as found",
                CHANGED_OUTSIDE,
            )
        return Outcome(
            OK, f"{self.path} -> {expected['Proxy'] if expected else 'removed'}"
        )

    def write(
        self, before: dict, etag: str, new: dict, expected: dict | None, label: str
    ) -> Outcome:
        try:
            status = self.api.post_config(new, etag)
        except Unreachable as exc:
            return self.undo(before, f"step 4: the {label} write failed: {exc}", UNDONE)
        if status == 412:
            return Outcome(
                CHANGED_OUTSIDE,
                "step 4: the Serve config changed since the snapshot (412); nothing was written",
            )
        if status // 100 != 2:
            return self.undo(
                before, f"step 4: the {label} write answered {status}", UNDONE
            )
        return self.verify(before, expected, label)


def _guarded(api: LocalAPI, lock_path: Path, lock_timeout: float, action) -> Outcome:
    with host_lock(lock_path, lock_timeout) as acquired:
        if not acquired:
            return Outcome(
                LOCKED, f"another command holds {lock_path}; nothing was changed"
            )
        problem = api.check_socket()
        if problem is not None:
            return Outcome(SOCKET_UNAVAILABLE, f"{problem}; nothing was changed")
        try:
            return action()
        except Unreachable as exc:
            return Outcome(SOCKET_UNAVAILABLE, f"{exc}; nothing was changed")


def apply(
    api: LocalAPI,
    *,
    app_id: str,
    port: int,
    state_dir: Path,
    lock_path: Path,
    lock_timeout: float = LOCK_TIMEOUT_SECONDS,
    root: bool = False,
    front_port: int | None = None,
    allow_direct_serve: bool = False,
) -> Outcome:
    if not root and not allow_direct_serve:
        return Outcome(
            CONFLICT,
            f"/{app_id} is a non-root app; serve it behind the sign-in gateway "
            "instead of publishing a direct tailscale serve path "
            "(pass --allow-direct-serve only for an explicit non-gateway setup)",
        )
    run = _Run(api, app_id, port, state_dir, root, front_port)

    def action() -> Outcome:
        before, etag = run.snapshot()
        conflict = run.conflicts(before)
        if conflict is not None:
            return Outcome(CONFLICT, f"{conflict}; nothing was changed")
        if handler_at(before, run.path) is not None:
            return Outcome(
                OK, f"{run.path} already maps to {run.upstream}; nothing was changed"
            )
        expected = {"Proxy": run.upstream}
        new = _set_handler(before, run.path, expected, _web_key(before, api))
        return run.write(before, etag, new, expected, "post-apply")

    return _guarded(api, lock_path, lock_timeout, action)


def remove(
    api: LocalAPI,
    *,
    app_id: str,
    port: int,
    state_dir: Path,
    lock_path: Path,
    lock_timeout: float = LOCK_TIMEOUT_SECONDS,
    root: bool = False,
    front_port: int | None = None,
) -> Outcome:
    run = _Run(api, app_id, port, state_dir, root, front_port)

    def action() -> Outcome:
        before, etag = run.snapshot()
        current = handler_at(before, run.path)
        if current is None:
            return Outcome(OK, f"{run.path} is not mapped; nothing was changed")
        if current.get("Proxy") != run.upstream:
            return Outcome(
                CONFLICT,
                f"{run.path} maps to {current.get('Proxy') or current!r}, not {run.upstream}; nothing was changed",
            )
        new = _set_handler(before, run.path, None, None)
        return run.write(before, etag, new, None, "post-remove")

    return _guarded(api, lock_path, lock_timeout, action)
