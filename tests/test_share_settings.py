"""Share → Preferences: what is chosen is what is saved, shown again and reset."""

from __future__ import annotations

import shlex

import pytest

pytest.importorskip("gi")

from gi.repository import Gio, Gtk

from big_remote_play import paths
from big_remote_play.ui import host_view, sunshine_preferences
from big_remote_play.utils import sunshine_conf
from test_performance_monitor import wait
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture


@pytest.fixture
def host(ui, monkeypatch, tmp_path):
    view = ui.host_view
    monkeypatch.setattr(paths, "SUNSHINE_CONFIG_DIR", tmp_path / "sunshine")
    view.told = []
    monkeypatch.setattr(view, "show_toast", view.told.append)
    return view


def saved(host) -> dict:
    host.save_host_settings()
    host.config.load()
    return host.config.get("host", {})


def test_the_router_switch_is_shown_as_it_was_left(host):
    host.upnp_row.set_active(True)
    assert saved(host)["upnp"] is True
    host.load_settings()
    assert host.upnp_row.get_active()


def test_a_reset_brings_back_every_default(host):
    host.auto_quality_row.set_active(False)
    for row in (host.webui_anyone_row, host.ipv6_row, host.wifi_row, host.upnp_row, host.audio_microphone_row):
        row.set_active(True)
    host.codecs_row.set_active(False)
    host.bandwidth_row.set_value(35)
    host.optimization_row.set_selected(2)
    assert saved(host)["bandwidth_mbps"] == 35
    host.config.set("pointer_capture", "portal")
    host.reset_to_defaults()
    host.save_host_settings()
    host.load_settings()
    assert not any(row.get_active() for row in (host.webui_anyone_row, host.ipv6_row, host.wifi_row, host.upnp_row, host.audio_microphone_row))
    assert host.codecs_row.get_active() and host.auto_quality_row.get_active()
    assert (host.bandwidth_row.get_value(), host.optimization_row.get_selected()) == (0, 1)
    assert not host.config.get("pointer_capture")


def test_settings_that_cannot_be_reset_are_left_and_told(host, monkeypatch):
    host.upnp_row.set_active(True)
    before = dict(saved(host))
    monkeypatch.setattr(sunshine_preferences.sunshine_conf, "update", _full_disk)
    host.reset_to_defaults()
    assert host.upnp_row.get_active() and host.config.get("host", {}) == before
    assert len(host.told) == 1


def test_a_reset_that_was_not_stored_does_not_say_it_was(host, monkeypatch):
    monkeypatch.setattr(host.config, "save", lambda: False)
    host.reset_to_defaults()
    assert "Settings Restored" not in host.told and any("Could not save" in text for text in host.told)


def test_the_choices_locked_while_sharing_cannot_be_reset(host, monkeypatch):
    monkeypatch.setattr(host.perf_monitor, "start_monitoring", lambda: None)
    for sharing in (True, False):
        host.is_hosting = sharing
        host.sync_ui_state()
        assert host.reset_group.get_sensitive() is host.game_mode_row.get_sensitive() is not sharing
    host._set_sharing_transition("starting")  # they were read when it began
    assert not host.reset_group.get_sensitive() and not host.game_mode_row.get_sensitive()
    host.sharing_transition = None
    host.sync_ui_state()
    assert host.reset_group.get_sensitive()


def _full_disk(*_args):
    raise OSError(28, "No space left on device")


def test_a_choice_sunshine_did_not_get_is_told(host, monkeypatch):
    monkeypatch.setattr(sunshine_preferences.sunshine_conf, "update", _full_disk)
    host.save_host_settings()
    assert len(host.told) == 1


def game(name: str) -> dict:
    return {"name": name, "id": name.lower(), "key": f"lutris:{name.lower()}", "cmd": f"lutris lutris:rungame/{name.lower()}"}


def show_games(host, monkeypatch, *names: str) -> None:
    """Open Share again with these games installed."""
    games = [game(name) for name in names]
    monkeypatch.setattr(host.game_detector, "detect_lutris", lambda: games)
    host.detected_games.clear()
    host.load_settings()
    assert wait(lambda: host.detected_games.get("Lutris") == games)


