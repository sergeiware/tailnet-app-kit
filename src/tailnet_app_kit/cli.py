from __future__ import annotations

import argparse
import getpass
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__
from .declaration import (
    BindingError,
    DeclarationError,
    load_binding,
    load_declaration,
    load_row_declaration,
)

USAGE_EXIT = 2
ICONS_BIN = "tailnet-app-kit-icons"


def _fail(message: str, code: int = USAGE_EXIT) -> int:
    print(f"tailnet-app-kit: {message}", file=sys.stderr)
    return code


def _kit_command() -> str:
    return shutil.which("tailnet-app-kit") or "tailnet-app-kit"


def _generate(args: argparse.Namespace) -> int:
    from .generate import Context, render, write

    try:
        binding = load_binding(args.binding)
        declaration = load_declaration(args.declaration)
        row = binding.row(declaration.id, args.machine)
        context = Context(
            declaration=declaration,
            row=row,
            binding=binding,
            machine=args.machine,
            kit_command=args.kit_command or _kit_command(),
            user=args.user or getpass.getuser(),
        )
        files = render(context)
    except (BindingError, DeclarationError) as exc:
        return _fail(str(exc))
    out = args.out or binding.app_state_dir(declaration.id, args.machine) / "generated"
    for path in write(files, out):
        print(f"wrote {path}")
    return 0


def _serve(args: argparse.Namespace) -> int:
    from . import serve

    try:
        binding = load_binding(args.binding)
        row = binding.row(args.app, args.machine)
        state_dir = binding.app_state_dir(args.app, args.machine)
        lock_path = binding.lock_path(args.machine)
    except BindingError as exc:
        return _fail(str(exc))
    if args.serve_command == "apply":
        outcome = serve.apply(
            serve.LocalAPI(args.socket),
            app_id=args.app,
            port=row.port,
            state_dir=state_dir,
            lock_path=lock_path,
            lock_timeout=args.lock_timeout,
            root=row.root,
            front_port=row.front_port,
            allow_direct_serve=args.allow_direct_serve,
        )
    else:
        outcome = serve.remove(
            serve.LocalAPI(args.socket),
            app_id=args.app,
            port=row.port,
            state_dir=state_dir,
            lock_path=lock_path,
            lock_timeout=args.lock_timeout,
            root=row.root,
            front_port=row.front_port,
        )
    stream = sys.stdout if outcome.code == 0 else sys.stderr
    print(f"serve {args.serve_command}: {outcome.message}", file=stream)
    return outcome.code


def _registry(args: argparse.Namespace) -> int:
    from . import registry
    from .generate import registry_entry

    try:
        binding = load_binding(args.binding)
        row = binding.row(args.app, args.machine)
        path = binding.registry_path(args.machine)
        lock_path = binding.lock_path(args.machine)
        if args.registry_command == "apply" and not row.root:
            declaration = load_row_declaration(row)
    except (BindingError, DeclarationError) as exc:
        return _fail(str(exc))
    if args.registry_command == "apply" and row.root:
        print(
            f"registry apply: {args.app} is the shell and has no registry row; nothing was changed"
        )
        return 0
    if args.registry_command == "apply":
        outcome = registry.apply(
            path,
            registry_entry(declaration, row),
            lock_path=lock_path,
            lock_timeout=args.lock_timeout,
        )
    else:
        outcome = registry.remove(
            path, args.app, lock_path=lock_path, lock_timeout=args.lock_timeout
        )
    stream = sys.stdout if outcome.code == 0 else sys.stderr
    print(f"registry {args.registry_command}: {outcome.message}", file=stream)
    return outcome.code


def _platform() -> str:
    return "macos" if sys.platform == "darwin" else "linux"


def _health_probe(args: argparse.Namespace) -> int:
    from . import health

    try:
        binding = load_binding(args.binding)
        row = binding.row(args.app, args.machine)
        declaration = load_row_declaration(row)
        state_dir = binding.app_state_dir(args.app, args.machine)
    except (BindingError, DeclarationError) as exc:
        return _fail(str(exc))
    result = health.run(
        health.Target(
            app_id=args.app,
            port=row.port,
            state_dir=state_dir,
            threshold=declaration.health_failures_before_restart,
            alert_command=row.alert_command,
            platform=args.platform or _platform(),
        )
    )
    print(
        f"health-probe {args.app}: {'pass' if result.passed else 'fail'}: {result.detail}"
    )
    return 0 if result.passed else 1


