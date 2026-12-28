"""The sidebar: a chosen entry opens its page, and the marked entry is the page on screen."""

from __future__ import annotations

import os
import subprocess
import threading
from types import SimpleNamespace

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from big_remote_play import paths
from big_remote_play.host.sunshine_manager import SunshineHost
from big_remote_play.ui import main_window
from big_remote_play.ui import streaming_service_dialog as service_dialog
from big_remote_play.ui.preferences import PreferencesWindow
from big_remote_play.utils import dependencies
from big_remote_play.utils.config import Config
from test_connect_your_devices import TS_CONNECTED, Service, open_page
from test_sunshine_settings_page import wait_for, widgets
from test_ui_task_flows import drain
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture

NEW_UNIT = "app-dev.lizardbyte.app.Sunshine.service"


def row(ui, page_id):
    return next(row for row, page in ui._nav_page_by_row.items() if page == page_id)


def marked(ui):
    return ui._nav_page_by_row[ui.nav_list.get_selected_row()]


# ── moving and choosing ──────────────────────────────────────────────────


def test_the_keyboard_passes_the_sidebar_without_closing_a_page(ui):
    page = open_page(ui, Service([TS_CONNECTED]))
    ui.nav_list.child_focus(Gtk.DirectionType.TAB_FORWARD)
    ui.nav_list.emit("move-cursor", Gtk.MovementStep.DISPLAY_LINES, -1, False, False)
    drain()
    assert ui.current_page == "vpn_selector" and ui.network_navigation.get_visible_page() is page


def test_the_mark_stays_on_the_page_on_screen_while_the_focus_moves(ui):
    ui.navigate_to("vpn_selector")
    row(ui, "vpn_selector").grab_focus()
    for focused in ("players", "guest", "host"):
        ui.nav_list.emit("move-cursor", Gtk.MovementStep.DISPLAY_LINES, -1, False, False)
        drain()
        assert row(ui, focused).is_focus()
        assert marked(ui) == ui.current_page == "vpn_selector"


def test_the_current_entry_returns_to_its_first_page(ui):
    open_page(ui, Service([TS_CONNECTED]))
    row(ui, "vpn_selector").activate()
    drain()
    assert ui.network_navigation.get_visible_page_tag() == "providers"


# ── a task whose program is missing ──────────────────────────────────────


@pytest.fixture
def missing_sunshine(ui, monkeypatch):
    """Sunshine is missing; the check answers when ``answer`` is set."""
    answer = threading.Event()

    def check(ids):
        assert answer.wait(5)
        return [dependencies.ComponentState(name, False) for name in ids]

    monkeypatch.setattr(dependencies, "check", check)
    offers = []
    monkeypatch.setattr(ui, "_offer_installation", offers.append)
    monkeypatch.setattr(ui, "check_system", lambda: None)  # a late focus would find everything installed
    ui._service_installed["sunshine"] = False
    return answer, offers


def test_a_refused_installation_can_be_offered_again(ui, missing_sunshine):
    answer, offers = missing_sunshine
    answer.set()
    for wanted in (1, 2):
        row(ui, "host").activate()
        wait_for(lambda wanted=wanted: len(offers) == wanted)
        assert ui.current_page == marked(ui) == "welcome"


def test_a_late_answer_does_not_take_the_person_elsewhere(ui, missing_sunshine, monkeypatch):
    answer, offers = missing_sunshine
    looked = threading.Event()
    check = dependencies.check
    monkeypatch.setattr(dependencies, "check", lambda ids: (check(ids), looked.set())[0])
    row(ui, "host").activate()
    ui.navigate_to("vpn_selector")
    row(ui, "welcome").activate()  # back where the check was asked for
    answer.set()
    assert looked.wait(5)
    drain()
    assert not offers and ui.current_page == "welcome"


@pytest.mark.parametrize("look", ["installed meanwhile", "failed"])
def test_a_missing_program_is_looked_up_again(ui, missing_sunshine, monkeypatch, look):
    _answer, offers = missing_sunshine

    def check(ids):
        if look == "failed":
            raise OSError("no answer")
        return [dependencies.ComponentState(name, True) for name in ids]

    monkeypatch.setattr(dependencies, "check", check)
    row(ui, "host").activate()
    wait_for(lambda: offers or ui.current_page == "host")
    assert (offers, ui.current_page) == (([], "host") if look == "installed meanwhile" else (["host"], "welcome"))


