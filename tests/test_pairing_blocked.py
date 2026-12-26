"""Pairing while Sunshine has a stream open: say why, and offer to end it.

Moonlight on TVs and phones refuses to pair while Sunshine reports an open
app ("The computer is currently in a game"), even after everyone
disconnected. Sunshine and the keyring are faked; no request leaves the test.
"""

from __future__ import annotations

import time

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib

from big_remote_play.host.sunshine_manager import PIN_NONE_WAITING, PinResult
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture


def wait_for(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    context = GLib.MainContext.default()
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class FakeSunshine:
    """The open app as Sunshine reports it, and what was asked of it."""

    def __init__(self, app_id=881448767, closes=True):
        self.app_id = app_id
        self.closes = closes
        self.closed_with = []

    def running_app_id(self, timeout=2.0):
        return self.app_id

    def close_app(self, auth=None):
        self.closed_with.append(auth)
        if self.closes:
            self.app_id = 0
        return self.closes

    def send_pin(self, pin, name=None, auth=None, pairing_id=None):
        return PinResult(False, PIN_NONE_WAITING, "No computer is waiting.")


@pytest.fixture
def host(ui, monkeypatch):
    h = ui.host_view
    fake = FakeSunshine()
    for name in ("running_app_id", "close_app", "send_pin"):
        monkeypatch.setattr(h.sunshine, name, getattr(fake, name))
    monkeypatch.setattr(h, "_get_sunshine_creds", lambda: ("admin", "secret"))
    toasts = []
    monkeypatch.setattr(h, "show_toast", toasts.append)
    h.is_hosting = True
    h.fake, h.toasts = fake, toasts
    yield h
    h.is_hosting = False


def test_the_pairing_step_shows_an_open_stream_only_while_sharing(host):
    host._check_pairing_busy()
    assert wait_for(host.pair_busy_row.get_visible)
    assert host.end_for_everyone_row.get_visible() and host.end_for_everyone_row.get_sensitive()
    host.fake.app_id = 0  # everyone left and Sunshine closed the app
    host._check_pairing_busy()
    assert wait_for(lambda: not host.pair_busy_row.get_visible())
    assert not host.end_for_everyone_row.get_visible()
    host.fake.app_id = 7
    host.is_hosting = False
    host._check_pairing_busy()
    assert not host.pair_busy_row.get_visible()


def test_an_unknown_state_does_not_claim_a_stream_is_open(host):
    host.fake.app_id = None
    host._check_pairing_busy()
    wait_for(lambda: not getattr(host, "_pair_busy_checking", False))
    assert not host.pair_busy_row.get_visible()


def test_no_device_waiting_because_of_an_open_stream_offers_to_end_it(ui, host):
    host.pair_entry.set_text("1234")
    host.pair_with_entered_pin()
    assert wait_for(lambda: ui.get_visible_dialog() is not None)
    dialog = ui.get_visible_dialog()
    assert dialog.has_response("confirm") and dialog.get_default_response() == "cancel"  # never ends by accident
    assert "currently in a game" in dialog.get_body()
    assert host.fake.closed_with == []
    dialog.emit("response", "confirm")
    dialog.close()
    assert wait_for(lambda: host.toasts)
    assert host.fake.closed_with == [("admin", "secret")]
    assert not host.pair_busy_row.get_visible()
    assert host.pair_entry.get_text() == ""  # the new device shows a new code


def test_cancelling_leaves_everyone_playing(ui, host):
    host._confirm_end_for_everyone()
    dialog = ui.get_visible_dialog()
    dialog.emit("response", "cancel")
    dialog.close()
    GLib.MainContext.default().iteration(False)
    assert host.fake.closed_with == []


def test_without_an_open_stream_the_plain_explanation_stays(ui, host):
    host.fake.app_id = 0
    host.pair_entry.set_text("1234")
    host.pair_with_entered_pin()
    # Said under the PIN, which stays editable; no dialog offers to end anything.
    assert wait_for(lambda: "No device is waiting" in host.pair_status_label.get_label())
    assert host.pair_status_label.has_css_class("error")
    assert ui.get_visible_dialog() is None
    assert host.pair_entry.get_text() == "1234" and host.pair_entry.get_editable()


def test_a_stream_sunshine_does_not_close_is_reported(ui, host):
    host.fake.closes = False
    host._show_pairing_busy(True)
    host._end_for_everyone()
    assert wait_for(lambda: ui.get_visible_dialog() is not None)
    assert not ui.get_visible_dialog().has_response("confirm")  # an error, not the offer again
    assert host.pair_busy_row.get_visible() and host.end_for_everyone_row.get_sensitive()
    assert host.toasts == []


def test_ending_without_saved_credentials_does_not_call_sunshine(ui, host, monkeypatch):
    monkeypatch.setattr(host, "_get_sunshine_creds", lambda: None)
    host._end_for_everyone()
    assert wait_for(lambda: ui.get_visible_dialog() is not None)
    assert host.fake.closed_with == []


# ── approving devices right away, and the firewall ─────────────────────────


def test_a_missing_sunshine_password_is_asked_for_before_any_device_waits(host, monkeypatch):
    monkeypatch.setattr(host, "_get_sunshine_creds", lambda: None)
    host._check_pairing_busy()
    assert wait_for(host.sunshine_password_row.get_visible)
    assert host.sunshine_password_button.get_visible()
    assert "password" in host.sunshine_password_row.get_title().lower()
    # Requests cannot be read without it: the page does not claim to be waiting for one.
    assert "Waiting for a device" not in host.pair_status_label.get_label()


def test_a_rejected_password_is_said_and_abandoned_requests_wait_for_a_working_one(host, monkeypatch):
    discarded = []
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (None, 401))
    monkeypatch.setattr(host.sunshine, "discard_abandoned_pairings", lambda auth=None, **kw: discarded.append(auth) or 0)
    host._check_pairing_busy()
    assert wait_for(host.sunshine_password_row.get_visible)
    assert "rejected" in host.sunshine_password_row.get_title()
    assert discarded == []
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: ([], 200))
    host._check_pairing_busy()
    assert wait_for(lambda: not host.sunshine_password_row.get_visible())
    assert discarded == []  # nothing waits: nothing to sweep
    from big_remote_play.host.sunshine_manager import PendingPairing

    waiting = [PendingPairing("a" * 32, "Living room", "192.168.1.30")]
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (waiting, 200))
    host._check_pairing_busy()
    assert wait_for(lambda: discarded == [("admin", "secret")])  # abandoned requests are cleared while sharing


