"""The Headscale setup wizard, page by page, with every outside effect faked.

The public-address services, DNS, the server check, the PolicyKit helper and
the Tailscale client are replaced; nothing is installed, configured or sent.
Addresses are documentation addresses (RFC 5737).
"""

from __future__ import annotations

import threading
from dataclasses import replace
from types import SimpleNamespace
from typing import ClassVar

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from big_remote_play.private_network import dns_check, public_address
from big_remote_play.private_network import service as service_module
from big_remote_play.private_network.credentials import CredentialKind
from big_remote_play.private_network.headscale_server import HelperResult, ServerAddress, ServerCheck, SetupProgress, SetupStore
from big_remote_play.private_network.http import ApiErrorKind, ApiResult
from big_remote_play.private_network.models import ConnectionState as S
from big_remote_play.private_network.models import PeerDevice, ProviderStatus
from big_remote_play.private_network.models import ProviderId as P
from big_remote_play.utils.vpn_accounts import TailscaleConnection
from test_connect_your_devices import Service, buttons, texts, wait
from test_sunshine_settings_page import widgets
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture

PUBLIC = "203.0.113.10"
VPS = "198.51.100.20"  # a server somewhere else
DOMAIN = "headscale.example.com"
HEALTHY = ServerCheck(ServerAddress(DOMAIN), dns="ok", port="ok", https="ok", headscale="ok", version="0.29.3", details=("dns: ok",))


class Manager:
    """The Tailscale app: joining records the key and login server used."""

    def __init__(self, service):
        self.service = service
        self.joins = []
        self.cancelled = threading.Event()

    def cancel_sign_in(self):
        self.cancelled.set()
        return True

    def list_tailscale_profiles(self):
        return SimpleNamespace(profiles=(), selected=SimpleNamespace(profile_id="hs1"))

    def connect_tailscale(self, *, login_server="", auth_key="", add_account=False, on_auth_url=None, on_output=None, timeout=300.0):
        self.joins.append((login_server, auth_key))
        if on_auth_url is not None:
            on_auth_url(f"{login_server}/register/hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX")
        self.service._statuses[P.HEADSCALE] = ProviderStatus(P.HEADSCALE, S.CONNECTED, self_device=PeerDevice("game-pc", ("100.64.0.1",), is_self=True))
        return TailscaleConnection(True)

    def set_tailscale_metadata(self, profile_id, **values):
        self.metadata = (profile_id, values)


class WizardService(Service):
    def __init__(self, statuses=()):
        super().__init__(statuses)
        self.manager = Manager(self)


class FakeLocal:
    def __init__(self, **results):
        self.results = results
        self.calls = []

    def run(self, command, *args, **kwargs):
        self.calls.append((command, *args))
        return self.results.get(command, HelperResult(True, "ok", {"USER_NAME": "player"}, secret="hskey-api-LOCALKEY" if command == "create-apikey" else ""))


class FakeApi:
    created: ClassVar[list] = []
    tested: ClassVar[list] = []

    def __init__(self, origin, key=""):
        self.origin, self.key = origin, key

    def test(self):
        FakeApi.tested.append(self.origin)
        return ApiResult(self.key.startswith("hskey-api-"), 200 if self.key.startswith("hskey-api-") else 401)

    def users(self):
        from big_remote_play.private_network.headscale_api import HeadscaleUser

        return [HeadscaleUser("1", "player")], ApiResult(True, 200)

    def create_user(self, name):
        from big_remote_play.private_network.headscale_api import HeadscaleUser

        return HeadscaleUser("2", name), ApiResult(True, 200)

    registered: ClassVar[list] = []
    accept = True

    def register_node(self, user_name, key):
        FakeApi.registered.append((self.origin, user_name, key))
        return ApiResult(True, 200, {"node": {"givenName": "pixel-8"}}) if FakeApi.accept else ApiResult(False, 404)

    def create_preauth_key(self, user_id, *, hours=1, **kwargs):
        FakeApi.created.append((self.origin, user_id, hours))
        return "hskey-auth-ONETIME", ApiResult(True, 200)


@pytest.fixture(autouse=True)
def fake_api(monkeypatch):
    import big_remote_play.private_network.headscale_api as api

    FakeApi.created = []
    FakeApi.tested = []
    FakeApi.registered = []
    FakeApi.accept = True
    monkeypatch.setattr(api, "HeadscaleApi", FakeApi)
    monkeypatch.setattr("big_remote_play.ui.headscale_wizard.default_user_name", lambda: "player")
    # Hermetic: the developer's own /etc/hosts and /etc/headscale never decide a test.
    monkeypatch.setattr("big_remote_play.ui.headscale_wizard.pinned_names", lambda: ())
    monkeypatch.setattr("big_remote_play.private_network.headscale_server.serves_here", lambda url, **kwargs: "")


def report(**values):
    return public_address.PublicAddressReport(**{"ipv4": PUBLIC, "ipv4_source": "stun", "local_ipv4": ("192.168.1.20",), **values})


def wizard(ui, tmp_path, *, service=None, local=None, **deps):
    from big_remote_play.ui.headscale_wizard import HeadscaleWizard

    service = service or WizardService()
    service_module.set_default_factory(lambda: service)
    ui.navigate_to("vpn_selector")
    defaults = {
        "detect": lambda force: report(),
        "nameservers": lambda zone, expected: dns_check.NameserverCheck("cloudflare", zone, ("ada.ns.cloudflare.com",)),
        "zone_of": lambda domain: "example.com",
        "record": lambda name, expected, rtype: dns_check.RecordCheck("ready", (expected,)) if rtype == "A" else dns_check.RecordCheck("missing"),
        "check_server": lambda address, connect_host: HEALTHY,
        "web_ports": lambda: (),
        "account_manager": lambda: service.manager,
        "open_uri": lambda widget, url: opened.append(url),
        "sleep": lambda seconds: None,
        "clock": lambda: 0.0,
    }
    defaults.update(deps)
    opened: list[str] = []
    wiz = HeadscaleWizard(ui, ui.network_navigation, service_factory=lambda: service, store=SetupStore(tmp_path / "setup.json"), local=local or FakeLocal(), deps=SimpleNamespace(**defaults))
    wiz.opened = opened
    wiz.present()
    wiz.service = service
    return wiz


def visible(ui):
    return ui.network_navigation.get_visible_page()


def walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from walk(child)
        child = child.get_next_sibling()


def rows(widget):
    return [current for current in walk(widget) if isinstance(current, Adw.ActionRow)]


def main_buttons(page):
    return [button.get_label() for button in widgets(page, Gtk.Button) if button.has_css_class("suggested-action") and button.get_mapped() and button.is_sensitive()]


def press(ui, label):
    found = [button for button in buttons(visible(ui), label) if button.is_sensitive()]
    assert found, f"no button {label!r} on {visible(ui).get_tag()}"
    found[-1].emit("clicked")


# ── the start ──────────────────────────────────────────────────────────────


