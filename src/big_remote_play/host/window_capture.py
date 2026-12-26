"""Share one game window as a private screen that holds nothing else.

Sunshine only captures whole screens (outputs). Game Window gives it a screen
of its own: a headless compositor (``kwin_wayland --virtual``) in which the
only client is a mirror of the chosen window. The desktop, panels,
notifications and every other window do not exist there, so they cannot be
streamed, whatever happens on the real screen.

The window's picture comes from the desktop's own window capture:

- Wayland (KDE): the ScreenCast portal with the *window* source type. KWin
  renders just that window off-screen into a PipeWire DMA-BUF stream; windows
  above it are not part of it. KDE asks the person to confirm the window the
  first time and restores it silently afterwards.
- X11 (and Xwayland games on Big WindowMaker's Wayland session): the window's
  own contents (``ximagesrc xid=``). This is only private while the window
  keeps its own off-screen picture: a compositing manager (or Xwayland) gives
  every window one; without one (Window Maker, Openbox…) the helper asks the
  X server for an automatic Composite redirection of that window alone. When
  neither holds, capture stops.

This file runs as a separate helper process (like Sunshine, it outlives the
window). It stops itself, and says why, when the window closes, the capture
fails or its screen goes away. It never falls back to the desktop.

Protocol: the spec arrives as one JSON object on stdin; the helper answers
with one JSON line on stdout (``ready`` or ``failed``) and keeps a state file
in the private runtime directory until it exits.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import logging
import os
import re
import secrets
import select
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

_log = logging.getLogger("big-remoteplay")

SPEC_VERSION = 1
_UUID_RE = re.compile(r"^\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}$")
_XID_RE = re.compile(r"^0x[0-9a-f]{1,8}$")
_X_DISPLAY_RE = re.compile(r"^[A-Za-z0-9._-]{0,64}:[0-9]{1,4}(\.[0-9]{1,2})?$")
_SOCKET_RE = re.compile(r"^brp-game-[0-9a-f]{12}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_IDENTITY_RE = re.compile(r"^(steam|app|exe):(?:[^\s/]| ){1,160}$")  # Wine names a window after its program, spaces included
_RENDER_NODE_RE = re.compile(r"^/dev/dri/renderD[0-9]{3}$")
MAX_WIDTH, MAX_HEIGHT = 7680, 4320
READY_TIMEOUT = 200.0  # the portal waits for the person to confirm the window
PORTAL_TIMEOUT = 180.0
COMPOSITOR_TIMEOUT = 15.0
WATCH_INTERVAL_MS = 1000
STALL_SECONDS = 5
STOP_GRACE = 5.0
# The helper ends its private screen (up to STOP_GRACE) and closes the portal before it exits.
HELPER_STOP_GRACE = STOP_GRACE + 5.0
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
HOLD_SECONDS = 8  # the empty private screen waits this long for the application to stop Sunshine
# A game that replaces its window (fullscreen, a new mode) gets this long to show the new one.
REACQUIRE_SECONDS = 15.0
# A game that was closed (from the other device, or it crashed): the private
# screen stays empty and Sunshine stays reachable while the application that
# started this helper runs; the same game's next window is looked for this often.
WAIT_INTERVAL_MS = 2000
REACQUIRE_PORTAL_TIMEOUT = 60.0  # a restore that falls back to KDE's window dialog
# A new size settles (games switch mode in a few steps) before the private screen follows it.
RESIZE_SETTLE_MS = 800
# After the picture was (re)connected or changed size, this long without one picture is a dead stream.
FIRST_PICTURE_SECONDS = 10.0

# Why a session ended. The UI maps these codes to sentences.
REASONS = (
    "stopped",
    "window-closed",
    "window-unknown",
    "compositing-off",
    "capture-failed",
    "compositor-exited",
    "portal-closed",
    "portal-cancelled",
    "portal-unavailable",
    "different-window",
    "compositor-failed",
    "invalid-spec",
    "window-ambiguous",
    "stalled",
)


# States of a helper that is still serving its private screen.
LIVE_STATES = ("running", "reacquiring", "waiting")


class CaptureError(RuntimeError):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason if reason in REASONS else "capture-failed"
        self.detail = detail


# ── the spec ──────────────────────────────────────────────────────────────


class _StopAsked(BaseException):
    """Someone asked the helper to stop while it was starting. Not an ``Exception``: no "best effort" step may swallow it."""


@dataclass(frozen=True)
class Spec:
    backend: str  # "kwin" or "x11"
    handle: str  # KWin UUID or X11 window id
    width: int  # picture size in logical pixels (no decoration)
    height: int
    scale: float = 1.0
    decoration: tuple[int, int, int, int] = (0, 0, 0, 0)  # left, top, right, bottom (logical)
    identity: str = ""
    display: str = ""  # X11 display name (x11 only)
    fps: int = 60  # X11 polling rate; Wayland follows the game
    name: str = ""  # shown by the application while sharing (private runtime state only)

    @classmethod
    def from_mapping(cls, data: object) -> Spec:
        if not isinstance(data, dict) or data.get("version") != SPEC_VERSION:
            raise CaptureError("invalid-spec", "unsupported spec")
        backend = data.get("backend")
        handle = str(data.get("handle") or "")
        if backend == "kwin":
            if not _UUID_RE.fullmatch(handle):
                raise CaptureError("invalid-spec", "bad window id")
        elif backend == "x11":
            if not _XID_RE.fullmatch(handle) or not _X_DISPLAY_RE.fullmatch(str(data.get("display") or "")):
                raise CaptureError("invalid-spec", "bad X11 window or display")
        else:
            raise CaptureError("invalid-spec", "bad backend")
        try:
            width, height = int(data["width"]), int(data["height"])
            scale = float(data.get("scale") or 1.0)
            decoration = tuple(int(value) for value in data.get("decoration") or (0, 0, 0, 0))
            fps = int(data.get("fps") or 60)
        except (KeyError, TypeError, ValueError) as error:
            raise CaptureError("invalid-spec", "bad size") from error
        if not (64 <= width <= MAX_WIDTH and 64 <= height <= MAX_HEIGHT) or not 0.5 <= scale <= 4.0:
            raise CaptureError("invalid-spec", "bad size")
        if len(decoration) != 4 or any(not 0 <= value <= 512 for value in decoration):
            raise CaptureError("invalid-spec", "bad decoration")
        identity = str(data.get("identity") or "")
        if identity and not _IDENTITY_RE.fullmatch(identity):
            identity = ""
        name = "".join(char for char in str(data.get("name") or "") if char.isprintable())[:200]
        return cls(backend, handle, width, height, scale, decoration, identity, str(data.get("display") or ""), max(15, min(fps, 144)), name)

    def to_mapping(self) -> dict[str, object]:
        return {
            "version": SPEC_VERSION,
            "backend": self.backend,
            "handle": self.handle,
            "width": self.width,
            "height": self.height,
            "scale": self.scale,
            "decoration": list(self.decoration),
            "identity": self.identity,
            "display": self.display,
            "fps": self.fps,
            "name": self.name,
        }


def screen_size(spec: Spec) -> tuple[int, int]:
    """The private screen: the game's picture in device pixels, even, bounded.

    The same size as the picture means the mirror is never scaled; Sunshine
    then scales once, to what the device asked for.
    """
    scale = spec.scale if spec.backend == "kwin" else 1.0

    def fit(value: float, limit: int, step: int) -> int:
        return max(64, min(limit, round(value) // step * step))

    # Width in steps of 8: a high refresh mode for the screen is generated
    # with CVT timings, whose width is always a multiple of 8.
    return fit(spec.width * scale, MAX_WIDTH, 8), fit(spec.height * scale, MAX_HEIGHT, 2)


FAST_REFRESH_MHZ = 240000


def fast_mode_commands(payload: object, width: int, height: int, tool: str) -> list[list[str]]:
    """``kscreen-doctor`` calls that give the private screen a 240 Hz mode.

    The virtual screen repaints at its refresh rate; at the default 60 Hz a
    game frame waits up to 16.7 ms (8.3 ms on average) before Sunshine can
    capture it, at 240 Hz about 2 ms. Nothing else changes.
    """
    from big_remote_play.host.stream_display import parse_outputs

    outputs = [output for output in parse_outputs(payload) if output.enabled]
    if len(outputs) != 1:
        return []
    output = outputs[0]
    fast = next((mode for mode in output.modes if (mode.width, mode.height) == (width, height) and mode.refresh >= 200), None)
    if fast is None:
        return [[tool, f"output.{output.name}.addCustomMode.{width}.{height}.{FAST_REFRESH_MHZ}.full"]]
    if fast.mode_id != output.mode_id:
        return [[tool, f"output.{output.name}.mode.{fast.mode_id}"]]
    return []


def activate_game(spec: Spec) -> bool:
    """Bring the shared game to the front (worker thread).

    Sunshine sends keyboard and mouse to the active window, and many games
    slow down or mute themselves while they are not the active window. Done
    when sharing starts and again whenever a device starts playing: approving
    that device in Big Remote Play moved the focus away from the game.
    """
    from big_remote_play.host import game_windows, x11_windows

    if spec.backend == "kwin":
        activated = game_windows.activate_kwin_window(spec.handle)
    else:
        activated = x11_windows.activate_window(spec.display, int(spec.handle, 16))
    if not activated:
        _log.info("Game Window: could not bring the game to the front; click it once so it receives the keyboard")
    return bool(activated)


def compositor_argv(socket: str, width: int, height: int, *, which: Callable[[str], str | None] = shutil.which) -> list[str]:
    """The isolated screen. Its own D-Bus keeps it from taking desktop services."""
    if not _SOCKET_RE.fullmatch(socket):
        raise CaptureError("invalid-spec", "bad socket name")
    kwin = which("kwin_wayland")
    if not kwin:
        raise CaptureError("compositor-failed", "kwin_wayland not found")
    argv = [kwin, "--virtual", "--no-lockscreen", "--no-global-shortcuts", "--no-kactivities", "--socket", socket, "--width", str(width), "--height", str(height)]
    session_bus = which("dbus-run-session")
    return [session_bus, "--", *argv] if session_bus else argv


def compositor_env(base: Mapping[str, str], config_home: str = "", render_node: str = "") -> dict[str, str]:
    """No path back to the desktop: no display, no session bus, normal permission checks.

    With ``config_home`` the private screen keeps its settings there: KWin
    otherwise saves its output layout into the desktop's own
    ``kwinoutputconfig.json`` (two compositors writing one file) and the next
    private screen comes back with an earlier game's size.

    With ``render_node`` the private screen draws on that GPU, the one
    Sunshine is told to encode on (``adapter_name``). KWin 6.8 picks a GPU of
    its own otherwise (the dedicated one on an AMD iGPU + dGPU machine) and
    Sunshine cannot import its frames: sound, no picture.
    """
    # KWIN_RENDER_NODES from the desktop could limit KWin to another GPU than the pinned one
    # (KWin 6.8 then falls back to a software device, or does not start).
    drop = ("WAYLAND_DISPLAY", "WAYLAND_SOCKET", "DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "KWIN_WAYLAND_NO_PERMISSION_CHECKS", "KWIN_DRM_DEVICES", "KWIN_RENDER_NODES")
    env = {key: value for key, value in base.items() if key not in drop}
    if config_home:
        env["XDG_CONFIG_HOME"] = config_home
    if _RENDER_NODE_RE.fullmatch(render_node):
        env["KWIN_DRM_DEVICES"] = render_node
    return env


def mirror_description(spec: Spec, socket: str, *, node: int = 0, fd: int = -1) -> str:
    """GStreamer pipeline text; every value is validated first (no free text)."""
    if not _SOCKET_RE.fullmatch(socket):
        raise CaptureError("invalid-spec", "bad socket name")
    sink = f"waylandsink name=sink display={socket} fullscreen=true sync=false"
    if spec.backend == "kwin":
        if fd < 0 or node <= 0:
            raise CaptureError("capture-failed", "no PipeWire stream")
        # DMA-BUF all the way: videocrop only attaches crop metadata that the
        # compositor applies (the title bar is not sent), nothing is copied.
        return f"pipewiresrc name=source fd={int(fd)} path={int(node)} always-copy=false ! videocrop name=crop ! {sink}"
    xid = int(spec.handle, 16)
    return f"ximagesrc name=source display-name={spec.display} xid={xid} use-damage=false show-pointer=true ! video/x-raw,framerate={spec.fps}/1 ! videoconvert ! {sink}"


# ── the GPU the private screen renders on ─────────────────────────────────


class _DrmDevice(ctypes.Structure):
    _fields_ = [("nodes", ctypes.POINTER(ctypes.c_char_p)), ("available_nodes", ctypes.c_int), ("bustype", ctypes.c_int)]


_DRM_NODE_RENDER = 2


_DRM_SYSFS = Path("/sys/class/drm")
# The first KWin whose virtual backend reads KWIN_DRM_DEVICES (6.7 opens libdrm's first device).
KWIN_PINS_VIRTUAL_GPU: tuple[int, int] = (6, 8)


def kwin_version(*, which: Callable[[str], str | None] = shutil.which, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> tuple[int, int] | None:
    """KWin's major and minor version (``kwin_wayland --version``: "kwin 6.8.2"), or None."""
    kwin = which("kwin_wayland")
    if not kwin:
        return None
    try:
        out = run([kwin, "--version"], capture_output=True, text=True, timeout=5, check=False).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"\bkwin\s+(\d+)\.(\d+)", out)
    return (int(match.group(1)), int(match.group(2))) if match else None


