"""Game Window capture helper: validation, isolation, watchdog and cleanup.

No compositor, portal, GStreamer pipeline or Sunshine is started: the helper's
boundaries (D-Bus portal, KWin, X11, process groups) are replaced by fakes.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import ClassVar

import pytest
from gi.repository import GLib

from big_remote_play.host import game_windows, x11_windows
from big_remote_play.host import window_capture as wc

UUID = "{11111111-2222-3333-4444-555555555555}"
SOCKET = "brp-game-0123456789ab"


def spec(**overrides) -> dict:
    data = {"version": 1, "backend": "kwin", "handle": UUID, "width": 1280, "height": 720, "scale": 1.5, "decoration": [1, 30, 1, 1], "identity": "steam:750920", "name": "Game"}
    data.update(overrides)
    return data


# ── spec validation ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "overrides",
    [
        {"version": 2},
        {"backend": "kms"},
        {"handle": "../../etc"},
        {"handle": "0x1234"},
        {"backend": "x11", "handle": "{bad}", "display": ":0"},
        {"backend": "x11", "handle": "0x400001", "display": ":0; rm -rf ~"},
        {"width": 10},
        {"height": 99999},
        {"scale": 9},
        {"decoration": [0, 9999, 0, 0]},
        {"width": "wide"},
    ],
)
def test_invalid_specs_are_refused(overrides):
    with pytest.raises(wc.CaptureError) as error:
        wc.Spec.from_mapping(spec(**overrides))
    assert error.value.reason == "invalid-spec"


def test_spec_round_trips_and_cleans_free_text():
    parsed = wc.Spec.from_mapping(spec(identity="not valid", name="Game\x1b[31m\nname"))
    assert parsed.identity == ""
    assert parsed.name == "Game[31mname"
    assert wc.Spec.from_mapping(parsed.to_mapping()) == parsed


def test_a_program_name_with_a_space_identifies_its_game():
    assert wc.Spec.from_mapping(spec(identity="exe:hollow knight.exe")).identity == "exe:hollow knight.exe"
    for refused in ("exe:a/b", "exe:a\tb", "exe:a\nb", "exe:", "other:x"):
        assert wc.Spec.from_mapping(spec(identity=refused)).identity == ""


def test_private_screen_matches_the_game_in_device_pixels():
    assert wc.screen_size(wc.Spec.from_mapping(spec(width=1280, height=720, scale=1.5))) == (1920, 1080)
    # Encoders need even sizes.
    assert wc.screen_size(wc.Spec.from_mapping(spec(width=1281, height=721, scale=1.0))) == (1280, 720)
    x11 = wc.Spec.from_mapping(spec(backend="x11", handle="0x400001", display=":0", scale=2.0, width=800, height=600))
    assert wc.screen_size(x11) == (800, 600)


# ── what is started, with which environment ──────────────────────────────────


def test_private_screen_is_an_explicit_argv_with_its_own_session_bus():
    argv = wc.compositor_argv(SOCKET, 1920, 1080, which=lambda name: f"/usr/bin/{name}")
    assert argv[:2] == ["/usr/bin/dbus-run-session", "--"]
    assert argv[2:] == ["/usr/bin/kwin_wayland", "--virtual", "--no-lockscreen", "--no-global-shortcuts", "--no-kactivities", "--socket", SOCKET, "--width", "1920", "--height", "1080"]
    with pytest.raises(wc.CaptureError):
        wc.compositor_argv("wayland-0", 1920, 1080, which=lambda name: "/x")
    with pytest.raises(wc.CaptureError):
        wc.compositor_argv(SOCKET, 1920, 1080, which=lambda name: None)


def test_private_screen_cannot_reach_the_desktop():
    env = wc.compositor_env(
        {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x", "KWIN_WAYLAND_NO_PERMISSION_CHECKS": "1", "XDG_RUNTIME_DIR": "/run/user/1000", "LANG": "C"}
    )
    assert env == {"XDG_RUNTIME_DIR": "/run/user/1000", "LANG": "C"}


def test_private_screen_keeps_its_settings_out_of_the_desktops():
    """Otherwise it writes its output into the desktop's kwinoutputconfig.json."""
    env = wc.compositor_env({"XDG_CONFIG_HOME": "/home/me/.config", "LANG": "C"}, "/run/user/1000/big-remote-play/private-screen")
    assert env["XDG_CONFIG_HOME"] == "/run/user/1000/big-remote-play/private-screen"


def test_mirror_reads_only_the_chosen_window():
    kwin = wc.mirror_description(wc.Spec.from_mapping(spec()), SOCKET, node=77, fd=9)
    assert kwin.startswith("pipewiresrc name=source fd=9 path=77 ")
    assert f"display={SOCKET}" in kwin and "videocrop" in kwin
    x11 = wc.mirror_description(wc.Spec.from_mapping(spec(backend="x11", handle="0x400001", display=":1")), SOCKET)
    assert f"xid={0x400001}" in x11 and "display-name=:1" in x11
    with pytest.raises(wc.CaptureError):
        wc.mirror_description(wc.Spec.from_mapping(spec()), SOCKET)  # no portal stream
    with pytest.raises(wc.CaptureError):
        wc.mirror_description(wc.Spec.from_mapping(spec()), "wayland-0", node=1, fd=3)


def test_title_bar_is_cropped_in_buffer_pixels_and_never_when_fullscreen():
    parsed = wc.Spec.from_mapping(spec(width=1280, decoration=[1, 30, 1, 1]))
    assert wc.crop_for(parsed, 1923, decorated=True) == (2, 45, 2, 2)
    assert wc.crop_for(parsed, 1923, decorated=False) == (0, 0, 0, 0)
    x11 = wc.Spec.from_mapping(spec(backend="x11", handle="0x400001", display=":0"))
    assert wc.crop_for(x11, 1280, decorated=True) == (0, 0, 0, 0)