def test_it_starts_by_asking_where_the_server_runs(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    content = texts(visible(ui))
    assert visible(ui).get_tag() == "hs-setup" and ui.get_visible_dialog() is None
    assert "Where will your Headscale server run?" in content and "stay available" in content
    assert wiz.root is visible(ui)


# ── this computer ──────────────────────────────────────────────────────────


def test_the_public_ip_is_detected_and_offered_to_copy(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.choose_this_computer()
    assert wait(lambda: PUBLIC in texts(visible(ui)))
    public = [row for row in rows(visible(ui)) if row.get_title() == "Your public IP"]
    assert len(public) == 1 and public[0].get_subtitle() == f"{PUBLIC} · Detected automatically"
    press(ui, "Next")
    assert wiz.progress.is_done("server") and wiz.progress.server_ip == PUBLIC
    assert visible(ui).get_tag() == "hs-address"


def test_a_private_address_is_never_offered_as_public(ui, tmp_path):
    wiz = wizard(ui, tmp_path, detect=lambda force: public_address.PublicAddressReport(local_ipv4=("192.168.1.20",), rejected=("192.168.1.20",)))
    wiz.choose_this_computer()
    assert wait(lambda: "We could not find your public address" in texts(visible(ui)))
    assert not buttons(visible(ui), "Next") and not wiz.progress.server_ip


def test_cgnat_suggests_a_vps_without_blocking(ui, tmp_path):
    wiz = wizard(ui, tmp_path, detect=lambda force: report(cgnat=True, cgnat_reason="router_private"))
    wiz.choose_this_computer()
    assert wait(lambda: "may block incoming connections" in texts(visible(ui)))
    assert buttons(visible(ui), "Use another server") and buttons(visible(ui), "Continue anyway")
    press(ui, "Continue anyway")
    assert visible(ui).get_tag() == "hs-address"


def test_ipv6_is_suggested_only_when_it_reaches_this_computer(ui, tmp_path):
    wiz = wizard(ui, tmp_path, detect=lambda force: report(ipv6="2001:db8::10", local_ipv6=("2001:db8::10",)))
    wiz.choose_this_computer()
    assert wait(lambda: "Public IPv6" in texts(visible(ui)))
    press(ui, "Next")
    assert wiz.progress.server_ipv6 == "2001:db8::10"
    ui.network_navigation.pop_to_tag("providers")  # what opening the setup again does
    other = wizard(ui, tmp_path / "b", detect=lambda force: report(ipv6="2001:db8::10", local_ipv6=()))
    other.choose_this_computer()
    assert wait(lambda: PUBLIC in texts(visible(ui)))
    press(ui, "Next")
    assert other.progress.server_ipv6 == ""


def to_record_page(ui, wiz):
    wiz.choose_this_computer()
    assert wait(lambda: PUBLIC in texts(visible(ui)))
    press(ui, "Next")
    wiz._use_domain()
    wiz._push(wiz._domain_entry_page())
    wiz.domain_entry.set_text("https://Headscale.Example.com/")
    wiz._submit_domain()


def test_an_existing_domain_on_cloudflare_goes_straight_to_the_record(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    to_record_page(ui, wiz)
    assert wait(lambda: visible(ui).get_tag() == "hs-record")
    content = texts(visible(ui))
    for expected in ("Add this to Cloudflare.", "headscale", PUBLIC, "DNS only", "the cloud must be gray", "Keep Proxy status = DNS only"):
        assert expected in content
    assert wiz.progress.domain == DOMAIN and wiz.progress.is_done("domain")
    press(ui, "I added the record")
    assert wait(lambda: "Domain is ready" in texts(visible(ui)))
    assert main_buttons(visible(ui)) == ["Next"]
    assert wiz.progress.is_done("dns")
    assert wiz.progress.server_url == f"https://{DOMAIN}"  # nothing to type again


def test_a_heading_names_one_label(ui, tmp_path):
    from big_remote_play.ui.headscale_wizard import StepGuide

    wiz = wizard(ui, tmp_path)
    page = wiz._domain_entry_page()
    guide = StepGuide([("Open the page", [])])
    headings = [label.get_label() for label in walk(page) if type(label) is Gtk.Label and label.get_accessible_role() is Gtk.AccessibleRole.HEADING]
    assert len(headings) == 1 and guide.text.get_accessible_role() is Gtk.AccessibleRole.HEADING


def test_dns_choices_are_named_once(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz._push(wiz._domain_entry_page())
    shown = [widget.get_label() for widget in walk(visible(ui)) if type(widget) is Gtk.Label]
    assert shown.count("Cloudflare") == 1 and shown.count("Other") == 1


def test_an_invalid_domain_is_explained(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz._push(wiz._domain_entry_page())
    wiz.domain_entry.set_text("my server")
    wiz._submit_domain()
    assert "This is not a domain." in texts(visible(ui)) and not wiz.progress.domain


@pytest.mark.parametrize(
    ("a", "aaaa", "message"),
    [
        (dns_check.RecordCheck("missing"), dns_check.RecordCheck("missing"), "We are still waiting for DNS"),
        (dns_check.RecordCheck("proxied", ("104.16.1.1",)), dns_check.RecordCheck("missing"), "orange cloud"),
        (dns_check.RecordCheck("wrong", ("198.51.100.7",)), dns_check.RecordCheck("missing"), "not pointing to this server yet"),
        (dns_check.RecordCheck("ready", (PUBLIC,)), dns_check.RecordCheck("wrong", ("2001:db8::99",)), "IPv6 record points somewhere else"),
    ],
)
def test_record_problems_are_named_and_not_marked_done(ui, tmp_path, a, aaaa, message):
    wiz = wizard(ui, tmp_path, record=lambda name, expected, rtype: a if rtype == "A" else aaaa)
    to_record_page(ui, wiz)
    assert wait(lambda: visible(ui).get_tag() == "hs-record")
    press(ui, "I added the record")
    assert wait(lambda: message in texts(visible(ui)))
    assert not wiz.progress.is_done("dns") and buttons(visible(ui), "Check again")


def test_a_domain_nobody_registered_goes_no_further(ui, tmp_path):
    asked = []
    wiz = wizard(ui, tmp_path, zone_of=lambda domain: "com", nameservers=lambda zone, expected: asked.append(zone) or dns_check.NameserverCheck("other", zone, ("a.gtld-servers.net",)))
    wiz._push(wiz._domain_entry_page())
    wiz.domain_entry.set_text("headscale.nobody-registered-this.com")
    wiz._submit_domain()
    assert wait(lambda: "This domain does not exist yet." in texts(visible(ui)))
    assert not asked and not wiz.progress.is_done("domain")


def test_no_domain_leads_through_digitalplat_then_cloudflare_and_checks_nameservers(ui, tmp_path):
    states = iter(["other", "cloudflare"])
    wiz = wizard(ui, tmp_path, nameservers=lambda zone, expected: dns_check.NameserverCheck(next(states), zone, ("ns1.digitalplat.org",)))
    wiz.progress = SetupProgress(mode="this_computer", server_ip=PUBLIC, address_kind="domain").mark("server")
    wiz._push(wiz._get_domain_page())
    guide = wiz.digitalplat_guide
    assert "Step 1 of 3" in texts(guide)
    press(ui, "Open DigitalPlat")
    assert wiz.opened == ["https://dashboard.digitalplat.org"]
    guide.advance()
    guide.advance()  # step 2 needs the registered domain
    assert guide.index == 1
    wiz.registered_entry.set_text("mydomain.dpdns.org")
    guide.advance()
    assert guide.index == 2
    press(ui, "Set up Cloudflare")
    assert visible(ui).get_tag() == "hs-cloudflare" and wiz.progress.domain == "headscale.mydomain.dpdns.org"
    cloudflare = wiz.cloudflare_guide
    assert "mydomain.dpdns.org" in texts(cloudflare)
    cloudflare.advance()
    wiz.ns_entry.set_text("ada.ns.cloudflare.com bob.ns.cloudflare.com")
    cloudflare.advance()
    assert wiz.progress.nameservers == ("ada.ns.cloudflare.com", "bob.ns.cloudflare.com")
    assert "Copy these two Cloudflare nameservers to DigitalPlat." in texts(cloudflare)
    cloudflare.advance()  # step 4 checks by itself
    assert wait(lambda: "still uses other nameservers" in texts(visible(ui)))
    assert not wiz.progress.is_done("domain")
    press(ui, "Check again")
    assert wait(lambda: "Cloudflare is now managing your domain" in texts(visible(ui)))
    assert wiz.progress.is_done("domain")


def test_cloudflare_rejects_nameservers_that_are_not_cloudflares(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="this_computer", domain=DOMAIN, dns_manager="cloudflare")
    wiz._push(wiz._cloudflare_page())
    wiz.cloudflare_guide.advance()
    wiz.ns_entry.set_text("ns1.digitalplat.org")
    wiz.cloudflare_guide.advance()
    assert wiz.cloudflare_guide.index == 1


def test_using_the_address_skips_the_domain_steps(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.choose_this_computer()
    assert wait(lambda: PUBLIC in texts(visible(ui)))
    press(ui, "Next")
    wiz._use_ip()
    assert visible(ui).get_tag() == "hs-install" and "domain" not in wiz.progress.steps
    assert f"https://{PUBLIC}" in texts(visible(ui))


NOT_THERE = ServerCheck(ServerAddress(DOMAIN), dns="ok", port="failed", problem="refused")


def install_page(ui, tmp_path, *, ready=True, **kwargs):
    # By its public name nothing answers yet; through loopback the new server does.
    kwargs.setdefault("check_server", lambda address, host: HEALTHY if host == "127.0.0.1" else NOT_THERE)
    wiz = wizard(ui, tmp_path, **kwargs)
    wiz.progress = SetupProgress(mode="this_computer", address_kind="domain", domain=DOMAIN, server_ip=PUBLIC).mark("server").mark("domain").mark("dns")
    wiz.report = report()
    wiz._push(wiz._install_page())
    wiz._components_ready()  # Headscale and Caddy are there
    if ready:
        assert wait(lambda: wiz.setup_button.is_sensitive())
    return wiz


def test_the_local_server_is_configured_checked_and_its_network_created(ui, tmp_path):
    local = FakeLocal(configure=HelperResult(True, "ok", {"LISTEN": "127.0.0.1:18080"}))
    wiz = install_page(ui, tmp_path, local=local)
    assert "ports 80 and 443 in this computer's firewall" in texts(visible(ui))  # said before anything changes
    press(ui, "Set up the server")
    assert wait(lambda: "Your Headscale server is ready" in texts(visible(ui)))
    assert local.calls[:2] == [("configure", DOMAIN), ("firewall",)]
    assert ("create-user", "player") in local.calls and ("create-apikey",) in local.calls
    assert wiz.progress.is_done("https") and wiz.progress.is_done("headscale")
    assert wiz.phase_rows["firewall"].get_subtitle() == "Done"
    assert wiz.progress.local_listen == "127.0.0.1:18080"  # the free port the helper chose
    assert FakeApi.tested == ["http://127.0.0.1:18080"]
    stored = wiz.service.credentials.secret(CredentialKind.HEADSCALE_API_KEY, f"https://{DOMAIN}")
    assert stored == "hskey-api-LOCALKEY"  # in the keyring, not in the progress file
    assert "LOCALKEY" not in (tmp_path / "setup.json").read_text()


@pytest.mark.parametrize(("error", "said"), [(ApiErrorKind.UNAVAILABLE, "The Headscale server is not reachable."), (ApiErrorKind.AUTH, "The credential was refused.")])
def test_a_new_server_key_is_tested_before_it_is_kept(ui, tmp_path, monkeypatch, error, said):
    """Guards: persisted secret: the key made by the setup replaces the saved one only once it works."""
    monkeypatch.setattr(FakeApi, "test", lambda self: ApiResult(False, error=error))
    wiz = install_page(ui, tmp_path)
    wiz.service.credentials.save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-WORKING", scope=f"https://{DOMAIN}")
    press(ui, "Set up the server")
    assert wait(lambda: said in texts(visible(ui)))
    assert wiz.service.credentials.secret(CredentialKind.HEADSCALE_API_KEY, f"https://{DOMAIN}") == "hskey-api-WORKING"
    assert not wiz.progress.is_done("headscale") and wiz.setup_button.is_sensitive()


def test_no_password_changes_nothing_and_says_so(ui, tmp_path):
    wiz = install_page(ui, tmp_path, local=FakeLocal(configure=HelperResult(False, "not_authorized")))
    press(ui, "Set up the server")
    assert wait(lambda: "The password was not given." in texts(visible(ui)))
    assert not wiz.progress.is_done("https")


def test_https_not_reachable_explains_the_router_or_cgnat(ui, tmp_path):
    clock = iter(range(0, 1000, 50))
    failing = ServerCheck(ServerAddress(DOMAIN), dns="ok", port="ok", https="failed", problem="tls_failed", details=("tls: no certificate",))
    wiz = install_page(ui, tmp_path, check_server=lambda address, host: failing if host else NOT_THERE, clock=lambda: float(next(clock)))
    press(ui, "Set up the server")
    assert wait(lambda: "Your router needs one more step" in texts(visible(ui)))
    assert "192.168.1.20" in texts(visible(ui)) and not wiz.progress.is_done("https")
    assert not wiz.setup_button.has_css_class("suggested-action")  # Check again is the main button
    wiz.report = report(cgnat=True)
    clock2 = iter(range(0, 1000, 50))
    wiz.deps.clock = lambda: float(next(clock2))
    press(ui, "Check again")
    assert wait(lambda: "blocks incoming connections" in texts(visible(ui)))
    assert buttons(visible(ui), "Use a VPS instead")


# ── another server ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("check", "message"),
    [
        (ServerCheck(ServerAddress(DOMAIN), dns="ok", port="failed", problem="refused", details=("tcp: refused",)), "The Headscale server is not reachable."),
        (ServerCheck(ServerAddress(DOMAIN), dns="ok", port="ok", https="failed", problem="tls_invalid"), "certificate is not valid"),
        (ServerCheck(ServerAddress(DOMAIN), dns="ok", port="ok", https="ok", headscale="failed", problem="not_headscale"), "it is not a Headscale server"),
        (ServerCheck(ServerAddress(DOMAIN), dns="failed", problem="dns"), "does not lead to a server yet"),
    ],
)
def test_server_problems_are_said_in_words_with_details_underneath(ui, tmp_path, check, message):
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: check)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: message in texts(visible(ui)))
    assert not wiz.progress.is_done("headscale") and buttons(visible(ui), "Guided server setup")


def test_an_invalid_server_address_is_refused_before_any_check(ui, tmp_path):
    asked = []
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: asked.append(address) or HEALTHY)
    wiz.choose_another_server()
    wiz.remote_entry.set_text("http://insecure.example.com")
    press(ui, "Check server")
    assert "This is not a server address." in texts(visible(ui)) and asked == []


def test_the_guided_server_setup_uses_the_address_already_typed(ui, tmp_path):
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: ServerCheck(ServerAddress(DOMAIN), dns="ok", port="failed", problem="refused"))
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: bool(buttons(visible(ui), "Guided server setup")))
    press(ui, "Guided server setup")
    content = texts(visible(ui))
    assert f"server_url: https://{DOMAIN}" in content and "apikeys create" in content