def kwin_pins_gpu() -> bool:
    """Whether this KWin draws the private screen on the GPU in KWIN_DRM_DEVICES."""
    version = kwin_version()
    return version is not None and version >= KWIN_PINS_VIRTUAL_GPU


def _boot_vga(render_node: str) -> bool:
    """Whether the firmware started on this GPU: the one driving the monitors."""
    try:
        return (_DRM_SYSFS / Path(render_node).name / "device" / "boot_vga").read_text(encoding="ascii").strip() == "1"
    except (OSError, UnicodeDecodeError):
        return False


def isolated_render_node(*, load: Callable[[], object | None] | None = None, prefer_boot: bool = True) -> str | None:
    """The private screen's GPU: the boot GPU, else libdrm's first device.

    ``prefer_boot`` only where the pin works (KWin 6.8 or newer, ``kwin_version``):
    KWin 6.7 ignores KWIN_DRM_DEVICES and always draws on libdrm's first device,
    so Sunshine must encode there.

    The screen is pinned to it (``compositor_env``) and Sunshine encodes on it
    (``adapter_name``): a DMA-BUF from one GPU cannot be imported by the
    other's encoder, and the stream is black. KWin 6.8 picks the boot GPU; a
    private screen pinned to the other one (Renoir iGPU beside an RX 9060 XT)
    reaches Sunshine empty.
    """
    lib = load() if load is not None else _load_libdrm()
    if lib is None:
        return None
    nodes: list[str] = []
    try:
        count = lib.drmGetDevices2(0, None, 0)  # type: ignore[attr-defined]
        if count <= 0:
            return None
        devices = (ctypes.POINTER(_DrmDevice) * count)()
        found = lib.drmGetDevices2(0, devices, count)  # type: ignore[attr-defined]
        try:
            for index in range(max(0, found)):
                device = devices[index].contents
                if device.available_nodes & (1 << _DRM_NODE_RENDER):
                    path = device.nodes[_DRM_NODE_RENDER].decode("utf-8", "replace")
                    if _RENDER_NODE_RE.fullmatch(path):
                        nodes.append(path)
        finally:
            lib.drmFreeDevices(devices, found)  # type: ignore[attr-defined]
    except (OSError, ValueError, AttributeError):
        return None
    boot = next((node for node in nodes if _boot_vga(node)), None) if prefer_boot else None
    return boot or (nodes[0] if nodes else None)


