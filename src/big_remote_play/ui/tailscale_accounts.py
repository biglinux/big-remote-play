"""The Tailscale accounts and tailnets this computer knows, on the Tailscale page.

Tailscale keeps one profile per account and tailnet; only one is active.
The group says which one in words, switches between them, starts a sign-in
for another tailnet and, when the active profile has no operator, asks for
permission once instead of showing the CLI's "use sudo" advice.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from big_remote_play.private_network.redaction import redact
from big_remote_play.utils.i18n import _
from big_remote_play.utils.icons import create_icon_widget
from big_remote_play.utils.vpn_accounts import TailscaleProfile, TailscaleProfiles, VPNAccountManager

from .components import WrapRow, weakly
from .network_common import loading_row, message_row, take_lost_focus, unreadable_rows

_log = logging.getLogger("big-remoteplay")


def profile_name(profile: TailscaleProfile) -> str:
    return profile.display_name if profile.account or profile.tailnet else _("Not signed in")


def permission_row(allow: Callable[[], None]) -> WrapRow:
    button = Gtk.Button(label=_("Allow"))
    button.add_css_class("suggested-action")
    button.connect("clicked", weakly(allow))
    return WrapRow(
        _("Permission is needed to see your Tailscale accounts"),
        _("Allow it once. Your password is requested; afterwards Tailscale works without it."),
        create_icon_widget("brp-dialog-information-symbolic", size=18, css_class="brp-row-icon"),
        [button],
    )


def profile_row(profile: TailscaleProfile, switch: Callable[[TailscaleProfile], None] | None) -> WrapRow:
    """An account, and its state: **Active**, or **Switch** where ``switch`` can change to it."""
    name = profile_name(profile)
    if profile.account or profile.tailnet:
        subtitle = " · ".join(value for value in (profile.account, profile.tailnet) if value and value != name)
    else:
        subtitle = _("Sign-in was not finished on this account.")
    row = WrapRow(name, subtitle, create_icon_widget("brp-headscale-symbolic" if profile.provider == "headscale" else "brp-tailscale-symbolic", size=18), [])
    if profile.selected:
        badge = Gtk.Label(label=_("Active"))
        badge.add_css_class("accent")
        badge.add_css_class("caption")
        row.add_control(badge)
    elif switch is not None:
        button = Gtk.Button(label=_("Switch"))
        button.update_property([Gtk.AccessibleProperty.LABEL], [_("Switch to {name}").format(name=name)])
        button.connect("clicked", weakly(switch, profile))
        row.add_control(button)
    return row


class TailscaleAccountsGroup(Adw.PreferencesGroup):
    def __init__(self, manager_factory: Callable[[], VPNAccountManager], *, on_another_tailnet: Callable[[], None], on_changed: Callable[[], None], show_toast: Callable[[str], None]) -> None:
        super().__init__(title=_("Tailscale accounts and tailnets"), description=_("Only one is active at a time. Switch to use another tailnet."))
        self._manager_factory = manager_factory
        self._on_changed = on_changed
        self._show_toast = show_toast
        self._generation = 0  # of the list being read
        self._closed = False
        self._rows: list[Gtk.Widget] = []
        self._busy = False
        self._acted = False  # the rows being read replace the one that was pressed
        self.another_row = Adw.ActionRow(
            title=_("Use another tailnet"),
            subtitle=_("For a friend's tailnet you were invited to, or another account. Tailscale asks which tailnet to use; the current one stays saved."),
            activatable=True,
            use_markup=False,
        )
        self.another_row.set_subtitle_lines(0)
        self.another_row.add_prefix(create_icon_widget("brp-accounts-symbolic", size=18))
        self.another_row.add_suffix(create_icon_widget("go-next-symbolic", size=16))
        self.another_row.connect("activated", lambda _row: on_another_tailnet())
        self.add(self.another_row)

    # -- loading -----------------------------------------------------------

    def refresh(self) -> None:
        self._generation += 1
        generation = self._generation
        self._replace([loading_row(_("Loading accounts…"))])

        def load() -> None:
            try:
                profiles = self._manager_factory().list_tailscale_profiles()
            except Exception as error:  # noqa: BLE001 - a broken CLI must not leave the spinner
                profiles = TailscaleProfiles((), switching_supported=False, error=str(error)[:200])
            GLib.idle_add(self._show, generation, profiles)

        threading.Thread(target=load, daemon=True).start()

    def close(self) -> None:
        self._closed = True
        self._generation += 1

    def _show(self, generation: int, profiles: TailscaleProfiles) -> bool:
        if generation != self._generation:
            return False
        if profiles.needs_permission:
            self._replace([permission_row(self._allow)])
        elif profiles.error and not profiles.profiles:
            self._replace(unreadable_rows(_("The accounts could not be read."), profiles.error, weakly(self.refresh)))
        elif not profiles.profiles:
            self._replace([message_row(_("No account found"), _("No saved Tailscale or Headscale account was found on this computer."))])
        else:
            self._replace([self._profile_row(profile, profiles.switching_supported) for profile in profiles.profiles])
        if self._acted:
            self._acted = False
            take_lost_focus(self)
        return False

    def _allow(self) -> None:
        self._run(lambda manager: manager.grant_tailscale_operator(), _("Tailscale works without your password now"))

    # -- rows --------------------------------------------------------------

    def _profile_row(self, profile: TailscaleProfile, switching_supported: bool) -> WrapRow:
        return profile_row(profile, self._switch if switching_supported else None)

    def _replace(self, rows: list[Gtk.Widget]) -> None:
        for row in self._rows:
            self.remove(row)
        self.remove(self.another_row)
        self._rows = rows
        for row in rows:
            self.add(row)
        self.add(self.another_row)

    # -- actions -----------------------------------------------------------

    def _switch(self, profile: TailscaleProfile) -> None:
        self._show_toast(_("Switching to {name}…").format(name=profile_name(profile)))
        self._run(lambda manager: manager.switch_tailscale_profile(profile.profile_id), _("Account switched"))

    def _run(self, action: Callable[[VPNAccountManager], object], done_text: str) -> None:
        if self._busy:
            return
        self._busy = True
        self.set_sensitive(False)

        def work() -> None:
            try:
                result = action(self._manager_factory())
                ok = getattr(result, "returncode", 1) == 0
                detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
            except Exception as error:  # noqa: BLE001 - told to the person
                ok, detail = False, str(error)
            GLib.idle_add(self._finished, ok, done_text, detail)

        threading.Thread(target=work, daemon=True).start()

    def _finished(self, ok: bool, done_text: str, detail: str) -> bool:
        self._busy = False
        self.set_sensitive(True)
        if not ok:
            _log.warning("Tailscale refused the change: %s", redact(detail))
        self._show_toast(done_text if ok else _("Tailscale did not accept the change. Try again."))
        if self._closed:
            return False
        self._acted = True
        self.refresh()
        self._on_changed()
        return False
