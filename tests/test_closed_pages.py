"""A page or sheet that was closed gives its memory back (each kept one held 0.3 to 3 MiB)."""

from __future__ import annotations

import gc
import json
import weakref
from dataclasses import replace

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

import big_remote_play.ui.private_network_view as pnv
from big_remote_play.host import health_checks as hc
from big_remote_play.host.game_library import GameLibrary
from big_remote_play.host.pairing_requests import PairRequest
from big_remote_play.host.sunshine_manager import SunshineHost
from big_remote_play.private_network.headscale_api import HeadscaleNode
from big_remote_play.private_network.history import SessionHistory
from big_remote_play.private_network.http import ApiResult
from big_remote_play.private_network.models import ProviderCapabilities
from big_remote_play.private_network.zerotier_api import CentralMember
from big_remote_play.ui import components, network_common, support_center
from big_remote_play.ui.api_access_dialog import ApiAccessDialog
from big_remote_play.ui.dependency_installer import InstallDialog
from big_remote_play.ui.game_library_dialog import GameLibraryDialog
from big_remote_play.ui.history_dialog import HistoryDialog
from big_remote_play.ui.network_devices import AddDeviceFlow, ManageNetworkFlow
from big_remote_play.ui.pairing_prompt import PairingRequestDialog
from big_remote_play.ui.preferences import PreferencesWindow
from big_remote_play.ui.streaming_service_dialog import ServiceState, StreamingServiceDialog
from big_remote_play.ui.vpn_accounts_dialog import VPNAccountsDialog
from big_remote_play.utils.game_detector import GameDetector
from test_connect_cards import HS_CONNECTED
from test_connect_your_devices import TS_CONNECTED, TS_OFF, ZT_CONNECTED, Service, open_page, wait
from test_guided_setup import HubService, choose, start, visible_tag
from test_headscale_wizard import fake_api as _fake_api
from test_headscale_wizard import wizard
from test_network_pages import PROFILES, Accounts
from test_private_network_ui import FakeCentral, FakeHeadscale, FakeService, FakeTailscaleApi
from test_sunshine_settings_page import wait_for_freed, widgets
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture
fake_api = _fake_api


def test_a_handler_works_while_its_page_exists_and_does_not_keep_it():
    said = []

    class Page(Gtk.Box):
        def __init__(self):
            super().__init__()
            self.button = Gtk.Button()
            self.button.connect("clicked", components.weakly(self.say, "hello", twice=True))
            self.append(self.button)

        def say(self, text, *, twice=False):
            said.append((text, twice))

    window = Gtk.Box()
    window.append(Page())  # only GTK knows it from here on
    gc.collect()
    button, reference = window.get_first_child().button, window.get_first_child().weak_ref()
    button.emit("clicked")
    assert said == [("hello", True)]
    window.remove(window.get_first_child())
    wait_for_freed(reference)
    button.emit("clicked")
    assert len(said) == 1


def test_what_a_page_started_ends_when_it_leaves_the_window_and_not_when_it_moves():
    ended = []
    places = Gtk.Box(), Gtk.Box()
    content = Gtk.Box()
    for place in places:
        content.append(place)
    window = Gtk.Window(child=content)
    window.present()
    page = Gtk.Label(label="Installing…")
    components.on_removed(page, lambda: ended.append(True))
    for place in places:
        if page.get_parent() is not None:
            page.get_parent().remove(page)
        place.append(page)
        wait(lambda: False, 0.05)
        assert page.get_realized() and not ended
    places[1].remove(page)
    assert wait(lambda: ended)
    places[0].append(page)
    ended.clear()
    window.destroy()
    assert wait(lambda: ended)


@pytest.mark.parametrize("provider, status", [("tailscale", TS_CONNECTED), ("zerotier", ZT_CONNECTED), ("headscale", None)])
def test_a_method_page(ui, provider, status):
    page = open_page(ui, Service([status] if status else []), provider)
    page.view_stack.set_visible_child_name("advanced")
    ui.network_navigation.pop()
    ui.provider_page = None
    reference = page.weak_ref()
    del page
    wait_for_freed(reference)