def test_a_different_window_shape_is_detected():
    assert wc.aspect_matches((1280, 750), (1920, 1125))
    assert not wc.aspect_matches((1280, 750), (3440, 1440))
    assert wc.aspect_matches((0, 0), (10, 10))


class FakeDrm:
    def __init__(self, nodes):
        self.nodes = nodes
        self.freed = False

    def drmGetDevices2(self, _flags, devices, count):
        if devices is None:
            return len(self.nodes)
        for index, path in enumerate(self.nodes[:count]):
            names = (wc.ctypes.c_char_p * 3)(b"/dev/dri/card0", None, path.encode())
            device = wc._DrmDevice(names, 1 << 2 | 1, 0)
            devices[index] = wc.ctypes.pointer(device)
            self.keep = getattr(self, "keep", []) + [names, device]
        return len(self.nodes)

    def drmFreeDevices(self, _devices, _count):
        self.freed = True


def test_encoder_gpu_is_the_private_screen_gpu(tmp_path, monkeypatch):
    monkeypatch.setattr(wc, "_DRM_SYSFS", tmp_path)  # no boot GPU known: libdrm's first
    drm = FakeDrm(["/dev/dri/renderD129", "/dev/dri/renderD128"])
    assert wc.isolated_render_node(load=lambda: drm) == "/dev/dri/renderD129"
    assert drm.freed
    assert wc.isolated_render_node(load=lambda: FakeDrm(["/tmp/evil"])) is None
    assert wc.isolated_render_node(load=lambda: None) is None


def test_private_screen_prefers_the_boot_gpu(tmp_path, monkeypatch):
    """iGPU + dGPU under KWin 6.8: the iGPU's private screen reached Sunshine empty."""
    for node, boot in (("renderD129", "0"), ("renderD128", "1")):
        (tmp_path / node / "device").mkdir(parents=True)
        (tmp_path / node / "device" / "boot_vga").write_text(boot + "\n")
    monkeypatch.setattr(wc, "_DRM_SYSFS", tmp_path)
    assert wc.isolated_render_node(load=lambda: FakeDrm(["/dev/dri/renderD129", "/dev/dri/renderD128"])) == "/dev/dri/renderD128"
    assert wc.isolated_render_node(load=lambda: FakeDrm(["/tmp/evil", "/dev/dri/renderD129"])) == "/dev/dri/renderD129"
    # KWin 6.7 ignores the pin and draws on libdrm's first device: Sunshine must encode there
    assert wc.isolated_render_node(load=lambda: FakeDrm(["/dev/dri/renderD129", "/dev/dri/renderD128"]), prefer_boot=False) == "/dev/dri/renderD129"


def test_kwin_version_decides_whether_the_pin_works():
    def ran(stdout):
        return lambda argv, **kw: wc.subprocess.CompletedProcess(argv, 0, stdout, "")

    assert wc.kwin_version(which=lambda n: "/usr/bin/kwin_wayland", run=ran("kwin 6.8.2\n")) == (6, 8)
    assert wc.kwin_version(which=lambda n: "/usr/bin/kwin_wayland", run=ran("kwin 6.7.5\n")) == (6, 7)
    assert wc.kwin_version(which=lambda n: "/usr/bin/kwin_wayland", run=ran("something else")) is None
    assert wc.kwin_version(which=lambda n: None, run=ran("kwin 6.8.2")) is None

    def broken(argv, **kw):
        raise OSError("no exec")

    assert wc.kwin_version(which=lambda n: "/usr/bin/kwin_wayland", run=broken) is None
    assert (6, 8) >= wc.KWIN_PINS_VIRTUAL_GPU > (6, 7)


def test_private_screen_draws_on_the_encoder_gpu():
    """KWin 6.8 otherwise picks the dGPU and Sunshine, on the iGPU, gets no picture."""
    base = {"KWIN_DRM_DEVICES": "/dev/dri/card0", "KWIN_RENDER_NODES": "/dev/dri/renderD129", "LANG": "C"}
    assert wc.compositor_env(base, render_node="/dev/dri/renderD129")["KWIN_DRM_DEVICES"] == "/dev/dri/renderD129"
    assert "KWIN_DRM_DEVICES" not in wc.compositor_env(base)  # never the desktop's choice
    assert "KWIN_RENDER_NODES" not in wc.compositor_env(base, render_node="/dev/dri/renderD128")  # no limit to another GPU
    assert "KWIN_DRM_DEVICES" not in wc.compositor_env(base, render_node="/dev/dri/renderD129:/dev/dri/card0")


# ── consent tokens ──────────────────────────────────────────────────────────


def test_restore_tokens_are_private_validated_and_bounded(tmp_path):
    path = tmp_path / "tokens.json"
    wc.save_restore_token("steam:1", "abc_DEF-123", path)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert wc.load_restore_token("steam:1", path) == "abc_DEF-123"
    wc.save_restore_token("steam:2", "has spaces", path)
    assert json.loads(path.read_text()) == {"steam:1": "abc_DEF-123"}
    wc.save_restore_token("steam:3", "refused", path)
    wc.save_restore_token("steam:3", "", path)
    assert json.loads(path.read_text()) == {"steam:1": "abc_DEF-123"}
    assert wc.load_restore_token("", path) == ""
    for index in range(80):
        wc.save_restore_token(f"steam:{index + 10}", "t", path)
    assert len(json.loads(path.read_text())) == 64
    path.write_text('{"steam:1": "has spaces", "steam:2": 7}')
    assert wc.load_restore_token("steam:1", path) == wc.load_restore_token("steam:2", path) == ""
    path.write_text("[not a map")
    assert wc.load_restore_token("steam:1", path) == ""