def _password_sheet_rows(dialog):
    rows, stack = [], [dialog]
    while stack:
        widget = stack.pop()
        if isinstance(widget, Adw.EntryRow):
            rows.append(widget)
        child = widget.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    user = next(r for r in rows if not isinstance(r, Adw.PasswordEntryRow))
    password = next(r for r in rows if isinstance(r, Adw.PasswordEntryRow) and r.get_visible())
    return user, password


def test_the_password_is_checked_with_sunshine_before_it_is_kept(ui, host, monkeypatch):
    saved = []
    monkeypatch.setattr(host, "_save_sunshine_creds", lambda user, password, persist=True: saved.append((user, password)) or True)
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: ([], 200 if auth == ("admin", "right") else 401))
    resumed = []
    host.open_sunshine_credentials_dialog(then=resumed.append)
    dialog = ui.get_visible_dialog()
    user_row, pass_row = _password_sheet_rows(dialog)
    user_row.set_text("admin")
    pass_row.set_text("wrong")
    dialog.save_button.emit("clicked")
    # A wrong password keeps the sheet open, with what was typed, and is never stored.
    assert wait_for(lambda: dialog.save_button.get_sensitive())
    assert ui.get_visible_dialog() is dialog and saved == [] and resumed == []
    assert pass_row.get_text() == "wrong"
    pass_row.set_text("right")
    pass_row.emit("entry-activated")  # Enter saves too
    assert wait_for(lambda: saved == [("admin", "right")])
    assert wait_for(lambda: resumed == [("admin", "right")])  # the waiting approval goes on
    assert wait_for(lambda: ui.get_visible_dialog() is None)


def test_saving_the_password_never_blocks_the_window(ui, host, monkeypatch):
    """The reported freeze: "Save password" with a keyring that does not answer."""
    import threading

    from big_remote_play.utils import secret_store

    release = threading.Event()

    class HangingKeyring(secret_store.InMemorySecretBackend):
        def store(self, key, value, label):
            release.wait(15)  # a locked KWallet waiting for its unlock prompt

    monkeypatch.setattr(secret_store, "default_backend_factory", lambda: HangingKeyring())
    monkeypatch.setattr(secret_store, "KEYRING_TIMEOUT_SECONDS", 1.5)
    monkeypatch.setattr(host.credentials, "_store_factory", lambda: secret_store.SecretStore(timeout=1.5))
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: ([], 200))
    host.open_sunshine_credentials_dialog()
    dialog = ui.get_visible_dialog()
    user_row, pass_row = _password_sheet_rows(dialog)
    user_row.set_text("admin")
    pass_row.set_text("right")
    started = time.monotonic()
    dialog.save_button.emit("clicked")
    assert time.monotonic() - started < 0.2  # the click returns at once
    ticks = []
    GLib.timeout_add(50, lambda: ticks.append(1) or True)
    assert wait_for(lambda: ui.get_visible_dialog() is None, timeout=10)
    assert len(ticks) >= 5  # the main loop kept running meanwhile
    assert host.credentials.cached() == ("admin", "right")  # works for this session
    assert not host.credentials.status().persisted
    assert any("did not answer" in toast for toast in host.toasts)
    # The person finishes KWallet's own window afterwards: the save still counts.
    release.set()
    assert wait_for(lambda: host.credentials.status().persisted, timeout=4)
    assert wait_for(lambda: any("saved in the system keyring" in toast for toast in host.toasts))
    assert "sunshine_user = admin" in host._get_sunshine_conf_path().read_text()


