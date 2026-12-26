"""Real GTK task-flow tests. Service adapters are hermetic, never installed/launched.

Run under Xvfb and a session D-Bus; no screenshot matching, internet or GPU needed.
"""

from __future__ import annotations

import json
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from big_remote_play import paths
from big_remote_play.host.sunshine_manager import SunshineHost
from big_remote_play.ui.components import action_row
from big_remote_play.ui.host_view import HostView
from big_remote_play.ui.main_window import MainWindow
from big_remote_play.utils.backup_restore import BackupError
from big_remote_play.utils.config import Config
from big_remote_play.utils.moonlight_config import MoonlightConfigManager
from big_remote_play.utils.network import NetworkDiscovery


def drain() -> None:
    context = GLib.MainContext.default()
    for _ in range(100):
        if not context.pending():
            break
        context.iteration(False)


def wait(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def ui(tmp_path, monkeypatch):
    if Gdk.Display.get_default() is None:
        pytest.skip("Requires a GTK display (run under xvfb-run)")
    Adw.init()
    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setitem(paths.__dict__, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setitem(paths.__dict__, "SUNSHINE_CONFIG_DIR", tmp_path / "sunshine")
    monkeypatch.setitem(paths.__dict__, "SUNSHINE_CONF", tmp_path / "sunshine/sunshine.conf")
    monkeypatch.setattr(MoonlightConfigManager, "_shared_state", {})
    import big_remote_play.ui.main_window as mw

    monkeypatch.setattr(mw, "VPN_CONFIG_FILE", str(tmp_path / "vpn.json"))
    monkeypatch.setattr(MainWindow, "check_system", lambda self: self.update_dependency_ui(True, True, True, True))
    monkeypatch.setattr(HostView, "detect_monitors", lambda self: [("Automatic", "auto")])
    monkeypatch.setattr(HostView, "detect_gpus", lambda self: [{"label": "Automatic", "encoder": "auto", "adapter": "auto"}])
    monkeypatch.setattr(HostView, "_ensure_sunshine_config", lambda self: None)
    monkeypatch.setattr(SunshineHost, "is_running", lambda self: False)
    monkeypatch.setattr(NetworkDiscovery, "discover_hosts", lambda self, callback, **kwargs: callback([]))
    # The private-network pages probe the real tailscale/zerotier CLIs, each
    # with a ten-second timeout; the UI tests are about the pages, not the CLIs.
    import big_remote_play.ui.private_network_view as pnv

    monkeypatch.setattr(pnv, "provider_connected", lambda *args: False)
    win = MainWindow(config=Config())
    win.present()
    drain()
    # With no window manager the X server hands the window its natural size
    # (~630px wide), which trips the compact breakpoint. These tests target the
    # 1280x720 baseline, so they start from the wide state.
    win._on_compact_header_unapply()
    yield win
    dialog = win.get_visible_dialog()
    if dialog:
        dialog.close()
    win.close()
    drain()


def test_vpn_pages_are_not_built_on_startup(ui):
    assert ui.content_stack.get_child_by_name("create_private") is None
    assert ui.content_stack.get_child_by_name("connect_private") is None
    assert ui.current_page == "welcome"


def test_sharing_selects_source_before_start_and_keeps_advanced_off_main(ui):
    host = ui.host_view
    assert host.share_controls.get_last_child() is host.overview_start_button
    # The page states the picture settings; the controls themselves stay in the sheet.
    assert host.quality_card.is_ancestor(host)
    assert host.quality_configure_button.is_ancestor(host.quality_card)
    assert not host.fps_row.is_ancestor(host)
    assert not host.bandwidth_row.is_ancestor(host)
    assert host.overview_start_button.get_accessible_role() == Gtk.AccessibleRole.BUTTON
    assert host.game_mode_row.get_use_subtitle()  # full selected source, not clipped suffix


def labels(widget):
    if isinstance(widget, Gtk.Label):
        yield widget
    for child in list(widget.observe_children()):
        yield from labels(child)


def test_each_tab_opens_at_its_beginning(ui):
    host = ui.host_view
    ui.navigate_to("host")
    host.view_stack.set_visible_child_name("support")
    position = host.content_clamp.get_ancestor(Gtk.ScrolledWindow).get_vadjustment()
    assert wait(lambda: position.get_upper() > position.get_page_size() + 100)
    position.set_value(position.get_upper())
    assert position.get_value() > 0
    host.view_stack.set_visible_child_name("overview")
    assert position.get_value() == 0


def test_long_words_fit_the_narrowest_window(ui):
    # A window still being shown keeps its first size.
    ui.set_visible(False)
    ui.set_default_size(*ui.get_size_request())
    ui.present()
    assert wait(ui.split_view.get_collapsed)
    host, guest = ui.host_view, ui.guest_view
    host.overview_state_label.set_label("Остановлено")
    for view, words in ((host, "Трансляция с этого компьютера"), (guest, "Choisissez un ordinateur")):
        ui.navigate_to("host" if view is host else "guest")
        for label in (label for label in labels(view) if label.has_css_class("title-2")):
            label.set_label(words)
        assert not wait(lambda view=view: view.content_clamp.measure(Gtk.Orientation.HORIZONTAL, -1)[0] > ui.get_size_request()[0], timeout=0.3)


def test_the_window_changes_no_role_of_a_whole_class(ui):
    """PyGObject's set_accessible_role() on one widget gives its role to every widget of the class."""
    from big_remote_play.ui.connection_history import DayBars

    ui.navigate_to("vpn_selector")
    DayBars()
    roles = {Gtk.Box: "GENERIC", Gtk.Label: "LABEL", Gtk.Image: "IMG", Gtk.ListBox: "LIST", Adw.ActionRow: "LIST_ITEM"}
    assert {kind: kind().get_accessible_role().name for kind in roles} == roles


def test_automatic_quality_locks_the_rows_it_owns_and_frees_them_when_turned_off(ui):
    host = ui.host_view
    host.auto_quality_row.set_active(True)
    host._apply_auto_quality(force=True)
    assert host.redetect_row.get_visible()
    assert not host.fps_row.get_sensitive()
    assert not host.gpu_row.get_sensitive()
    # What it chose is visible on the page, not only inside the sheet.
    assert "Automatic capture and encoding" in host._quality_summary()
    assert host.quality_fact("encoding") == "Automatic"
    assert host.bandwidth_row.get_sensitive()
    assert host.bandwidth_row.get_value() == 0
    assert host.quality_fact("limit") == "No limit"
    # The card states configured values, never a frame rate it cannot know.
    assert "FPS" not in host._quality_summary()
    assert all("FPS" not in host.quality_fact(key) for key in host._QUALITY_FACTS)

    host.auto_quality_row.set_active(False)
    assert not host.redetect_row.get_visible()
    assert host.fps_row.get_sensitive()
    assert host.bandwidth_row.get_sensitive()


def test_each_host_settings_sheet_is_reachable_and_preserves_widgets(ui):
    host = ui.host_view
    assert len(host.settings_dialogs) == 2  # the per-app audio mixer sheet is gone
    for dialog in host.settings_dialogs.values():
        dialog.present(host)
        drain()
        assert ui.get_visible_dialog() is dialog
        dialog.close()
        drain()
    assert host.fps_row.get_model().get_n_items() == 5
    assert host.platform_row.get_model().get_n_items() == 7


def test_audio_settings_say_what_is_shared_in_words(ui):
    host = ui.host_view
    assert host.audio_output_row.get_title() == "Server output"
    assert host.audio_play_here_row.get_title() == "Also play sound on this computer"
    assert host.audio_details_row.get_title() == "Technical audio details"
    assert not hasattr(host, "mixer_rows")  # applications are never moved between outputs


def test_guest_page_summarises_quality_and_the_row_opens_the_sheet(ui):
    guest = ui.guest_view
    # Neither the presets nor the individual settings sit under the computer
    # list: the page carries one row saying what will be sent.
    assert not guest.profile_row.is_ancestor(guest)
    assert not guest.resolution_row.is_ancestor(guest)
    assert guest.image_row.is_ancestor(guest)
    guest.image_row.emit("activated")
    drain()
    assert ui.get_visible_dialog() is guest.image_dialog


def test_other_ways_sheet_carries_address_and_pin_with_focus_on_the_asked_field(ui):
    guest = ui.guest_view
    assert not guest.manual_ip_entry.is_ancestor(guest)
    guest.present_other_ways("pin")
    drain()
    assert ui.get_visible_dialog() is guest._search_code_dialog
    assert guest.pin_entry.is_ancestor(guest._search_code_dialog)
    assert not guest.manual_ip_entry.is_ancestor(guest._search_code_dialog)
    assert guest.manual_ip_entry.is_ancestor(guest._address_dialog.get_child())
    guest.close_other_ways()
    drain()


@pytest.mark.parametrize("index, width, bitrate", [(1, "1920", "20000"), (2, "1280", "8000"), (3, "2560", "40000")])
def test_quality_profiles_save_values_once_and_keep_audio(ui, index, width, bitrate):
    guest = ui.guest_view
    guest.audio_row.set_active(False)
    guest.profile_row.set_selected(0)
    guest.profile_row.set_selected(index)
    assert guest.moonlight_config.get("width") == width
    assert guest.moonlight_config.get("fps") == "60"
    assert guest.moonlight_config.get("bitrate") == bitrate
    assert not guest.audio_row.get_active()
    assert guest.profile_row.get_selected() == index
    # Choosing a preset by hand is a decision detection must not overwrite.
    assert not guest._is_automatic()


def test_automatic_profile_follows_this_screen_and_can_be_left_again(ui):
    guest = ui.guest_view
    guest.profile_row.set_selected(0)
    assert guest._is_automatic()
    assert guest.profile_row.get_selected() == 0
    assert guest.moonlight_config.get("width")
    guest.profile_row.set_selected(1)
    assert not guest._is_automatic()


def test_custom_profile_never_overwrites_values(ui):
    guest = ui.guest_view
    guest.bitrate_scale.set_value(13.5)
    before = guest.moonlight_config.get("bitrate")
    # Custom values leave every preset unselected and must not be rewritten.
    assert guest.profile_row.get_selected() == guest._CUSTOM_PROFILE
    guest._apply_profile()
    assert guest.moonlight_config.get("bitrate") == before


def test_custom_resolution_summary_displays_real_values_after_reload(ui):
    guest = ui.guest_view
    guest._set_automatic(False)
    guest.scale_row.set_active(False)
    for key, value in {"width": 1600, "height": 900, "fps": 75}.items():
        guest.moonlight_config.set(key, value)
    guest.load_guest_settings()
    assert "1600x900" in guest.image_row.get_subtitle()
    assert "75 FPS" in guest.image_row.get_subtitle()
    assert "1600x900" in guest.image_row.get_subtitle()
    assert guest.profile_row.get_selected() == guest._CUSTOM_PROFILE


def test_connect_is_one_page_and_private_network_keeps_the_header_switcher(ui):
    ui.navigate_to("guest")
    guest = ui.guest_view
    # Two named tabs, like Share: the computers first.
    assert ui._header_context == "guest"
    assert ui.header_title_stack.get_visible_child_name() == "switcher"
    assert guest.view_stack.get_visible_child_name() == "computers"
    assert not hasattr(guest, "method_stack")
    assert guest.connect_card.is_ancestor(guest)

    # A method is an ordinary page of Connect your devices: its tabs move to
    # the header, Back returns to the list, and Connect is remembered.
    ui._vpn_choice = "tailscale"
    ui.navigate_to("create_private")
    page = ui.provider_page
    assert ui.current_page == "vpn_selector" and page.provider.value == "tailscale"
    assert ui._header_context == "network" and ui.header_view_switcher.get_stack() is page.view_stack
    assert ui._network_return_page == "guest"
    ui.navigate_to("connect_private")
    assert ui.network_navigation.get_visible_page().get_tag() == "setup"
    assert ui.get_visible_dialog() is None
    ui.network_back_button.emit("clicked")
    drain()
    assert ui.network_navigation.get_visible_page() is ui.provider_page


def _descendants(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from _descendants(child)
        child = child.get_next_sibling()


def test_computer_row_is_keyboard_activatable_and_handles_literal_markup(ui, monkeypatch):
    guest = ui.guest_view
    host = {"name": "Alice & Bob <Game>", "ip": "192.168.1.9", "port": 47989}
    connect = Mock()
    monkeypatch.setattr(guest, "connect_to_host", connect)
    guest.update_hosts_list([host])
    card = guest.host_card(0)
    assert isinstance(card, Gtk.Button) and card.get_focusable()
    assert not card.get_parent().get_focusable()  # one tab stop per computer
    labels = [w.get_label() for w in _descendants(card) if isinstance(w, Gtk.Label)]
    assert "Alice & Bob <Game>" in labels and not any(w.get_use_markup() for w in _descendants(card) if isinstance(w, Gtk.Label))
    card.emit("clicked")
    connect.assert_called_once_with(host)


@pytest.mark.parametrize("value", ["", "12x456", "12345", "１２３４５６", "1234567"])
def test_pin_rejects_invalid_values_before_discovery(ui, monkeypatch, value):
    guest = ui.guest_view
    error = Mock()
    monkeypatch.setattr(guest, "show_error_dialog", error)
    guest.pin_entry.set_text(value)
    guest.connect_pin(None)
    assert error.called
    assert not getattr(guest, "is_connecting", False)


@pytest.mark.parametrize("address,port", [("https://game.local", "47989"), ("game pc", "47989"), ("-host", "47989"), ("", "47989"), ("host", "0"), ("host", "65536"), ("host", "abc")])
def test_manual_input_is_validated_before_connecting(ui, monkeypatch, address, port):
    guest = ui.guest_view
    error = Mock()
    monkeypatch.setattr(guest, "show_error_dialog", error)
    guest.manual_ip_entry.set_text(address)
    guest.manual_port_entry.set_text(port)
    connect = Mock()
    monkeypatch.setattr(guest, "connect_to_host", connect)
    guest.on_main_button_clicked("manual")
    assert error.called
    connect.assert_not_called()


def test_network_returns_to_original_role(ui):
    for role in ("host", "guest"):
        ui.navigate_to(role)
        ui.navigate_to("vpn_selector")
        ui.return_from_network()
        assert ui.current_page == role


def test_no_duplicate_discovery_worker(ui, monkeypatch):
    guest = ui.guest_view
    callbacks = []
    monkeypatch.setattr(NetworkDiscovery, "discover_hosts", lambda self, callback, **_kw: callbacks.append(callback))
    guest.discover_hosts()
    guest.discover_hosts()
    assert len(callbacks) == 1
    callbacks[0]([])
    assert not guest._discovery_running


def test_plain_native_actions_do_not_parse_ampersands_or_angle_brackets(ui):
    called = Mock()
    row = action_row("R&D <settings>", "A < B & C", "brp-preferences-system-symbolic", called)
    assert not row.get_use_markup()
    row.emit("activated")
    called.assert_called_once()


def test_sunshine_numeric_help_is_plain_text_and_negative_timeout_preserved(ui):
    from big_remote_play.ui.sunshine_preferences import SunshineSettings

    dialog = SunshineSettings()
    opt = next(item for item in dialog.get_input_options() if item[0] == "back_button_timeout")
    row = dialog.create_option_row(opt)
    assert isinstance(row, Adw.SpinRow)
    assert not row.get_use_markup()
    assert "< 0" in row.get_subtitle()
    assert row.get_value() == -1


@pytest.mark.parametrize("operation", ["lookup", "store", "clear"])
def test_libsecret_bus_failures_are_safe_app_errors(operation):
    from big_remote_play.utils.secret_store import LibsecretBackend, SecretKey, SecretStoreUnavailable

    backend = LibsecretBackend.__new__(LibsecretBackend)
    backend._schema = object()
    fail = Mock(side_effect=RuntimeError("No session service"))
    backend._secret = SimpleNamespace(password_lookup_sync=fail, password_store_sync=fail, password_clear_sync=fail, COLLECTION_DEFAULT="default")
    key = SecretKey("zerotier", "api_token", "default")
    with pytest.raises(SecretStoreUnavailable):
        getattr(backend, operation)(key, "secret", "label") if operation == "store" else getattr(backend, operation)(key)


def test_new_symbolic_icons_are_valid_local_self_contained_vectors():
    names = (
        "brp-network-server-symbolic",
        "brp-network-workgroup-symbolic",
        "brp-network-private-symbolic",
        "brp-cloud-symbolic",
        "brp-quality-symbolic",
        "brp-preferences-symbolic",
        "brp-network-setup-symbolic",
        "brp-network-connect-symbolic",
        "brp-provider-switch-symbolic",
        "brp-address-symbolic",
        "brp-firewall-symbolic",
    )
    for name in names:
        file = Path("usr/share/big-remote-play/icons") / f"{name}.svg"
        svg = ET.parse(file).getroot()
        assert svg.attrib["viewBox"] == "0 0 16 16"
        assert "http" not in "".join(element.attrib.get("href", "") for element in svg.iter())


class InlineThread:
    """Keep helper failures deterministic while retaining the main-loop handoff."""

    def __init__(self, target, **kwargs):
        self.target = target

    def start(self):
        self.target()


def test_network_helper_failure_reenables_connect_and_stops_spinner(ui, navigator, monkeypatch):
    import big_remote_play.ui.private_network_view as pnv

    monkeypatch.setattr(pnv.threading, "Thread", InlineThread)
    monkeypatch.setattr(pnv, "_load_history", list)
    monkeypatch.setattr(pnv.subprocess, "Popen", Mock(side_effect=FileNotFoundError("pkexec")))
    page = pnv.ConnectPage("tailscale", ui, navigator=navigator)
    page._btn_connect.emit("clicked")
    drain()
    assert page._btn_connect.get_sensitive()
    assert not page._c_spinner.get_visible()
    assert page._c_lbl.get_label() == "Try again"
    assert not page._return_to_game.get_visible()


@pytest.mark.parametrize("network_id", ["", "abcdefghijklmnop", "a1b2c3d4", "a1b2c3d4e5f6a7b8;ls"])
def test_zerotier_id_is_validated_before_launch(ui, navigator, monkeypatch, network_id):
    import big_remote_play.ui.private_network_view as pnv

    monkeypatch.setattr(pnv, "_load_history", list)
    launch = Mock()
    monkeypatch.setattr(pnv.subprocess, "Popen", launch)
    page = pnv.ConnectPage("zerotier", ui, navigator=navigator)
    page._e_netid.set_text(network_id)
    page._btn_connect.emit("clicked")
    drain()
    # The page probes zerotier-cli for its own state; what must not happen is
    # the join script being launched with an invalid id.
    assert not [call for call in launch.call_args_list if "create-network" in " ".join(str(part) for part in call.args[0])]
    assert page._e_netid.has_css_class("error")
    assert page._btn_connect.get_sensitive()


def test_join_page_states_the_connection_instead_of_asking_to_sign_in_again(ui, navigator, monkeypatch):
    import big_remote_play.ui.private_network_view as pnv

    monkeypatch.setattr(pnv, "_load_history", list)
    monkeypatch.setattr(pnv, "provider_connected", lambda *args: True)
    monkeypatch.setattr(pnv.threading, "Thread", InlineThread)
    page = pnv.ConnectPage("tailscale", ui, navigator=navigator)
    drain()

    assert not page._connect_form.get_visible()
    assert page._return_to_game.get_visible()
    assert page._c_title.get_label() == "Already connected"


def test_a_connected_tailscale_page_still_offers_another_tailnet(ui, navigator, monkeypatch):
    """`tailscale up` never asks which tailnet: a new sign-in is the way to a friend's."""
    import big_remote_play.ui.private_network_view as pnv

    monkeypatch.setattr(pnv, "_load_history", list)
    monkeypatch.setattr(pnv, "provider_connected", lambda *args: True)
    monkeypatch.setattr(pnv.threading, "Thread", InlineThread)
    selected = []
    monkeypatch.setattr(ui, "_apply_vpn_selection", lambda provider, **kwargs: selected.append((provider, kwargs)))
    page = pnv.ConnectPage("tailscale", ui, navigator=navigator)
    drain()
    row = page._accounts.another_row
    assert row.get_visible() and row.get_title() == "Use another tailnet"
    row.emit("activated")
    drain()
    assert selected == [("tailscale", {"add_account": True})]

    assert pnv.ConnectPage("zerotier", ui, navigator=navigator)._accounts is None

    monkeypatch.setattr(pnv, "provider_connected", lambda *args: False)
    signed_out = pnv.ConnectPage("tailscale", ui, navigator=navigator)
    drain()
    assert not signed_out._accounts.another_row.get_visible()  # the normal sign-in already asks
    assert signed_out._accounts.get_visible()  # yet switching back to a saved account stays possible


class FakeAccounts:
    def __init__(self, profiles):
        from big_remote_play.utils.vpn_accounts import CommandResult

        self.profiles = profiles
        self.calls = []
        self.ok = CommandResult(0, "", "")

    def list_tailscale_profiles(self):
        return self.profiles

    def switch_tailscale_profile(self, profile_id):
        self.calls.append(("switch", profile_id))
        return self.ok

    def grant_tailscale_operator(self):
        self.calls.append(("grant",))
        return self.ok


def _accounts_group(monkeypatch, fake):
    import big_remote_play.ui.tailscale_accounts as ta

    monkeypatch.setattr(ta.threading, "Thread", InlineThread)
    changed, toasts = [], []
    group = ta.TailscaleAccountsGroup(lambda: fake, on_another_tailnet=lambda: None, on_changed=lambda: changed.append(True), show_toast=toasts.append)
    group.refresh()
    drain()
    return group, changed, toasts


def _group_rows(group):
    return [row for row in group._rows]


def test_tailscale_accounts_say_which_is_active_and_switch_to_another(ui, monkeypatch):
    from big_remote_play.utils.vpn_accounts import TailscaleProfile, TailscaleProfiles

    fake = FakeAccounts(
        TailscaleProfiles(
            (
                TailscaleProfile("c50a", "player@example.com", "player@example.com", selected=True),
                TailscaleProfile("9d2b", "player@example.com", "friends.example.ts.net"),
                TailscaleProfile("71ee", "", ""),
            ),
            switching_supported=True,
        )
    )
    group, changed, _toasts = _accounts_group(monkeypatch, fake)
    active, other, empty = _group_rows(group)
    assert any(isinstance(w, Gtk.Label) and w.get_label() == "Active" for w in _walk_widgets(active))
    assert empty.get_title() == "Not signed in"
    switch = next(widget for widget in _walk_widgets(other) if isinstance(widget, Gtk.Button))
    assert switch.get_label() == "Switch"
    switch.emit("clicked")
    drain()
    assert fake.calls == [("switch", "9d2b")]
    assert changed == [True]


def test_tailscale_accounts_ask_for_permission_instead_of_cli_advice(ui, monkeypatch):
    from big_remote_play.utils.vpn_accounts import TailscaleProfiles

    fake = FakeAccounts(TailscaleProfiles((), switching_supported=True, needs_permission=True))
    group, _changed, toasts = _accounts_group(monkeypatch, fake)
    [row] = _group_rows(group)
    assert "sudo" not in (row.get_title() + row.get_subtitle())
    next(widget for widget in _walk_widgets(row) if isinstance(widget, Gtk.Button)).emit("clicked")
    drain()
    assert fake.calls == [("grant",)]
    assert toasts == ["Tailscale works without your password now"]


def test_backup_round_trips_and_refuses_a_crafted_archive(ui, tmp_path, monkeypatch):
    import tarfile

    from big_remote_play.ui.preferences import PreferencesWindow

    paths.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (paths.CONFIG_DIR / "config.json").write_text('{"theme": "dark"}')
    window = PreferencesWindow(transient_for=ui, config=ui.config)

    archive = tmp_path / "backup.tar.gz"
    window._write_backup(archive)
    assert archive.exists()
    with tarfile.open(archive) as handle:
        assert "manifest.json" in handle.getnames()
        assert "application/config.json" in handle.getnames()
    # The partial file used while writing must not survive.
    assert not archive.with_name(archive.name + ".part").exists()

    # An archive that escapes the restore root is refused before extraction.
    hostile = tmp_path / "hostile.tar.gz"
    payload = tmp_path / "payload"
    payload.write_text("x")
    with tarfile.open(hostile, "w:gz") as handle:
        handle.add(payload, arcname=f"{paths.CONFIG_DIR.name}/../escaped")
    from big_remote_play.utils.backup_restore import BackupValidationError

    with pytest.raises(BackupValidationError):
        window._restore_backup(hostile)
    assert not (paths.CONFIG_DIR.parent / "escaped").exists()
    window.close()
    drain()


@pytest.fixture
def preferences(ui, monkeypatch):
    """Preferences over a running window, with every dialog answered by a list."""
    from big_remote_play.ui.preferences import PreferencesWindow

    window = PreferencesWindow(transient_for=ui, config=ui.config)
    window.present()
    drain()
    errors: list[str] = []
    quits: list[bool] = []
    monkeypatch.setattr(window, "_show_error", lambda _heading, body: errors.append(body))
    monkeypatch.setattr(window, "get_application", lambda: SimpleNamespace(quit=lambda: quits.append(True)))
    yield SimpleNamespace(window=window, errors=errors, quits=quits)
    window._storage_busy = False
    window.close()
    drain()


def test_restored_defaults_survive_closing_preferences(ui, monkeypatch):
    """Share and Connect hold the older choices when the window closes."""
    from big_remote_play.app import BigRemotePlayApp

    ui.host_view.custom_name_entry.set_text("My game")
    ui.host_view.audio_microphone_row.set_active(True)
    ui.host_view.save_host_settings()
    ui.guest_view.config.set("guest", {**ui.guest_view.config.get("guest"), "scale_native": False})
    dialogs, parents = [], []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dialog, parent: dialogs.append(dialog) or parents.append(parent))
    app = BigRemotePlayApp()
    app.window = ui
    app.show_preferences()
    window = next(top for top in Gtk.Window.list_toplevels() if top.get_transient_for() is ui)
    window.on_restore_defaults_clicked()
    dialogs[-1].emit("response", "confirm")
    drain()
    assert parents == [window, ui]  # the answer stays where it can be read: this window closes
    saved = json.loads(Path(ui.config.config_file).read_text())
    assert not saved["host"].get("custom_name") and not saved["host"].get("audio_send_microphone")
    assert "scale_native" not in saved["guest"]
    assert not ui.host_view.audio_microphone_row.get_active() and ui.guest_view.scale_row.get_active()


def test_preferences_stay_open_during_restore(preferences, monkeypatch, tmp_path):
    release = threading.Event()
    monkeypatch.setattr(preferences.window, "_restore_backup", lambda _path: release.wait(5))
    preferences.window._start_restore(tmp_path / "backup.tar.gz")
    preferences.window.close()
    drain()
    assert preferences.window.get_visible()
    assert not preferences.quits
    release.set()
    assert _wait_for(lambda: preferences.quits)


def test_share_edit_keeps_restored_settings(ui, preferences, monkeypatch, tmp_path):
    restored = '{"host": {"bandwidth_mbps": 77}}'
    monkeypatch.setattr(preferences.window, "_restore_backup", lambda _path: Path(ui.config.config_file).write_text(restored))
    ui.host_view.bandwidth_row.set_value(33)
    preferences.window._start_restore(tmp_path / "backup.tar.gz")
    ui.host_view.bandwidth_row.set_value(44)
    assert _wait_for(lambda: preferences.quits)
    _wait_for(lambda: False, timeout=1)  # longer than the delay before an edit is saved
    ui._shutdown_resources()
    assert Path(ui.config.config_file).read_text() == restored


def test_pages_save_after_failed_restore(ui, preferences, monkeypatch, tmp_path):
    def fail(_path):
        raise OSError("disk full")

    monkeypatch.setattr(preferences.window, "_restore_backup", fail)
    preferences.window._start_restore(tmp_path / "backup.tar.gz")
    assert _wait_for(lambda: preferences.errors)
    assert not preferences.quits
    ui.host_view.bandwidth_row.set_value(44)
    assert _wait_for(lambda: json.loads(Path(ui.config.config_file).read_text())["host"].get("bandwidth_mbps") == 44)


def test_restore_explains_what_is_in_the_way(preferences, monkeypatch, tmp_path):
    def refuse(_path):
        raise BackupError("/home/me/apps")

    monkeypatch.setattr(preferences.window, "_restore_backup", refuse)
    preferences.window._start_restore(tmp_path / "backup.tar.gz")
    assert _wait_for(lambda: preferences.errors)
    [body] = preferences.errors
    assert body.endswith("/home/me/apps") and body != "/home/me/apps"


LEGACY_CONF = "port = 1\nsunshine_user = me\nsunshine_password = SUN\n"
LEGACY_HISTORY = '{"history": [{"id": 1, "vpn": "headscale", "auth_key": "AUTH"}]}'


def _restore_over_legacy_secrets(window, tmp_path) -> None:
    """Restore a backup of plain settings over settings where an older version left passwords."""
    conf, history = paths.SUNSHINE_CONF, paths.CONFIG_DIR / "private_network" / "history.json"
    for path, text in ((conf, "port = 2\n"), (history, '{"history": []}')):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    window._write_backup(tmp_path / "backup.tar.gz")
    conf.write_text(LEGACY_CONF)
    history.write_text(LEGACY_HISTORY)
    window._restore_backup(tmp_path / "backup.tar.gz")


def test_restore_keeps_legacy_secrets_in_files(preferences, monkeypatch, tmp_path):
    from big_remote_play.utils import secret_store
    from big_remote_play.utils.sunshine_credentials import default_local_password_path, read_local_credentials

    class Missing(secret_store.InMemorySecretBackend):
        def _refuse(self, *_args):
            raise secret_store.SecretServiceMissing("no keyring")

        lookup = store = clear = _refuse

        def is_available(self):
            return False

    monkeypatch.setattr(secret_store, "default_backend_factory", Missing)
    _restore_over_legacy_secrets(preferences.window, tmp_path)
    assert paths.SUNSHINE_CONF.read_text() == "port = 2\n"
    assert read_local_credentials(default_local_password_path()) == ("me", "SUN")
    assert "AUTH" in (paths.CONFIG_DIR / "private_network" / "secrets.json").read_text()


def test_restore_asks_an_unlocked_keyring_again(preferences, tmp_path):
    from big_remote_play.utils import secret_store
    from big_remote_play.utils.sunshine_credentials import SUNSHINE_PASSWORD_KEY

    secret_store._BREAKER.open_for(60)  # it did not answer the last try
    _restore_over_legacy_secrets(preferences.window, tmp_path)
    assert paths.SUNSHINE_CONF.read_text() == "port = 2\n"
    assert secret_store.SecretStore().lookup(SUNSHINE_PASSWORD_KEY) == "SUN"


def test_restore_refused_while_secrets_would_go(preferences, monkeypatch, tmp_path):
    from big_remote_play.utils import secret_store

    class Locked(secret_store.InMemorySecretBackend):
        def _refuse(self, *_args):
            raise secret_store.SecretStoreUnavailable("locked")

        lookup = store = clear = _refuse

    monkeypatch.setattr(secret_store, "default_backend_factory", Locked)
    with pytest.raises(secret_store.SecretStoreUnavailable):
        _restore_over_legacy_secrets(preferences.window, tmp_path)
    assert paths.SUNSHINE_CONF.read_text() == LEGACY_CONF
    assert (paths.CONFIG_DIR / "private_network" / "history.json").read_text() == LEGACY_HISTORY


def test_locked_keyring_stops_clear_everything(preferences, monkeypatch):
    from big_remote_play.utils import secret_store

    class Locked(secret_store.InMemorySecretBackend):
        def lookup(self, key):
            raise secret_store.SecretStoreUnavailable("locked")

        def clear_all(self):
            raise secret_store.SecretStoreUnavailable("locked")

    monkeypatch.setattr(secret_store, "default_backend_factory", Locked)
    paths.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    kept = paths.CONFIG_DIR / "history.json"
    kept.write_text("{}")
    preferences.window._perform_clear_all()
    assert _wait_for(lambda: preferences.errors)
    assert kept.exists()
    assert not preferences.quits
    assert "keyring" in preferences.errors[0]


def test_failed_settings_save_reported_once(ui, monkeypatch):
    from big_remote_play.utils import config

    def full(*_args, **_kwargs):
        raise OSError("disk full")

    toasts: list[str] = []
    monkeypatch.setattr(ui, "show_toast", toasts.append)
    monkeypatch.setattr(config, "secure_write_text", full)
    ui.config.set("theme", "light")
    ui.config.set("theme", "dark")
    assert _wait_for(lambda: toasts)
    assert len(toasts) == 1
    assert str(ui.config.config_file) in toasts[0]
    assert ui.config.get("theme") == "dark"


def test_monitor_uses_session_password(ui, monkeypatch):
    monkeypatch.setattr(ui.host_view.credentials, "get", lambda: ("admin", "session-only"))
    assert ui.host_view.perf_monitor._sunshine_auth() == ("admin", "session-only")


def test_background_discovery_keeps_the_focused_computer(ui, monkeypatch):
    guest = ui.guest_view
    monkeypatch.setattr(guest, "discover_hosts", lambda **_kw: None)
    hosts = [{"name": "one", "ip": "10.0.0.1", "port": 47989}, {"name": "two", "ip": "10.0.0.2", "port": 47989}]
    ui.navigate_to("guest")
    guest.update_hosts_list(hosts)
    drain()
    guest.host_card(1).grab_focus()
    first = guest.host_card(0)

    # Same set: the cards are left untouched.
    guest.update_hosts_list(list(hosts))
    assert guest.host_card(0) is first

    # A newcomer rebuilds the cards; the focus stays on the same computer.
    guest.update_hosts_list([{"name": "three", "ip": "10.0.0.3", "port": 47989}, *hosts])
    drain()
    assert [host["name"] for host in guest.listed_hosts()] == ["three", "one", "two"]
    assert ui.get_focus() is guest.host_card(2)


def _wait_for(predicate, timeout=2.0):

    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        # Sleep only when idle: a sleep after each event lets redraws hold back a worker's answer.
        if not GLib.MainContext.default().iteration(False):
            time.sleep(0.01)
    return predicate()


def test_my_network_without_a_client_explains_installation_and_shows_no_address(ui):
    from big_remote_play.ui.provider_page import ProviderPage

    ui._vpn_choice = "tailscale"
    ui.navigate_to("create_private")
    page = ui.provider_page
    assert isinstance(page, ProviderPage)
    # The hermetic service reports no client: the page must say so, not hang.
    assert _wait_for(lambda: page.status is not None)
    assert page.state.key == "not_installed" and page.install_slot.get_visible()
    assert not page.ready.get_visible() and not page.add_button.get_visible()


def test_home_always_opens_the_connection_hub_first(ui):
    # The hub decides the next step; a remembered method is not the first page.
    ui._vpn_choice = "zerotier"
    ui.current_page = "welcome"
    ui._go_to_private_network_setup()
    assert ui.current_page == "vpn_selector"


def test_join_page_never_prefills_a_secret_from_old_history(ui, navigator, monkeypatch):
    import big_remote_play.ui.private_network_view as pnv

    old = [{"vpn": "zerotier", "network_id": "8056c2e21c000001", "api_key": "OLD-SECRET"}]
    monkeypatch.setattr(pnv, "_load_history", lambda: old)
    page = pnv.ConnectPage("zerotier", ui, navigator=navigator)
    assert page._e_netid.get_text() == "8056c2e21c000001"
    page._refresh_history()
    assert not any("OLD-SECRET" in (row.get_subtitle() or "") for row in _walk_widgets(page._hist_list) if isinstance(row, Adw.ActionRow))


def test_unreadable_network_list_reported(ui, navigator, monkeypatch):
    import big_remote_play.ui.private_network_view as pnv

    def unreadable():
        raise PermissionError("no access")

    toasts: list[str] = []
    monkeypatch.setattr(ui, "show_toast", toasts.append)
    monkeypatch.setattr(pnv, "_load_history", unreadable)
    page = pnv.ConnectPage("zerotier", ui, navigator=navigator)
    page._refresh_history()
    state = page._hist_list.get_first_child()
    assert isinstance(state, Adw.StatusPage)
    assert state.get_description() == "no access"
    pnv._remember_network({"vpn": "zerotier", "network_id": "8056c2e21c000001"}, ui.show_toast)
    assert len(toasts) == 1


@pytest.mark.parametrize(
    "output,connected",
    [
        ("[]", False),
        ('[{"status":"ACCESS_DENIED"}]', False),
        ('[{"status":"OK"}]', True),
    ],
)
def test_zerotier_connection_requires_a_real_authorized_network(monkeypatch, output, connected):
    import big_remote_play.ui.private_network_view as pnv

    monkeypatch.setattr(pnv.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=output))
    # Both the "my network" page and the join page ask this one function.
    assert pnv.provider_connected("zerotier", SimpleNamespace()) is connected


def test_cancelled_pin_does_not_reconnect_or_show_late_error(ui, monkeypatch):
    guest = ui.guest_view
    guest.is_connecting = False
    connect = Mock()
    error = Mock()
    monkeypatch.setattr(guest, "connect_to_host", connect)
    monkeypatch.setattr(guest, "show_error_dialog", error)
    guest._on_pin_resolved({"ip": "192.168.1.2"}, "123456")
    guest._on_pin_failed()
    connect.assert_not_called()
    error.assert_not_called()


def widget_tree(widget):
    yield widget
    child = widget.get_first_child()
    while child:
        yield from widget_tree(child)
        child = child.get_next_sibling()


def test_password_validation_keeps_form_and_values_until_valid(ui, monkeypatch):
    host = ui.host_view
    monkeypatch.setattr(host, "_get_sunshine_creds", lambda: None)
    change = Mock()
    monkeypatch.setattr(host, "_change_password_async", change)
    host.open_password_dialog(None)
    drain()
    dialog = ui.get_visible_dialog()
    assert isinstance(dialog, Adw.Dialog)
    rows = {row.get_title(): row for row in widget_tree(dialog) if isinstance(row, Adw.EntryRow)}
    save = next(widget for widget in widget_tree(dialog) if isinstance(widget, Gtk.Button) and widget.get_label() == "Save")
    save.emit("clicked")
    assert ui.get_visible_dialog() is dialog
    change.assert_not_called()
    rows["New Password"].set_text("test-only-password")
    rows["Confirm New Password"].set_text("wrong-confirmation")
    save.emit("clicked")
    assert ui.get_visible_dialog() is dialog
    assert rows["New Password"].get_text() == "test-only-password"
    change.assert_not_called()
    rows["Confirm New Password"].set_text("test-only-password")
    save.emit("clicked")
    [(*asked, finished)] = [call.args for call in change.call_args_list]
    assert asked == ["sunshine", "test-only-password", ("sunshine", "")]
    finished(True, "Changed")
    drain()
    assert ui.get_visible_dialog() is None


def test_diagnostic_address_does_not_force_a_wide_layout(ui):
    host = ui.host_view
    field = host.field_widgets["ipv6"]
    field["label"].set_text("abcd:" * 30)
    assert field["label"].measure(Gtk.Orientation.HORIZONTAL, -1).minimum < 30


def test_public_ip_diagnostics_are_lazy_and_do_not_overlap(ui, monkeypatch):
    host = ui.host_view
    import big_remote_play.ui.host_view as hv

    ipv4 = Mock(return_value="203.0.113.1")
    ipv6 = Mock(return_value="2001:db8::1")
    monkeypatch.setattr(NetworkDiscovery, "get_global_ipv4", ipv4)
    monkeypatch.setattr(NetworkDiscovery, "get_global_ipv6", ipv6)
    monkeypatch.setattr(hv.threading, "Thread", InlineThread)
    host.populate_summary_fields()
    ipv4.assert_not_called()
    host.diagnostics_expander.set_expanded(True)
    host.populate_summary_fields()
    ipv4.assert_called_once()
    ipv6.assert_called_once()
    drain()
    assert host.field_widgets["ipv6_global"]["real_value"] == "[2001:db8::1]"


def test_failed_reconnect_never_leaves_a_success_shortcut(ui, navigator, monkeypatch):
    import big_remote_play.ui.private_network_view as pnv

    monkeypatch.setattr(pnv, "_load_history", list)
    page = pnv.ConnectPage("tailscale", ui, navigator=navigator)
    page._return_to_game.set_visible(True)
    page._c_done(False)
    assert not page._return_to_game.get_visible()


def test_reused_network_page_updates_return_label_for_current_role(ui, monkeypatch):
    import big_remote_play.ui.private_network_view as pnv

    monkeypatch.setattr(pnv, "_load_history", list)
    ui._vpn_choice = "tailscale"
    for role, title in (("host", "Share"), ("guest", "Connect")):
        ui.navigate_to(role)
        ui.navigate_to("connect_private")
        page = ui.network_navigation.find_page("setup").get_child()
        assert page._return_to_game.get_first_child().get_subtitle() == title
        # Ready to play? leaves the person on that task.
        page.navigator.finish()
        drain()
        assert ui.current_page == role


@pytest.mark.parametrize("installed", [True, False])
def test_about_icon_resolves_for_installed_and_source_layouts(ui, monkeypatch, installed):
    from big_remote_play.app import BigRemotePlayApp

    theme = SimpleNamespace(has_icon=lambda name: installed and name == "br.com.biglinux.remoteplay")
    monkeypatch.setattr(Gtk.IconTheme, "get_for_display", lambda _display: theme)
    assert BigRemotePlayApp._application_icon_name() == ("br.com.biglinux.remoteplay" if installed else "big-remote-play")


def _walk_widgets(widget: Gtk.Widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from _walk_widgets(child)
        child = child.get_next_sibling()


def _view_stack_pages(stack: Adw.ViewStack) -> list[tuple[str, str, str]]:
    pages = stack.get_pages()
    result = []
    for index in range(pages.get_n_items()):
        page = pages.get_item(index)
        result.append((page.get_name(), page.get_title(), page.get_icon_name()))
    return result


def test_primary_switchers_have_titles_distinct_icons_and_native_tab_role(ui):
    ui._vpn_choice = "tailscale"
    stacks = {
        "host": ui.host_view.view_stack,
    }
    for stack in stacks.values():
        pages = _view_stack_pages(stack)
        assert all(name and title and icon for name, title, icon in pages)
        assert len({icon for _name, _title, icon in pages}) == len(pages)

    assert ui.header_view_switcher.get_accessible_role() == Gtk.AccessibleRole.TAB_LIST
    ui.navigate_to("host")
    assert ui.header_view_switcher.get_stack() is ui.host_view.view_stack


def test_header_switcher_moves_to_bottom_only_in_compact_mode(ui):
    ui.navigate_to("host")
    assert ui.header_title_stack.get_visible_child_name() == "switcher"
    assert not ui.compact_view_switcher.get_reveal()

    ui._on_compact_header_apply()
    assert ui.header_title_stack.get_visible_child_name() == "title"
    assert ui.compact_view_switcher.get_reveal()

    ui._on_compact_header_unapply()
    assert ui.header_title_stack.get_visible_child_name() == "switcher"
    assert not ui.compact_view_switcher.get_reveal()


def test_support_lists_are_rounded_and_discovery_empty_state_is_text_first(ui):
    ui.navigate_to("host")
    ui.host_view.view_stack.set_visible_child_name("support")
    groups = {widget.get_title(): widget for widget in _walk_widgets(ui.host_view) if isinstance(widget, Adw.PreferencesGroup) and widget.get_title()}
    for title in ("Server tools",):
        assert groups[title].has_css_class("brp-rounded-group")

    empty = ui.guest_view._build_discover_empty_state()
    image_sizes = [widget.get_pixel_size() for widget in _walk_widgets(empty) if isinstance(widget, Gtk.Image)]
    assert not any(size >= 40 for size in image_sizes)
    labels = [widget.get_label() for widget in _walk_widgets(empty) if isinstance(widget, Gtk.Label)]
    assert "No game PC found yet" in labels


def test_sunshine_web_panel_is_not_opened_while_the_server_is_stopped(ui, monkeypatch):
    host = ui.host_view
    opened = Mock()
    toasts = []
    monkeypatch.setattr("big_remote_play.ui.host_view.open_uri", opened)
    monkeypatch.setattr(HostView, "show_toast", lambda self, message: toasts.append(message))

    host.open_sunshine_config(None)
    opened.assert_not_called()
    assert toasts == ["Sunshine is not running."]

    monkeypatch.setattr(SunshineHost, "is_running", lambda self: True)
    host.open_sunshine_config(None)
    opened.assert_called_once()


# ── Game Window ─────────────────────────────────────────────────────────────


def _game(n: int, name: str, *, steam: str = ""):
    from big_remote_play.host import game_windows as gw

    raw = gw.RawWindow("kwin", f"{{{n:08d}-2222-3333-4444-555555555555}}", name, 4000 + n, app_id=f"steam_app_{n}", width=1280, height=720, decoration=(0, 30, 0, 0))
    return gw.GameWindow(window=raw, name=name, launch=gw.Launch(launcher="steam", steam_app_id=steam, proton=True, wine=True), is_game=True)


@pytest.fixture
def open_games(monkeypatch):
    """The games KWin reports as open; each refresh reads this list again."""
    from big_remote_play.host import game_windows as gw

    state = {"windows": [], "refreshes": 0}

    def refresh(backend, **kwargs):
        state["refreshes"] += 1
        return list(state["windows"])

    monkeypatch.setattr(gw, "capture_support", lambda *args, **kwargs: gw.CaptureSupport("kwin"))
    monkeypatch.setattr(gw, "refresh", refresh)
    return state


def _refreshed(host) -> None:
    host.refresh_game_windows()
    assert _wait_for(lambda: not host._game_window_busy)


def _choose(host, name: str) -> None:
    row = next(row for row in host._game_window_rows if row.get_title() == name)
    row.get_activatable_widget().set_active(True)


def test_game_window_is_a_source_and_needs_an_open_game_before_starting(ui, open_games):
    host = ui.host_view
    model = host.game_mode_row.get_model()
    assert [model.get_string(i) for i in range(model.get_n_items())] == ["Full Desktop", "Game Window", "Steam", "Lutris", "Custom App"]
    host._select_source("game_window")
    assert host.game_window_expander.get_visible()
    assert _wait_for(lambda: open_games["refreshes"] >= 1 and not host._game_window_busy)
    [empty] = host._game_window_rows
    assert empty.get_title() == "No game windows found"
    assert "Refresh" in empty.get_subtitle()
    # No valid source: sharing cannot start, and nothing falls back to the desktop.
    assert not host.overview_start_button.get_sensitive()
    with pytest.raises(ValueError):
        host._collect_hosting_config()
    assert "stay on this computer" in host.game_group.get_description()


def test_every_source_has_an_icon_and_stays_selectable(ui):
    from big_remote_play.ui.host_view import _SOURCE_ICONS, _SOURCE_KEYS

    host = ui.host_view
    display = Gdk.Display.get_default()
    theme = Gtk.IconTheme.get_for_display(display)
    assert host.game_mode_row.get_list_factory() is not None  # the list shows icon and name
    seen = set()
    for index, key in enumerate(_SOURCE_KEYS):
        host.game_mode_row.set_selected(index)
        drain()
        assert host._source() == key
        icon = _SOURCE_ICONS[key]
        assert theme.has_icon(icon), icon
        assert host.game_mode_row._brp_prefix_icon.get_icon_name() == icon
        seen.add(icon)
    assert len(seen) == len(_SOURCE_KEYS)  # five distinct icons
    host.game_mode_row.set_selected(0)
    assert host._source() == "desktop"


def test_image_and_capture_card_follows_the_settings(ui, monkeypatch):
    host = ui.host_view
    card = host.quality_card
    assert card.get_accessible_role() == Gtk.AccessibleRole.GROUP
    host.auto_quality_row.set_active(True)
    host.bandwidth_row.set_value(0)
    host.codecs_row.set_active(True)
    host._sync_quality_controls()
    assert host.quality_fact("limit") == "No limit"
    assert host.quality_fact("compression") == "HEVC or AV1 when supported"
    host.bandwidth_row.set_value(40)
    host.auto_quality_row.set_active(False)
    host.codecs_row.set_active(False)
    host._sync_quality_controls()
    assert host.quality_fact("limit") == "40 Mbps"
    assert host.quality_fact("compression") == "H.264 only"
    assert host.quality_fact("encoding") == "Automatic"  # the graphics card choice of the sheet
    assert host.quality_fact("priority") == host._choice_text(host.optimization_row)  # shown for a manual choice
    host.auto_quality_row.set_active(True)
    host._sync_quality_controls()
    assert host.quality_fact("priority") == ""  # Automatic always balances: not repeated
    host.auto_quality_row.set_active(False)
    # Game Window has its own screen (the game list itself is not needed here).
    monkeypatch.setattr(host, "_source", lambda: "game_window")
    host._sync_quality_controls()
    assert host.quality_fact("screen") == "Only the game window"
    monkeypatch.setattr(host, "_source", lambda: "desktop")
    host._sync_quality_controls()
    assert host.quality_fact("screen") == "Automatic"
    # Configured values only: the card never claims a measured frame rate or latency.
    for key in host._QUALITY_FACTS:
        assert not any(word in host.quality_fact(key) for word in ("FPS", "ms", "Current"))
    host.quality_configure_button.emit("clicked")
    drain()
    assert ui.get_visible_dialog() is host.quality_sheet


def test_refresh_adds_new_games_drops_closed_ones_and_keeps_the_choice(ui, open_games):
    host = ui.host_view
    host._select_source("game_window")
    open_games["windows"] = [_game(1, "Alpha"), _game(2, "Beta")]
    _refreshed(host)
    _choose(host, "Beta")
    assert host._selected_game_window().name == "Beta"
    assert host.overview_start_button.get_sensitive()
    assert host.game_window_expander.get_subtitle() == "Beta"

    open_games["windows"] = [_game(3, "Gamma"), _game(2, "Beta")]
    _refreshed(host)
    assert [row.get_title() for row in host._game_window_rows] == ["Gamma", "Beta"]
    assert host._selected_game_window().name == "Beta"

    open_games["windows"] = [_game(3, "Gamma")]
    _refreshed(host)
    assert host._selected_game_window() is None
    assert not host.overview_start_button.get_sensitive()
    assert host.game_window_expander.get_subtitle() == "Choose the game to share"


def test_refresh_button_has_a_name_and_never_blocks_the_window(ui, open_games):
    host = ui.host_view
    button = host.game_window_refresh_button
    assert button.get_tooltip_text() == "Refresh"
    host._select_source("game_window")
    assert _wait_for(lambda: not host._game_window_busy)
    host.refresh_game_windows()
    # The list is read by a worker; the GTK thread returns at once.
    assert host._game_window_busy
    assert _wait_for(lambda: not host._game_window_busy)
    assert button.get_sensitive()


def test_restarted_game_is_found_again_only_by_its_saved_identity(ui, open_games):
    host = ui.host_view
    host._select_source("game_window")
    open_games["windows"] = [_game(1, "Alpha", steam="42")]
    _refreshed(host)
    _choose(host, "Alpha")
    host.save_host_settings()
    saved = host.config.get("host")
    assert saved["source"] == "game_window" and saved["game_window_identity"] == "steam:42"
    assert "{" not in json.dumps(saved.get("game_window_identity"))  # no window id is stored

    # A new window of the same Steam game is chosen again; an unknown one is not.
    open_games["windows"] = [_game(7, "Alpha", steam="42")]
    _refreshed(host)
    assert host._selected_game_window().window.handle.startswith("{00000007")
    open_games["windows"] = [_game(8, "Other")]
    _refreshed(host)
    assert host._selected_game_window() is None


def test_old_saved_positions_keep_their_source(ui):
    host = ui.host_view
    for position, key in ((0, "desktop"), (1, "steam"), (2, "lutris"), (3, "custom")):
        host.config.set("host", {"mode_idx": position})
        host.load_settings()
        assert host._source() == key


def test_game_window_shares_only_its_private_screen(ui, open_games, monkeypatch):
    from big_remote_play.host import window_capture

    host = ui.host_view
    host._select_source("game_window")
    open_games["windows"] = [_game(1, "Alpha")]
    _refreshed(host)
    _choose(host, "Alpha")
    cfg = host._collect_hosting_config()
    sunshine = cfg["sunshine_config"]
    assert sunshine["capture"] == "kwin" and sunshine["output_name"] is None
    assert cfg["game_window"]["spec"].handle == _game(1, "Alpha").window.handle

    started = window_capture.Started(4321, "brp-game-0123456789ab", "/dev/dri/renderD129", 1280, 720)
    monkeypatch.setattr(window_capture, "start_helper", lambda spec, **_options: (started, None))
    configured, starts = [], []
    monkeypatch.setattr(NetworkDiscovery, "start_pin_listener", lambda *a: lambda: None)
    monkeypatch.setattr(host.sunshine, "ensure_desktop_app", lambda: True)
    monkeypatch.setattr(host.sunshine, "configure", lambda values: configured.append(dict(values)) or True)
    monkeypatch.setattr(host.sunshine, "start", lambda **kwargs: starts.append(kwargs) or (True, None))
    monkeypatch.setattr(GLib, "idle_add", lambda *a, **kw: 0)
    host._run_start_hosting(cfg)
    assert starts == [{"wayland_display": "brp-game-0123456789ab"}]
    assert configured[0]["capture"] == "kwin" and configured[0]["adapter_name"] == "/dev/dri/renderD129"


def test_unconfirmed_game_window_never_starts_the_server(ui, open_games, monkeypatch):
    from big_remote_play.host import window_capture

    host = ui.host_view
    host._select_source("game_window")
    open_games["windows"] = [_game(1, "Alpha")]
    _refreshed(host)
    _choose(host, "Alpha")
    cfg = host._collect_hosting_config()

    def refuse(spec, **_options):
        raise window_capture.CaptureError("portal-cancelled")

    errors, starts = [], []
    monkeypatch.setattr(window_capture, "start_helper", refuse)
    monkeypatch.setattr(NetworkDiscovery, "start_pin_listener", lambda *a: lambda: None)
    monkeypatch.setattr(host.sunshine, "ensure_desktop_app", lambda: True)
    monkeypatch.setattr(host.sunshine, "start", lambda **kwargs: starts.append(kwargs) or (True, None))
    monkeypatch.setattr(GLib, "idle_add", lambda callback, *args: errors.append(args) if callback == host._on_hosting_error else 0)
    host._run_start_hosting(cfg)
    assert starts == []
    assert errors == [("The game window was not confirmed, so sharing did not start.",)]


def test_closed_game_stops_sharing_and_never_falls_back_to_the_desktop(ui, monkeypatch):
    from big_remote_play.host import window_capture

    host = ui.host_view
    host.is_hosting = True
    host._game_window_session = {"name": "Alpha"}
    monkeypatch.setattr(window_capture, "read_state", lambda path=None: {"state": "ended", "reason": "window-closed", "pid": 1})
    stops, starts, dialogs = [], [], []
    monkeypatch.setattr(host, "stop_hosting", lambda *a: stops.append(True))
    monkeypatch.setattr(host, "start_hosting", lambda *a: starts.append(True))
    monkeypatch.setattr(host, "show_error_dialog", lambda title, message: dialogs.append((title, message)))
    assert host._check_capture() is False
    assert stops == [True] and starts == []
    assert dialogs[0][0] == "The game window closed"
    monkeypatch.setattr(host, "show_toast", lambda _message: None)
    host._on_hosting_stopped(True)
    assert not host.is_hosting and host._game_window_session is None


def test_game_window_session_is_described_by_the_game(ui):
    host = ui.host_view
    host._game_window_session = {"name": "Alpha"}
    assert host._describe_session().startswith("Game Window: Alpha")
    host._game_window_session = None


def test_a_share_that_ended_while_the_window_was_closed_is_explained_once(ui, monkeypatch):
    import time as clock

    from big_remote_play.host import window_capture

    host = ui.host_view
    dialogs = []
    monkeypatch.setattr(host, "show_error_dialog", lambda title, message: dialogs.append(title))
    monkeypatch.setattr(window_capture, "stop_helper", lambda state=None: None)
    window_capture.write_state({"version": 1, "state": "ended", "reason": "window-closed", "pid": 1, "ended_at": clock.time()})
    host._recover_game_window_capture()
    assert _wait_for(lambda: dialogs, timeout=3)
    assert dialogs == ["The game window closed"]
    assert window_capture.read_state() is None
    host._recover_game_window_capture()
    drain()
    assert dialogs == ["The game window closed"]


def test_game_window_sends_only_the_games_sound_unless_turned_off(ui, open_games):
    host = ui.host_view
    host._select_source("game_window")
    open_games["windows"] = [_game(1, "Alpha", steam="42")]
    _refreshed(host)
    _choose(host, "Alpha")
    assert host.audio_game_only_row.get_active()  # the default
    audio = host._collect_hosting_config()["game_window"]["audio"]
    assert audio["pid"] == 4001 and "Alpha" in audio["names"]
    host.audio_game_only_row.set_active(False)
    assert "audio" not in host._collect_hosting_config()["game_window"]
    host.audio_game_only_row.set_active(True)
    host._select_source("desktop")
    assert host._collect_hosting_config()["game_window"] is None  # Full Desktop sends everything


def test_share_opens_while_sunshine_is_already_running(ui, monkeypatch):
    """Reopening the app during a share: the page is built in the sharing state.

    The audio row of Preferences used to update Overview's row before it
    existed; the exception left the application running without a window.
    """
    monkeypatch.setattr(SunshineHost, "is_running", lambda self: True)
    host = HostView()
    try:
        assert host.is_hosting
        assert host.session_audio_row.get_subtitle()
        assert host.audio_stream_row.get_subtitle()
    finally:
        host.is_hosting = False
        host.cleanup()