def test_an_unread_or_damaged_permission_file_is_never_lost(tmp_path):
    path = tmp_path / "tokens.json"
    path.write_text('{"steam:1": "kept"}')
    path.chmod(0)
    wc.save_restore_token("steam:2", "new", path)
    path.chmod(0o600)
    assert json.loads(path.read_text()) == {"steam:1": "kept"}
    path.write_text("[not a map")
    wc.save_restore_token("steam:2", "new", path)
    assert json.loads(path.read_text()) == {"steam:2": "new"}
    assert [file.read_text() for file in tmp_path.glob("tokens.json.corrupt-*")] == ["[not a map"]


# ── portal answers ──────────────────────────────────────────────────────────


class FakeBus:
    def get_unique_name(self):
        return ":1.42"

    def signal_subscribe(self, *args):
        return 1

    def signal_unsubscribe(self, _id):
        pass

    def call_with_unix_fd_list_sync(self, *args):
        class FdList:
            def get(self, _index):
                return 17

        return GLib.Variant("(h)", (0,)), FdList()

    def call_sync(self, *args):
        return None


class FakeGio:
    class BusType:
        SESSION = 0

    class DBusCallFlags:
        NONE = 0

    class DBusSignalFlags:
        NONE = 0

    @staticmethod
    def bus_get_sync(*_args):
        return FakeBus()


def portal(start_streams, *, types=7):
    closed = []
    item = wc._Portal(FakeGio, GLib, lambda: closed.append(True))
    item._properties = lambda: {"AvailableSourceTypes": types, "AvailableCursorModes": 7}
    answers = {
        "CreateSession": (0, {"session_handle": "/org/freedesktop/portal/desktop/session/1_42/s"}),
        "SelectSources": (0, {}),
        "Start": (0, {"streams": start_streams, "restore_token": "tok"}),
    }
    item._request = lambda method, signature, args, timeout: answers[method]
    return item


def test_portal_window_stream_is_accepted():
    assert portal([(55, {"source_type": 2})]).open("") == (55, 17, "tok")


@pytest.mark.parametrize("streams", [[(55, {"source_type": 1})], [(1, {"source_type": 2}), (2, {"source_type": 2})], []])
def test_portal_monitor_or_several_streams_are_refused(streams):
    with pytest.raises(wc.CaptureError) as error:
        portal(streams).open("")
    assert error.value.reason == "different-window"


def test_portal_without_window_sharing_is_unavailable():
    with pytest.raises(wc.CaptureError) as error:
        portal([], types=1).open("")
    assert error.value.reason == "portal-unavailable"


# ── the watchdog ─────────────────────────────────────────────────────────────


class FakePipeline:
    def __init__(self):
        self.states = []

    def set_state(self, state):
        self.states.append(state)

    def get_by_name(self, _name):
        return None


class FakeGst:
    class State:
        NULL = "null"


class FakeCompositor:
    pid = 0

    def __init__(self, alive=True):
        self.alive = alive

    def poll(self):
        return None if self.alive else 1


def session(backend="kwin", **extra):
    item = object.__new__(wc.CaptureSession)
    item.GLib, item.Gst, item.Gio = GLib, FakeGst, None
    item.spec = wc.Spec.from_mapping(spec(backend=backend, **({"handle": "0x400001", "display": ":0"} if backend == "x11" else {})))
    item.socket = SOCKET
    item.loop = GLib.MainLoop()
    item.pipeline = FakePipeline()
    item.portal = None
    item.compositor = FakeCompositor()
    item.ended = item.stop_asked = False
    item.reason = "stopped"
    item.started_at = time.time()
    item._decorated = True
    item._buffer_width = item._buffer_height = 0
    item._unverified, item._new_token = False, ""
    item._kwin_misses = 0
    item._fd = -1
    item._frames = item._frames_seen = 0
    item._still_since = time.monotonic()
    item._stall_reported = False
    item.phase = "running"
    item.screen = (1920, 1080)
    item.render_node = ""
    item._node = 55
    item._family = frozenset({4242})
    item._root = 0
    item._lost_reason = ""
    item._reacquire_deadline = 0.0
    item._resize_timer = 0
    item._awaiting_since = None
    item._stall_retried = ""
    item._offscreen = None
    item.__dict__.update(extra)
    return item


def test_closed_window_stops_the_picture_at_once_and_never_shows_anything_else(monkeypatch):
    monkeypatch.setattr(game_windows, "kwin_window_info", lambda uuid, connection=None: {})
    monkeypatch.setattr(game_windows, "kwin_windows", lambda timeout_ms=4000: [])  # no new window either
    item = session()
    pipeline = item.pipeline
    assert item._check() is True
    # Nothing is shown while the same game's new window is looked for.
    assert pipeline.states == ["null"] and item.pipeline is None
    assert item.phase == "reacquiring" and not item.ended
    state = wc.read_state()
    assert state["state"] == "reacquiring"
    item._reacquire_deadline = time.monotonic() - 1
    assert item._reacquire_tick() is False
    assert item.ended and item.reason == "window-closed"
    state = wc.read_state()
    assert state["state"] == "ended" and state["reason"] == "window-closed"
    assert not wc.helper_running(state)


@pytest.mark.parametrize("late", [False, True])
def test_a_picture_of_another_window_is_never_shown(monkeypatch, late):
    """The person can pick another window in KDE's dialog, which may draw its first picture late."""
    saved = []
    monkeypatch.setattr(wc, "save_restore_token", lambda identity, token, path=None: saved.append(token))
    monkeypatch.setattr(game_windows, "kwin_windows", lambda timeout_ms=4000: [])
    monkeypatch.setattr(wc.CaptureSession, "_leave_if_asked", lambda self: None)
    item = session(_new_token="other")  # a 16:9 window with a title bar
    if late:
        clock = itertools.count(step=6.0)
        monkeypatch.setattr(wc, "time", SimpleNamespace(monotonic=clock.__next__, time=time.time, sleep=lambda _seconds: None))
        item._verify_window()
        assert not item.ended and saved == []
        item._picture_size(1024, 768)
        assert item.ended and item.reason == "different-window" and item.pipeline is None
    else:
        item._buffer_width, item._buffer_height = 1024, 768
        with pytest.raises(wc.CaptureError) as error:
            item._verify_window()
        assert error.value.reason == "different-window"
    assert saved == [""]  # and the permission of an earlier share, which now means this window, is forgotten


