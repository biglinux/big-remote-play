"""Stopping Sunshine ends this person's server, and nothing else.

The servers are stand-ins these tests start: ``sleep`` under the name
``sunshine``, or Python taking that name to ignore or delay the end.
"""

from __future__ import annotations

import shutil
import signal
import subprocess
import sys

import pytest

from big_remote_play.host import sunshine_manager
from big_remote_play.host.sunshine_manager import SunshineHost, _own_sunshine_pids
from big_remote_play.integration_contracts import SUNSHINE_SERVICE_UNITS

# conftest replaces them: no test may reach the developer's Sunshine
REAL_OWN_SUNSHINE_PIDS = _own_sunshine_pids
REAL_STOP_SUNSHINE_UNIT = sunshine_manager._stop_sunshine_unit

SLOW = """
import ctypes, signal, sys, time
ctypes.CDLL(None).prctl(15, b"sunshine", 0, 0, 0)
signal.signal(signal.SIGTERM, lambda *_: (time.sleep(float(sys.argv[1])), sys.exit(0)))
print("ready", flush=True)
time.sleep(60)
"""


@pytest.fixture
def servers():
    """Starts stand-ins and collects them in the background, as the session's first process would."""
    started: list[subprocess.Popen] = []

    def start(*argv: str, wait_ready: bool = False) -> subprocess.Popen:
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True, start_new_session=True)
        started.append(process)
        if wait_ready and process.stdout is not None:
            assert process.stdout.readline().strip() == "ready"
        return process

    yield start
    for process in started:
        process.kill()
        process.wait()


@pytest.fixture
def named_sunshine(tmp_path, servers):
    program = tmp_path / "bin" / "sunshine"
    program.parent.mkdir()
    program.symlink_to(shutil.which("sleep") or "/usr/bin/sleep")
    return lambda: servers(str(program), "60")


def _host(tmp_path, pid: int | None = None) -> SunshineHost:
    folder = tmp_path / "config"
    host = SunshineHost(folder)
    if pid is not None:
        (folder / "sunshine.pid").write_text(str(pid))
    return host


def test_stop_waits_for_a_server_of_an_earlier_session(tmp_path, servers):
    server = servers(sys.executable, "-c", SLOW, "0.6", wait_ready=True)
    host = _host(tmp_path, server.pid)
    assert host.stop()
    assert server.poll() == 0  # it finished by itself, before stop() returned
    assert not host.is_running()


def test_a_server_that_ignores_the_request_is_ended(tmp_path, servers, monkeypatch):
    monkeypatch.setattr(sunshine_manager, "STOP_GRACE_SECONDS", 0.2)
    server = servers(sys.executable, "-c", SLOW, "30", wait_ready=True)
    assert _host(tmp_path, server.pid).stop()
    assert server.wait(timeout=1) == -signal.SIGKILL


def test_another_program_with_the_saved_pid_is_left_alone(tmp_path, servers):
    other = servers("sleep", "60")
    assert sunshine_manager.end_sunshine_process(other.pid)
    assert _host(tmp_path, other.pid).stop()
    assert other.poll() is None


def test_restart_starts_a_new_server_only_after_the_old_one(tmp_path, servers, monkeypatch):
    server = servers(sys.executable, "-c", SLOW, "0.4", wait_ready=True)
    host = _host(tmp_path, server.pid)
    monkeypatch.setattr(host, "start", lambda: (server.poll() is not None, None))
    assert host.restart() == (True, None)


def test_restart_reports_a_server_that_stays(tmp_path, monkeypatch):
    host = _host(tmp_path)
    monkeypatch.setattr(host, "_running_pids", lambda: [4242])
    monkeypatch.setattr(sunshine_manager, "end_sunshine_process", lambda pid: False)
    ok, message = host.restart()
    assert not ok and message


def test_after_a_crash_the_server_running_now_is_stopped(tmp_path, named_sunshine, monkeypatch):
    crashed, running = named_sunshine(), named_sunshine()
    crashed.kill()
    crashed.wait()
    monkeypatch.setattr(sunshine_manager, "_own_sunshine_pids", lambda: [running.pid] if running.poll() is None else [])
    host = _host(tmp_path)
    host.process = crashed
    assert host.is_running()
    assert host.stop()
    assert running.wait(timeout=1) == -signal.SIGTERM


def test_a_stale_pid_file_does_not_hide_a_running_server(tmp_path, monkeypatch):
    ended = subprocess.Popen(["true"])
    ended.wait()
    monkeypatch.setattr(sunshine_manager, "_own_sunshine_pids", lambda: [4242])
    assert _host(tmp_path, ended.pid).is_running()


def test_systemd_is_told_first_or_it_starts_its_server_again(tmp_path, servers, monkeypatch):
    server = servers(sys.executable, "-c", SLOW, "0", wait_ready=True)
    asked = []
    monkeypatch.setattr(sunshine_manager, "_stop_sunshine_unit", REAL_STOP_SUNSHINE_UNIT)
    monkeypatch.setattr(sunshine_manager.subprocess, "run", lambda argv, **_kw: asked.append((argv, server.poll())) or subprocess.CompletedProcess(argv, 5))
    assert _host(tmp_path, server.pid).stop()
    assert server.wait(timeout=1) == 0
    assert asked[0] == (["systemctl", "--user", "stop", *SUNSHINE_SERVICE_UNITS], None)


def test_another_persons_server_is_never_looked_for(monkeypatch):
    calls = []
    monkeypatch.setattr(sunshine_manager.os, "getuid", lambda: 4321)
    monkeypatch.setattr(sunshine_manager.subprocess, "run", lambda argv, **_kw: calls.append(argv) or subprocess.CompletedProcess(argv, 1, "", ""))
    assert REAL_OWN_SUNSHINE_PIDS() == []
    assert calls == [["pgrep", "-u", "4321", "-x", "sunshine"]]


def test_the_pid_file_is_trusted_before_a_search_by_name(tmp_path, named_sunshine, monkeypatch):
    server = named_sunshine()
    monkeypatch.setattr(sunshine_manager, "_own_sunshine_pids", lambda: pytest.fail("looked for other servers"))
    assert _host(tmp_path, server.pid).is_running()


def test_start_refuses_a_port_another_program_holds(tmp_path, monkeypatch):
    host = _host(tmp_path)
    monkeypatch.setattr(sunshine_manager, "sunshine_executable", lambda: "/usr/bin/sunshine")
    monkeypatch.setattr(host, "_api_is_reachable", lambda: True)
    monkeypatch.setattr(sunshine_manager.subprocess, "Popen", lambda *a, **k: pytest.fail("started a second server"))
    ok, message = host.start()
    assert not ok and "47990" in message


def test_a_unit_waiting_to_start_does_not_start_a_second_server(tmp_path, monkeypatch):
    order = []
    host = _host(tmp_path)
    monkeypatch.setattr(sunshine_manager, "sunshine_executable", lambda: "/usr/bin/sunshine")
    monkeypatch.setattr(sunshine_manager, "_stop_sunshine_unit", lambda: order.append("unit stopped"))
    monkeypatch.setattr(host, "_api_is_reachable", lambda: order.append("port checked") or True)
    host.start()
    assert order == ["unit stopped", "port checked"]


def test_a_game_window_never_reuses_the_server_of_the_desktop(tmp_path, monkeypatch):
    host = _host(tmp_path)
    monkeypatch.setattr(host, "is_running", lambda: True)
    assert host.start(wayland_display="brp-game-0123456789ab")[0] is False
    assert host.start()[0] is True
