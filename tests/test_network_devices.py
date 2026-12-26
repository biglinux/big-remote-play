"""Manage network, Add device and Approve a device when an answer is late, refused or asked twice."""

from __future__ import annotations

import threading

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

import test_private_network_ui as pages
from big_remote_play.private_network.headscale_api import HeadscaleUser
from big_remote_play.private_network.headscale_server import HelperResult
from big_remote_play.private_network.http import ApiErrorKind, ApiResult
from big_remote_play.private_network.models import ConnectionState, OverlayNetwork, ProviderCapabilities, ProviderId, ProviderStatus
from big_remote_play.private_network.zerotier_api import CentralMember
from big_remote_play.ui import network_devices
from big_remote_play.ui.network_common import RowGroup, turn_on_again
from test_private_network_ui import HS_CONNECTED, TS_CONNECTED, ZT_CONNECTED, FakeCentral, FakeHeadscale, FakeService, FakeTailscaleApi, flow_window, headscale_service, texts, wait_for

display = pages.display

CODE = "hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX"
UNREACHABLE = ApiResult.failure(ApiErrorKind.UNAVAILABLE, "")


class Held:
    """A blocking call that answers only when the test says so."""

    def __init__(self, answer):
        self.answer = answer
        self.asked = []
        self.go_on = threading.Event()

    def __call__(self, *args, **_kwargs):
        self.asked.append(args)
        self.go_on.wait(5)
        return self.answer


def entry_in(widget):
    return next(item for item in pages._walk(widget) if isinstance(item, Adw.EntryRow))


def add_device(service, status, toasts):
    window, navigation = flow_window()
    flow = network_devices.AddDeviceFlow(navigation, navigation, service, status, show_toast=toasts.append)
    flow.present()
    return window, flow


# ── Approve a device ──────────────────────────────────────────────────────


def approval_group(api, approve_here):
    window, navigation = flow_window()
    group = network_devices.ApprovalGroup(lambda: api, server_url=lambda: "https://vpn.example.test", approve_here=approve_here)
    navigation.push(Adw.NavigationPage(child=group, title="approve"))
    return window, group


def test_enter_twice_approves_once():
    here = Held(HelperResult(True, "ok", {"NODE_NAME": "phone"}))
    window, group = approval_group(None, here)
    group.entry.set_text(CODE)
    for _press in range(2):
        group.entry.emit("entry-activated")
    assert wait_for(lambda: here.asked)
    here.go_on.set()
    assert wait_for(lambda: "phone was added to your network." in texts(group))
    assert len(here.asked) == 1 and group.button.get_sensitive()
    window.close()


def test_a_key_that_failed_is_not_called_missing():
    api = FakeHeadscale()
    api.users = lambda: ([], UNREACHABLE)
    window, group = approval_group(api, lambda *_args: None)
    group.entry.set_text(CODE)
    group.approve()
    assert wait_for(lambda: "Command for the server" in texts(group))
    assert "The service could not be reached." in texts(group) and "no administrator key" not in texts(group)
    window.close()


def test_a_server_without_users_gets_its_first_one():
    api = FakeHeadscale()
    api.register_node = lambda *_args: ApiResult(True, 200)
    created = []
    api.users = lambda: ([], ApiResult(True, 200))
    api.create_user = lambda name: created.append(name) or (HeadscaleUser("1", name), ApiResult(True, 200))
    window, group = approval_group(api, lambda *_args: None)
    group.preferred_user = "player"
    group.entry.set_text(CODE)
    group.approve()
    assert wait_for(lambda: "was added to your network" in texts(group))
    assert created == ["player"]
    window.close()


# ── Add device ────────────────────────────────────────────────────────────


def test_unread_credentials_can_be_read_again():
    service = headscale_service(FakeHeadscale())
    answers = iter([OSError("locked")])

    def capabilities(_provider):
        for error in answers:
            raise error
        return pages.HS_API

    service.capabilities = capabilities
    window, flow = add_device(service, HS_CONNECTED, [])
    assert wait_for(lambda: "The saved credentials could not be read." in texts(flow.root_box))
    assert "vpn.example.com" not in texts(flow.root_box)
    pages.press(flow.root_box, "Try again")
    assert wait_for(lambda: "https://vpn.example.test" in texts(flow.root_box))
    window.close()


def test_users_that_could_not_be_read_are_reported():
    api = FakeHeadscale()
    api.users = lambda: ([], UNREACHABLE)
    window, flow = add_device(headscale_service(api), HS_CONNECTED, [])
    assert wait_for(lambda: "Approve a device" in texts(flow.root_box))
    assert "The service could not be reached." in texts(flow.root_box)
    window.close()