def test_a_healthy_server_then_this_computer_joins_with_a_one_time_key(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: "Server found" in texts(visible(ui)))
    assert all(wiz.progress.is_done(step) for step in ("server", "domain", "dns", "https", "headscale"))
    press(ui, "Next")
    assert visible(ui).get_tag() == "hs-this-computer"
    wiz.api_entry.set_text("hskey-api-REMOTEKEY")
    press(ui, "Use the API key")
    assert wait(lambda: "This computer is connected" in texts(visible(ui)))
    assert wiz.service.manager.joins == [(f"https://{DOMAIN}", "hskey-auth-ONETIME")]
    assert FakeApi.created == [(f"https://{DOMAIN}", "1", 1)]  # one hour, not an admin key
    assert wiz.progress.is_done("this_computer")
    assert wiz.service.manager.metadata[1]["provider"] == "headscale"


PROXY = "104.16.1.1"  # inside Cloudflare's published ranges


@pytest.mark.parametrize(("resolved", "public"), [((PROXY,), dns_check.RecordCheck("missing")), (("127.0.0.1",), dns_check.RecordCheck("proxied", (PROXY,)))], ids=["seen here", "hosts file"])
def test_a_proxied_server_is_not_ready(ui, tmp_path, resolved, public):
    """The server check passes through Cloudflare's proxy, but Tailscale clients do not."""
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: replace(HEALTHY, resolved=resolved), record=lambda name, expected, rtype: public)
    wiz.choose_another_server()
    earlier = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain")
    for step in ("server", "dns", "https", "headscale"):
        earlier = earlier.mark(step)
    wiz.progress = earlier  # it worked before the proxy was turned on
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: "orange cloud" in texts(visible(ui)))
    assert set(wiz.progress.done) == {"domain"}
    assert not buttons(visible(ui), "Next") and buttons(visible(ui), "Check again")
    wiz.deps.check_server = lambda address, host: replace(HEALTHY, resolved=(VPS,))
    wiz.deps.record = lambda name, expected, rtype: dns_check.RecordCheck("wrong", (VPS,))
    press(ui, "Check again")
    assert wait(lambda: bool(buttons(visible(ui), "Next")))
    assert wiz.progress.is_done("dns") and wiz.progress.is_done("headscale")


def test_an_unread_public_record_is_not_marked(ui, tmp_path):
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: replace(HEALTHY, resolved=("192.168.1.20",)), record=lambda name, expected, rtype: dns_check.RecordCheck("error"))
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: bool(buttons(visible(ui), "Next")))
    assert wiz.progress.is_done("headscale") and not wiz.progress.is_done("dns")


def test_an_address_has_no_public_record(ui, tmp_path):
    asked = []
    healthy = replace(HEALTHY, address=ServerAddress(VPS), dns="", resolved=(VPS,))
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: healthy, record=lambda name, expected, rtype: asked.append(name) or dns_check.RecordCheck("error"))
    wiz.choose_another_server()
    wiz.remote_entry.set_text(VPS)
    press(ui, "Check server")
    assert wait(lambda: bool(buttons(visible(ui), "Next")))
    assert asked == [] and wiz.progress.is_done("headscale")


def test_a_check_ends_with_the_wizard(ui, tmp_path):
    checking, answer = threading.Event(), threading.Event()
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: checking.set() or (answer.wait(5) and HEALTHY))
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(checking.is_set)
    ui.network_navigation.pop_to_tag("providers")
    answer.set()
    assert not wait(lambda: wiz.progress.is_done("headscale"), timeout=0.4)


def test_marks_belong_to_the_address_checked(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: wiz.progress.is_done("headscale"))
    wiz.deps.check_server = lambda address, host: NOT_THERE
    wiz.remote_entry.set_text("other.example.net")
    press(ui, "Check server")
    assert wait(lambda: "is not reachable" in texts(visible(ui)))
    assert wiz.progress.domain == "other.example.net" and wiz.progress.done == {}


