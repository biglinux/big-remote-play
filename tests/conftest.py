"""Shared fixtures. Keep the filesystem hermetic: every test that touches config
or logs runs against a temporary HOME so nothing writes to the real user dir."""

import importlib
import os
import pkgutil
import tempfile

# Assertions compare the untranslated source strings, so no catalog may be
# selected. Set before big_remote_play.utils.i18n binds the domain at import;
# otherwise a developer running under pt_BR gets the translated text.
# LANGUAGE alone: it outranks LC_MESSAGES in gettext and leaves the process
# encoding as it is (LC_ALL=C would make read_text() decode sources as ASCII).
os.environ["LANGUAGE"] = "C"

# xvfb-run exports DISPLAY but leaves the caller's WAYLAND_DISPLAY in place, and
# GTK4 prefers Wayland when both exist: the UI tests then present their windows
# on the developer's own screen instead of the headless X server, flashing dozens
# of windows over whatever they were doing. Pin the run to the display it was
# given, before any gi import creates a GdkDisplay.
if os.environ.get("DISPLAY"):
    os.environ.pop("WAYLAND_DISPLAY", None)
    os.environ.setdefault("GDK_BACKEND", "x11")

# A worker that outlives its test, and a path a module keeps from its import,
# reach these instead of the developer's own files.
_home = tempfile.TemporaryDirectory(prefix="brp-tests-", ignore_cleanup_errors=True)
os.environ["HOME"] = _home.name
os.environ["XDG_CONFIG_HOME"] = os.path.join(_home.name, ".config")

import pytest


def pytest_sessionstart(session):
    """Refuse a run without a display: GTK 4 crashes at its first widget, or finds the developer's desktop by itself."""
    import gi

    for name, version in (("Adw", "1"), ("Gdk", "4.0"), ("Gst", "1.0"), ("Gtk", "4.0")):
        gi.require_version(name, version)
    from gi.repository import Gdk, Gtk

    Gtk.init_check()
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) or Gdk.Display.get_default() is None:
        pytest.exit("The tests need a display: run make test, which starts one with xvfb-run.", returncode=pytest.ExitCode.USAGE_ERROR)


@pytest.fixture(autouse=True)
def _garbage_on_the_gtk_thread():
    """As in the program: a worker that allocates must not destroy widgets."""
    import gc

    from big_remote_play.ui import garbage

    gc.disable()
    yield
    garbage.collect_when_due()


