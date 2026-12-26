"""Share → Overview while sharing: what a reading that changed nothing leaves alone, and what it follows."""

from __future__ import annotations

import threading
from dataclasses import replace
from unittest.mock import Mock

import pytest

pytest.importorskip("gi")

from big_remote_play.host.sunshine_manager import PendingPairing
from big_remote_play.private_network import service as service_module
from big_remote_play.utils.audio import AudioStatus, CapturePlan
from big_remote_play.utils.connection_health import ConnectionInfo, Transport
from test_performance_monitor import wait
from test_private_network_ui import TS_CONNECTED, FakeService, texts
from test_ui_task_flows import _game, _refreshed, drain
from test_ui_task_flows import open_games as _open_games
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture
open_games = _open_games
TV = ConnectionInfo("Living Room TV", "192.0.2.7", Transport.LOCAL, started_at=5.0)


@pytest.fixture
def sharing(ui, monkeypatch):
    """The Share page while sharing, and the questions its readings asked."""
    host = ui.host_view
    asked = []
    monkeypatch.setattr(host.sunshine, "running_app_id", lambda: asked.append("app") or 0)
    monkeypatch.setattr(host.sunshine, "_api_is_reachable", lambda: asked.append("port") or True)
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda _auth=None: asked.append("who waits") or ([], 200))
    monkeypatch.setattr(host, "_get_sunshine_creds", lambda: ("admin", "secret"))
    monkeypatch.setattr(host, "_check_controllers", lambda: asked.append("controllers"))
    monkeypatch.setattr(host, "_deliver_notification", Mock())
    host.is_hosting = True
    host.asked = asked
    yield host
    host.is_hosting = False


def read(host, infos=()) -> None:
    host._show_connected_devices(list(infos))
    assert wait(lambda: not host._pair_busy_checking)


def test_quiet_readings_ask_less(sharing):
    for _reading in range(10):
        read(sharing)
    assert sharing.asked.count("who waits") <= 6
    assert sharing.asked.count("controllers") == 1
    assert "port" not in sharing.asked  # Sunshine answered another question already


def test_a_waiting_device_is_asked_about_at_every_reading(sharing, monkeypatch):
    monkeypatch.setattr(sharing.sunshine, "discard_abandoned_pairings", lambda _auth=None: 0)
    for waiting in ((None, 0), ([PendingPairing("aaaa1111", "TV", "192.0.2.1")], 200)):  # no answer, and somebody
        monkeypatch.setattr(sharing.sunshine, "pending_pairings", lambda _auth=None, answer=waiting: sharing.asked.append("who waits") or answer)
        for _reading in range(4):
            sharing.asked.clear()
            read(sharing)
            assert "who waits" in sharing.asked


def test_an_open_details_and_the_focus_survive_a_reading(ui, sharing):
    sharing.sync_ui_state()
    read(sharing, [TV])
    [card] = sharing._device_cards.values()
    assert card.details_button.grab_focus()
    read(sharing, [replace(TV, device_name="TV")])
    assert ui.get_focus().is_ancestor(card)
    assert card.name.get_label() == "TV"
    read(sharing)
    assert not sharing._device_cards


def test_an_older_reading_of_the_addresses_is_dropped(sharing):
    asked, answer = threading.Event(), threading.Event()

    class Slow(FakeService):
        def share_endpoints(self, statuses=None):
            if statuses is None:
                asked.set()
                answer.wait(5)
                statuses = [TS_CONNECTED]
            return super().share_endpoints(statuses)

    service_module.set_default_factory(lambda: Slow([]))
    sharing._refresh_internet_access()
    assert asked.wait(5)
    sharing.follow_private_networks([])
    answer.set()
    assert not wait(sharing.internet_access_group.get_visible, 0.3)


def test_private_addresses_follow_the_network(ui, sharing):
    service_module.set_default_factory(lambda: FakeService([TS_CONNECTED]))
    sharing.follow_private_networks([TS_CONNECTED])
    assert "100.64.0.1" in texts(sharing.internet_access_group)
    ready = sharing.overview_status_label.get_label()
    sharing.follow_private_networks([])
    assert not sharing.internet_access_group.get_visible()
    assert sharing.overview_status_label.get_label() != ready


def test_the_all_windows_switch_keeps_the_focus(ui, open_games):
    host = ui.host_view
    host._select_source("game_window")
    host.game_window_expander.set_expanded(True)
    ui.navigate_to("host")
    drain()
    open_games["windows"] = [_game(1, "Alpha")]
    _refreshed(host)
    [alpha] = host._game_window_rows
    assert host.game_window_all_row.grab_focus()
    focused = ui.get_focus()
    _refreshed(host)
    assert host._game_window_rows == [alpha]
    open_games["windows"] = [_game(1, "Alpha"), _game(2, "Beta")]
    _refreshed(host)
    assert len(host._game_window_rows) == 2 and ui.get_focus() is focused


def test_a_locked_switch_keeps_its_reason(ui, monkeypatch):
    host = ui.host_view
    monkeypatch.setattr(host, "_selected_audio_sink", lambda: "headset")
    host._sync_audio_controls()
    reason = host.audio_play_here_row.get_subtitle()
    host._apply_audio_status(AudioStatus(CapturePlan(None, None, "no-output")), host._audio_generation)
    assert host.audio_play_here_row.get_subtitle() == reason