def test_a_server_on_another_port_keeps_it(ui, tmp_path):
    tested = []
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: tested.append(address) or HEALTHY)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(f"{DOMAIN}:8443")
    press(ui, "Check server")
    assert wait(lambda: "Server found" in texts(visible(ui)))
    press(ui, "Next")
    origin = f"https://{DOMAIN}:8443"
    assert origin in texts(visible(ui))
    wiz.api_entry.set_text("hskey-api-REMOTEKEY")
    press(ui, "Use the API key")
    assert wait(lambda: "This computer is connected" in texts(visible(ui)))
    assert tested == [origin] and FakeApi.tested == [origin]
    assert [server for server, _key in wiz.service.manager.joins] == [origin]
    assert wiz.progress.domain == DOMAIN  # the name alone goes to DNS and /etc/hosts
    assert SetupStore(tmp_path / "setup.json").load().server_url == origin


def test_resuming_checks_the_same_port(ui, tmp_path):
    SetupStore(tmp_path / "setup.json").save(SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain", port=8443))
    wiz = wizard(ui, tmp_path)
    wiz.resume()
    assert wiz.remote_entry.get_text() == f"https://{DOMAIN}:8443"
    assert "80 and 8443" in texts(wiz._guided_server_page())


def test_a_server_set_up_here_uses_the_usual_port(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain", port=8443)
    wiz.choose_this_computer()
    assert wiz.progress.server_url == f"https://{DOMAIN}"


def test_another_headscale_network_is_not_the_one_just_joined(ui, tmp_path, monkeypatch):
    wiz = wizard(ui, tmp_path)
    wiz.service._statuses[P.HEADSCALE] = ProviderStatus(P.HEADSCALE, S.CONNECTED, self_device=PeerDevice("game-pc", ("100.64.0.1",), is_self=True))
    monkeypatch.setattr(wiz.service.manager, "connect_tailscale", lambda **_kwargs: TailscaleConnection(False, "Running"))
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain")
    wiz._push(wiz._this_computer_page())
    wiz.key_entry.set_text("hskey-auth-abcdef123456")
    press(ui, "Use this key")
    assert wait(lambda: "This computer could not join." in texts(visible(ui)))
    assert not wiz.progress.is_done("this_computer")


def test_the_same_domain_confirmed_keeps_its_port(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain", port=8443)
    wiz._push(wiz._domain_entry_page())
    wiz._submit_domain()
    assert wiz.progress.server_url == f"https://{DOMAIN}:8443"


def test_back_during_the_domain_check_stays_back(ui, tmp_path):
    answer = threading.Event()
    wiz = wizard(ui, tmp_path, zone_of=lambda domain: answer.wait(5) and "example.com")
    wiz.progress = SetupProgress(mode="this_computer", address_kind="domain", server_ip=PUBLIC)
    wiz._push(wiz._have_domain_page())
    wiz._push(wiz._domain_entry_page())
    wiz.domain_entry.set_text(DOMAIN)
    press(ui, "Continue")
    ui.network_navigation.pop()
    answer.set()
    assert not wait(lambda: visible(ui).get_tag() != "hs-have-domain", timeout=0.4)


def test_back_while_names_change_stays_back(ui, tmp_path, monkeypatch):
    answer = threading.Event()
    local = PinnedHosts(monkeypatch, OLD)
    unpin = local.run
    local.run = lambda *args, **kwargs: answer.wait(5) and unpin(*args, **kwargs)
    wiz = wizard(ui, tmp_path, local=local)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: bool(buttons(visible(ui), "Next")))
    press(ui, "Next")
    ui.network_navigation.pop()
    answer.set()
    assert not wait(lambda: visible(ui).get_tag() != "hs-setup", timeout=0.4)
    assert local.calls == [("hosts-unpin", OLD)]


def test_a_new_domain_does_not_keep_the_port_of_another_server(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    other = SetupProgress(mode="another_server", domain="old.example.test", address_kind="domain", port=8443)
    wiz.progress = other
    wiz._push(wiz._domain_entry_page())
    wiz.domain_entry.set_text(DOMAIN)
    wiz._submit_domain()
    assert wiz.progress.server_url == f"https://{DOMAIN}"
    wiz.progress = other
    wiz._push(wiz._get_domain_page())
    wiz.registered_entry.set_text("mydomain.dpdns.org")
    wiz._digitalplat_to_cloudflare()
    assert wiz.progress.server_url == "https://headscale.mydomain.dpdns.org"


def test_api_and_pre_auth_keys_cannot_be_swapped(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain")
    wiz._push(wiz._this_computer_page())
    wiz.api_entry.set_text("hskey-auth-abcdef123456")
    press(ui, "Use the API key")
    assert "it is not an API key" in texts(visible(ui))
    wiz.key_entry.set_text("hskey-api-abcdef123456")
    press(ui, "Use this key")
    assert "This is an administrator key." in texts(visible(ui))
    assert wiz.service.manager.joins == []
    wiz.key_entry.set_text("hskey-auth-abcdef123456")
    press(ui, "Use this key")
    assert wait(lambda: "This computer is connected" in texts(visible(ui)))
    assert wiz.service.manager.joins == [(f"https://{DOMAIN}", "hskey-auth-abcdef123456")]


@pytest.mark.parametrize(
    ("error", "said", "typed"),
    [
        (ApiErrorKind.AUTH, "did not accept this API key", ""),
        (ApiErrorKind.FORBIDDEN, "did not accept this API key", ""),
        (ApiErrorKind.TIMEOUT, "took longer than expected", "hskey-api-MISTYPED"),
        (ApiErrorKind.UNAVAILABLE, "could not be reached", "hskey-api-MISTYPED"),
        (ApiErrorKind.RATE_LIMITED, "asked to wait", "hskey-api-MISTYPED"),
        (ApiErrorKind.INVALID_RESPONSE, "something unexpected", "hskey-api-MISTYPED"),
    ],
)
def test_refused_api_key_keeps_the_saved_one(ui, tmp_path, monkeypatch, error, said, typed):
    """Guards: persisted secret: only a key the server accepts replaces the saved one, and only a refused one is typed again."""
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain")
    wiz.service.credentials.save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-WORKING", scope=f"https://{DOMAIN}")
    monkeypatch.setattr(FakeApi, "test", lambda self: ApiResult(False, error=error))
    wiz._push(wiz._this_computer_page())
    wiz.api_entry.set_text("hskey-api-MISTYPED")
    press(ui, "Use the API key")
    assert wait(lambda: said in texts(visible(ui)))
    assert wiz.service.credentials.secret(CredentialKind.HEADSCALE_API_KEY, f"https://{DOMAIN}") == "hskey-api-WORKING"
    assert wiz.api_entry.get_text() == typed and wiz.service.manager.joins == []


def join_page(ui, tmp_path, monkeypatch, *, local=None, here=False):
    """The page that adds this computer, in a window as low as a small notebook's."""
    if here:
        monkeypatch.setattr("big_remote_play.private_network.headscale_server.serves_here", lambda url, **kwargs: "127.0.0.1:8080")
    wiz = wizard(ui, tmp_path, local=local)
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain")
    page = wiz._push(wiz._this_computer_page())
    assert wait(lambda: page.get_mapped() and page.get_height() > 0)
    return wiz


def in_view(page, title):
    """Is the row on screen, and not only on the page?"""
    row = next((row for row in rows(page) if row.get_title() == title), None)
    if row is None or not row.get_mapped():
        return False
    _found, bounds = row.compute_bounds(page)
    return bounds.get_height() > 0 and 0 <= bounds.get_y() and bounds.get_y() + bounds.get_height() <= page.get_height()


@pytest.mark.parametrize(("entry", "label", "key"), [("api_entry", "Use the API key", "hskey-api-MISTYPED"), ("key_entry", "Use this key", "hskey-auth-abcdef123456")])
def test_joining_answers_beside_its_button(ui, tmp_path, monkeypatch, entry, label, key):
    checked = threading.Event()
    answer = lambda *_args, **_kwargs: checked.wait(5) and TailscaleConnection(False)
    monkeypatch.setattr(FakeApi, "test", lambda self: answer() and None or ApiResult(False, error=ApiErrorKind.AUTH))
    ui.set_default_size(700, 620)
    wiz = join_page(ui, tmp_path, monkeypatch)
    wiz.service.manager.connect_tailscale = answer
    getattr(wiz, entry).set_text(key)
    button = buttons(visible(ui), label)[0]
    button.grab_focus()
    try:
        button.emit("clicked")
        assert wait(lambda: in_view(visible(ui), "Adding this computer…"))
        assert not any(found.is_sensitive() for name in ("Use the API key", "Use this key", "Ask to join") for found in buttons(visible(ui), name))
    finally:
        checked.set()
    refused = "The server did not accept this API key." if entry == "api_entry" else "This computer could not join."
    assert wait(lambda: in_view(visible(ui), refused))
    assert button.is_sensitive() and ui.get_focus() is button


def test_adding_twice_makes_one_key(ui, tmp_path, monkeypatch):
    allowed = threading.Event()

    class Slow(FakeLocal):
        def run(self, command, *args, **kwargs):
            allowed.wait(5)
            return super().run(command, *args, **kwargs)

    local = Slow()
    wiz = join_page(ui, tmp_path, monkeypatch, local=local, here=True)
    button = buttons(visible(ui), "Add this computer")[0]
    try:
        for _press in range(2):
            if button.is_sensitive():
                button.emit("clicked")
            wait(lambda: False, timeout=0.1)
    finally:
        allowed.set()
    assert wait(lambda: "This computer is connected" in texts(visible(ui)))
    wait(lambda: False, timeout=0.3)
    assert local.calls == [("create-user", "player"), ("create-apikey",)]  # one password
    assert len(FakeApi.created) == 1 and len(wiz.service.manager.joins) == 1


def test_asking_the_owner_shows_the_approval_command(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain", user="friends")
    wiz._push(wiz._this_computer_page())
    approved = threading.Event()

    def join(**kwargs):
        kwargs["on_auth_url"](f"https://{DOMAIN}/register/hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX")
        approved.wait(5)  # like tailscale up: it waits for the owner
        return TailscaleConnection(False)

    wiz.service.manager.connect_tailscale = join
    press(ui, "Ask to join")
    try:
        assert wait(lambda: "sudo headscale auth register --auth-id hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX --user friends" in texts(visible(ui)))
        # Asked once; a key received meanwhile can still be used.
        assert [buttons(visible(ui), name)[0].is_sensitive() for name in ("Ask to join", "Use this key", "Use the API key")] == [False, True, True]
    finally:
        approved.set()
    assert wait(buttons(visible(ui), "Ask to join")[0].is_sensitive)


class WaitingManager(Manager):
    """Like ``tailscale up``: it waits for the owner until it is cancelled."""

    def connect_tailscale(self, *, login_server="", auth_key="", on_auth_url=None, **_kwargs):
        self.joins.append((login_server, auth_key))
        if on_auth_url is not None:
            self.show_link = lambda: on_auth_url(f"{login_server}/register/hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX")
            self.show_link()
        self.cancelled.wait(5)
        return TailscaleConnection(False)


def waiting_for_the_owner(ui, tmp_path):
    """The page that adds this computer, opened from the server check, with a request that waits; its Tailscale clients."""
    clients = []

    def client():
        clients.append(WaitingManager(None))
        return clients[-1]

    service = WizardService()
    service.manager = WaitingManager(None)
    wiz = wizard(ui, tmp_path, service=service, account_manager=client)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: bool(buttons(visible(ui), "Next")))
    press(ui, "Next")
    press(ui, "Ask to join")
    assert wait(lambda: "Waiting for the server owner" in texts(visible(ui)))
    return wiz, clients


@pytest.mark.parametrize("leave", ["cancel", "back", "past it", "close"])
def test_a_request_ends_with_its_page(ui, tmp_path, leave):
    """Guards: concurrency: an owner's later approval must not switch this computer to that server."""
    wiz, clients = waiting_for_the_owner(ui, tmp_path)
    try:
        if leave == "cancel":
            press(ui, "Cancel")
        elif leave == "back":
            ui.network_navigation.pop()
        elif leave == "past it":
            ui.network_navigation.pop_to_tag("providers")
        else:
            wiz.close()
        assert [client.cancelled.is_set() for client in clients] == [True]
        if leave == "close":
            return  # the page stays drawn, nothing answers on it
        clients[0].show_link()  # printed just before it was stopped
        assert not wait(lambda: "Waiting for the server owner" in texts(visible(ui)), timeout=0.3)
        if leave == "cancel":
            assert "Sign-in cancelled." in texts(visible(ui)) and not buttons(visible(ui), "Cancel")
            assert ui.get_focus() is buttons(visible(ui), "Ask to join")[0]
            press(ui, "Ask to join")
            assert wait(lambda: len(clients) == 2 and "Waiting for the server owner" in texts(visible(ui)))
            assert not clients[1].cancelled.is_set()
    finally:
        for client in (*clients, wiz.service.manager):
            client.cancel_sign_in()


@pytest.mark.parametrize("action", ["Cancel", "Use this key"])
def test_an_administrator_request_blocks_another_one(ui, tmp_path, action):
    wiz, clients = waiting_for_the_owner(ui, tmp_path)
    clients[0].cancel_sign_in = lambda: False
    wiz.key_entry.set_text("hskey-auth-abcdef123456")
    press(ui, action)
    assert "runs as administrator" in texts(visible(ui)) and "Sign-in cancelled." not in texts(visible(ui))
    assert not any(button.get_sensitive() for button in wiz.join_buttons.values()) and not buttons(visible(ui), "Cancel")
    clients[0].show_link()
    assert not wait(lambda: "Waiting for the server owner" in texts(visible(ui)), timeout=0.3)
    clients[0].cancelled.set()  # it ends by itself
    assert wait(lambda: "Sign-in cancelled." in texts(visible(ui)))
    assert all(button.get_sensitive() for button in wiz.join_buttons.values())
    assert len(clients) == 1 and wiz.key_entry.get_text() == "hskey-auth-abcdef123456"


def test_another_way_ends_the_request(ui, tmp_path):
    wiz, clients = waiting_for_the_owner(ui, tmp_path)
    try:
        wiz.key_entry.set_text("hskey-auth-abcdef123456")
        press(ui, "Use this key")
        assert wait(lambda: len(clients) == 2 and bool(clients[1].joins))
        assert clients[0].cancelled.is_set() and not clients[1].cancelled.is_set()
        clients[0].show_link()
        assert not wait(lambda: "Waiting for the server owner" in texts(visible(ui)), timeout=0.3)
        assert clients[1].joins == [(f"https://{DOMAIN}", "hskey-auth-abcdef123456")]
    finally:
        for client in (*clients, wiz.service.manager):
            client.cancel_sign_in()


@pytest.mark.parametrize(("entry", "label", "key"), [("api_entry", "Use the API key", "hskey-auth-abcdef123456"), ("api_entry", "Use the API key", ""), ("key_entry", "Use this key", "hskey-auth")])
def test_a_wrong_key_leaves_the_request_waiting(ui, tmp_path, entry, label, key):
    wiz, clients = waiting_for_the_owner(ui, tmp_path)
    try:
        before = rows(wiz.this_status)
        getattr(wiz, entry).set_text(key)
        press(ui, label)
        assert not wait(lambda: rows(wiz.this_status) != before, timeout=0.3)
        assert not buttons(visible(ui), "Ask to join")[0].is_sensitive()
        assert not clients or not clients[0].cancelled.is_set()
        field = getattr(wiz, entry)
        assert field.has_css_class("error") and isinstance(field.get_next_sibling(), Adw.ActionRow)  # said under the field
    finally:
        for client in (*clients, wiz.service.manager):
            client.cancel_sign_in()


@pytest.mark.parametrize("broken", ["state", "error"])
def test_an_unread_tailscale_state_joins_nothing(ui, tmp_path, monkeypatch, broken):
    """Only a state that was read says whether joining switches Tailscale away."""
    wiz = join_page(ui, tmp_path, monkeypatch)
    wiz.service._statuses[P.TAILSCALE] = ProviderStatus(P.TAILSCALE, S.ERROR, technical_detail="invalid status JSON")
    if broken == "error":
        monkeypatch.setattr(wiz.service, "status", lambda provider: 1 / 0)
    wiz.key_entry.set_text("hskey-auth-abcdef123456")
    press(ui, "Use this key")
    assert wait(lambda: "The state of Tailscale could not be read." in texts(visible(ui)))
    assert wiz.service.manager.joins == [] and wiz.key_entry.get_text() == "hskey-auth-abcdef123456"


def test_a_switch_answered_too_late_joins_nothing(ui, tmp_path, monkeypatch):
    from test_connect_your_devices import TS_CONNECTED

    dialogs = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda self, parent: dialogs.append(self))
    wiz = wizard(ui, tmp_path, service=WizardService([TS_CONNECTED]))
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: bool(buttons(visible(ui), "Next")))
    press(ui, "Next")
    press(ui, "Ask to join")
    assert wait(lambda: bool(dialogs))
    ui.network_navigation.pop()
    dialogs[0].emit("response", "switch")
    assert not wait(lambda: bool(wiz.service.manager.joins), timeout=0.3)


def test_joining_headscale_while_tailscale_is_on_asks_first(ui, tmp_path, monkeypatch):
    from test_connect_your_devices import TS_CONNECTED

    dialogs = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda self, parent: dialogs.append(self))
    wiz = wizard(ui, tmp_path, service=WizardService([TS_CONNECTED]))
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain")
    wiz._push(wiz._this_computer_page())
    wiz.key_entry.set_text("hskey-auth-abcdef123456")
    press(ui, "Use this key")
    assert wait(lambda: bool(dialogs))
    assert dialogs[-1].get_heading() == "Switch from Tailscale to Headscale?" and wiz.service.manager.joins == []
    dialogs[-1].emit("response", "switch")
    assert wait(lambda: bool(wiz.service.manager.joins))


def on_network(*peers):
    return ProviderStatus(P.HEADSCALE, S.CONNECTED, self_device=PeerDevice("game-pc", ("100.64.0.1",), is_self=True), peers=peers)


@pytest.mark.parametrize(
    ("status", "said", "marked"),
    [
        (on_network(PeerDevice("pixel-8", ("100.64.0.2",), online=True)), "Your other device is connected", True),
        (on_network(PeerDevice("pixel-8", ("100.64.0.2",), online=False)), "The other device is offline", False),
        (ProviderStatus(P.HEADSCALE, S.ERROR), "The device list could not be read.", False),
        (ProviderStatus(P.HEADSCALE, S.DISCONNECTED), "The device list could not be read.", False),
    ],
    ids=["online", "offline", "unread", "not connected"],
)
def test_only_an_online_device_finishes_the_step(ui, tmp_path, status, said, marked):
    wiz = approval_page(ui, tmp_path)
    wiz.service._statuses[P.HEADSCALE] = status
    press(ui, "Check for the other device")
    assert wait(lambda: said in texts(visible(ui)))
    assert wiz.progress.is_done("another_device") is marked


def test_another_device_gets_the_address_and_a_short_lived_key(ui, tmp_path):
    wiz = wizard(ui, tmp_path, service=WizardService([on_network()]))
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain", user="player")
    wiz.service.credentials.save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-REMOTEKEY", scope=f"https://{DOMAIN}")
    wiz._push(wiz._another_device_page())
    content = texts(visible(ui))
    assert f"https://{DOMAIN}" in content and "Copy address" in content
    press(ui, "Create a one-time key")
    assert wait(lambda: "Key created" in texts(visible(ui)))
    assert "hskey-auth-ONETIME" not in texts(visible(ui))  # hidden; Copy gives it
    press(ui, "Check for the other device")
    assert wait(lambda: "No other device yet" in texts(visible(ui)))
    assert not wiz.progress.is_done("another_device")


def test_other_checks_do_not_lose_a_new_key(ui, tmp_path, monkeypatch):
    wiz = approval_page(ui, tmp_path)
    allowed = threading.Event()
    make = FakeApi.create_preauth_key
    monkeypatch.setattr(FakeApi, "create_preauth_key", lambda *args, **kwargs: allowed.wait(5) and make(*args, **kwargs))
    assert wait(wiz.key_box.get_visible)
    press(ui, "Create a one-time key")
    try:
        assert not buttons(visible(ui), "Create a one-time key")[0].is_sensitive()  # each press would make another key
        press(ui, "Check for the other device")
        assert wait(lambda: "No other device yet" in texts(visible(ui)))
    finally:
        allowed.set()
    assert wait(lambda: "Key created" in texts(visible(ui)))
    assert len(FakeApi.created) == 1


@pytest.mark.parametrize("saved", (True, False))
def test_key_offer_read_off_window(ui, tmp_path, monkeypatch, saved):
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain", user="player")
    if saved:
        wiz.service.credentials.save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-REMOTEKEY", scope=f"https://{DOMAIN}")
    readers = []
    lookup = wiz.service.credentials.secret
    monkeypatch.setattr(wiz.service.credentials, "secret", lambda *args: readers.append(threading.current_thread()) or lookup(*args))
    wiz._push(wiz._another_device_page())
    assert wait(lambda: wiz.key_box.get_visible() or not saved and bool(readers))
    if saved:
        press(ui, "Create a one-time key")
        assert wait(lambda: "Key created" in texts(visible(ui)))
    assert wiz.key_box.get_visible() is saved
    assert threading.main_thread() not in readers


# ── progress ───────────────────────────────────────────────────────────────


def test_the_setup_continues_after_a_restart(ui, tmp_path):
    SetupStore(tmp_path / "setup.json").save(SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain").mark("server").mark("https").mark("headscale").mark("domain").mark("dns"))
    wizard(ui, tmp_path)
    content = texts(visible(ui))
    assert "Headscale setup" in content and "Done" in content and "Next" in content
    press(ui, "Continue setup")
    assert visible(ui).get_tag() == "hs-this-computer"


def test_start_over_forgets_the_steps(ui, tmp_path, monkeypatch):
    import big_remote_play.ui.network_common as common

    monkeypatch.setattr(common, "confirm", lambda parent, heading, body, action, run: run())
    store = SetupStore(tmp_path / "setup.json")
    store.save(SetupProgress(mode="another_server").mark("server"))
    restarted = []
    wiz = wizard(ui, tmp_path)
    wiz.on_restart = lambda: restarted.append(True)
    press(ui, "Start over")
    assert store.load() == SetupProgress()
    assert wait(lambda: restarted == [True])


def test_steps_that_stay_are_said(ui, tmp_path, monkeypatch):
    import big_remote_play.ui.network_common as common

    monkeypatch.setattr(common, "confirm", lambda parent, heading, body, action, run: run())
    store = SetupStore(tmp_path / "setup.json")
    store.save(SetupProgress(mode="another_server", domain=DOMAIN).mark("server"))
    wiz = wizard(ui, tmp_path)
    restarted = []
    wiz.on_restart = lambda: restarted.append(True)

    def denied():
        raise PermissionError

    wiz.store.clear = denied
    press(ui, "Start over")
    assert wait(lambda: ui.get_visible_dialog() is not None)
    dialog = ui.get_visible_dialog()
    assert str(store.path) in dialog.get_body()
    assert not wait(lambda: bool(restarted), timeout=0.2) and wiz.progress.is_done("server")
    dialog.force_close()


OLD = "old.example.net"


class PinnedHosts(FakeLocal):
    """The helper over a list of names that /etc/hosts leads to this computer."""

    def __init__(self, monkeypatch, *names, **results):
        super().__init__(**results)
        self.names = list(names)
        monkeypatch.setattr("big_remote_play.ui.headscale_wizard.pinned_names", lambda: tuple(self.names))

    def run(self, command, *args, **kwargs):
        result = super().run(command, *args, **kwargs)
        if command == "hosts-unpin" and result.ok:
            self.names.remove(args[0])
        return result


def test_start_over_unpins_the_server(ui, tmp_path, monkeypatch):
    import big_remote_play.ui.network_common as common

    said = []
    monkeypatch.setattr(common, "confirm", lambda parent, heading, body, action, run: said.append(body) or run())
    store = SetupStore(tmp_path / "setup.json")
    store.save(SetupProgress(mode="another_server", domain=DOMAIN).mark("server"))
    local = PinnedHosts(monkeypatch, DOMAIN)
    wizard(ui, tmp_path, local=local)
    press(ui, "Start over")
    assert DOMAIN in said[0] and "administrator password" in said[0]
    assert wait(lambda: store.load() == SetupProgress())
    assert local.calls == [("hosts-unpin", DOMAIN)]


def test_failed_unpin_keeps_the_steps(ui, tmp_path, monkeypatch):
    import big_remote_play.ui.network_common as common

    monkeypatch.setattr(common, "confirm", lambda parent, heading, body, action, run: run())
    store = SetupStore(tmp_path / "setup.json")
    store.save(SetupProgress(mode="another_server", domain=DOMAIN).mark("server"))
    wiz = wizard(ui, tmp_path, local=PinnedHosts(monkeypatch, DOMAIN, **{"hosts-unpin": HelperResult(False, "not_authorized")}))
    press(ui, "Start over")
    assert wait(lambda: ui.get_visible_dialog() is not None)
    dialog = ui.get_visible_dialog()
    assert DOMAIN in dialog.get_heading() and f"127.0.0.1 {DOMAIN} # big-remote-play headscale" in dialog.get_body()
    assert store.load().is_done("server") and wiz.progress.domain == DOMAIN
    dialog.force_close()


def test_start_over_names_busy_helper(ui, tmp_path, monkeypatch):
    import big_remote_play.ui.network_common as common

    monkeypatch.setattr(common, "confirm", lambda parent, heading, body, action, run: run())
    SetupStore(tmp_path / "setup.json").save(SetupProgress(mode="another_server", domain=DOMAIN).mark("server"))
    wizard(ui, tmp_path, local=PinnedHosts(monkeypatch, DOMAIN, **{"hosts-unpin": HelperResult(False, "in_progress")}))
    press(ui, "Start over")
    assert wait(lambda: ui.get_visible_dialog() is not None)
    assert ui.get_visible_dialog().get_heading() == "Another change to the server is still running."
    ui.get_visible_dialog().force_close()


@pytest.mark.parametrize(("here", "calls"), [(False, [("hosts-unpin", OLD)]), (True, [("hosts-pin", DOMAIN), ("hosts-unpin", OLD)])])
def test_new_address_unpins_the_earlier(ui, tmp_path, monkeypatch, here, calls):
    local = PinnedHosts(monkeypatch, OLD)
    wiz = wizard(ui, tmp_path, local=local, check_server=lambda address, host: HEALTHY if host or not here else ROUTER_ANSWERS)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: "Server found" in texts(visible(ui)))
    assert OLD in texts(visible(ui)) and "administrator password" in texts(visible(ui))
    assert local.calls == []  # said before it is asked
    press(ui, "Next")
    assert wait(lambda: visible(ui).get_tag() == "hs-this-computer")
    assert local.calls == calls


def test_new_address_continues_without_unpinning(ui, tmp_path, monkeypatch):
    local = PinnedHosts(monkeypatch, OLD, **{"hosts-unpin": HelperResult(False, "not_authorized")})
    wiz = wizard(ui, tmp_path, local=local)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: "Server found" in texts(visible(ui)))
    press(ui, "Next")
    assert wait(lambda: ui.get_visible_dialog() is not None)
    assert f"127.0.0.1 {OLD} # big-remote-play headscale" in ui.get_visible_dialog().get_body()
    assert visible(ui).get_tag() == "hs-this-computer"
    ui.get_visible_dialog().force_close()


