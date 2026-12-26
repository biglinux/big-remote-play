"""Share → Overview → Over the internet without a VPN: what the router really did."""

from __future__ import annotations

import threading
import time

import pytest

pytest.importorskip("gi")

from big_remote_play.host import router_ports
from big_remote_play.host.router_ports import Outcome, RouterState
from test_connect_your_devices import texts
from test_performance_monitor import wait
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture
PORTS = ((47984, "TCP"), (47989, "TCP"), (48010, "TCP"), (47998, "UDP"), (47999, "UDP"), (48000, "UDP"))


@pytest.fixture
def host(ui):
    view = ui.host_view
    view.is_hosting = view._router_wanted = True
    view.direct_access_group.set_visible(True)
    yield view
    view.is_hosting = False


def test_open_ports_give_the_address_for_moonlight(host):
    state = RouterState(found=True, url="u", model="ZTE F6645P", external_ip="8.8.8.8", connected=True)
    host._show_router_ports((Outcome(state, PORTS), "8.8.8.8", (), "play.example.org"))
    content = texts(host.direct_access_group)
    assert "Game ports open on the router" in content and "ZTE F6645P" in content
    assert "8.8.8.8" in content and "play.example.org" in content
    assert "administration panel stays closed" in content


def test_a_router_without_upnp_says_how_to_turn_it_on(host):
    host._show_router_ports((Outcome(RouterState(problem="no_router")), "", (), ""))
    content = texts(host.direct_access_group)
    assert "The router did not answer" in content and "Address for Moonlight" not in content


def test_cgnat_never_offers_an_address_that_cannot_work(host):
    state = RouterState(found=True, url="u", model="Router", external_ip="100.70.1.2", connected=True)
    host._show_router_ports((Outcome(state, PORTS), "203.0.113.9", (), ""))
    content = texts(host.direct_access_group)
    assert "Another network sits in front of the router" in content and "Address for Moonlight" not in content


def test_sunshine_own_upnp_stays_off_because_the_app_checks_the_ports(host):
    host.upnp_row.set_active(True)
    assert host._build_sunshine_config().get("upnp") == "disabled" or "upnp" not in host._build_sunshine_config()


class Router:
    """The router as router_ports reports it; ``during`` runs while it is being asked to open."""

    def __init__(self, monkeypatch, *, keeps=(), during=lambda: None):
        self.open: set[tuple[int, str]] = set()
        self.keeps, self.during = set(keeps), during
        self.address = "192.168.0.235"
        self.firewall: list[int] = []
        monkeypatch.setattr(router_ports, "open_ports", self.open_ports)
        monkeypatch.setattr(router_ports, "close_ports", self.close_ports)
        monkeypatch.setattr("big_remote_play.host.firewall_check.check_firewall", lambda base: self.firewall.append(base) or 1 / 0)
        monkeypatch.setattr("big_remote_play.private_network.public_address.cached_public_addresses", lambda: 1 / 0)

    def open_ports(self, ports, *, earlier=()):
        self.earlier = earlier
        self.during()
        self.open |= set(ports)
        return Outcome(RouterState(found=True), tuple(ports), (), tuple(ports), address=self.address)

    def close_ports(self, ports, *, earlier=()):
        self.earlier = earlier
        left = tuple(port for port in ports if port in self.keeps)
        self.open -= set(ports) - self.keeps
        return Outcome(RouterState(found=True), (), left)


def test_ports_asked_for_while_sharing_stops_do_not_stay_open(host, monkeypatch):
    router = Router(monkeypatch)
    host._router_wanted = False  # sharing stopped before the worker began
    assert host._open_router_ports() is None and not router.open


def test_a_changed_port_closes_the_ones_it_opened(host, monkeypatch):
    router = Router(monkeypatch)
    monkeypatch.setattr(host, "_sunshine_base_port", lambda: 47989)
    host._open_router_ports()
    monkeypatch.setattr(host, "_sunshine_base_port", lambda: 50000)
    host._open_router_ports()
    assert router.open == set(router_ports.wanted_ports(50000))
    assert router.firewall == [47989, 50000]
    host._router_wanted = False
    host._close_router_ports()
    assert not router.open


def test_ports_the_router_kept_are_told_and_tried_again(host, monkeypatch):
    router = Router(monkeypatch, keeps={(47984, "TCP")})
    told = []
    monkeypatch.setattr(host, "show_toast", told.append)
    host._open_router_ports()
    host.upnp_row.set_active(False)
    host._sync_router_ports()
    assert wait(lambda: told) and "TCP 47984" in told[0] and "47989" not in told[0]
    router.keeps.clear()
    host._close_router_ports()
    assert not router.open


def test_the_addresses_it_had_go_with_every_request(host, monkeypatch):
    router = Router(monkeypatch)
    host._open_router_ports()
    router.address = "192.168.0.77"
    host._open_router_ports()
    assert router.earlier == {"192.168.0.235"}
    host._router_wanted = False
    host._close_router_ports()
    assert router.earlier == {"192.168.0.235", "192.168.0.77"}
    host._router_wanted = True
    host._open_router_ports()
    assert not router.earlier  # everything was closed


