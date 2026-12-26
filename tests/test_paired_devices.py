"""The list of paired devices: names from other computers, failures and refreshes."""

from __future__ import annotations

import pytest

pytest.importorskip("gi")
from gi.repository import Adw, Gtk

from test_performance_monitor import wait
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture

CLIENTS = [{"uuid": "AAA", "name": "<b>TV & sala", "enabled": False}]


def rows(widget, kind=Adw.ActionRow):
    found = [widget] if isinstance(widget, kind) else []
    child = widget.get_first_child()
    while child is not None:
        found += rows(child, kind)
        child = child.get_next_sibling()
    return found


@pytest.fixture
def host(ui, monkeypatch):
    ui.host_view.is_hosting = True
    monkeypatch.setattr(ui.host_view, "_get_sunshine_creds", lambda: ("sunshine", "made-up"))
    return ui.host_view


def test_a_name_is_shown_as_it_was_written(host) -> None:
    host._populate_paired_devices_overview(CLIENTS)
    row = rows(host.paired_devices_overview_group)[0]
    assert row.get_title() == "<b>TV & sala" and not row.get_use_markup()


def test_an_unreadable_list_is_not_called_empty(host, monkeypatch) -> None:
    asked = []
    monkeypatch.setattr(host, "open_sunshine_credentials_dialog", lambda *_args: asked.append(1))
    host._populate_paired_devices_overview([])
    empty = rows(host.paired_devices_overview_group)[0].get_title()
    host._populate_paired_devices_overview(None)
    row = rows(host.paired_devices_overview_group)[0]
    assert row.get_title() != empty
    rows(row, Gtk.Button)[0].emit("clicked")
    assert asked == [1]


def test_a_list_that_arrives_after_sharing_ended_is_dropped(host) -> None:
    host._populate_paired_devices_overview([])
    before = rows(host.paired_devices_overview_group)[0].get_title()
    host.is_hosting = False
    host._populate_paired_devices_overview(None)
    assert rows(host.paired_devices_overview_group)[0].get_title() == before


@pytest.mark.parametrize("accepted", [True, False])
def test_the_list_is_read_again_after_a_change(host, monkeypatch, accepted) -> None:
    """A switch Sunshine refused goes back to what it really is."""
    refreshed = []
    monkeypatch.setattr(host.sunshine, "set_client_enabled", lambda *_args, **_kwargs: accepted)
    monkeypatch.setattr(host, "_refresh_paired_devices", lambda: refreshed.append(1))
    switch = Gtk.Switch(active=True)
    host._on_device_toggle(switch, None, "AAA")
    assert wait(lambda: refreshed)
    assert refreshed == [1]
