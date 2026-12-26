"""**Set up Headscale**: a step-by-step wizard, as pages of Connect your devices.

Written for someone who has never heard of DNS or HTTPS: every page asks one
thing in plain words, fills in what Big Remote Play already knows, and checks
the step before it is marked done. Technical words live in expanders.

Two paths:

* **This computer** — find the public address, give it a name (a domain is
  recommended; DigitalPlat and Cloudflare are guided), install and configure
  Headscale behind Caddy (automatic HTTPS) through the reviewed PolicyKit
  helper, create the private network and add this computer;
* **Another server** — check the server step by step (name, port, HTTPS,
  Headscale), guide its setup when it is not ready, then add this computer
  with an API key, a one-time key, or the owner's approval.

Progress is saved without secrets (:class:`SetupStore`), so the setup
continues after a restart. Blocking work runs on one :class:`Worker`; results
after the wizard was left are dropped.
"""

from __future__ import annotations

import getpass
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango

from big_remote_play.private_network import dns_check, public_address
from big_remote_play.private_network.headscale_server import (
    DEFAULT_USER,
    HelperResult,
    LocalServer,
    ServerCheck,
    SetupProgress,
    SetupStore,
    check_server,
    parse_server_address,
    pin_line,
    pinned_names,
    preauth_key_kind,
    valid_user_name,
    web_ports_in_use,
)
from big_remote_play.private_network.http import ApiErrorKind, ApiResult
from big_remote_play.private_network.models import ConnectionState, ProviderId, ProviderStatus
from big_remote_play.private_network.redaction import redact
from big_remote_play.utils.i18n import _
from big_remote_play.utils.uri import open_uri
from big_remote_play.utils.vpn_accounts import VPNAccountManager

from .components import note, release_widgets, weakly
from .network_common import (
    RowGroup,
    Worker,
    administrator_sign_in_words,
    api_error_message,
    copy_row,
    in_stack,
    loading_row,
    message_row,
    notice,
    push_page,
    scroll_to,
    server_busy_words,
    turn_on_again,
)

_log = logging.getLogger("big-remoteplay")

if TYPE_CHECKING:
    from big_remote_play.private_network.service import PrivateNetworkService

DIGITALPLAT_URL = "https://dashboard.digitalplat.org"
CLOUDFLARE_URL = "https://dash.cloudflare.com"
HEADSCALE_RELEASES = "https://github.com/juanfont/headscale/releases"
HTTPS_WAIT_SECONDS = 90.0


def step_name(step: str) -> str:
    return {
        "server": _("Server"),
        "domain": _("Domain"),
        "dns": _("DNS"),
        "https": _("Secure connection (HTTPS)"),
        "headscale": _("Headscale"),
        "this_computer": _("This computer"),
        "another_device": _("Add another device"),
    }[step]


def server_problem_words(check: ServerCheck) -> tuple[str, str]:
    """``(sentence, detail)`` for a failed server check, in plain words."""
    port = check.address.port if check.address is not None else 443
    return {
        "invalid": (_("This is not a server address."), _("Example: headscale.example.com or 203.0.113.10")),
        "dns": (_("This name does not lead to a server yet."), _("If you just set up the domain, wait a little and check again.")),
        "refused": (_("The Headscale server is not reachable."), _("Connection refused on port {port}.").format(port=port)),
        "timeout": (_("The Headscale server is not reachable."), _("No answer on port {port}. A firewall or the router may block it.").format(port=port)),
        "unreachable": (_("The Headscale server is not reachable."), _("The network cannot reach it on port {port}.").format(port=port)),
        "tls_invalid": (_("The server's secure certificate is not valid."), _("HTTPS is not set up correctly for this address.")),
        "tls_failed": (_("A secure connection could not be made."), _("HTTPS is not set up correctly for this address.")),
        "not_headscale": (_("Something answers there, but it is not a Headscale server."), _("Check that Headscale runs behind this address.")),
    }.get(check.problem, (_("The server could not be checked."), ""))


def record_name(domain: str, zone: str) -> str:
    """What to type in the DNS record's Name field: ``headscale``, or ``@`` for the zone itself."""
    if not zone or domain == zone:
        return "@"
    if domain.endswith("." + zone):
        return domain[: -len(zone) - 1]
    return domain.split(".", 1)[0]


def default_user_name() -> str:
    try:
        name = re.sub(r"[^a-z0-9._-]", "", getpass.getuser().lower())
    except (OSError, KeyError):
        name = ""
    return name if valid_user_name(name) else DEFAULT_USER


def _label(text: str, *classes: str, role: Gtk.AccessibleRole = Gtk.AccessibleRole.LABEL) -> Gtk.Label:
    label = Gtk.Label(label=text, xalign=0, wrap=True, accessible_role=role)
    label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    for css in classes:
        label.add_css_class(css)
    return label


def _button(text: str, callback: Callable[[], object], *, suggested: bool = False, destructive: bool = False) -> Gtk.Button:
    button = Gtk.Button(label=text)
    button.add_css_class("pill")
    if suggested:
        button.add_css_class("suggested-action")
    if destructive:
        button.add_css_class("destructive-action")
    button.connect("clicked", lambda _button: callback())
    return button


def _set_suggested(button: Gtk.Button, suggested: bool) -> None:
    """One main button on the page: another one appeared, or is gone again."""
    if suggested:
        button.add_css_class("suggested-action")
    else:
        button.remove_css_class("suggested-action")


def _actions(*buttons: Gtk.Widget) -> Gtk.FlowBox:
    """Buttons side by side, wrapping one under the other on a narrow window."""
    flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, min_children_per_line=1, max_children_per_line=3, homogeneous=False, halign=Gtk.Align.START)
    flow.set_column_spacing(12)
    flow.set_row_spacing(8)
    for button in buttons:
        flow.append(button)
        button.get_parent().set_focusable(False)
    return flow


def _group(title: str = "", description: str = "", *rows: Gtk.Widget) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup(title=title, description=description)
    for row in rows:
        group.add(row)
    return group


def _value_row(title: str, value: str, toast: Callable[[str], None], *, subtitle: str = "") -> Adw.ActionRow:
    row = copy_row(title, value, toast=toast, subtitle=subtitle or value)
    return row