def test_the_chosen_window_seen_late_keeps_its_permission(monkeypatch):
    saved = []
    monkeypatch.setattr(wc, "save_restore_token", lambda identity, token, path=None: saved.append((identity, token)))
    bigger = raw(UUID, 4242, width=1024, height=768, fullscreen=True)  # it changed shape before it drew
    monkeypatch.setattr(game_windows, "kwin_windows", lambda timeout_ms=4000: [bigger])
    item = session(_unverified=True, _new_token="token")
    item._picture_size(1024, 768)
    assert not item.ended and saved == [("steam:750920", "token")]
    item._picture_size(1024, 768)
    assert len(saved) == 1


def test_a_reused_pid_of_the_helper_is_left_alone():
    other = _sleeper()
    try:
        wc.stop_helper({"state": "running", "pid": other.pid, "pgid": other.pid, "socket": SOCKET})
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_kwin_briefly_silent_is_tolerated_then_ends(monkeypatch):
    monkeypatch.setattr(game_windows, "kwin_window_info", lambda uuid, connection=None: None)
    item = session()
    assert item._check() and item._check()
    assert item._check() is False and item.reason == "window-unknown"


def test_fullscreen_toggle_updates_the_crop(monkeypatch):
    monkeypatch.setattr(game_windows, "kwin_window_info", lambda uuid, connection=None: {"fullscreen": True})
    applied = []
    item = session()
    item._apply_crop = lambda: applied.append(item._decorated)
    assert item._check() is True
    assert applied == [False]


def test_x11_capture_stops_when_compositing_is_suspended(monkeypatch):
    monkeypatch.setattr(x11_windows, "window_alive", lambda display, xid: True)
    monkeypatch.setattr(x11_windows, "compositing_active", lambda display: True)
    monkeypatch.setattr(game_windows, "kwin_compositing_active", lambda connection=None: False)
    item = session("x11")
    assert item._check() is False and item.reason == "compositing-off"


class FakeOffscreen:
    def __init__(self, alive=True):
        self._alive = alive
        self.released = False

    def alive(self):
        return self._alive and not self.released

    def release(self):
        self.released = True


def test_x11_without_a_compositing_manager_keeps_the_game_off_screen_itself(monkeypatch):
    """Window Maker on X11: no compositing manager, so the helper redirects the game window alone."""
    held = []
    monkeypatch.setattr(x11_windows, "window_alive", lambda display, xid: True)
    monkeypatch.setattr(x11_windows, "compositing_active", lambda display: False)
    monkeypatch.setattr(game_windows, "kwin_compositing_active", lambda connection=None: None)

    def keep(display, xid):
        held.append(FakeOffscreen())
        assert (display, xid) == (":0", 0x400001)
        return held[-1]

    monkeypatch.setattr(x11_windows, "keep_offscreen", keep)
    item = session("x11")
    item._check_x11()
    assert len(held) == 1 and item._check() is True and not item.ended
    # Stopping the picture gives the window back to the X server.
    item.stop_picture()
    assert held[0].released and item._offscreen is None


def test_x11_without_any_way_to_keep_the_window_private_never_starts(monkeypatch):
    monkeypatch.setattr(x11_windows, "window_alive", lambda display, xid: True)
    monkeypatch.setattr(x11_windows, "compositing_active", lambda display: False)
    monkeypatch.setattr(game_windows, "kwin_compositing_active", lambda connection=None: None)
    monkeypatch.setattr(x11_windows, "keep_offscreen", lambda display, xid: None)
    with pytest.raises(wc.CaptureError) as error:
        session("x11")._check_x11()
    assert error.value.reason == "compositing-off"


def test_x11_capture_stops_when_its_own_off_screen_picture_is_lost(monkeypatch):
    monkeypatch.setattr(x11_windows, "window_alive", lambda display, xid: True)
    monkeypatch.setattr(x11_windows, "compositing_active", lambda display: False)
    item = session("x11", _offscreen=FakeOffscreen(alive=False))
    assert item._check() is False and item.reason == "compositing-off"


def test_x11_with_a_compositing_manager_needs_no_redirection(monkeypatch):
    monkeypatch.setattr(x11_windows, "window_alive", lambda display, xid: True)
    monkeypatch.setattr(x11_windows, "compositing_active", lambda display: True)
    monkeypatch.setattr(game_windows, "kwin_compositing_active", lambda connection=None: None)
    monkeypatch.setattr(x11_windows, "keep_offscreen", lambda display, xid: pytest.fail("redirected although a compositing manager keeps windows private"))
    item = session("x11")
    item._check_x11()
    assert item._offscreen is None


def test_x11_display_gone_ends_and_a_closed_window_is_looked_for(monkeypatch):
    monkeypatch.setattr(x11_windows, "window_alive", lambda display, xid: None)
    item = session("x11")
    assert item._check() is False and item.reason == "window-closed"
    monkeypatch.setattr(x11_windows, "window_alive", lambda display, xid: False)
    item = session("x11")
    assert item._check() is True and item.phase == "reacquiring" and item.pipeline is None


def test_private_screen_exit_ends_the_session():
    item = session(compositor=FakeCompositor(alive=False))
    assert item._check() is False and item.reason == "compositor-exited"


# ── starting and stopping the helper from the application ───────────────────


class FakeProcess:
    def __init__(self, line: str, *, alive=False):
        self.stdout = io.StringIO(line + "\n" if line else "")
        self.stdin = io.StringIO()
        self.pid = 0
        self._alive = alive

    def poll(self):
        return None if self._alive else 0

    def wait(self, timeout=None):
        return 0