def _load_libdrm():
    name = ctypes.util.find_library("drm") or "libdrm.so.2"
    try:
        lib = ctypes.CDLL(name)
    except OSError:
        return None
    lib.drmGetDevices2.restype = ctypes.c_int
    lib.drmGetDevices2.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    lib.drmFreeDevices.argtypes = [ctypes.c_void_p, ctypes.c_int]
    return lib


# ── private files ─────────────────────────────────────────────────────────


def runtime_dir() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "big-remote-play"


def state_file() -> Path:
    return runtime_dir() / "game-window.json"


def read_state(path: Path | None = None) -> dict[str, object] | None:
    try:
        data = json.loads((path or state_file()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_state(state: Mapping[str, object], path: Path | None = None) -> None:
    from big_remote_play.utils.secure_io import secure_write_text

    target = path or state_file()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    secure_write_text(str(target), json.dumps(dict(state)))


def clear_state(path: Path | None = None) -> None:
    (path or state_file()).unlink(missing_ok=True)


def _tokens_file() -> Path:
    from big_remote_play import paths

    return paths.CONFIG_DIR / "game-window-portal.json"


def load_restore_token(identity: str, path: Path | None = None) -> str:
    """The portal's permission to show the same game again without asking."""
    if not identity:
        return ""
    try:
        data = json.loads((path or _tokens_file()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    token = data.get(identity) if isinstance(data, dict) else None
    return token if isinstance(token, str) and _TOKEN_RE.fullmatch(token) else ""


def save_restore_token(identity: str, token: str, path: Path | None = None) -> None:
    """Keep the permission for this game, or forget it with an empty ``token``: KDE then asks again next time."""
    from big_remote_play.utils.secure_io import read_json_object, secure_write_text

    if not identity or (token and not _TOKEN_RE.fullmatch(token)):
        return
    target = path or _tokens_file()
    try:
        data = read_json_object(target) or {}
        if token:
            data[identity] = token
        elif data.pop(identity, None) is None:
            return
        # A handful of games at most; the oldest entries go first.
        secure_write_text(str(target), json.dumps(dict(list(data.items())[-64:])))
    except OSError as error:
        _log.warning("Game Window: the permission for this game was not saved: %s", error)


# ── the helper process ────────────────────────────────────────────────────


class _Portal:
    """ScreenCast portal session for one window (Wayland)."""

    SOURCE_WINDOW = 2
    CURSOR_HIDDEN, CURSOR_EMBEDDED = 1, 2
    PERSIST_UNTIL_REVOKED = 2

    def __init__(self, Gio, GLib, on_closed: Callable[[], None]) -> None:
        self.Gio, self.GLib = Gio, GLib
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = (self.bus.get_unique_name() or "")[1:].replace(".", "_")
        self.session = ""
        self._on_closed = on_closed
        self._closed_subscription = 0
        self._waiting = GLib.MainLoop()  # runs only while an answer is awaited
        self._given_up = False

    def _properties(self) -> dict:
        reply = self.bus.call_sync(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.DBus.Properties",
            "GetAll",
            self.GLib.Variant("(s)", ("org.freedesktop.portal.ScreenCast",)),
            None,
            self.Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        return dict(reply.unpack()[0])

    def _request(self, method: str, signature: str, args: list, timeout: float) -> tuple[int, dict]:
        GLib, Gio = self.GLib, self.Gio
        token = "brp" + secrets.token_hex(6)
        path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{token}"
        result: dict[str, object] = {}
        loop = self._waiting

        def on_response(_connection, _sender, _path, _interface, _signal, parameters) -> None:
            result["code"], result["results"] = parameters.unpack()
            loop.quit()

        subscription = self.bus.signal_subscribe("org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request", "Response", path, None, Gio.DBusSignalFlags.NONE, on_response)
        args[-1]["handle_token"] = GLib.Variant("s", token)
        try:
            self.bus.call_sync(
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
                "org.freedesktop.portal.ScreenCast",
                method,
                GLib.Variant(signature, tuple(args)),
                None,
                Gio.DBusCallFlags.NONE,
                10000,
                None,
            )
            timer = GLib.timeout_add(int(timeout * 1000), lambda: loop.quit() or False)
            if not self._given_up:
                loop.run()
            if "code" not in result:
                raise CaptureError("portal-cancelled", "no answer from the portal")
            GLib.source_remove(timer)
        finally:
            self.bus.signal_unsubscribe(subscription)
        return int(result["code"]), dict(result["results"])  # type: ignore[arg-type]

    def open(self, restore_token: str, *, timeout: float = PORTAL_TIMEOUT) -> tuple[int, int, str]:
        """``(node id, PipeWire fd, new restore token)`` for the window the person confirms."""
        GLib = self.GLib
        try:
            properties = self._properties()
        except GLib.Error as error:
            raise CaptureError("portal-unavailable", error.message) from error
        if not int(properties.get("AvailableSourceTypes", 0)) & self.SOURCE_WINDOW:
            raise CaptureError("portal-unavailable", "the portal cannot share a single window")
        cursor = self.CURSOR_EMBEDDED if int(properties.get("AvailableCursorModes", 0)) & self.CURSOR_EMBEDDED else self.CURSOR_HIDDEN
        try:
            code, results = self._request("CreateSession", "(a{sv})", [{"session_handle_token": GLib.Variant("s", "brps" + secrets.token_hex(6))}], 30)
            if code != 0:
                raise CaptureError("portal-unavailable", "session refused")
            self.session = str(results.get("session_handle") or "")
            self._closed_subscription = self.bus.signal_subscribe(
                "org.freedesktop.portal.Desktop", "org.freedesktop.portal.Session", "Closed", self.session, None, self.Gio.DBusSignalFlags.NONE, lambda *_args: self._on_closed()
            )
            options = {
                "types": GLib.Variant("u", self.SOURCE_WINDOW),
                "multiple": GLib.Variant("b", False),
                "cursor_mode": GLib.Variant("u", cursor),
                "persist_mode": GLib.Variant("u", self.PERSIST_UNTIL_REVOKED),
            }
            if restore_token:
                options["restore_token"] = GLib.Variant("s", restore_token)
            code, _results = self._request("SelectSources", "(oa{sv})", [self.session, options], 30)
            if code != 0:
                raise CaptureError("portal-unavailable", "sources refused")
            code, results = self._request("Start", "(osa{sv})", [self.session, "", {}], timeout)
            if code != 0:
                raise CaptureError("portal-cancelled", "window not confirmed")
            streams = results.get("streams") or []
            if len(streams) != 1 or int(dict(streams[0][1]).get("source_type", self.SOURCE_WINDOW)) != self.SOURCE_WINDOW:
                raise CaptureError("different-window", "the portal did not return one window")
            node = int(streams[0][0])
        except GLib.Error as error:
            raise CaptureError("portal-unavailable", error.message) from error
        fd = self.open_remote()
        token = str(results.get("restore_token") or "")
        return node, fd, token if _TOKEN_RE.fullmatch(token) else ""

    def open_remote(self) -> int:
        """A new connection to this session's stream (the mirror owns and closes each one)."""
        GLib = self.GLib
        try:
            reply, fds = self.bus.call_with_unix_fd_list_sync(
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
                "org.freedesktop.portal.ScreenCast",
                "OpenPipeWireRemote",
                GLib.Variant("(oa{sv})", (self.session, {})),
                GLib.VariantType("(h)"),
                self.Gio.DBusCallFlags.NONE,
                10000,
                None,
                None,
            )
            return fds.get(reply.unpack()[0])
        except GLib.Error as error:
            raise CaptureError("portal-unavailable", error.message) from error

    def stop_waiting(self) -> bool:
        """Give up on the answer being awaited, and on any later one: whether one was."""
        self._given_up = True
        waiting = self._waiting.is_running()
        self._waiting.quit()
        return waiting

    def close(self) -> None:
        if self._closed_subscription:
            self.bus.signal_unsubscribe(self._closed_subscription)
            self._closed_subscription = 0
        if self.session:
            try:
                self.bus.call_sync("org.freedesktop.portal.Desktop", self.session, "org.freedesktop.portal.Session", "Close", None, None, self.Gio.DBusCallFlags.NONE, 3000, None)
            except self.GLib.Error:
                pass
            self.session = ""


def aspect_matches(expected: tuple[float, float], actual: tuple[int, int], tolerance: float = 0.04) -> bool:
    """Whether the stream has the chosen window's shape (catches a different window picked in the dialog).

    One side equal to the window's (within 2 %) also counts: Xwayland shows a
    game that set a lower resolution scaled on one axis only, so its picture
    keeps the window's height while the width differs.
    """
    if not all(expected) or not all(actual):
        return True
    wanted = expected[0] / expected[1]
    if abs(actual[0] / actual[1] - wanted) <= wanted * tolerance:
        return True
    return any(abs(have - want) <= want * 0.02 for have, want in zip(actual, expected, strict=True))


def crop_for(spec: Spec, buffer_width: int, decorated: bool, buffer_height: int = 0) -> tuple[int, int, int, int]:
    """Title bar and borders in buffer pixels (none for fullscreen/borderless).

    Each axis has its own scale: a game shown scaled by Xwayland fills the
    window's frame with a picture of another shape.
    """
    if spec.backend != "kwin" or not decorated or not any(spec.decoration):
        return (0, 0, 0, 0)
    left, top, right, bottom = spec.decoration
    frame_width = spec.width + left + right
    frame_height = spec.height + top + bottom
    scale_x = buffer_width / frame_width if frame_width else spec.scale
    scale_y = buffer_height / frame_height if buffer_height and frame_height else scale_x
    return (round(left * scale_x), round(top * scale_y), round(right * scale_x), round(bottom * scale_y))


def pick_replacement(raw: Sequence, games: Sequence, *, family: frozenset[int], identity: str) -> tuple[str, object | None]:
    """The window that took over from a game's closed one: ``("found", game)``,
    ``("none", None)`` while it is not open yet, or ``("ambiguous", None)``.

    It must belong to the same game (its process family, or the same game
    identity), be the only such window, and be the only window of its
    application: KDE restores a saved permission by application id, so with
    two windows of one application the portal could show the other one.
    Never a guess: privacy comes before keeping the stream.
    """
    candidates = [game for game in games if game.window.normal and not game.window.minimized and ((game.window.pid and game.window.pid in family) or (identity and game.identity == identity))]
    if not candidates:
        return "none", None
    if len(candidates) > 1:
        return "ambiguous", None
    found = candidates[0]
    app_id = (found.window.app_id or found.window.wm_class).lower()
    siblings = [window for window in raw if window.normal and (window.app_id or window.wm_class).lower() == app_id and window.handle != found.window.handle]
    if app_id and siblings:
        return "ambiguous", None
    return "found", found


class CaptureSession:
    """Everything one Game Window session owns, torn down in one place.

    ``phase`` is ``running`` while the game is shown, ``reacquiring`` while the
    game's window was replaced and the same game's new window is looked for
    (the private screen shows nothing then), ``waiting`` once the game was
    closed and the application may open it again (nothing is shown either),
    and ``ended``.
    """

    def __init__(self, spec: Spec, *, emit: Callable[[dict], None]) -> None:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gio, GLib, Gst

        self.Gio, self.GLib, self.Gst = Gio, GLib, Gst
        Gst.init(None)
        self.spec = spec
        self.emit = emit
        self.socket = f"brp-game-{secrets.token_hex(6)}"
        self.loop = GLib.MainLoop()
        self.portal: _Portal | None = None
        self.compositor: subprocess.Popen | None = None
        self.pipeline = None
        self._offscreen = None  # X11 without a compositing manager: this window's own off-screen picture
        self.ended = False
        self.stop_asked = False
        self.reason = "stopped"
        self.started_at = time.time()
        self._decorated = True
        self._buffer_width = self._buffer_height = 0
        self._unverified = False  # sharing started before the window drew anything
        self._new_token = ""  # the portal's permission, kept once the picture is the right window
        self._kwin_misses = 0
        self._fd = -1
        # Pictures the window has sent: tells a still or stopped game from a broken capture.
        self._frames = 0
        self._frames_seen = 0
        self._still_since = time.monotonic()
        self._stall_reported = False
        self.phase = "running"
        self.screen = (0, 0)  # the private screen's size now
        self.render_node = ""
        self._node = 0
        self._family: frozenset[int] = frozenset()
        self._root = 0  # the process whose subtree is the game (Steam's reaper, Lutris's wrapper, the game)
        self._game_pid = 0  # the shown window's process, for the application's "only the game's sound"
        self._stall_retried = ""  # a window whose dead stream was already restarted once
        self._lost_reason = ""
        self._reacquire_deadline = 0.0
        self._resize_timer = 0
        # The application that started this helper: only while it runs can a
        # closed game be opened again, so only then does the share wait for it.
        self._parent = os.getppid()
        # Set when a picture is due (connected, or a new size): no picture for
        # FIRST_PICTURE_SECONDS while the window is shown means a dead stream.
        self._awaiting_since: float | None = None

    # -- start ------------------------------------------------------------

    def interrupt_start(self) -> None:
        """In a signal handler while :meth:`start` runs: leave it as soon as possible."""
        self.stop_asked = True
        # GLib prints an exception raised inside a callback and goes on, so the
        # wait for the portal's answer is ended instead.
        if self.portal is None or not self.portal.stop_waiting():
            raise _StopAsked

    def _leave_if_asked(self) -> None:
        if self.stop_asked:
            raise _StopAsked

    def start(self) -> None:
        node = 0
        if self.spec.backend == "kwin":
            self.spec = self._live_spec(self.spec)
            node = self._open_portal(PORTAL_TIMEOUT)
            self._leave_if_asked()
        else:
            self._check_x11()
        self._node = node
        self._family, self._root = self._game_family()
        width, height = screen_size(self.spec)
        # Chosen before the screen exists: it draws on the GPU Sunshine encodes on.
        self.render_node = isolated_render_node(prefer_boot=kwin_pins_gpu()) or ""
        self._start_compositor(width, height)
        self._use_fast_refresh(width, height)
        self.screen = (width, height)
        self._start_mirror(node)
        if self.spec.backend == "kwin":
            self._verify_window()
        self._activate_game()
        self._leave_if_asked()
        self._write_running()
        _log.info("Game Window: sharing %s window on private screen %s (%dx%d, GPU %s)", self.spec.backend, self.socket, width, height, self.render_node or "default")
        self.emit({"state": "ready", "socket": self.socket, "render_node": self.render_node, "width": width, "height": height})

    def _open_portal(self, timeout: float) -> int:
        """The portal's stream of the game, without a question when its permission is already known."""
        self.portal = _Portal(self.Gio, self.GLib, lambda: self._source_lost("portal-closed"))
        node, self._fd, self._new_token = self.portal.open(self._new_token or load_restore_token(self.spec.identity), timeout=timeout)
        return node

    def _write_running(self) -> None:
        width, height = self.screen
        write_state(self._state("running", render_node=self.render_node, width=width, height=height, handle=self.spec.handle, game_pid=getattr(self, "_game_pid", 0)))

    def _live_spec(self, spec: Spec) -> Spec:
        """The window as KWin shows it now: the list it was chosen from can be seconds old."""
        window = self._find_window(spec.handle)
        if window is None:
            return spec
        return replace(spec, width=max(64, window.width), height=max(64, window.height), decoration=window.decoration, scale=window.scale)

    def _find_window(self, handle: str):
        try:
            return next((window for window in self._list_windows() if window.handle == handle), None)
        except Exception as error:  # noqa: BLE001 - the window list is a best effort here
            _log.info("Game Window: could not read the window list (%s)", error)
            return None

    def _list_windows(self) -> list:
        from big_remote_play.host import game_windows

        if self.spec.backend == "kwin":
            return game_windows.kwin_windows()
        return game_windows.x11_windows(self.spec.display)

    def _game_family(self) -> tuple[frozenset[int], int]:
        """The game's processes and their root: a replacement window must come from them."""
        from big_remote_play.host import game_windows

        window = self._find_window(self.spec.handle)
        pid = window.pid if window is not None else 0
        if pid <= 1:
            return frozenset(), 0
        self._game_pid = pid
        try:
            root = game_windows.game_audio_root(game_windows.process_chain(pid, game_windows.read_process)) or pid
            return game_windows.game_process_family(pid), root
        except OSError:
            return frozenset({pid}), pid

    def _activate_game(self) -> None:
        """Give the game the keyboard: Sunshine types into the active window,
        which is Big Remote Play itself right after Start sharing."""
        activate_game(self.spec)

    def _check_x11(self) -> None:
        from big_remote_play.host import x11_windows

        self._release_offscreen()
        if not x11_windows.window_alive(self.spec.display, int(self.spec.handle, 16)):
            raise CaptureError("window-closed")
        if self._x11_private():
            return
        # No compositing manager: keep this one window off-screen ourselves.
        self._offscreen = x11_windows.keep_offscreen(self.spec.display, int(self.spec.handle, 16))
        if self._offscreen is None:
            raise CaptureError("compositing-off", "no compositing manager and no Composite redirection")
        _log.info("Game Window: no compositing manager; the game window is kept off-screen by Big Remote Play")

    def _x11_private(self) -> bool:
        """Whether reading the window returns only its own pixels."""
        from big_remote_play.host import x11_windows
        from big_remote_play.host.game_windows import kwin_compositing_active

        if self._offscreen is not None:
            return self._offscreen.alive()
        return bool(x11_windows.compositing_active(self.spec.display)) and kwin_compositing_active() is not False

    def _release_offscreen(self) -> None:
        if self._offscreen is not None:
            self._offscreen.release()
            self._offscreen = None

    def _config_home(self) -> str:
        folder = runtime_dir() / "private-screen"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        return str(folder)

    def _start_compositor(self, width: int, height: int) -> None:
        log = runtime_dir() / "game-window-screen.log"
        log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(log, "w", encoding="utf-8") as handle:
            os.chmod(log, 0o600)
            self.compositor = subprocess.Popen(
                compositor_argv(self.socket, width, height),
                env=compositor_env(os.environ, self._config_home(), self.render_node),
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        socket_path = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / self.socket
        deadline = time.monotonic() + COMPOSITOR_TIMEOUT
        while time.monotonic() < deadline:
            if self.compositor.poll() is not None:
                raise CaptureError("compositor-failed", f"exit {self.compositor.returncode}")
            if socket_path.exists():
                return
            time.sleep(0.05)
        raise CaptureError("compositor-failed", "the private screen did not start")

    def _use_fast_refresh(self, width: int, height: int) -> bool:
        """Give the private screen a ``width``×``height`` 240 Hz mode (best effort).

        Also how the screen follows a game that changed size. Never while the
        mirror is connected: GStreamer's Wayland sink (1.28) crashes when its
        output changes mode. Without kscreen-doctor the screen keeps its size.
        """
        tool = shutil.which("kscreen-doctor")
        if not tool:
            return False
        env = {**compositor_env(os.environ, self._config_home()), "WAYLAND_DISPLAY": self.socket}
        # Adding the mode, then selecting it, needs two rounds.
        for _round in range(3):
            try:
                listed = subprocess.run([tool, "-j"], env=env, capture_output=True, text=True, timeout=10, check=False)
                commands = fast_mode_commands(json.loads(listed.stdout or "null"), width, height, tool)
                if not commands:
                    return True
                for argv in commands:
                    subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10, check=False)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                _log.info("Game Window: private screen mode unchanged (%s)", error)
                return False
        return False

    def _start_mirror(self, node: int) -> None:
        Gst = self.Gst
        try:
            self.pipeline = Gst.parse_launch(mirror_description(self.spec, self.socket, node=node, fd=self._fd))
        except self.GLib.Error as error:
            raise CaptureError("capture-failed", error.message) from error
        # The pipeline owns the PipeWire connection from here on.
        self._fd = -1
        self._buffer_width = self._buffer_height = 0
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", lambda _bus, message: self._source_lost("capture-failed", message.parse_error()[0].message))
        bus.connect("message::eos", lambda *_args: self._source_lost("capture-failed", "stream ended"))
        bus.connect("message::warning", lambda _bus, message: _log.warning("Game Window: mirror warning: %s", message.parse_warning()[0].message))
        source = self.pipeline.get_by_name("source")
        pad = source.get_static_pad("src")
        pad.connect("notify::caps", self._on_caps)
        pad.add_probe(Gst.PadProbeType.BUFFER, self._count_frame)
        self._awaiting_since = time.monotonic()
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise CaptureError("capture-failed", "the mirror did not start")

    def _count_frame(self, _pad, _info):
        self._frames += 1
        return self.Gst.PadProbeReturn.OK

    def _on_caps(self, pad, _pspec) -> None:
        """Streaming thread: the window's picture has a (new) size."""
        caps = pad.get_current_caps()
        if caps is None or caps.get_size() == 0:
            return
        _log.info("Game Window: window picture %s", caps.to_string()[:300])
        structure = caps.get_structure(0)
        ok_w, width = structure.get_int("width")
        ok_h, height = structure.get_int("height")
        if ok_w and ok_h:
            self.GLib.idle_add(self._picture_size, width, height)

    def _picture_size(self, width: int, height: int) -> bool:
        changed = bool(self._buffer_width) and (width, height) != (self._buffer_width, self._buffer_height)
        self._buffer_width, self._buffer_height = width, height
        if self._unverified and self.phase == "running" and not self.ended:
            self.spec = self._live_spec(self.spec)  # it may have changed size while it drew nothing
            try:
                self._confirm_window()
            except CaptureError as error:
                self.end(error.reason, error.detail)
                return False
        self._apply_crop()
        if changed and self.phase == "running" and not self.ended:
            # Fullscreen, a new resolution: the screen follows once the size settles.
            self._awaiting_since = time.monotonic()
            if self._resize_timer:
                self.GLib.source_remove(self._resize_timer)
            self._resize_timer = self.GLib.timeout_add(RESIZE_SETTLE_MS, self._follow_new_size)
        return False

    def _apply_crop(self) -> bool:
        crop = self.pipeline.get_by_name("crop") if self.pipeline is not None else None
        if crop is not None and self._buffer_width:
            left, top, right, bottom = crop_for(self.spec, self._buffer_width, self._decorated, self._buffer_height)
            for name, value in (("left", left), ("top", top), ("right", right), ("bottom", bottom)):
                if crop.get_property(name) != value:
                    crop.set_property(name, value)
        return False

    def _verify_window(self) -> None:
        """Wait for the first picture and check it; a later first picture is checked when it comes."""
        self._unverified = False
        deadline = time.monotonic() + 5.0
        context = self.GLib.MainContext.default()
        while not self._buffer_width and time.monotonic() < deadline and not self.ended:
            context.iteration(False)
            self._leave_if_asked()
            time.sleep(0.02)
        if self.ended:
            raise CaptureError(self.reason)
        if self._buffer_width:
            self._confirm_window()
        else:
            self._unverified = True

    def _confirm_window(self) -> None:
        """The picture has the chosen window's shape: only then is the permission to show it kept."""
        self._unverified = False
        spec = self.spec
        expected = ((spec.width + spec.decoration[0] + spec.decoration[2]) * spec.scale, (spec.height + spec.decoration[1] + spec.decoration[3]) * spec.scale)
        if not aspect_matches(expected, (self._buffer_width, self._buffer_height)):
            # The portal keeps the refused window under the token it already gave: with it, no later share would ask.
            self._new_token = ""
            save_restore_token(spec.identity, "")
            raise CaptureError("different-window", f"stream {self._buffer_width}x{self._buffer_height}, window {expected[0]:.0f}x{expected[1]:.0f}")
        if self._new_token:
            save_restore_token(spec.identity, self._new_token)
            self._new_token = ""

    # -- the game changed size ----------------------------------------------

    def _follow_new_size(self) -> bool:
        """Same window, new size: read its geometry and give the private screen that size.

        The mirror is disconnected while the screen changes mode and then
        connected again to the same stream (a new PipeWire connection of the
        same portal session); Sunshine keeps its session and re-creates its
        encoder for the new size by itself.
        """
        self._resize_timer = 0
        if self.ended or self.phase != "running":
            return False
        window = self._find_window(self.spec.handle)
        if window is None:
            return False  # the watch decides what happened to it
        self.spec = replace(self.spec, width=max(64, window.width), height=max(64, window.height), decoration=window.decoration, scale=window.scale)
        self._decorated = not window.fullscreen and any(window.decoration)
        self._apply_crop()
        target = screen_size(self.spec)
        if target == self.screen or self.spec.backend != "kwin" or self.portal is None or not shutil.which("kscreen-doctor"):
            return False
        _log.info("Game Window: the game picture changed size (%dx%d → %dx%d); resizing the private game screen", *self.screen, *target)
        self._stop_mirror()
        try:
            self._use_fast_refresh(*target)
            self.screen = target
            self._fd = self.portal.open_remote()
            self._start_mirror(self._node)
        except CaptureError as error:
            self._source_lost(error.reason, error.detail)
            return False
        self._write_running()
        return False

    # -- the game's window went away ------------------------------------------

    def _source_lost(self, reason: str, detail: str = "") -> None:
        """The picture's source ended. Show nothing at once; then look for the same game.

        A share the person ended themselves (the window is still open, the
        portal was closed from KDE) is respected and not restarted.
        """
        if self.ended or self.phase in ("reacquiring", "waiting"):
            return
        if reason == "portal-closed" and self.spec.backend == "kwin" and self._window_still_open():
            self.end(reason, "the share was stopped while the window stayed open")
            return
        self.phase = "reacquiring"
        self._lost_reason = reason
        self._reacquire_deadline = time.monotonic() + REACQUIRE_SECONDS
        self.stop_picture()
        write_state(self._state("reacquiring", reason=reason, handle=self.spec.handle))
        _log.warning("Game Window: game window surface changed (%s); attempting secure reacquisition. %s", reason, detail[:200])
        self.GLib.timeout_add(WATCH_INTERVAL_MS, self._reacquire_tick)

    def _window_still_open(self) -> bool:
        from big_remote_play.host.game_windows import kwin_window_info

        return bool(kwin_window_info(self.spec.handle))

    def _reacquire_tick(self) -> bool:
        if self.ended or self.phase != "reacquiring":
            return False
        if self.compositor is not None and self.compositor.poll() is not None:
            self.end("compositor-exited")
            return False
        verdict, found = self._replacement()
        if verdict == "found" and found is not None:
            try:
                self._attach(found)
            except CaptureError as error:
                self.end(error.reason, error.detail)
            return False
        if time.monotonic() >= self._reacquire_deadline:
            if verdict == "none" and self._can_wait():
                self._wait_for_game()
                return False
            self.end("window-ambiguous" if verdict == "ambiguous" else (self._lost_reason or "window-closed"), "no single window of the same game appeared")
            return False
        return True

    # -- the game was closed --------------------------------------------------

    def _application_running(self) -> bool:
        """The application that started this helper is still its parent."""
        parent = getattr(self, "_parent", 0)
        return parent > 1 and os.getppid() == parent

    def _can_wait(self) -> bool:
        """Only a game that can be recognized again, and only while the application runs."""
        return bool(self.spec.identity) and self._application_running()

    def _wait_for_game(self) -> None:
        """The game is gone: keep the empty private screen and Sunshine, and look
        for the same game's next window (opened again by the application when a
        device connects, or by the person). Nothing else can appear meanwhile:
        the private screen holds no other window and only that game is shown."""
        self.phase = "waiting"
        # The game's old processes are gone and their numbers may be reused:
        # from now on only the game's identity can bring a window back.
        self._family, self._root = frozenset(), 0
        write_state(self._state("waiting", reason=self._lost_reason or "window-closed", handle=self.spec.handle, identity=self.spec.identity))
        _log.info("Game Window: the game was closed; sharing stays on with an empty screen until %s opens again", self.spec.identity)
        self.GLib.timeout_add(WAIT_INTERVAL_MS, self._wait_tick)

    def _wait_tick(self) -> bool:
        if self.ended or self.phase != "waiting":
            return False
        if self.compositor is not None and self.compositor.poll() is not None:
            self.end("compositor-exited")
            return False
        if not self._application_running():
            # Nobody can open the game again: end as before, which stops Sunshine.
            self.end(self._lost_reason or "window-closed", "Big Remote Play closed while the game was closed")
            return False
        verdict, found = self._replacement()
        if verdict != "found" or found is None:
            return True  # two windows at once (a launcher and the game) are never guessed between
        try:
            self._attach(found)
        except CaptureError as error:
            self.end(error.reason, error.detail)
            return False
        # The game's new processes, for its next window change.
        self._family, self._root = self._game_family()
        return False

    def _replacement(self) -> tuple[str, object | None]:
        from big_remote_play.host import game_windows

        try:
            raw = self._list_windows()
        except Exception as error:  # noqa: BLE001 - the window list is a best effort here
            _log.info("Game Window: could not read the window list (%s)", error)
            return "none", None
        games = game_windows.build_game_windows(raw, read=game_windows.read_process, table=game_windows.all_processes, include_other_windows=True, own_pid=os.getppid())
        # Processes the game started since sharing began belong to it too.
        family = self._family | (game_windows.game_process_family(self._root) if self._root > 1 else frozenset())
        return pick_replacement(raw, games, family=family, identity=self.spec.identity)

    def _attach(self, game) -> None:
        """Show the same game's new window: a new portal session, then the mirror."""
        window = game.window
        self._game_pid = window.pid if window.pid > 1 else 0
        if self.spec.backend == "x11":
            self.spec = replace(self.spec, handle=window.handle, width=max(64, window.width), height=max(64, window.height))
            self._check_x11()
            node = 0
        else:
            self.spec = replace(self.spec, handle=window.handle, width=max(64, window.width), height=max(64, window.height), decoration=window.decoration, scale=window.scale)
            node = self._open_portal(REACQUIRE_PORTAL_TIMEOUT)
            if self.ended:  # stopped as the answer came
                self.stop_picture()
                raise CaptureError(self.reason)
        self._node = node
        self._decorated = not window.fullscreen and any(self.spec.decoration)
        target = screen_size(self.spec)
        if target != self.screen and self._use_fast_refresh(*target):
            self.screen = target
        self.phase = "running"
        self._start_mirror(node)
        if self.spec.backend == "kwin":
            self._verify_window()
        self._activate_game()
        self._write_running()
        _log.info("Game Window: game window reacquired: %s (%dx%d)", self.spec.identity or "unnamed game", *self.screen)

    # -- watch ------------------------------------------------------------

    def watch(self) -> None:
        GLib = self.GLib
        GLib.timeout_add(WATCH_INTERVAL_MS, self._check)
        try:
            import gi

            gi.require_version("GLibUnix", "2.0")
            from gi.repository import GLibUnix

            add_signal = GLibUnix.signal_add
        except (ImportError, ValueError, AttributeError):
            add_signal = GLib.unix_signal_add  # GLib < 2.80
        for signum in STOP_SIGNALS:
            add_signal(GLib.PRIORITY_HIGH, signum, self._on_signal)
        if not self.ended:
            self.loop.run()

    def _on_signal(self) -> bool:
        if self.ended:
            self._quit()
        else:
            self.end("stopped")
        return True

    def _note_frames(self, now: float) -> None:
        """One line when the game stops sending pictures, one when it resumes."""
        if self._frames != self._frames_seen:
            if self._stall_reported:
                _log.info("Game Window: the game is sending pictures again")
            self._frames_seen, self._still_since, self._stall_reported = self._frames, now, False
            self._awaiting_since = None
        elif not self._stall_reported and now - self._still_since >= STALL_SECONDS:
            self._stall_reported = True
            if self._frames:
                _log.warning("Game Window: no new picture from the game for %d s (minimized, paused or not drawing); the last one stays on screen", STALL_SECONDS)
            else:
                _log.warning("Game Window: the game has sent no picture in %d s; the other device sees a black screen", STALL_SECONDS)

    def _check(self) -> bool:
        if self.ended:
            return False
        if self.phase != "running":
            return True  # reacquiring or waiting: the private screen shows nothing meanwhile
        now = time.monotonic()
        self._note_frames(now)
        if self.compositor is not None and self.compositor.poll() is not None:
            self.end("compositor-exited")
            return False
        if self.spec.backend == "kwin":
            from big_remote_play.host.game_windows import kwin_window_info

            info = kwin_window_info(self.spec.handle)
            if info is None:
                # KWin briefly busy: three silent seconds in a row end the session.
                self._kwin_misses += 1
                if self._kwin_misses >= 3:
                    self.end("window-unknown")
                    return False
                return True
            self._kwin_misses = 0
            if not info:
                self._source_lost("window-closed")
                return True
            decorated = not (bool(info.get("fullscreen")) or bool(info.get("noBorder")))
            if decorated != self._decorated:
                self._decorated = decorated
                self._apply_crop()
            shown = not bool(info.get("minimized"))
        else:
            from big_remote_play.host import x11_windows

            alive = x11_windows.window_alive(self.spec.display, int(self.spec.handle, 16))
            if not alive:
                if alive is None:
                    self.end("window-closed")  # the X server itself is gone
                    return False
                self._source_lost("window-closed")
                return True
            if not self._x11_private():
                self.end("compositing-off")
                return False
            shown = True
        if shown and self._awaiting_since is not None and now - self._awaiting_since >= FIRST_PICTURE_SECONDS:
            self._awaiting_since = None
            # Connected (or resized) but not one picture since: the stream is
            # dead, not the game still. Restarted once per window, so a game
            # that simply draws nothing cannot keep reopening the portal.
            if self._stall_retried != self.spec.handle:
                self._stall_retried = self.spec.handle
                self._source_lost("stalled", f"no picture for {FIRST_PICTURE_SECONDS:.0f} s while the window is shown")
        return True

    # -- stop -------------------------------------------------------------

    def end(self, reason: str, detail: str = "") -> None:
        """Stop showing the game at once; keep the now empty screen briefly.

        The picture stops immediately (the private screen turns black: nothing
        else exists there). The screen itself stays for a few seconds so the
        application can stop Sunshine cleanly, which restores audio. If the
        application is closed, nobody else would: Sunshine would stay
        reachable with no picture to send (devices connect, get sound and a
        black screen), so this process stops it after ``HOLD_SECONDS``.
        """
        if self.ended:
            return
        self.ended = True
        self.phase = "ended"
        self.reason = reason if reason in REASONS else "capture-failed"
        if self.reason != "stopped":
            _log.warning("Game Window: the game picture stopped (%s); nothing else is shown. %s", self.reason, detail[:200])
        seconds = max(1.0, time.time() - self.started_at)
        _log.info("Game Window: %d pictures from the game in %.0f s (%.1f per second)", self._frames, seconds, self._frames / seconds)
        if self.portal is not None:
            self.portal.stop_waiting()
        self.stop_picture()
        write_state(self._state("ended", reason=self.reason, ended_at=time.time()))
        if self.reason == "stopped" or self.compositor is None:
            self._quit()
        else:
            self.GLib.timeout_add_seconds(HOLD_SECONDS, self._stop_sunshine_and_quit)

    def _stop_sunshine_and_quit(self) -> bool:
        stopped = stop_private_sunshine(self.socket)
        if stopped:
            _log.warning("Game Window: stopped the Sunshine server of the private screen (Big Remote Play was not there to do it)")
        return self._quit()

    def _state(self, state: str, **extra: object) -> dict[str, object]:
        return {
            "version": 1,
            "state": state,
            "pid": os.getpid(),
            "pgid": self.compositor.pid if self.compositor is not None else 0,
            "socket": self.socket,
            "name": self.spec.name,
            "started_at": self.started_at,
            **extra,
        }

    def _quit(self) -> bool:
        if self.loop.is_running():
            self.loop.quit()
        return False

    def _stop_mirror(self) -> None:
        if self.pipeline is not None:
            self.pipeline.set_state(self.Gst.State.NULL)
            self.pipeline = None
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1
        self._awaiting_since = None

    def stop_picture(self) -> None:
        if getattr(self, "_resize_timer", 0):
            self.GLib.source_remove(self._resize_timer)
            self._resize_timer = 0
        self._stop_mirror()
        self._release_offscreen()
        if self.portal is not None:
            self.portal.close()
            self.portal = None

    def teardown(self) -> None:
        self.stop_picture()
        if self.compositor is not None:
            stop_process_group(self.compositor.pid, wait=self.compositor.wait)
            self.compositor = None
        shutil.rmtree(runtime_dir() / "private-screen", ignore_errors=True)


def _sunshine_file() -> Path:
    return runtime_dir() / "game-window-sunshine.json"


def _start_time(pid: int) -> str:
    """When the kernel started this process, in its own unit; with the PID it names one process only."""
    try:
        # The numbers follow the command name in parentheses, which may itself contain spaces.
        return Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()[19]
    except (OSError, IndexError):
        return ""


def record_private_sunshine(pid: int, socket: str) -> None:
    """Tell the helper which Sunshine it stops when nobody else does.

    Sunshine has file capabilities, so its environment (and with it the screen
    it uses) cannot be read from another process.
    """
    try:
        write_state({"pid": pid, "started": _start_time(pid), "socket": socket}, _sunshine_file())
    except OSError as error:
        _log.warning("Game Window: Sunshine's process was not recorded: %s", error)


def stop_private_sunshine(socket: str) -> bool:
    """Stop the Sunshine started for this private screen, and no other: whether it was stopped here."""
    record = read_state(_sunshine_file()) or {}
    pid, started = record.get("pid"), record.get("started")
    if record.get("socket") != socket or not started or _start_time(pid) != started:
        return False
    from big_remote_play.host.sunshine_manager import end_sunshine_process

    return end_sunshine_process(pid)


def stop_process_group(pid: int, *, wait: Callable[..., object] | None = None, grace: float = STOP_GRACE) -> None:
    """End a process group started with ``start_new_session`` (TERM, then KILL).

    ``wait`` collects the group's leader when it is a child of this process.
    The others of the group can outlive it, so the group itself is waited for.
    """
    if pid <= 1:
        return
    deadline = time.monotonic() + grace
    try:
        os.killpg(pid, signal.SIGTERM)
        while time.monotonic() < deadline:
            try:
                if wait is not None:
                    wait(timeout=0.1)  # an exited leader nobody collected would still answer for its group
                os.killpg(pid, 0)
            except subprocess.TimeoutExpired:
                continue
            time.sleep(0.1)
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return


def run(stdin=sys.stdin, stdout=sys.stdout) -> int:
    def emit(message: dict) -> None:
        stdout.write(json.dumps(message) + "\n")
        stdout.flush()

    try:
        spec = Spec.from_mapping(json.loads(stdin.readline() or "null"))
    except (CaptureError, ValueError) as error:
        emit({"state": "failed", "reason": getattr(error, "reason", "invalid-spec")})
        return 1
    session = None

    def on_stop(_signum, _frame) -> None:
        for signum in STOP_SIGNALS:
            signal.signal(signum, signal.SIG_IGN)  # once: nothing may interrupt the teardown
        if session is None:
            raise _StopAsked
        session.interrupt_start()

    for signum in STOP_SIGNALS:
        signal.signal(signum, on_stop)
    failure = ""
    try:
        session = CaptureSession(spec, emit=emit)
        session.start()
    except _StopAsked:
        failure = "stopped"
        _log.info("Game Window: stopped while it was starting")
    except CaptureError as error:
        failure = "stopped" if session is not None and session.stop_asked else error.reason
        _log.warning("Game Window: could not start (%s) %s", error.reason, error.detail[:200])
    except Exception as error:  # noqa: BLE001 - a broken GStreamer/GLib setup must still clean up
        failure = "capture-failed"
        _log.error("Game Window: unexpected failure: %s", error)
    if failure:
        for signum in STOP_SIGNALS:
            signal.signal(signum, signal.SIG_IGN)
        if session is not None:
            session.teardown()
        write_state({"version": 1, "state": "ended", "reason": failure, "pid": os.getpid(), "ended_at": time.time()})
        emit({"state": "failed", "reason": failure})
        return 1
    try:
        session.watch()
    except _StopAsked:
        _log.info("Game Window: stopped as soon as it had started")
    finally:
        session.teardown()
        state = read_state()
        if not state or state.get("pid") != os.getpid() or state.get("state") in LIVE_STATES:
            write_state({"version": 1, "state": "ended", "reason": session.reason, "pid": os.getpid(), "ended_at": time.time()})
    return 0


# ── used by the application ───────────────────────────────────────────────


@dataclass(frozen=True)
class Started:
    pid: int
    socket: str
    render_node: str
    width: int
    height: int


def helper_argv() -> list[str]:
    return [sys.executable, "-I", str(Path(__file__).resolve()), "run"]


def start_helper(
    spec: Spec, *, timeout: float = READY_TIMEOUT, cancelled: Callable[[], bool] = lambda: False, popen: Callable[..., subprocess.Popen] = subprocess.Popen
) -> tuple[Started, subprocess.Popen]:
    """Start the helper and wait until the private screen shows the game.

    Blocking (the person may be confirming the window): call it from a worker.
    ``cancelled`` ends the wait, and the helper with it.
    """
    stop_helper()  # never two private screens
    process = popen(helper_argv(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None, text=True, start_new_session=True)
    try:
        if process.stdin is not None:
            process.stdin.write(json.dumps(spec.to_mapping()) + "\n")
            process.stdin.close()
    except (OSError, ValueError):
        pass
    line = _read_line(process, timeout, cancelled)
    try:
        message = json.loads(line) if line else {}
    except ValueError:
        message = {}
    if not isinstance(message, dict) or message.get("state") != "ready":
        stop_process_group(process.pid, wait=process.wait, grace=HELPER_STOP_GRACE)
        reason = str(message.get("reason") or "capture-failed") if isinstance(message, dict) else "capture-failed"
        if not line and process.poll() is None:
            reason = "portal-cancelled"
        raise CaptureError(reason)
    socket = str(message.get("socket") or "")
    render_node = str(message.get("render_node") or "")
    if not _SOCKET_RE.fullmatch(socket) or (render_node and not _RENDER_NODE_RE.fullmatch(render_node)):
        stop_process_group(process.pid, wait=process.wait, grace=HELPER_STOP_GRACE)
        raise CaptureError("capture-failed", "unexpected answer")
    return Started(process.pid, socket, render_node, int(message.get("width") or 0), int(message.get("height") or 0)), process


def _read_line(process: subprocess.Popen, timeout: float, cancelled: Callable[[], bool]) -> str:
    deadline = time.monotonic() + timeout
    stream = process.stdout
    if stream is None:
        return ""
    while time.monotonic() < deadline and not cancelled():
        ready, _w, _x = select.select([stream], [], [], 0.25)
        if ready:
            return stream.readline().strip()
        if process.poll() is not None:
            return stream.readline().strip()
    return ""


def helper_running(state: Mapping[str, object] | None = None) -> bool:
    """Running, looking for the game's new window (``reacquiring``) or waiting for the closed game (``waiting``)."""
    state = read_state() if state is None else state
    if not state or state.get("state") not in LIVE_STATES:
        return False
    pid = state.get("pid")
    return isinstance(pid, int) and _is_helper(pid)


def _is_helper(pid: int) -> bool:
    try:
        cmdline = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False
    return b"window_capture.py" in cmdline


def _is_private_screen(pid: int, socket: str) -> bool:
    if not _SOCKET_RE.fullmatch(socket):
        return False
    try:
        return socket.encode() in Path(f"/proc/{int(pid)}/cmdline").read_bytes().split(b"\0")
    except (OSError, ValueError):
        return False


def stop_helper(state: Mapping[str, object] | None = None) -> None:
    """Stop the running helper (it tears everything down); clean up after a crash."""
    state = read_state() if state is None else state
    if not state:
        return
    pid, pgid = state.get("pid"), state.get("pgid")
    if isinstance(pid, int) and _is_helper(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + HELPER_STOP_GRACE
        while time.monotonic() < deadline and _is_helper(pid):
            time.sleep(0.1)
        if _is_helper(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    # A helper killed outright leaves its private screen behind. The group is
    # ended only while its leader is still that screen (a PID can be reused).
    socket = str(state.get("socket") or "")
    if isinstance(pgid, int) and pgid > 1 and _is_private_screen(pgid, socket):
        stop_process_group(pgid)
    if state.get("state") in LIVE_STATES:
        write_state({"version": 1, "state": "ended", "reason": "stopped", "pid": pid if isinstance(pid, int) else 0, "ended_at": time.time()})


def _log_to_app_file() -> None:
    """Write to Big Remote Play's daily log, where the application writes.

    Started from the desktop menu, this process's stderr ends in the journal,
    out of reach of anyone looking at the application's log for a report.
    """
    try:
        from big_remote_play.utils.logger import Logger

        Logger()
    except Exception:  # noqa: BLE001 - a log that cannot be opened must not stop sharing
        logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    _log_to_app_file()
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["run"]:
        return run()
    sys.stderr.write("usage: window_capture.py run < spec.json\n")
    return 2


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.exit(main())
