"""One window or one screen that this person chose to show in a call.

On Wayland the desktop's own dialog asks which one; an X11 window, also under
Xwayland, or an X11 screen is read from the X server. What was chosen is never
replaced: a window that closed, a screen that was removed or a permission that
was taken back ends the picture.

Everything here runs on the GTK thread and returns at once, except ``make``,
which the call runs on its own thread.
"""

from __future__ import annotations

import logging
import os
import secrets
from collections.abc import Callable
from typing import Any

from gi.repository import Gdk, Gio, GLib

from big_remote_play.host import x11_windows

_log = logging.getLogger("big-remoteplay")

MONITOR, WINDOW = 1, 2
# What the person may answer in the desktop's dialog: a virtual screen (4) shows no more than the screen asked for.
_ANSWERS = {MONITOR: (MONITOR, 4), WINDOW: (WINDOW,)}
_CURSOR_EMBEDDED = 2
_BUS, _PATH = "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
_SCREENCAST = "org.freedesktop.portal.ScreenCast"
_REPEAT_MS = 1000  # a still picture is sent again this often, for whoever starts watching


class PortalPicture:
    """A ScreenCast session of the desktop portal.

    ``ready`` is called once the person confirmed in the desktop's dialog,
    ``failed`` with "cancelled" or "unavailable" when there will be no picture,
    and ``ended`` when the desktop closes a session that was ready.
    """

    def __init__(self, kind: int, *, ready: Callable[[], object], failed: Callable[[str], object], ended: Callable[[], object]) -> None:
        self._kind = kind
        self._ready, self._failed, self._ended = ready, failed, ended
        self._session = ""
        self._node = 0
        self._fd = -1
        self._subscriptions: list[int] = []
        self._cancel = Gio.Cancellable()
        self._bus: Gio.DBusConnection | None = None
        Gio.bus_get(Gio.BusType.SESSION, self._cancel, self._connected)

    def _connected(self, _source: object, result: Gio.AsyncResult) -> None:
        try:
            self._bus = Gio.bus_get_finish(result)
        except GLib.Error as error:
            self._fail("unavailable", error.message)
            return
        self._request("CreateSession", "(a{sv})", (), {"session_handle_token": GLib.Variant("s", "brps" + secrets.token_hex(6))}, self._created)

    def _request(self, method: str, signature: str, arguments: tuple, options: dict[str, GLib.Variant], answered: Callable[[dict], None]) -> None:
        """Call a portal method whose answer comes later, as a signal of its request object."""
        if self._bus is None or self._cancel.is_cancelled():
            return
        sender = (self._bus.get_unique_name() or "")[1:].replace(".", "_")
        token = "brp" + secrets.token_hex(6)

        def on_response(_bus: object, _sender: str, _path: str, _interface: str, _signal: str, parameters: GLib.Variant) -> None:
            code, results = parameters.unpack()
            if self._cancel.is_cancelled():
                return
            if code != 0:
                self._fail("cancelled", method)
            else:
                answered(results)

        path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        self._subscriptions.append(self._bus.signal_subscribe(_BUS, "org.freedesktop.portal.Request", "Response", path, None, Gio.DBusSignalFlags.NONE, on_response))
        body = GLib.Variant(signature, (*arguments, {**options, "handle_token": GLib.Variant("s", token)}))
        self._bus.call(_BUS, _PATH, _SCREENCAST, method, body, None, Gio.DBusCallFlags.NONE, 10_000, self._cancel, self._asked)

    def _asked(self, bus: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
        try:
            bus.call_finish(result)
        except GLib.Error as error:
            if not self._cancel.is_cancelled():
                self._fail("unavailable", error.message)

    def _created(self, results: dict) -> None:
        self._session = str(results.get("session_handle", ""))
        assert self._bus is not None
        self._subscriptions.append(self._bus.signal_subscribe(_BUS, "org.freedesktop.portal.Session", "Closed", self._session, None, Gio.DBusSignalFlags.NONE, self._closed))
        options = {"types": GLib.Variant("u", self._kind), "multiple": GLib.Variant("b", False), "cursor_mode": GLib.Variant("u", _CURSOR_EMBEDDED)}
        self._request("SelectSources", "(oa{sv})", (self._session,), options, lambda _results: self._request("Start", "(osa{sv})", (self._session, ""), {}, self._started))

    def _started(self, results: dict) -> None:
        streams = results.get("streams") or []
        if len(streams) != 1 or int(dict(streams[0][1]).get("source_type", self._kind)) not in _ANSWERS[self._kind]:
            self._fail("unavailable", "the desktop shared something else")
            return
        self._node = int(streams[0][0])
        assert self._bus is not None
        self._bus.call_with_unix_fd_list(
            _BUS, _PATH, _SCREENCAST, "OpenPipeWireRemote", GLib.Variant("(oa{sv})", (self._session, {})), GLib.VariantType("(h)"), Gio.DBusCallFlags.NONE, 10_000, None, self._cancel, self._opened
        )

    def _opened(self, bus: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
        try:
            reply, fds = bus.call_with_unix_fd_list_finish(result)
            self._fd = fds.get(reply.unpack()[0])
        except GLib.Error as error:
            if not self._cancel.is_cancelled():
                self._fail("unavailable", error.message)
            return
        self._ready()

    def _closed(self, *_signal: object) -> None:
        self._session = ""
        was_ready = self._fd >= 0
        self.close()
        if was_ready:
            self._ended()
        else:
            self._failed("cancelled")

    def _fail(self, reason: str, detail: str) -> None:
        _log.info("[PLAYERS] No picture from the desktop portal: %s (%s)", reason, detail)
        self.close()
        self._failed(reason)

    def make(self) -> list[Any]:
        from big_remote_play.players.media import Gst, make_element

        if self._fd < 0:  # without it the source would open whatever PipeWire offers
            raise RuntimeError("the picture was given up before its capture started")
        return [
            make_element("pipewiresrc", fd=self._fd, path=str(self._node), do_timestamp=True, keepalive_time=_REPEAT_MS, always_copy=True),
            # KWin names no pixel shape, and the source would settle for the narrowest one: a picture one pixel wide.
            make_element("capsfilter", caps=Gst.Caps.from_string("video/x-raw,pixel-aspect-ratio=1/1")),
        ]

    def close(self) -> None:
        """End the session; the desktop then stops the picture whoever still reads it."""
        self._cancel.cancel()
        if self._bus is not None:
            for subscription in self._subscriptions:
                self._bus.signal_unsubscribe(subscription)
            if self._session:
                self._bus.call(_BUS, self._session, "org.freedesktop.portal.Session", "Close", None, None, Gio.DBusCallFlags.NONE, 3000, None, None)
        self._subscriptions.clear()
        self._session = ""
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1


class X11WindowPicture:
    """One window, also while other windows cover it.

    The X server keeps its contents apart for as long as this is held. Without
    that, a covered window would show what covers it, so there is no picture.
    It is held until the source that reads it is gone, which is after ``close``:
    the last pictures would show what covers it, and an error of the X server
    about a window that closed would end this program.
    """

    def __init__(self, xid: int, *, ended: Callable[[], object]) -> None:
        self._xid = xid
        self._ended = ended
        self._held = x11_windows.keep_offscreen(None, xid)
        self._closed = self._held is None
        self._read = False  # a source reads the window
        self._timer = 0 if self._closed else GLib.timeout_add(500, self._look)

    @property
    def possible(self) -> bool:
        return not self._closed

    def _look(self) -> bool:
        if self._held is not None and self._held.alive() and self._held.managed():
            return GLib.SOURCE_CONTINUE
        self._timer = 0
        self.close()
        self._ended()
        return GLib.SOURCE_REMOVE

    def make(self) -> list[Any]:
        from big_remote_play.players.media import make_element

        source = make_element("ximagesrc", xid=self._xid, use_damage=False, show_pointer=True, do_timestamp=True)
        source.weak_ref(self._source_ends)
        self._read = True
        if self._closed:
            raise RuntimeError("the window was given up before its capture started")
        return [source]

    def _source_ends(self) -> None:
        GLib.idle_add(self._source_gone)  # on whichever thread dropped it last

    def _source_gone(self) -> bool:
        self._read = False
        if self._closed:
            self._release()
        return GLib.SOURCE_REMOVE

    def close(self) -> None:
        self._closed = True
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if not self._read:
            self._release()

    def _release(self) -> None:
        if self._held is not None:
            self._held.release()
            self._held = None


class X11ScreenPicture:
    """One screen of an X11 desktop, while it stays where and how large it was when chosen."""

    def __init__(self, monitor: Gdk.Monitor, *, ended: Callable[[], object]) -> None:
        self._monitor = monitor
        self._ended = ended
        self._area = self._now()
        self._handlers = [monitor.connect("invalidate", self._changed), monitor.connect("notify::geometry", self._changed), monitor.connect("notify::scale-factor", self._changed)]

    def _now(self) -> tuple[int, int, int, int]:
        area, scale = self._monitor.get_geometry(), self._monitor.get_scale_factor()
        return area.x * scale, area.y * scale, area.width * scale, area.height * scale

    def _changed(self, *_signal: object) -> None:
        if not self._monitor.is_valid() or self._now() != self._area:
            self.close()
            self._ended()

    def make(self) -> list[Any]:
        from big_remote_play.players.media import make_element

        x, y, width, height = self._area
        return [make_element("ximagesrc", startx=x, starty=y, endx=x + width - 1, endy=y + height - 1, use_damage=False, show_pointer=True, do_timestamp=True)]

    def close(self) -> None:
        for handler in self._handlers:
            self._monitor.disconnect(handler)
        self._handlers.clear()


Picture = PortalPicture | X11WindowPicture | X11ScreenPicture


def x11_choices() -> list[tuple[int, str]]:
    """Windows of the X server that can be shown: (id, title). Blocks for a moment."""
    own = os.getpid()
    return [
        (window.xid, window.title or window.wm_class)
        for window in x11_windows.list_windows(None) or []
        if window.normal and window.viewable and not window.minimized and not window.skip_taskbar and window.pid != own and (window.title or window.wm_class)
    ]


def portal_kinds(answer: Callable[[int], object]) -> None:
    """What the desktop portal can share, as a sum of ``MONITOR`` and ``WINDOW``; 0 without a portal."""

    def read(bus: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
        try:
            answer(int(bus.call_finish(result).unpack()[0]))
        except GLib.Error as error:
            _log.info("[PLAYERS] No screen sharing portal: %s", error.message)
            answer(0)

    def connected(_source: object, result: Gio.AsyncResult) -> None:
        try:
            bus = Gio.bus_get_finish(result)
        except GLib.Error:
            answer(0)
            return
        bus.call(_BUS, _PATH, "org.freedesktop.DBus.Properties", "Get", GLib.Variant("(ss)", (_SCREENCAST, "AvailableSourceTypes")), GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, 5000, None, read)

    Gio.bus_get(Gio.BusType.SESSION, None, connected)


def cameras() -> list[tuple[str, Callable[[], Any]]]:
    """The cameras of this computer: (name, what makes its source). Blocks; loads GStreamer."""
    from big_remote_play.players.media import list_cameras

    return list_cameras()