def fake_popen(line, **kwargs):
    def popen(argv, **options):
        assert argv[1:] == ["-I", str(wc.Path(wc.__file__).resolve()), "run"]
        assert options["start_new_session"] is True
        return FakeProcess(line, **kwargs)

    return popen


@pytest.fixture
def no_select(monkeypatch):
    monkeypatch.setattr(wc.select, "select", lambda readers, *_args: (readers, [], []))


def test_ready_helper_reports_its_private_screen(no_select):
    line = json.dumps({"state": "ready", "socket": SOCKET, "render_node": "/dev/dri/renderD128", "width": 1920, "height": 1080})
    started, _process = wc.start_helper(wc.Spec.from_mapping(spec()), popen=fake_popen(line))
    assert (started.socket, started.render_node) == (SOCKET, "/dev/dri/renderD128")


@pytest.mark.parametrize(
    "line, reason",
    [
        (json.dumps({"state": "failed", "reason": "window-closed"}), "window-closed"),
        (json.dumps({"state": "ready", "socket": "wayland-0"}), "capture-failed"),
        (json.dumps({"state": "ready", "socket": SOCKET, "render_node": "/tmp/x"}), "capture-failed"),
        ("not json", "capture-failed"),
    ],
)
def test_failed_or_odd_helper_answers_never_start_sharing(no_select, line, reason):
    with pytest.raises(wc.CaptureError) as error:
        wc.start_helper(wc.Spec.from_mapping(spec()), popen=fake_popen(line))
    assert error.value.reason == reason


def test_unconfirmed_window_times_out_as_not_confirmed(monkeypatch):
    monkeypatch.setattr(wc.select, "select", lambda readers, *_args: ([], [], []))
    with pytest.raises(wc.CaptureError) as error:
        wc.start_helper(wc.Spec.from_mapping(spec()), timeout=0.3, popen=fake_popen("", alive=True))
    assert error.value.reason == "portal-cancelled"


def test_the_wait_for_a_window_ends_when_it_is_cancelled(monkeypatch):
    waits = []
    monkeypatch.setattr(wc.select, "select", lambda readers, *_args: waits.append(True) or ([], [], []))
    with pytest.raises(wc.CaptureError):
        wc.start_helper(wc.Spec.from_mapping(spec()), timeout=1, cancelled=lambda: bool(waits), popen=fake_popen("", alive=True))
    assert len(waits) == 1


