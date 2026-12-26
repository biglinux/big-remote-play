"""Who plays now: rows that stay, a worker that never holds the window, and Disconnect."""

from __future__ import annotations

import threading
import time

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk

from big_remote_play import paths
from big_remote_play.ui import performance_monitor as pm
from big_remote_play.utils.connection_health import ConnectionInfo, Health, Quality
from test_connection_history import draw
from test_ui_task_flows import ui as _ui_fixture
from test_ui_task_flows import wait

ui = _ui_fixture


def player(name, address, ms=None, started=1.0):
    return ConnectionInfo(name, address, health=Health(Quality.GOOD, ms) if ms is not None else Health(Quality.NO_RESPONSE), started_at=started)


class FakeSunshine:
    def __init__(self, *, closes=True, unpairs=True, unreadable=False):
        self.unreadable = unreadable
        self.closes, self.unpairs = closes, unpairs
        self.calls: list[object] = []

    def list_clients(self, auth=None):
        if self.unreadable:
            return None
        return [{"uuid": "AAA", "name": "TV"}, {"uuid": "BBB", "name": "Notebook"}]

    def unpair_client(self, uuid, auth=None):
        self.calls.append(("unpair", uuid))
        return self.unpairs

    def close_app(self, auth=None):
        self.calls.append("close")
        return self.closes


@pytest.fixture
def told():
    return []


@pytest.fixture
def monitor(ui, told):
    """A second monitor in the real window, without its worker."""
    widget = pm.PerformanceMonitor(sunshine=FakeSunshine(), notify=told.append, on_unpaired=lambda: told.append("refresh"))
    ui.set_content(widget)
    ui.present()
    yield widget
    widget.stop_monitoring()


def buttons(monitor):
    return [card.disconnect_button for card in monitor._cards.values()]


def test_an_update_keeps_the_focused_button(monitor) -> None:
    monitor.update_connections([player("TV", "192.0.2.1", 10), player("Notebook", "192.0.2.2", 20)])
    second = buttons(monitor)[1]
    assert second.grab_focus()

    monitor.update_connections([player("TV", "192.0.2.1", 11), player("Notebook", "192.0.2.2", 48)])
    assert buttons(monitor)[1] is second and monitor.get_root().get_focus() is second
    assert [card.latency.get_label() for card in monitor._cards.values()] == ["11 ms", "48 ms"]

    monitor.update_connections([player("Notebook", "192.0.2.2", 48)])
    assert buttons(monitor) == [second]


def test_each_disconnect_button_names_its_device(monitor) -> None:
    monitor.update_connections([player("TV", "192.0.2.1"), player("Notebook", "192.0.2.2")])
    names = [button.get_tooltip_text() for button in buttons(monitor)]
    assert "TV" in names[0] and "Notebook" in names[1]


def test_devices_with_one_name_keep_their_own_latency(monitor) -> None:
    monitor.update_connections([player("notebook", "192.0.2.1", 10), player("notebook", "192.0.2.2", 90)])
    assert monitor.chart._history[-1] == {"192.0.2.1": 10, "192.0.2.2": 90}
    assert monitor.metric_values["latency"].get_label() == "50 ms"


def test_the_title_names_no_device_while_nobody_plays(monitor) -> None:
    monitor.update_connections([])
    assert "Sunshine" not in monitor._title_label.get_label()
    monitor.update_connections([player("TV", "192.0.2.1")])
    assert "TV" in monitor._title_label.get_label()


def test_stopping_never_waits_for_a_ping(monitor, monkeypatch) -> None:
    measuring, finish = threading.Event(), threading.Event()

    def slow():
        measuring.set()
        finish.wait(5)
        return [player("Late", "192.0.2.9")]

    monkeypatch.setattr(monitor, "_measure", slow)
    monitor.start_monitoring()
    assert measuring.wait(3)

    started = time.monotonic()
    monitor.stop_monitoring()
    assert time.monotonic() - started < 0.5

    finish.set()
    assert not wait(lambda: monitor.connections, timeout=0.5)  # the late result is dropped


def test_a_restarted_monitor_shows_only_its_own_results(monitor, monkeypatch) -> None:
    monkeypatch.setattr(monitor, "_measure", lambda: [player("TV", "192.0.2.1")])
    monitor.start_monitoring()
    monitor.stop_monitoring()
    monitor.start_monitoring()
    assert wait(lambda: monitor.connections)
    assert len([thread for thread in threading.enumerate() if thread.name == "PerformanceMonitor-Worker"]) == 1


def test_one_worker_measures_at_a_time(monitor, monkeypatch) -> None:
    inside, most, finish = [], [], threading.Event()

    def measure():
        inside.append(1)
        most.append(len(inside))
        finish.wait(3)
        inside.pop()
        return []

    monkeypatch.setattr(monitor, "_measure", measure)
    monitor.start_monitoring()
    assert wait(lambda: most)
    monitor.stop_monitoring()
    monitor.start_monitoring()  # the first one is still in a ping
    assert not wait(lambda: len(most) > 1, timeout=1.5)
    finish.set()
    assert wait(lambda: len(most) > 1) and max(most) == 1


def test_a_new_share_is_read_with_a_new_tracker(monitor, monkeypatch) -> None:
    """The port may have changed since the last one."""
    seen = []
    monkeypatch.setattr(monitor, "_measure", lambda: seen.append(monitor._tracker) or [])
    monitor._tracker = old = object()
    monitor.start_monitoring()
    assert wait(lambda: seen) and old not in seen