class HeadscaleWizard:
    """Controller of the wizard's pages. One instance per opening."""

    def __init__(
        self,
        main_window,
        navigation: Adw.NavigationView,
        *,
        service_factory: Callable[[], PrivateNetworkService] | None = None,
        store: SetupStore | None = None,
        local: LocalServer | None = None,
        deps: SimpleNamespace | None = None,
        on_finished: Callable[[], object] | None = None,
        on_restart: Callable[[], object] | None = None,
    ) -> None:
        from big_remote_play.private_network.service import default_service

        self.window = main_window
        self.navigation = navigation
        self.service_factory = service_factory or default_service
        self.store = store or SetupStore()
        self.local = local or LocalServer()
        self.on_finished = on_finished or (lambda: None)
        self.on_restart = on_restart
        defaults = SimpleNamespace(
            detect=lambda force: public_address.cached_public_addresses(force=force),
            nameservers=lambda zone, expected: dns_check.check_nameservers(zone, expected=expected),
            zone_of=lambda domain: dns_check.zone_of(dns_check.DnsClient(), domain),
            record=lambda name, expected, rtype: dns_check.check_record(name, expected, rtype=rtype),
            check_server=lambda address, connect_host: check_server(address, connect_host=connect_host),
            web_ports=web_ports_in_use,
            account_manager=lambda: VPNAccountManager(main_window.system_check),  # one for each attempt to join: a cancelled one starts nothing more
            open_uri=open_uri,
            sleep=time.sleep,
            clock=time.monotonic,
        )
        if deps is not None:
            for key, value in vars(deps).items():
                setattr(defaults, key, value)
        self.deps = defaults
        self.progress = self.store.load()
        self.report: public_address.PublicAddressReport | None = None
        self.worker = Worker()
        self.root: Adw.NavigationPage | None = None
        self.pages: dict[str, Adw.NavigationPage] = {}
        self.last_check: ServerCheck | None = None
        self.switch_dialog: Adw.AlertDialog | None = None
        self._joining = False
        self._sign_in: VPNAccountManager | None = None
        self._given_up = False  # of an attempt that goes on by itself
        self.approval = None

    # ── lifecycle ──────────────────────────────────────────────────────────
    def present(self, *, server: str = "") -> Adw.NavigationPage:
        """The wizard's first page; ``server`` (a known address) goes straight to checking it."""
        self.root = self._start_page()
        push_page(self.navigation, self.root, on_closed=self.close)
        if server:
            self.progress = replace(self.progress, mode="another_server")
            self._push(self._remote_page(prefill=server))
        return self.root

    def close(self) -> None:
        self.worker.close()
        self._leave_join()
        release_widgets(self, keep=("window", "navigation"))

    def toast(self, text: str) -> None:
        show = getattr(self.window, "show_toast", None)
        if callable(show):
            show(text)

    def _save(self, progress: SetupProgress) -> None:
        self.progress = progress
        try:
            self.store.save(progress)
        except OSError:
            self.toast(_("The setup progress could not be saved."))

    def _mark(self, *steps: str) -> None:
        progress = self.progress
        for step in steps:
            progress = progress.mark(step)
        self._save(progress)

    def _push(self, page: Adw.NavigationPage, *, on_closed: Callable[[], object] | None = None) -> Adw.NavigationPage:
        tag = page.get_tag() or ""
        if tag:
            # A step visited again (the server check after setting up its
            # domain) replaces its earlier page: tags are unique in a stack.
            existing = self.navigation.find_page(tag)
            if existing is not None and existing is not self.root and in_stack(self.navigation, existing):
                previous = self.navigation.get_previous_page(existing)
                if previous is not None:
                    self.navigation.pop_to_page(previous)
            self.pages[tag] = page
        return push_page(self.navigation, page, on_closed=on_closed)

    def _later(self, callback: Callable[[], object]) -> Callable[[], None]:
        """A callback safe to call from a worker thread (dropped once the wizard closed)."""
        generation = self.worker.generation

        def run() -> bool:
            if not self.worker._closed and generation == self.worker.generation:
                callback()
            return False

        def schedule() -> None:
            GLib.idle_add(run)

        return schedule

    # ── page frame ─────────────────────────────────────────────────────────
    def _page(self, tag: str, title: str, heading: str, body: str, *widgets: Gtk.Widget, step: str = "") -> Adw.NavigationPage:
        from .network_devices import page

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        if step and step in self.progress.steps:
            steps = self.progress.steps
            caption = _label(_("Step {number} of {total} · {name}").format(number=steps.index(step) + 1, total=len(steps), name=step_name(step)), "dim-label", "caption-heading")
            box.append(caption)
        box.append(_label(heading, "title-2", role=Gtk.AccessibleRole.HEADING))
        if body:
            box.append(_label(body, "dim-label"))
        for widget in widgets:
            box.append(widget)
        return page(title, box, tag=tag)

    def _progress_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_("Headscale setup"))
        upcoming = self.progress.next_step
        for step in self.progress.steps:
            done = self.progress.is_done(step)
            word = _("Done") if done else (_("Next") if step == upcoming else _("Not yet"))
            row = Adw.ActionRow(use_markup=False, title=step_name(step), subtitle=word)
            from big_remote_play.utils.icons import create_icon_widget

            icon = create_icon_widget("brp-emblem-ok-symbolic" if done else ("go-next-symbolic" if step == upcoming else "brp-media-record-symbolic"), size=16, css_class="brp-row-icon")
            icon.set_valign(Gtk.Align.CENTER)
            if done:
                icon.add_css_class("success")
            elif step != upcoming:
                icon.add_css_class("dim-label")
            row.add_prefix(icon)
            group.add(row)
        return group

    # ── start ──────────────────────────────────────────────────────────────
    def _start_page(self) -> Adw.NavigationPage:
        from .guided_setup import choice_card

        widgets: list[Gtk.Widget] = []
        if self.progress.started:
            widgets.append(self._progress_group())
            widgets.append(_actions(_button(_("Continue setup"), self.resume, suggested=True), _button(_("Start over"), self._confirm_restart)))
        else:
            widgets.append(_label(_("Where will your Headscale server run?"), "title-3"))
            widgets.append(note(_("The Headscale server needs to stay available so your devices can find each other."), "brp-network-server-symbolic"))
            widgets.append(choice_card(_("Another server"), _("Use a VPS or another computer that stays online."), "brp-network-server-symbolic", self.choose_another_server, badge=_("Recommended")))
            widgets.append(choice_card(_("This computer"), _("Use this PC as the Headscale server."), "brp-computer-symbolic", self.choose_this_computer))
        return self._page("hs-setup", _("Set up Headscale"), _("Set up Headscale"), _("Headscale gives you your own private network server."), *widgets)

    def resume(self) -> None:
        """Open the page of the first step that is not verified yet."""
        progress = self.progress
        step = progress.next_step
        builder: Callable[[], Adw.NavigationPage]
        if step == "this_computer":
            self._open_this_computer()
            return
        elif step == "another_device" or not step:
            builder = self._another_device_page
        elif progress.mode == "this_computer":
            if step == "server":
                self.choose_this_computer()
                return
            if not progress.address_kind:
                builder = self._address_page
            elif step in ("domain", "dns"):
                if not progress.domain:
                    builder = self._have_domain_page
                elif step == "domain" and progress.dns_manager == "cloudflare":
                    builder = self._cloudflare_page
                else:
                    builder = self._record_page
            else:
                builder = self._install_page
        elif step in ("domain", "dns") and progress.address_kind == "domain" and progress.domain and progress.server_ip:
            builder = self._record_page
        else:
            builder = self._remote_page
        self._push(builder())

    def _confirm_restart(self) -> None:
        from .network_common import confirm

        pinned = pinned_names()

        def restart() -> None:
            try:
                self.store.clear()
            except OSError:
                notice(self.navigation, _("The finished steps could not be forgotten."), _("Remove this file yourself, then try again: {path}").format(path=self.store.path))
                return
            self.progress = SetupProgress()
            if self.root is not None and in_stack(self.navigation, self.root):
                previous = self.navigation.get_previous_page(self.root)
                if previous is not None:
                    self.navigation.pop_to_page(previous)
            if self.on_restart is not None:
                GLib.idle_add(lambda: self.on_restart() and False)  # type: ignore[misc]

        def start_over() -> None:
            if not pinned:
                restart()
                return
            self.worker.submit(self._unpin_earlier, lambda left: self._still_pinned_dialog(*left) if left else restart(), failed=lambda _error: self._still_pinned_dialog(pinned[0], "error"))

        body = _("The finished steps are forgotten. Nothing on the server is removed.")
        if pinned:
            # TRANSLATORS: {servers} is one server name, or several separated by commas.
            forgotten = _("This computer also forgets that {servers} runs here (a line in /etc/hosts). This asks for the administrator password.")
            body += "\n\n" + forgotten.format(servers=", ".join(pinned))
        confirm(self.navigation, _("Start over?"), body, _("Start over"), start_over)

    def _unpin_earlier(self, keep: str = "") -> tuple[str, str] | None:
        """Blocking: remove the /etc/hosts line of every server but ``keep``; the name whose line stayed and the helper's result."""
        for name in pinned_names():
            if name != keep and not (outcome := self.local.run("hosts-unpin", name)).ok:
                return name, outcome.result
        return None

    def _still_pinned_dialog(self, name: str, result: str) -> None:
        if result == "in_progress":
            notice(self.navigation, *server_busy_words())
            return
        heading = _("/etc/hosts still says that {server} runs on this computer.").format(server=name)
        # TRANSLATORS: {line} is a line of the file /etc/hosts.
        body = _("Try again and give the administrator password, or remove this line yourself: {line}").format(line=pin_line(name))
        notice(self.navigation, heading, body)

    def choose_this_computer(self) -> None:
        self._save(replace(self.progress, mode="this_computer", port=443))
        self._push(self._internet_page())

    def choose_another_server(self) -> None:
        self._save(replace(SetupProgress(), mode="another_server"))
        self._push(self._remote_page())

    # ── this computer: its internet address ────────────────────────────────
    def _internet_page(self) -> Adw.NavigationPage:
        self.internet_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        page = self._page(
            "hs-internet",
            _("Your internet connection"),
            _("Your internet connection"),
            _("Big Remote Play looks for the address the internet sees for this computer."),
            self.internet_box,
            step="server",
        )
        self._detect(force=False)
        return page

    def _detect(self, *, force: bool) -> None:
        self._replace(self.internet_box, _group("", "", loading_row(_("Checking your internet connection…"))))
        self.worker.submit(lambda: self.deps.detect(force), self._show_report, failed=lambda _error: self._show_report(None))

    @staticmethod
    def _replace(box: Gtk.Box, *widgets: Gtk.Widget) -> None:
        while child := box.get_first_child():
            box.remove(child)
        for widget in widgets:
            box.append(widget)

    def _show_report(self, report) -> None:
        self.report = report
        widgets: list[Gtk.Widget] = []
        if report is None or not report.ipv4:
            widgets.append(_group("", "", message_row(_("We could not find your public address"), _("Check that this computer is connected to the internet."), "dialog-warning-symbolic")))
            widgets.append(_actions(_button(_("Check again"), lambda: self._detect(force=True), suggested=True), _button(_("Use another server"), self.choose_another_server)))
        else:
            rows = [_value_row(_("Your public IP"), report.ipv4, self.toast, subtitle=f"{report.ipv4} · {_('Detected automatically')}")]
            if report.ipv6_on_this_computer:
                rows.append(_value_row(_("Public IPv6"), report.ipv6, self.toast, subtitle=f"{report.ipv6} · {_('Detected automatically')}"))
            widgets.append(_group("", "", *rows))
            if report.cgnat:
                warning = _group("", "", message_row(_("Your internet provider may block incoming connections."), _("Headscale may work better on a VPS."), "dialog-warning-symbolic"))
                widgets.append(warning)
                widgets.append(_actions(_button(_("Use another server"), self.choose_another_server, suggested=True), _button(_("Continue anyway"), self._accept_address)))
            else:
                widgets.append(_actions(_button(_("Next"), self._accept_address, suggested=True)))
        widgets.append(self._technical(self._report_details(report)))
        self._replace(self.internet_box, *widgets)

    @staticmethod
    def _report_details(report) -> list[str]:
        if report is None:
            return [_("No answer from the address services.")]
        cgnat = {None: _("unknown"), True: _("suspected"), False: _("not detected")}[report.cgnat]
        lines = [
            f"IPv4: {report.ipv4 or '-'} ({report.ipv4_source or _('not found')})",
            f"IPv6: {report.ipv6 or '-'} ({report.ipv6_source or _('not found')})",
            _("On this computer: {addresses}").format(addresses=", ".join([*report.local_ipv4, *([report.ipv6] if report.ipv6_on_this_computer else [])]) or "-"),
            _("Router (UPnP): {address}").format(address=report.router_external or _("not found")),
            f"CGNAT: {cgnat} {report.cgnat_reason}".rstrip(),
        ]
        if report.rejected:
            lines.append(_("Not public, ignored: {addresses}").format(addresses=", ".join(report.rejected)))
        return lines

    def _technical(self, lines: Sequence[str], *, title: str = "") -> Adw.PreferencesGroup:
        expander = Adw.ExpanderRow(use_markup=False, title=title or _("Technical details"))
        row = Adw.ActionRow(use_markup=False, title="\n".join(lines) or _("No details reported."))
        row.set_title_lines(0)
        row.set_title_selectable(True)
        expander.add_row(row)
        return _group("", "", expander)

    def _accept_address(self) -> None:
        report = self.report
        if report is None or not report.ipv4:
            return
        ipv6 = report.ipv6 if report.ipv6_on_this_computer else ""
        self._save(replace(self.progress, server_ip=report.ipv4, server_ipv6=ipv6).mark("server"))
        self._push(self._address_page())

    # ── how it is reached ──────────────────────────────────────────────────
    def _address_page(self) -> Adw.NavigationPage:
        from .guided_setup import choice_card

        return self._page(
            "hs-address",
            _("Server address"),
            _("How should your Headscale server be reached?"),
            "",
            choice_card(_("Use a domain"), _("Easier and safer. Example: headscale.example.com"), "brp-network-workgroup-symbolic", self._use_domain, badge=_("Recommended")),
            choice_card(_("Use the detected address"), _("Advanced. HTTPS certificates can be harder to configure with an IP address."), "brp-address-symbolic", self._use_ip),
            step="domain",
        )

    def _use_domain(self) -> None:
        self._save(replace(self.progress, address_kind="domain"))
        self._push(self._have_domain_page())

    def _use_ip(self) -> None:
        self._save(replace(self.progress, address_kind="ip", domain="").unmark("domain", "dns"))
        self._push(self._install_page())

    def _have_domain_page(self) -> Adw.NavigationPage:
        from .guided_setup import choice_card

        return self._page(
            "hs-have-domain",
            _("Domain"),
            _("Do you already have a domain?"),
            _("A domain is a name like example.com. Your server gets a name inside it, like headscale.example.com."),
            choice_card(_("Yes"), _("I already own a domain"), "brp-emblem-ok-symbolic", lambda: self._push(self._domain_entry_page())),
            choice_card(_("No"), _("Help me get one"), "brp-help-browser-symbolic", lambda: self._push(self._get_domain_page())),
            step="domain",
        )

    def _domain_entry_page(self) -> Adw.NavigationPage:
        self.domain_entry = Adw.EntryRow(title=_("Domain or subdomain"), use_markup=False)
        self.domain_entry.set_text(self.progress.domain)
        self.domain_entry.connect("entry-activated", lambda _row: self._submit_domain())
        hint = _label(_("Example: headscale.example.com"), "dim-label", "caption")
        self.cloudflare_check = Gtk.CheckButton()
        other = Gtk.CheckButton(group=self.cloudflare_check)
        (other if self.progress.dns_manager == "other" else self.cloudflare_check).set_active(True)
        manager = _group(_("Where do you manage DNS?"), _("DNS is where your domain's records live."))
        for check, name in ((self.cloudflare_check, _("Cloudflare")), (other, _("Other"))):
            check.update_property([Gtk.AccessibleProperty.LABEL], [name])
            row = Adw.ActionRow(use_markup=False, title=name, activatable_widget=check)
            row.add_prefix(check)
            manager.add(row)
        self.domain_status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        return self._page(
            "hs-domain",
            _("Domain"),
            _("Your domain"),
            "",
            _group("", "", self.domain_entry),
            hint,
            manager,
            self.domain_status,
            _actions(_button(_("Continue"), self._submit_domain, suggested=True)),
            step="domain",
        )

    def _submit_domain(self) -> None:
        try:
            domain = dns_check.normalize_domain(self.domain_entry.get_text())
        except ValueError:
            self.domain_entry.add_css_class("error")
            self._replace(self.domain_status, _group("", "", message_row(_("This is not a domain."), _("Example: headscale.example.com"), "dialog-warning-symbolic")))
            return
        self.domain_entry.remove_css_class("error")
        manager = "cloudflare" if self.cloudflare_check.get_active() else "other"
        port = self.progress.port if domain == self.progress.domain else 443
        self._save(replace(self.progress, domain=domain, port=port, has_domain=True, dns_manager=manager, registrar=""))
        self._replace(self.domain_status, _group("", "", loading_row(_("Checking your domain…"))))
        page = self.navigation.get_visible_page()

        def work():
            zone = self.deps.zone_of(domain)
            if dns_check.is_registry(zone):
                return "", dns_check.NameserverCheck("missing", zone)
            return zone, self.deps.nameservers(zone, ())

        def done(result) -> None:
            if self.navigation.get_visible_page() is not page:
                return
            zone, check = result
            self._zone = zone
            if check.state == "missing":
                self._replace(self.domain_status, _group("", "", message_row(_("This domain does not exist yet."), _("Check the name, or register it first."), "dialog-warning-symbolic")))
                return
            if check.state == "error":
                self._replace(self.domain_status, _group("", "", message_row(_("The domain could not be checked."), _("Check your internet connection and try again."), "dialog-warning-symbolic")))
                return
            self._replace(self.domain_status)
            if manager == "cloudflare" and check.state != "cloudflare":
                self._push(self._cloudflare_page())
                return
            self._mark("domain")
            self._push(self._record_page())

        self.worker.submit(work, done, failed=lambda _error: done(("", dns_check.NameserverCheck("error"))))

    # ── no domain yet: DigitalPlat ─────────────────────────────────────────
    def _get_domain_page(self) -> Adw.NavigationPage:
        self.registered_entry = Adw.EntryRow(title=_("The domain you registered"), use_markup=False)
        if self.progress.registrar == "digitalplat" and self.progress.domain.count(".") >= 2:
            self.registered_entry.set_text(self.progress.domain.split(".", 1)[1])
        steps = [
            (_("Create or sign in to your DigitalPlat account."), [_button(_("Open DigitalPlat"), lambda: self.deps.open_uri(self.navigation, DIGITALPLAT_URL))]),
            (
                _("Choose Register, check the domain name you want, and read the current availability and rules shown by DigitalPlat."),
                [_group("", "", self.registered_entry), _label(_("Example: mydomain.dpdns.org"), "dim-label", "caption")],
            ),
            (
                _("DigitalPlat needs the nameservers from your DNS provider. Cloudflare is free; Big Remote Play guides you."),
                [_button(_("Set up Cloudflare"), self._digitalplat_to_cloudflare, suggested=True)],
            ),
        ]
        intro = _group(
            "DigitalPlat",
            _("DigitalPlat can provide domains that can be delegated to a DNS provider."),
        )
        return self._page(
            "hs-get-domain",
            _("Get a domain"),
            _("Get a domain"),
            _("You can use a domain you already own or register one with a domain provider."),
            intro,
            self._digitalplat_guide(steps),
            step="domain",
        )

    def _digitalplat_guide(self, steps) -> StepGuide:
        self.digitalplat_guide = StepGuide(steps, on_next=self._digitalplat_next)
        return self.digitalplat_guide

    def _digitalplat_next(self, index: int) -> bool:
        """Leaving step 2 needs the registered domain."""
        if index != 1:
            return True
        try:
            dns_check.normalize_domain(self.registered_entry.get_text())
        except ValueError:
            self.registered_entry.add_css_class("error")
            self.toast(_("Type the domain you registered, for example mydomain.dpdns.org."))
            return False
        self.registered_entry.remove_css_class("error")
        return True

    def _digitalplat_to_cloudflare(self) -> None:
        try:
            registered = dns_check.normalize_domain(self.registered_entry.get_text())
        except ValueError:
            self.toast(_("Type the domain you registered, for example mydomain.dpdns.org."))
            return
        self._zone = registered
        self._save(replace(self.progress, domain=f"headscale.{registered}", port=443, has_domain=False, registrar="digitalplat", dns_manager="cloudflare"))
        self._push(self._cloudflare_page())

    # ── Cloudflare ─────────────────────────────────────────────────────────
    def _zone_name(self) -> str:
        zone = getattr(self, "_zone", "")
        if zone and (self.progress.domain == zone or self.progress.domain.endswith("." + zone)):
            return zone
        parts = self.progress.domain.split(".")
        return ".".join(parts[1:]) if len(parts) > 2 else self.progress.domain

    def _cloudflare_page(self) -> Adw.NavigationPage:
        zone = self._zone_name()
        digitalplat = self.progress.registrar == "digitalplat"
        self.ns_entry = Adw.EntryRow(title=_("Nameservers (optional)"), use_markup=False)
        self.ns_entry.set_text(" ".join(self.progress.nameservers))
        self.ns_status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        example = _group("", "", message_row("xxxx.ns.cloudflare.com", "yyyy.ns.cloudflare.com", "brp-network-server-symbolic"))
        where = _("Copy these two Cloudflare nameservers to DigitalPlat.") if digitalplat else _("Copy these two Cloudflare nameservers to the company where you registered your domain.")
        third: list[Gtk.Widget] = [self._nameserver_rows()]
        if digitalplat:
            third.append(_button(_("Open DigitalPlat"), lambda: self.deps.open_uri(self.navigation, DIGITALPLAT_URL)))
        steps = [
            (
                _("Add your domain to Cloudflare."),
                [_group("", "", _value_row(_("Your domain"), zone, self.toast)), _button(_("Open Cloudflare"), lambda: self.deps.open_uri(self.navigation, CLOUDFLARE_URL))],
            ),
            (_("Cloudflare will show two nameservers."), [example, _group("", "", self.ns_entry), _label(_("Pasting them lets Big Remote Play follow your progress."), "dim-label", "caption")]),
            (where, third),
            (_("Big Remote Play checks your domain."), [self.ns_status, _actions(_button(_("Check again"), self._check_nameservers))]),
        ]
        guide = StepGuide(steps, on_next=self._cloudflare_next, on_show=lambda index: self._check_nameservers() if index == 3 else None)
        self.cloudflare_guide = guide
        return self._page("hs-cloudflare", _("Cloudflare"), _("Set up DNS with Cloudflare"), _("Cloudflare will manage your domain's records. Its free plan is enough."), guide, step="domain")

    def _nameserver_rows(self) -> Gtk.Widget:
        self.ns_copy_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._fill_nameserver_rows()
        return self.ns_copy_box

    def _fill_nameserver_rows(self) -> None:
        rows = [_value_row(_("Nameserver"), name, self.toast) for name in self.progress.nameservers]
        self._replace(self.ns_copy_box, *([_group("", "", *rows)] if rows else []))

    def _cloudflare_next(self, index: int) -> bool:
        if index == 1:
            names = dns_check.parse_nameservers(self.ns_entry.get_text())
            if names and not all(dns_check.is_cloudflare_nameserver(name) for name in names):
                self.ns_entry.add_css_class("error")
                self.toast(_("These are not Cloudflare nameservers. They end in .ns.cloudflare.com."))
                return False
            self.ns_entry.remove_css_class("error")
            self._save(replace(self.progress, nameservers=names))
            self._fill_nameserver_rows()
        return True

    def _check_nameservers(self) -> None:
        zone = self._zone_name()
        expected = self.progress.nameservers
        self._replace(self.ns_status, _group("", "", loading_row(_("Checking nameservers…"))))

        def done(check) -> None:
            if check.state in ("cloudflare", "expected"):
                self._mark("domain")
                self._replace(
                    self.ns_status,
                    _group("", "", message_row(_("Cloudflare is now managing your domain"), zone, "brp-emblem-ok-symbolic")),
                    _actions(_button(_("Next"), lambda: self._push(self._record_page()), suggested=True)),
                )
                return
            if check.state == "missing":
                rows = [message_row(_("This domain does not exist yet."), _("Check the name you registered."), "dialog-warning-symbolic")]
            elif check.state == "error":
                rows = [message_row(_("The domain could not be checked."), _("Check your internet connection and try again."), "dialog-warning-symbolic")]
            else:
                rows = [message_row(_("Your domain still uses other nameservers."), _("This can take a little while.") + "\n" + ", ".join(check.nameservers), "brp-network-idle-symbolic")]
            self._replace(self.ns_status, _group("", "", *rows))

        self.worker.submit(lambda: self.deps.nameservers(zone, expected), done, failed=lambda _error: done(dns_check.NameserverCheck("error")))

    # ── the record ─────────────────────────────────────────────────────────
    def _record_page(self) -> Adw.NavigationPage:
        progress = self.progress
        cloudflare = progress.dns_manager == "cloudflare"
        name = record_name(progress.domain, self._zone_name())
        widgets: list[Gtk.Widget] = []
        self.server_ip_entry = None
        if not progress.server_ip:
            self.server_ip_entry = Adw.EntryRow(title=_("The server's public IP address"), use_markup=False)
            widgets.append(_group(_("Where is the server?"), _("Your VPS provider shows it in its control panel."), self.server_ip_entry))
        summary = _group(
            "",
            "",
            _value_row(_("Domain"), progress.domain, self.toast),
            _value_row(_("Points to"), progress.server_ip or "—", self.toast),
        )
        widgets.append(summary)
        record_rows = [
            _value_row(_("Type"), "A", self.toast),
            _value_row(_("Name"), name, self.toast),
            _value_row(_("IPv4 address"), progress.server_ip or "—", self.toast),
        ]
        if cloudflare:
            proxy = Adw.ActionRow(title=_("Proxy status"), subtitle=_("DNS only — the cloud must be gray."), use_markup=False)
            proxy.set_subtitle_lines(0)
            record_rows.append(proxy)
        where = _("In Cloudflare: DNS → Records → Add record.") if cloudflare else _("Add it where you manage your domain's DNS.")
        widgets.append(_group(_("Add this to Cloudflare.") if cloudflare else _("Add this record."), where, *record_rows))
        if cloudflare:
            widgets.append(_group(_("Keep Proxy status = DNS only"), _("Headscale needs a direct connection to your server. Do not use Cloudflare Tunnel for it either.")))
            widgets.append(
                self._technical(
                    [
                        _(
                            "Cloudflare's proxy (the orange cloud) only passes ordinary web requests. Tailscale clients keep a long-lived, upgraded HTTP connection to Headscale, which the proxy and Cloudflare Tunnel do not carry reliably. With DNS only, the name simply points at your server."
                        )
                    ],
                    title=_("Why?"),
                )
            )
        if progress.server_ipv6:
            widgets.append(
                _group(
                    _("Optional: IPv6"),
                    _("Add this only if your router lets connections in over IPv6. A wrong IPv6 record can break the connection."),
                    _value_row(_("Type"), "AAAA", self.toast),
                    _value_row(_("Name"), name, self.toast),
                    _value_row(_("IPv6 address"), progress.server_ipv6, self.toast),
                )
            )
        self.record_status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        widgets.append(self.record_status)
        self.record_button = _button(_("I added the record"), self._check_record, suggested=True)
        buttons = [self.record_button]
        if cloudflare:
            buttons.append(_button(_("Open Cloudflare"), lambda: self.deps.open_uri(self.navigation, CLOUDFLARE_URL)))
        widgets.append(_actions(*buttons))
        return self._page("hs-record", _("DNS"), _("Point your domain to the server"), "", *widgets, step="dns")

    def _check_record(self) -> None:
        progress = self.progress
        if self.server_ip_entry is not None:
            typed = self.server_ip_entry.get_text().strip()
            if public_address.address_kind(typed) != "public":
                self.server_ip_entry.add_css_class("error")
                self._replace(
                    self.record_status, _group("", "", message_row(_("This is not a public IP address."), _("Addresses like 192.168.x.x only work inside a home network."), "dialog-warning-symbolic"))
                )
                return
            self.server_ip_entry.remove_css_class("error")
            self._save(replace(progress, server_ip=typed))
            progress = self.progress
        domain, ipv4, ipv6 = progress.domain, progress.server_ip, progress.server_ipv6
        self._replace(self.record_status, _group("", "", loading_row(_("Checking your domain…"))))
        _set_suggested(self.record_button, True)

        def work():
            a = self.deps.record(domain, ipv4, "A")
            aaaa = self.deps.record(domain, ipv6, "AAAA") if ipv6 else self.deps.record(domain, ipv4, "AAAA")
            return a, aaaa

        def done(result) -> None:
            a, aaaa = result
            # An AAAA record is optional, but a wrong one breaks IPv6 clients.
            aaaa_bad = aaaa.state in ("wrong", "proxied") and (bool(ipv6) or aaaa.found)
            if a.state == "ready" and not aaaa_bad:
                self._mark("domain", "dns")
                _set_suggested(self.record_button, False)
                after = self._install_page if progress.mode == "this_computer" else (lambda: self._remote_page(check=True))
                self._replace(
                    self.record_status,
                    _group("", "", message_row(_("Domain is ready"), f"{domain} → {ipv4}", "brp-emblem-ok-symbolic")),
                    _actions(_button(_("Next"), lambda: self._push(after()), suggested=True)),
                )
                return
            self._replace(self.record_status, _group("", "", *self._record_problem(a, aaaa if aaaa_bad else None, ipv4)), _actions(_button(_("Check again"), self._check_record)))

        self.worker.submit(work, done, failed=lambda _error: done((dns_check.RecordCheck("error"), dns_check.RecordCheck("missing"))))

    @staticmethod
    def _record_problem(a, aaaa, expected: str) -> list[Gtk.Widget]:
        rows: list[Gtk.Widget] = []
        if a.state == "proxied":
            rows.append(message_row(_("Cloudflare's proxy is on for this record."), _("Click the orange cloud in Cloudflare so it turns gray (DNS only)."), "dialog-warning-symbolic"))
        elif a.state == "wrong":
            rows.append(
                message_row(
                    _("Your domain is not pointing to this server yet."), _("It points to {found}, not {expected}.").format(found=", ".join(a.found), expected=expected), "dialog-warning-symbolic"
                )
            )
        elif a.state == "missing":
            rows.append(message_row(_("We are still waiting for DNS"), _("This can take a little while."), "brp-network-idle-symbolic"))
        elif a.state == "error":
            rows.append(message_row(_("The domain could not be checked."), _("Check your internet connection and try again."), "dialog-warning-symbolic"))
        if aaaa is not None:
            rows.append(message_row(_("The IPv6 record points somewhere else."), _("Fix it or delete it: {found}").format(found=", ".join(aaaa.found)), "dialog-warning-symbolic"))
        return rows

    # ── this computer: install and configure ───────────────────────────────
    def _install_page(self) -> Adw.NavigationPage:
        from .dependency_installer import ComponentChecklist

        self.phase_rows: dict[str, Adw.ActionRow] = {}
        phases = _group(_("What happens"), "")
        for key, title in (
            ("install", _("Install Headscale and Caddy")),
            ("configure", _("Configure and start the server")),
            ("firewall", _("Allow web connections in the firewall")),
            ("https", _("Check the secure connection (HTTPS)")),
            ("network", _("Create your private network")),
        ):
            row = Adw.ActionRow(use_markup=False, title=title, subtitle=_("Not yet"))
            row.set_subtitle_lines(0)
            phases.add(row)
            self.phase_rows[key] = row
        self.checklist = ComponentChecklist(["headscale_server", "caddy"], on_ready=self._components_ready, install_label=_("Install and continue"), show_heading=False)
        self.setup_button = _button(_("Set up the server"), self._run_local_setup, suggested=True)
        self.setup_button.set_sensitive(False)
        self._components_ok = False
        self._ports_ok = False
        self._ports_busy = False
        self.preflight_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.install_status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        secure = note(_("Big Remote Play will configure HTTPS for you."), "brp-dialog-password-symbolic")
        firewall = note(_("It also allows ports 80 and 443 in this computer's firewall, when a firewall is active."), "brp-firewall-symbolic")
        address = _value_row(_("Server address"), self.progress.server_url, self.toast, subtitle=self.progress.server_url)
        details = self._technical(
            [
                _("Headscale listens on this computer only (127.0.0.1, port 8080 or the first free of 18080-18089). Caddy serves it at {address} (ports 80 and 443 TCP).").format(
                    address=self.progress.server_url
                ),
                _("Caddy obtains the HTTPS certificate from Let's Encrypt automatically."),
                _("UDP 3478 (STUN/DERP) is not needed: Tailscale's public relays are used."),
                _("Files: {files} (the original of the first one is kept as {backup}).").format(
                    files="/etc/headscale/config.yaml, /etc/caddy/conf.d/big-remote-play-headscale.caddy", backup="config.yaml.brp-backup"
                ),
            ]
        )
        GLib.idle_add(lambda: self._preflight() and False)
        return self._page(
            "hs-install",
            _("Install Headscale"),
            _("Install Headscale"),
            _("Big Remote Play installs the server, gives it a secure address and starts it. Your password will be requested."),
            _group("", "", address),
            self.preflight_box,
            secure,
            firewall,
            self.checklist,
            phases,
            self.install_status,
            _actions(self.setup_button),
            details,
            step="https",
        )

    def _components_ready(self) -> None:
        self._phase("install", "done")
        self._components_ok = True
        self._sync_setup_button()
        if getattr(self.checklist, "installed_here", False) and self._ports_ok:
            self._run_local_setup()  # installed just now: go on without another click

    def _sync_setup_button(self) -> None:
        # With busy ports the helper refuses, but as root it can name the program.
        self.setup_button.set_sensitive(self._components_ok and (self._ports_ok or self._ports_busy))
        _set_suggested(self.setup_button, self._ports_ok)  # the check above offers another way otherwise

    def _preflight(self) -> None:
        """Before installing anything: are the web ports free, and is a server already there?"""
        url = self.progress.server_url
        self._ports_ok = self._ports_busy = False
        self._sync_setup_button()
        self._replace(self.preflight_box, _group("", "", loading_row(_("Checking this computer…"))))

        def work():
            busy = self.deps.web_ports()
            existing = self.deps.check_server(url, "") if url else None
            return busy, existing, existing is not None and self._name_is_proxied(existing)

        def done(result) -> None:
            busy, existing, proxied = result
            if proxied:
                self._save(self.progress.unmark("dns"))
                self._replace(
                    self.preflight_box,
                    _group("", "", message_row(_("A Headscale server already answers at this address."), url, "brp-emblem-ok-symbolic"), self._proxy_row()),
                    _actions(_button(_("Check again"), self._preflight, suggested=True)),
                )
                return
            if existing is not None and existing.healthy:
                # The address already leads to a working Headscale: use it instead.
                self._replace(
                    self.preflight_box,
                    _group("", "", message_row(_("A Headscale server already answers at this address."), url, "brp-emblem-ok-symbolic")),
                    _actions(_button(_("Use this server"), self._use_existing, suggested=True)),
                )
                return
            if busy:
                self._ports_busy = True
                self._sync_setup_button()
                self._replace(
                    self.preflight_box,
                    _group(
                        "",
                        "",
                        message_row(
                            _("Another program already uses the web ports (80 and 443) on this computer."),
                            _("Big Remote Play cannot add a secure address next to it. Use another server, or stop that program first."),
                            "dialog-warning-symbolic",
                        ),
                    ),
                    _actions(_button(_("Use another server"), self.choose_another_server, suggested=True), _button(_("Check again"), self._preflight)),
                    self._technical([_("TCP ports in use: {ports}").format(ports=", ".join(map(str, busy)))]),
                )
                return
            self._replace(self.preflight_box)
            self._ports_ok = True
            self._sync_setup_button()

        self.worker.submit(work, done, failed=lambda _error: done(((), None, False)))

    def _use_existing(self) -> None:
        self._save(replace(self.progress, mode="another_server"))
        self._mark("server", "https", "headscale")
        self._open_this_computer()

    def _phase(self, key: str, state: str, detail: str = "") -> None:
        row = getattr(self, "phase_rows", {}).get(key)
        if row is None:
            return
        words = {"working": _("Working…"), "done": _("Done"), "failed": _("Did not work"), "waiting": _("Not yet")}
        row.set_subtitle(detail or words.get(state, ""))

    def _run_local_setup(self) -> None:
        host = self.progress.domain or self.progress.server_ip
        url = self.progress.server_url
        if not host:
            return
        self.setup_button.set_sensitive(False)
        self._replace(self.install_status)
        self._phase("configure", "working")

        def work():
            configured = self.local.run("configure", host)
            if not configured.ok:
                return "configure", configured, None
            listen = configured.data.get("LISTEN", "")
            if listen.startswith("127.0.0.1:"):
                self._later(lambda: self._save(replace(self.progress, local_listen=listen)))()
            self._later(lambda: (self._phase("configure", "done", self._network_name_words(configured.data)), self._phase("firewall", "working")))()
            opened = self.local.run("firewall")  # the HTTPS check says whether it is reachable
            kept = opened.data.get("KEPT_RULES", "")
            # TRANSLATORS: {rules} is a rule as the firewall program ufw writes it, such as "deny 80/tcp".
            said = _("The firewall keeps its own rule: {rules}").format(rules=kept) if kept else ""
            self._later(lambda: (self._phase("firewall", "done" if opened.ok else "failed", said), self._phase("https", "working")))()
            deadline = self.deps.clock() + HTTPS_WAIT_SECONDS
            while True:
                check = self.deps.check_server(url, "127.0.0.1")
                if check.healthy or self.deps.clock() >= deadline:
                    return ("ok" if check.healthy else "https"), configured, check
                self.deps.sleep(3)

        self.worker.submit(work, self._local_setup_done, failed=lambda error: self._local_setup_done(("configure", None, None)))

    @staticmethod
    def _network_name_words(data: dict) -> str:
        """What the configuration step says when the network name someone chose had to change, else ``""``."""
        if not data.get("OLD_NETWORK_NAME"):
            return ""
        words = _("Done. The network name changed from {old} to {new}, because the server's own address ends with {old}.")
        return words.format(old=data["OLD_NETWORK_NAME"], new=data.get("NETWORK_NAME", ""))

    def _local_setup_done(self, result) -> None:
        stage, helper, check = result
        self._sync_setup_button()
        if stage == "configure":
            self._phase("configure", "failed")
            self._replace(self.install_status, _group("", "", self._helper_problem(helper)))
            return
        self.last_check = check
        if stage == "https":
            self._phase("https", "failed")
            _set_suggested(self.setup_button, False)
            self._replace(self.install_status, *self._router_help(check))
            return
        self._phase("https", "done")
        self._mark("https")
        self._create_network()

    def _helper_problem(self, helper) -> Gtk.Widget:
        result = getattr(helper, "result", "error")
        data = getattr(helper, "data", {})
        words = {
            "not_available": (_("This needs the installed Big Remote Play package."), _("The server setup is not available when Big Remote Play runs from its source folder.")),
            "not_authorized": (_("The password was not given."), _("Nothing was changed. Choose Set up the server to try again.")),
            "not_installed": (_("Headscale or Caddy is not installed."), _("Install them above first.")),
            "other_server": (_("Headscale on this computer is already set up for another address."), _("Nothing was changed. See Advanced on the Headscale page.")),
            "custom_listen": (_("Headscale on this computer has its own settings."), _("Nothing was changed. See Advanced on the Headscale page.")),
            "caddy_conflict": (_("Caddy already has a site with the same file name."), _("Nothing was changed.")),
            "hosts_conflict": (_("This name is already set in /etc/hosts."), _("Nothing was changed.")),
            "in_progress": server_busy_words(),
            "ports_busy": (
                _("Another program already uses the web ports (80 and 443) on this computer."),
                _("Big Remote Play cannot add a secure address next to it. Use another server, or stop that program first."),
            ),
            "caddy_invalid": (_("The HTTPS configuration was not accepted."), _("Nothing was enabled. See the technical details.")),
            "not_running": (_("Headscale did not start."), _("See its log in Advanced on the Headscale page.")),
        }
        title, subtitle = words.get(result, (_("The server could not be set up."), _("See the technical details.")))
        programs = ", ".join(dict.fromkeys(name for name in data.get("BUSY_BY", "").split(",") if name))
        if result == "ports_busy" and programs:
            # TRANSLATORS: {programs} is one program name, or several separated by commas, such as "nginx".
            subtitle += "\n" + _("In use by: {programs}").format(programs=programs)
        if result == "not_running" and data.get("SERVICE") == "caddy":
            title = _("Caddy did not start.")
            subtitle = _("Its log says why: {command}").format(command="journalctl -u caddy")
        if left := data.get("NOT_RESTORED"):
            # TRANSLATORS: {items} is a list of files and services; "copy → file" says where the copy of a file is.
            subtitle += "\n" + _("These could not be put back: {items}").format(items=left)
        row = message_row(title, subtitle, "dialog-warning-symbolic")
        lines = list(getattr(helper, "lines", ()) or ())
        if lines:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            box.append(_group("", "", row))
            box.append(self._technical(lines))
            return box
        return row

    def _router_help(self, check: ServerCheck | None) -> list[Gtk.Widget]:
        report = self.report
        widgets: list[Gtk.Widget] = []
        if report is not None and report.cgnat:
            widgets.append(
                _group(
                    "",
                    "",
                    message_row(_("Your internet provider blocks incoming connections."), _("Changing the router will probably not help. A VPS is the reliable way."), "dialog-warning-symbolic"),
                    message_row(_("The secure certificate could not be obtained."), _("The internet could not reach this computer."), "dialog-warning-symbolic"),
                )
            )
            widgets.append(_actions(_button(_("Use a VPS instead"), self.choose_another_server, suggested=True), _button(_("Check again"), self._run_local_setup)))
        else:
            local = ", ".join(report.local_ipv4) if report is not None and report.local_ipv4 else _("this computer")
            widgets.append(
                _group(
                    _("Your router needs one more step"),
                    _("Ask your router to send web connections to this computer:"),
                    message_row(
                        _("Open your router's settings page"),
                        _("Usually its address is written under the router. Look for “Port forwarding”, “Virtual server” or “NAT”."),
                        "brp-network-server-symbolic",
                    ),
                    message_row(_("Add two rules"), _("Ports 80 and 443 (TCP) → {address}").format(address=local), "brp-address-symbolic"),
                    message_row(_("Come back and check again"), _("Big Remote Play checks it for you."), "brp-view-refresh-symbolic"),
                )
            )
            widgets.append(_actions(_button(_("Check again"), self._run_local_setup, suggested=True), _button(_("Use another server"), self.choose_another_server)))
        if check is not None:
            widgets.append(self._technical(list(check.details)))
        return widgets

    def _create_network(self) -> None:
        self._phase("network", "working")
        name = self.progress.user or default_user_name()
        origin = self.progress.server_url

        def work():
            from big_remote_play.private_network.credentials import CredentialKind
            from big_remote_play.private_network.headscale_api import HeadscaleApi

            user = self.local.run("create-user", name)
            if not user.ok:
                return False, user
            key = self.local.run("create-apikey")
            if not key.ok or not key.secret:
                return False, key
            test = HeadscaleApi(self.progress.local_api, key.secret).test()
            if test.ok:  # a key that does not work must not replace the one that does
                self.service_factory().credentials.save(CredentialKind.HEADSCALE_API_KEY, key.secret, scope=origin)
            return test.ok, test

        def done(result) -> None:
            ok, answer = result
            if not ok:
                self._phase("network", "failed")
                if isinstance(answer, ApiResult):
                    silent = answer.error in (ApiErrorKind.UNAVAILABLE, ApiErrorKind.TIMEOUT)
                    title = _("The Headscale server is not reachable.") if silent else api_error_message(answer)
                    problem: Gtk.Widget = message_row(title, _("Choose Set up the server to try again."), "dialog-warning-symbolic")
                else:
                    problem = self._helper_problem(answer)
                self._replace(self.install_status, _group("", "", problem))
                return
            self._phase("network", "done")
            self._save(replace(self.progress, user=name).mark("headscale"))
            _set_suggested(self.setup_button, False)
            self._replace(
                self.install_status,
                _group("", "", message_row(_("Your Headscale server is ready"), self.progress.server_url, "brp-emblem-ok-symbolic")),
                _actions(_button(_("Next"), self._open_this_computer, suggested=True)),
            )

        self.worker.submit(work, done, failed=lambda _error: done((False, None)))

    # ── another server ─────────────────────────────────────────────────────
    def _remote_page(self, *, prefill: str = "", check: bool = False) -> Adw.NavigationPage:
        self.remote_entry = Adw.EntryRow(title=_("Server IP or domain"), use_markup=False)
        self.remote_entry.set_text(prefill or self.progress.server_url)
        self.remote_entry.connect("entry-activated", lambda _row: self.check_remote())
        self.remote_status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        page = self._page(
            "hs-remote",
            _("Another server"),
            _("What is the server address?"),
            _("The address of the computer or VPS that runs Headscale."),
            _group("", "", self.remote_entry),
            _label(_("Example: headscale.example.com or 203.0.113.10"), "dim-label", "caption"),
            _actions(_button(_("Check server"), self.check_remote, suggested=True)),
            self.remote_status,
            step="server",
        )
        if check:
            GLib.idle_add(lambda: self.check_remote() and False)
        return page

    def check_remote(self) -> None:
        text = self.remote_entry.get_text().strip()
        try:
            address = parse_server_address(text)
        except ValueError:
            self.remote_entry.add_css_class("error")
            sentence, detail = server_problem_words(ServerCheck(None, problem="invalid"))
            self._replace(self.remote_status, _group("", "", message_row(sentence, detail, "dialog-warning-symbolic")))
            return
        self.remote_entry.remove_css_class("error")
        self._replace(self.remote_status, _group("", "", loading_row(_("Checking the server…"))))

        def work():
            check, here = look()
            return check, here, self._name_is_proxied(check)

        def look():
            check = self.deps.check_server(address.url, "")
            if check.healthy or check.problem in ("invalid", "dns"):
                return check, False
            # A name that leads to this very computer is checked directly: a
            # router without hairpin NAT answers this computer's own public
            # address itself (with its own certificate) instead of forwarding.
            targets = set(check.resolved) | ({address.host} if address.is_ip else set())
            if not targets & self._addresses_of_this_computer():
                return check, False
            return self.deps.check_server(address.url, "127.0.0.1"), True

        self.worker.submit(work, lambda result: self._show_remote(address, *result), failed=lambda _error: self._show_remote(address, ServerCheck(address, problem="error")))

    def _name_is_proxied(self, check: ServerCheck) -> bool | None:
        """Does the name of a working server lead to Cloudflare's proxy? It passes the check, but not Tailscale clients.

        Blocking; ``None`` when the public record could not be read.
        """
        if not check.healthy or check.address is None or check.address.is_ip:
            return False
        addresses: Sequence[str] = check.resolved
        if not any(public_address.address_kind(item) == "public" for item in addresses):
            # /etc/hosts or a home router answered with its own address; other devices follow the public record.
            record = self.deps.record(check.address.host, "", "A")
            if record.state == "error":
                return None
            addresses = record.found
        return any(dns_check.is_cloudflare_proxy(item) for item in addresses)

    @staticmethod
    def _proxy_row() -> Adw.ActionRow:
        fix = _("Click the orange cloud in Cloudflare so it turns gray (DNS only).") + "\n" + _("This can take a little while.")
        return message_row(_("Cloudflare's proxy is on for this record."), fix, "dialog-warning-symbolic")

    def _addresses_of_this_computer(self) -> set[str]:
        try:
            report = self.deps.detect(False)
        except Exception:  # noqa: BLE001 - a check that cannot run claims nothing
            return set()
        if report is None:
            return set()
        return {value for value in (report.ipv4, report.ipv6, *report.local_ipv4, *report.local_ipv6) if value}

    def _show_remote(self, address, check: ServerCheck, here: bool = False, proxied: bool | None = None) -> None:
        self.last_check = check
        rows: list[Gtk.Widget] = []
        for value, title in (
            ("" if address.is_ip else check.dns, _("Name found")),
            (check.port, _("Server answers")),
            (check.https, _("Secure connection (HTTPS)")),
            (check.headscale, _("Headscale answers")),
        ):
            if not value:
                continue
            word = {"ok": _("Yes"), "failed": _("No"), "skipped": _("Not checked")}.get(value, "")
            icon = {"ok": "brp-emblem-ok-symbolic", "failed": "dialog-warning-symbolic"}.get(value, "brp-media-record-symbolic")
            rows.append(message_row(title, word, icon))
        widgets: list[Gtk.Widget] = []
        progress = self.progress
        if address.host != (progress.domain or progress.server_ip):  # what was checked belongs to the earlier address
            progress = progress.unmark("server", "domain", "dns", "https", "headscale")
        progress = replace(
            progress,
            mode="another_server",
            address_kind="ip" if address.is_ip else "domain",
            domain="" if address.is_ip else address.host,
            port=address.port,
            on_this_computer=here and check.healthy,
        )
        if address.is_ip:
            progress = replace(progress, server_ip=address.host)
        version = _("Headscale {version}").format(version=check.version) if check.version else ""
        if check.healthy and proxied:
            self._save(progress.unmark("server", "dns", "https", "headscale").mark("domain"))
            rows.append(self._proxy_row())
            widgets.append(_group(_("Server found"), version, *rows))
            widgets.append(_actions(_button(_("Check again"), self.check_remote, suggested=True), _button(_("Use a different address"), self._different_address)))
        elif check.healthy:
            self._save(progress)
            steps = ["server", "https", "headscale"]
            if not address.is_ip:
                steps += ["domain"] if proxied is None else ["domain", "dns"]
            self._mark(*steps)
            widgets.append(_group(_("Server found"), version, *rows))
            if here:
                widgets.append(
                    note(
                        _(
                            "This server runs on this computer. Your router does not send this computer's own traffic back to it, so Big Remote Play checked it directly and will connect to it directly too."
                        ),
                        "brp-computer-symbolic",
                    )
                )
            host = "" if address.is_ip else address.host
            pin = here and bool(host)
            earlier = [name for name in pinned_names() if name != host]
            if earlier:
                # TRANSLATORS: {servers} is one server name, or several separated by commas.
                forgets = _("This computer still keeps {servers} as a server that runs here (a line in /etc/hosts). Next removes it and asks for the administrator password.")
                widgets.append(note(forgets.format(servers=", ".join(earlier)), "brp-dialog-password-symbolic"))
            on_next = (lambda: self._point_names_and_continue(host, pin=pin)) if pin or earlier else self._open_this_computer
            widgets.append(_actions(_button(_("Next"), on_next, suggested=True)))
        else:
            self._save(progress)
            sentence, detail = server_problem_words(check)
            widgets.append(_group(sentence, detail, *rows))
            buttons = []
            if check.problem == "dns" or (address.is_ip and check.problem in ("tls_invalid", "tls_failed")):
                buttons.append(_button(_("Set up a domain for it"), self._remote_domain, suggested=True))
            buttons.append(_button(_("Guided server setup"), lambda: self._push(self._guided_server_page())))
            buttons.append(_button(_("Check again"), self.check_remote))
            buttons.append(_button(_("Use a different address"), self._different_address))
            buttons.append(_button(_("Start over"), self._confirm_restart))
            widgets.append(_actions(*buttons))
        widgets.append(self._technical(list(check.details)))
        self._replace(self.remote_status, *widgets)

    def _point_names_and_continue(self, host: str, *, pin: bool) -> None:
        """Forget the servers that ran here before and, with ``pin``, point ``host`` at this computer; then go on.

        The Tailscale app and the API calls use the public name; without its
        line in /etc/hosts the router would answer them itself.
        """
        page = self.navigation.get_visible_page()

        def work():
            result = self.local.run("hosts-pin", host) if pin else HelperResult(True)
            return result, self._unpin_earlier(keep=host) if result.ok else None

        def done(outcome) -> None:
            result, left = outcome
            if not result.ok:
                self._replace(self.remote_status, _group("", "", self._helper_problem(result)))
                return
            if self.navigation.get_visible_page() is page:
                self._open_this_computer()
            if left:
                self._still_pinned_dialog(*left)

        self.worker.submit(work, done, failed=lambda _error: done((HelperResult(False, "error"), None)))

    def _different_address(self) -> None:
        self.remote_entry.set_text("")
        self._replace(self.remote_status)
        self.remote_entry.grab_focus()

    def _remote_domain(self) -> None:
        self._save(replace(self.progress, address_kind="domain"))
        self._push(self._have_domain_page())

    def _guided_server_page(self) -> Adw.NavigationPage:
        url = self.progress.server_url or "https://headscale.example.com"
        host = url.removeprefix("https://")
        user = self.progress.user or DEFAULT_USER
        steps = [
            (_("Use a Linux server that stays on"), _("A small VPS is enough. Debian, Ubuntu and Arch are fine."), []),
            (_("Point a domain to it"), _("Recommended. Big Remote Play can guide you."), []),
            (
                _("Install Headscale and Caddy"),
                _("On Arch Linux:"),
                [("sudo pacman -S headscale caddy", _("Command"))],
            ),
            (
                _("Or on Debian and Ubuntu"),
                _("Download the .deb for your server from Headscale's releases page, then install it and Caddy.")
                + "\n"
                + _("Debian 12, Ubuntu 24.04 and newer have Caddy. On an older system, add Caddy's own repository first (caddyserver.com)."),
                [("sudo apt install ./headscale_*.deb caddy", _("Command"))],
            ),
            (_("Set the server address"), "", [(f"sudo sed -i 's|^server_url:.*|server_url: {url}|' /etc/headscale/config.yaml", _("Command"))]),
            (
                _("Turn on HTTPS with Caddy"),
                _("On a new server this replaces Caddy's example page."),
                [(f"printf '{host} {{\\n\\treverse_proxy 127.0.0.1:8080\\n}}\\n' | sudo tee /etc/caddy/Caddyfile", _("Command"))],
            ),
            (
                _("Start both and open the ports"),
                _("Allow ports 80 and {port} (TCP) in the server's firewall and in your VPS provider's panel.").format(port=self.progress.port),
                [("sudo systemctl enable headscale caddy && sudo systemctl restart headscale caddy", _("Command"))],
            ),
            (
                _("Create your network and an API key"),
                _("Keep the API key: Big Remote Play asks for it in the next step. It manages the server; never give it to a guest."),
                [(f"sudo headscale users create {user}", _("Command")), ("sudo headscale apikeys create --expiration 90d", _("Command"))],
            ),
        ]
        groups: list[Gtk.Widget] = []
        for index, (title, text, commands) in enumerate(steps, start=1):
            rows = [copy_row(label, command, icon="brp-text-x-generic-symbolic", toast=self.toast) for command, label in commands]
            groups.append(_group(f"{index}. {title}", text, *rows))
            if index == 2:
                groups.append(_actions(_button(_("Set up a domain"), self._remote_domain)))
        open_releases = _button(_("Open Headscale releases"), lambda: self.deps.open_uri(self.navigation, HEADSCALE_RELEASES))
        back = _button(_("Check server"), self._guided_check, suggested=True)
        return self._page(
            "hs-guided-server",
            _("Set up the server"),
            _("Set up the server"),
            _("Big Remote Play cannot reach into another computer. Follow these steps there; each one can be copied."),
            *groups,
            _actions(back, open_releases),
            step="headscale",
        )

    def _guided_check(self) -> None:
        page = self.pages.get("hs-remote")
        if page is not None and in_stack(self.navigation, page):
            self.navigation.pop_to_page(page)
            self.check_remote()
        else:
            self._push(self._remote_page(check=True))

    # ── add this computer ──────────────────────────────────────────────────
    def _api_key(self) -> str:
        """The server's API key, or ""; may wait for the keyring (worker thread)."""
        from big_remote_play.private_network.credentials import CredentialKind

        try:
            return self.service_factory().credentials.secret(CredentialKind.HEADSCALE_API_KEY, self.progress.server_url) or ""
        except Exception:  # noqa: BLE001 - without the key the page asks for it
            return ""

    def _open_this_computer(self) -> None:
        self._push(self._this_computer_page(), on_closed=self._leave_join)

    def _this_computer_page(self) -> Adw.NavigationPage:
        from big_remote_play.private_network.headscale_server import serves_here

        self.this_status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.join_buttons: dict[str, Gtk.Button] = {}
        self.join_pressed = ""
        widgets: list[Gtk.Widget] = [_group("", "", _value_row(_("Server"), self.progress.server_url, self.toast))]
        self.api_entry = Adw.PasswordEntryRow(title=_("API key"))
        self.key_entry = Adw.PasswordEntryRow(title=_("Key for this computer"))
        # A server checked as "another server" may be the one running here:
        # then nothing needs to be pasted.
        listen = serves_here(self.progress.server_url, active=lambda: True)
        if listen and self.progress.mode != "this_computer":
            self._save(replace(self.progress, mode="this_computer", local_listen=listen))
        local = self.progress.mode == "this_computer"
        name = self.progress.user or default_user_name()
        if local:
            widgets.append(
                _group(
                    "",
                    "",
                    message_row(
                        _("The server runs on this computer"),
                        # TRANSLATORS: {user} is the Headscale user name, such as "ruscher".
                        _("Big Remote Play creates your network user “{user}” and a key for this computer by itself. Your password is asked once.").format(user=name),
                        "brp-network-server-symbolic",
                    ),
                )
            )
            widgets.append(self._join_action("local", _("Add this computer"), self.add_this_computer, suggested=True))
        else:
            widgets.append(_label(_("How do you want to add this computer?"), "title-3"))
            self.api_group = RowGroup(
                title=_("1. I manage this server (recommended)"),
                description=_("On the server, run this command and paste the key it prints. Big Remote Play then does the rest and remembers the key."),
            )
            self.api_group.add(copy_row(_("Command for the server"), "sudo headscale apikeys create --expiration 90d", icon="brp-text-x-generic-symbolic", toast=self.toast))
            self.api_group.add(self.api_entry)
            widgets.append(self.api_group)
            widgets.append(self._join_action("api_key", _("Use the API key"), self._use_api_key, suggested=True))
            self.key_group = RowGroup(title=_("2. I have a key from the server owner"), description=_("A key that adds one computer, starting with hskey-auth-. It is used once and not saved."))
            self.key_group.add(self.key_entry)
            widgets.append(self.key_group)
            widgets.append(self._join_action("one_time_key", _("Use this key"), self._use_preauth_key))
            widgets.append(
                _group(
                    _("3. Ask the server owner to approve"),
                    # TRANSLATORS: {user} is the Headscale user name, such as "ruscher".
                    _("This computer asks to join; Big Remote Play shows the exact commands for the owner, with your user “{user}”.").format(user=name),
                )
            )
            widgets.append(self._join_action("ask", _("Ask to join"), self._ask_owner))
        widgets.append(self.this_status)
        return self._page("hs-this-computer", _("This computer"), _("Add this computer"), _("This computer joins your Headscale network."), *widgets, step="this_computer")

    def _join_action(self, way: str, text: str, start: Callable[[], object], *, suggested: bool = False) -> Gtk.FlowBox:
        """The button of one way to add this computer; the answer appears under it."""
        self.join_buttons[way] = _button(text, start, suggested=suggested)
        return _actions(self.join_buttons[way])

    def _begin_join(self, way: str) -> bool:
        """One attempt at a time, each makes a key on the server: this one ends a request that waits for the owner.

        False: that request cannot be ended, and this attempt did not start.
        """
        if not self._end_join():
            self._wait_for_the_administrator()
            return False
        self._joining = True
        self._given_up = False
        self.join_pressed = way
        column = self.this_status.get_parent()
        if isinstance(column, Gtk.Box):
            column.reorder_child_after(self.this_status, self.join_buttons[way].get_ancestor(Gtk.FlowBox))
        for button in self.join_buttons.values():
            button.set_sensitive(False)
        self._replace(self.this_status, _group("", "", loading_row(_("Adding this computer…"))), self._cancel_action())
        scroll_to(self.this_status)
        return True

    def _end_join(self) -> bool:
        """End the attempt in progress, if any; nothing it started answers any more. False: it cannot be ended and goes on."""
        if not self._joining:
            return True
        if self._sign_in is not None and not self._sign_in.cancel_sign_in():
            return False
        self._forget_join()
        return True

    def _forget_join(self) -> None:
        self._joining = False
        self._sign_in = None
        self.worker.cancel()

    def _leave_join(self) -> None:
        """The page closed: also an attempt that goes on has nowhere left to answer."""
        if not self._end_join():
            self._forget_join()

    def _wait_for_the_administrator(self) -> None:
        """Another sign-in now would meet the one in progress: its own end turns the buttons on."""
        self._given_up = True
        for button in self.join_buttons.values():
            button.set_sensitive(False)
        self._replace(self.this_status, _group("", "", message_row(administrator_sign_in_words(), "", "brp-dialog-information-symbolic")))
        scroll_to(self.this_status)

    def _cancel_action(self) -> Gtk.FlowBox:
        return _actions(_button(_("Cancel"), self.cancel_join))

    def cancel_join(self) -> None:
        if not self._end_join():
            self._wait_for_the_administrator()
            return
        self._show_cancelled()
        self.join_buttons[self.join_pressed].grab_focus()

    def _show_cancelled(self) -> None:
        self._show_join_answer(_group("", "", message_row(_("Sign-in cancelled."), "", "brp-dialog-information-symbolic")))

    @staticmethod
    def _refuse_key(group: RowGroup, entry: Adw.PasswordEntryRow, title: str, detail: str = "") -> None:
        """Said under the field: an attempt that waits for the owner goes on."""
        entry.add_css_class("error")
        group.replace([message_row(title, detail, "dialog-warning-symbolic")])
        entry.grab_focus()

    @staticmethod
    def _accept_key(group: RowGroup, entry: Adw.PasswordEntryRow) -> None:
        entry.remove_css_class("error")
        group.replace([])

    def _show_join_answer(self, *widgets: Gtk.Widget) -> None:
        self._joining = False
        self._sign_in = None
        for button in self.join_buttons.values():
            button.set_sensitive(True)
        self._replace(self.this_status, *widgets)
        scroll_to(self.this_status)
        if self.join_pressed:
            turn_on_again(self.join_buttons[self.join_pressed])

    def _use_api_key(self) -> None:
        from big_remote_play.private_network.credentials import CredentialError, CredentialKind, validate_secret

        text = self.api_entry.get_text().strip()
        if preauth_key_kind(text) == "preauth":
            self._refuse_key(self.api_group, self.api_entry, _("This key adds one computer; it is not an API key."), _("Use it in the second option instead."))
            return
        try:
            validate_secret(CredentialKind.HEADSCALE_API_KEY, text)
        except CredentialError:
            self._refuse_key(self.api_group, self.api_entry, _("This is not an API key."), _("Check that you copied all of it."))
            return
        self._accept_key(self.api_group, self.api_entry)
        origin = self.progress.server_url
        if not self._begin_join("api_key"):
            return

        def work():
            from big_remote_play.private_network.headscale_api import HeadscaleApi

            result = HeadscaleApi(origin, text).test()
            if result.ok:  # a refused key must not replace the one that works
                self.service_factory().credentials.save(CredentialKind.HEADSCALE_API_KEY, text, scope=origin)
            return result

        def done(result) -> None:
            if result.ok:
                self.api_entry.set_text("")
                self._add_with_api_key()
            elif result.error in (ApiErrorKind.AUTH, ApiErrorKind.FORBIDDEN):
                self.api_entry.set_text("")
                self._show_join_answer(_group("", "", message_row(_("The server did not accept this API key."), _("Check that you copied all of it."), "dialog-warning-symbolic")))
            else:  # nothing was learned about the key: it stays typed for another try
                self._show_join_answer(_group("", "", message_row(api_error_message(result), "", "dialog-warning-symbolic")))

        def failed(_error) -> None:
            self._show_join_answer(_group("", "", message_row(_("The API key could not be saved."), "", "dialog-warning-symbolic")))

        self.worker.submit(work, done, failed=failed)

    def _use_preauth_key(self) -> None:
        text = self.key_entry.get_text().strip()
        kind = preauth_key_kind(text)
        if kind == "api":
            self._refuse_key(self.key_group, self.key_entry, _("This is an administrator key."), _("Use it in the first option, or ask for a key that adds one computer."))
            return
        if kind != "preauth":
            self._refuse_key(self.key_group, self.key_entry, _("This does not look like a key that adds a computer."))
            return
        self._accept_key(self.key_group, self.key_entry)
        if self._begin_join("one_time_key"):
            self._connect(auth_key=text)

    def _ask_owner(self) -> None:
        if self._begin_join("ask"):
            self._connect(auth_key="", ask=True)

    def add_this_computer(self) -> None:
        if self._begin_join("local"):
            self._add_with_api_key()

    def _add_with_api_key(self) -> None:
        """Create a one-time key with the API key, then join with it.

        On a server running here without a saved API key (the keyring could
        not keep it, or it was never made), the PolicyKit helper creates the
        user and the key first: one password, nothing to paste.
        """
        local = self.progress.mode == "this_computer"
        origin = self.progress.local_api if local else self.progress.server_url
        name = self.progress.user or default_user_name()
        scope = self.progress.server_url

        def work():
            from big_remote_play.private_network.credentials import CredentialKind
            from big_remote_play.private_network.headscale_api import HeadscaleApi

            key = self._api_key()
            new_key = ""
            if not key and local:
                user = self.local.run("create-user", name)
                if not user.ok:
                    return "", user
                made = self.local.run("create-apikey")
                if not made.ok or not made.secret:
                    return "", made
                key = new_key = made.secret
            if not key:
                return "no-key", None
            api = HeadscaleApi(origin, key)
            users, result = api.users()
            if not result.ok:
                return "", result
            if new_key:
                try:
                    self.service_factory().credentials.save(CredentialKind.HEADSCALE_API_KEY, new_key, scope=scope)
                except Exception as error:  # noqa: BLE001 - still used now; Advanced offers saving it again
                    _log.warning("Headscale API key not kept: %s", type(error).__name__)
            user = next((item for item in users if item.name == name), None)
            if user is None:
                user, result = api.create_user(name)
                if user is None:
                    return "", result
            preauth, result = api.create_preauth_key(user.user_id, hours=1)
            return preauth, result

        def done(result) -> None:
            preauth, outcome = result
            if preauth == "no-key":
                self._show_join_answer(_group("", "", message_row(_("No API key for this server yet."), _("Choose one of the options above."), "dialog-warning-symbolic")))
                return
            if not preauth:
                problem = (
                    self._helper_problem(outcome)
                    if isinstance(outcome, HelperResult)
                    else message_row(_("The server did not give a key for this computer."), _("Check the API key in Advanced."), "dialog-warning-symbolic")
                )
                self._show_join_answer(_group("", "", problem))
                return
            self._save(replace(self.progress, user=name))
            self._connect(auth_key=preauth)

        self.worker.submit(work, done, failed=lambda _error: done(("", None)))

    def _connect(self, *, auth_key: str, ask: bool = False) -> None:
        """Join the Headscale network, switching away from Tailscale after asking."""

        def go() -> None:
            self._join(auth_key=auth_key, ask=ask)

        def unread(detail: str = "") -> None:
            title = _("The state of {name} could not be read.").format(name=ProviderId.TAILSCALE.display_name)
            self._show_join_answer(_group("", "", message_row(title, _("Nothing was changed.") + (f"\n{detail}" if detail else ""), "dialog-warning-symbolic")))

        def decided(tailscale: ProviderStatus) -> None:
            if tailscale.state is ConnectionState.ERROR:
                unread(redact(tailscale.technical_detail))
                return
            if not tailscale.connected:
                go()
                return

            def answered(_dialog, response: str) -> None:
                if not self._joining:
                    return  # the page was left behind the question
                if response == "switch":
                    go()
                else:
                    self._show_join_answer()

            dialog = Adw.AlertDialog(
                heading=_("Switch from Tailscale to Headscale?"),
                body=_("Only one Tailscale-based network can be active on this computer at a time. Tailscale stays saved and can be turned on again later. ZeroTier is not affected."),
            )
            dialog.set_body_use_markup(False)
            dialog.add_response("cancel", _("Cancel"))
            dialog.add_response("switch", _("Switch"))
            dialog.set_response_appearance("switch", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_close_response("cancel")
            dialog.connect("response", answered)
            dialog.present(self.navigation)
            self.switch_dialog = dialog

        self.worker.submit(lambda: self.service_factory().status(ProviderId.TAILSCALE), decided, failed=lambda _error: unread())

    def _join(self, *, auth_key: str, ask: bool) -> None:
        server = self.progress.server_url
        on_url = self._later_value(self._show_approval) if ask else None
        manager = self._sign_in = self.deps.account_manager()
        if self.join_pressed == "one_time_key":
            self.key_entry.set_text("")

        def work():
            try:
                profiles = manager.list_tailscale_profiles().profiles
            except Exception:  # noqa: BLE001 - the accounts only decide how the sign-in starts
                profiles = ()
            connection = manager.connect_tailscale(login_server=server, auth_key=auth_key, add_account=bool(profiles), on_auth_url=on_url)
            if connection.connected:
                try:
                    selected = manager.list_tailscale_profiles().selected
                    if selected is not None:
                        manager.set_tailscale_metadata(selected.profile_id, provider="headscale", login_server=server)
                except Exception:  # noqa: BLE001, S110 - the connection works without its record
                    pass
            return connection.connected and self.service_factory().status(ProviderId.HEADSCALE).connected

        def done(connected: bool) -> None:
            if connected:
                self._mark("this_computer")
                self._show_join_answer(
                    _group("", "", message_row(_("This computer is connected"), server, "brp-emblem-ok-symbolic")),
                    _actions(_button(_("Next"), lambda: self._push(self._another_device_page()), suggested=True)),
                )
                changed = getattr(self.window, "_refresh_private_network_status", None)
                if callable(changed):
                    changed()
                return
            if self._given_up:
                self._show_cancelled()
                return
            self._show_join_answer(_group("", "", message_row(_("This computer could not join."), _("Try again, or choose another option."), "dialog-warning-symbolic")))

        self.worker.submit(work, done, failed=lambda _error: done(False))

    def _later_value(self, callback: Callable[[str], object]) -> Callable[[str], None]:
        """``callback`` for what the work submitted next says before it ends; dropped once that work is cancelled."""
        generation = self.worker.generation + 1

        def call(value: str) -> None:
            def run() -> bool:
                if generation == self.worker.generation:
                    callback(value)
                return False

            GLib.idle_add(run)

        return call

    def _show_approval(self, url: str) -> None:
        if self._given_up:
            return
        from big_remote_play.private_network.headscale_api import registration_key

        key = registration_key(url)
        # A real user name, never a placeholder: "--user USERNAME" from
        # Headscale's own page fails with "user not found".
        user = self.progress.user or default_user_name()
        rows: list[Gtk.Widget] = [
            message_row(_("Waiting for the server owner"), _("Send them these commands; the first is needed only once. This page continues by itself once they run them."), "brp-network-idle-symbolic")
        ]
        if key:
            rows.append(copy_row(_("1. Create the user (once)"), f"sudo headscale users create {user}", icon="brp-text-x-generic-symbolic", toast=self.toast))
            rows.append(copy_row(_("2. Approve this computer"), f"sudo headscale auth register --auth-id {key} --user {user}", icon="brp-text-x-generic-symbolic", toast=self.toast))
        rows.append(copy_row(_("Sign-in link"), url, toast=self.toast))
        self._replace(self.this_status, _group("", "", *rows), self._cancel_action())
        for way, button in self.join_buttons.items():
            button.set_sensitive(way != "ask")  # a key still works while the owner has not answered
        scroll_to(self.this_status)

    # ── add another device ─────────────────────────────────────────────────
    def _another_device_page(self) -> Adw.NavigationPage:
        server = self.progress.server_url
        steps = _group(
            _("On the other computer"),
            "",
            message_row(_("1. Install Big Remote Play"), _("Or the Tailscale app on a phone."), "brp-computer-symbolic"),
            message_row(_("2. Open Connect your devices"), "", "brp-network-private-symbolic"),
            message_row(_("3. Choose Headscale"), _("Then Set up → Another server."), "brp-headscale-symbolic"),
            message_row(_("4. Use this server"), server, "brp-network-server-symbolic"),
        )
        copy = _button(_("Copy address"), lambda: self._copy(server), suggested=True)
        self.key_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, visible=False)
        self.key_result = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.device_status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        widgets: list[Gtk.Widget] = [steps, _actions(copy), *self._phone_steps(server)]
        self.key_box.append(
            _group(
                _("A key for the other computer"),
                _("It adds one computer and stops working after one hour. It is not an administrator key."),
            )
        )
        self.key_button = _button(_("Create a one-time key"), self._create_device_key)
        self.key_box.append(_actions(self.key_button))
        self.key_box.append(self.key_result)
        widgets.append(self.key_box)
        self.worker.submit(self._api_key, lambda key: self.key_box.set_visible(bool(key)), keep_previous=True)
        from .network_devices import ApprovalGroup

        origin = self.progress.local_api if self.progress.mode == "this_computer" else self.progress.server_url

        def api():
            key = self._api_key()
            if not key:
                return None
            from big_remote_play.private_network.headscale_api import HeadscaleApi

            return HeadscaleApi(origin, key)

        def approved(name: str) -> None:
            self._mark("another_device")

        self.approval = ApprovalGroup(api, preferred_user=self.progress.user, on_done=approved, server_url=lambda: self.progress.server_url, toast=self.toast)
        widgets.append(self.approval)
        widgets.append(self.device_status)
        widgets.append(_actions(_button(_("Check for the other device"), self._check_devices), _button(_("Finish"), self.finish, suggested=True)))
        return self._page("hs-another-device", _("Add another device"), _("Add another device"), "", *widgets, step="another_device")

    def _phone_steps(self, server: str) -> list[Gtk.Widget]:
        """A phone joins with the Tailscale app; Moonlight then uses this computer's private address.

        The server's internet name does not work in Moonlight: it is the
        Headscale server, not the game PC.
        """
        from .network_common import qr_code

        self.phone_address = message_row(_("4. In Moonlight, add this computer"), _("Checking this computer's private address…"), "brp-computer-symbolic")
        group = _group(
            _("On a phone or tablet"),
            _("The phone joins the same private network with the Tailscale app, then Moonlight uses this computer's private address."),
            message_row(_("1. Install the Tailscale app"), _("From Google Play or the App Store."), "brp-network-private-symbolic"),
            message_row(
                _("2. Use this server"),
                # TRANSLATORS: Tailscale app menu names; they can vary with the app version.
                _("Before signing in, open the app's menu (⋮ or Settings → Accounts), choose “Use an alternate server” and scan or type: {server}").format(server=server),
                "brp-network-server-symbolic",
            ),
            message_row(_("3. Sign in"), _("Approve the phone below when it asks to join, or give it a one-time key."), "brp-emblem-ok-symbolic"),
            self.phone_address,
        )
        widgets: list[Gtk.Widget] = [group]
        if server:
            try:
                widgets.append(qr_code(server, size=180, description=_("QR code of the server address for the Tailscale app")))
            except ValueError:
                pass

        def address():
            status = self.service_factory().status(ProviderId.HEADSCALE)
            device = getattr(status, "self_device", None)
            return getattr(device, "best_address", "") or ""

        def show(value: str) -> None:
            if value:
                self.phone_address.set_subtitle(
                    # TRANSLATORS: {address} is this computer's private address, such as 100.64.0.1.
                    _("Type {address}, not the server's address. It works while the phone is connected to this network.").format(address=value)
                )
            else:
                self.phone_address.set_subtitle(_("Use this computer's private address shown in Share, not the server's address."))

        self.worker.submit(address, show, failed=lambda _error: show(""))
        return widgets

    def _copy(self, text: str) -> None:
        from .network_common import copy_to_clipboard

        copy_to_clipboard(self.navigation, text, self.toast)

    def _create_device_key(self) -> None:
        origin = self.progress.local_api if self.progress.mode == "this_computer" else self.progress.server_url
        name = self.progress.user or default_user_name()
        self.key_button.set_sensitive(False)
        self._replace(self.key_result, _group("", "", loading_row(_("Working…"))))

        def work():
            from big_remote_play.private_network.headscale_api import HeadscaleApi

            api = HeadscaleApi(origin, self._api_key())
            users, result = api.users()
            user = next((item for item in users if item.name == name), None) if result.ok else None
            if user is None:
                return ""
            preauth, _result = api.create_preauth_key(user.user_id, hours=1)
            return preauth

        def done(preauth: str) -> None:
            turn_on_again(self.key_button)
            if not preauth:
                self._replace(self.key_result, _group("", "", message_row(_("The server did not give a key."), _("Check the API key in Advanced."), "dialog-warning-symbolic")))
                return
            row = copy_row(_("One-time key"), preauth, icon="brp-dialog-password-symbolic", toast=self.toast, subtitle=_("Hidden. Use Copy."))
            self._replace(self.key_result, _group(_("Key created"), _("It is shown only now and is not stored."), row))

        self.worker.submit(work, done, failed=lambda _error: done(""), keep_previous=True)

    def _check_devices(self) -> None:
        def show(status: ProviderStatus | None) -> None:
            if status is None or not status.connected:
                row = message_row(_("The device list could not be read."), _("Check that this computer is connected to your Headscale network, then try again."), "dialog-warning-symbolic")
            elif status.online_peers:
                self._mark("another_device")
                row = message_row(_("Your other device is connected"), "", "brp-emblem-ok-symbolic")
            elif status.peers:
                row = message_row(_("The other device is offline"), _("It joined this network before. Turn on Tailscale on it, then check again."), "brp-network-offline-symbolic")
            else:
                row = message_row(_("No other device yet"), _("It appears here once it joins."), "brp-network-idle-symbolic")
            self._replace(self.device_status, _group("", "", row))

        self.worker.submit(lambda: self.service_factory().status(ProviderId.HEADSCALE), show, failed=lambda _error: show(None), keep_previous=True)

    def finish(self) -> None:
        """Back to the Headscale page, which now shows the connection."""
        previous = self.navigation.get_previous_page(self.root) if self.root is not None and in_stack(self.navigation, self.root) else None
        if previous is not None:
            self.navigation.pop_to_page(previous)
        self.on_finished()