@pytest.fixture(autouse=True)
def _isolated_user_config(tmp_path_factory, monkeypatch):
    """No test may read, migrate or delete the developer's real settings.

    paths.CONFIG_DIR is resolved lazily from XDG_CONFIG_HOME, so pointing it at
    a per-test directory covers every module, including legacy-file migrations
    that delete the source after copying it. Tests that need a particular
    layout still override HOME/XDG_CONFIG_HOME or paths.CONFIG_DIR themselves.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg-config")))
    # A page imported while a test replaces a function it takes from another
    # module would keep the replacement for every later test.
    from big_remote_play import ui

    for page in pkgutil.iter_modules(ui.__path__, f"{ui.__name__}."):
        importlib.import_module(page.name)
    # Nor the developer's kind of session: on X11 Share picks X11 capture by
    # itself, so tests that need a session type set it explicitly.
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    # The UI must never reach a real VPN client from a test: the private-network
    # facade is replaced by an offline one unless a test installs its own.
    from big_remote_play.private_network import service

    monkeypatch.setattr(service, "_default_factory", lambda: service.OfflinePrivateNetworkService())
    # Nor the developer's keyring: every SecretStore created without an
    # explicit backend gets one in-memory keyring per test.
    from big_remote_play.utils import secret_store

    keyring = secret_store.InMemorySecretBackend()
    monkeypatch.setattr(secret_store, "default_backend_factory", lambda: keyring)
    secret_store.retry_keyring()
    # Nor settings another test could not save.
    from big_remote_play.utils.config import Config

    monkeypatch.setattr(Config, "_unsaved", {})
    # Nor the sound server: AudioManager sees no PulseAudio/PipeWire server
    # unless a test passes its own runner, and session state stays temporary.
    from big_remote_play.utils import audio

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path_factory.mktemp("runtime")))
    monkeypatch.setattr(audio.AudioManager, "__init__", _offline_audio_init(audio.AudioManager.__init__))
    monkeypatch.setattr(audio.AudioManager, "test_tone", lambda self, manual_output="": {"played": False, "detected": False, "level_db": None, "monitor": None, "output": ""})
    # Nor the display configuration: the stream-display helper finds no
    # kscreen-doctor unless a test passes its own tool and runner.
    from big_remote_play.host import stream_display

    monkeypatch.setattr(stream_display.StreamDisplay, "__init__", _offline_display_init(stream_display.StreamDisplay.__init__))
    # Nor the home router: no UPnP request leaves a test (router_ports).
    from big_remote_play.host import router_ports

    def _no_router(argv, **_kwargs):
        import subprocess

        return subprocess.CompletedProcess(argv, 1, "", "router access is disabled in tests")

    def _no_fetch(url):
        raise OSError("router access is disabled in tests")

    monkeypatch.setattr(router_ports, "_run", _no_router)
    monkeypatch.setattr(router_ports, "_fetch", _no_fetch)
    # Nor other computers asking which one shares.
    from big_remote_play.utils.network import NetworkDiscovery

    monkeypatch.setattr(NetworkDiscovery, "start_pin_listener", lambda *_args: lambda: None)
    # Nor a Sunshine that may be running on the developer machine.
    from big_remote_play.host import sunshine_manager
    from big_remote_play.host.sunshine_manager import SunshineHost

    monkeypatch.setattr(sunshine_manager, "_own_sunshine_pids", list)
    monkeypatch.setattr(sunshine_manager, "_stop_sunshine_unit", lambda: None)
    monkeypatch.setattr(SunshineHost, "_api_is_reachable", lambda self: False)
    monkeypatch.setattr(SunshineHost, "running_app_id", lambda self, timeout=2.0: None)
    # Its administration API answers nothing unless a test captures the call.
    monkeypatch.setattr(SunshineHost, "_api_request", lambda self, method, path, payload=None, auth=None, timeout=5.0: (0, b""))
    monkeypatch.setattr(SunshineHost, "_connect", lambda self, timeout: None)
    # Nor the developer's own controllers and device permissions.
    from big_remote_play.host import controllers

    monkeypatch.setattr(controllers, "controller_report", lambda read=None: controllers.ControllerReport())
    # Nor the developer's keyboards and mice: Host input priority finds no way
    # to start its helper unless a test passes its own process or argv.
    from big_remote_play.host import input_priority

    monkeypatch.setattr(input_priority, "helper_argv", lambda **_kwargs: None)
    # Nor the developer's packages: every component is reported installed and
    # no package manager can run unless a test installs its own fakes.
    from big_remote_play.utils import dependencies

    monkeypatch.setattr(dependencies, "_AUDIT", lambda ids: [dependencies.ComponentState(component_id, True, "/usr/bin/" + component_id) for component_id in ids])
    monkeypatch.setattr(dependencies, "_PLAN", lambda ids: None)
    monkeypatch.setattr(dependencies, "_RUN", _no_package_manager)
    monkeypatch.setattr(dependencies, "_START_UNIT", lambda unit: 1)
    # Nor the developer's Tailscale daemon: a VPNAccountManager built without a
    # runner/popen would run the real `tailscale up`, whose answer (e.g. the
    # "requires mentioning all non-default flags … --login-server=https://…"
    # hint) is read as a sign-in URL and opened in the developer's browser.
    from big_remote_play.utils import vpn_accounts

    monkeypatch.setattr(vpn_accounts.VPNAccountManager, "__init__", _offline_vpn_init(vpn_accounts.VPNAccountManager.__init__))


def _offline_audio_init(original):
    def init(self, runner=None):
        original(self, runner if runner is not None else _no_sound_server)

    return init


def _offline_display_init(original):
    def init(self, *, runner=None, state=None, tool=None):
        kwargs = {"state": state, "tool": tool if tool is not None else ""}
        if runner is not None:
            kwargs["runner"] = runner
        original(self, **kwargs)

    return init


def _offline_vpn_init(original):
    def init(self, system_check=None, *, runner=None, metadata_file=None, popen=None):
        original(
            self,
            system_check,
            runner=runner if runner is not None else _no_vpn_client,
            metadata_file=metadata_file,
            popen=popen if popen is not None else _no_vpn_process,
        )

    return init


def _no_vpn_client(argv, **_kwargs):
    from big_remote_play.utils.vpn_accounts import CommandResult

    return CommandResult(1, "", "VPN clients are disabled in tests")


def _no_vpn_process(argv, **_kwargs):
    raise OSError("VPN clients are disabled in tests")


def _no_package_manager(*_args, **_kwargs):
    raise AssertionError("a test reached the real package manager")


def _no_sound_server(*_args, **_kwargs):
    raise FileNotFoundError("pactl is not available in tests")


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """Point HOME at a temp dir so Config/Logger write under tmp_path.

    XDG_CONFIG_HOME is cleared so the config dir always resolves under the fake
    HOME even when the host developer has it set."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return tmp_path


@pytest.fixture
def navigator():
    """The method page around a Set up view, for a test that shows the view alone."""
    from types import SimpleNamespace

    nothing = lambda: None
    return SimpleNamespace(navigation=None, finish=nothing, finish_label=str, show_details=nothing, changed=nothing)