# ── the window and its settings ──────────────────────────────────────────


@pytest.mark.parametrize("damaged", [None, True, [900], {"px": 900}, "wide", float("inf"), float("nan")])
def test_a_damaged_window_size_opens_the_usual_one(ui, damaged):
    ui.config.set("window", {"width": damaged, "height": damaged})
    ui._restore_window_size()
    assert tuple(ui.get_default_size()) == (main_window.DEFAULT_WINDOW_WIDTH, main_window.DEFAULT_WINDOW_HEIGHT)


def test_an_edit_is_saved_before_a_restore_replaces_the_files(ui):
    host = ui.host_view
    host.hdr_sdr_row.set_active(not host.hdr_sdr_row.get_active())
    assert Config().get("host", {}).get("hdr_to_sdr") is not host.hdr_sdr_row.get_active()
    ui.hold_settings(True)
    try:
        assert Config().get("host")["hdr_to_sdr"] is host.hdr_sdr_row.get_active()
    finally:
        ui.hold_settings(False)


# ── what comes from outside ──────────────────────────────────────────────


def test_a_message_shows_names_as_typed(ui, monkeypatch):
    toasts = []
    monkeypatch.setattr(ui.toast_overlay, "add_toast", toasts.append)
    ui.show_toast("<b>PC</b> & more")
    assert toasts[0].get_title() == "<b>PC</b> & more" and not toasts[0].get_use_markup()


@pytest.mark.parametrize("content, choice", [('{"vpn_provider": "zerotier"}', "zerotier"), ('{"vpn_provider": "../x"}', None), ("[]", None), ("{", None)])
def test_only_a_known_method_is_remembered(tmp_path, monkeypatch, content, choice):
    path = tmp_path / "vpn_choice.json"
    path.write_text(content)
    monkeypatch.setattr(main_window, "VPN_CONFIG_FILE", str(path))
    assert main_window.load_vpn_choice() == choice


def test_an_unknown_method_opens_nothing(ui, tmp_path, monkeypatch):
    monkeypatch.setattr(main_window, "VPN_CONFIG_FILE", str(tmp_path / "vpn_choice.json"))
    assert ui.open_provider("other") is None
    assert ui.current_page == "welcome" and not (tmp_path / "vpn_choice.json").exists()


# ── the dialog of Sunshine and Moonlight ─────────────────────────────────


class System:
    """What runs here, and every command that was asked for."""

    def __init__(self, monkeypatch, units=()):
        self.commands = []
        self.units = set(units)
        self.enabled = False
        self.sunshine = self.moonlight = False
        self.is_sunshine_running = lambda: self.sunshine
        self.is_moonlight_running = lambda: self.moonlight
        self.moonlight_stays = False
        self.exit_code = 0
        monkeypatch.setattr(service_dialog.subprocess, "run", self.run)

    def run(self, argv, **_options):
        self.commands.append(argv)
        if argv[:2] == ["systemctl", "--user"]:
            if argv[2] == "is-enabled":
                return subprocess.CompletedProcess(argv, 0 if self.enabled else 1)
            known = argv[-1] in self.units or argv[2] == "daemon-reload"
            return subprocess.CompletedProcess(argv, self.exit_code if known else 1)
        if argv[0] == "pkill" and argv[-1] == "moonlight":
            self.moonlight = self.moonlight_stays
        return subprocess.CompletedProcess(argv, 0)


@pytest.fixture
def opened(ui, monkeypatch):
    """Open a card's dialog; gives (dialog, buttons by label, messages)."""
    said = []
    monkeypatch.setattr(ui, "show_toast", said.append)
    monkeypatch.setattr(ui, "check_system", lambda: None)

    def open_card(service_id, system):
        monkeypatch.setattr(ui, "system_check", system)
        ui.on_service_clicked(service_id)
        wait_for(lambda: isinstance(ui.get_visible_dialog(), Adw.Dialog))
        dialog = ui.get_visible_dialog()
        return dialog, {button.get_label(): button for button in widgets(dialog.actions, Gtk.Button)}, said

    return open_card


