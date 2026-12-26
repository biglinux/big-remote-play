"""GTK behaviour of the private-network pages with a simulated service.

No VPN client, keyring, API or Sunshine is contacted: every boundary is a
fake installed through ``private_network.service.set_default_factory`` or
passed to the dialog directly.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from big_remote_play.private_network import service as service_module
from big_remote_play.private_network.credentials import CredentialKind, CredentialStore
from big_remote_play.private_network.headscale_api import HeadscaleUser
from big_remote_play.private_network.history import SessionHistory
from big_remote_play.private_network.http import ApiErrorKind, ApiResult
from big_remote_play.private_network.models import ConnectionState, OverlayNetwork, PeerDevice, ProviderCapabilities, ProviderId, ProviderStatus
from big_remote_play.private_network.zerotier_api import CentralMember
from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretStore, SecretStoreUnavailable

FAKE_TOKEN = "tskey-api-kFAKE1CNTRL-abcdefghijklmnop3FxQ"


@pytest.fixture(autouse=True)
def display():
    if Gdk.Display.get_default() is None:
        pytest.skip("Requires a GTK display")
    Adw.init()
    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)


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


def texts(widget):
    found = []
    stack = [widget]
    while stack:
        current = stack.pop()
        for getter in ("get_label", "get_title", "get_subtitle", "get_text"):
            value = getattr(current, getter, None)
            if callable(value):
                try:
                    result = value()
                except TypeError:
                    continue
                if isinstance(result, str) and result:
                    found.append(result)
        child = current.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return " | ".join(found)


def dialog_root(dialog):
    return dialog.get_child()


def flow_window():
    """A window whose content is a navigation view, like Connect your devices."""
    window = Adw.ApplicationWindow()
    navigation = Adw.NavigationView()
    navigation.add(Adw.NavigationPage(child=Gtk.Label(label="root"), title="root", tag="providers"))
    window.set_content(navigation)
    window.present()
    return window, navigation


class FakeCentral:
    flavor = "legacy"

    def __init__(self, members):
        self.members = members
        self.calls = []

    def network_console_url(self, _network_id):
        return "https://my.zerotier.com"

    def list_members(self, network_id):
        return list(self.members), ApiResult(True, 200)

    def set_authorized(self, network_id, node_id, authorized):
        self.calls.append(("authorize", network_id, node_id, authorized))
        self.members = [CentralMember(m.node_id, m.name, authorized if m.node_id == node_id else m.authorized) for m in self.members]
        return ApiResult(True, 200)

    def remove_member(self, network_id, node_id):
        self.calls.append(("remove", network_id, node_id))
        return ApiResult(True, 200)


class FakeTailscaleApi:
    can_invite = True

    def __init__(self):
        self.calls = []

    def device_for_node(self, node_id):
        return SimpleNamespace(device_id="dev1"), ApiResult(True, 200)

    def share_device(self, device_id, email=""):
        self.calls.append(("share", device_id, email))
        return "https://login.tailscale.com/admin/invite/simulated", ApiResult(True, 200)

    def invite_user(self, email, role="member"):
        self.calls.append(("invite", email))
        return "https://login.tailscale.com/admin/invite/user", ApiResult(True, 200)

    def list_devices(self):
        return [], ApiResult(True, 200)


class FakeService(service_module.OfflinePrivateNetworkService):
    def __init__(self, statuses=(), capabilities=None, central=None, tailscale_api=None, history=None):
        super().__init__()
        self._statuses = {status.provider: status for status in statuses}
        self._capabilities = capabilities or ProviderCapabilities(can_join_network=True)
        self._central = central
        self._ts_api = tailscale_api
        self.credentials = CredentialStore(SecretStore(InMemorySecretBackend()))
        if history is not None:
            self.history = history

    def status(self, provider):
        return self._statuses.get(provider, ProviderStatus(provider, ConnectionState.DISCONNECTED))

    def overview(self, reading=None):
        return [self.status(provider) for provider in ProviderId]

    def capabilities(self, provider):
        return self._capabilities

    def zerotier_central(self):
        return self._central

    def tailscale_api(self):
        return self._ts_api

    def sunshine_ready(self, address, port=47989):
        return address == "100.64.0.2"

    def sunshine_identity(self, address, port=47989):
        return self.sunshine_ready(address, port), ""


TS_CONNECTED = ProviderStatus(
    ProviderId.TAILSCALE,
    ConnectionState.CONNECTED,
    self_device=PeerDevice("game-pc", ("100.64.0.1",), provider="tailscale", dns_name="game-pc.tail0.ts.net", is_self=True, node_id="nSELF"),
    peers=(PeerDevice("notebook", ("100.64.0.2",), provider="tailscale", online=True), PeerDevice("tv", ("100.64.0.3",), provider="tailscale", online=False)),
)
ZT_CONNECTED = ProviderStatus(
    ProviderId.ZEROTIER,
    ConnectionState.CONNECTED,
    network_id="8056c2e21c000001",
    self_device=PeerDevice("game-pc", ("10.147.17.5",), provider="zerotier", is_self=True, node_id="aaaaaaaaaa"),
    networks=(OverlayNetwork("8056c2e21c000001", "games", ConnectionState.CONNECTED, ("10.147.17.5",)),),
)


# ── API access ────────────────────────────────────────────────────────────


def test_api_access_saves_to_keyring_clears_the_field_and_never_shows_the_secret():
    from big_remote_play.ui.api_access_dialog import ApiAccessDialog

    service = FakeService()
    toasts = []
    window = Adw.ApplicationWindow()
    window.present()
    dialog = ApiAccessDialog(window, service, show_toast=toasts.append)
    dialog.present()
    assert wait_for(lambda: "Not configured" in texts(dialog_root(dialog.dialog)))
    assert dialog.ts_token.get_text() == ""  # never pre-filled
    dialog.ts_token.set_text(FAKE_TOKEN)
    dialog._save_tailscale()
    assert wait_for(lambda: service.credentials.secret(CredentialKind.TAILSCALE_API_TOKEN) == FAKE_TOKEN)
    assert wait_for(lambda: dialog.ts_token.get_text() == "")
    assert wait_for(lambda: "tskey-api-••••••••3FxQ" in texts(dialog_root(dialog.dialog)))
    assert FAKE_TOKEN not in texts(dialog_root(dialog.dialog))
    replace = dialog.ts_buttons[2]
    assert wait_for(replace.get_sensitive)
    replace.emit("clicked")
    assert dialog.ts_form.get_visible() and replace.get_label() == "Cancel"
    dialog.ts_token.set_text(FAKE_TOKEN)
    replace.emit("clicked")
    assert dialog.ts_token.get_text() == ""
    assert not dialog.ts_form.get_visible() and replace.get_label() == "Replace credential"
    window.close()


@pytest.mark.parametrize("keyring", [True, False], ids=["keyring", "file"])
def test_saved_message_names_key_location(tmp_path, monkeypatch, keyring):
    from big_remote_play import paths
    from big_remote_play.ui.api_access_dialog import ApiAccessDialog
    from big_remote_play.utils import secret_store

    class Absent(InMemorySecretBackend):
        def _refuse(self, *_args):
            raise secret_store.SecretServiceMissing("no keyring")

        lookup = store = clear = _refuse

    monkeypatch.setitem(paths.__dict__, "CONFIG_DIR", tmp_path)
    service = FakeService()
    if not keyring:
        service.credentials = CredentialStore(SecretStore(Absent()))
    toasts = []
    window = Adw.ApplicationWindow()
    window.present()
    dialog = ApiAccessDialog(window, service, show_toast=toasts.append)
    dialog.present()
    dialog.zt_token.set_text("a" * 32)
    dialog._save(CredentialKind.ZEROTIER_API_TOKEN, dialog.zt_token)
    assert wait_for(lambda: bool(toasts))
    assert ("file" in toasts[0]) is not keyring
    window.close()


def test_api_access_refuses_an_auth_key_and_explains_the_difference():
    from big_remote_play.ui.api_access_dialog import ApiAccessDialog

    service = FakeService()
    window = Adw.ApplicationWindow()
    window.present()
    dialog = ApiAccessDialog(window, service, show_toast=print)
    dialog.present()
    assert wait_for(lambda: "Not configured" in texts(dialog.zt_status))
    dialog.zt_token.set_text("tskey-auth-kWRONG1234567-xyz")
    for _attempt in range(2):
        dialog._save(CredentialKind.ZEROTIER_API_TOKEN, dialog.zt_token)
        assert "Saving…" in texts(dialog.zt_status)
        assert wait_for(lambda: "auth key" in texts(dialog.zt_status))
        assert len(dialog.zt_status.dynamic_rows) == 2 and "Not configured" in texts(dialog.zt_status)
    assert service.credentials.secret(CredentialKind.ZEROTIER_API_TOKEN) == ""
    window.close()


def test_api_access_says_what_is_wrong_in_a_field_in_its_section():
    from big_remote_play.ui.api_access_dialog import ApiAccessDialog

    window = Adw.ApplicationWindow()
    window.present()
    dialog = ApiAccessDialog(window, FakeService(), show_toast=print)
    dialog.present()
    assert wait_for(lambda: "Not configured" in texts(dialog.hs_status) and "Not configured" in texts(dialog.ts_status))
    dialog.hs_server.set_text("http://vpn.example.test")
    dialog._save_headscale()
    assert "full https address" in texts(dialog.hs_status)
    dialog.ts_kind.set_selected(1)
    dialog.ts_tags.set_text("gaming")
    dialog._save_tailscale()
    assert "tag:name" in texts(dialog.ts_status) and "Not configured" in texts(dialog.ts_status)
    window.close()


def api_access_page(service):
    from big_remote_play.ui.api_access_dialog import ApiAccessDialog

    window, navigation = flow_window()
    access = ApiAccessDialog(window, service, show_toast=lambda _message: None, navigation=navigation)
    access.present()
    assert wait_for(lambda: access.hs_buttons[0].is_sensitive() and "Checking the keyring" not in texts(access.page))
    return window, access


@pytest.mark.parametrize("own_server", ["", "https://own.example.test"], ids=["no server here", "another server here"])
def test_a_key_for_any_headscale_server_is_shown(monkeypatch, own_server):
    """The key just saved is the one to test, replace and remove, whatever server this computer uses."""
    service = FakeService()
    service.headscale_server = lambda reading=None: own_server
    if own_server:
        service.credentials.save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-OWNSERVER1234", scope=own_server)
    window, access = api_access_page(service)
    access.hs_server.set_text("https://vpn.example.test")
    access.hs_key.set_text("hskey-api-EXAMPLE12345")
    access.hs_buttons[0].emit("clicked")
    assert wait_for(lambda: "https://vpn.example.test" in texts(access.hs_status))
    _save, test, replace, remove = access.hs_buttons
    assert test.get_visible() and replace.get_visible() and remove.get_visible()
    tested = []
    monkeypatch.setattr(service, "test_credential", lambda kind, scope="default": tested.append(scope) or ApiResult(True, 200))
    test.emit("clicked")
    assert wait_for(lambda: "Connection works" in texts(access.hs_status))
    assert tested == ["https://vpn.example.test"]
    monkeypatch.setattr("big_remote_play.ui.api_access_dialog.confirm", lambda _parent, _heading, _body, _label, run: run())
    remove.emit("clicked")
    assert wait_for(lambda: service.credentials.scopes(CredentialKind.HEADSCALE_API_KEY) == ([own_server] if own_server else []))
    assert wait_for(lambda: (own_server or "Not configured") in texts(access.hs_status))
    assert not own_server or access.hs_server.get_text() == own_server
    window.close()


def test_a_key_kept_for_another_server_is_found_again():
    service = FakeService()
    service.headscale_server = lambda reading=None: ""
    service.credentials.save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-EXAMPLE12345", scope="https://vpn.example.test")
    window, access = api_access_page(service)
    assert "https://vpn.example.test" in texts(access.hs_status) and access.hs_buttons[3].get_visible()
    window.close()


def test_a_refused_replacement_keeps_the_key_in_use():
    service = FakeService()
    service.credentials.save(CredentialKind.ZEROTIER_API_TOKEN, "a" * 32)
    service._transport = lambda *_request: (401, b"{}")
    window, access = api_access_page(service)
    access.zt_buttons[2].emit("clicked")
    access.zt_token.set_text("b" * 32)
    access.zt_buttons[0].emit("clicked")
    assert wait_for(lambda: "The new credential was not saved. The one in use was kept." in texts(access.zt_status))
    assert service.credentials.secret(CredentialKind.ZEROTIER_API_TOKEN) == "a" * 32
    assert access.zt_token.get_text() == "b" * 32 and access.zt_buttons[0].get_sensitive()  # to correct and save again
    window.close()


def test_a_save_beside_a_test_keeps_both_answers(monkeypatch):
    service = FakeService()
    service.credentials.save(CredentialKind.ZEROTIER_API_TOKEN, "a" * 32)
    go_on = threading.Event()
    monkeypatch.setattr(service, "test_credential", lambda _kind, _scope="default": (go_on.wait(5), ApiResult(True, 200))[1])
    window, access = api_access_page(service)
    save, test, replace, remove = access.zt_buttons
    test.emit("clicked")
    assert not any(button.get_sensitive() for button in (save, test, replace, remove))
    access.ts_token.set_text(FAKE_TOKEN)
    access.ts_buttons[0].emit("clicked")
    assert wait_for(lambda: "Configured" in texts(access.ts_status))
    go_on.set()
    assert wait_for(lambda: "Connection works" in texts(access.zt_status))
    assert test.get_sensitive()
    window.close()


def test_an_invalid_credential_leaves_the_section_as_it_was():
    window, access = api_access_page(FakeService())
    access.zt_token.set_text("two words")
    access.zt_buttons[0].emit("clicked")
    assert wait_for(access.zt_buttons[0].get_sensitive)
    assert "Not configured" in texts(access.zt_status) and access.zt_token.get_text() == "two words"
    window.close()


def test_an_address_being_typed_stays_after_a_refresh():
    service = FakeService()
    service.headscale_server = lambda reading=None: "https://vpn.example.test"
    window, access = api_access_page(service)
    access.hs_server.set_text("https://other.example.test")
    access.refresh()
    assert wait_for(access.hs_buttons[0].get_sensitive)
    assert access.hs_server.get_text() == "https://other.example.test"
    window.close()


def test_a_locked_keyring_can_be_read_again(monkeypatch):
    service = FakeService()
    window, access = api_access_page(service)
    read = service.credentials.info

    def locked(*_args):
        raise SecretStoreUnavailable("locked")

    monkeypatch.setattr(service.credentials, "info", locked)
    access.refresh()
    assert wait_for(lambda: "locked or unavailable" in texts(access.zt_status))
    monkeypatch.setattr(service.credentials, "info", read)
    press(access.zt_status, "Try again")
    assert wait_for(lambda: "Not configured" in texts(access.zt_status))
    window.close()


def test_reading_one_section_again_leaves_the_others():
    window, access = api_access_page(FakeService())
    access._keyring_failed(SecretStoreUnavailable("locked"), (CredentialKind.ZEROTIER_API_TOKEN,))
    access.hs_buttons[0].set_sensitive(False)  # as while its own request runs
    press(access.zt_status, "Try again")
    assert wait_for(lambda: "Not configured" in texts(access.zt_status))
    assert not access.hs_buttons[0].get_sensitive()
    window.close()


def test_saved_credentials_fit_a_narrow_window():
    service = FakeService()
    service.headscale_server = lambda reading=None: "https://vpn.example.test"
    service.credentials.save(CredentialKind.ZEROTIER_API_TOKEN, "a" * 32)
    service.credentials.save(CredentialKind.TAILSCALE_API_TOKEN, FAKE_TOKEN)
    service.credentials.save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-EXAMPLE12345", scope="https://vpn.example.test")
    window, access = api_access_page(service)
    assert all(button.get_visible() for button in (*access.zt_buttons[1:], *access.ts_buttons[1:], *access.hs_buttons[1:]))
    assert access.page.measure(Gtk.Orientation.HORIZONTAL, -1).minimum <= 360
    for replace_button in (access.zt_buttons[2], access.ts_buttons[2], access.hs_buttons[2]):
        replace_button.emit("clicked")
    assert access.page.measure(Gtk.Orientation.HORIZONTAL, -1).minimum <= 360
    window.close()


# ── Manage network / Add device ───────────────────────────────────────────


def test_zerotier_member_can_be_approved_and_removal_needs_confirmation(monkeypatch):
    from big_remote_play.ui import network_common
    from big_remote_play.ui.network_devices import ManageNetworkFlow

    central = FakeCentral([CentralMember("bbbbbbbbbb", "Notebook", False), CentralMember("cccccccccc", "Desk", True)])
    service = FakeService([ZT_CONNECTED], ProviderCapabilities(can_authorize_member=True, can_remove_device=True), central=central)
    window, navigation = flow_window()
    dialog = ManageNetworkFlow(navigation, navigation, service, ZT_CONNECTED, show_toast=lambda _m: None)
    dialog.present()
    assert navigation.get_visible_page() is dialog.root  # a page in the window, not a dialog
    assert wait_for(lambda: "Notebook" in texts(dialog.devices))
    assert "Waiting for approval" in texts(dialog.devices)
    approve = next(button for button in _buttons(dialog.devices) if button.get_label() == "Approve")
    approve.emit("clicked")
    assert wait_for(lambda: ("authorize", "8056c2e21c000001", "bbbbbbbbbb", True) in central.calls)

    presented = []
    monkeypatch.setattr(network_common.Adw.AlertDialog, "present", lambda self, parent: presented.append(self))
    assert wait_for(lambda: any(button.get_tooltip_text() == "Remove device" for button in _buttons(dialog.devices)))
    remove = next(button for button in _buttons(dialog.devices) if button.get_tooltip_text() == "Remove device")
    remove.emit("clicked")
    assert presented and not [call for call in central.calls if call[0] == "remove"]
    presented[-1].emit("response", "confirm")
    assert wait_for(lambda: [call for call in central.calls if call[0] == "remove"])
    window.close()


def _buttons(widget):
    stack, found = [widget], []
    while stack:
        current = stack.pop()
        if isinstance(current, Gtk.Button):
            found.append(current)
        child = current.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return found


def test_share_this_computer_without_api_explains_the_console_and_sends_nothing():
    from big_remote_play.ui.network_devices import AddDeviceFlow

    api = FakeTailscaleApi()
    service = FakeService([TS_CONNECTED], ProviderCapabilities(can_join_network=True), tailscale_api=api)
    window, navigation = flow_window()
    dialog = AddDeviceFlow(navigation, navigation, service, TS_CONNECTED, show_toast=lambda _m: None)
    dialog.present()
    assert wait_for(lambda: "Share this computer" in texts(dialog.root_box))
    assert "Add a person to my network" in texts(dialog.root_box)  # the two concepts stay distinct
    page = dialog._share_page()
    assert "Open Tailscale admin console" in texts(page)
    assert api.calls == []
    window.close()


def test_share_this_computer_with_api_creates_a_device_invite_not_a_tailnet_invite():
    from big_remote_play.ui.network_devices import AddDeviceFlow

    api = FakeTailscaleApi()
    service = FakeService([TS_CONNECTED], ProviderCapabilities(can_share_machine=True, can_invite_user=True), tailscale_api=api)
    window, navigation = flow_window()
    dialog = AddDeviceFlow(navigation, navigation, service, TS_CONNECTED, show_toast=lambda _m: None)
    dialog.present()
    assert wait_for(lambda: dialog.capabilities is not None and dialog.capabilities.can_share_machine)
    page = dialog._share_page()
    navigation.push(page)
    entry = next(widget for widget in _walk(page) if isinstance(widget, Adw.EntryRow))
    entry.set_text("not-an-email")
    entry.emit("entry-activated")
    assert api.calls == []
    entry.set_text("friend@example.test")
    entry.emit("entry-activated")
    assert wait_for(lambda: api.calls == [("share", "dev1", "friend@example.test")])
    assert wait_for(lambda: "https://login.tailscale.com/admin/invite/simulated" in texts(page))
    window.close()


def add_device_page(service, status, **kwargs):
    from big_remote_play.ui.network_devices import AddDeviceFlow

    window, navigation = flow_window()
    window.set_default_size(420, 800)
    flow = AddDeviceFlow(navigation, navigation, service, status, show_toast=lambda _m: None, **kwargs)
    flow.present()
    return window, flow


def press(widget, label):
    """What a click does: nothing on a button that is turned off."""
    button = next(item for item in _buttons(widget) if item.get_label() == label)
    if button.is_sensitive():
        button.emit("clicked")
    return button


@pytest.mark.parametrize("ask", ["button", "enter"])
def test_one_invitation_per_request(ask):
    api = FakeTailscaleApi()
    answer = threading.Event()
    asked = []

    def refused(device_id, email=""):
        asked.append(device_id)
        answer.wait(5)
        return "", ApiResult.failure(ApiErrorKind.FORBIDDEN, "", 403)

    works = api.share_device
    api.share_device = refused
    service = FakeService([TS_CONNECTED], ProviderCapabilities(can_share_machine=True), tailscale_api=api)
    window, flow = add_device_page(service, TS_CONNECTED)
    assert wait_for(lambda: flow.capabilities.can_share_machine)
    page = flow._share_page()
    flow.navigation.push(page)
    entry = next(widget for widget in _walk(page) if isinstance(widget, Adw.EntryRow))

    def create():
        if ask == "enter":
            entry.emit("entry-activated")
        else:
            press(page, "Create invitation")

    def rows():
        return [row.get_title() for row in _walk(page) if isinstance(row, Adw.ActionRow)]

    for _press in range(3):
        create()
    assert wait_for(lambda: asked) and "Working…" in rows()
    answer.set()
    assert wait_for(lambda: "Working…" not in rows())
    create()
    assert wait_for(lambda: len(asked) == 2 and "Working…" not in rows())
    assert len(rows()) == 1  # the last answer, not one for each request

    api.share_device = works
    create()
    assert wait_for(lambda: "https://login.tailscale.com/admin/invite/simulated" in texts(page))
    assert rows() == ["Invitation link"]
    window.close()


def test_a_broken_request_is_answered():
    """The worker raised: the saved credential went away between the two pages."""
    service = FakeService([TS_CONNECTED], ProviderCapabilities(can_invite_user=True))
    window, flow = add_device_page(service, TS_CONNECTED)
    assert wait_for(lambda: flow.capabilities.can_invite_user)
    page = flow._invite_page()
    flow.navigation.push(page)
    next(widget for widget in _walk(page) if isinstance(widget, Adw.EntryRow)).set_text("friend@example.test")
    button = press(page, "Send invitation")
    assert wait_for(lambda: "The operation failed." in texts(page))
    assert button.get_sensitive()
    window.close()


class FakeHeadscale:
    def __init__(self):
        self.registered = []

    def users(self):
        return [HeadscaleUser("1", "games")], ApiResult(True, 200)

    def register_node(self, user, key):
        self.registered.append((user, key))
        return ApiResult(True, 200) if len(self.registered) > 1 else ApiResult.failure(ApiErrorKind.NOT_FOUND, "", 404)

    def create_preauth_key(self, user_id):
        return f"hskey-auth-{user_id}", ApiResult(True, 200)


HS_CONNECTED = ProviderStatus(ProviderId.HEADSCALE, ConnectionState.CONNECTED, self_device=TS_CONNECTED.self_device)
HS_API = ProviderCapabilities(can_use_api=True, can_authorize_member=True, can_create_auth_key=True)


def headscale_service(api):
    service = FakeService([HS_CONNECTED], HS_API)
    service.headscale_server = lambda reading=None: "https://vpn.example.test"
    service.headscale_api = lambda server="": api
    return service


def test_approving_a_computer_answers_on_the_page():
    api = FakeHeadscale()
    changed = []
    window, flow = add_device_page(headscale_service(api), HS_CONNECTED, on_changed=lambda: changed.append(True))
    assert wait_for(lambda: "Approve a waiting computer" in texts(flow.root_box))
    entry = next(widget for widget in _walk(flow.root_box) if isinstance(widget, Adw.EntryRow))
    entry.set_text("hskey-authreq-" + "a" * 24)
    press(flow.root_box, "Approve")
    press(flow.root_box, "Approve")
    assert wait_for(lambda: "The server did not find what was requested." in texts(flow.root_box))
    assert len(api.registered) == 1 and entry.get_text() and not changed
    press(flow.root_box, "Approve")
    assert wait_for(lambda: changed)
    assert not entry.get_text() and not entry.get_parent().get_row_at_index(1)
    window.close()


def waiting_devices(central, monkeypatch):
    """Add device of a ZeroTier network whose list is read when the test asks, not by the clock."""
    from big_remote_play.ui import network_devices

    monkeypatch.setattr(network_devices, "MEMBER_POLL_SECONDS", 3600)
    service = FakeService([ZT_CONNECTED], ProviderCapabilities(can_authorize_member=True), central=central)
    window, flow = add_device_page(service, ZT_CONNECTED)
    assert wait_for(lambda: hasattr(flow, "waiting") and flow.waiting.get_mapped())
    return window, flow


@pytest.mark.parametrize("other_window", [False, True], ids=["active", "behind another"])
def test_reading_the_list_again_keeps_the_focus(monkeypatch, other_window):
    central = FakeCentral([CentralMember("bbbbbbbbbb", "Notebook", False)])
    window, flow = waiting_devices(central, monkeypatch)
    assert wait_for(lambda: "Notebook" in texts(flow.waiting))
    approve = next(button for button in _buttons(flow.waiting) if button.get_label() == "Approve")
    assert approve.grab_focus()
    other = Gtk.Window()
    if other_window:
        other.present()
        assert wait_for(lambda: not window.is_active())
    reads = []
    list_members = central.list_members
    central.list_members = lambda network_id: reads.append(network_id) or list_members(network_id)

    def focused_device():
        focus = window.get_focus()
        row = focus.get_ancestor(Adw.PreferencesRow) if focus is not None else None
        return row.get_title() if row is not None else ""

    flow._poll_members()
    assert wait_for(lambda: reads)
    wait_for(lambda: False, timeout=0.2)
    assert window.get_focus() is approve
    central.members.insert(0, CentralMember("dddddddddd", "Tablet", False))
    flow._poll_members()
    assert wait_for(lambda: "Tablet" in texts(flow.waiting))
    assert focused_device() == "Notebook"
    window.close()
    other.destroy()


def test_a_waiting_device_outlives_the_search(monkeypatch):
    from big_remote_play.ui import network_devices

    central = FakeCentral([CentralMember("bbbbbbbbbb", "Notebook", False)])
    window, flow = waiting_devices(central, monkeypatch)
    assert wait_for(lambda: "Notebook" in texts(flow.waiting))
    monkeypatch.setattr(network_devices, "MEMBER_POLL_LIMIT", 0)
    assert flow._poll_members() is False
    assert "Stopped looking for new devices" in texts(flow.waiting)
    assert "Notebook" in texts(flow.waiting)
    press(flow.waiting, "Approve")
    assert wait_for(lambda: "Notebook" not in texts(flow.waiting))
    assert central.calls == [("authorize", "8056c2e21c000001", "bbbbbbbbbb", True)]
    window.close()


def test_an_unread_device_list_says_so(monkeypatch):
    central = FakeCentral([])
    central.list_members = lambda network_id: 1 / 0
    window, flow = waiting_devices(central, monkeypatch)
    assert wait_for(lambda: "The device list could not be read." in texts(flow.waiting))
    window.close()


def test_a_refused_approval_can_be_tried_again(monkeypatch):
    central = FakeCentral([CentralMember("bbbbbbbbbb", "Notebook", False)])
    answer = threading.Event()
    asked = []

    def broken(*args):
        asked.append(args)
        answer.wait(5)
        raise OSError

    central.set_authorized = broken
    window, flow = waiting_devices(central, monkeypatch)
    assert wait_for(lambda: "Notebook" in texts(flow.waiting))
    press(flow.waiting, "Approve")
    button = press(flow.waiting, "Approve")
    assert wait_for(lambda: asked)
    assert not button.is_sensitive() and len(asked) == 1
    answer.set()
    assert wait_for(button.is_sensitive)
    window.close()


@pytest.mark.parametrize("state", ["loading", "no network"])
def test_add_device_messages_are_list_rows(state):
    status = ProviderStatus(ProviderId.ZEROTIER, ConnectionState.DISCONNECTED)
    service = FakeService([status])
    if state == "loading":
        answer = threading.Event()
        service.capabilities = lambda provider: answer.wait(5) and None
    window, flow = add_device_page(service, status)
    title = "Checking what this network allows…" if state == "loading" else "Join or create a network first"
    assert wait_for(lambda: title in texts(flow.root_box))
    row = next(widget for widget in _walk(flow.root_box) if isinstance(widget, Adw.ActionRow))
    assert isinstance(row.get_parent(), Gtk.ListBox)
    if state == "loading":
        answer.set()
    window.close()


@pytest.mark.parametrize("status", [TS_CONNECTED, HS_CONNECTED], ids=["tailscale", "headscale"])
@pytest.mark.parametrize("api", [True, False], ids=["api", "no api"])
def test_one_time_key_follows_the_api(status, api):
    service = headscale_service(FakeHeadscale())
    service._ts_api = SimpleNamespace(create_auth_key=lambda: ("tskey-auth-1", ApiResult(True, 200)))
    if not api:
        service._capabilities = ProviderCapabilities()
    window, flow = add_device_page(service, status)
    if status is TS_CONNECTED:
        assert wait_for(lambda: "Who is the other computer for?" in texts(flow.root_box))
        page = flow._own_computer_page()
        flow.navigation.push(page)
    else:
        assert wait_for(lambda: "Server address" in texts(flow.root_box))
        page = flow.root
    offers = [row for row in _walk(page) if isinstance(row, Adw.ExpanderRow) and row.get_title() == "Without a browser (advanced)"]
    assert len(offers) == int(api)
    if api:
        assert not offers[0].get_expanded()
        press(page, "Create a one-time key")
        assert wait_for(lambda: "Key created" in texts(page))
        key = "tskey-auth-1" if status is TS_CONNECTED else "hskey-auth-1"
        assert key not in texts(page)  # copied, never drawn
        assert page.measure(Gtk.Orientation.HORIZONTAL, -1).minimum <= 360
    window.close()


def _walk(widget):
    stack = [widget]
    while stack:
        current = stack.pop()
        yield current
        child = current.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()


# ── History ───────────────────────────────────────────────────────────────


def test_history_dialog_groups_sessions_and_clears_only_after_confirmation(tmp_path, monkeypatch):
    from big_remote_play.ui import network_common
    from big_remote_play.ui.history_dialog import HistoryDialog

    history = SessionHistory(tmp_path / "sessions.json")
    session = history.start(host_name="Desk <b>PC</b>", host_address="100.64.0.2", port=47989, provider="tailscale", resolution="1920x1080", fps=60)
    history.finish(session)
    window = Adw.ApplicationWindow()
    window.present()
    dialog = HistoryDialog(window, history, on_reconnect=lambda record: None)
    dialog.present()
    assert wait_for(lambda: "Desk <b>PC</b>" in texts(dialog.sessions))
    assert "Tailscale" in texts(dialog.sessions) and "Today" in texts(dialog.sessions)
    presented = []
    monkeypatch.setattr(network_common.Adw.AlertDialog, "present", lambda self, parent: presented.append(self))
    dialog._confirm_clear()
    assert history.sessions()  # nothing removed before confirming
    presented[-1].emit("response", "confirm")
    assert wait_for(lambda: history.sessions() == [])
    window.close()


def test_an_unreadable_history_is_not_shown_as_empty(tmp_path):
    from big_remote_play.ui.history_dialog import HistoryDialog

    path = tmp_path / "sessions.json"
    path.write_text("[1]")
    history = SessionHistory(path)
    assert history.recent_hosts() == []
    window = Adw.ApplicationWindow()
    dialog = HistoryDialog(window, history)
    dialog.present()
    assert wait_for(lambda: "The connection history could not be read" in texts(dialog.sessions))
    assert not dialog.retention.get_visible() and path.read_text() == "[1]"
    history.clear()
    dialog.refresh()
    assert wait_for(lambda: "No connections yet" in texts(dialog.sessions)) and dialog.retention.get_visible()
    window.destroy()


def test_opening_the_history_saves_no_choice(tmp_path, monkeypatch):
    from big_remote_play.ui.history_dialog import HistoryDialog

    history = SessionHistory(tmp_path / "sessions.json")
    history.set_retention(30)
    saved = []
    monkeypatch.setattr(history, "set_retention", saved.append)
    window = Adw.ApplicationWindow()
    dialog = HistoryDialog(window, history)
    dialog.present()
    assert wait_for(lambda: "No connections yet" in texts(dialog.sessions))
    assert dialog.retention.get_selected() == 0 and saved == []
    window.destroy()


def test_a_retention_that_cannot_be_saved_goes_back(tmp_path, monkeypatch):
    from big_remote_play.private_network import history as history_module
    from big_remote_play.ui.history_dialog import HistoryDialog

    def full(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(history_module, "secure_write_text", full)
    window = Adw.ApplicationWindow()
    dialog = HistoryDialog(window, SessionHistory(tmp_path / "sessions.json"))
    dialog.present()
    assert wait_for(lambda: "No connections yet" in texts(dialog.sessions))
    before = dialog.retention.get_selected()
    dialog.retention.set_selected(2)
    assert wait_for(lambda: "This choice could not be saved." in texts(dialog.toasts))  # in the dialog, not behind it
    assert dialog.retention.get_selected() == before
    window.destroy()


# ── Connect and Share integration ─────────────────────────────────────────


from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture


def test_connect_lists_private_network_peers_with_readiness(ui, tmp_path):
    service = FakeService([TS_CONNECTED], history=SessionHistory(tmp_path / "s.json"))
    service_module.set_default_factory(lambda: service)
    guest = ui.guest_view
    guest.update_hosts_list([{"name": "lan-pc", "ip": "192.168.1.5", "port": 47989}])
    guest.refresh_private_hosts()
    assert wait_for(lambda: len(guest.listed_hosts()) == 3)
    hosts = guest.listed_hosts()
    cards = [texts(guest.host_card(index)) for index in range(3)]
    assert hosts[0]["name"] == "lan-pc"  # local discovery keeps its place
    assert "Tailscale" in cards[1] and "Sharing found" in cards[1]
    assert "Offline" in cards[2]
    assert hosts[1]["provider"] == "tailscale"
    # The address is technical: in the tooltip, not on the card.
    assert "192.168.1.5" not in cards[0] and "192.168.1.5" in guest.host_card(0).get_tooltip_text()


def test_connect_records_only_streams_that_started_and_offers_them_again(ui, tmp_path):
    history = SessionHistory(tmp_path / "s.json")
    service = FakeService([TS_CONNECTED], history=history)
    service_module.set_default_factory(lambda: service)
    guest = ui.guest_view
    guest.moonlight = SimpleNamespace(wait_for_stream=lambda timeout: True, process=None)
    guest.is_connected = True
    guest._record_session_start({"name": "notebook", "ip": "100.64.0.2", "port": 47989, "provider": "tailscale"}, {"resolution": "1920x1080", "fps": "60", "bitrate": 20000})
    assert wait_for(lambda: bool(guest._session_id))
    guest.moonlight.process = None
    guest._record_session_end()
    assert wait_for(lambda: history.sessions() and history.sessions()[0].ended_at is not None)
    record = history.sessions()[0]
    assert record.provider == "tailscale" and record.resolution == "1920x1080" and record.fps == 60
    assert wait_for(lambda: guest.recent_group.get_visible())
    assert "notebook" in texts(guest.recent_group)


def test_a_moonlight_window_without_a_stream_is_not_recorded(ui, tmp_path):
    """Moonlight stays open on an error while nothing streams."""
    history = SessionHistory(tmp_path / "s.json")
    service_module.set_default_factory(lambda: FakeService([TS_CONNECTED], history=history))
    guest = ui.guest_view
    guest.moonlight = SimpleNamespace(wait_for_stream=lambda timeout: False, process=None)
    guest._record_session_start({"name": "notebook", "ip": "100.64.0.2", "port": 47989, "provider": "tailscale"}, {"resolution": "1920x1080", "fps": "60", "bitrate": 20000})
    wait_for(lambda: False, timeout=0.5)
    assert guest._session_id == "" and history.sessions() == []


def test_share_shows_the_private_address_only_while_sharing(ui):
    service = FakeService([TS_CONNECTED])
    service_module.set_default_factory(lambda: service)
    host = ui.host_view
    host.is_hosting = True
    host._refresh_internet_access()
    assert wait_for(lambda: host.internet_access_group.get_visible())
    content = texts(host.internet_access_group)
    assert "game-pc.tail0.ts.net" in content and "100.64.0.1" in content
    host.is_hosting = False
    host.sync_ui_state()
    assert not host.internet_access_group.get_visible()


class HubService(FakeService):
    """FakeService that records the one-click actions the hub may take."""

    def __init__(self, statuses=(), *, internet=True, recent=(), after_action=None, **kwargs):
        super().__init__(statuses, **kwargs)
        self.internet = internet
        self.recent = list(recent)
        self.after_action = after_action
        self.calls = []

    def internet_available(self):
        return self.internet

    def recent_hosts(self, limit=5):
        return self.recent[:limit]

    def _act(self, name, provider):
        self.calls.append((name, provider))
        if self.after_action is not None:
            self._statuses[provider] = self.after_action
        return True

    def turn_on(self, provider):
        return self._act("turn_on", provider)

    def start_service(self, provider):
        return self._act("start_service", provider)


def test_the_join_form_uses_the_network_code(ui, navigator):
    from big_remote_play.ui.private_network_view import ConnectPage

    zerotier = ConnectPage("zerotier", ui, navigator=navigator)
    assert zerotier._e_netid.get_title() == "Network code"
    tailscale = ConnectPage("tailscale", ui, navigator=navigator)
    log_buttons = [button for button in _buttons(tailscale) if button.get_tooltip_text()]
    assert any(button.get_tooltip_text() == "Connection Log" for button in log_buttons)


def test_api_error_is_explained_without_leaking_detail_secrets():
    from big_remote_play.ui.network_common import api_error_message, technical_detail

    result = ApiResult.failure(ApiErrorKind.AUTH, "token tskey-api-kSECRET-x rejected", 401)
    assert "refused" in api_error_message(result)
    assert "SECRET" not in technical_detail(result)


def test_zerotier_add_device_offers_the_network_id_as_text_and_qr_code():
    from big_remote_play.ui.network_devices import AddDeviceFlow

    service = FakeService([ZT_CONNECTED], ProviderCapabilities(can_join_network=True))
    window, navigation = flow_window()
    dialog = AddDeviceFlow(navigation, navigation, service, ZT_CONNECTED, show_toast=lambda _m: None)
    dialog.present()
    # Shown in groups of four to read aloud; the QR code and the copy keep the exact ID.
    assert wait_for(lambda: "8056 c2e2 1c00 0001" in texts(dialog.root_box))
    qr_buttons = [button for button in _buttons(dialog.root_box) if button.get_label() == "QR code"]
    assert len(qr_buttons) == 1
    qr_buttons[0].emit("clicked")
    shown = window.get_visible_dialog()
    assert shown is not None and any(getattr(widget, "_brp_qr_text", "") == "8056c2e21c000001" for widget in _walk(shown))
    shown.close()
    window.close()


class FakeMoonlight:
    def __init__(self, streams: bool):
        self.streams = streams
        self.connected_to = None
        self.process = None
        self.disconnected = False

    def connect(self, ip, **kwargs):
        self.connected_to = ip
        return True

    def wait_for_stream(self, timeout):
        return self.streams

    def is_connected(self):
        return self.connected_to is not None and not self.disconnected

    def disconnect(self):
        self.disconnected = True
        return True

    def pair(self, *args, **kwargs):
        return False


@pytest.mark.parametrize(
    "answers,certificate,streams,expected",
    [
        (False, "", False, "unreachable"),
        (True, "", False, "pairing"),
        (True, "@ByteArray(CERT)", True, "streaming"),
        (True, "@ByteArray(CERT)", False, "pair_again"),
    ],
)
def test_connect_decides_with_fast_real_signals(ui, monkeypatch, answers, certificate, streams, expected):
    """Reachability from /serverinfo, pairing from Moonlight's stored certificate,
    success only when video starts — never from the slow `moonlight list`."""
    from big_remote_play.private_network import diagnostics
    from big_remote_play.utils import moonlight_config

    monkeypatch.setattr(
        diagnostics,
        "probe_sunshine",
        lambda address, port, **kw: SimpleNamespace(answered=answers, listening=answers, uniqueid="UUID-1" if answers else "", tcp="open" if answers else "timeout", codec_modes=-1),
    )
    monkeypatch.setattr(moonlight_config, "paired_host_certificate", lambda address, paths=None, uuid="": certificate if uuid in ("", "UUID-1") else "")
    guest = ui.guest_view
    guest.moonlight = FakeMoonlight(streams)
    outcomes = []
    # A private-network host offers Diagnose along with the explanation.
    monkeypatch.setattr(guest, "show_diagnosable_error", lambda host, message: outcomes.append("unreachable"))
    monkeypatch.setattr(guest, "start_pairing_flow", lambda host, attempt=None: outcomes.append("pairing"))
    monkeypatch.setattr(guest, "show_pair_again_dialog", lambda host: outcomes.append("pair_again"))
    monkeypatch.setattr(guest, "_record_session_start", lambda host, requested: outcomes.append("streaming"))
    guest.connect_to_host({"name": "desk", "ip": "100.64.0.2", "port": 47989, "provider": "tailscale"})
    assert wait_for(lambda: bool(outcomes))
    assert outcomes == [expected]
    if expected == "pair_again":
        assert guest.moonlight.disconnected  # the error window is closed, not left behind


def test_status_polling_checks_only_the_services_the_page_shows(ui, monkeypatch):
    """The sidebar used to start five probes every 3 s on every page."""
    probed = []
    for name in ("sunshine", "moonlight", "tailscale", "zerotier"):
        monkeypatch.setattr(ui.system_check, f"is_{name}_running", lambda n=name: probed.append(n) or True)
    monkeypatch.setattr(ui, "is_active", lambda: True)
    if ui._status_timer_id is None:  # a real source: closing the window removes it
        ui._status_timer_id = GLib.timeout_add_seconds(3600, lambda: True)
    ui._home_role = "guest"
    ui._service_running.update({"sunshine": False, "moonlight": False})  # both read once already
    ui.navigate_to("vpn_selector")
    ui._activity_ticks = 0  # the next two ticks are ordinary ones
    ui._polling_status = False
    ui.p_check()
    # Only the visible streaming card's component; the network methods come
    # from the private-network overview, not from process probes.
    assert wait_for(lambda: probed == ["moonlight"])
    assert wait_for(lambda: not ui._polling_status)
    ui.navigate_to("host")
    ui.p_check()
    assert wait_for(lambda: probed == ["moonlight", "sunshine"])
    assert wait_for(lambda: not ui._polling_status)
    # Every third tick both programs, for the Share and Connect states in the sidebar.
    ui.p_check()
    assert wait_for(lambda: probed == ["moonlight", "sunshine", "sunshine", "moonlight"])
    assert wait_for(lambda: not ui._polling_status)
    assert "tailscale" not in probed and "zerotier" not in probed


def test_simple_join_pages_ask_for_one_thing_in_plain_words(ui, navigator):
    import big_remote_play.ui.private_network_view as pnv

    zerotier = pnv.ConnectPage("zerotier", ui, navigator=navigator)
    content = texts(zerotier)
    assert "Type the network code you received." in content
    assert "The person who created the network gives you this code." in content
    assert "ZeroTier Central" not in content  # the website route is an Advanced-mode detail
    zerotier._e_netid.set_text("8056 c2e2-1c00 0001")
    joined = []
    zerotier._join_zerotier = joined.append
    zerotier._on_connect()
    assert joined == ["8056c2e21c000001"]  # spaces and dashes from a copied code are ignored


def test_a_failed_pairing_explains_and_offers_to_try_again(ui, monkeypatch):
    """After Sunshine refused a retry ("a pairing session already exists"), the
    game PC clears the abandoned attempt within seconds; trying again works."""
    guest = ui.guest_view
    attempts = []

    class Moonlight(FakeMoonlight):
        def pair(self, host_ip, on_pin_callback=None, *, port=47989, cancel_event=None):
            attempts.append(host_ip)
            if on_pin_callback:
                on_pin_callback("1234")
            return False

    guest.moonlight = Moonlight(False)
    guest.start_pairing_flow({"name": "desk", "ip": "100.64.0.2", "port": 47989})
    assert wait_for(lambda: ui.get_visible_dialog() is not None and ui.get_visible_dialog().has_response("retry"))
    dialog = ui.get_visible_dialog()
    assert "already exists" in dialog.get_body() and "Share" in dialog.get_body()
    dialog.emit("response", "retry")
    dialog.close()
    assert wait_for(lambda: len(attempts) == 2)


# ── a missing client is installed before signing in ───────────────────────


def _tailscale_missing(monkeypatch, installed: set[str]):
    from big_remote_play.utils import dependencies

    monkeypatch.setattr(dependencies, "_AUDIT", lambda ids: [dependencies.ComponentState(i, i in installed) for i in ids])
    plan = dependencies.InstallPlan("pamac", ("pamac", "install", "--no-confirm", "tailscale"), ("tailscale",), ("tailscale",), ("tailscaled",))
    monkeypatch.setattr(dependencies, "_PLAN", lambda ids: plan)
    started: list[str] = []

    def run(plan, *, on_line=None, start_unit=None, probe=None):
        installed.update(plan.components)
        started.extend(plan.units)
        return dependencies.InstallOutcome(tuple(probe(plan.components)), 0)

    monkeypatch.setattr(dependencies, "_RUN", run)
    return started


def test_browser_sign_in_is_not_offered_while_tailscale_is_missing(ui, navigator, monkeypatch):
    import big_remote_play.ui.private_network_view as pnv

    _tailscale_missing(monkeypatch, set())
    page = pnv.ConnectPage("tailscale", ui, navigator=navigator)
    assert wait_for(lambda: page._install_slot.get_visible())
    assert not page._connect_form.get_visible()
    content = texts(page._install_slot)
    assert "Tailscale is not installed yet" in content and "Install and continue" in content and "Not now" in content


def test_after_installing_tailscale_the_sign_in_starts_by_itself(ui, navigator, monkeypatch):
    import big_remote_play.ui.private_network_view as pnv

    started = _tailscale_missing(monkeypatch, set())
    signed_in = []
    monkeypatch.setattr(pnv.ConnectPage, "_sign_in_with_browser", lambda self: signed_in.append(True))
    page = pnv.ConnectPage("tailscale", ui, navigator=navigator)
    assert wait_for(lambda: page._install_slot.get_visible())
    section = page._install_slot.get_first_child()
    assert wait_for(lambda: section.checklist.button.get_visible())
    section.checklist.button.emit("clicked")
    assert wait_for(lambda: bool(signed_in), timeout=5)
    assert started == ["tailscaled"]  # its service was started for the sign-in
    assert page._connect_form.get_visible() and not page._install_slot.get_visible()
    assert len(signed_in) == 1