def test_same_server_keeps_its_pin(ui, tmp_path, monkeypatch):
    local = PinnedHosts(monkeypatch, DOMAIN)
    wiz = wizard(ui, tmp_path, local=local)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: "Server found" in texts(visible(ui)))
    assert "administrator password" not in texts(visible(ui))
    press(ui, "Next")
    assert wait(lambda: visible(ui).get_tag() == "hs-this-computer") and local.calls == []


def test_no_check_mark_without_a_check(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.choose_another_server()
    assert not wiz.progress.is_done("server")
    wiz.choose_this_computer()
    assert not wiz.progress.is_done("server")  # only once the public address is known


def test_coming_back_to_the_server_check_after_its_domain_works(ui, tmp_path):
    checks = iter([ServerCheck(ServerAddress(VPS), port="ok", https="failed", problem="tls_invalid"), HEALTHY])
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: next(checks))
    wiz.choose_another_server()
    wiz.remote_entry.set_text(VPS)
    press(ui, "Check server")
    assert wait(lambda: bool(buttons(visible(ui), "Set up a domain for it")))
    press(ui, "Set up a domain for it")
    wiz._push(wiz._domain_entry_page())
    wiz.domain_entry.set_text(DOMAIN)
    wiz._submit_domain()
    assert wait(lambda: visible(ui).get_tag() == "hs-record")
    assert wiz.progress.server_ip == VPS  # the server's address, never asked again
    press(ui, "I added the record")
    assert wait(lambda: "Domain is ready" in texts(visible(ui)))
    press(ui, "Next")
    assert wait(lambda: "Server found" in texts(visible(ui)))
    assert visible(ui).get_tag() == "hs-remote" and wiz.progress.is_done("headscale")