def unit_settings(unit=NEW_UNIT):
    return paths.CONFIG_DIR.parent / "systemd/user" / f"{unit}.d" / "big-remote-play.conf"


def test_the_session_starts_sunshine_with_the_settings_of_share(opened, monkeypatch):
    monkeypatch.setattr(service_dialog, "sunshine_executable", lambda: "/opt/sun 100%/sunshine")
    system = System(monkeypatch, units=[NEW_UNIT])
    _dialog, buttons, said = opened("sunshine", system)
    buttons["Start with the session"].emit("clicked")
    wait_for(lambda: said)
    assert system.commands[-2:] == [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", NEW_UNIT]]
    assert said == ["Sunshine will start when you sign in to this computer."]
    lines = unit_settings().read_text().splitlines()
    assert lines[lines.index("ExecStart=") + 1] == f'ExecStart="/opt/sun 100%%/sunshine" "{paths.SUNSHINE_CONF}"'
    assert "Environment=ENABLE_VKBASALT=0" in lines
    assert f"StandardOutput=append:{SunshineHost().config_dir}/sunshine.log" in lines and "StandardError=inherit" in lines
    assert paths.SUNSHINE_CONFIG_DIR.is_dir()


def test_a_unit_enabled_elsewhere_can_be_taken_or_turned_off(opened, monkeypatch):
    system = System(monkeypatch, units=[NEW_UNIT])
    system.enabled = True
    _dialog, buttons, said = opened("sunshine", system)
    assert "Start with the session" in buttons
    buttons["Stop starting with the session"].emit("clicked")
    wait_for(lambda: said)
    assert ["systemctl", "--user", "disable", NEW_UNIT] in system.commands


@pytest.mark.parametrize("installed", [True, False])
def test_clearing_everything_ends_the_session_start(ui, monkeypatch, installed):
    system = System(monkeypatch, units=[NEW_UNIT] if installed else [])
    unit_settings().parent.mkdir(parents=True)
    unit_settings().write_text("[Service]\n")
    PreferencesWindow._clear_all_data(SimpleNamespace(_wipe_keyring_secrets=lambda: None))
    assert system.commands[-2:] == [["systemctl", "--user", "disable", NEW_UNIT], ["systemctl", "--user", "daemon-reload"]]
    assert not unit_settings().exists() and not paths.CONFIG_DIR.exists()


def test_no_longer_starting_with_the_session_leaves_the_unit_as_it_came(opened, monkeypatch):
    system = System(monkeypatch, units=[NEW_UNIT])
    system.enabled = True
    unit_settings().parent.mkdir(parents=True)
    unit_settings().write_text("[Service]\n")
    other = unit_settings().with_name("mine.conf")
    other.write_text("[Service]\nNice=5\n")
    _dialog, buttons, said = opened("sunshine", system)
    buttons["Stop starting with the session"].emit("clicked")
    wait_for(lambda: said)
    assert ["systemctl", "--user", "disable", NEW_UNIT] in system.commands
    assert said == ["Sunshine will no longer start by itself."]
    assert not unit_settings().exists() and other.exists()


def test_a_refused_choice_is_told(opened, monkeypatch):
    monkeypatch.setattr(service_dialog, "sunshine_executable", lambda: "/usr/bin/sunshine")
    system = System(monkeypatch, units=["sunshine.service"])
    _dialog, buttons, said = opened("sunshine", system)
    system.exit_code = 1
    buttons["Start with the session"].emit("clicked")
    wait_for(lambda: said)
    assert said == ["This choice could not be saved."] and not unit_settings("sunshine.service").exists()


@pytest.mark.parametrize("error", [FileNotFoundError("systemctl"), subprocess.TimeoutExpired("systemctl", 10)])
def test_without_an_answer_from_systemd_there_is_no_unit(monkeypatch, error):
    system = System(monkeypatch)

    def run(*_args, **_options):
        raise error

    monkeypatch.setattr(service_dialog.subprocess, "run", run)
    assert service_dialog.read_state("sunshine", system) == (False, "", False, False)


def test_without_a_unit_only_sunshine_itself_is_controlled(opened, monkeypatch):
    system = System(monkeypatch)
    _dialog, buttons, _said = opened("sunshine", system)
    assert list(buttons) == ["Start"]


@pytest.mark.parametrize(
    "running, label, method, answer, message",
    [
        (False, "Start", "start", (True, None), "Sunshine started."),
        (False, "Start", "start", (False, "Port in use"), "Port in use"),
        (True, "Stop", "stop", True, "Sunshine stopped."),
        (True, "Stop", "stop", False, "Sunshine could not be stopped."),
        (True, "Restart", "restart", (True, None), "Sunshine restarted."),
    ],
)
def test_sunshine_is_driven_as_share_does_and_the_result_told(opened, monkeypatch, running, label, method, answer, message):
    """Even with a unit: systemctl does not know a Sunshine that Share started."""
    system = System(monkeypatch, units=[NEW_UNIT])
    system.sunshine = running
    go_on = threading.Event()
    monkeypatch.setattr(SunshineHost, method, lambda self: go_on.wait(5) and answer)
    dialog, buttons, said = opened("sunshine", system)
    buttons[label].emit("clicked")
    assert not dialog.actions.get_sensitive() and not said
    go_on.set()
    wait_for(lambda: said)
    assert said == [message]
    assert not [argv for argv in system.commands if argv[2] in ("start", "stop", "restart")]


def test_moonlight_from_flatpak_starts_and_stops(opened, monkeypatch):
    started = []

    class Process:
        def __init__(self, argv, **_options):
            started.append(argv)

        def wait(self, timeout):
            raise subprocess.TimeoutExpired("moonlight", timeout)

    monkeypatch.setattr(service_dialog.subprocess, "Popen", Process)
    monkeypatch.setattr(service_dialog, "moonlight_command", lambda: ["flatpak", "run", "com.moonlight_stream.Moonlight"])
    system = System(monkeypatch)
    dialog, buttons, said = opened("moonlight", system)
    buttons["Start"].emit("clicked")
    wait_for(lambda: said)
    assert started == [["flatpak", "run", "com.moonlight_stream.Moonlight"]] and said == ["Moonlight started."]
    dialog.force_close()
    drain()
    said.clear()
    system.moonlight = True
    _dialog, buttons, said = opened("moonlight", system)
    buttons["Stop"].emit("clicked")
    wait_for(lambda: said)
    assert said == ["Moonlight stopped."] and not system.moonlight
    # Another person signed in to this computer keeps theirs.
    assert [argv[:4] for argv in system.commands if argv[0] == "pkill"] == [["pkill", "-u", str(os.getuid()), "-x"]] * 2


def test_a_moonlight_that_stays_open_is_not_started_twice(opened, monkeypatch):
    monkeypatch.setattr(service_dialog, "MOONLIGHT_STOP_SECONDS", 0.1)
    monkeypatch.setattr(service_dialog, "moonlight_command", lambda: "/usr/bin/moonlight")
    system = System(monkeypatch)
    system.moonlight = system.moonlight_stays = True
    _dialog, buttons, said = opened("moonlight", system)
    buttons["Restart"].emit("clicked")
    wait_for(lambda: said)
    assert said == ["Moonlight could not be stopped."]


@pytest.mark.parametrize("command, message", [("false", "Moonlight could not be started."), ("/nonexistent/moonlight", "No such file")])
def test_a_moonlight_that_does_not_open_is_told(opened, monkeypatch, command, message):
    monkeypatch.setattr(service_dialog, "moonlight_command", lambda: command)
    _dialog, buttons, said = opened("moonlight", System(monkeypatch))
    buttons["Start"].emit("clicked")
    wait_for(lambda: said)
    assert message in said[0]


def test_a_missing_moonlight_is_told(opened, monkeypatch):
    monkeypatch.setattr(service_dialog, "moonlight_command", lambda: None)
    _dialog, buttons, said = opened("moonlight", System(monkeypatch))
    buttons["Start"].emit("clicked")
    wait_for(lambda: said)
    assert said == ["Moonlight not found"]