def test_a_result_about_the_last_computer_is_dropped(monitor, monkeypatch) -> None:
    measuring, finish = threading.Event(), threading.Event()

    def slow():
        measuring.set()
        finish.wait(5)
        return [player("First", "192.0.2.1")]

    monkeypatch.setattr(monitor, "_measure", slow)
    monitor.set_peer("192.0.2.1", "First")
    monitor.start_monitoring()
    assert measuring.wait(3)
    monitor.set_peer("192.0.2.2", "Second")
    finish.set()
    assert not wait(lambda: monitor.connections, timeout=0.5)


def test_two_sessions_found_together_keep_a_row_each(monitor) -> None:
    monitor.update_connections([player("TV", "192.0.2.1", 10), player("TV", "192.0.2.1", 10)])
    assert len(buttons(monitor)) == 2
    monitor.update_connections([player("TV", "192.0.2.1", 10)])
    assert len(buttons(monitor)) == 1


@pytest.mark.parametrize("unpair, calls", [("", ["close"]), ("BBB", [("unpair", "BBB"), "close"])])
def test_disconnecting_unpairs_before_the_game_ends(monitor, told, unpair, calls) -> None:
    monitor._end_game(unpair)
    assert wait(lambda: not monitor._ending)
    assert monitor.sunshine.calls == calls
    assert told == (["refresh"] if unpair else [])


def test_a_failed_disconnection_is_told(monitor, told) -> None:
    for sunshine, unpair in ((FakeSunshine(closes=False), ""), (FakeSunshine(unpairs=False), "BBB"), (FakeSunshine(closes=False, unpairs=False), "BBB")):
        monitor.sunshine = sunshine
        monitor._end_game(unpair)
        assert wait(lambda: not monitor._ending)
    assert len(set(told)) == 3 and "refresh" not in told


def test_a_broken_disconnection_can_be_tried_again(monitor, told, monkeypatch) -> None:
    monkeypatch.setattr(monitor, "_sunshine_auth", lambda: 1 / 0)
    monitor._end_game()
    assert wait(lambda: told) and not monitor._ending


def test_the_game_is_ended_once(monitor) -> None:
    asked, go = [], threading.Event()
    monitor.sunshine.close_app = lambda auth=None: asked.append(1) or go.wait(3)
    monitor._end_game()
    monitor._end_game()
    assert wait(lambda: asked)
    go.set()
    assert wait(lambda: not monitor._ending) and len(asked) == 1


def test_the_dialog_says_when_the_pairings_could_not_be_read(monitor) -> None:
    monitor.sunshine = FakeSunshine(unreadable=True)
    monitor._prompt_disconnect("TV")
    dialog = monitor.get_root().get_visible_dialog()
    choice = dialog.get_extra_child().get_first_child()
    assert wait(lambda: not choice.get_sensitive()) and choice.get_subtitle()
    dialog.force_close()


def test_the_dialog_offers_each_pairing(monitor, monkeypatch) -> None:
    ended = []
    monkeypatch.setattr(monitor, "_end_game", ended.append)
    monitor._prompt_disconnect("TV")
    dialog = monitor.get_root().get_visible_dialog()
    choice = dialog.get_extra_child().get_first_child()
    assert wait(lambda: choice.get_model().get_n_items() == 3)
    assert wait(lambda: dialog.get_focus() is dialog.get_default_widget())  # Cancel, also where the window is narrow
    choice.set_selected(2)
    dialog.emit("response", "end")
    assert ended == ["BBB"]
    dialog.emit("response", "cancel")
    assert ended == ["BBB"]
    dialog.force_close()


@pytest.mark.parametrize("sheet", ["style.css", "gamer.css"])
def test_the_panel_fits_the_narrowest_window(ui, sheet) -> None:
    display = ui.get_display()
    provider = Gtk.CssProvider()
    provider.load_from_string("".join(paths.STYLE_CSS.with_name(name).read_text(encoding="utf-8") for name in dict.fromkeys(("style.css", sheet))))
    Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    try:
        host = ui.host_view
        ui.navigate_to("host")
        host.view_stack.set_visible_child_name("support")
        host.perf_monitor.set_visible(True)
        host.perf_monitor.update_connections([player("Device at 100.100.100.100", "100.100.100.100")])
        # The styles reach the widgets a frame or more later.
        assert not wait(lambda: host.content_clamp.measure(Gtk.Orientation.HORIZONTAL, -1)[0] > ui.get_size_request()[0], timeout=0.5)
    finally:
        Gtk.StyleContext.remove_provider_for_display(display, provider)


def test_the_line_stops_while_nothing_is_measured(monitor) -> None:
    chart = monitor.chart
    monitor.update_connections([player("TV", "192.0.2.1")])
    assert not chart._history  # the message stays
    monitor.update_connections([player("TV", "192.0.2.1", 10)])
    monitor.update_connections([])
    monitor.update_connections([player("TV", "192.0.2.1", 12)])
    assert list(chart._history) == [{"192.0.2.1": 10}, {}, {"192.0.2.1": 12}]
    for _poll in range(pm.CHART_MAX_HISTORY):
        monitor.update_connections([])
    assert not chart._history


def test_a_moment_without_measurement_is_not_joined(monitor) -> None:
    drawn = []
    for middle in ({}, {"192.0.2.1": 10}):
        chart = pm.LatencyChart()
        for sample in ({"192.0.2.1": 10}, middle, {"192.0.2.1": 10}):
            chart.add(sample, {"192.0.2.1": "TV"})
        drawn.append(draw(chart, 320, 160))
    assert drawn[0] != drawn[1]


def test_the_chart_draws_gaps_and_any_script(monitor) -> None:
    chart = monitor.chart
    chart.add({"192.0.2.1": 10}, {"192.0.2.1": "リビング"})
    chart.add({"192.0.2.1": 12, "192.0.2.2": 40}, {"192.0.2.2": "<b>TV & sala</b>"})
    chart._hover(299.0)
    assert any(draw(chart, 320, 160)) and not chart._draw_failed