class StepGuide(Gtk.Box):
    """“Step 1 of 4” inside one page: one instruction at a time, Back and Next."""

    __gtype_name__ = "BrpStepGuide"

    def __init__(self, steps: list[tuple[str, list[Gtk.Widget]]], *, on_next: Callable[[int], bool] | None = None, on_show: Callable[[int], object] | None = None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.add_css_class("card")
        self.add_css_class("padded")
        self.steps = steps
        self.on_next = on_next or (lambda _index: True)
        self.on_show = on_show or (lambda _index: None)
        self.index = 0
        self.counter = _label("", "dim-label", "caption-heading")
        self.text = _label("", "title-4", role=Gtk.AccessibleRole.HEADING)
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vhomogeneous=False)
        for number, (_text, widgets) in enumerate(steps):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            for widget in widgets:
                alone = isinstance(widget, Gtk.Button) and widget.get_parent() is None
                box.append(_actions(widget) if alone else widget)
            self.stack.add_named(box, str(number))
        self.back = Gtk.Button(label=_("Back"))
        self.back.connect("clicked", weakly(self.go_back))
        self.next = Gtk.Button(label=_("Next"))
        self.next.add_css_class("suggested-action")
        self.next.connect("clicked", weakly(self.advance))
        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.END)
        buttons.append(self.back)
        buttons.append(self.next)
        for widget in (self.counter, self.text, self.stack, buttons):
            self.append(widget)
        self.show(0)

    def go_back(self) -> None:
        self.show(self.index - 1)

    def advance(self) -> None:
        if self.on_next(self.index):
            self.show(self.index + 1)

    def show(self, index: int) -> None:
        index = max(0, min(index, len(self.steps) - 1))
        self.index = index
        self.counter.set_label(_("Step {number} of {total}").format(number=index + 1, total=len(self.steps)))
        self.text.set_label(self.steps[index][0])
        self.stack.set_visible_child_name(str(index))
        self.back.set_sensitive(index > 0)
        self.next.set_visible(index < len(self.steps) - 1)
        self.on_show(index)


__all__ = ["HeadscaleWizard", "StepGuide", "record_name", "server_problem_words", "step_name"]
