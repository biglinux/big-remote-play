from typing import ClassVar

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable

from gi.repository import Adw, GLib, Gtk

_log = logging.getLogger("big-remoteplay")
from big_remote_play import paths
from big_remote_play.private_network.models import ConnectionState, ProviderId
from big_remote_play.private_network.redaction import redact
from big_remote_play.utils.i18n import _
from big_remote_play.utils.icons import create_icon_widget
from big_remote_play.utils.secret_store import SecretKey, SecretStore, SecretStoreUnavailable
from big_remote_play.utils.secure_io import read_json_object, secure_write_text
from big_remote_play.utils.uri import open_uri
from big_remote_play.utils.vpn_accounts import APPROVAL_LINE, TailscaleConnection, VPNAccountManager, valid_zerotier_network_id

from .components import action_row, boxed_rows, content_dialog, content_page, intro, name_icon_button, note, weakly
from .network_common import Worker, administrator_sign_in_words, confirm, copy_row, in_stack, push_page, take_lost_focus, turn_on_again


def show_simple_instructions(parent, title_text, items, *, navigation: Adw.NavigationView | None = None):
    """Step-by-step instructions: a window, or a page of ``navigation`` (Connect your devices).

    `items` are tuples of (group_title, row_title, row_subtitle, icon,
    btn_label, btn_url); the last three are optional.
    """
    if navigation is not None:
        push_page(navigation, content_page(title_text, _instruction_groups(items), description=_("Step-by-step guide")))
        return
    dialog = Adw.Window(transient_for=parent)
    dialog.set_modal(True)
    dialog.add_css_class("brp-dialog")
    dialog.set_title(title_text)
    dialog.set_default_size(680, 600)

    toolbar_view = Adw.ToolbarView()
    hb = Adw.HeaderBar()
    hb.set_title_widget(Adw.WindowTitle.new(title_text, _("Step-by-step guide")))
    toolbar_view.add_top_bar(hb)

    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroll.set_vexpand(True)

    clamp = Adw.Clamp()
    clamp.set_maximum_size(600)
    for m in ["top", "bottom", "start", "end"]:
        getattr(clamp, f"set_margin_{m}")(24)

    clamp.set_child(_instruction_groups(items))
    scroll.set_child(clamp)
    toolbar_view.set_content(scroll)
    dialog.set_content(toolbar_view)
    dialog.present()


def _instruction_groups(items) -> Gtk.Box:
    main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
    for item in items:
        g_title = item[0]
        r_title = item[1]
        r_subtitle = item[2] if len(item) > 2 else ""
        icon = item[3] if len(item) > 3 else "brp-dialog-information-symbolic"
        btn_label = item[4] if len(item) > 4 else None
        btn_url = item[5] if len(item) > 5 else None

        group = Adw.PreferencesGroup()
        group.set_title(g_title)

        row = Adw.ActionRow(use_markup=False)
        row.set_title(r_title)
        row.set_subtitle(r_subtitle)
        row.set_title_lines(0)
        row.set_subtitle_lines(0)
        row.add_prefix(create_icon_widget(icon, size=22))

        if btn_label and btn_url:
            btn = Gtk.Button(label=btn_label)
            btn.add_css_class("suggested-action")
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect("clicked", lambda b, u=btn_url: open_uri(b, u))
            row.add_suffix(btn)

        group.add(row)
        main_box.append(group)
    return main_box


def show_create_zerotier_steps(parent, *, navigation: Adw.NavigationView | None = None) -> None:
    """How to create the ZeroTier network whose code the join page asks for."""
    show_simple_instructions(
        parent,
        _("Create a ZeroTier network"),
        [
            (
                _("1. Account"),
                _("Sign in to ZeroTier Central"),
                _("Create a free account or sign in. Only the person who owns the network does this."),
                "brp-zerotier-symbolic",
                _("Open ZeroTier Central"),
                "https://my.zerotier.com",
            ),
            (_("2. Network"), _("Create a network"), _("ZeroTier shows its 16-character network code. Copy it."), "brp-network-setup-symbolic", None, None),
            (_("3. Join"), _("Enter the code here"), _("Paste the code on this page and join the network. Send the same code to the other person."), "brp-edit-copy-symbolic", None, None),
            (
                _("4. Approve"),
                _("Approve each computer"),
                _("In ZeroTier Central, open the network and allow each computer under Members. Until then it waits for approval."),
                "brp-network-idle-symbolic",
                None,
                None,
            ),
        ],
    )


# ─── Config ───────────────────────────────────────────────────────────────────
# "Previous networks" remembers how this PC joined a network (server address or
# Network ID) so the form can be filled again. It never stores a credential:
# an auth key is used once, and administrative tokens live in API access.
# ``HISTORY_FILE`` stays None so the path follows the current configuration
# directory; tests may point it at a file.
HISTORY_FILE: str | None = None
_SECRET_STORE = SecretStore()
# Only what identifies a network is written; older fields such as public or
# local IP addresses are not carried forward.
_HISTORY_FIELDS = {"id", "timestamp", "vpn", "domain", "network_id", "name", "web_ui"}