def test_an_unknown_server_is_not_invented():
    service = headscale_service(FakeHeadscale())
    service.headscale_server = lambda reading=None: ""
    window, flow = add_device(service, HS_CONNECTED, [])
    assert wait_for(lambda: "The address of your Headscale server could not be read." in texts(flow.root_box))
    assert "vpn.example.com" not in texts(flow.root_box)
    window.close()


def test_an_invitation_made_after_back_is_told():
    api = FakeTailscaleApi()
    api.share_device = Held(("https://login.tailscale.com/admin/invite/simulated", ApiResult(True, 200)))
    toasts = []
    window, flow = add_device(FakeService([TS_CONNECTED], ProviderCapabilities(can_share_machine=True), tailscale_api=api), TS_CONNECTED, toasts)
    assert wait_for(lambda: flow.capabilities.can_share_machine)
    page = flow._share_page()
    flow.navigation.push(page)
    pages.press(page, "Create invitation")
    assert wait_for(lambda: api.share_device.asked)
    del page
    flow.navigation.pop()
    api.share_device.go_on.set()
    assert wait_for(lambda: toasts)
    assert "after you left the page" in toasts[0]
    window.close()


def test_a_key_made_after_back_is_told():
    api = FakeTailscaleApi()
    api.create_auth_key = Held(("tskey-auth-EXAMPLE", ApiResult(True, 200)))
    toasts = []
    window, flow = add_device(FakeService([TS_CONNECTED], ProviderCapabilities(can_create_auth_key=True), tailscale_api=api), TS_CONNECTED, toasts)
    assert wait_for(lambda: flow.capabilities.can_create_auth_key)
    page = flow._own_computer_page()
    flow.navigation.push(page)
    pages.press(page, "Create a one-time key")
    assert wait_for(lambda: api.create_auth_key.asked)
    del page
    flow.navigation.pop()
    api.create_auth_key.go_on.set()
    assert wait_for(lambda: toasts)
    assert "cannot be shown again" in toasts[0] and "tskey" not in toasts[0]
    window.close()


def test_enter_twice_approves_a_sign_in_once():
    api = FakeHeadscale()
    api.register_node = Held(ApiResult(True, 200))
    window, flow = add_device(headscale_service(api), HS_CONNECTED, [])
    assert wait_for(lambda: "Approve a waiting computer" in texts(flow.root_box))
    entry = entry_in(flow.root_box)
    entry.set_text(CODE)
    for _press in range(2):
        entry.emit("entry-activated")
    assert wait_for(lambda: api.register_node.asked)
    api.register_node.go_on.set()
    assert wait_for(lambda: not entry.get_text())
    assert len(api.register_node.asked) == 1
    window.close()


def test_a_second_request_keeps_the_answer_of_the_first():
    api = FakeHeadscale()
    api.register_node = Held(ApiResult(True, 200))
    toasts = []
    window, flow = add_device(headscale_service(api), HS_CONNECTED, toasts)
    assert wait_for(lambda: "Approve a waiting computer" in texts(flow.root_box))
    entry_in(flow.root_box).set_text(CODE)
    pages.press(flow.root_box, "Approve")
    pages.press(flow.root_box, "Create a one-time key")
    assert wait_for(lambda: "Key created" in texts(flow.root_box))
    api.register_node.go_on.set()
    assert wait_for(lambda: "Device approved" in toasts)
    window.close()


def test_a_device_being_approved_stays_off_when_the_list_changes(monkeypatch):
    central = FakeCentral([CentralMember("bbbbbbbbbb", "Notebook", False)])
    window, flow = pages.waiting_devices(central, monkeypatch)
    assert wait_for(lambda: "Notebook" in texts(flow.waiting))
    central.set_authorized = Held(ApiResult(True, 200))
    pages.press(flow.waiting, "Approve")
    central.members = [*central.members, CentralMember("cccccccccc", "Tablet", False)]
    flow._read_members()
    assert wait_for(lambda: "Tablet" in texts(flow.waiting))
    assert {node: button.get_sensitive() for node, button in flow._approve_buttons.items()} == {"bbbbbbbbbb": False, "cccccccccc": True}
    central.set_authorized.go_on.set()
    window.close()


def test_approving_the_last_device_keeps_the_focus_on_the_page(monkeypatch):
    central = FakeCentral([CentralMember("bbbbbbbbbb", "Notebook", False)])
    window, flow = pages.waiting_devices(central, monkeypatch)
    window.present()
    assert wait_for(lambda: "Notebook" in texts(flow.waiting) and flow.waiting.get_mapped())
    approve = flow._approve_buttons["bbbbbbbbbb"]
    assert approve.grab_focus()
    approve.emit("clicked")
    assert wait_for(lambda: not flow._approve_buttons)
    assert wait_for(lambda: window.get_focus() is not None and window.get_focus().is_ancestor(flow.root_box))
    window.close()