@pytest.mark.parametrize("provider", ["tailscale", "zerotier"])
def test_a_set_up_page(ui, monkeypatch, tmp_path, provider):
    history = tmp_path / "history.json"
    history.write_text(json.dumps({"history": [{"id": 1, "vpn": provider, "network_id": "8056c2e21c000001"}]}))
    monkeypatch.setattr(pnv, "HISTORY_FILE", str(history))
    owner = open_page(ui, Service([TS_OFF]), provider)
    owner.show_setup()
    connect = ui.network_navigation.find_page("setup").get_child()
    connect._present_history()
    wait(lambda: False, 0.2)
    ui.network_navigation.pop()
    ui.network_navigation.pop()
    reference = connect.weak_ref()
    del connect
    wait_for_freed(reference)


CHECK = hc.Check("firewall", hc.WARNING, "Firewall", "Ports are closed", action="fix", action_label="Open the ports")


@pytest.fixture
def support():
    """Support, which stays in the window while its sheets open and close."""
    actions = {action for problem in support_center.problems() for action, _label in problem.actions} | {"fix"}
    center = support_center.SupportCenter(gather=lambda: lambda: None, actions=dict.fromkeys(actions, lambda: None))
    window = Adw.Window(content=center)
    window.present()
    yield center
    center.close()
    window.destroy()


@pytest.mark.parametrize("leave", ["closed", "answered"])
def test_a_support_sheet(support, leave):
    opened = []
    for show in (lambda: support.open_check(CHECK), *(lambda item=problem: support.open_problem(item) for problem in support_center.problems())):
        dialog = show()
        opened.append(dialog.weak_ref())
        wait(dialog.get_mapped)
        answers = [button for button in widgets(dialog, Gtk.Button) if button.get_label()]
        if leave == "answered" and answers:
            answers[-1].emit("clicked")
            assert support._detail_dialog is None
        dialog.force_close()
        del dialog, answers
    wait_for_freed(*opened)


def accounts(ui, tmp_path):
    return VPNAccountsDialog(ui, Accounts(PROFILES), on_add_tailscale=print, on_add_headscale=print, on_join_zerotier=print, show_toast=print)


def history(ui, tmp_path):
    kept = SessionHistory(tmp_path / "sessions.json")
    kept.finish(kept.start(host_name="PC", host_address="192.0.2.1", port=47989, provider="tailscale", resolution="1920x1080", fps=60))
    return HistoryDialog(ui, kept, on_reconnect=print)


def games(_ui, tmp_path):
    return GameLibraryDialog(GameLibrary(SunshineHost(tmp_path), lambda: None), GameDetector(tmp_path))


def install(_ui, _tmp_path):
    return InstallDialog(["moonlight"], title="Get ready", description="Needed to play", on_ready=print)


def pairing(_ui, _tmp_path):
    return PairingRequestDialog(PairRequest("aaaa1111", "TV", "192.0.2.1", 1e9), on_approve=print, on_reject=print)


def program(ui, _tmp_path):
    return StreamingServiceDialog(ui, "sunshine", "Sunshine", "Shares the screen", "brp-host-symbolic", ServiceState(True, "sunshine.service"))


@pytest.mark.parametrize("build", [accounts, history, games, install, pairing, program])
def test_a_sheet(ui, tmp_path, build):
    owner = build(ui, tmp_path)
    sheet = getattr(owner, "dialog", owner)
    owner.present() if owner is not sheet else sheet.present(ui)
    assert wait(sheet.get_mapped)
    wait(lambda: False, 0.2)  # what it lists is on screen
    sheet.force_close()
    opened = [weakref.ref(owner), sheet.weak_ref()]
    del owner, sheet
    wait_for_freed(*opened)


def test_a_question_for_a_name(ui):
    dialog = network_common.ask_name(ui, "Rename", "A name", "PC", print)
    reference = dialog.weak_ref()
    assert wait(dialog.get_mapped)
    dialog.force_close()
    del dialog
    wait_for_freed(reference)


def test_the_backup_window(ui):
    window = PreferencesWindow(transient_for=ui, config=ui.config)
    window.present()
    assert wait(window.get_mapped)
    reference = window.weak_ref()
    window.close()
    del window
    wait_for_freed(reference)