VPN_META = {
    "headscale": {
        "name": "Headscale",
        "icon": "brp-headscale-symbolic",
    },
    "tailscale": {
        "name": "Tailscale",
        "icon": "brp-tailscale-symbolic",
    },
    "zerotier": {
        "name": "ZeroTier",
        "icon": "brp-zerotier-symbolic",
    },
}


def _history_path() -> str:
    return HISTORY_FILE or str(paths.CONFIG_DIR / "private_network" / "history.json")


def provider_connected(vpn_id: str, system_check) -> bool:
    """True when this PC is already on the provider's private network.

    Both the "my network" page and the join page ask this: two pages showing
    different answers to the same question is how a connected PC ended up being
    asked to sign in again.
    """
    try:
        if vpn_id in ("tailscale", "headscale"):
            return VPNAccountManager(system_check).tailscale_backend_state() == "Running"
        if vpn_id == "zerotier":
            command = getattr(system_check, "zerotier_cmd", None)
            raw = command() if callable(command) else None
            argv = [str(part) for part in raw] if isinstance(raw, (list, tuple)) else ["zerotier-cli"]
            result = subprocess.run([*argv, "-j", "listnetworks"], check=False, capture_output=True, text=True, timeout=10)
            networks = json.loads(result.stdout) if result.returncode == 0 else []
            return isinstance(networks, list) and any(isinstance(item, dict) and item.get("status") == "OK" for item in networks)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        # Never turn a CLI failure or pending authorization into a ready state.
        pass
    return False


