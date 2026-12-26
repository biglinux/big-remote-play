"""Share → Preferences → Touch controls: settings, checks and the controller's lifetime."""

from __future__ import annotations

import time
from typing import ClassVar

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk

from big_remote_play.host import touch_control as backend
from big_remote_play.ui.touch_controls import TouchControls, check_text, mode_description, mode_label
from test_sunshine_settings_page import widgets
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture


def wait(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class FakeKeyboard:
    """Stands in for big-keyboard: records what Big Remote Play asks of it."""

    log: ClassVar[list[tuple]] = []

    def __init__(self, running=True, supports=True):
        self._running = running
        self._supports = supports

    def running(self):
        return self._running

    def start(self):
        FakeKeyboard.log.append(("start",))
        self._running = True
        return True

    def status(self):
        return backend.ControllerStatus(installed=True, running=self._running, supports_remote_touch=self._supports, visible=False)

    def configure(self, *, remote_touch, output):
        FakeKeyboard.log.append(("configure", remote_touch, output))

    def show(self, visible):
        FakeKeyboard.log.append(("show", visible))

    def edit(self):
        FakeKeyboard.log.append(("edit",))

    def release(self):
        FakeKeyboard.log.append(("release",))

    def show_keyboard(self, visible):
        FakeKeyboard.log.append(("keyboard", visible))

    def path(self):
        return "/usr/bin/big-keyboard"


@pytest.fixture
def touch(ui, monkeypatch):
    # Hermetic: the developer's own desktop never decides what a test sees.
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    FakeKeyboard.log = []
    saved: list[bool] = []
    context = {"sharing": True, "game_window": False, "output": "DP-1", "sunshine_config": {}}
    widget = TouchControls(on_changed=lambda: saved.append(True), context=lambda: context, keyboard_factory=FakeKeyboard, read_devices=lambda: "")
    widget._saved = saved  # type: ignore[attr-defined]
    widget._ctx = context  # type: ignore[attr-defined]
    yield widget
    widget.close()


def test_defaults_keep_the_previous_behaviour(touch) -> None:
    touch.load({})
    assert touch.values() == {"touch_mode": "automatic", "touch_open_on_connect": True}
    assert touch.open_row.get_parent() is None  # only for controller modes
    assert not touch._saved  # loading is not a change


def test_settings_round_trip_and_mode_explains_itself(touch) -> None:
    touch.load({"touch_mode": "gamepad", "touch_open_on_connect": False})
    assert touch.values() == {"touch_mode": "gamepad", "touch_open_on_connect": False}
    assert (touch.mode_row.get_subtitle(), touch.mode_text.get_label()) == ("On-screen controller", mode_description("gamepad"))
    assert touch.open_row.get_parent() is not None
    touch.mode_row.set_selected(backend.MODES.index("mouse"))
    assert touch._saved and touch.values()["touch_mode"] == "mouse"
    assert touch.open_row.get_parent() is None


def test_every_mode_and_check_has_words(touch) -> None:
    for mode in backend.MODES:
        assert mode_label(mode) and mode_description(mode)
    keys = ["sunshine_touch", "touchscreen", "desktop_touch", "controller", "controller_version", "uinput", "game_window", "remote_state"]
    for key in keys:
        for outcome in (backend.OK, backend.WARN, backend.FAIL, backend.INFO):
            title, words = check_text(backend.Check(key, outcome, "x"))
            assert title and words and title != key


def test_first_device_opens_the_controller_on_the_shared_screen_and_last_one_releases(touch) -> None:
    touch.load({"touch_mode": "gamepad"})
    touch.on_connections(1)
    assert wait(lambda: ("show", True) in FakeKeyboard.log)
    assert ("configure", "exclusive", "DP-1") in FakeKeyboard.log
    assert FakeKeyboard.log.index(("configure", "exclusive", "DP-1")) < FakeKeyboard.log.index(("show", True))
    touch.on_connections(2)
    touch.on_connections(1)  # one of two left: its fingers are let go
    assert wait(lambda: ("release",) in FakeKeyboard.log)
    FakeKeyboard.log.clear()
    touch.on_connections(0)
    assert wait(lambda: ("show", False) in FakeKeyboard.log)
    assert FakeKeyboard.log.index(("release",)) < FakeKeyboard.log.index(("show", False))


def test_mouse_mode_never_opens_the_controller(touch) -> None:
    touch.load({"touch_mode": "mouse"})
    touch.on_connections(1)
    wait(lambda: False, timeout=0.3)
    assert not any(entry[0] == "show" for entry in FakeKeyboard.log)


def test_game_window_never_opens_the_controller_the_phone_cannot_see(touch) -> None:
    """Its virtual gamepad would be player 1 and the phone's own controller player 2."""
    touch._ctx["game_window"] = True
    touch.load({"touch_mode": "gamepad"})
    touch.on_connections(1)
    wait(lambda: False, timeout=0.3)
    assert ("show", True) not in FakeKeyboard.log and ("start",) not in FakeKeyboard.log
    # Fingers held after a dropped connection are still let go.
    touch.on_connections(0)
    assert wait(lambda: ("release",) in FakeKeyboard.log or ("show", False) in FakeKeyboard.log)


PHONE_PAD = 'N: Name="Sunshine (libvirtualhid) X-Box 360 Controller"\nH: Handlers=event31 js2\n'


def phone_pad_touch(touch, devices):
    touch._read_devices = lambda: devices[0]
    notices: list[str] = []
    touch._notify = notices.append
    return notices


def test_the_phones_own_controller_keeps_this_one_closed(touch) -> None:
    """Sunshine keeps the phone's controller until it stops: it would be player 1."""
    phone_pad_touch(touch, [PHONE_PAD])
    touch.load({"touch_mode": "gamepad"})
    touch.on_connections(1)
    wait(lambda: False, timeout=0.3)
    assert ("show", True) not in FakeKeyboard.log


def test_the_phones_controller_turned_on_over_this_one_is_explained_once(touch) -> None:
    devices = [""]
    notices = phone_pad_touch(touch, devices)
    touch.load({"touch_mode": "gamepad"})
    touch.on_connections(1)
    assert wait(lambda: ("show", True) in FakeKeyboard.log)
    devices[0] = PHONE_PAD
    touch.on_connections(1)
    touch.on_connections(1)
    assert len(notices) == 1 and notices[0]


def test_a_failure_is_told_without_the_sheet(touch) -> None:
    class Broken(FakeKeyboard):
        def start(self):
            raise RuntimeError("no display")

    notices: list[str] = []
    touch._notify, touch._keyboard_factory = notices.append, Broken
    touch.run_action("open")
    assert wait(lambda: bool(notices))
    assert "no display" in notices[0]


def test_open_on_connect_can_be_turned_off(touch) -> None:
    touch.load({"touch_mode": "hybrid", "touch_open_on_connect": False})
    touch.on_connections(1)
    wait(lambda: False, timeout=0.3)
    assert ("show", True) not in FakeKeyboard.log


def test_buttons_drive_the_controller(touch) -> None:
    touch.load({"touch_mode": "hybrid"})
    touch.buttons["edit"].emit("clicked")
    assert wait(lambda: ("edit",) in FakeKeyboard.log)
    assert ("configure", "shared", "DP-1") in FakeKeyboard.log
    touch.buttons["release"].emit("clicked")
    assert wait(lambda: ("release",) in FakeKeyboard.log)


def test_checks_are_shown_in_words_with_a_summary(touch, monkeypatch) -> None:
    monkeypatch.setattr(backend, "sunshine_touchscreens", lambda *a, **k: [])
    monkeypatch.setattr(backend, "uinput_writable", lambda *a, **k: True)
    touch.load({"touch_mode": "gamepad"})
    touch.refresh()
    assert wait(lambda: touch.summary_row.get_title() in ("Ready to play", "Not ready yet") and touch._check_rows)
    titles = [row.get_title() for row in touch._check_rows]
    assert "Touch from the phone (Sunshine)" in titles and "Virtual controller" in titles
    assert touch.summary_row.get_title() == "Ready to play"
    touch._show_failure("Could not use the on-screen controller: no display")
    assert not touch._check_rows  # they were about the check that passed
    assert "dialog-warning-symbolic" in [image.get_icon_name() for image in widgets(touch.summary_row, Gtk.Image)]


def test_a_missing_controller_is_offered_through_the_shared_installer(ui, monkeypatch) -> None:
    from big_remote_play.utils import dependencies

    class Missing(FakeKeyboard):
        def status(self):
            return backend.ControllerStatus(installed=False)

    monkeypatch.setattr(backend, "sunshine_touchscreens", lambda *a, **k: [])
    widget = TouchControls(on_changed=lambda: None, context=lambda: {"sunshine_config": {}}, keyboard_factory=Missing)
    widget.load({"touch_mode": "gamepad"})
    widget.refresh()
    assert wait(lambda: widget.install_button.get_visible())
    assert not widget.buttons["open"].get_sensitive()
    component = dependencies.COMPONENTS["big_keyboard"]
    assert component.package == "big-keyboard" and component.executables == ("big-keyboard",)
    widget.close()


def test_every_check_icon_exists_in_the_theme(ui) -> None:
    """A missing icon draws a broken image next to each check."""
    from gi.repository import Gdk

    if Gdk.Display.get_default() is None:
        pytest.skip("GTK display required")
    from big_remote_play.ui import touch_controls
    from big_remote_play.utils.icons import _ensure_icon_search_paths

    theme = _ensure_icon_search_paths()
    assert theme is not None
    for name in {*touch_controls._ICONS.values(), "brp-emblem-ok-symbolic", "dialog-warning-symbolic"}:
        assert theme.has_icon(name), name


def test_on_wlmaker_automatic_opens_keyboard_and_controller_so_the_phone_has_a_mouse(touch, monkeypatch) -> None:
    """On wlmaker the phone's fingers moved nothing and the
    on-screen controller never opened. wlmaker drops touch devices."""
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "wlmaker")
    touch.load({})
    assert touch.mode == "automatic" and touch.effective_mode == "hybrid"
    assert "does not accept touch" in touch.mode_text.get_label()
    touch.on_connections(1)
    assert wait(lambda: ("keyboard", True) in FakeKeyboard.log)
    # Every finger is big-keyboard's: on the controller it plays, elsewhere it
    # is the pointer, also once both are hidden ("mouse").
    assert ("configure", "mouse", "DP-1") in FakeKeyboard.log and ("show", True) in FakeKeyboard.log
    touch.on_connections(0)
    assert wait(lambda: ("keyboard", False) in FakeKeyboard.log)
    # Nobody plays: big-keyboard stops reading Sunshine's touchscreen.
    assert wait(lambda: ("configure", "exclusive", "") in FakeKeyboard.log)


