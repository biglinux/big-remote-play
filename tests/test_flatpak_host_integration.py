"""Inside the Flatpak, what is installed and what runs is asked of the computer, not of the sandbox."""

from __future__ import annotations

import os
import re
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
        self.running, self.dies_of, self.signals, self.answers = running, dies_of, [], True

    def __call__(self, argv, **_kwargs):
        if argv[0] == "ps":
            if not self.answers:
                raise subprocess.TimeoutExpired(argv, 5)
            rows = "".join(f"{pid:7} {uid:5} {state}\n" for pid, (uid, state) in self.running.items())
            return SimpleNamespace(returncode=0 if rows else 1, stdout=rows, stderr="")
        if argv[0] == "pkill":
            assert argv[2:] == ["-u", str(os.getuid()), "-x", "sunshine"]
            self.signals.append(argv[1])
            if argv[1] == self.dies_of:
                self.running = {pid: row for pid, row in self.running.items() if row[0] != os.getuid()}
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class Bridge:
    """The ``flatpak-spawn`` of a Sunshine this program started; ``stubborn`` never exits."""

    pid = 7

    def __init__(self, *, stubborn: bool = False):
        self.stubborn, self.ended, self.terminated = stubborn, False, 0

    def terminate(self) -> None:
        self.terminated += 1
        self.ended = not self.stubborn

    def poll(self) -> int | None:
        return 0 if self.ended else None

    def wait(self, timeout: float) -> int:
        if not self.ended:
            raise subprocess.TimeoutExpired("sunshine", timeout)
        return 0


def _host(monkeypatch, tmp_path, computer: HostSunshine) -> sunshine_manager.SunshineHost:
    clock = iter(range(0, 1000, 20))
    monkeypatch.setattr(subprocess, "run", computer)
    monkeypatch.setattr(sunshine_manager, "_own_sunshine_pids", REAL_OWN_SUNSHINE_PIDS)
    monkeypatch.setattr(sunshine_manager.time, "monotonic", lambda: next(clock))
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


def test_own_sunshine_ends_through_its_bridge(flatpak, monkeypatch, tmp_path) -> None:
    computer = HostSunshine({4321: (os.getuid(), "S")})
    host = _host(monkeypatch, tmp_path, computer)
    host.process = bridge = Bridge()

    assert host.stop()
    assert bridge.terminated == 1
    assert computer.signals == [], "a Sunshine started elsewhere was signaled by name"


def test_live_bridge_is_not_a_stopped_sunshine(flatpak, monkeypatch, tmp_path) -> None:
    """On the computer the program can have another name, which ``ps`` and ``pkill`` do not find."""
    host = _host(monkeypatch, tmp_path, HostSunshine({}))
    host.process = Bridge(stubborn=True)

    assert not host.stop()
    assert host.is_running()


def test_unanswered_check_is_not_a_stopped_sunshine(flatpak, monkeypatch, tmp_path) -> None:
    computer = HostSunshine({4321: (os.getuid(), "S")})
    host = _host(monkeypatch, tmp_path, computer)
    computer.answers = False

    assert not host.stop()


def test_stop_with_nothing_running(flatpak, monkeypatch, tmp_path) -> None:
    assert _host(monkeypatch, tmp_path, HostSunshine({})).stop()


def test_sunshine_that_stays_is_not_started_again(flatpak, monkeypatch, tmp_path) -> None:
    computer = HostSunshine({4321: (os.getuid(), "S")}, dies_of="")
    host = _host(monkeypatch, tmp_path, computer)
    monkeypatch.setattr(host, "start", lambda: pytest.fail("started beside the one that did not stop"))

    assert not host.stop()
    assert host.restart()[0] is False
    assert computer.signals == ["-TERM", "-KILL"] * 2


STREAM = ["stream", "192.0.2.1", "Desktop", "--fps", "60"]
IN_FLATPAK = ["/app/libexec/host-tools/flatpak", "run", moonlight_client.FLATPAK_ID, *STREAM]


@pytest.mark.parametrize(
    "command,kill,signal,bridge",
    [(IN_FLATPAK, False, "-TERM", []), (IN_FLATPAK, True, "-KILL", ["kill"]), (["moonlight-qt", *STREAM], False, "", ["terminate"]), (["moonlight-qt", *STREAM], True, "-KILL", ["kill"])],
)
def test_only_this_moonlight_is_closed(flatpak, command, kill, signal, bridge) -> None:
    sent: list[str] = []
    process = SimpleNamespace(args=command, terminate=lambda: sent.append("terminate"), kill=lambda: sent.append("kill"))

    moonlight_client.MoonlightClient()._stop(process, kill=kill)

    assert sent == bridge
    assert [call[1] for call in flatpak.calls] == ([signal] if signal else [])
    for call in flatpak.calls:
        assert re.search(call[-1], "/app/bin/moonlight stream 192.0.2.1 Desktop --fps 60")
        assert not re.search(call[-1], "/app/bin/moonlight stream 192.0.2.77 Desktop --fps 60")
        assert not re.search(call[-1], " ".join(call)), "pkill's own bridge matches"
        assert not re.search(call[-1], "/app/bin/moonlight stream 192.0.2.1 Desktop --fps 60 --hdr")
        # One of these ending first would tell that Moonlight has ended.
        assert not re.search(call[-1], "bwrap --args 41 -- moonlight stream 192.0.2.1 Desktop --fps 60")
        assert not re.search(call[-1], f"flatpak run {moonlight_client.FLATPAK_ID} stream 192.0.2.1 Desktop --fps 60")


def test_native_installation_asks_nothing_of_a_bridge(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(flatpak_host.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", lambda *args, **_kwargs: pytest.fail(f"ran {args}"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    assert flatpak_host.host_which("sunshine") == "/usr/bin/sunshine"
    assert flatpak_host.host_config_home() == Path(tmp_path)