@pytest.fixture
def lutris(host, monkeypatch):
    host._select_source("lutris")
    host.save_host_settings()
    show_games(host, monkeypatch, "Beta", "Gamma")
    assert host._resolve_game_launch_info() is None  # never a game nobody chose
    host.game_list_row.set_selected(1)
    assert saved(host)["game_key"] == "lutris:beta"
    return host


def test_the_chosen_game_is_found_after_the_list_changes(lutris, monkeypatch):
    show_games(lutris, monkeypatch, "Alpha", "Beta", "Gamma")
    assert lutris._resolve_game_launch_info()["name"] == "Beta"


def test_a_search_that_fails_keeps_the_games_found_before(lutris, monkeypatch):
    searches = []

    def broken():
        searches.append(1)
        raise OSError("locked")

    monkeypatch.setattr(lutris.game_detector, "detect_lutris", broken)
    lutris.populate_game_list("Lutris")
    assert not wait(lambda: lutris._resolve_game_launch_info() is None, 0.3)
    assert searches and lutris._resolve_game_launch_info()["name"] == "Beta"
    assert "could not be read" not in lutris.game_list_row.get_model().get_string(0)


def test_a_graphics_card_that_is_gone_is_not_counted_as_an_encoder(host, monkeypatch):
    seen = []
    monkeypatch.setattr("big_remote_play.host.health_checks.gather_facts", lambda **facts: seen.append(facts["encoders"]))
    host.available_gpus = [{"label": "Automatic", "encoder": "auto", "adapter": "auto"}, {"label": "VAAPI", "encoder": "vaapi", "adapter": "/dev/dri/renderD128"}]
    host._select_saved_gpu({"gpu_encoder": "nvenc", "gpu_adapter": "auto"})
    host._support_facts_job()()
    assert seen == [("VAAPI",)]


def test_a_removed_game_is_not_replaced_and_comes_back(lutris, monkeypatch):
    show_games(lutris, monkeypatch, "Gamma")
    assert lutris._resolve_game_launch_info() is None
    show_games(lutris, monkeypatch)
    assert lutris._resolve_game_launch_info() is None and saved(lutris)["game_key"] == "lutris:beta"
    show_games(lutris, monkeypatch, "Alpha", "Beta")
    assert lutris._resolve_game_launch_info()["name"] == "Beta"


def test_a_game_saved_by_its_position_is_kept(lutris, monkeypatch):
    settings = saved(lutris)
    del settings["game_key"]
    lutris.config.set("host", settings | {"game_list_idx": 1})
    show_games(lutris, monkeypatch, "Alpha", "Beta")
    assert lutris._resolve_game_launch_info()["name"] == "Beta"
    settings = saved(lutris)
    assert settings["game_key"] == "lutris:beta" and "game_list_idx" not in settings


def test_a_position_saved_for_one_source_never_chooses_from_another(host, monkeypatch):
    settings = saved(host)
    settings.pop("game_key")
    host.config.set("host", settings | {"source": "steam", "game_list_idx": 1})
    monkeypatch.setattr(host.game_detector, "detect_steam", list)
    monkeypatch.setattr(host.game_detector, "detect_lutris", lambda: [game("Alpha"), game("Beta")])
    host.load_settings()
    assert wait(lambda: host.detected_games.get("Steam") == [])
    host._select_source("lutris")
    assert wait(lambda: host.detected_games.get("Lutris"))
    assert host._resolve_game_launch_info() is None and saved(host)["game_key"] == ""


def test_the_choice_can_be_taken_back(lutris, monkeypatch):
    lutris.config.set("host", saved(lutris) | {"game_key": ""})
    show_games(lutris, monkeypatch, "Beta")
    lutris.game_list_row.set_selected(1)
    lutris.game_list_row.set_selected(0)
    assert lutris._resolve_game_launch_info() is None and saved(lutris)["game_key"] == ""


