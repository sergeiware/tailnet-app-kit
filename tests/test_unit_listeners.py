from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from tailnet_app_kit import check
from tailnet_app_kit_test_helpers import free_port

UNIT = "fleet-ops.service"
GROUP = f"user.slice/app.slice/{UNIT}"
LISTEN = """
import socket, sys
held = [socket.create_server((host, int(port))) for host, port in
        (pair.split("=") for pair in sys.argv[1:])]
print("ready", flush=True)
sys.stdin.read()
"""


class Unit:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.main = os.getpid()
        self.port = free_port()
        self.children: list[subprocess.Popen[str]] = []
        self.group = root / "cgroup" / GROUP
        self.group.mkdir(parents=True)
        self.membership = root / "membership" / str(self.main)
        self.membership.mkdir(parents=True)
        (self.membership / "cgroup").write_text(f"0::/{GROUP}\n")
        monkeypatch.setattr(check, "CGROUP_ROOT", root / "cgroup")
        monkeypatch.setattr(check, "PROC_ROOT", root / "membership")
        monkeypatch.setattr(check, "_main_pid", lambda target: self.main)
        self.target = SimpleNamespace(
            unit=UNIT,
            row=SimpleNamespace(
                port=self.port,
                repo_path=str(root),
                environment=(),
                exec_wrapper=f"{sys.executable} -c",
            ),
            declaration=SimpleNamespace(start=("import sys; sys.exit('0.0.0.0')",)),
        )

    def child(self, *binds: str, group: str = "") -> None:
        process = subprocess.Popen(
            [sys.executable, "-c", LISTEN, *binds],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.children.append(process)
        assert process.stdout is not None
        assert process.stdout.readline() == "ready\n"
        listing = self.group / group / "cgroup.procs"
        listing.parent.mkdir(exist_ok=True)
        with listing.open("a") as handle:
            handle.write(f"{process.pid}\n")

    def close(self) -> None:
        for process in self.children:
            process.communicate()


@pytest.fixture
def unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Unit]:
    service = Unit(tmp_path, monkeypatch)
    yield service
    service.close()


@pytest.mark.parametrize("group", ["", "nested"])
def test_given_a_wrapper_whose_child_listens_when_wa1_runs_then_it_passes(unit, group):
    unit.child(f"127.0.0.1={unit.port}", group=group)
    found = check._host_wa1(unit.target)
    assert found["result"] == "pass", found


def test_given_a_second_child_on_another_port_when_wa1_runs_then_it_fails(unit):
    other = free_port()
    unit.child(f"127.0.0.1={unit.port}")
    unit.child(f"127.0.0.1={other}")
    found = check._host_wa1(unit.target)
    assert found["result"] == "fail"
    assert str(other) in found["detail"]


def test_given_a_child_on_every_address_when_wa1_runs_then_it_fails(unit):
    unit.child(f"0.0.0.0={unit.port}")
    assert check._host_wa1(unit.target)["result"] == "fail"


def test_given_a_listener_outside_the_unit_when_wa1_runs_then_it_does_not_count(unit):
    unit.child(f"127.0.0.1={unit.port}")
    (unit.membership / "cgroup").write_text("0::/user.slice/other.service\n")
    found = check._host_wa1(unit.target)
    assert found["result"] == "fail"
    assert "listens on []" in found["detail"]
