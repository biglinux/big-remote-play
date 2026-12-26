"""Advanced server settings: what the page shows, saves and does, with real widgets and no Sunshine."""

from __future__ import annotations

import gc
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from big_remote_play import paths
from big_remote_play.host.sunshine_manager import SunshineHost
from big_remote_play.ui import sunshine_preferences
from big_remote_play.ui.components import show_split_content
from big_remote_play.ui.sunshine_preferences import SunshineSettings
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture

# The options that apply on Linux among those Sunshine 2026.914 reads (src/config.cpp, apply_config).
SUNSHINE_OPTIONS = frozenset(
    [
        "adapter_name",
        "address_family",
        "always_send_scancodes",
        "amd_coder",
        "amd_enforce_hrd",
        "amd_max_au_size",
        "amd_preanalysis",
        "amd_quality",
        "amd_rc",
        "amd_usage",
        "amd_vbaq",
        "audio_sink",
        "av1_mode",
        "back_button_timeout",
        "bind_address",
        "capture",
        "cert",
        "controller",
        "credentials_file",
        "csrf_allowed_origins",
        "ds4_back_as_touchpad_click",
        "encoder",
        "external_ip",
        "fec_percentage",
        "file_apps",
        "file_state",
        "gamepad",
        "global_prep_cmd",
        "hevc_mode",
        "high_resolution_scrolling",
        "keybindings",
        "keyboard",
        "key_repeat_delay",
        "key_repeat_frequency",
        "key_rightalt_to_key_win",
        "lan_encryption_mode",
        "locale",
        "log_path",
        "max_bitrate",
        "minimum_fps_target",
        "min_log_level",
        "min_threads",
        "motion_as_ds4",
        "mouse",
        "native_pen_touch",
        "notify_pre_releases",
        "nvenc_h264_cavlc",
        "nvenc_preset",
        "nvenc_spatial_aq",
        "nvenc_split_encode",
        "nvenc_twopass",
        "nvenc_vbv_increase",
        "origin_web_ui_allowed",
        "output_name",
        "packetsize",
        "ping_timeout",
        "pkey",
        "port",
        "qp",
        "qsv_coder",
        "qsv_preset",
        "qsv_slow_hevc",
        "stream_audio",
        "sunshine_name",
        "sw_preset",
        "sw_tune",
        "system_tray",
        "touchpad_as_ds4",
        "upnp",
        "vaapi_blbrc",
        "vaapi_quality",
        "vaapi_rc",
        "vaapi_strict_rc_buffer",
        "virtualhid_randomize_mac",
        "virtual_sink",
        "vk_rc_mode",
        "vk_tune",
        "wan_encryption_mode",
    ]
)

pytestmark = pytest.mark.skipif(Gdk.Display.get_default() is None, reason="needs a display (gui-run, xvfb-run)")


