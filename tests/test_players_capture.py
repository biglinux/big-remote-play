"""Choosing what a call shows: what was chosen is never widened, and its end is told."""

from __future__ import annotations

import os

import pytest
from gi.repository import Gio, GLib, GObject, Gst

from big_remote_play.players import capture
from test_sunshine_settings_page import wait_for

_NAME = "io.github.bigremoteplay.TestPortal"
_XML = """<node>
<interface name="org.freedesktop.portal.ScreenCast">
<method name="CreateSession"><arg type="a{sv}" direction="in"/><arg type="o" direction="out"/></method>
<method name="SelectSources"><arg type="o" direction="in"/><arg type="a{sv}" direction="in"/><arg type="o" direction="out"/></method>
<method name="Start"><arg type="o" direction="in"/><arg type="s" direction="in"/><arg type="a{sv}" direction="in"/><arg type="o" direction="out"/></method>
<method name="OpenPipeWireRemote"><arg type="o" direction="in"/><arg type="a{sv}" direction="in"/><arg type="h" direction="out"/></method>
</interface>
<interface name="org.freedesktop.portal.Session"><method name="Close"/></interface>
</node>"""
_SESSION = "/org/freedesktop/portal/desktop/session/test"


class Portal:
    """The desktop's side of the ScreenCast protocol, answering as a person would."""

    def __init__(self) -> None:
        self.answer = 0  # 1: the person closed the dialog
        self.gives = capture.WINDOW
        self.asked: dict = {}
        self.closed = False
        address = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION)
        flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        self.bus = Gio.DBusConnection.new_for_address_sync(address, flags)
        casts, session = Gio.DBusNodeInfo.new_for_xml(_XML).interfaces
        self.bus.register_object_with_closures2("/org/freedesktop/portal/desktop", casts, self._called)
        self.bus.register_object_with_closures2(_SESSION, session, self._session_called)
        self.bus.call_sync("org.freedesktop.DBus", "/", "org.freedesktop.DBus", "RequestName", GLib.Variant("(su)", (_NAME, 0)), None, 0, -1)

    def _called(self, _bus, sender, _path, _interface, method, arguments, invocation) -> None:
        if method == "OpenPipeWireRemote":
            read, write = os.pipe()
            fds = Gio.UnixFDList.new()
            invocation.return_value_with_unix_fd_list(GLib.Variant("(h)", (fds.append(read),)), fds)
            os.close(read)
            os.close(write)
            return
        options = arguments.unpack()[-1]
        self.asked[method] = options
        request = f"/org/freedesktop/portal/desktop/request/{sender[1:].replace('.', '_')}/{options['handle_token']}"
        invocation.return_value(GLib.Variant("(o)", (request,)))
        results = {
            "CreateSession": {"session_handle": GLib.Variant("s", _SESSION)},
            "SelectSources": {},
            "Start": {"streams": GLib.Variant("a(ua{sv})", [(42, {"source_type": GLib.Variant("u", self.gives)})])},
        }[method]
        code = self.answer if method == "Start" else 0
        self.bus.emit_signal(sender, request, "org.freedesktop.portal.Request", "Response", GLib.Variant("(ua{sv})", (code, results)))

    def _session_called(self, *arguments) -> None:
        self.closed = True
        arguments[-1].return_value(None)

    def end(self) -> None:
        self.bus.emit_signal(None, _SESSION, "org.freedesktop.portal.Session", "Closed", None)


@pytest.fixture
def portal(monkeypatch):
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        pytest.skip("Requires a session bus")
    monkeypatch.setattr(capture, "_BUS", _NAME)
    portal = Portal()
    # The program's own Gtk.Application keeps this shared connection open; without it, what was just sent is lost.
    shared = Gio.bus_get_sync(Gio.BusType.SESSION)
    yield portal
    del shared
    portal.bus.close_sync()


def choose(kind: int) -> tuple[capture.PortalPicture, list[str]]:
    told: list[str] = []
    picture = capture.PortalPicture(kind, ready=lambda: told.append("ready"), failed=told.append, ended=lambda: told.append("ended"))
    wait_for(lambda: told)
    return picture, told


def test_the_chosen_window_is_shown_until_the_desktop_ends_it(portal):
    picture, told = choose(capture.WINDOW)
    assert told == ["ready"]
    assert portal.asked["SelectSources"]["types"] == capture.WINDOW
    assert portal.asked["SelectSources"]["multiple"] is False
    assert "persist_mode" not in portal.asked["SelectSources"], "the permission is asked for each time"
    portal.end()
    wait_for(lambda: "ended" in told)
    assert picture._fd == -1


def test_a_closed_dialog_shows_nothing(portal):
    portal.answer = 1
    assert choose(capture.WINDOW)[1] == ["cancelled"]


def test_a_screen_given_for_a_window_is_refused(portal):
    portal.gives = capture.MONITOR
    picture, told = choose(capture.WINDOW)
    assert told == ["unavailable"]
    wait_for(lambda: portal.closed)
    assert picture._fd == -1


def test_a_virtual_screen_answers_a_screen(portal):
    portal.gives = 4  # VIRTUAL in the ScreenCast portal's SourceType
    picture, told = choose(capture.MONITOR)
    assert told == ["ready"]
    picture.close()


def test_a_desktop_that_names_no_pixel_shape_gets_square_ones(portal):
    Gst.init(None)
    picture, _told = choose(capture.WINDOW)
    shape = picture.make()[-1].get_property("caps").get_structure(0).get_fraction("pixel-aspect-ratio")
    assert shape == (True, 1, 1)
    picture.close()


def test_giving_up_ends_the_permission(portal):
    picture, told = choose(capture.WINDOW)
    picture.close()
    wait_for(lambda: portal.closed)
    assert told == ["ready"]


class Held:
    """The X server's side of one window."""

    open, listed, released = True, True, False

    def alive(self) -> bool:
        return self.open

    def managed(self) -> bool:
        return self.listed

    def release(self) -> None:
        self.released = True


@pytest.mark.parametrize("what", ["open", "listed"])
def test_a_window_that_left_ends_its_picture(monkeypatch, what):
    held, ended = Held(), []
    monkeypatch.setattr(capture.x11_windows, "keep_offscreen", lambda *_: held)
    picture = capture.X11WindowPicture(7, ended=lambda: ended.append(True))
    assert picture.possible
    setattr(held, what, False)
    wait_for(lambda: ended)
    assert held.released
    assert not picture.possible


def test_a_window_is_held_until_its_source_is_gone(monkeypatch):
    held = Held()
    monkeypatch.setattr(capture.x11_windows, "keep_offscreen", lambda *_: held)
    monkeypatch.setattr("big_remote_play.players.media.make_element", lambda *_, **__: GObject.Object())
    picture = capture.X11WindowPicture(7, ended=lambda: None)
    source = picture.make()
    picture.close()
    assert not held.released, "the source still reads the window"
    source.clear()
    wait_for(lambda: held.released)


def test_a_window_the_server_cannot_keep_apart_is_not_shown(monkeypatch):
    monkeypatch.setattr(capture.x11_windows, "keep_offscreen", lambda *_: None)
    assert not capture.X11WindowPicture(7, ended=lambda: None).possible