def _sleeper(*argv: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", *argv], start_new_session=True)


def test_left_over_private_screen_is_stopped_only_when_it_is_ours():
    ours, other = _sleeper(SOCKET), _sleeper("brp-game-ffffffffffff")
    try:
        wc.stop_helper({"state": "running", "pid": 0, "pgid": ours.pid, "socket": SOCKET})
        wc.stop_helper({"state": "running", "pid": 0, "pgid": other.pid, "socket": SOCKET})
        assert ours.wait(timeout=5) == -signal.SIGTERM
        assert other.poll() is None
    finally:
        for process in (ours, other):
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def test_a_process_that_outlives_its_leader_is_ended_too():
    """dbus-run-session goes at once; a private screen that hangs would stay for good."""
    code = (
        "import signal, subprocess, sys;"
        "child = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1, flush=True); time.sleep(30)'], stdout=subprocess.PIPE);"
        "child.stdout.readline(); print(child.pid, flush=True); signal.pause()"
    )
    leader = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, start_new_session=True)
    try:
        child = int(leader.stdout.readline())
        wc.stop_process_group(leader.pid, wait=leader.wait, grace=0.5)
        assert leader.returncode == -signal.SIGTERM
        deadline = time.monotonic() + 5
        while wc.Path(f"/proc/{child}").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not wc.Path(f"/proc/{child}").exists()
    finally:
        leader.stdout.close()
        try:
            os.killpg(leader.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


STARTING_HELPER = """
import subprocess, sys, time
from big_remote_play.host import window_capture as wc
from test_window_capture import FakeGio

def compositor(self, width, height):
    self.compositor = subprocess.Popen(["sleep", "60"], start_new_session=True)
    print("waiting", self.compositor.pid, flush=True)
    time.sleep(60)

def portal(self, *args, **kwargs):
    print("waiting", 0, flush=True)
    return wc._Portal._request(self, "Start", "(osa{sv})", ["/s", "", {}], 60)

wc.CaptureSession._live_spec = lambda self, spec: spec
wc.CaptureSession._game_family = lambda self: (frozenset(), 0)
wc.CaptureSession._start_compositor = compositor
wc.isolated_render_node = lambda **_kw: ""
wc._Portal.open = portal if sys.argv[1] == "portal" else lambda self, *args, **kwargs: (1, -1, "")
real_init = wc._Portal.__init__
wc._Portal.__init__ = lambda self, _gio, GLib, closed: real_init(self, FakeGio, GLib, closed)
sys.exit(wc.run())
"""


@pytest.mark.parametrize("stage", ["portal", "screen"])
def test_a_stop_while_starting_leaves_nothing_behind(stage):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(path for path in sys.path if path))
    helper = subprocess.Popen([sys.executable, "-c", STARTING_HELPER, stage], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    try:
        helper.stdin.write(json.dumps(spec()) + "\n")
        helper.stdin.close()
        _word, screen = helper.stdout.readline().split()
        time.sleep(0.2)  # the wait itself has begun
        helper.terminate()
        assert helper.wait(timeout=10) == 1
        assert json.loads(helper.stdout.readline()) == {"state": "failed", "reason": "stopped"}
        assert wc.read_state()["reason"] == "stopped"
        assert screen == "0" or not wc.Path(f"/proc/{screen}").exists()
    finally:
        helper.kill()
        helper.wait()
        helper.stdout.close()


def test_helper_run_answers_failed_for_a_bad_spec(tmp_path):
    out = io.StringIO()
    assert wc.run(stdin=io.StringIO(json.dumps(spec(version=9)) + "\n"), stdout=out) == 1
    assert json.loads(out.getvalue()) == {"state": "failed", "reason": "invalid-spec"}


def _screen(modes, current="1"):
    return {
        "outputs": [{"name": "Virtual-0", "enabled": True, "currentModeId": current, "modes": [{"id": mode_id, "size": {"width": w, "height": h}, "refreshRate": r} for mode_id, w, h, r in modes]}]
    }


def test_private_screen_gets_a_fast_mode_then_uses_it():
    tool = "/usr/bin/kscreen-doctor"
    only_60 = _screen([("1", 1280, 720, 60)])
    assert wc.fast_mode_commands(only_60, 1280, 720, tool) == [[tool, "output.Virtual-0.addCustomMode.1280.720.240000.full"]]
    added = _screen([("1", 1280, 720, 60), ("2", 1280, 720, 239.3)])
    assert wc.fast_mode_commands(added, 1280, 720, tool) == [[tool, "output.Virtual-0.mode.2"]]
    assert wc.fast_mode_commands(_screen([("1", 1280, 720, 60), ("2", 1280, 720, 239.3)], current="2"), 1280, 720, tool) == []
    # Anything unexpected (no screen, several screens): leave it at 60 Hz.
    assert wc.fast_mode_commands({"outputs": []}, 1280, 720, tool) == []
    assert wc.fast_mode_commands(None, 1280, 720, tool) == []


def test_private_screen_width_suits_generated_modes():
    width, height = wc.screen_size(wc.Spec.from_mapping(spec(width=500, height=501, scale=1.0)))
    assert width % 8 == 0 and height % 2 == 0 and (width, height) == (496, 500)


def test_window_activation_never_builds_a_script_from_an_invalid_id(monkeypatch):
    scripts = []
    monkeypatch.setattr(game_windows, "_run_kwin_script", lambda script, timeout_ms=4000: scripts.append(script) or "1")
    assert not game_windows.activate_kwin_window('{x"}; workspace.activeWindow = null; //')
    assert scripts == []
    assert game_windows.activate_kwin_window(UUID)
    assert UUID in scripts[0]


def test_a_game_that_stops_drawing_is_reported_once_and_resuming_too(caplog):
    item = session()
    start = item._still_since
    with caplog.at_level("INFO", logger="big-remoteplay"):
        item._note_frames(start + wc.STALL_SECONDS)
        assert "sent no picture" in caplog.text  # never drew: the device sees black
        caplog.clear()
        item._frames = 10
        item._note_frames(start + 6)
        assert "sending pictures again" in caplog.text
        caplog.clear()
        item._note_frames(start + 6 + wc.STALL_SECONDS)
        item._note_frames(start + 7 + wc.STALL_SECONDS)
        assert caplog.text.count("no new picture") == 1


def _fake_sunshine() -> subprocess.Popen:
    """A process named "sunshine" that, like the packaged one, keeps its environment to itself."""
    code = "import ctypes, time; libc = ctypes.CDLL(None); libc.prctl(4, 0, 0, 0, 0); libc.prctl(15, b'sunshine', 0, 0, 0); time.sleep(30)"
    process = subprocess.Popen([sys.executable, "-c", code], env=dict(os.environ, WAYLAND_DISPLAY=SOCKET))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and wc.Path(f"/proc/{process.pid}/comm").read_text().strip() != "sunshine":
        time.sleep(0.05)
    return process


def test_the_capture_stops_only_the_sunshine_of_its_private_screen():
    ours, desktop = _fake_sunshine(), _fake_sunshine()
    try:
        assert not wc.stop_private_sunshine(SOCKET)  # none was started for it
        wc.record_private_sunshine(desktop.pid, "brp-game-ffffffffffff")
        assert not wc.stop_private_sunshine(SOCKET)
        wc.record_private_sunshine(ours.pid, SOCKET)
        assert wc.stop_private_sunshine(SOCKET)
        assert ours.wait(timeout=5) == -signal.SIGTERM
        assert desktop.poll() is None
    finally:
        for process in (ours, desktop):
            if process.poll() is None:
                process.kill()
                process.wait()


def test_a_later_process_with_the_recorded_pid_is_left_alone():
    later = _fake_sunshine()
    try:
        wc.write_state({"pid": later.pid, "started": "1", "socket": SOCKET}, wc._sunshine_file())
        assert not wc.stop_private_sunshine(SOCKET)
        assert later.poll() is None
    finally:
        later.kill()
        later.wait()


def test_without_the_application_the_capture_ends_its_sunshine_after_the_hold(monkeypatch):
    stopped = []
    monkeypatch.setattr(wc, "stop_private_sunshine", lambda socket: stopped.append(socket) or 1)
    item = session()
    assert item._stop_sunshine_and_quit() is False
    assert stopped == [SOCKET]


# ── fullscreen, new modes and replaced windows ─────────────────────────────


def raw(handle, pid, *, app_id="steam_app_750920", width=1920, height=1080, minimized=False, normal=True, fullscreen=False, decoration=(0, 0, 0, 0)):
    return game_windows.RawWindow("kwin", handle, "Game", pid, app_id, app_id, width, height, decoration, 1.0, "DP-1", normal, minimized, fullscreen)


def game(window, identity="steam:750920"):
    steam = identity.split(":", 1)[1] if identity.startswith("steam:") else ""
    return game_windows.GameWindow(window, "Game", game_windows.Launch(launcher="steam" if steam else "", steam_app_id=steam), True)


NEW_UUID = "{99999999-2222-3333-4444-555555555555}"
OTHER_UUID = "{88888888-2222-3333-4444-555555555555}"


def test_the_same_games_only_new_window_is_found():
    new = raw(NEW_UUID, 4242)
    verdict, found = wc.pick_replacement([new], [game(new)], family=frozenset({4242}), identity="steam:750920")
    assert verdict == "found" and found.window.handle == NEW_UUID
    # The identity alone is enough when the game restarted its process.
    respawned = raw(NEW_UUID, 777)
    assert wc.pick_replacement([respawned], [game(respawned)], family=frozenset({4242}), identity="steam:750920")[0] == "found"


@pytest.mark.parametrize(
    "windows, verdict",
    [
        ([], "none"),
        ([raw(NEW_UUID, 5000, app_id="firefox")], "none"),  # another program: never shown
        ([raw(NEW_UUID, 4242, minimized=True)], "none"),  # no picture yet
        ([raw(NEW_UUID, 4242), raw(OTHER_UUID, 4242)], "ambiguous"),  # a launcher and the game: never guessed
        ([raw(NEW_UUID, 4242), raw(OTHER_UUID, 4242, app_id="the.launcher")], "ambiguous"),
    ],
)
def test_no_window_or_two_candidates_are_never_guessed(windows, verdict):
    games = [game(window, "steam:750920" if window.pid == 4242 else "app:firefox") for window in windows]
    assert wc.pick_replacement(windows, games, family=frozenset({4242}), identity="steam:750920") == (verdict, None)


def test_a_second_window_of_the_same_application_blocks_a_silent_restore():
    """KDE restores a saved permission by application id: it could pick the other one."""
    candidate = raw(NEW_UUID, 4242, app_id="steam_app_default")
    unrelated = raw(OTHER_UUID, 9999, app_id="steam_app_default")
    assert wc.pick_replacement([candidate, unrelated], [game(candidate)], family=frozenset({4242}), identity="steam:750920") == ("ambiguous", None)


def test_crop_has_a_scale_per_axis_and_one_matching_side_is_the_same_window():
    # Xwayland shows a 1920-wide game in a 2560-wide frame: only the width is scaled.
    window = wc.Spec.from_mapping(spec(width=2560, height=1080, scale=1.0, decoration=[0, 30, 0, 0]))
    assert wc.crop_for(window, 1920, True, 1110) == (0, 30, 0, 0)
    assert wc.aspect_matches((2560, 1110), (1920, 1110))  # the Cyberpunk 2077 case of the investigation
    assert not wc.aspect_matches((2560, 1110), (1280, 720))


def test_helper_counts_as_running_while_it_looks_for_the_new_window(monkeypatch):
    monkeypatch.setattr(wc, "_is_helper", lambda pid: True)
    assert wc.helper_running({"state": "reacquiring", "pid": 4242})
    assert not wc.helper_running({"state": "ended", "pid": 4242})


class FakePortal:
    instances: ClassVar[list] = []

    def __init__(self, *_args):
        self.closed = False
        self.remotes = 0
        FakePortal.instances.append(self)

    def open(self, token, *, timeout=0):
        return 66, 31, "newtoken"

    def open_remote(self):
        self.remotes += 1
        return 32

    def stop_waiting(self):
        return False

    def close(self):
        self.closed = True


def reacquiring_session(monkeypatch, windows):
    monkeypatch.setattr(game_windows, "kwin_window_info", lambda uuid, connection=None: {})
    monkeypatch.setattr(game_windows, "kwin_windows", lambda timeout_ms=4000: list(windows))
    monkeypatch.setattr(game_windows, "read_process", lambda pid, proc=None: None)
    monkeypatch.setattr(game_windows, "all_processes", lambda proc=None: [])
    monkeypatch.setattr(wc, "_Portal", FakePortal)
    monkeypatch.setattr(wc, "save_restore_token", lambda identity, token, path=None: None)
    item = session()
    mirrors, activated, resized = [], [], []
    item._start_mirror = lambda node: mirrors.append((node, item.spec.handle))
    item._verify_window = lambda: None
    item._activate_game = lambda: activated.append(item.spec.handle)
    item._use_fast_refresh = lambda width, height: resized.append((width, height)) or True
    assert item._check() is True and item.phase == "reacquiring"
    return item, mirrors, activated, resized


def test_a_window_that_never_drew_is_not_asked_for_again(monkeypatch):
    """Its permission is not in the file yet: without it KDE would ask in the middle of the share."""
    asked = []
    monkeypatch.setattr(FakePortal, "open", lambda self, token, *, timeout=0: asked.append(token) or (66, 31, "next"))
    item, _mirrors, _activated, _resized = reacquiring_session(monkeypatch, [raw(NEW_UUID, 4242)])
    item._new_token = "pending"
    item._reacquire_tick()
    assert asked == ["pending"] and item._new_token == "next"


def test_nothing_waits_for_the_portal_after_a_stop():
    asked = wc._Portal(FakeGio, GLib, lambda: None)
    asked.stop_waiting()
    started = time.monotonic()
    with pytest.raises(wc.CaptureError):
        asked._request("Start", "(osa{sv})", ["/s", "", {}], 2)
    assert time.monotonic() - started < 1


def test_a_stop_together_with_the_portals_answer_is_kept(monkeypatch):
    """The answer came first, so the wait itself succeeded."""
    item = session()
    item.portal = SimpleNamespace(stop_waiting=lambda: True)
    item._live_spec = lambda spec: spec
    item._open_portal = lambda _timeout: item.interrupt_start() or 66
    item._start_compositor = lambda *_size: pytest.fail("a private screen was started")
    with pytest.raises(wc._StopAsked):
        item.start()

    item, mirrors, _activated, _resized = reacquiring_session(monkeypatch, [raw(NEW_UUID, 4242)])
    monkeypatch.setattr(FakePortal, "open", lambda self, token, *, timeout=0: item._on_signal() and (66, os.open(os.devnull, os.O_RDONLY), "next"))
    item._reacquire_tick()
    assert item.ended and item.reason == "stopped" and mirrors == []


def test_a_second_signal_does_not_interrupt_the_teardown(monkeypatch):
    handlers = {}
    after = []

    class Starting:
        def __init__(self, _spec, *, emit):
            self.stop_asked = False

        def start(self):
            try:
                handlers[signal.SIGTERM](signal.SIGTERM, None)
            finally:
                after.append(dict(handlers))

        def interrupt_start(self):
            self.stop_asked = True
            raise wc._StopAsked

        def teardown(self):
            pass

    monkeypatch.setattr(wc.signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(wc, "CaptureSession", Starting)
    assert wc.run(stdin=io.StringIO(json.dumps(spec()) + "\n"), stdout=io.StringIO()) == 1
    assert after == [dict.fromkeys(wc.STOP_SIGNALS, signal.SIG_IGN)]


def test_a_stop_ends_the_wait_for_the_portal_at_once(monkeypatch):
    waiting = wc._Portal(FakeGio, GLib, lambda: None)
    item, mirrors, _activated, _resized = reacquiring_session(monkeypatch, [raw(NEW_UUID, 4242)])
    waiting.open = lambda *_args, **_kw: waiting._request("Start", "(osa{sv})", ["/s", "", {}], 3)
    monkeypatch.setattr(wc, "_Portal", lambda *_args: waiting)
    GLib.timeout_add(50, lambda: item._on_signal() and False)
    started = time.monotonic()
    item._reacquire_tick()
    assert time.monotonic() - started < 2
    assert item.ended and item.reason == "stopped" and mirrors == []


def test_a_game_that_replaces_its_window_keeps_being_shared(monkeypatch):
    new = raw(NEW_UUID, 4242, width=2560, height=1440, fullscreen=True)
    item, mirrors, activated, resized = reacquiring_session(monkeypatch, [new])
    assert item._reacquire_tick() is False
    assert item.phase == "running" and not item.ended
    assert mirrors == [(66, NEW_UUID)] and activated == [NEW_UUID]
    assert item.spec.width == 2560 and item.screen == (2560, 1440) and resized == [(2560, 1440)]
    state = wc.read_state()
    assert state["state"] == "running" and state["handle"] == NEW_UUID


def test_two_possible_windows_end_the_share_instead_of_guessing(monkeypatch):
    item, mirrors, _activated, _resized = reacquiring_session(monkeypatch, [raw(NEW_UUID, 4242), raw(OTHER_UUID, 4242)])
    assert item._reacquire_tick() is True and mirrors == []  # waits for one of them to go
    item._reacquire_deadline = time.monotonic() - 1
    assert item._reacquire_tick() is False
    assert item.ended and item.reason == "window-ambiguous" and mirrors == []


def test_a_share_stopped_from_kde_while_the_window_is_open_is_not_restarted(monkeypatch):
    monkeypatch.setattr(game_windows, "kwin_window_info", lambda uuid, connection=None: {"fullscreen": False})
    item = session()
    item._source_lost("portal-closed")
    assert item.ended and item.reason == "portal-closed" and item.phase == "ended"


def test_a_new_size_reconnects_the_mirror_after_the_screen_changed_mode(monkeypatch):
    """GStreamer's Wayland sink crashes when its output changes mode: never while connected."""
    monkeypatch.setattr(wc.shutil, "which", lambda name: "/usr/bin/" + name)
    item = session(portal=FakePortal())
    events = []
    item._find_window = lambda handle: raw(UUID, 4242, width=3440, height=1440, fullscreen=True)
    item._stop_mirror = lambda: events.append("mirror down")
    item._use_fast_refresh = lambda width, height: events.append(("mode", width, height)) or True
    item._start_mirror = lambda node: events.append(("mirror up", node, item._fd))
    item._follow_new_size()
    assert events == ["mirror down", ("mode", 3440, 1440), ("mirror up", 55, 32)]
    assert item.screen == (3440, 1440) and item._decorated is False
    assert wc.read_state()["state"] == "running"


def test_a_resize_to_the_same_screen_only_updates_the_crop(monkeypatch):
    item = session(portal=FakePortal())
    item.screen = (1920, 1080)
    item._find_window = lambda handle: raw(UUID, 4242, width=1920, height=1080, decoration=(0, 30, 0, 0))  # windowed again, same size
    item._stop_mirror = lambda: pytest.fail("the mirror must stay connected")
    item._follow_new_size()
    assert item.spec.decoration == (0, 30, 0, 0) and item._decorated


def test_a_dead_stream_is_restarted_once_per_window(monkeypatch):
    monkeypatch.setattr(game_windows, "kwin_window_info", lambda uuid, connection=None: {"minimized": False})
    lost = []
    item = session()
    item._source_lost = lambda reason, detail="": lost.append(reason)
    item._awaiting_since = time.monotonic() - wc.FIRST_PICTURE_SECONDS - 1
    assert item._check() is True and lost == ["stalled"]
    item._awaiting_since = time.monotonic() - wc.FIRST_PICTURE_SECONDS - 1
    assert item._check() is True and lost == ["stalled"]  # the same window: only logged


def test_a_minimized_or_drawing_game_is_not_a_dead_stream(monkeypatch):
    monkeypatch.setattr(game_windows, "kwin_window_info", lambda uuid, connection=None: {"minimized": True})
    item = session()
    item._source_lost = lambda reason, detail="": pytest.fail("minimized games send no picture")
    item._awaiting_since = time.monotonic() - wc.FIRST_PICTURE_SECONDS - 1
    assert item._check() is True
    item._frames = 3  # pictures arrived
    item._awaiting_since = time.monotonic() - wc.FIRST_PICTURE_SECONDS - 1
    monkeypatch.setattr(game_windows, "kwin_window_info", lambda uuid, connection=None: {"minimized": False})
    assert item._check() is True and item._awaiting_since is None


def test_off_screen_redirection_is_refused_without_an_x_server():
    assert x11_windows.keep_offscreen("unreachable.invalid:93", 0x400001) is None
