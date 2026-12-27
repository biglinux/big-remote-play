"""Inside the Flatpak, what is installed and what runs is asked of the computer, not of the sandbox."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from big_remote_play.guest import moonlight_client
from big_remote_play.host import sunshine_manager
from big_remote_play.utils import dependencies, flatpak_host, moonlight_config

REAL_OWN_SUNSHINE_PIDS = sunshine_manager._own_sunshine_pids  # conftest replaces it: no test may reach the developer's Sunshine


@pytest.fixture
def flatpak(monkeypatch, tmp_path):
    """A sandbox whose links to the computer's programs all exist; ``installed`` says which do outside."""
    host = SimpleNamespace(installed=set(), calls=[])

    def run(argv, **_kwargs):
        host.calls.append(argv)
        return SimpleNamespace(returncode=0 if argv[-1] in host.installed else 1, stdout="", stderr="")

    for module in (flatpak_host, sunshine_manager, moonlight_client):
        monkeypatch.setattr(module, "inside_flatpak", lambda: True)
    monkeypatch.setattr(flatpak_host.shutil, "which", lambda name: f"/app/libexec/host-tools/{name}")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "sandbox"))
    monkeypatch.delenv("HOST_XDG_CONFIG_HOME", raising=False)
    return host


def test_link_alone_is_not_an_installed_program(flatpak) -> None:
    flatpak.installed = {"moonlight-qt"}

    assert not dependencies.detect("sunshine").installed
    assert dependencies.detect("moonlight").location == "/app/libexec/host-tools/moonlight-qt"


def test_runtime_program_is_not_asked_of_the_host(flatpak, monkeypatch) -> None:
    monkeypatch.setattr(flatpak_host.shutil, "which", lambda name: f"/usr/bin/{name}")

    assert flatpak_host.host_which("pactl") == "/usr/bin/pactl"
    assert flatpak.calls == []


def test_settings_are_those_of_the_host_programs(flatpak, monkeypatch, tmp_path) -> None:
    assert sunshine_manager.SunshineHost(tmp_path / "own").apps_file() == tmp_path / ".config/sunshine/apps.json"

    monkeypatch.setenv("HOST_XDG_CONFIG_HOME", str(tmp_path / "moved"))
    assert moonlight_config.moonlight_config_paths()[0].parent.parent == tmp_path / "moved"


class HostSunshine:
    """``ps`` and ``pkill`` of a computer where these ``{pid: (uid, state)}`` run."""

    def __init__(self, running: dict[int, tuple[int, str]], dies_of: str = "-TERM"):
        self.running, self.dies_of, self.signals = running, dies_of, []

    def __call__(self, argv, **_kwargs):
        if argv[0] == "ps":
            return SimpleNamespace(returncode=0, stdout="".join(f"{pid:7} {uid:5} {state}\n" for pid, (uid, state) in self.running.items()))
        if argv[0] == "pkill":
            assert argv[2:] == ["-u", str(os.getuid()), "-x", "sunshine"]
            self.signals.append(argv[1])
            if argv[1] == self.dies_of:
                self.running = {pid: row for pid, row in self.running.items() if row[0] != os.getuid()}
        return SimpleNamespace(returncode=0, stdout="")


def _host(monkeypatch, tmp_path, computer: HostSunshine) -> sunshine_manager.SunshineHost:
    monkeypatch.setattr(subprocess, "run", computer)
    monkeypatch.setattr(sunshine_manager, "_own_sunshine_pids", REAL_OWN_SUNSHINE_PIDS)
    return sunshine_manager.SunshineHost(tmp_path)


def test_running_sunshine_is_seen_and_stopped(flatpak, monkeypatch, tmp_path) -> None:
    computer = HostSunshine({4321: (os.getuid(), "S"), 99: (os.getuid() + 1, "S")})
    host = _host(monkeypatch, tmp_path, computer)

    assert host.is_running()
    assert host.stop()
    assert not host.is_running()
    assert computer.signals == ["-TERM"]


@pytest.mark.parametrize("row", [(os.getuid(), "Z"), (os.getuid() + 1, "S")])
def test_exited_or_foreign_sunshine_does_not_count(flatpak, monkeypatch, tmp_path, row) -> None:
    assert not _host(monkeypatch, tmp_path, HostSunshine({4321: row})).is_running()


def test_sunshine_that_stays_is_not_started_again(flatpak, monkeypatch, tmp_path) -> None:
    computer = HostSunshine({4321: (os.getuid(), "S")}, dies_of="")
    host = _host(monkeypatch, tmp_path, computer)
    clock = iter(range(0, 1000, 20))
    monkeypatch.setattr(sunshine_manager.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(host, "start", lambda: pytest.fail("started beside the one that did not stop"))

    assert not host.stop()
    assert host.restart()[0] is False
    assert computer.signals == ["-TERM", "-KILL"] * 2


@pytest.mark.parametrize(
    "command,kill,asked,signal",
    [
        (["/app/libexec/host-tools/flatpak", "run", moonlight_client.FLATPAK_ID], False, ["flatpak", "kill", moonlight_client.FLATPAK_ID], "terminate"),
        (["moonlight-qt", "stream"], False, None, "terminate"),
        (["moonlight-qt", "stream"], True, ["pkill", "-KILL", "-u", str(os.getuid()), "-x", "moonlight|moonlight-qt"], "kill"),
    ],
)
def test_moonlight_outside_is_closed(flatpak, command, kill, asked, signal) -> None:
    sent: list[str] = []
    process = SimpleNamespace(args=command, terminate=lambda: sent.append("terminate"), kill=lambda: sent.append("kill"))

    moonlight_client.MoonlightClient()._stop(process, kill=kill)

    assert flatpak.calls == ([asked] if asked else [])
    assert sent == [signal]


def test_native_installation_asks_nothing_of_a_bridge(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(flatpak_host.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", lambda *args, **_kwargs: pytest.fail(f"ran {args}"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    assert flatpak_host.host_which("sunshine") == "/usr/bin/sunshine"
    assert flatpak_host.host_config_home() == Path(tmp_path)