def test_on_wlmaker_the_phone_has_a_mouse_without_opening_anything(touch, monkeypatch) -> None:
    """With the keyboard and the controller hidden, the
    phone's mouse stopped. Also when the controller is not opened by itself."""
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "wlmaker")
    touch.load({"touch_open_on_connect": False})
    touch.on_connections(1)
    assert wait(lambda: ("configure", "mouse", "DP-1") in FakeKeyboard.log)
    assert ("show", True) not in FakeKeyboard.log and ("keyboard", True) not in FakeKeyboard.log


def test_close_while_a_phone_plays_keeps_its_mouse(touch, monkeypatch) -> None:
    """Close hides the windows; only the last device leaving ends the phone mouse."""
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "wlmaker")
    touch.load({})
    touch.on_connections(1)
    assert wait(lambda: ("configure", "mouse", "DP-1") in FakeKeyboard.log)
    touch.run_action("close")
    assert wait(lambda: ("show", False) in FakeKeyboard.log)
    assert ("configure", "exclusive", "") not in FakeKeyboard.log
    touch.on_connections(0)
    assert wait(lambda: ("configure", "exclusive", "") in FakeKeyboard.log)


def test_the_reset_follows_the_mode_applied_not_the_mode_chosen_since(touch, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "wlmaker")
    touch.load({})
    touch.on_connections(1)
    assert wait(lambda: ("configure", "mouse", "DP-1") in FakeKeyboard.log)
    touch.load({"touch_mode": "gamepad"})  # changed during the session
    touch.on_connections(0)
    assert wait(lambda: ("configure", "exclusive", "") in FakeKeyboard.log)


