"""Starting, stopping and pairing with a stand-in for the Moonlight program."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from big_remote_play.guest import moonlight_client
from big_remote_play.guest.moonlight_client import MoonlightClient

GAME_PC = "192.0.2.10"


@pytest.fixture
def programs(tmp_path, monkeypatch):
    """The only folder where programs are found, besides the shell's own."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setenv("HOME", str(tmp_path))
    return folder


def install(folder: Path, name: str, script: str) -> None:
    (folder / name).write_text(f"#!/bin/sh\n{script}\n")
    (folder / name).chmod(0o755)


def installed_after_the_window_opened(programs, script: str) -> MoonlightClient:
    client = MoonlightClient()
    install(programs, "moonlight", script)
    return client


def test_moonlight_installed_later_pairs(programs):
    assert installed_after_the_window_opened(programs, "exit 0").pair(GAME_PC)


def test_moonlight_installed_later_streams(programs):
    client = installed_after_the_window_opened(programs, "exec /usr/bin/sleep 30")
    try:
        assert client.connect(GAME_PC)
    finally:
        client.disconnect()


def test_replaced_moonlight_is_found_again(programs):
    install(programs, "moonlight-qt", "exit 1")
    client = MoonlightClient()
    assert not client.pair(GAME_PC)
    (programs / "moonlight-qt").unlink()
    install(programs, "moonlight", "exit 0")
    assert client.pair(GAME_PC)


def test_package_that_replaces_the_flatpak_is_used(programs, tmp_path):
    """The flatpak program itself stays installed."""
    app = tmp_path / ".local/share/flatpak/app" / moonlight_client.FLATPAK_ID
    app.mkdir(parents=True)
    install(programs, "flatpak", "exit 1")
    client = MoonlightClient()
    assert not client.pair(GAME_PC)
    app.rmdir()
    install(programs, "moonlight-qt", "exit 0")
    assert client.pair(GAME_PC)


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


@pytest.fixture
def flatpak(programs, tmp_path):
    """A flatpak whose outer process does not pass a stop request on, as the real sandbox."""
    (tmp_path / ".local/share/flatpak/app" / moonlight_client.FLATPAK_ID).mkdir(parents=True)
    inside = tmp_path / "inside"
    install(programs, "flatpak", f'/usr/bin/sleep 30 &\necho $! > "{inside}.new"\n/usr/bin/mv "{inside}.new" "{inside}"\nwait')

    def program() -> int:
        deadline = time.monotonic() + 5
        while not inside.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        return int(inside.read_text())

    return program


def test_disconnect_ends_the_flatpak_stream(flatpak):
    client = MoonlightClient()
    worker = threading.Thread(target=client.connect, args=(GAME_PC,))
    worker.start()
    worker.join()
    pid = flatpak()
    assert client.is_connected() and alive(pid), "the stream outlives the thread that started it"
    assert client.disconnect()
    assert not client.is_connected() and not alive(pid)


def test_cancelled_flatpak_pairing_ends(flatpak):
    cancel = threading.Event()
    pids = []

    def shown(_pin):
        pids.append(flatpak())
        cancel.set()

    assert not MoonlightClient().pair(GAME_PC, shown, cancel_event=cancel)
    assert not alive(pids[0])


class Stubborn:
    """A Moonlight that ignores the stop request."""

    started: ClassVar[list[Stubborn]] = []

    def __init__(self, argv, **_kwargs):
        self.args = argv
        self.pid = os.getpid()
        self.stdout = None
        self.killed = False
        Stubborn.started.append(self)

    def poll(self):
        return -9 if self.killed else None

    def wait(self, timeout=None):
        if not self.killed:
            raise subprocess.TimeoutExpired("moonlight", timeout)
        return -9

    def terminate(self):
        pass

    def kill(self):
        self.killed = True


@pytest.fixture
def stubborn(monkeypatch):
    monkeypatch.setattr(Stubborn, "started", [])
    monkeypatch.setattr(moonlight_client.subprocess, "Popen", Stubborn)
    ticks = iter(range(100_000))
    monkeypatch.setattr(moonlight_client, "time", SimpleNamespace(monotonic=lambda: float(next(ticks))))
    monkeypatch.setattr(moonlight_client, "moonlight_command", lambda: "moonlight")
    return MoonlightClient()


def test_stream_that_ignores_the_stop_is_killed(stubborn):
    assert stubborn.connect(GAME_PC)
    stubborn.disconnect()
    assert Stubborn.started[0].killed and not stubborn.is_connected()


def test_a_stream_that_ends_during_the_stop(stubborn, monkeypatch):
    """The thread that watches the stream forgets it while disconnect() waits."""
    assert stubborn.connect(GAME_PC)
    stop = stubborn._stop

    def ends_meanwhile(process, **options):
        stubborn.process = None
        stop(process, **options)

    monkeypatch.setattr(stubborn, "_stop", ends_meanwhile)
    stubborn.disconnect()
    assert Stubborn.started[0].killed and not stubborn.is_connected()


def test_pairing_that_ignores_the_stop_is_killed(stubborn, monkeypatch):
    monkeypatch.setattr(moonlight_client, "paired_host_certificate", lambda _host: "")
    assert not stubborn.pair(GAME_PC)
    assert Stubborn.started[0].killed


def test_second_stream_refused(stubborn):
    assert stubborn.connect(GAME_PC)
    assert not stubborn.connect("192.0.2.11")
    assert len(Stubborn.started) == 1 and stubborn.connected_host == GAME_PC


def test_second_pairing_refused(stubborn, monkeypatch):
    monkeypatch.setattr(moonlight_client, "paired_host_certificate", lambda _host: "")
    second = []
    assert not stubborn.pair(GAME_PC, lambda _pin: second.append(stubborn.pair("192.0.2.11")))
    assert second == [False] and len(Stubborn.started) == 1


def test_certificate_of_an_earlier_pairing_is_no_success(stubborn, monkeypatch):
    monkeypatch.setattr(moonlight_client, "paired_host_certificate", lambda _host: "stored before")
    assert not stubborn.pair(GAME_PC)


def test_a_window_without_a_picture_is_no_stream(stubborn):
    assert stubborn.connect(GAME_PC)
    assert stubborn.wait_for_stream(timeout=2) is False


class CancelledMeanwhile:
    """The person cancels between two looks at the event."""

    def __init__(self):
        self.answers = iter([False])

    def is_set(self):
        return next(self.answers, True)


def test_stream_cancelled_while_it_starts_is_stopped(stubborn):
    assert not stubborn.connect(GAME_PC, cancel_event=CancelledMeanwhile())
    assert Stubborn.started[0].killed and not stubborn.is_connected()


def test_pairing_cancelled_as_the_certificate_appears(stubborn, monkeypatch):
    cancel = threading.Event()

    def certificate(_host):
        if not Stubborn.started:
            return ""
        cancel.set()
        return "new"

    monkeypatch.setattr(moonlight_client, "paired_host_certificate", certificate)
    assert not stubborn.pair(GAME_PC, cancel_event=cancel)