LONG_LABELS = {
    "Create invitation": "Создать приглашение для этого компьютера в частной сети",
    "Send invitation": "Создать и отправить приглашение в частную сеть",
    "Open Tailscale admin console": "Открыть консоль администратора Tailscale в браузере",
    "Tailscale download page": "Страница загрузки Tailscale на официальном сайте",
}


@pytest.mark.parametrize("api", [True, False], ids=["with API", "console"])
def test_long_labels_fit_a_narrow_window(monkeypatch, api):
    monkeypatch.setattr(network_devices, "_", lambda text: LONG_LABELS.get(text, text))
    window, flow = add_device(FakeService([TS_CONNECTED], ProviderCapabilities(can_share_machine=api, can_invite_user=api)), TS_CONNECTED, [])
    assert wait_for(lambda: flow.capabilities.can_share_machine is api and "Who is the other computer for?" in texts(flow.root_box))
    for page in (flow._share_page(), flow._invite_page(), flow._own_computer_page()):
        assert any(label in texts(page) for label in LONG_LABELS.values())
        assert page.measure(Gtk.Orientation.HORIZONTAL, -1).minimum <= 360
    window.close()


# ── Manage network ────────────────────────────────────────────────────────


def manage(service, status, toasts):
    window, navigation = flow_window()
    flow = network_devices.ManageNetworkFlow(navigation, navigation, service, status, show_toast=toasts.append)
    flow.present()
    return window, flow


def test_each_network_that_cannot_be_read_is_named():
    networks = tuple(OverlayNetwork(f"8056c2e21c00000{number}", name, ConnectionState.CONNECTED) for number, name in ((1, "games"), (2, "work")))
    status = ProviderStatus(ProviderId.ZEROTIER, ConnectionState.CONNECTED, networks=networks)
    central = FakeCentral([CentralMember("bbbbbbbbbb", "Notebook", True)])
    readings = {networks[0].network_id: ([], ApiResult.failure(ApiErrorKind.FORBIDDEN, "", 403)), networks[1].network_id: (central.members, ApiResult(True, 200))}
    central.list_members = readings.__getitem__
    window, flow = manage(FakeService([status], central=central), status, [])
    assert wait_for(lambda: "Notebook" in texts(flow.devices))
    problem = next(row for row in flow.devices.dynamic_rows if "HTTP 403" in row.get_subtitle())
    assert "games" in problem.get_subtitle() and "work" not in problem.get_subtitle()
    window.close()


def test_a_reading_that_ends_after_back_is_dropped(monkeypatch):
    answers = []
    monkeypatch.setattr(network_devices.ManageNetworkFlow, "_apply", lambda _flow, data: answers.append(data))
    service = FakeService([ZT_CONNECTED])
    service.status = Held(ZT_CONNECTED)
    window, flow = manage(service, ZT_CONNECTED, [])
    assert wait_for(lambda: service.status.asked)
    flow.navigation.pop()
    service.status.go_on.set()
    assert not wait_for(lambda: answers, timeout=0.5)
    window.close()


def test_refresh_keeps_the_answer_of_an_approval():
    central = FakeCentral([CentralMember("bbbbbbbbbb", "Notebook", False)])
    central.set_authorized = Held(ApiResult.failure(ApiErrorKind.FORBIDDEN, "", 403))
    toasts = []
    window, flow = manage(FakeService([ZT_CONNECTED], central=central), ZT_CONNECTED, toasts)
    assert wait_for(lambda: "Notebook" in texts(flow.devices))
    pages.press(flow.devices, "Approve")
    assert wait_for(lambda: central.set_authorized.asked)
    flow.refresh()
    central.set_authorized.go_on.set()
    assert wait_for(lambda: toasts)
    window.close()


# ── shared pieces ─────────────────────────────────────────────────────────


def test_a_button_turned_on_again_leaves_the_focus_alone():
    window, navigation = flow_window()
    group, button = RowGroup(), Gtk.Button(label="Again")
    elsewhere = Gtk.Button(label="Elsewhere")
    group.add(button)
    group.add(elsewhere)
    navigation.push(Adw.NavigationPage(child=group, title="page"))
    assert wait_for(elsewhere.get_mapped)
    button.set_sensitive(False)
    elsewhere.grab_focus()
    turn_on_again(button)
    assert button.get_sensitive() and window.get_focus() is elsewhere
    window.close()


def test_outside_text_is_never_read_as_markup(capfd):
    from big_remote_play.ui.components import action_row
    from big_remote_play.ui.network_common import copy_row, message_row

    text = "Ana & <Bia>"
    rows = [copy_row("Name", text), message_row("Name", text), action_row("Name", text, "brp-computer-symbolic", lambda: None)]
    assert [row.get_subtitle() for row in rows] == [text] * 3
    assert "markup" not in capfd.readouterr().err