def _check(args: argparse.Namespace) -> int:
    from . import check

    if args.url:
        if args.repo or args.host:
            return _fail("check URL cannot be combined with --repo or --host")
        if args.out is None:
            return _fail("check <url> needs --out FILE")
        return check.run_remote(args.url, args.out, app_id=args.app)
    if args.repo == args.host:
        return _fail("check needs exactly one of <url>, --repo or --host")
    if not (args.binding and args.machine):
        return _fail("check --repo and --host need --binding and --machine")
    try:
        binding = load_binding(args.binding)
        if args.repo:
            directory = (args.dir or Path.cwd()).resolve()
            declaration = load_declaration(directory / "webapp.toml")
            binding.row(declaration.id, args.machine)
            command = args.test_command or (
                f"{sys.executable} -m pytest -p tailnet_app_kit.pytest_plugin"
            )
            return check.run_repo(
                declaration=declaration,
                directory=directory,
                state_dir=binding.app_state_dir(declaration.id, args.machine),
                test_command=shlex.split(command),
            )
        if not args.app:
            return _fail("check --host needs --app")
        target = check.load_host_target(
            binding,
            args.app,
            args.machine,
            args.socket,
            args.systemd_dir,
            args.kit_command or _kit_command(),
            args.user or getpass.getuser(),
        )
    except (BindingError, DeclarationError) as exc:
        return _fail(str(exc))
    return check.run_host(target, lock_timeout=args.lock_timeout)


def _icons_command(directory: Path, override: str | None) -> list[str] | None:
    if override:
        return shlex.split(override)
    local = directory / "node_modules" / ".bin" / ICONS_BIN
    if local.is_file():
        return [str(local)]
    found = shutil.which(ICONS_BIN)
    return [found] if found else None


def _icons(args: argparse.Namespace) -> int:
    directory = (args.dir or Path.cwd()).resolve()
    command = _icons_command(directory, args.icons_command)
    if command is None:
        return _fail(
            f"{ICONS_BIN} is not installed in {directory / 'node_modules'} or on PATH; "
            "add @tailnet-app-kit/core with npm, since icons need Node at authoring time"
        )
    argv = [*command, "--dir", str(directory), *(["--check"] if args.check else [])]
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, timeout=600, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _fail(f"cannot run {command[0]}: {exc}")
    sys.stdout.write(completed.stdout)
    sys.stderr.write(completed.stderr)
    return completed.returncode


def _binding_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--binding", type=Path, required=True)
    parser.add_argument("--machine", required=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tailnet-app-kit")
    parser.add_argument(
        "--version", action="version", version=f"tailnet-app-kit {__version__}"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    generate = commands.add_parser("generate")
    generate.add_argument("--declaration", type=Path, required=True)
    _binding_args(generate)
    generate.add_argument("--out", type=Path)
    generate.add_argument("--kit-command")
    generate.add_argument("--user")
    generate.set_defaults(handler=_generate)

    serve_parser = commands.add_parser("serve")
    serve_commands = serve_parser.add_subparsers(dest="serve_command", required=True)
    for name in ("apply", "remove"):
        sub = serve_commands.add_parser(name)
        sub.add_argument("--app", required=True)
        _binding_args(sub)
        sub.add_argument("--socket", default="/var/run/tailscale/tailscaled.sock")
        sub.add_argument("--lock-timeout", type=float, default=60.0)
        if name == "apply":
            sub.add_argument(
                "--allow-direct-serve",
                action="store_true",
                help="explicitly allow publishing a non-root app outside the sign-in gateway",
            )
        sub.set_defaults(handler=_serve)

    registry_parser = commands.add_parser("registry")
    registry_commands = registry_parser.add_subparsers(
        dest="registry_command", required=True
    )
    for name in ("apply", "remove"):
        sub = registry_commands.add_parser(name)
        sub.add_argument("--app", required=True)
        _binding_args(sub)
        sub.add_argument("--lock-timeout", type=float, default=60.0)
        sub.set_defaults(handler=_registry)

    probe = commands.add_parser("health-probe")
    probe.add_argument("--app", required=True)
    _binding_args(probe)
    probe.add_argument("--platform", choices=("linux", "macos"))
    probe.set_defaults(handler=_health_probe)

    icons = commands.add_parser("icons")
    icons.add_argument("--check", action="store_true")
    icons.add_argument("--dir", type=Path)
    icons.add_argument("--icons-command")
    icons.set_defaults(handler=_icons)

    checker = commands.add_parser("check")
    checker.add_argument("url", nargs="?", help="site URL: /<id>/, or / with --app ID")
    checker.add_argument("--out", type=Path)
    checker.add_argument("--repo", action="store_true")
    checker.add_argument("--host", action="store_true")
    checker.add_argument("--lock-timeout", type=float, default=60.0)
    checker.add_argument(
        "--app",
        metavar="ID",
        help="app id for a root URL; must match the id in a pathed URL",
    )
    checker.add_argument("--binding", type=Path)
    checker.add_argument("--machine")
    checker.add_argument("--dir", type=Path)
    checker.add_argument("--test-command")
    checker.add_argument("--socket", default="/var/run/tailscale/tailscaled.sock")
    checker.add_argument(
        "--systemd-dir", type=Path, default=Path.home() / ".config" / "systemd" / "user"
    )
    checker.add_argument("--kit-command")
    checker.add_argument("--user")
    checker.set_defaults(handler=_check)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.handler(args)