def test_a_library_that_cannot_be_read_is_not_checked_for_ever(host, monkeypatch):
    monkeypatch.setattr(host.game_detector, "detect_lutris", lambda: 1 / 0)
    host._select_source("lutris")
    assert wait(lambda: "could not be read" in host.game_list_row.get_model().get_string(0))
    assert host._resolve_game_launch_info() is None


def test_choosing_a_source_looks_for_its_games_once(ui, host, monkeypatch):
    ui.content_stack.set_visible_child_name("host")
    assert wait(host.game_mode_row.get_mapped)
    looked = []
    for name in ("steam", "lutris"):
        monkeypatch.setattr(host.game_detector, f"detect_{name}", lambda name=name: looked.append(name) or [])
        host._select_source(name)
        wait(lambda: False, 0.3)
    assert looked == ["steam", "lutris"]


def test_a_game_installed_meanwhile_is_listed(ui, lutris, monkeypatch):
    ui.present()
    ui.content_stack.set_visible_child_name("host")
    lutris.view_stack.set_visible_child_name("config")
    assert wait(lambda: lutris.view_stack.get_mapped() and not lutris.platform_games_expander.get_mapped())
    monkeypatch.setattr(lutris.game_detector, "detect_lutris", lambda: [game("Alpha"), game("Beta")])
    lutris.view_stack.set_visible_child_name("overview")
    assert wait(lambda: lutris.game_list_row.get_model().get_string(0) == "Alpha")
    assert lutris._resolve_game_launch_info()["name"] == "Beta"


def show_cards(host, *encoders: str) -> None:
    host.available_gpus = [{"label": encoder, "encoder": encoder, "adapter": "auto"} for encoder in encoders]
    host.gpu_row.set_model(Gtk.StringList.new(list(encoders)))


def test_the_graphics_card_is_saved_by_name(host):
    host.auto_quality_row.set_active(False)
    show_cards(host, "software", "auto")
    host.gpu_row.set_selected(0)
    assert saved(host)["gpu_encoder"] == "software"
    show_cards(host, "nvenc", "software", "auto")  # one more card than when it was saved
    host.load_settings()
    assert host._build_sunshine_config()["encoder"] == "software"


def test_a_graphics_card_that_is_gone_is_said_and_kept(host):
    host.auto_quality_row.set_active(False)
    host.config.set("host", saved(host) | {"gpu_encoder": "vaapi", "gpu_adapter": "/dev/dri/renderD201"})
    host.load_settings()
    host.load_settings()
    assert "renderD201" in host.gpu_row.get_selected_item().get_string()
    assert [gpu["adapter"] for gpu in host.available_gpus].count("/dev/dri/renderD201") == 1
    config = host._build_sunshine_config()
    assert (config["encoder"], config["adapter_name"]) == ("vaapi", "/dev/dri/renderD201")


def test_a_graphics_card_saved_by_position_is_kept(host):
    host.auto_quality_row.set_active(False)
    settings = saved(host)
    del settings["gpu_encoder"]
    show_cards(host, "nvenc", "software", "auto")
    host.config.set("host", settings | {"gpu_idx": 1})
    host.load_settings()
    assert saved(host)["gpu_encoder"] == "software"


def test_sunshine_keeps_its_own_port_forwarding_off(host):
    host.upnp_row.set_active(True)
    host.save_host_settings()
    assert sunshine_conf.values(sunshine_conf.read(paths.SUNSHINE_CONFIG_DIR / "sunshine.conf"))["upnp"] == "disabled"


def test_a_program_in_a_folder_with_a_space_is_one_word_of_the_command(ui, monkeypatch):
    host = ui.host_view
    program = "/games/My Games/run.sh"
    monkeypatch.setattr(host_view.Gtk.FileDialog, "open", lambda dialog, _parent, _cancellable, chosen: chosen(dialog, None))
    monkeypatch.setattr(host_view.Gtk.FileDialog, "open_finish", lambda _dialog, _result: Gio.File.new_for_path(program))
    host.choose_custom_program()
    assert shlex.split(host.custom_cmd_entry.get_text()) == [program]
