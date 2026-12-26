"""What the X11 side of Game Window refuses, without an X server."""

from __future__ import annotations

import ctypes.util

import pytest

from big_remote_play.host import game_windows, x11_windows

KNOWN, UNKNOWN = 0x2A, 0x2B


class NoLibrary:
    """Stands for libX11: any call would act on a window."""

    def __getattr__(self, name):
        pytest.fail(f"{name} was called for a window nobody listed")


@pytest.fixture
def session(monkeypatch):
    def open_session(self, _display):
        self._lib, self._display, self._root = NoLibrary(), 1, 1

    monkeypatch.setattr(x11_windows.X11Session, "__init__", open_session)
    monkeypatch.setattr(x11_windows.X11Session, "close", lambda self: setattr(self, "_display", None))
    monkeypatch.setattr(x11_windows.X11Session, "client_list", lambda _self: [KNOWN])


def test_an_unlisted_window_is_not_activated(session) -> None:
    assert x11_windows.activate_window(":0", UNKNOWN) is False


def test_an_unlisted_window_is_not_redirected(session, monkeypatch) -> None:
    libraries = type("X11Xcb", (), {"XGetXCBConnection": staticmethod(lambda _display: 1)})(), NoLibrary(), NoLibrary()
    monkeypatch.setattr(x11_windows, "_load_composite", lambda: (libraries, NoLibrary(), 0))
    assert x11_windows.OffscreenWindow(":0", UNKNOWN).held is False


def test_an_unlisted_window_is_closed(session) -> None:
    assert x11_windows.window_alive(":0", KNOWN) is True
    assert x11_windows.window_alive(":0", UNKNOWN) is False


def test_a_missing_server_is_no_closed_window() -> None:
    assert x11_windows.window_alive(":brp-no-such-display", KNOWN) is None
    assert x11_windows.compositing_active(":brp-no-such-display") is None
    assert x11_windows.list_windows(":brp-no-such-display") is None


def test_the_error_handler_of_gtk_returns_after_the_last_session(monkeypatch) -> None:
    class Library:
        XOpenDisplay = XDefaultScreen = XRootWindow = staticmethod(lambda *_arguments: 1)
        XCloseDisplay = staticmethod(lambda _display: 0)
        handler = 7

        def XSetErrorHandler(self, new):
            earlier, self.handler = self.handler, new
            return earlier

    library = Library()
    monkeypatch.setattr(x11_windows, "_load", lambda: library)
    first, second = x11_windows.X11Session(":0"), x11_windows.X11Session(":0")
    first.close()
    assert library.handler != 7
    second.close()
    second.close()
    assert library.handler == 7


def test_libraries_are_looked_up_once(monkeypatch) -> None:
    asked = []
    find = ctypes.util.find_library
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: asked.append(name) or find(name))
    x11_windows._load.cache_clear()
    for _ in range(3):
        x11_windows.window_alive(":brp-no-such-display", KNOWN)
    assert asked == ["X11"]


def test_an_application_id_is_no_path(monkeypatch) -> None:
    monkeypatch.setattr(game_windows, "_desktop_app_info_class", lambda: pytest.fail("a path was looked up"))
    assert game_windows._desktop_info("../../tmp/evil") is None
