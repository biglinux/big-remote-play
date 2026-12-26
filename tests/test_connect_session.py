"""One connection from Connect: which computer, when it plays, and how it ends."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw

from big_remote_play.guest.moonlight_client import StreamEnd
from big_remote_play.private_network import diagnostics
from big_remote_play.private_network.history import SessionHistory
from big_remote_play.ui.guest_view import GuestView
from big_remote_play.utils import moonlight_config, network
from big_remote_play.utils.config import Config
from test_sunshine_settings_page import wait_for
from test_ui_task_flows import drain, labels, wait
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture

ROOM = {"name": "Room", "ip": "192.0.2.10", "port": 47989}
STUDY = {"name": "Study", "ip": "192.0.2.11", "port": 47989}


class Moonlight:
    """A Moonlight whose window opens at once and whose video comes when ``video`` is set."""

    process = None
    audio = None

    def __init__(self):
        self.video, self.opening, self.closing = threading.Event(), threading.Event(), threading.Event()
        self.opening.set()
        self.closing.set()
        self.calls: list[tuple] = []
        self.open = False

    @property
    def connected_host(self):
        return self.calls[-1][1] if self.open else None

    def connect(self, ip, **options):
        self.calls.append(("connect", ip, options["bitrate"]))
        assert self.opening.wait(5)
        self.open = True
        return True

    def wait_for_stream(self, _timeout):
        while self.open and not self.video.wait(0.01):
            pass
        return self.open

    def is_connected(self):
        return self.open

    def disconnect(self):
        self.calls.append(("disconnect", threading.current_thread() is threading.main_thread()))
        assert self.closing.wait(5)
        self.open = False

    def connections(self):
        return [call[1:] for call in self.calls if call[0] == "connect"]


@pytest.fixture
def guest(ui, monkeypatch):
    monkeypatch.setattr(diagnostics, "probe_sunshine", lambda address, port, **_kw: SimpleNamespace(answered=True, listening=True, uniqueid="", tcp="open", codec_modes=-1))
    monkeypatch.setattr(moonlight_config, "paired_host_certificate", lambda address, paths=None, uuid="": "CERT")
    view = ui.guest_view
    view.moonlight = Moonlight()
    view.toasts = []
    monkeypatch.setattr(ui, "show_toast", view.toasts.append)
    monkeypatch.setattr(network.NetworkDiscovery, "discover_hosts", lambda self, callback, **_kw: None)
    monkeypatch.setattr(view, "_check_stream_sound", lambda _attempt: None)
    ui.navigate_to("guest")
    view.update_hosts_list([ROOM, STUDY])
    yield view
    view.moonlight.video.set()
    view.moonlight.opening.set()
    view.moonlight.closing.set()


def play(guest, host=ROOM):
    guest.connect_to_host(dict(host))
    guest.moonlight.video.set()
    wait_for(lambda: guest.is_connected)


def marked(guest):
    return [host["name"] for card, host in guest._host_cards if card.has_css_class("selected")]


# ── what the page says ───────────────────────────────────────────────────


def test_it_plays_only_when_video_arrives(guest):
    guest.connect_to_host(dict(ROOM))
    wait_for(lambda: guest.moonlight.open)
    drain()
    assert not guest.is_connected and not guest.session_box.get_visible()
    assert guest.connect_status.get_label() == "Connecting to Room…"
    guest.moonlight.video.set()
    wait_for(lambda: guest.is_connected)
    assert guest.session_box.get_visible() and guest.connect_status.get_label() == "Playing on Room"


def test_the_computer_named_is_the_one_connected_to(guest):
    guest.host_card(1).emit("clicked")
    guest.moonlight.video.set()
    wait_for(lambda: guest.is_connected)
    guest.on_cancel_connection(None)
    wait_for(lambda: not guest._stopping)
    play(guest, ROOM)  # as by address, by code or from the history
    assert guest.connect_status.get_label() == "Playing on Room" and marked(guest) == ["Room"]


def test_a_connection_by_address_can_be_stopped_with_no_computer_listed(guest):
    guest.update_hosts_list([])
    guest.connect_manual(" [2001:db8::10] ", "")
    wait_for(lambda: guest.moonlight.open)
    drain()
    assert guest.connect_status.get_mapped() and guest.main_connect_btn.get_mapped()
    assert guest.current_host == {"name": "2001:db8::10", "ip": "2001:db8::10", "port": 47989, "provider": "manual"}


def test_a_search_that_ends_while_connecting_stops_looking(guest, monkeypatch):
    answer = []
    monkeypatch.setattr(network.NetworkDiscovery, "discover_hosts", lambda self, callback, **_kw: answer.append(callback))
    guest._discovery_running = False
    guest.discover_hosts()
    guest.connect_to_host(dict(ROOM))
    answer[0]([ROOM, STUDY])
    assert not guest._searching.get_visible() and len(guest.listed_hosts()) == 2


@pytest.fixture
def searches(guest, monkeypatch):
    """Every search of the local network: whether it scans, and how to answer it."""
    started: list[tuple] = []
    monkeypatch.setattr(network.NetworkDiscovery, "discover_hosts", lambda self, callback, allow_scan=True: started.append((allow_scan, callback)))
    monkeypatch.setattr(guest, "refresh_private_hosts", lambda: None)
    monkeypatch.setattr(guest, "search_zerotier", lambda: None)
    guest._discovery_running = False
    return started


def test_a_search_goes_on_after_the_private_networks_answer(guest, searches):
    guest.discover_hosts()
    guest.update_hosts_list([])  # what the private networks' answer does
    assert guest._searching.get_visible() and guest._host_scroll.get_visible() and not guest._empty_container.get_visible()
    guest.update_hosts_list([ROOM])
    assert guest._searching.get_visible() and guest.listed_hosts() == [ROOM]
    searches[0][1]([ROOM])
    assert not guest._searching.get_visible() and guest.listed_hosts() == [ROOM]
    guest.discover_hosts()
    searches[1][1]([])
    assert guest._empty_container.get_visible() and not guest._host_scroll.get_visible()


def test_a_search_asked_for_during_a_silent_one_is_not_lost(guest, searches):
    guest.discover_hosts(silent=True)
    guest.discover_hosts()
    assert guest._searching.get_visible() and [scan for scan, _answer in searches] == [False]
    searches[0][1]([])
    assert guest._searching.get_visible() and [scan for scan, _answer in searches] == [False, True]
    searches[1][1]([STUDY])
    assert not guest._searching.get_visible() and guest.listed_hosts() == [STUDY]


def test_a_search_asked_for_ends_when_a_connection_starts(guest, searches):
    guest.discover_hosts(silent=True)
    guest.discover_hosts()
    guest.connect_to_host(dict(ROOM))
    searches[0][1]([ROOM])
    assert not guest._searching.get_visible() and len(searches) == 1


def test_a_choice_moonlight_cannot_keep_is_told(guest, monkeypatch):
    monkeypatch.setattr(guest.moonlight_config, "set_many", lambda values: False)
    row, _default, _invert = guest._moonlight_boolean_rows["vsync"]
    row.set_active(not row.get_active())
    assert len(guest.toasts) == 1 and "Could not save" in guest.toasts[0]
    combo, _choices, _default = guest._moonlight_combo_rows["videocfg"]
    combo.set_selected(1 if combo.get_selected() == 0 else 0)
    assert len(guest.toasts) == 2


# ── ending and connecting again ──────────────────────────────────────────


def test_a_lost_stream_is_retried_after_moonlight_was_closed(guest):
    guest.bitrate_scale.set_value(12)
    play(guest)
    dialog = guest.show_stream_lost(StreamEnd(-1, 372))
    guest.moonlight.open = False
    guest.monitor_connection()
    assert not guest.is_connected and guest.toasts[-1] == "Moonlight closed"
    dialog.emit("response", "lower")
    dialog.force_close()
    wait_for(lambda: guest.is_connected)
    assert guest.moonlight.connections()[-1] == (ROOM["ip"], 6000)


def test_connecting_again_does_not_wait_on_the_window(guest):
    play(guest)
    guest.moonlight.closing.clear()
    guest.apply_settings_buttons[0].emit("clicked")
    wait_for(lambda: guest.moonlight.calls[-1][0] == "disconnect")
    assert guest.moonlight.calls[-1] == ("disconnect", False)
    guest.moonlight.closing.set()
    wait_for(lambda: len(guest.moonlight.connections()) == 2)
    wait_for(lambda: guest.is_connected)
    assert "Moonlight closed" not in guest.toasts


def test_stopping_ends_the_stream_without_an_alarm(guest):
    play(guest)
    guest.main_connect_btn.emit("clicked")
    wait_for(lambda: not guest._stopping)
    assert not guest.is_connected and not guest.session_box.get_visible() and not guest._connection_timer
    assert guest.toasts == []


def test_the_last_request_made_while_it_stops_is_followed(guest):
    play(guest)
    guest.moonlight.closing.clear()
    guest.reconnect(ROOM)
    assert not any(button.get_sensitive() for button in guest.apply_settings_buttons)
    guest.reconnect(STUDY)
    guest.moonlight.closing.set()
    wait_for(lambda: guest.is_connected and not guest._stopping)
    assert [ip for ip, _rate in guest.moonlight.connections()] == [ROOM["ip"], STUDY["ip"]]
    assert all(button.get_sensitive() for button in guest.apply_settings_buttons)
    guest.moonlight.closing.clear()
    guest.reconnect(ROOM)
    guest.on_cancel_connection(None)
    guest.moonlight.closing.set()
    wait_for(lambda: not guest._stopping)
    drain()
    assert not guest.moonlight.open and not guest.is_connecting


def test_another_computer_chosen_while_playing_replaces_the_stream(guest):
    play(guest)
    guest.connect_to_host(dict(STUDY))  # from the history or a network's page
    wait_for(lambda: guest.is_connected and guest.connect_status.get_label() == "Playing on Study")
    assert [call[0] for call in guest.moonlight.calls] == ["connect", "disconnect", "connect"]


def test_a_stream_that_ends_at_once_is_not_left_open_in_the_history(guest, tmp_path, monkeypatch):
    history = SessionHistory(tmp_path / "sessions.json")
    monkeypatch.setattr(guest, "_history", lambda: history)
    written, start = threading.Event(), history.start
    monkeypatch.setattr(history, "start", lambda **fields: written.wait(5) and start(**fields))
    play(guest)
    guest.moonlight.open = False
    wait_for(lambda: not guest.is_connected)
    written.set()
    wait_for(lambda: history.sessions() and history.sessions()[0].ended_at)


# ── answers that come too late ───────────────────────────────────────────


@pytest.mark.parametrize("ending", ["unreachable", "no video"])
def test_a_failure_known_after_stop_is_not_told(guest, monkeypatch, ending):
    told = []
    for name in ("show_error_dialog", "show_pair_again_dialog"):
        monkeypatch.setattr(guest, name, lambda *args: told.append(args))
    if ending == "unreachable":
        monkeypatch.setattr(diagnostics, "probe_sunshine", lambda *_args, **_kw: SimpleNamespace(answered=False, listening=False, uniqueid="", tcp="refused", codec_modes=-1))
    else:
        monkeypatch.setattr(guest.moonlight, "wait_for_stream", lambda _timeout: False)
    guest.connect_to_host(dict(ROOM))
    guest._connect_thread.join(5)  # its answer waits in the main loop
    guest.on_cancel_connection(None)
    wait_for(lambda: not guest._stopping)
    drain()
    assert told == []


def test_a_search_code_answered_after_stop_connects_nothing(guest, monkeypatch):
    answer, asked = threading.Event(), []

    def resolve(code):
        asked.append(code)
        assert answer.wait(5)
        return {"ip": STUDY["ip"], "hostname": "Study", "port": 47989}

    monkeypatch.setattr(network, "resolve_pin_to_ip", resolve)
    guest.pin_entry.set_text("1234")
    guest.connect_pin(None)
    guest.connect_pin(None)  # already looking
    wait_for(lambda: asked)
    guest.on_cancel_connection(None)
    guest.connect_pin(None)  # still stopping
    wait_for(lambda: not guest._stopping)
    searching = [thread for thread in threading.enumerate() if "run_resolve" in thread.name]
    guest.moonlight.opening.clear()
    guest.connect_to_host(dict(ROOM))
    answer.set()
    for thread in searching:
        thread.join(5)
    drain()
    assert asked == ["1234"] and searching
    assert guest.current_host == ROOM


def test_nothing_starts_in_a_closed_window(guest):
    play(guest)
    guest.moonlight.closing.clear()
    guest.reconnect(STUDY)
    guest.cleanup()
    guest.moonlight.closing.set()
    wait_for(lambda: not guest._stopping)
    drain()
    assert [ip for ip, _rate in guest.moonlight.connections()] == [ROOM["ip"]]


@pytest.mark.parametrize("leave", ["stop", "close"])
def test_moonlight_that_opens_after_stop_is_closed(guest, leave):
    guest.moonlight.opening.clear()
    guest.connect_to_host(dict(ROOM))
    wait_for(guest.moonlight.connections)
    guest.on_cancel_connection(None) if leave == "stop" else guest.cleanup()
    guest.moonlight.video.set()
    guest.moonlight.opening.set()
    guest._connect_thread.join(5)
    drain()
    assert not guest.moonlight.open and not guest.is_connected


def test_a_stream_confirmed_after_stop_is_not_shown(guest):
    guest.connect_to_host(dict(ROOM))
    wait_for(lambda: guest.moonlight.open)
    guest.moonlight.video.set()
    guest._connect_thread.join(5)  # its answer waits in the main loop
    guest.moonlight.closing.clear()
    guest.on_cancel_connection(None)
    drain()
    assert not guest.is_connected
    guest.moonlight.closing.set()
    wait_for(lambda: not guest._stopping)


def test_only_one_connection_at_a_time(guest):
    guest.moonlight.closing.clear()
    guest.connect_to_host(dict(ROOM))
    wait_for(lambda: guest.moonlight.open)
    guest.connect_to_host(dict(STUDY))  # still connecting
    guest.on_cancel_connection(None)
    guest.connect_to_host(dict(ROOM), paired_retry=True)  # the attempt that was stopped
    guest.moonlight.closing.set()
    wait_for(lambda: not guest._stopping)
    drain()
    assert [ip for ip, _rate in guest.moonlight.connections()] == [ROOM["ip"]]


def test_a_computer_chosen_while_stopping_is_connected_next(guest):
    guest.connect_to_host(dict(ROOM))
    wait_for(lambda: guest.moonlight.open)
    guest.moonlight.closing.clear()
    guest.on_cancel_connection(None)
    guest.connect_to_host(dict(STUDY))
    assert not wait(lambda: len(guest.moonlight.connections()) > 1, timeout=0.3)
    guest.moonlight.closing.set()
    wait_for(lambda: len(guest.moonlight.connections()) == 2)
    assert guest.moonlight.connections()[-1][0] == STUDY["ip"]


def test_a_stop_that_fails_does_not_lock_connect(guest, monkeypatch):
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    guest.connect_to_host(dict(ROOM))
    wait_for(lambda: guest.moonlight.open)
    monkeypatch.setattr(guest.moonlight, "disconnect", lambda: 1 / 0)
    guest.on_cancel_connection(None)
    wait_for(lambda: not guest._stopping)
    assert guest.main_connect_btn.get_sensitive()


def test_a_moonlight_that_does_not_open_is_not_a_pairing_problem(guest, monkeypatch):
    told = []
    monkeypatch.setattr(guest, "show_error_dialog", lambda title, _message: told.append(title))
    monkeypatch.setattr(guest, "show_pair_again_dialog", lambda _host: told.append("pair again"))
    monkeypatch.setattr(guest.moonlight, "connect", lambda _ip, **_options: False)
    guest.connect_to_host(dict(ROOM))
    wait_for(lambda: told)
    assert told == ["Could not connect"] and not guest.is_connecting


# ── pairing ──────────────────────────────────────────────────────────────


@pytest.fixture
def pairing(guest, monkeypatch):
    """A computer never paired: ``code`` lets Moonlight show its code, ``answer`` ends the pairing."""
    steps = SimpleNamespace(code=threading.Event(), answer=threading.Event(), success=True, asked=threading.Event())

    def pair(_ip, on_pin_callback, **_options):
        steps.asked.set()
        assert steps.code.wait(5)
        on_pin_callback("1234")
        assert steps.answer.wait(5)
        return steps.success

    monkeypatch.setattr(moonlight_config, "paired_host_certificate", lambda address, paths=None, uuid="": "")
    guest.moonlight.pair = pair
    yield steps
    steps.code.set()
    steps.answer.set()


def test_an_approved_pairing_goes_on_to_play(guest, ui, pairing):
    guest.connect_to_host(dict(ROOM))
    pairing.code.set()
    wait_for(lambda: ui.get_visible_dialog() is not None)
    pairing.answer.set()
    guest.moonlight.video.set()
    wait_for(lambda: guest.is_connected)
    drain()
    assert guest.is_connected and ui.get_visible_dialog() is None


@pytest.mark.parametrize("known", ["code", "answer"])
def test_a_pairing_answered_after_stop_shows_nothing(guest, ui, pairing, known):
    pairing.success = False
    guest.connect_to_host(dict(ROOM))
    wait_for(pairing.asked.is_set)
    if known == "answer":
        pairing.code.set()
        wait_for(lambda: ui.get_visible_dialog() is not None)
    guest.on_cancel_connection(None)
    drain()
    assert ui.get_visible_dialog() is None
    pairing.code.set()
    pairing.answer.set()
    guest._pair_thread.join(5)
    wait_for(lambda: not guest._stopping)
    drain()
    assert ui.get_visible_dialog() is None


# ── settings ─────────────────────────────────────────────────────────────


def test_reading_the_settings_again_changes_none(ui, monkeypatch):
    """Moonlight.conf can have been changed in Preferences or by Moonlight itself."""
    kept = {"width": "1234", "height": "768", "fps": "75", "bitrate": "17000", "windowmode": "2", "videodec": "2", "hostaudio": "false", "vsync": "false"}
    questions = []
    monkeypatch.setattr(GuestView, "show_custom_input_dialog", lambda *args, **_options: questions.append(args))
    Config().set("guest", {"auto_quality": False, "scale_native": False, "audio": False})
    page = GuestView()
    try:
        page.moonlight_config.set_many(kept)
        page.load_guest_settings()
        drain()
        page.moonlight_config.reload()
        assert {key: page.moonlight_config.get(key) for key in kept} == kept
        assert questions == []
    finally:
        page.cleanup()


def test_a_session_without_screen_choice_keeps_the_one_chosen(guest):
    guest.config.set("guest", {**guest._guest_settings(), "local_screen": "DP-1"})
    guest.local_screen_row.set_sensitive(False)
    guest.save_guest_settings()
    assert guest._guest_settings()["local_screen"] == "DP-1"


def test_names_of_other_computers_are_plain_text(guest, tmp_path, monkeypatch):
    history = SessionHistory(tmp_path / "sessions.json")
    history.start(host_name="<b>Tom & Jo", host_address=ROOM["ip"], port=ROOM["port"])
    monkeypatch.setattr(guest, "_history", lambda: history)
    guest.refresh_recent_hosts()
    wait_for(guest.recent_group.get_visible)
    assert "<b>Tom & Jo" in [label.get_text() for label in labels(guest.recent_group)]


@pytest.mark.parametrize("prepare", [lambda: None, lambda: Config().set("theme", "dark"), lambda: Config().reset_defaults()], ids=["first run", "another setting saved", "defaults restored"])
def test_a_new_installation_chooses_the_quality_by_itself(ui, prepare):
    prepare()
    page = GuestView()
    try:
        assert page._is_automatic()
    finally:
        page.cleanup()


@pytest.mark.parametrize("settings, automatic", [({"audio": True}, False), ({}, True)])
def test_choices_older_than_automatic_quality_are_kept(ui, settings, automatic):
    ui.guest_view.moonlight_config.set_many({"width": "1280", "height": "720", "fps": "30", "bitrate": "5000"})
    Config().set("guest", settings)
    page = GuestView()
    try:
        page.audio_row.set_active(not page.audio_row.get_active())  # any other setting saved
        assert page._is_automatic() is automatic
        assert (page.moonlight_config.get("bitrate") == "5000") is not automatic
    finally:
        page.cleanup()


@pytest.mark.parametrize("change", [lambda guest: guest.audio_row.set_active(not guest.audio_row.get_active()), lambda guest: guest.reset_to_defaults()])
def test_settings_that_cannot_be_saved_are_told(guest, monkeypatch, change):
    monkeypatch.setattr(guest.moonlight_config, "set_many", lambda _values: False)
    change(guest)
    assert len(guest.toasts) == 1 and "Check file permissions" in guest.toasts[0]


@pytest.mark.parametrize("typed, kept", [("75", "75"), ("²", None), ("9", None), ("481", None), ("", None)])
def test_a_typed_frame_rate_is_one_moonlight_takes(guest, monkeypatch, typed, kept):
    errors = []
    monkeypatch.setattr(guest, "show_error_dialog", lambda title, _message: errors.append(title))
    monkeypatch.setattr(guest, "show_custom_input_dialog", lambda _title, _text, answer, **_options: answer(typed))
    guest.fps_row.set_selected(guest._CUSTOM_FPS_INDEX)
    assert (guest.custom_fps_val or None) == kept and bool(errors) == (kept is None)


@pytest.mark.parametrize("typed, kept", [(" 1366 x 768", "1366x768"), ("1366", None), ("12x34", None), ("1366x768; rm", None), ("", None)])
def test_a_typed_resolution_is_a_width_and_a_height(guest, monkeypatch, typed, kept):
    errors = []
    monkeypatch.setattr(guest, "show_error_dialog", lambda title, _message: errors.append(title))
    monkeypatch.setattr(guest, "show_custom_input_dialog", lambda _title, _text, answer, **_options: answer(typed))
    guest.resolution_row.set_selected(0)  # a small screen starts with a size of its own
    guest.custom_resolution_val = ""
    guest.resolution_row.set_selected(guest._CUSTOM_RESOLUTION_INDEX)
    assert (guest.custom_resolution_val or None) == kept and bool(errors) == (kept is None)


def test_the_pairing_window_names_what_share_shows(guest, ui):
    guest.show_pairing_dialog(ROOM["ip"], "1234", hostname="Room")
    dialog = ui.get_visible_dialog()
    assert isinstance(dialog, Adw.AlertDialog)
    for name in ("Pair a new device", "Approve"):
        assert name in dialog.get_body()
    guest.close_pairing_dialog()