def _load_history() -> list[dict]:
    """The saved networks; ``OSError`` when their file is there but cannot be read."""
    entries = (read_json_object(_history_path()) or {}).get("history")
    return [_with_its_product(entry) for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


# What older versions saved as the server of a plain Tailscale sign-in.
_TAILSCALE_SIGN_IN = "Default Login"


def _with_its_product(entry: dict) -> dict:
    """A Tailscale entry with a server of its own is a Headscale network."""
    from big_remote_play.private_network.tailscale import is_tailscale_control

    server = str(entry.get("domain") or "")
    if entry.get("vpn") != "tailscale" or server in ("", _TAILSCALE_SIGN_IN) or is_tailscale_control(server if "://" in server else f"https://{server}"):
        return entry
    return {**entry, "vpn": "headscale"}


def _write_history(history) -> None:
    secure_write_text(_history_path(), json.dumps({"history": [_without_secrets(entry) for entry in history]}, indent=2))


def _without_secrets(entry: dict) -> dict:
    """Keep what identifies a network; drop every credential."""
    return {key: value for key, value in entry.items() if key in _HISTORY_FIELDS}


def _clear_history_secrets(entry: dict) -> None:
    """Remove keyring items that older versions linked from a history entry."""
    refs = entry.get("secret_refs", {})
    if not isinstance(refs, dict):
        return
    provider = str(entry.get("vpn", "private-network"))
    for key, secret_id in refs.items():
        try:
            _SECRET_STORE.clear(SecretKey(provider, str(key), str(secret_id)))
        except SecretStoreUnavailable:
            pass


def _history_identity(entry: dict) -> tuple[str, str, str]:
    return (str(entry.get("vpn", "")), str(entry.get("domain", "")), str(entry.get("network_id", "")))


def _remember_network(entry: dict, show_toast) -> None:
    """Save how this computer joined a network; say so when the list could not be saved."""
    try:
        _save_history(entry)
    except OSError as error:
        _log.warning("Cannot save the list of previous networks: %s", error)
        show_toast(_("This network could not be added to the previous networks."))


def _save_history(entry):
    history = _load_history()
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    clean = _without_secrets(entry)
    identity = _history_identity(clean)

    # Same provider + domain/network: refresh the existing entry instead of
    # appending a duplicate (e.g. repeated Tailscale "Default Login" sign-ins).
    for index, existing in enumerate(history):
        if _history_identity(existing) == identity:
            merged = _without_secrets(dict(existing))
            merged.update(clean)
            merged["id"] = existing.get("id")
            merged["timestamp"] = timestamp
            history[index] = merged
            _clear_history_secrets(existing)
            _write_history(history)
            return merged["id"]

    new_id = max((h.get("id", 0) for h in history), default=0) + 1
    clean["id"] = new_id
    clean["timestamp"] = timestamp
    history.append(clean)
    _write_history(history)
    return new_id


def _delete_history(entry_id):
    kept = []
    for entry in _load_history():
        if entry.get("id") == entry_id:
            _clear_history_secrets(entry)
        else:
            kept.append(entry)
    _write_history(kept)


def _update_history(entry_id, updated_entry):
    """Update a specific history entry by its ID."""
    history = _load_history()
    for i, h in enumerate(history):
        if h.get("id") == entry_id:
            merged = _without_secrets(dict(updated_entry))
            merged["id"] = entry_id
            merged["timestamp"] = h.get("timestamp", time.strftime("%Y-%m-%d %H:%M:%S"))
            _clear_history_secrets(h)
            history[i] = merged
            break
    _write_history(history)


# ─── Terminal Log Widget ───────────────────────────────────────────────────────
class LogView(Gtk.ScrolledWindow):
    def __init__(self):
        super().__init__()
        self.set_vexpand(True)
        self.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self._tv = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self._tv.add_css_class("card")
        self.set_child(self._tv)
        buf = self._tv.get_buffer()
        table = buf.get_tag_table()
        for name, color in [("green", "#2ec27e"), ("blue", "#3584e4"), ("yellow", "#f5c211"), ("red", "#ed333b"), ("cyan", "#33c7de")]:
            t = Gtk.TextTag(name=name)
            t.set_property("foreground", color)
            table.add(t)
        bold = Gtk.TextTag(name="bold")
        bold.set_property("weight", 700)
        table.add(bold)

    def clear(self):
        self._tv.get_buffer().set_text("")

    def append(self, text):
        GLib.idle_add(self._append_idle, redact(text))

    def _append_idle(self, text):
        buf = self._tv.get_buffer()
        ansi = re.compile(r"(\x1b\[[0-9;]*[mK])")
        parts = ansi.split(text)
        tags = []
        for p in parts:
            if p.startswith("\x1b["):
                if p == "\x1b[0m":
                    tags = []
                elif "0;32" in p:
                    tags = ["green"]
                elif "0;34" in p:
                    tags = ["blue"]
                elif "1;33" in p:
                    tags = ["yellow"]
                elif "0;31" in p:
                    tags = ["red"]
                elif "0;36" in p:
                    tags = ["cyan"]
                elif "1;" in p:
                    tags = ["bold"]
            elif p:
                buf.insert_with_tags_by_name(buf.get_end_iter(), p, *tags)
        buf.insert(buf.get_end_iter(), "\n")
        self._tv.scroll_to_mark(buf.get_insert(), 0.0, True, 0.5, 1.0)


# ─── Progress Bar ──────────────────────────────────────────────────────────────
class ProgressRow(Gtk.Box):
    def __init__(self, on_show_log=None, *, log_label: str | None = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.set_visible(False)
        self._status = Gtk.Label(label="", halign=Gtk.Align.START, wrap=True, xalign=0)
        self._status.add_css_class("caption")
        self.append(self._status)
        row = Gtk.Box(spacing=8)
        self.add_css_class("brp-progress")
        self._bar = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER)
        self._bar.update_property([Gtk.AccessibleProperty.LABEL], [_("Connection progress")])
        row.append(self._bar)
        self._pct = Gtk.Label(label="0%")
        self._pct.add_css_class("caption-heading")
        self._pct.add_css_class("accent")
        self._pct.set_size_request(38, -1)
        row.append(self._pct)
        if on_show_log:
            btn = Gtk.Button()
            btn.set_child(create_icon_widget("brp-diagnostics-symbolic", size=16))
            btn.add_css_class("flat")
            btn.add_css_class("circular")
            accessible_label = log_label or _("Installation log")
            btn.set_tooltip_text(accessible_label)
            btn.update_property([Gtk.AccessibleProperty.LABEL], [accessible_label])
            btn.connect("clicked", lambda b: on_show_log())
            row.append(btn)
        self.append(row)

    def update(self, fraction, status=""):
        GLib.idle_add(self._set, fraction, status)

    def _set(self, fraction, status):
        self.set_visible(True)
        fraction = max(0.0, min(1.0, float(fraction)))
        self._bar.set_fraction(fraction)
        self._pct.set_text(f"{int(fraction * 100)}%")
        if status:
            self._status.set_text(status)


def _show_log_window(parent, log_view: LogView, title: str) -> None:
    previous = log_view.get_parent()
    if isinstance(previous, Adw.ToolbarView):
        previous.set_content(None)  # the log moves to the new window
    dialog = Adw.Window(transient_for=parent)
    dialog.set_modal(False)
    dialog.set_title(title)
    dialog.set_default_size(700, 500)
    tv = Adw.ToolbarView()
    tv.add_top_bar(Adw.HeaderBar())
    tv.set_content(log_view)
    dialog.set_content(tv)
    dialog.present()


# ─── INSTALL SECTION ──────────────────────────────────────────────────────────
class InstallSection(Gtk.Box):
    """A missing private-network client, explained and installed in place.

    Nothing is installed until the button is pressed. When the client is
    there, ``on_installed`` continues the flow that needed it, so the person
    never has to find the next button again.
    """

    _NAMES: ClassVar[dict[str, str]] = {"tailscale": "Tailscale", "zerotier": "ZeroTier", "headscale": "Tailscale"}

    def __init__(self, vpn_id, main_window, *, on_installed=None, on_found=None, on_dismiss=None, install_label: str = ""):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        from big_remote_play.utils import dependencies

        from .dependency_installer import ComponentChecklist

        self.vpn_id = vpn_id
        self.main_window = main_window
        self._on_installed = on_installed or (lambda: None)
        # Already there when looked at again: show the page as it is now,
        # without starting what an installation would have led to.
        self._on_found = on_found or self._on_installed
        self._name = self._NAMES.get(vpn_id, vpn_id)
        component = "zerotier" if vpn_id == "zerotier" else "tailscale"
        self.append(
            note(
                _("{name} is not installed yet. It creates a secure connection between your computers.").format(name=self._name),
                "brp-network-private-symbolic",
            )
        )
        self.checklist = ComponentChecklist(dependencies.NETWORK_COMPONENTS.get(vpn_id, (component,)), on_ready=weakly(self._installed), install_label=install_label, show_heading=False)
        self.append(self.checklist)
        if on_dismiss is not None:
            later = Gtk.Button(label=_("Not now"), halign=Gtk.Align.START)
            later.add_css_class("flat")
            later.connect("clicked", lambda _button: on_dismiss())
            self.append(later)

    def _installed(self) -> None:
        if hasattr(self.main_window, "check_system"):
            self.main_window.check_system()
        (self._on_installed if self.checklist.installed_here else self._on_found)()


# ─── CONNECT PAGE ─────────────────────────────────────────────────────────────
class ConnectPage(Adw.Bin):
    """Join a network: the Tailscale sign-in in the browser, or a ZeroTier network code.

    Headscale has its own wizard (:mod:`headscale_wizard`).
    """

    def __init__(self, vpn_id, main_window, add_account=False, auto_start=False, *, navigator, prefill: dict | None = None):
        super().__init__()
        self.vpn_id = vpn_id
        self.vpn = VPN_META[vpn_id]
        self.main_window = main_window
        self.navigator = navigator
        # "Add another account" is a deliberate second sign-in: the page must
        # keep its form even though this PC is already on a network.
        self._add_account = add_account
        # Arrived right after installing the client: sign in without a second click.
        self._auto_start = bool(auto_start) and vpn_id == "tailscale"
        self._probe_worker = Worker()
        self._sign_in_worker = Worker()
        self._sign_in: VPNAccountManager | None = None
        self._given_up = False  # of a sign-in that goes on by itself
        self._build()
        if prefill:
            self._fill_from_entry(prefill)
        self._probe()

    def close(self) -> None:
        """The page left the navigation: nothing it started goes on or answers."""
        self._probe_worker.close()
        self._sign_in_worker.close()
        if self._sign_in is not None:
            self._sign_in.cancel_sign_in()
        if self._accounts is not None:
            self._accounts.close()
        if self.vpn_id == "zerotier":
            self._zt_panel.close()

    def _probe(self) -> None:
        """Installed? Connected? Off the GTK thread; the page follows the answer.

        Signing in needs the client: a missing one is installed first, from
        this page, instead of a sign-in that can only fail.
        """
        from big_remote_play.utils import dependencies

        def probe() -> tuple[bool, bool]:
            installed = all(state.installed for state in dependencies.check([self.vpn_id]))
            return installed, installed and not self._add_account and provider_connected(self.vpn_id, self.main_window.system_check)

        # Unknown is not missing: the form stays, and joining says what is wrong.
        self._probe_worker.submit(probe, lambda answer: self._apply_probe(*answer), failed=lambda _error: self._apply_probe(True, False))

    def _apply_probe(self, installed: bool, connected: bool) -> bool:
        if self._install_slot.get_first_child() is not None:
            self._install_slot.remove(self._install_slot.get_first_child())
        self._install_slot.set_visible(not installed)
        if not installed:
            self._connect_form.set_visible(False)
            self._install_slot.append(
                InstallSection(
                    self.vpn_id,
                    self.main_window,
                    on_installed=weakly(self._after_install),
                    on_found=weakly(self._probe),
                    on_dismiss=self.navigator.finish,
                    install_label=_("Install and continue"),
                )
            )
            return False
        self._connect_form.set_visible(True)
        if not self._add_account:
            self._apply_connected(connected)
        if self._auto_start and not connected:
            self._auto_start = False
            self._on_connect()
        return False

    def _after_install(self) -> None:
        """The client is there now: start its service and sign in, by itself."""
        self._auto_start = self.vpn_id == "tailscale"
        self._probe()

    def _apply_connected(self, connected: bool) -> bool:
        """Already on the network: say so instead of asking to sign in again.

        The heading states it and the existing "Ready to play?" row is the only
        thing left to do, so no extra banner is added to say the same twice.
        """
        self._return_to_game.set_visible(connected)
        self._open_dashboard.set_visible(connected)
        if self.vpn_id == "zerotier":
            # One computer can be on several ZeroTier networks: being on one
            # never hides the way to join another.
            if connected:
                self._c_description.set_label(_("This computer is already on a ZeroTier network. To join another one, type its code."))
            return False
        self._connect_form.set_visible(not connected)
        if self._accounts is not None:
            # Signed out, the normal sign-in below already asks which tailnet.
            self._accounts.another_row.set_visible(connected)
        self._c_title.set_label(_("Already connected") if connected else _("Connect this computer"))
        self._c_description.set_label(_("This PC is on the {name} private network.").format(name=self.vpn["name"]) if connected else self._sign_in_description)
        return False

    def _build(self) -> None:
        conn_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20, margin_top=24, margin_bottom=24, margin_start=16, margin_end=16)
        self._sign_in_description = _("Sign in with your browser. Use the same account on all your devices.")
        description = _("Type the network code you received.") if self.vpn_id == "zerotier" else self._sign_in_description
        heading = intro(_("Connect this computer"), description, self.vpn["icon"])
        self._c_title = heading.get_last_child().get_first_child()
        self._c_description = heading.get_last_child().get_last_child()
        conn_box.append(heading)

        # A missing client is installed here before anything else is offered.
        self._install_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False)
        conn_box.append(self._install_slot)
        # Everything needed to join, hidden as one block once this PC is on the
        # network: a form asking to sign in again contradicts the page above it.
        self._connect_form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        conn_box.append(self._connect_form)
        if self.vpn_id == "zerotier":
            self._build_zerotier_form()
        else:
            self._build_sign_in_form()

        self._return_to_game = boxed_rows(action_row(_("Ready to play?"), self.navigator.finish_label(), "brp-client-symbolic", self.navigator.finish))
        self._return_to_game.set_visible(False)
        conn_box.append(self._return_to_game)
        self._open_dashboard = boxed_rows(action_row(_("My network"), _("Devices, private address and how to add another computer."), "brp-network-setup-symbolic", self.navigator.show_details))
        self._open_dashboard.set_visible(False)
        conn_box.append(self._open_dashboard)
        # `tailscale up` reconnects the current tailnet and never asks which one:
        # the accounts on this computer, and a new sign-in for another tailnet
        # (where Tailscale shows "Select a tailnet"), live on this page.
        self._accounts = None
        if self.vpn_id == "tailscale" and not self._add_account:
            from big_remote_play.private_network.service import default_service

            from .tailscale_accounts import TailscaleAccountsGroup

            self._accounts = TailscaleAccountsGroup(
                lambda: default_service().manager,
                on_another_tailnet=weakly(self._use_another_tailnet),
                on_changed=weakly(self._reprobe),
                show_toast=self.main_window.show_toast,
            )
            self._accounts.another_row.set_visible(False)
            conn_box.append(self._accounts)
            self._accounts.refresh()

        extras = Adw.PreferencesGroup(title=_("More options"))
        self._hist_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._history_close: Callable[[], object] = lambda: None
        extras.add(action_row(_("Previous Networks"), _("Reuse connection details saved by Big Remote Play"), "brp-document-open-recent-symbolic", weakly(self._present_history)))
        conn_box.append(extras)

        clamp = Adw.Clamp(maximum_size=800, tightening_threshold=560, child=conn_box)
        self.set_child(Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER, child=clamp))

    def _build_sign_in_form(self) -> None:
        self._c_progress = ProgressRow(on_show_log=weakly(self._show_connect_log), log_label=_("Connection Log"))
        self._c_phase = 0.0
        self._c_log = LogView()
        self._connect_form.append(self._c_progress)
        self._c_spinner = Adw.Spinner(visible=False)
        # One line while there is room for it.
        self._c_lbl = Gtk.Label(label=_("Sign in with browser"), wrap=True, natural_wrap_mode=Gtk.NaturalWrapMode.NONE)
        inner = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        inner.append(self._c_spinner)
        inner.append(self._c_lbl)
        self._btn_connect = Gtk.Button(child=inner, halign=Gtk.Align.CENTER, margin_top=8)
        self._btn_connect.add_css_class("suggested-action")
        self._btn_connect.add_css_class("brp-primary")
        self._btn_connect.set_size_request(220, 48)
        self._btn_connect.connect("clicked", weakly(self._on_connect))
        self._connect_form.append(self._btn_connect)
        self._btn_cancel = Gtk.Button(label=_("Cancel"), halign=Gtk.Align.CENTER, visible=False)
        self._btn_cancel.add_css_class("flat")
        self._btn_cancel.connect("clicked", weakly(self._cancel_sign_in))
        self._connect_form.append(self._btn_cancel)

    def _build_zerotier_form(self) -> None:
        from .zerotier_join import ZeroTierJoinPanel

        # The panel owns its button, state and technical details.
        self._zt_panel = ZeroTierJoinPanel(self.main_window, on_connected=weakly(self._zerotier_connected))
        self._e_netid = self._zt_panel.entry
        self._btn_connect = self._zt_panel.button
        hint = Adw.ActionRow(title=_("The person who created the network gives you this code."), use_markup=False)
        hint.set_title_lines(0)
        hint.add_prefix(create_icon_widget("brp-dialog-information-symbolic", size=18))
        self._zt_panel.group.add(hint)
        self._zt_panel.group.add(
            action_row(
                _("I don't have a code"),
                _("How to create a free network, step by step."),
                "brp-network-setup-symbolic",
                weakly(self._show_create_steps),
            )
        )
        self._connect_form.append(self._zt_panel)
        self._prefill_from_history()

    def _show_create_steps(self) -> None:
        show_create_zerotier_steps(self.main_window, navigation=self._pages())

    def _reprobe(self) -> None:
        """After switching accounts the page states the new connection."""
        self._probe_worker.submit(lambda: provider_connected(self.vpn_id, self.main_window.system_check), self._apply_connected)

    def _use_another_tailnet(self) -> None:
        # The new sign-in page replaces this one: never from inside its own handler.
        select = getattr(self.main_window, "_apply_vpn_selection", None)
        if callable(select):
            GLib.idle_add(lambda: select("tailscale", add_account=True) and False)

    def _pages(self) -> Adw.NavigationView | None:
        """The navigation of Connect your devices when this page is one of its steps."""
        return self.navigator.navigation

    def _present_history(self) -> None:
        self._refresh_history()
        previous = self._hist_list.get_parent()
        if isinstance(previous, Gtk.Box):
            previous.remove(self._hist_list)
        title, description = _("Previous Networks"), _("Networks this PC joined before.")
        navigation = self._pages()
        if navigation is None:
            dialog = content_dialog(title, self._hist_list, description=description)
            self._history_close = dialog.close
            dialog.present(self)
            return
        page = content_page(title, self._hist_list, description=description, tag="previous-networks")
        # Choosing an entry returns to the filled form on this page.
        self._history_close = lambda: in_stack(navigation, page) and navigation.pop_to_page(navigation.get_previous_page(page))
        push_page(navigation, page)

    def _prefill_from_history(self) -> None:
        """Start with the code of the last ZeroTier network this computer joined."""
        try:
            history = _load_history()
        except OSError:
            return  # an empty form; the list of previous networks says why
        last_entry = next((entry for entry in reversed(history) if entry.get("vpn") == self.vpn_id), None)
        if last_entry:
            self._fill_from_entry(last_entry)

    def _fill_from_entry(self, entry: dict) -> None:
        if self.vpn_id == "zerotier" and entry.get("vpn") == "zerotier":
            self._e_netid.set_text(entry.get("network_id", ""))

    def _on_connect(self) -> None:
        if self.vpn_id == "zerotier":
            # People copy the code in groups ("a1b2 c3d4 …" or with dashes).
            self._join_zerotier("".join(self._e_netid.get_text().split()).replace("-", "").lower())
            return
        self._return_to_game.set_visible(False)
        self._show_signing_in(True)
        self._c_phase = 0.05
        self._c_progress.update(self._c_phase, _("Starting…"))
        self._c_log.clear()
        self._sign_in_with_browser()

    def _show_signing_in(self, running: bool) -> None:
        self._c_lbl.set_label(_("Connecting…") if running else _("Sign in with browser"))
        if running:
            self._btn_connect.set_sensitive(False)
        else:
            turn_on_again(self._btn_connect)
        self._c_spinner.set_visible(running)
        self._btn_cancel.set_visible(running)
        if running:
            take_lost_focus(self._btn_cancel)

    def _join_zerotier(self, network_id: str) -> None:
        self._zt_panel.join(network_id)

    def _zerotier_connected(self, _snapshot) -> None:
        """The network confirmed this computer: say so and offer the next step."""
        self._return_to_game.set_visible(True)
        self._open_dashboard.set_visible(True)
        self.main_window.show_toast(_("Connected successfully!"))
        self.navigator.changed()

    def _sign_in_with_browser(self) -> None:
        """Join the tailnet with the documented CLI and report the daemon's verdict."""
        self._given_up = False
        manager = self._sign_in = VPNAccountManager(self.main_window.system_check)
        generation = self._sign_in_worker.generation + 1

        def tell(show: Callable[[str], object], text: str) -> None:
            def deliver() -> bool:
                if self._sign_in_worker.generation == generation and not self._given_up:
                    show(text)
                return False

            GLib.idle_add(deliver)

        def work() -> TailscaleConnection:
            return manager.connect_tailscale(
                add_account=self._add_account,
                on_auth_url=lambda url: tell(self._open_login_url, url),
                on_output=lambda line: tell(self._report_connect_output, line),
            )

        self._sign_in_worker.submit(work, lambda connection: self._c_done(connection.connected, connection), failed=lambda _error: self._c_done(False))

    def _cancel_sign_in(self) -> None:
        if self._sign_in is not None and not self._sign_in.cancel_sign_in():
            # Another sign-in now would meet this one: its own end turns the button on.
            self._given_up = True
            self._btn_cancel.set_visible(False)
            self._c_progress.update(self._c_phase, administrator_sign_in_words())
            return
        self._sign_in_worker.cancel()
        self._show_signing_in(False)
        self._c_progress.update(0, _("Sign-in cancelled."))
        self._btn_connect.grab_focus()

    def _open_login_url(self, url: str) -> None:
        """Hand the sign-in URL to the user's browser, raised to the front."""
        self._c_phase = 0.6
        self._c_progress.update(self._c_phase, _("Complete the sign-in in your browser."))
        self._c_log.append(url)
        open_uri(self, url)

    def _report_connect_output(self, line: str) -> None:
        self._c_phase = max(self._c_phase, 0.3)
        self._c_log.append(line)
        if line == APPROVAL_LINE:
            self._c_progress.update(self._c_phase, _("The network owner still needs to approve this computer."))
        elif not line.startswith("https://"):  # the page of the line above it, kept in the log
            self._c_progress.update(self._c_phase, redact(line)[:80])

    def _c_done(self, success: bool, connection: TailscaleConnection | None = None) -> None:
        self._sign_in = None
        self._show_signing_in(False)
        if success:
            self._c_progress.update(1.0, _("Connected successfully!"))
            # The join form has nothing left to ask: leaving its button on screen
            # invites a second sign-in to a network this PC is already on. This is
            # the same state a PC that was already connected opens the page in.
            self._apply_connected(True)
            _remember_network({"vpn": "tailscale", "domain": "tailscale.com"}, self.main_window.show_toast)
            threading.Thread(target=self._remember_product, daemon=True).start()
            self.main_window.show_toast(_("Connected successfully!"))
            self.navigator.changed()
            return
        if self._given_up:
            self._c_progress.update(0, _("Sign-in cancelled."))
            return
        message, detail = self._failure_words(connection)
        self._return_to_game.set_visible(False)
        self._c_progress.update(0, f"{message}\n{detail}" if detail else message)
        self._c_lbl.set_label(_("Try again"))
        self.main_window.show_toast(message)

    def _remember_product(self) -> None:
        """Record that the active account is Tailscale's, not a Headscale server's (worker thread)."""
        manager = VPNAccountManager(self.main_window.system_check)
        selected = manager.list_tailscale_profiles().selected
        if selected is None:
            return
        try:
            manager.set_tailscale_metadata(selected.profile_id, provider="tailscale", login_server="")
        except OSError as error:
            # The control server the client reports still tells the products apart.
            _log.warning("Cannot record the product of this account: %s", error)

    def _failure_words(self, connection: TailscaleConnection | None) -> tuple[str, str]:
        """``(what happened, the client's own last words)`` of a sign-in that did not connect."""
        if connection is None:
            return _("Connection failed"), ""
        if connection.awaiting_approval:
            return _("The network owner still needs to approve this computer."), ""
        if connection.awaiting_authentication:
            return _("Sign-in was not completed in the browser."), ""
        if connection.other_network:
            action = _("Use another account")
            if self._accounts is not None:
                # Hidden while the shared app is on a Headscale network.
                self._accounts.another_row.set_visible(True)
                action = self._accounts.another_row.get_title()
            return _("This computer keeps settings of the network it was on. To join this one, choose “{action}”.").format(action=action), ""
        lines = redact(connection.detail).splitlines()
        detail = lines[-1].strip()[:200] if lines else ""
        return (_("Tailscale did not get your permission to connect this computer.") if connection.denied else _("Connection failed")), detail

    def _refresh_history(self) -> None:
        child = self._hist_list.get_first_child()
        while child:
            next_child = child.get_next_sibling()
            self._hist_list.remove(child)
            child = next_child

        try:
            history = _load_history()
        except OSError as error:
            self._hist_list.append(Adw.StatusPage(title=_("The previous networks could not be read"), icon_name="dialog-warning-symbolic", description=GLib.markup_escape_text(str(error))))
            return
        if not history:
            sp = Adw.StatusPage(title=_("No previous networks"), icon_name="brp-document-open-recent-symbolic", description=_("Your created/connected networks will appear here."))
            self._hist_list.append(sp)
            return

        for entry in reversed(history):
            vpn_id = entry.get("vpn", "headscale")
            vpn_meta = VPN_META.get(vpn_id, {})
            vpn_name = vpn_meta.get("name", vpn_id)
            vpn_icon = vpn_meta.get("icon", "brp-network-private-symbolic")
            ts = entry.get("timestamp", "")

            grp = Adw.PreferencesGroup()
            grp.set_title(GLib.markup_escape_text(vpn_name))  # its address is the row below; a long title would be cut
            grp.set_description(GLib.markup_escape_text(str(ts)))

            header_box = Gtk.Box(spacing=8, valign=Gtk.Align.CENTER)
            header_box.append(create_icon_widget(vpn_icon, size=20))
            sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
            sep.set_margin_top(4)
            sep.set_margin_bottom(4)
            header_box.append(sep)

            btn_conn = Gtk.Button()
            btn_conn.set_child(create_icon_widget("brp-network-transmit-receive-symbolic", size=14))
            btn_conn.add_css_class("flat")
            name_icon_button(btn_conn, _("Reconnect"), _("Reconnect using this saved network"))
            btn_conn.connect("clicked", weakly(self._reconnect_from_history, entry))
            header_box.append(btn_conn)

            if vpn_id != "tailscale":  # a Tailscale sign-in has no detail of its own
                btn_edit = Gtk.Button()
                btn_edit.set_child(create_icon_widget("brp-edit-symbolic", size=14))
                btn_edit.add_css_class("flat")
                name_icon_button(btn_edit, _("Edit"), _("Edit this saved network"))
                btn_edit.connect("clicked", weakly(self._edit_history_entry, entry))
                header_box.append(btn_edit)

            btn_del = Gtk.Button()
            btn_del.set_child(create_icon_widget("brp-trash-symbolic", size=14))
            btn_del.add_css_class("flat")
            btn_del.add_css_class("destructive-action")
            name_icon_button(btn_del, _("Delete"), _("Delete this saved network"))
            btn_del.connect("clicked", weakly(self._delete_history_entry, entry))
            header_box.append(btn_del)

            grp.set_header_suffix(header_box)

            for label, key, icon in [
                (_("Domain"), "domain", "brp-cloud-symbolic"),
                (_("Network ID"), "network_id", "brp-address-symbolic"),
                (_("Web UI"), "web_ui", "brp-help-browser-symbolic"),
            ]:
                val = str(entry.get(key, "") or "")
                if not val:
                    continue
                grp.add(copy_row(label, val, icon=icon, toast=self.main_window.show_toast))

            self._hist_list.append(grp)

    def _reconnect_from_history(self, entry):
        vpn_id = entry.get("vpn", self.vpn_id)
        vpn_name = VPN_META.get(vpn_id, {}).get("name", vpn_id)
        # The filled form is on the page behind this sheet.
        self._history_close()
        select = getattr(self.main_window, "_apply_vpn_selection", None)
        if vpn_id != self.vpn_id and callable(select):
            # Another method's form, on that method's own page.
            GLib.idle_add(lambda: select(vpn_id, destination="connect_private", prefill=dict(entry)) and False)
            return
        if vpn_id == "tailscale":
            if self._connect_form.get_visible() and self._btn_connect.get_sensitive():
                self._on_connect()
            return
        self._fill_from_entry(entry)
        self.main_window.show_toast(_("Form filled for {name}").format(name=vpn_name))

    def _edit_history_entry(self, entry: dict, typed: dict | None = None, *, problem: str = "") -> None:
        """Edit the non-secret fields of a history entry; ``typed`` keeps what was written when it could not be saved."""
        shown = {**entry, **(typed or {})}
        vpn_id = str(entry.get("vpn") or "headscale")
        vpn_name = str(VPN_META.get(vpn_id, {}).get("name") or vpn_id)

        grp = Adw.PreferencesGroup()
        grp.set_title(_("Connection details"))
        grp.set_header_suffix(create_icon_widget(VPN_META.get(vpn_id, {}).get("icon", "brp-network-private-symbolic"), size=20))

        edit_fields = {}
        if vpn_id == "headscale":
            e_domain = Adw.EntryRow(title=_("Domain"))
            e_domain.set_text(shown.get("domain", ""))
            grp.add(e_domain)
            edit_fields["domain"] = e_domain
        elif vpn_id == "zerotier":
            e_netid = Adw.EntryRow(title=_("Network ID"))
            e_netid.set_text(shown.get("network_id", ""))
            grp.add(e_netid)
            edit_fields["network_id"] = e_netid
        if entry.get("web_ui"):
            e_webui = Adw.EntryRow(title=_("Web UI"))
            e_webui.set_text(shown.get("web_ui", ""))
            grp.add(e_webui)
            edit_fields["web_ui"] = e_webui

        dialog = Adw.AlertDialog(heading=_("Edit – {name}").format(name=vpn_name), body=problem)
        dialog.set_extra_child(grp)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("save", _("Save"))
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("save")
        dialog.set_close_response("cancel")

        network_id = edit_fields.get("network_id")
        if network_id is not None:

            def check(row) -> None:
                typed = row.get_text().strip()
                valid = not typed or valid_zerotier_network_id(typed)
                dialog.set_response_enabled("save", valid)
                dialog.set_body("" if valid else _("Enter a 16-character hexadecimal Network ID."))

            network_id.connect("changed", check)

        def on_response(_dialog, response):
            if response != "save":
                return
            updated = {"vpn": vpn_id}
            for key, widget in edit_fields.items():
                val = widget.get_text().strip()
                if val:
                    updated[key] = val
            try:
                _update_history(entry.get("id"), updated)
            except OSError:
                self._edit_history_entry(entry, updated, problem=_("Could not save the change."))
                return
            self._refresh_history()
            self.main_window.show_toast(_("Entry updated"))

        dialog.connect("response", on_response)
        if edit_fields:
            dialog.set_focus(next(iter(edit_fields.values())))
        dialog.present(self.main_window)

    def _delete_history_entry(self, entry):
        def delete() -> None:
            try:
                _delete_history(entry.get("id"))
            except OSError:
                self.main_window.show_toast(_("Could not save the change."))
                return
            self._refresh_history()

        confirm(self.main_window, _("Delete entry?"), _("Remove this network from history?"), _("Delete"), delete)

    def _show_connect_log(self):
        _show_log_window(self.main_window, self._c_log, _("Connection Log"))


__all__ = ["ConnectPage", "ConnectionState", "InstallSection", "ProviderId", "provider_connected"]