def test_advanced_test_connection_answers_in_words(ui, monkeypatch):
    import big_remote_play.private_network.headscale_server as server_module
    from test_connect_your_devices import open_page

    refused = ServerCheck(ServerAddress("vpn.example.test"), dns="ok", port="failed", problem="refused", details=("tcp 203.0.113.10:443: refused",))
    monkeypatch.setattr(server_module, "check_server", lambda url, connect_host="": refused)
    connected = ProviderStatus(P.HEADSCALE, S.CONNECTED, self_device=PeerDevice("game-pc", ("100.64.0.1",), is_self=True))
    page = open_page(ui, WizardService([connected]), "headscale")
    assert wait(lambda: bool(getattr(page, "_headscale_url", "")))
    assert "server_url" in texts(page.headscale_group) and "https://vpn.example.test/api/v1" in texts(page.headscale_group)
    assert "vpn.example.test" not in texts(page.view_stack.get_child_by_name("devices")).replace("Server", "")  # technical: Advanced only
    page.test_headscale()
    assert wait(lambda: "The Headscale server is not reachable." in texts(page.headscale_group))
    content = texts(page.headscale_group)
    assert "Connection refused on port 443." in content and "203.0.113.10:443: refused" in content


def test_busy_web_ports_are_found_before_installing_anything(ui, tmp_path):
    local = FakeLocal()
    wiz = install_page(ui, tmp_path, ready=False, local=local, web_ports=lambda: (80, 443))
    assert wait(lambda: "Another program already uses the web ports (80 and 443)" in texts(visible(ui)))
    assert buttons(visible(ui), "Use another server")
    wiz.checklist.installed_here = True
    wiz._components_ready()  # an installation goes on by itself only when the ports are free
    assert not wait(lambda: local.calls != [], timeout=0.3)


