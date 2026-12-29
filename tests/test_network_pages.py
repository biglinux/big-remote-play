"""What the connection pages say and do when something fails, waits or is left.

Services are fakes built on the offline service (see test_connect_your_devices);
no VPN client, browser, API or keyring is reached.
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

import big_remote_play.ui.private_network_view as pnv
from big_remote_play.private_network import service as service_module
from big_remote_play.private_network.http import ApiResult
from big_remote_play.private_network.models import ConnectionState as S
from big_remote_play.private_network.models import ProviderId as P
from big_remote_play.private_network.models import ProviderStatus
from big_remote_play.ui import main_window, network_common, vpn_accounts_dialog
from big_remote_play.ui.components import WrapRow
from big_remote_play.utils.vpn_accounts import CommandResult, TailscaleConnection, TailscaleProfile, TailscaleProfiles, ZeroTierNetworks
from test_connect_cards import CardService, hub
from test_connect_your_devices import TS_CONNECTED, TS_OFF, ZT_CONNECTED, Service, buttons, open_page, texts, wait
from test_private_network_ui import _tailscale_missing
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture

LOGIN = "https://login.tailscale.com/a/abc"


class WaitingSignIn:
    """A sign-in that waits for the browser until it is cancelled or released."""

    def __init__(self, _system_check=None):
        self.asked = threading.Event()
        self.go_on = threading.Event()
        self.cancelled = threading.Event()
        self.result = TailscaleConnection(False, "NeedsLogin", auth_url=LOGIN)
        self.stoppable = True

    def connect_tailscale(self, *, add_account, on_auth_url, on_output):
        self.asked.set()
        self.go_on.wait(5)
        on_auth_url(LOGIN)
        return self.result

    def cancel_sign_in(self):
        self.cancelled.set()
        return self.stoppable

    def list_tailscale_profiles(self):
        return SimpleNamespace(selected=None)


@pytest.fixture
def sign_in(ui, monkeypatch, tmp_path):
    """The Tailscale set-up page with a sign-in that has just been started."""
    _tailscale_missing(monkeypatch, {"tailscale"})
    monkeypatch.setattr(pnv, "HISTORY_FILE", str(tmp_path / "history.json"))
    monkeypatch.setattr(pnv, "provider_connected", lambda *_args: False)
    manager = WaitingSignIn()
    monkeypatch.setattr(pnv, "VPNAccountManager", lambda _check: manager)
    opened, toasts = [], []
    monkeypatch.setattr(pnv, "open_uri", lambda _widget, url: opened.append(url))
    monkeypatch.setattr(ui, "show_toast", toasts.append)
    owner = open_page(ui, Service([TS_OFF]))
    owner.show_setup()
    page = ui.network_navigation.find_page("setup").get_child()
    page._btn_connect.emit("clicked")
    assert manager.asked.wait(5)
    yield SimpleNamespace(page=page, manager=manager, opened=opened, toasts=toasts, navigation=ui.network_navigation)
    manager.go_on.set()


def test_the_client_has_the_last_word_on_a_sign_in(sign_in):
    """A reachable sign-in address is not membership."""
    sign_in.manager.go_on.set()
    assert wait(lambda: sign_in.toasts)
    assert sign_in.opened == [LOGIN]
    assert sign_in.toasts == ["Sign-in was not completed in the browser."]
    assert sign_in.page._btn_connect.get_sensitive() and not sign_in.page._btn_cancel.get_visible()


def test_leaving_the_page_ends_the_sign_in(sign_in):
    sign_in.navigation.pop()
    assert sign_in.manager.cancelled.wait(2)
    sign_in.manager.go_on.set()
    assert not wait(lambda: sign_in.opened or sign_in.toasts, timeout=0.5)


def test_closing_the_window_ends_the_sign_in(ui, sign_in):
    ui._shutdown_resources()
    assert sign_in.manager.cancelled.is_set()


def test_a_sign_in_can_be_cancelled_on_its_page(sign_in):
    page = sign_in.page
    assert page._btn_cancel.get_visible()
    page._btn_cancel.emit("clicked")
    assert sign_in.manager.cancelled.is_set()
    sign_in.manager.go_on.set()
    assert not wait(lambda: sign_in.opened or sign_in.toasts, timeout=0.5)
    assert page._btn_connect.get_sensitive() and page._c_lbl.get_label() == "Sign in with browser"
    assert not page._btn_cancel.get_visible() and not page._c_spinner.get_visible()


def test_an_administrator_sign_in_is_not_called_cancelled(sign_in):
    sign_in.manager.stoppable = False
    page = sign_in.page
    page._btn_cancel.emit("clicked")
    assert wait(lambda: "runs as administrator" in texts(page._c_progress))
    assert not page._btn_connect.get_sensitive() and not page._btn_cancel.get_visible()
    sign_in.manager.go_on.set()
    assert wait(page._btn_connect.get_sensitive)
    assert sign_in.opened == [] and sign_in.toasts == []
    assert "Sign-in cancelled." in texts(page._c_progress)


def test_an_account_that_needs_sign_in_shows_the_form_as_new(sign_in):
    page = sign_in.page
    title, description = page._c_title.get_label(), page._c_description.get_label()
    sign_in.manager.result = TailscaleConnection(True, "Running")
    sign_in.manager.go_on.set()
    assert wait(lambda: page._c_title.get_label() == "Already connected")
    page._reprobe()  # an account was chosen that is signed out
    assert wait(page._connect_form.get_visible)
    assert (page._c_title.get_label(), page._c_description.get_label()) == (title, description)
    assert page._c_lbl.get_label() == "Sign in with browser"


def test_the_focus_returns_to_the_sign_in_button(sign_in):
    page = sign_in.page
    page.get_root().present()
    assert wait(page._btn_connect.get_mapped)
    page.get_root().set_focus(None)
    sign_in.manager.go_on.set()
    assert wait(lambda: page.get_root().get_focus() is page._btn_connect)


def test_cancel_has_the_focus_while_signing_in(ui, sign_in):
    page = sign_in.page
    ui.present()
    assert wait(page._btn_cancel.get_mapped)
    page._show_signing_in(False)
    assert page._btn_connect.grab_focus() and ui.get_focus() is page._btn_connect
    page._show_signing_in(True)
    assert ui.get_focus() is page._btn_cancel


def test_a_refused_permission_is_the_reason_given(sign_in):
    sign_in.manager.result = TailscaleConnection(False, "Stopped", detail="Access denied: prefs write access denied", denied=True)
    sign_in.manager.go_on.set()
    assert wait(lambda: sign_in.toasts)
    assert "permission" in sign_in.toasts[0]
    assert wait(lambda: "prefs write access denied" in texts(sign_in.page._c_progress))


def test_leaving_the_zerotier_page_ends_the_join(ui, monkeypatch, tmp_path):
    _tailscale_missing(monkeypatch, {"zerotier"})
    monkeypatch.setattr(pnv, "HISTORY_FILE", str(tmp_path / "history.json"))
    monkeypatch.setattr(pnv, "provider_connected", lambda *_args: False)
    owner = open_page(ui, Service([ZT_CONNECTED]), "zerotier")
    owner.show_setup()
    panel = ui.network_navigation.find_page("setup").get_child()._zt_panel
    started, seen = threading.Event(), []

    class Joiner:
        def join(self, network_id, *, report, cancelled):
            started.set()
            wait_until = threading.Event()
            while not cancelled() and len(seen) < 500:
                seen.append(False)
                wait_until.wait(0.01)
            seen.append(cancelled())
            return pnv_snapshot(network_id)

    def pnv_snapshot(network_id):
        from big_remote_play.private_network.zerotier_join import JoinPhase, JoinSnapshot

        return JoinSnapshot(JoinPhase.CONNECTED, network_id=network_id)

    toasts = []
    monkeypatch.setattr(ui, "show_toast", toasts.append)
    panel._joiner_factory = Joiner
    panel.join("8056c2e21c000001")
    assert started.wait(2)
    ui.network_navigation.pop()
    assert wait(lambda: seen and seen[-1])
    assert not wait(lambda: toasts, timeout=0.3)


def test_a_server_of_its_own_makes_a_saved_network_headscale(monkeypatch, tmp_path):
    saved = tmp_path / "history.json"
    monkeypatch.setattr(pnv, "HISTORY_FILE", str(saved))
    entries = [{"id": 1, "vpn": "tailscale", "domain": "tailscale.com"}, {"id": 2, "vpn": "tailscale", "domain": "vpn.example.test"}, {"id": 3, "vpn": "tailscale", "domain": "https://["}]
    saved.write_text(json.dumps({"history": entries}))
    assert [(entry["vpn"], entry["domain"]) for entry in pnv._load_history()] == [("tailscale", "tailscale.com"), ("headscale", "vpn.example.test"), ("headscale", "https://[")]


# ── the cards ─────────────────────────────────────────────────────────────


def test_a_failure_is_forgotten_once_the_connection_is_up(ui):
    service = CardService([TS_OFF], fail={P.TAILSCALE})
    page = hub(ui, service)
    card = page.cards[P.TAILSCALE]
    card.switch.set_active(True)
    assert wait(lambda: not card.busy)
    assert "Could not connect" in texts(card)
    service._statuses[P.TAILSCALE] = TS_CONNECTED
    page.refresh()
    assert wait(lambda: card.switch.get_active())
    assert "Could not connect" not in texts(card) and "See what happened" not in texts(card)


def test_see_what_happened_opens_a_page_that_says_it(ui):
    service = CardService([TS_OFF], fail={P.TAILSCALE})
    card = hub(ui, service).cards[P.TAILSCALE]
    card.switch.set_active(True)
    assert wait(lambda: not card.busy)
    card.body.emit("clicked")
    opened = ui.provider_page
    assert opened.failed_row.get_visible() and "could not be started" in opened.failed_row.get_title()
    service._statuses[P.TAILSCALE] = TS_CONNECTED
    opened.refresh()
    assert wait(lambda: not opened.failed_row.get_visible())


def test_changing_your_mind_puts_the_zerotier_switch_back(ui, monkeypatch):
    dialogs = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda self, _parent: dialogs.append(self))
    service = CardService([ZT_CONNECTED])
    card = hub(ui, service).cards[P.ZEROTIER]
    card.switch.set_active(False)
    [dialog] = dialogs
    dialog.emit("response", "cancel")
    assert card.switch.get_active() and card.switch.get_state() and service.calls == []


# ── a method's page ───────────────────────────────────────────────────────


def test_an_unreadable_state_is_said_once_and_in_its_place(ui, monkeypatch):
    toasts = []
    monkeypatch.setattr(ui, "show_toast", toasts.append)

    class Broken(Service):
        reads = 0

        def status(self, provider):
            self.reads += 1
            raise RuntimeError("no")

    service = Broken()
    service_module.set_default_factory(lambda: service)
    page = ui.open_provider("tailscale")
    for _tick in range(3):
        page._tick()
        assert wait(lambda: "could not be read" in page.connection_row.get_title())
    assert toasts == []
    assert page.connection_button.get_visible() and page.connection_label.get_label() == "Try again"
    read = service.reads
    page.connection_button.emit("clicked")
    assert wait(lambda: service.reads > read)


def test_an_unreadable_state_does_not_stay_connected(ui):
    service = Service([TS_CONNECTED])
    page = open_page(ui, service)
    assert wait(page.ready.get_visible)

    def broken(_provider):
        raise RuntimeError("no")

    service.status = broken
    page.refresh()
    assert wait(lambda: "could not be read" in page.connection_row.get_title())
    assert "Connected" not in texts(page.badge_slot) and not page.ready.get_visible()
    assert ui.header_context_specs["network"][1] == "Needs attention"


def test_the_regular_reading_leaves_the_focus_on_a_button(ui):
    page = open_page(ui, Service([TS_CONNECTED]))
    assert wait(page.ready.get_visible)
    button = page.ready_buttons.get_first_child().get_child()
    button.grab_focus()
    page._apply_status(page.status)
    assert ui.get_focus() is button and button.get_root() is ui


def test_two_actions_at_once_are_both_answered(ui, monkeypatch):
    toasts: list[str] = []
    monkeypatch.setattr(ui, "show_toast", toasts.append)
    page = open_page(ui, Service([TS_CONNECTED]))
    go_on = threading.Event()
    page._action_worker.submit(lambda: go_on.wait(5), lambda _value: toasts.append("first"), keep_previous=True)
    page._background(lambda _service: True, "second", "refused")
    assert wait(lambda: "second" in toasts)
    go_on.set()
    assert wait(lambda: "first" in toasts)


def test_the_focus_returns_after_the_connection_action(ui, monkeypatch):
    monkeypatch.setattr(ui, "show_toast", lambda _text: None)
    page = open_page(ui, Service([TS_CONNECTED]))
    ui.present()
    assert wait(page.connection_button.get_mapped)
    page._set_busy(True)
    ui.set_focus(None)
    page._set_busy(False)
    assert ui.get_focus() is page.connection_button


def test_a_server_removed_with_its_record_left_is_told(ui, monkeypatch):
    import big_remote_play.ui.network_common as common
    from big_remote_play.private_network.headscale_server import HelperResult, LocalServer, SetupStore

    def read_only(_store):
        raise OSError("read-only file system")

    monkeypatch.setattr(common, "confirm", lambda parent, heading, body, action, run: run())
    monkeypatch.setattr(LocalServer, "run", lambda self, command: HelperResult(True, "ok"))
    monkeypatch.setattr(SetupStore, "clear", read_only)
    toasts: list[str] = []
    monkeypatch.setattr(ui, "show_toast", toasts.append)
    open_page(ui, Service([ProviderStatus(P.HEADSCALE, S.CONNECTED)]), "headscale")._confirm_unconfigure()
    assert wait(lambda: ui.get_visible_dialog() is not None)
    dialog = ui.get_visible_dialog()
    assert dialog.get_heading() == "The server setup was removed." and str(SetupStore().path) in dialog.get_body()
    assert toasts == []
    dialog.force_close()


@pytest.mark.parametrize("approved", [True, False])
def test_a_new_network_says_when_this_computer_waits_for_approval(ui, monkeypatch, approved):
    from big_remote_play.ui import provider_page

    monkeypatch.setattr(provider_page.time, "sleep", lambda _seconds: None)
    toasts: list[str] = []
    monkeypatch.setattr(ui, "show_toast", toasts.append)
    central = SimpleNamespace(
        create_network=lambda name, _subnet: (SimpleNamespace(network_id="8056c2e21c0000aa", name=name), ApiResult(True, 200)),
        set_authorized=lambda *_args: ApiResult(approved, 200 if approved else 403),
        list_members=lambda _network_id: ([], ApiResult(True, 200)),
        network_console_url=lambda _network_id: "https://my.zerotier.com",
    )
    service = Service([ZT_CONNECTED], central=central)
    service.join_zerotier = lambda _network: CommandResult(0)
    service.manager = SimpleNamespace(zerotier_info=lambda: SimpleNamespace(address="aaaaaaaaaa"), set_zerotier_name=lambda *_args: None)
    open_page(ui, service, "zerotier")._run_create("Games")
    assert wait(lambda: toasts)
    assert ("still needs approval" in toasts[0]) is not approved


def test_a_network_created_but_not_joined_offers_to_join_it(ui, monkeypatch):
    code = "8056c2e21c0000aa"
    dialogs, toasts = [], []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda self, _parent: dialogs.append(self))
    monkeypatch.setattr(ui, "show_toast", toasts.append)

    class Central:
        def create_network(self, name, _subnet):
            return SimpleNamespace(network_id=code, name=name), ApiResult(True, 200)

        def list_members(self, _network_id):
            return [], ApiResult(True, 200)

        def network_console_url(self, _network_id):
            return "https://my.zerotier.com"

    service = Service([ZT_CONNECTED], central=Central())
    service.join_zerotier = lambda _network: CommandResult(1, "refused")
    service.manager = SimpleNamespace(zerotier_info=lambda: SimpleNamespace(address=""), set_zerotier_name=lambda *_args: None)
    page = open_page(ui, service, "zerotier")
    page._run_create("Games")
    assert wait(lambda: dialogs)
    assert code in dialogs[0].get_body() and "Network created" not in toasts
    asked = []
    monkeypatch.setattr(page, "show_setup", lambda **kwargs: asked.append(kwargs))
    dialogs[0].emit("response", "confirm")
    assert asked == [{"prefill": {"vpn": "zerotier", "network_id": code}}]


def test_the_server_details_show_where_headscale_listens(ui):
    page = open_page(ui, Service([ProviderStatus(P.HEADSCALE, S.CONNECTED)]), "headscale")
    progress = SimpleNamespace(started=True, complete=True, local_listen="127.0.0.1:18080")
    page._show_headscale_server(("https://vpn.example.test", True, {"headscale": "active"}, progress))
    assert "127.0.0.1:18080" in texts(page.headscale_group)


@pytest.mark.parametrize("width, narrow", [(300, True), (700, False)])
def test_controls_go_under_the_text_only_in_a_narrow_row(width, narrow):
    row = WrapRow(
        "Sunshine rejected the saved password", "Sharing works, but this app cannot approve devices.", Gtk.Box(), [Gtk.Label(label="Needs attention"), Gtk.Button(label="Enter the password")]
    )
    minimum = row.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
    assert minimum <= 300
    window = Gtk.Window(child=Gtk.ListBox(), default_width=width, default_height=500)
    window.get_child().append(row)
    window.set_size_request(width, -1)
    window.present()
    title = next(widget for widget in _walk(row) if isinstance(widget, Gtk.Label) and widget.get_label().startswith("Sunshine rejected"))
    button = next(widget for widget in _walk(row) if isinstance(widget, Gtk.Button))
    assert wait(lambda: title.get_width() > 0)
    assert title.get_width() >= 180
    below = button.compute_point(row, _origin())[1].y >= title.compute_point(row, _origin())[1].y + title.get_height()
    assert below is narrow
    window.destroy()


def _walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from _walk(child)
        child = child.get_next_sibling()


def _origin():
    from gi.repository import Graphene

    return Graphene.Point.zero()


@pytest.mark.parametrize("width", [360, 700])
def test_enter_never_confirms_a_question_by_itself(width):
    window = Adw.Window(content=Gtk.Box(), default_width=width, default_height=600)
    window.present()
    asked = []
    dialog = network_common.confirm(window, "Remove this device?", "It must be added again.", "Remove", lambda: asked.append(True))
    assert wait(lambda: dialog.get_mapped() and window.get_focus() is not None)
    window.get_focus().activate()
    assert wait(lambda: not dialog.get_mapped()) and not asked
    window.destroy()


def test_a_name_can_be_typed_at_once(ui):
    ui.present()
    dialog = network_common.ask_name(ui, "Rename", "", "PC", print)
    entry = dialog.get_extra_child()
    assert wait(lambda: ui.get_focus() is not None and ui.get_focus().is_ancestor(entry))
    assert entry.get_selection_bounds() == (0, 2)
    dialog.force_close()


# ── the accounts ──────────────────────────────────────────────────────────

PROFILES = TailscaleProfiles((TailscaleProfile("one", "me@example.com", "me.ts.net", selected=True), TailscaleProfile("two", "maria@example.com", "maria.ts.net")), switching_supported=True)


class Accounts:
    def __init__(self, profiles=PROFILES, networks=None):
        self.profiles, self.networks = profiles, networks or ZeroTierNetworks(())
        self.names = []
        self.switching = threading.Event()
        self.switching.set()
        self.switched: list[str] = []
        self.answer = CommandResult(1, "", "refused")

    def list_tailscale_profiles(self):
        if isinstance(self.profiles, Exception):
            raise self.profiles
        return self.profiles

    def list_zerotier_networks(self, *, allow_privileged=False):
        return self.networks

    def switch_tailscale_profile(self, profile_id):
        self.switched.append(profile_id)
        self.switching.wait(5)
        return self.answer

    def set_tailscale_metadata(self, profile_id, *, friendly_name):
        self.names.append((profile_id, friendly_name))


def accounts_group(manager, toasts, changed=lambda: None):
    from big_remote_play.ui.tailscale_accounts import TailscaleAccountsGroup

    group = TailscaleAccountsGroup(lambda: manager, on_another_tailnet=lambda: None, on_changed=changed, show_toast=toasts.append)
    group.refresh()
    return group


def accounts_page(ui, manager, toasts, navigation=None):
    nothing = lambda: None
    page = vpn_accounts_dialog.VPNAccountsDialog(ui, manager, on_add_tailscale=nothing, on_add_headscale=nothing, on_join_zerotier=nothing, show_toast=toasts.append, navigation=navigation)
    page.refresh()
    return page


def test_accounts_that_cannot_be_read_are_not_called_missing(ui):
    manager = Accounts(TailscaleProfiles((), switching_supported=False, error="failed to connect to local tailscaled"), ZeroTierNetworks((), error="connection refused"))
    group = accounts_group(manager, [])
    page = accounts_page(ui, manager, [])
    assert wait(lambda: "could not be read" in texts(group) and "could not be read" in texts(page.content))
    for shown in (texts(group), texts(page.content)):
        assert "No account found" not in shown and "No network found" not in shown and "failed to connect to local tailscaled" in shown
    assert "connection refused" in texts(page.content)
    manager.profiles = PROFILES
    buttons(group, "Try again")[0].emit("clicked")
    assert wait(lambda: "maria.ts.net" in texts(group))


def test_a_crash_while_listing_does_not_load_for_ever(ui):
    page = accounts_page(ui, Accounts(RuntimeError("broken")), [])
    assert wait(lambda: "could not be read" in texts(page.content))
    assert "Loading" not in texts(page.content)


def test_a_refused_switch_is_told_after_the_list_was_read_again(ui):
    toasts: list[str] = []
    manager = Accounts()
    group = accounts_group(manager, toasts)
    assert wait(lambda: buttons(group, "Switch"))
    manager.switching.clear()
    buttons(group, "Switch")[0].emit("clicked")
    group.refresh()
    manager.switching.set()
    assert wait(lambda: len(toasts) == 2)
    assert "did not accept" in toasts[1] and group.get_sensitive()


@pytest.mark.parametrize("place", ["set-up page", "accounts page"])
def test_an_account_is_switched_once_per_request(ui, place):
    toasts: list[str] = []
    manager = Accounts()
    manager.answer = CommandResult(1, "", "refused for tskey-api-kFAKE1CNTRL-abcdefghijklmnop3FxQ")
    shown = accounts_group(manager, toasts) if place == "set-up page" else accounts_page(ui, manager, toasts).content
    assert wait(lambda: buttons(shown, "Switch"))
    manager.switching.clear()
    [switch] = buttons(shown, "Switch")
    switch.emit("clicked")
    switch.emit("clicked")
    assert not switch.is_sensitive()
    manager.switching.set()
    assert wait(lambda: any("not accept" in text or "failed" in text for text in toasts))
    assert manager.switched == ["two"] and "abcdefghijklmnop" not in " ".join(toasts)
    assert wait(lambda: buttons(shown, "Switch") and buttons(shown, "Switch")[0].is_sensitive())


@pytest.mark.parametrize("place", ["set-up page", "accounts page"])
def test_the_focus_stays_in_the_accounts_after_a_switch(place):
    manager, navigation = Accounts(), Adw.NavigationView()
    window = Gtk.Window(child=navigation)
    if place == "set-up page":
        shown = accounts_group(manager, [])
        navigation.push(Adw.NavigationPage(title="Set up", child=shown))
    else:
        page = accounts_page(None, manager, [], navigation)
        shown = page.content
        page.present()
    window.present()
    assert wait(lambda: buttons(shown, "Switch") and buttons(shown, "Switch")[0].grab_focus())
    buttons(shown, "Switch")[0].emit("clicked")
    assert wait(lambda: manager.switched and buttons(shown, "Switch") and buttons(shown, "Switch")[0].is_sensitive())
    assert wait(lambda: window.get_focus() is not None and window.get_focus().is_ancestor(shown))
    window.destroy()


def test_an_account_without_a_sign_in_is_named_so_everywhere(ui):
    manager = Accounts(TailscaleProfiles((TailscaleProfile("71ee", "", ""),), switching_supported=True))
    for shown in (accounts_group(manager, []), accounts_page(ui, manager, []).content):
        assert wait(lambda shown=shown: "Not signed in" in texts(shown))
        assert "71ee" not in texts(shown)


def test_a_closed_account_list_is_not_read_again(ui):
    toasts, changed = [], []
    manager = Accounts()
    group = accounts_group(manager, toasts, lambda: changed.append(True))
    assert wait(lambda: buttons(group, "Switch"))
    manager.switching.clear()
    buttons(group, "Switch")[0].emit("clicked")
    group.close()
    manager.switching.set()
    assert wait(lambda: len(toasts) == 2)
    assert not changed and "Loading" not in texts(group)


def test_an_older_reading_of_the_accounts_is_dropped(ui):
    manager = Accounts(TailscaleProfiles((), switching_supported=True))
    group = accounts_group(manager, [])
    assert wait(lambda: "No account found" in texts(group))
    older = group._generation
    manager.profiles = PROFILES
    group.refresh()
    assert wait(lambda: "maria.ts.net" in texts(group))
    group._show(older, TailscaleProfiles((), switching_supported=True))
    assert "maria.ts.net" in texts(group)


def test_enter_saves_the_name_of_an_account(ui, monkeypatch):
    dialogs = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda self, _parent: dialogs.append(self))
    manager, toasts = Accounts(), []
    page = accounts_page(ui, manager, toasts)
    page._rename_tailscale(PROFILES.profiles[1])
    [dialog] = dialogs
    entry = dialog.get_extra_child()
    assert entry.get_activates_default() and dialog.get_default_response() == "save"
    entry.set_text("Maria")
    dialog.emit("response", "save")
    assert manager.names == [("two", "Maria")]

    def full(*_args, **_kwargs):
        raise OSError("disk full")

    manager.set_tailscale_metadata = full
    page._rename_tailscale(PROFILES.profiles[1])
    dialogs[1].get_extra_child().set_text("Ana")
    dialogs[1].emit("response", "save")
    again = dialogs[2]  # with what was typed
    assert again.get_body() == "Could not save the change." and again.get_extra_child().get_text() == "Ana"


def test_a_method_opens_when_its_choice_cannot_be_saved(ui, monkeypatch):
    toasts: list[str] = []
    monkeypatch.setattr(ui, "show_toast", toasts.append)
    monkeypatch.setattr(main_window, "secure_write_text", Mock(side_effect=OSError(28, "No space left on device")))
    page = ui.open_provider("tailscale")
    assert ui.network_navigation.get_visible_page() is page
    assert len(toasts) == 1 and "could not be saved" in toasts[0]