def test_elsewhere_the_desktop_keeps_the_touches_with_everything_hidden(touch, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    touch.load({"touch_mode": "hybrid", "touch_open_on_connect": False})
    touch.on_connections(1)
    assert not wait(lambda: any(item[0] == "configure" for item in FakeKeyboard.log), timeout=0.5)


def test_on_wlmaker_without_the_controller_the_phone_sends_a_mouse(touch, monkeypatch) -> None:
    class NotInstalled(FakeKeyboard):
        def path(self):
            return None

    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "wlmaker")
    touch._keyboard_factory = NotInstalled
    touch.load({})
    assert touch.effective_mode == "mouse"
    assert backend.sunshine_settings(touch.effective_mode) == {"native_pen_touch": "disabled"}


def test_a_chosen_mode_is_never_replaced(touch, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "wlmaker")
    touch.load({"touch_mode": "gamepad"})
    assert touch.effective_mode == "gamepad"
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    touch.load({})
    assert touch.effective_mode == "automatic"


def test_the_controller_goes_to_the_screen_the_session_streams(ui, monkeypatch) -> None:
    """A "02 - Monitor" entry streams DP-2: the keyboard, controller and phone
    pointer belong there, not on the screen chosen in Share."""
    import time as _time

    from big_remote_play.host import stream_display

    host = ui.host_view
    monkeypatch.setattr(host, "_shared_output", lambda: "DisplayPort-0")
    monkeypatch.setattr(host, "_kms_connectors", {"DisplayPort-0": "DP-1", "DisplayPort-1": "DP-2"}, raising=False)
    host._hosting_started_at = _time.time() - 5
    report = stream_display.ClientReport(2400, 1080, 60, False, "DP-2", 0, 0, None, _time.time())
    monkeypatch.setattr(stream_display, "read_client_report", lambda path=None: report)
    assert host._touch_context()["output"] == "DisplayPort-1"  # X11's name for the kernel's DP-2
    # A report from an earlier sharing session is not this session's screen.
    host._hosting_started_at = _time.time() + 60
    assert host._touch_context()["output"] == "DisplayPort-0"
