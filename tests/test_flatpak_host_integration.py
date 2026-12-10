from types import SimpleNamespace
from big_remote_play.utils import flatpak_host as h
from big_remote_play.utils import dependencies as deps
from big_remote_play.utils import system_check as checks
from big_remote_play.host import sunshine_manager as mgr


def test_wrapper_is_not_an_installed_dependency(monkeypatch):
    monkeypatch.setattr(h, "inside_flatpak", lambda: True)
    monkeypatch.setattr(h.shutil, "which", lambda name: "/app/libexec/host-tools/" + name)
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout=""))
    assert not deps.detect("sunshine").installed


def test_installed_host_program_uses_existing_wrapper(monkeypatch):
    monkeypatch.setattr(h, "inside_flatpak", lambda: True)
    monkeypatch.setattr(h.shutil, "which", lambda name: "/app/libexec/host-tools/" + name)
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="/usr/bin/sunshine"))
    assert deps.find_executable(("sunshine",)) == "/app/libexec/host-tools/sunshine"


def test_host_process_states(monkeypatch):
    def run(args, **kwargs):
        assert args[:4] == ["flatpak-spawn", "--host", "ps", "-C"]
        return SimpleNamespace(returncode=0, stdout="Z\nT\n")
    monkeypatch.setattr(h.subprocess, "run", run)
    assert not h.host_running("sunshine")
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="Sl\n"))
    assert h.host_running("sunshine")


def test_status_uses_host_namespace(monkeypatch, tmp_path):
    monkeypatch.setattr(checks, "inside_flatpak", lambda: True)
    monkeypatch.setattr(checks, "host_running", lambda name: name in ("sunshine", "moonlight-qt"))
    assert checks.SystemCheck().is_sunshine_running()
    assert checks.SystemCheck().is_moonlight_running()
    monkeypatch.setattr(mgr, "inside_flatpak", lambda: True)
    monkeypatch.setattr(mgr, "host_running", lambda name: True)
    assert mgr.SunshineHost(tmp_path).is_running()


def test_stop_fails_closed_and_restart_does_not_start(monkeypatch, tmp_path):
    monkeypatch.setattr(mgr, "inside_flatpak", lambda: True)
    monkeypatch.setattr(mgr, "host_running", lambda name: True)
    monkeypatch.setattr(mgr, "stop_managed_sunshine", lambda config: False)
    host = mgr.SunshineHost(tmp_path)
    def forbidden(*args):
        raise AssertionError("must not start after failed stop")
    monkeypatch.setattr(host, "start", forbidden)
    assert not host.stop()
    assert host.restart()[0] is False


def test_stop_bridge_is_config_scoped(monkeypatch, tmp_path):
    def run(args, **kwargs):
        assert args[:4] == ["flatpak-spawn", "--host", "python3", "-c"]
        assert args[-1] == str(tmp_path / "sunshine.conf")
        assert "pidfd_send_signal" in args[4]
        assert "len(matches) != 1" in args[4]
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(h.subprocess, "run", run)
    assert h.stop_managed_sunshine(tmp_path / "sunshine.conf")


def test_runtime_executable_is_not_looked_up_on_the_host(monkeypatch):
    monkeypatch.setattr(h, "inside_flatpak", lambda: True)
    monkeypatch.setattr(h.shutil, "which", lambda name: "/usr/bin/" + name)

    def unexpected(*args, **kwargs):
        raise AssertionError("runtime commands must not be looked up on the host")

    monkeypatch.setattr(h.subprocess, "run", unexpected)
    assert h.host_which("pactl") == "/usr/bin/pactl"