def test_busy_ports_can_be_named(ui, tmp_path):
    """Only root sees who listens: the setup button leads to the helper, which refuses and names it."""
    local = FakeLocal(configure=HelperResult(False, "ports_busy", {"BUSY_PORTS": "80", "BUSY_BY": "nginx"}))
    wiz = install_page(ui, tmp_path, local=local, web_ports=lambda: (80,))
    assert wait(lambda: "Another program already uses the web ports (80 and 443)" in texts(visible(ui)))
    assert wait(wiz.setup_button.is_sensitive)
    assert main_buttons(visible(ui)) == ["Use another server"]
    press(ui, "Set up the server")
    assert wait(lambda: "In use by: nginx" in texts(visible(ui)))
    assert local.calls == [("configure", DOMAIN)]


def test_the_helper_refusing_busy_ports_is_explained(ui, tmp_path):
    wiz = install_page(ui, tmp_path, local=FakeLocal(configure=HelperResult(False, "ports_busy", {"BUSY_BY": "docker-proxy"})))
    press(ui, "Set up the server")
    assert wait(lambda: "Another program already uses the web ports" in texts(visible(ui)))
    assert "docker-proxy" in texts(visible(ui))  # what to stop
    assert not wiz.progress.is_done("https")


def test_changed_network_name_is_said(ui, tmp_path):
    install_page(ui, tmp_path, local=FakeLocal(configure=HelperResult(True, "ok", {"LISTEN": "127.0.0.1:8080", "OLD_NETWORK_NAME": "example.net", "NETWORK_NAME": "brp.internal"})))
    press(ui, "Set up the server")
    assert wait(lambda: "from example.net to brp.internal" in texts(visible(ui)))


def test_kept_firewall_rule_is_said(ui, tmp_path):
    install_page(ui, tmp_path, local=FakeLocal(firewall=HelperResult(False, "own_rule", {"KEPT_RULES": "deny 80/tcp"})))
    press(ui, "Set up the server")
    assert wait(lambda: "The firewall keeps its own rule: deny 80/tcp" in texts(visible(ui)))


def test_setup_still_running_is_explained(ui, tmp_path):
    install_page(ui, tmp_path, local=FakeLocal(configure=HelperResult(False, "in_progress")))
    press(ui, "Set up the server")
    assert wait(lambda: "Another change to the server is still running." in texts(visible(ui)))


@pytest.mark.parametrize("result", ["error", "not_running", "caddy_invalid"])
def test_unrestored_settings_are_named(ui, tmp_path, result):
    install_page(ui, tmp_path, local=FakeLocal(configure=HelperResult(False, result, {"NOT_RESTORED": "caddy.service"})))
    press(ui, "Set up the server")
    assert wait(lambda: "could not be put back: caddy.service" in texts(visible(ui)))


def test_failed_service_is_named(ui, tmp_path):
    install_page(ui, tmp_path, local=FakeLocal(configure=HelperResult(False, "not_running", {"SERVICE": "caddy"})))
    press(ui, "Set up the server")
    assert wait(lambda: "Caddy did not start." in texts(visible(ui)))
    assert "journalctl -u caddy" in texts(visible(ui)) and "Headscale did not start." not in texts(visible(ui))


def test_a_headscale_already_answering_at_the_address_is_offered_instead(ui, tmp_path):
    local = FakeLocal()
    wiz = install_page(ui, tmp_path, ready=False, local=local, check_server=lambda address, host: HEALTHY)
    assert wait(lambda: "A Headscale server already answers at this address." in texts(visible(ui)))
    press(ui, "Use this server")
    assert visible(ui).get_tag() == "hs-this-computer" and local.calls == []
    assert wiz.progress.mode == "another_server" and wiz.progress.is_done("headscale")


def test_a_proxied_server_is_not_used_instead(ui, tmp_path):
    wiz = install_page(ui, tmp_path, ready=False, check_server=lambda address, host: replace(HEALTHY, resolved=(PROXY,)))
    assert wait(lambda: "orange cloud" in texts(visible(ui)))
    assert not buttons(visible(ui), "Use this server") and buttons(visible(ui), "Check again")
    assert not wiz.progress.is_done("dns") and not wiz.progress.is_done("headscale")


ROUTER_ANSWERS = ServerCheck(ServerAddress(DOMAIN), dns="ok", port="ok", https="failed", problem="tls_invalid", resolved=(PUBLIC,), details=("tls: self-signed certificate",))