def test_ports_outlive_a_renewal_without_answer(host, monkeypatch):
    router = Router(monkeypatch)
    host._open_router_ports()
    with monkeypatch.context() as away:
        away.setattr(router_ports, "open_ports", lambda _ports, **_earlier: Outcome(RouterState(problem="no_router")))
        host._open_router_ports()
    host._router_wanted = False
    host._close_router_ports()
    assert not router.open


def test_ports_past_their_lease_are_forgotten(host, monkeypatch):
    Router(monkeypatch, keeps=PORTS)
    host._open_router_ports()
    host._router_wanted = False
    host._close_router_ports()
    assert set(host._router_ports_open) == set(PORTS)
    monkeypatch.setattr(router_ports, "LEASE_SECONDS", -1)
    host._router_wanted = True
    host._open_router_ports()
    host._router_wanted = False
    host._close_router_ports()
    assert not host._router_ports_open


@pytest.fixture
def stopping(host, monkeypatch):
    """Sharing with its ports open, and a Sunshine that stops when told."""
    router = Router(monkeypatch)
    router.stopped, router.stays = threading.Event(), False
    monkeypatch.setattr(host, "_sync_audio_controls", lambda: None)
    monkeypatch.setattr(host.sunshine, "stop", lambda: router.stopped.wait(5) and not router.stays)
    monkeypatch.setattr(host.sunshine, "is_running", lambda: router.stays or not router.stopped.is_set())
    host.upnp_row.set_active(True)
    host._sync_router_ports()
    assert wait(lambda: router.open)
    host.stop_hosting()
    return router


def test_the_ports_close_once_sunshine_stopped(host, stopping):
    assert stopping.open
    stopping.stopped.set()
    assert wait(lambda: not stopping.open) and not host._router_wanted


def test_the_option_turned_on_while_sharing_stops_opens_nothing_after(host, stopping):
    host.upnp_row.set_active(False)
    host.upnp_row.set_active(True)
    stopping.stopped.set()
    assert wait(lambda: not host.is_hosting and not stopping.open) and not host._router_wanted


def test_the_option_turned_off_during_a_stop_that_failed_closes_the_ports(host, stopping):
    host.upnp_row.set_active(False)
    stopping.stays = True
    stopping.stopped.set()
    assert wait(lambda: host.sharing_transition is None) and host.is_hosting
    assert wait(lambda: not stopping.open)


def test_the_window_closed_while_sharing_stops_leaves_no_port_open(host, stopping, monkeypatch):
    host.upnp_row.set_active(False)
    host.upnp_row.set_active(True)  # changed its mind; sharing still stops
    monkeypatch.setattr(host, "_closed", True)
    stopping.stopped.set()
    deadline = time.monotonic() + 5
    while stopping.open and time.monotonic() < deadline:
        time.sleep(0.01)  # the window's main loop has ended
    assert not stopping.open


def test_the_window_closed_right_after_a_stop_leaves_no_port_open(host, stopping, monkeypatch):
    """The router is slow: Python waits for the thread that asks it before it exits."""
    closing = []
    close = router_ports.close_ports
    monkeypatch.setattr(router_ports, "close_ports", lambda ports, **earlier: closing.append(threading.current_thread()) or close(ports, **earlier))
    stopping.stopped.set()
    assert wait(lambda: closing and not host.is_hosting)
    assert not closing[0].daemon


def test_the_option_turned_off_closes_the_ports_even_without_the_window(host, monkeypatch):
    router = Router(monkeypatch)
    closing = []
    monkeypatch.setattr(router_ports, "close_ports", lambda ports, **earlier: closing.append(threading.current_thread()) or router.close_ports(ports, **earlier))
    host._open_router_ports()
    host.upnp_row.set_active(False)
    host._sync_router_ports()
    assert wait(lambda: closing) and not closing[0].daemon


def test_closing_waits_for_an_opening_under_way(host, monkeypatch):
    asked, answer = threading.Event(), threading.Event()
    router = Router(monkeypatch, during=lambda: asked.set() or answer.wait(5))
    opening = threading.Thread(target=host._open_router_ports)
    opening.start()
    assert asked.wait(5)
    host._router_wanted = False
    closing = threading.Thread(target=host._close_router_ports)
    closing.start()
    closing.join(0.1)
    answer.set()
    opening.join(5)
    closing.join(5)
    assert not router.open


def test_ports_wanted_again_are_not_closed(host, monkeypatch):
    router = Router(monkeypatch)
    host._open_router_ports()
    host._close_router_ports()
    assert router.open


def test_a_port_missing_from_half_a_list_is_not_called_closed(host):
    state = RouterState(found=True, url="u", external_ip="203.0.113.9", connected=True, listed_all=False)
    host._show_router_ports((Outcome(state, PORTS[1:], PORTS[:1], PORTS), "", (), ""))
    content = texts(host.direct_access_group)
    assert "did not confirm" in content and "Still closed" not in content
    host._show_router_ports((Outcome(state, PORTS[1:], PORTS[:1], PORTS[1:]), "", (), ""))
    assert "Still closed" in texts(host.direct_access_group)


def test_a_router_that_lists_nothing_is_not_called_silent(host):
    state = RouterState(found=True, url="u", problem="refused")
    host._show_router_ports((Outcome(state, (), PORTS, PORTS), "", (), ""))
    assert "did not answer" not in texts(host.direct_access_group)