def test_abandoned_requests_are_cleared_before_a_pin_is_sent(host, monkeypatch):
    order = []
    monkeypatch.setattr(host.sunshine, "discard_abandoned_pairings", lambda auth=None, **kw: order.append("discard") or 1)
    monkeypatch.setattr(host.sunshine, "send_pin", lambda pin, name=None, auth=None, pairing_id=None: order.append("send") or PinResult(True, 200, ""))
    host.pair_entry.set_text("1234")
    host.pair_with_entered_pin()
    assert wait_for(lambda: order == ["discard", "send"])


def test_a_firewall_that_blocks_sunshine_is_shown_with_the_way_to_allow_it(host, monkeypatch):
    from big_remote_play.host import firewall_check

    report = firewall_check.FirewallReport("ufw", True, {"zerotier": ("47989/tcp", "48010/tcp"), "local": ("47989/tcp",)})
    monkeypatch.setattr(firewall_check, "check_firewall", lambda base=47989, **kw: report)
    opened = []
    monkeypatch.setattr(host, "on_configure_firewall_clicked", lambda widget: opened.append(widget))
    host._check_firewall()
    assert wait_for(host.firewall_block_row.get_visible)
    subtitle = host.firewall_block_row.get_subtitle()
    assert "ufw" in subtitle and "ZeroTier" in subtitle and "47989/tcp" in subtitle
    host.firewall_allow_row.emit("activated")
    assert opened == [None]  # the existing confirmation shows the ports first
    monkeypatch.setattr(firewall_check, "check_firewall", lambda base=47989, **kw: firewall_check.FirewallReport("ufw", True, {}))
    host._check_firewall()
    assert wait_for(lambda: not host.firewall_block_row.get_visible())
    host.is_hosting = False
    host._check_firewall()
    assert not host.firewall_allow_row.get_visible()


@pytest.mark.parametrize("output,said", [("BRP_DATA UNTIL_RESTART=1\n", True), ("TCP ports: 47989\n", False)])
def test_temporary_firewall_rules_are_said(host, monkeypatch, output, said):
    import subprocess

    from big_remote_play.ui import host_view

    toasts: list[str] = []
    monkeypatch.setattr(host, "show_toast", toasts.append)
    monkeypatch.setattr(host, "_check_firewall", lambda: None)
    monkeypatch.setattr(host_view.subprocess, "run", lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, output, ""))
    host._configure_firewall()
    assert wait_for(lambda: len(toasts) == 2)
    assert ("until this computer restarts" in toasts[1]) is said


def test_controller_problems_on_this_computer_are_shown_while_sharing(host, monkeypatch):
    """Neither shows on the other computer: its controller just does nothing in the game."""
    from big_remote_play.host import controllers

    report = controllers.ControllerReport(("Microsoft X-Box One pad (Firmware 2015)",), ("/dev/uhid",))
    monkeypatch.setattr(controllers, "controller_report", lambda read=None: report)
    host._check_controllers()
    assert wait_for(lambda: host.controller_local_row.get_visible() and host.controller_blocked_row.get_visible())
    assert "Microsoft X-Box One pad (Firmware 2015)" in host.controller_local_row.get_subtitle()
    assert "/dev/uhid" in host.controller_blocked_row.get_subtitle()
    monkeypatch.setattr(controllers, "controller_report", lambda read=None: controllers.ControllerReport())
    host._check_controllers()
    assert wait_for(lambda: not host.controller_local_row.get_visible() and not host.controller_blocked_row.get_visible())
    monkeypatch.setattr(controllers, "controller_report", lambda read=None: report)
    host.is_hosting = False
    host._check_controllers()
    assert not host.controller_local_row.get_visible() and not host.controller_blocked_row.get_visible()


def test_voice_calls_kept_out_are_named_in_the_audio_settings(host):
    from big_remote_play.utils.audio import AudioStatus, CapturePlan

    general = host.audio_calls_row.get_subtitle()
    host._apply_audio_status(AudioStatus(CapturePlan(None, None, "no-output"), calls_kept_out=("Discord",)), host._audio_generation)
    assert "Discord" in host.audio_calls_row.get_subtitle()
    assert host.audio_detail_rows["calls"].get_subtitle() == "Discord"
    host._apply_audio_status(AudioStatus(CapturePlan(None, None, "no-output")), host._audio_generation)
    assert host.audio_calls_row.get_subtitle() == general