def test_a_server_on_this_computer_is_checked_directly_when_the_router_answers_itself(ui, tmp_path):
    # The name leads to this computer's public address; from inside, the
    # router (no hairpin NAT) answers with its own certificate.
    local = FakeLocal()
    wiz = wizard(ui, tmp_path, local=local, check_server=lambda address, host: HEALTHY if host == "127.0.0.1" else ROUTER_ANSWERS)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: "Server found" in texts(visible(ui)))
    assert "This server runs on this computer." in texts(visible(ui))
    assert wiz.progress.on_this_computer and wiz.progress.is_done("headscale")
    press(ui, "Next")
    assert wait(lambda: visible(ui).get_tag() == "hs-this-computer")
    assert local.calls == [("hosts-pin", DOMAIN)]  # before any API call or join


def test_a_name_already_in_the_hosts_file_is_left_alone(ui, tmp_path):
    local = FakeLocal(**{"hosts-pin": HelperResult(False, "hosts_conflict")})
    wiz = wizard(ui, tmp_path, local=local, check_server=lambda address, host: HEALTHY if host == "127.0.0.1" else ROUTER_ANSWERS)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: "Server found" in texts(visible(ui)))
    press(ui, "Next")
    assert wait(lambda: "This name is already set in /etc/hosts." in texts(visible(ui)))
    assert visible(ui).get_tag() == "hs-remote"


def test_a_remote_check_elsewhere_is_never_retried_through_this_computer(ui, tmp_path):
    asked = []
    elsewhere = ServerCheck(ServerAddress(DOMAIN), dns="ok", port="ok", https="failed", problem="tls_invalid", resolved=("198.51.100.7",))
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: asked.append(host) or elsewhere)
    wiz.choose_another_server()
    wiz.remote_entry.set_text(DOMAIN)
    press(ui, "Check server")
    assert wait(lambda: "certificate is not valid" in texts(visible(ui)))
    assert asked == [""] and not wiz.progress.on_this_computer


def test_a_failed_check_always_has_a_way_out(ui, tmp_path):
    wiz = wizard(ui, tmp_path, check_server=lambda address, host: NOT_THERE)
    wiz.choose_another_server()
    wiz.remote_entry.set_text("ruscher.example.com")
    press(ui, "Check server")
    assert wait(lambda: bool(buttons(visible(ui), "Use a different address")))
    assert buttons(visible(ui), "Start over") and buttons(visible(ui), "Guided server setup")
    press(ui, "Use a different address")
    assert wiz.remote_entry.get_text() == ""


def approval_page(ui, tmp_path):
    wiz = wizard(ui, tmp_path, service=WizardService([on_network()]))
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain", user="player")
    wiz.service.credentials.save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-REMOTEKEY", scope=f"https://{DOMAIN}")
    wiz._push(wiz._another_device_page())
    return wiz


def test_a_waiting_phone_is_approved_with_the_line_it_shows(ui, tmp_path):
    wiz = approval_page(ui, tmp_path)
    assert "Approve a device" in texts(visible(ui))
    wiz.approval.entry.set_text("headscale auth register --auth-id hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX --user USERNAME")
    press(ui, "Approve")
    assert wait(lambda: "pixel-8 was added to your network." in texts(visible(ui)))
    assert FakeApi.registered == [(f"https://{DOMAIN}", "player", "hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX")]  # the network's user, not USERNAME
    assert wiz.approval.entry.get_text() == "" and wiz.progress.is_done("another_device")


def test_a_wrong_or_expired_code_is_explained(ui, tmp_path):
    wiz = approval_page(ui, tmp_path)
    wiz.approval.entry.set_text("not a code")
    press(ui, "Approve")
    assert "This is not a code from the other device." in texts(visible(ui)) and FakeApi.registered == []
    FakeApi.accept = False
    wiz.approval.entry.set_text("ABCDEFGHIJKLMNOPQRSTUVWX")
    press(ui, "Approve")
    assert wait(lambda: "The code was not accepted." in texts(visible(ui)))
    assert not wiz.progress.is_done("another_device")


def test_without_an_api_key_a_device_is_approved_on_the_server_here(ui, tmp_path, monkeypatch):
    asked = []

    def approve_here(url, user, code):
        asked.append((url, user, code))
        return HelperResult(True, "ok", {"NODE_NAME": "pixel-8"})

    monkeypatch.setattr("big_remote_play.private_network.headscale_server.approve_here", approve_here)
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="this_computer", domain=DOMAIN, address_kind="domain", user="ruscher")
    wiz._push(wiz._another_device_page())
    assert "Approve a device" in texts(visible(ui))
    wiz.approval.entry.set_text("headscale auth register --auth-id hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX --user USERNAME")
    press(ui, "Approve")
    assert wait(lambda: "pixel-8 was added to your network." in texts(visible(ui)))
    assert asked == [(f"https://{DOMAIN}", "ruscher", "hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX")]  # the network's user, never USERNAME
    assert wiz.progress.is_done("another_device") and FakeApi.registered == []


def test_a_dismissed_password_dialog_says_how_to_try_again(ui, tmp_path, monkeypatch):
    monkeypatch.setattr("big_remote_play.private_network.headscale_server.approve_here", lambda url, user, code: HelperResult(False, "not_authorized"))
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="this_computer", domain=DOMAIN, address_kind="domain", user="ruscher")
    wiz._push(wiz._another_device_page())
    wiz.approval.entry.set_text("hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX")
    press(ui, "Approve")
    assert wait(lambda: "Not approved" in texts(visible(ui)))
    assert not wiz.progress.is_done("another_device")


def test_a_server_elsewhere_without_a_key_shows_the_real_command(ui, tmp_path, monkeypatch):
    monkeypatch.setattr("big_remote_play.private_network.headscale_server.approve_here", lambda url, user, code: None)
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain", user="ruscher")
    wiz._push(wiz._another_device_page())
    wiz.approval.entry.set_text("ABCDEFGHIJKLMNOPQRSTUVWX")
    press(ui, "Approve")
    assert wait(lambda: "sudo headscale auth register --auth-id hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX --user ruscher" in texts(visible(ui)))
    assert "USERNAME" not in texts(visible(ui))


def test_a_server_running_here_is_added_without_pasting_any_key(ui, tmp_path, monkeypatch):
    """The server set up on this computer was later checked
    as "Another server" and step 6 asked for an API key the person never had."""
    monkeypatch.setattr("big_remote_play.private_network.headscale_server.serves_here", lambda url, **kwargs: "127.0.0.1:8080" if url == f"https://{DOMAIN}" else "")
    local = FakeLocal()
    wiz = wizard(ui, tmp_path, local=local)
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain")
    wiz._push(wiz._this_computer_page())
    content = texts(visible(ui))
    assert "The server runs on this computer" in content and "Use the API key" not in content
    assert wiz.progress.mode == "this_computer" and wiz.progress.local_api == "http://127.0.0.1:8080"
    press(ui, "Add this computer")
    assert wait(lambda: "This computer is connected" in texts(visible(ui)))
    assert local.calls == [("create-user", "player"), ("create-apikey",)]
    assert FakeApi.created == [("http://127.0.0.1:8080", "1", 1)]
    assert wiz.service.manager.joins == [(f"https://{DOMAIN}", "hskey-auth-ONETIME")]


def test_the_owner_gets_real_commands_never_a_placeholder_user(ui, tmp_path):
    wiz = wizard(ui, tmp_path)
    wiz.progress = SetupProgress(mode="another_server", domain=DOMAIN, address_kind="domain")
    wiz._push(wiz._this_computer_page())
    assert "sudo headscale apikeys create --expiration 90d" in texts(visible(ui))
    wiz._show_approval(f"https://{DOMAIN}/register/hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX")
    content = texts(visible(ui))
    assert "sudo headscale users create player" in content
    assert "sudo headscale auth register --auth-id hskey-authreq-ABCDEFGHIJKLMNOPQRSTUVWX --user player" in content
    assert "USER" not in content.replace("users", "").replace("--user player", "")


def test_a_phone_is_told_to_use_this_computers_private_address_not_the_server(ui, tmp_path):
    """Moonlight on a phone was given the server's internet
    name (the Headscale server) and could not connect."""
    service = WizardService([ProviderStatus(P.HEADSCALE, S.CONNECTED, self_device=PeerDevice("game-pc", ("100.64.0.1",), is_self=True))])
    wiz = wizard(ui, tmp_path, service=service)
    wiz.progress = SetupProgress(mode="this_computer", domain=DOMAIN, address_kind="domain", user="player")
    wiz._push(wiz._another_device_page())
    content = texts(visible(ui))
    assert "On a phone or tablet" in content and "Use an alternate server" in content
    assert wait(lambda: "Type 100.64.0.1, not the server's address" in texts(visible(ui)))
    found, stack = [], [visible(ui)]
    while stack:
        widget = stack.pop()
        if getattr(widget, "_brp_qr_text", None):
            found.append(widget._brp_qr_text)
        child = widget.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    assert found == [f"https://{DOMAIN}"]