@pytest.fixture
def conf(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(paths, "SUNSHINE_CONFIG_DIR", tmp_path / "sunshine")
    (tmp_path / "sunshine").mkdir()
    return tmp_path / "sunshine" / "sunshine.conf"


def widgets(root: Gtk.Widget, kind: type) -> Iterator[Gtk.Widget]:
    if isinstance(root, kind):
        yield root
    child = root.get_first_child()
    while child is not None:
        yield from widgets(child, kind)
        child = child.get_next_sibling()


def wait_for(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 15
    while not condition():
        assert time.monotonic() < deadline
        if not GLib.MainContext.default().iteration(False):
            time.sleep(0.005)


def wait_for_freed(*references: Callable[[], object]) -> None:
    def freed() -> bool:
        if GLib.MainContext.default().pending():
            return False  # collecting is slow: only once everything else is done
        gc.collect()
        return not any(reference() for reference in references)

    wait_for(freed)


@pytest.mark.parametrize("value, shown", [("nl", "nl"), ("pt_BR", "pt_BR"), (None, "en")])
def test_a_saved_choice_is_shown_even_when_it_is_not_listed(conf, value, shown):
    if value:
        conf.write_text(f"locale = {value}\n")
    settings = SunshineSettings()
    row = settings.create_option_row(next(option for option in settings.get_general_options() if option[0] == "locale"))
    assert row.get_selected_item().get_string() == shown
    row.set_selected(row.get_selected() - 1)
    assert conf.read_text() == f"locale = {row.get_selected_item().get_string()}\n"


@pytest.mark.parametrize("value, on", [("yes", True), ("on", True), ("1", True), ("no", False), ("disabled", False), ("enabled # x", False)])
def test_a_switch_shows_what_sunshine_reads(conf, value, on):
    conf.write_text(f"mouse = {value}\nlocale = \n")
    settings = SunshineSettings()
    rows = {option[0]: settings.create_option_row(option) for option in [*settings.get_input_options(), *settings.get_general_options()] if option[0] in ("mouse", "locale")}
    assert rows["mouse"].get_active() == on
    assert rows["locale"].get_selected_item().get_string() == "en"  # blank: Sunshine's default


def test_every_offered_option_is_one_sunshine_reads(conf, monkeypatch):
    offered = []
    settings = SunshineSettings()
    monkeypatch.setattr(settings, "_add_options", lambda _group, options: offered.extend(option[0] for option in options))
    for _title, _icon, _description, fill in settings._categories():
        fill(Adw.PreferencesGroup())
    assert len(offered) > 30
    assert set(offered) <= SUNSHINE_OPTIONS


def test_a_start_writes_only_options_sunshine_reads(ui):
    assert ui.host_view._build_sunshine_config().keys() - {"brp_stream_display"} <= SUNSHINE_OPTIONS


def test_choices_under_older_names_are_shown(conf):
    conf.write_text("ds5_inputtino_randomize_mac = disabled\nqsv_preset = slowest\n")
    settings = SunshineSettings()
    rows = {option[0]: settings.create_option_row(option) for option in [*settings.get_input_options(), *settings.get_qsv_options()]}
    assert not rows["virtualhid_randomize_mac"].get_active()
    assert rows["qsv_preset"].get_selected_item().get_string() == "veryslow"


def test_a_number_sunshine_does_not_limit_is_not_reset(conf):
    conf.write_text("ping_timeout = 200000\n")
    settings = SunshineSettings()
    row = settings.create_option_row(next(option for option in settings.get_network_options() if option[0] == "ping_timeout"))
    assert row.get_value() == 100000


def test_the_slowest_quicksync_preset_has_sunshines_name(conf):
    settings = SunshineSettings()
    row = settings.create_option_row(next(option for option in settings.get_qsv_options() if option[0] == "qsv_preset"))
    row.set_selected(row.get_model().get_n_items() - 1)
    assert conf.read_text() == "qsv_preset = veryslow\n"


@pytest.mark.parametrize("saved, shown", [("400", 400), ("500", 0), ("-5", 0), ("nan", 0), ("many", 0)])
def test_a_number_sunshine_ignores_is_neither_shown_nor_offered(conf, saved, shown):
    conf.write_text(f"nvenc_vbv_increase = {saved}\n")
    settings = SunshineSettings()
    row = settings.create_option_row(next(option for option in settings.get_nvenc_options() if option[0] == "nvenc_vbv_increase"))
    assert row.get_value() == shown
    assert row.get_adjustment().get_upper() == 400
    assert conf.read_text() == f"nvenc_vbv_increase = {saved}\n"


def test_config_files_are_the_ones_sunshine_uses(conf, monkeypatch):
    opened = []
    monkeypatch.setattr("big_remote_play.utils.uri.open_uri", lambda widget, uri: opened.append((widget, uri)))
    conf.write_text("file_apps = games/mine.json\n")
    apps = conf.parent / "games" / "mine.json"
    key = conf.parent / "credentials" / "cakey.pem"
    for file in (apps, key):
        file.parent.mkdir()
        file.touch()
    group = Adw.PreferencesGroup()
    SunshineSettings().setup_config_files_tab(group)
    rows = {row.get_subtitle(): row for row in widgets(group, Adw.ActionRow)}
    assert {str(apps), str(key), str(conf)} <= rows.keys()
    assert not any(row.has_css_class("error") for row in rows.values())

    buttons = {path: next(widgets(row, Gtk.Button)) for path, row in rows.items()}
    buttons[str(apps)].emit("clicked")
    assert opened == [(buttons[str(apps)], apps.as_uri())]
    missing = next(button for path, button in buttons.items() if str(conf.parent / "sunshine.log") in path)
    assert not missing.get_sensitive()


@pytest.fixture
def page(conf):
    """The sheet in a window, as the person opens it, and a way to find a row and the messages."""
    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
    conf.write_text("external_ip = 203.0.113.7\nkeyboard = disabled\n")
    window = Adw.Window(content=Gtk.Box())
    window.present()
    dialog = SunshineSettings().build_dialog()
    dialog.present(window)
    yield SimpleNamespace(
        row=lambda title: next(row for row in widgets(dialog, Adw.PreferencesRow) if row.get_title() == title),
        messages=lambda: [toast.get_custom_title().get_label() for toast in toasts],
        dialog=dialog,
    )
    dialog.force_close()
    window.destroy()


toasts: list[Adw.Toast] = []


@pytest.fixture(autouse=True)
def _recorded_toasts(monkeypatch):
    toasts.clear()
    monkeypatch.setattr(Adw.ToastOverlay, "add_toast", lambda _overlay, toast: toasts.append(toast))


def test_a_typed_address_is_saved_once_when_applied(page, conf):
    row = page.row("External IP")
    for text in ("2", "20", "203.0.113.9"):
        row.set_text(text)
    assert "203.0.113.7" in conf.read_text()
    row.emit("apply")
    assert "external_ip = 203.0.113.9" in conf.read_text()
    assert "203.0.113.7" in conf.with_name("sunshine.conf.previous").read_text()
    row.set_text("")
    row.emit("apply")
    assert "external_ip" not in conf.read_text()
    assert page.messages() == []


@pytest.mark.parametrize(
    "title, text, saved",
    [
        ("External IP", "not an address", False),
        ("Bind Address", "192.168.1.5:80", False),
        ("Bind Address", "::", True),
        ("Trusted Web UI Origins", "http://play.example", False),
        ("Trusted Web UI Origins", "https://play.example/admin", False),
        ("Trusted Web UI Origins", "https://a b", False),
        ("Trusted Web UI Origins", "https://play.example, https://[2001:db8::1]:47990", True),
    ],
)
def test_text_sunshine_cannot_use_is_not_saved(page, conf, title, text, saved):
    before = conf.read_text()
    row = page.row(title)
    row.set_text(text)
    row.emit("apply")
    assert (text in conf.read_text()) == saved
    assert row.has_css_class("error") == bool(page.messages()) == (not saved)
    if not saved:
        assert conf.read_text() == before and row.get_text() == text


def test_a_setting_that_cannot_be_saved_goes_back_and_says_so(page, conf):
    conf.write_bytes(b"keyboard = disabled\n\xff\n")
    switch, number, choice, text = (page.row(title) for title in ("Enable Keyboard Input", "Packet Size", "LAN Encryption", "External IP"))
    switch.set_active(True)
    number.set_value(1200)
    choice.set_selected(2)
    text.set_text("203.0.113.9")
    text.emit("apply")
    assert (switch.get_active(), number.get_value(), choice.get_selected(), text.get_text()) == (False, 0, 0, "203.0.113.7")
    assert len(page.messages()) == 4
    assert conf.read_bytes() == b"keyboard = disabled\n\xff\n"


def test_settings_that_could_not_be_read_are_not_offered_as_sunshines_defaults(conf):
    conf.write_bytes(b"keyboard = disabled\n\xff\n")
    settings = SunshineSettings()
    for title, _icon, description, fill in settings._categories():
        page = settings._build_page(description, fill)
        assert "could not be read" in " ".join(label.get_label() for label in widgets(page, Gtk.Label))
        rows = [row for row in widgets(page, Adw.ActionRow) if row.get_title() in ("Enable Keyboard Input", "Apply to Running Server", "Configuration file")]
        assert len(rows) == (title in ("Input", "Apply or reload", "Config Files"))
        assert all(row.is_sensitive() is (title == "Config Files") for row in rows)  # to see and repair the file


def open_category(page, category: str) -> None:
    row = next(row for row in widgets(page.dialog, Gtk.ListBoxRow) if getattr(row, "brp_category", "") == category)
    row.get_parent().select_row(row)


def test_sunshine_is_asked_for_its_version_off_the_main_thread(page, monkeypatch):
    asked = []

    def runtime(_self):
        asked.append(threading.current_thread())
        return False, "libboost missing"

    monkeypatch.setattr(sunshine_preferences.SystemCheck, "check_sunshine_runtime", runtime)
    assert asked == []
    open_category(page, "Apply or reload")
    row = page.row("Sunshine Runtime")
    wait_for(lambda: row.get_subtitle() == "libboost missing")
    assert row.has_css_class("error")
    assert len(asked) == 1 and asked[0] is not threading.main_thread()


@pytest.fixture
def server(monkeypatch):
    """A running Sunshine whose answers the test chooses."""
    state = SimpleNamespace(calls=[], playing=0, saves=True, restarts=True, config={})
    monkeypatch.setattr(sunshine_preferences.SystemCheck, "check_sunshine_runtime", lambda _self: (True, "ok"))
    monkeypatch.setattr(sunshine_preferences, "live_apply_blocked", lambda: None)
    monkeypatch.setattr(sunshine_preferences, "load_sunshine_credentials", lambda **_kwargs: ("person", "secret"))
    monkeypatch.setattr(SunshineHost, "is_running", lambda _self: True)
    monkeypatch.setattr(SunshineHost, "running_app_id", lambda _self: state.playing)
    monkeypatch.setattr(SunshineHost, "save_config", lambda _self, settings, auth=None: state.calls.append("save") or state.saves)
    monkeypatch.setattr(SunshineHost, "restart_via_api", lambda _self, auth=None: state.calls.append("restart") or state.restarts)
    monkeypatch.setattr(SunshineHost, "get_config", lambda _self, auth=None: state.config)
    return state


def press(page, title: str) -> Gtk.Button:
    button = next(widgets(page.row(title), Gtk.Button))
    button.emit("clicked")
    wait_for(button.get_sensitive)
    return button


@pytest.mark.parametrize("playing", [1, None])
def test_a_restart_while_a_device_may_be_playing_is_asked_first(page, server, monkeypatch, playing):
    asked = []
    monkeypatch.setattr(sunshine_preferences, "confirm", lambda _parent, _heading, _body, _label, on_confirm: asked.append(on_confirm))
    open_category(page, "Apply or reload")
    wait_for(page.row("Apply to Running Server").get_mapped)
    server.playing = playing
    button = press(page, "Apply to Running Server")
    assert server.calls == [] and len(asked) == 1
    asked[0]()
    wait_for(button.get_sensitive)
    assert server.calls == ["save", "restart"]


def test_the_answer_of_the_restart_is_told(page, server):
    press(page, "Apply to Running Server")
    server.restarts = False
    press(page, "Apply to Running Server")
    assert server.calls == ["save", "restart"] * 2
    assert len(set(page.messages())) == 2


def test_a_reload_that_was_not_saved_is_not_reported_as_done(page, server, conf):
    server.config = {"status": "true", "platform": "linux", "keyboard": "enabled"}
    press(page, "Reload from Running Server")
    assert "keyboard = enabled" in conf.read_text() and "platform" not in conf.read_text()
    conf.write_bytes(b"\xff\n")
    press(page, "Reload from Running Server")
    assert conf.read_bytes() == b"\xff\n"
    assert len(set(page.messages())) == 2


def test_the_chosen_value_is_shown_whole(page):
    open_category(page, "AMD AMF")
    row = page.row("AMF Usage")
    wait_for(lambda: row.get_mapped() and row.get_width())
    value = next(label for label in widgets(row, Gtk.Label) if label.get_label() == "Ultra-low latency" and label.get_mapped())
    assert not value.get_layout().is_ellipsized()


def test_a_closed_sheet_leaves_no_memory_behind(conf):
    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
    window = Adw.Window(content=Gtk.Box())
    window.present()
    opened = []
    for _attempt in range(3):
        settings = SunshineSettings()
        dialog = settings.build_dialog()
        opened += [weakref.ref(settings), dialog.weak_ref()]
        dialog.present(window)
        wait_for(dialog.get_mapped)
        dialog.force_close()
        del settings, dialog
    wait_for_freed(*opened)
    window.destroy()


def test_a_view_closed_while_changing_page_is_kept_until_it_is_written():
    split = Adw.NavigationSplitView(sidebar=Adw.NavigationPage.new(Gtk.Box(), "a"), content=Adw.NavigationPage.new(Gtk.Box(), "b"), collapsed=True)
    view = split.weak_ref()
    show_split_content(split)
    del split
    gc.collect()
    assert view() is not None
    wait_for_freed(view)


def test_a_refused_certificate_is_not_called_a_wrong_password(page, server, monkeypatch):
    server.saves = False
    press(page, "Apply to Running Server")
    press(page, "Reload from Running Server")
    monkeypatch.setattr(sunshine_preferences.SunshineHost, "refused_certificate", property(lambda _self: "b" * 64, lambda _self, _value: None), raising=False)
    press(page, "Apply to Running Server")
    press(page, "Reload from Running Server")
    said = page.messages()
    assert said[2] == said[3] and said[2] not in said[:2]