def wait_for_all_freed(references):
    try:
        wait_for_freed(*references)
    except AssertionError:
        pytest.fail("still in memory: " + ", ".join(sorted({type(kept).__name__ for reference in references if (kept := reference()) is not None})))


def parts(navigation):
    """Every widget of the visible page: one left behind keeps what it holds."""
    return [widget.weak_ref() for widget in widgets(navigation.get_visible_page(), Gtk.Widget)]


@pytest.mark.parametrize("as_page", [True, False])
def test_api_access(ui, as_page):
    ui.navigate_to("vpn_selector")
    access = ApiAccessDialog(ui, FakeService(), show_toast=print, navigation=ui.network_navigation if as_page else None)
    access.present()
    assert wait(access.widget.get_mapped)
    wait(lambda: False, 0.2)
    left = [weakref.ref(access), *(widget.weak_ref() for widget in widgets(access.widget, Gtk.Widget))]
    if as_page:
        ui.network_navigation.pop()
    else:
        access.dialog.force_close()
    del access
    wait_for_all_freed(left)


ALLOWED = ProviderCapabilities(can_share_machine=True, can_invite_user=True, can_create_auth_key=True, can_authorize_member=True, can_remove_device=True, can_manage_devices=True, can_use_api=True)


@pytest.mark.parametrize("flow", [AddDeviceFlow, ManageNetworkFlow])
@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("status", [TS_CONNECTED, ZT_CONNECTED, HS_CONNECTED], ids=lambda status: status.provider.value)
def test_device_pages(ui, flow, allowed, status):
    ui.navigate_to("vpn_selector")
    navigation = ui.network_navigation
    before = navigation.get_visible_page()
    central = FakeCentral([CentralMember("bbbbbbbbbb", "Notebook", False), CentralMember("cccccccccc", "Desk", True)])
    service = FakeService([status], ALLOWED if allowed else ProviderCapabilities(), central=central if allowed else None, tailscale_api=FakeTailscaleApi() if allowed else None)
    headscale = FakeHeadscale()
    headscale.nodes = lambda: ([HeadscaleNode("1", "Desk", "player", ("100.64.0.11",), available_routes=("192.0.2.0/24",))], ApiResult(True, 200))
    service.headscale_api = lambda *_args: headscale if allowed else None
    pages = flow(ui, navigation, service, status, show_toast=print)
    pages.present()
    wait(lambda: False, 0.3)
    left = [weakref.ref(pages), *parts(navigation)]
    if flow is AddDeviceFlow and status is TS_CONNECTED:
        for build in (pages._share_page, pages._invite_page, pages._own_computer_page):
            navigation.push(build())
            left += parts(navigation)
        del build
    navigation.pop_to_page(before)
    del pages
    wait_for_all_freed(left)


@pytest.mark.parametrize("answer", ["Tailscale", "I already use ZeroTier"])
def test_the_guided_setup(ui, answer):
    start(ui, HubService())
    navigation, left = ui.home_navigation, []
    for tag, choice in (("guided-role", "Share my game"), ("guided-place", "Somewhere else"), ("guided-method", answer)):
        assert wait(lambda tag=tag: visible_tag(ui) == tag)
        left += parts(navigation)
        choose(ui, choice)
    if answer != "Tailscale":
        assert visible_tag(ui) == "guided-zerotier"
        left += parts(navigation)
        navigation.pop_to_tag("choices")
    assert visible_tag(ui) == "choices"
    wait_for_all_freed(left)


def test_the_headscale_wizard(ui, tmp_path):
    steps = wizard(ui, tmp_path)
    navigation = ui.network_navigation
    before = navigation.get_previous_page(steps.root)
    steps.progress = replace(steps.progress, mode="this_computer", domain="vpn.example.test", address_kind="domain", user="player")
    left = [weakref.ref(steps), *parts(navigation)]
    for name in [name for name in dir(steps) if name.endswith("_page") and name not in ("_page", "_start_page")]:
        steps._push(getattr(steps, name)())
        wait(lambda: False, 0.05)
        left += parts(navigation)
    navigation.pop_to_page(before)
    del steps
    wait_for_all_freed(left)
