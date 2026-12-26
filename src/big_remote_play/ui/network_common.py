"""Shared pieces of the private-network UI: workers, wording and copy rows.

Wording lives here so every page names a state, an error or an action the
same way. Technical identifiers (BackendState, HTTP status, Node ID) are kept
for a secondary "Technical details" line and never replace the sentence.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from big_remote_play.private_network.diagnostics import classify_latency
from big_remote_play.private_network.http import ApiErrorKind, ApiResult
from big_remote_play.private_network.models import ConnectionState, PathReport, ProviderId
from big_remote_play.private_network.redaction import redact
from big_remote_play.utils.i18n import _
from big_remote_play.utils.icons import create_icon_widget

from .components import name_icon_button

_log = logging.getLogger("big-remoteplay")

PROVIDER_ICONS = {
    ProviderId.TAILSCALE: "brp-tailscale-symbolic",
    ProviderId.HEADSCALE: "brp-headscale-symbolic",
    ProviderId.ZEROTIER: "brp-zerotier-symbolic",
}


class Worker:
    """Run blocking calls off the GTK thread and deliver only current results.

    ``submit`` bumps a generation; a result from an older generation, or one
    that arrives after :meth:`cancel` (page closed, navigation), is dropped.
    Callbacks always run on the GTK main loop.
    """

    def __init__(self) -> None:
        self._generation = 0
        self._closed = False

    @property
    def generation(self) -> int:
        return self._generation

    def cancel(self) -> None:
        self._generation += 1

    def close(self) -> None:
        self._closed = True
        self.cancel()

    def submit(self, work: Callable[[], Any], done: Callable[[Any], object], *, failed: Callable[[BaseException], object] | None = None, keep_previous: bool = False) -> int:
        if not keep_previous:
            self._generation += 1
        generation = self._generation

        def deliver(callback: Callable[..., object], value: Any) -> bool:
            if not self._closed and generation == self._generation:
                callback(value)
            return False

        def run() -> None:
            try:
                value = work()
            except Exception as error:  # noqa: BLE001 - reported, never raised into a thread
                _log.warning("Private-network task failed: %s", redact(error))
                if failed is not None:
                    GLib.idle_add(deliver, failed, error)
                return
            GLib.idle_add(deliver, done, value)

        threading.Thread(target=run, daemon=True).start()
        return generation


# ── wording ───────────────────────────────────────────────────────────────


def state_label(state: ConnectionState) -> str:
    return {
        ConnectionState.CONNECTED: _("Connected"),
        ConnectionState.DISCONNECTED: _("Not connected"),
        ConnectionState.CONNECTING: _("Setting up"),
        ConnectionState.NEEDS_AUTHENTICATION: _("Sign-in needed"),
        ConnectionState.NEEDS_AUTHORIZATION: _("Waiting for approval"),
        ConnectionState.UNAVAILABLE: _("Not available"),
        ConnectionState.ERROR: _("Needs attention"),
    }[state]


def state_tone(state: ConnectionState) -> str:
    """CSS tone for the state pill; the label always carries the meaning."""
    if state is ConnectionState.CONNECTED:
        return "online"
    if state in (ConnectionState.ERROR, ConnectionState.NEEDS_AUTHENTICATION, ConnectionState.NEEDS_AUTHORIZATION):
        return "attention"
    return "offline"


def state_icon(state: ConnectionState) -> str:
    if state is ConnectionState.CONNECTED:
        return "brp-emblem-ok-symbolic"
    if state is ConnectionState.CONNECTING:
        return "brp-network-idle-symbolic"
    if state in (ConnectionState.ERROR, ConnectionState.NEEDS_AUTHENTICATION, ConnectionState.NEEDS_AUTHORIZATION):
        return "dialog-warning-symbolic"
    return "brp-network-offline-symbolic"


def api_error_message(result: ApiResult) -> str:
    """One sentence for a failed API call; the detail stays technical."""
    return {
        ApiErrorKind.AUTH: _("The credential was refused. It may be wrong, expired or revoked."),
        ApiErrorKind.FORBIDDEN: _("The credential works but does not allow this action."),
        ApiErrorKind.NOT_FOUND: _("The server did not find what was requested."),
        ApiErrorKind.RATE_LIMITED: _("The service asked to wait before trying again."),
        ApiErrorKind.BAD_REQUEST: _("The service did not accept the request."),
        ApiErrorKind.UNAVAILABLE: _("The service could not be reached. Check the internet connection and the server address."),
        ApiErrorKind.TIMEOUT: _("The operation took longer than expected."),
        ApiErrorKind.INVALID_RESPONSE: _("The service answered with something unexpected."),
        ApiErrorKind.REDIRECT: _("The server tried to redirect the request, which is refused for safety."),
        ApiErrorKind.INSECURE_URL: _("Only secure https addresses are accepted."),
    }.get(result.error or ApiErrorKind.INVALID_RESPONSE, _("The operation failed."))


def technical_detail(result: ApiResult) -> str:
    parts = [f"HTTP {result.status}" if result.status else "", result.error.value if result.error else "", redact(result.detail)]
    return " · ".join(part for part in parts if part)


def path_summary(path: PathReport | None) -> tuple[str, str]:
    """(title, subtitle) describing how packets reach the other computer."""
    if path is None or not path.reachable:
        return _("Route not measured"), _("The connection type could not be determined.")
    latency = f"{path.latency_ms:.0f} ms" if path.latency_ms is not None else ""
    quality = {"excellent": _("Excellent"), "good": _("Good"), "high": _("High"), "unknown": ""}[classify_latency(path.latency_ms)]
    measured = " · ".join(value for value in (latency, quality) if value)
    if path.kind == "direct":
        return _("Direct connection"), _("Best performance.") + (f" {measured}" if measured else "")
    if path.kind in ("relay", "peer_relay"):
        return _("Relayed connection"), _("Traffic passes through a relay server, which can add latency.") + (f" {measured}" if measured else "")
    return _("Connection works"), measured


# ── widgets ───────────────────────────────────────────────────────────────


def copy_to_clipboard(widget: Gtk.Widget, text: str, toast: Callable[[str], None] | None = None) -> None:
    display = widget.get_display() if widget is not None else Gdk.Display.get_default()
    if display is None:
        return
    display.get_clipboard().set(text)
    if toast is not None:
        toast(_("Copied"))
    if isinstance(widget, Gtk.Button):
        _show_copied(widget)


def _show_copied(button: Gtk.Button) -> None:
    """The copy button itself turns into a check for a moment."""
    if getattr(button, "_brp_copied_source", 0):
        return
    previous = button.get_child()
    button.set_child(create_icon_widget("brp-emblem-ok-symbolic", size=16))
    button.set_tooltip_text(_("Copied"))

    def restore() -> bool:
        button._brp_copied_source = 0
        button.set_child(previous)
        button.set_tooltip_text(_("Copy"))
        return False

    button._brp_copied_source = GLib.timeout_add(1500, restore)


def copy_row(title: str, value: str, *, icon: str = "brp-address-symbolic", toast: Callable[[str], None] | None = None, subtitle: str = "") -> Adw.ActionRow:
    """A row showing a value someone may need to send to another computer."""
    row = Adw.ActionRow(use_markup=False, title=title)
    row.set_subtitle(subtitle or value)  # with the constructor, libadwaita reads it as markup first
    row.set_subtitle_selectable(True)
    row.set_subtitle_lines(0)
    image = create_icon_widget(icon, size=18, css_class="brp-row-icon")
    image.set_valign(Gtk.Align.CENTER)
    row.add_prefix(image)
    button = Gtk.Button(valign=Gtk.Align.CENTER)
    button.set_child(create_icon_widget("brp-edit-copy-symbolic", size=16))
    button.add_css_class("flat")
    name_icon_button(button, _("Copy"), _("Copy {name} to the clipboard").format(name=title))
    button.connect("clicked", lambda widget: copy_to_clipboard(widget, value, toast))
    row.add_suffix(button)
    row._brp_copy_button = button
    return row


def state_pill(state: ConnectionState) -> Gtk.Box:
    """State in words with a matching icon; colour is only reinforcement."""
    box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
    box.add_css_class("state-pill")
    box.add_css_class(state_tone(state))
    icon = create_icon_widget(state_icon(state), size=14)
    box.append(icon)
    label = Gtk.Label(label=state_label(state), wrap=True, xalign=0)
    label.add_css_class("caption-heading")
    box.append(label)
    box.update_property([Gtk.AccessibleProperty.LABEL], [state_label(state)])
    return box


def loading_row(title: str) -> Adw.ActionRow:
    row = Adw.ActionRow(use_markup=False, title=title)
    spinner = Adw.Spinner()
    spinner.set_size_request(16, 16)
    row.add_prefix(spinner)
    return row


def message_row(title: str, subtitle: str = "", icon: str = "brp-dialog-information-symbolic") -> Adw.ActionRow:
    row = Adw.ActionRow(use_markup=False, title=title)
    row.set_subtitle(subtitle)  # with the constructor, libadwaita reads it as markup first
    row.set_title_lines(0)
    row.set_subtitle_lines(0)
    image = create_icon_widget(icon, size=18, css_class="brp-row-icon")
    image.set_valign(Gtk.Align.CENTER)
    row.add_prefix(image)
    return row


def unreadable_rows(title: str, detail: str, retry: Callable[[], object]) -> list[Gtk.Widget]:
    """A list that could not be read: said as such, with Try again and the program's own words."""
    row = message_row(title, "", "dialog-warning-symbolic")
    button = Gtk.Button(label=_("Try again"), valign=Gtk.Align.CENTER)
    button.connect("clicked", lambda _button: retry())
    row.add_suffix(button)
    details = Adw.ExpanderRow(title=_("Technical details"), use_markup=False)
    line = Adw.ActionRow(use_markup=False, title=redact(detail) or _("No details reported."), title_selectable=True)
    line.set_title_lines(0)
    details.add_row(line)
    return [row, details]


def take_lost_focus(widget: Gtk.Widget) -> None:
    """Give ``widget``, or the first control in it, the keyboard focus that a control turned off or removed has lost.

    Never to a page out of sight, where nobody would find it.
    """
    root = widget.get_root()
    if isinstance(root, Gtk.Window) and widget.get_mapped() and root.get_focus() is None and not widget.grab_focus():
        widget.child_focus(Gtk.DirectionType.TAB_FORWARD)


def turn_on_again(control: Gtk.Widget) -> None:
    """The request ``control`` was turned off for has ended; the keyboard focus it lost meanwhile returns."""
    control.set_sensitive(True)
    take_lost_focus(control)


def scroll_to(box: Gtk.Widget) -> None:
    """Bring ``box`` into view once its new rows have been given their place."""
    viewport = box.get_ancestor(Gtk.Viewport)
    if viewport is None or (clock := viewport.get_frame_clock()) is None:
        return  # the page is not on screen

    def laid_out(clock) -> None:
        clock.disconnect(handler)
        if box.is_ancestor(viewport):
            viewport.scroll_to(box, None)

    handler = clock.connect_after("layout", laid_out)


class RowGroup(Adw.PreferencesGroup):
    """A preferences group whose dynamic rows can be replaced safely."""

    __gtype_name__ = "BrpRowGroup"

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._rows: list[Gtk.Widget] = []

    def replace(self, rows: list[Gtk.Widget]) -> None:
        for row in self._rows:
            self.remove(row)
        self._rows = []
        for row in rows:
            self.add(row)
            self._rows.append(row)

    @property
    def dynamic_rows(self) -> list[Gtk.Widget]:
        return list(self._rows)


def in_stack(navigation: Adw.NavigationView, page: Adw.NavigationPage) -> bool:
    stack = navigation.get_navigation_stack()
    return any(stack.get_item(index) is page for index in range(stack.get_n_items()))


def push_page(navigation: Adw.NavigationView, page: Adw.NavigationPage, *, on_closed: Callable[[], object] | None = None) -> Adw.NavigationPage:
    """Push ``page``; ``on_closed`` runs once it leaves the stack (Back, or a pop past it)."""
    navigation.push(page)
    if on_closed is not None:
        handler = 0

        def popped(_navigation, _page) -> None:
            if not in_stack(navigation, page):
                navigation.disconnect(handler)
                on_closed()

        handler = navigation.connect("popped", popped)
    return page


def focus_default_answer(dialog: Adw.AlertDialog) -> None:
    """In a window up to about 450 px wide libadwaita gives the focus to the last answer, which Enter then chooses."""
    dialog.set_focus(dialog.get_default_widget())


def confirm(
    parent: Gtk.Widget, heading: str, body: str, action_label: str, on_confirm: Callable[[], object], *, destructive: bool = True, on_cancel: Callable[[], object] = lambda: None
) -> Adw.AlertDialog:
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.set_body_use_markup(False)
    dialog.add_response("cancel", _("Cancel"))
    dialog.add_response("confirm", action_label)
    dialog.set_response_appearance("confirm", Adw.ResponseAppearance.DESTRUCTIVE if destructive else Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("cancel")
    dialog.set_close_response("cancel")
    dialog.connect("response", lambda _dialog, response: on_confirm() if response == "confirm" else on_cancel())
    focus_default_answer(dialog)
    dialog.present(parent)
    return dialog


def ask_name(parent: Gtk.Widget, heading: str, body: str, current: str, save: Callable[[str], object]) -> Adw.AlertDialog:
    """Ask for a new name; Enter saves it. A ``save`` that raises ``OSError`` or ``ValueError`` asks again with what was typed."""

    def answered(_dialog, response: str) -> None:
        if response != "save":
            return
        name = entry.get_text()
        try:
            save(name)
        except (OSError, ValueError):
            ask_name(parent, heading, _("Could not save the change."), name, save)

    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.set_body_use_markup(False)
    entry = Gtk.Entry(text=current, activates_default=True)
    entry.update_property([Gtk.AccessibleProperty.LABEL], [_("Name")])
    dialog.set_extra_child(entry)
    dialog.add_response("cancel", _("Cancel"))
    dialog.add_response("save", _("Save"))
    dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("save")
    dialog.set_close_response("cancel")
    dialog.connect("response", answered)
    dialog.set_focus(entry)  # which selects the current name
    dialog.present(parent)
    return dialog


def notice(parent: Gtk.Widget, heading: str, body: str) -> None:
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.set_body_use_markup(False)
    dialog.add_response("close", _("Close"))
    dialog.present(parent)


def administrator_sign_in_words() -> str:
    return _("This sign-in runs as administrator and cannot be stopped here. It ends by itself within five minutes; then you can sign in again.")


def server_busy_words() -> tuple[str, str]:
    """What happened and what to do when the server helper answers ``in_progress``."""
    return _("Another change to the server is still running."), _("Nothing was changed. Wait a minute and try again.")


# Credential prefixes that must never be turned into a QR code: a photo of the
# screen would be enough to copy them.
_NO_QR_PREFIXES = ("tskey-", "hskey-")


def qr_code(text: str, *, size: int = 220, description: str = "") -> Gtk.Widget:
    """A scannable QR code for ``text``: dark modules on white, quiet zone included.

    The colours are fixed (not themed) because phone cameras need dark-on-light
    contrast; the surrounding card keeps the app's theme.
    """
    from big_remote_play.utils import qr

    if text.startswith(_NO_QR_PREFIXES):
        raise ValueError("credentials are never shown as a QR code")
    matrix = qr.encode(text)
    modules = len(matrix)
    quiet = 4

    def draw(_area, cr, width, height) -> None:
        side = min(width, height)
        scale = side / (modules + 2 * quiet)
        left = (width - side) / 2
        top = (height - side) / 2
        cr.set_source_rgb(1, 1, 1)
        cr.rectangle(left, top, side, side)
        cr.fill()
        cr.set_source_rgb(0, 0, 0)
        for y, row in enumerate(matrix):
            for x, dark in enumerate(row):
                if dark:
                    cr.rectangle(left + (x + quiet) * scale, top + (y + quiet) * scale, scale + 0.5, scale + 0.5)
        cr.fill()

    area = Gtk.DrawingArea(content_width=size, content_height=size, halign=Gtk.Align.CENTER, accessible_role=Gtk.AccessibleRole.IMG)
    area.set_draw_func(draw)
    area.update_property([Gtk.AccessibleProperty.LABEL], [description or _("QR code")])
    area._brp_qr_text = text
    return area


def show_qr_dialog(parent: Gtk.Widget, title: str, text: str, *, hint: str = "") -> Adw.Dialog:
    """Show ``text`` as a large QR code with the same text below it."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, margin_top=12, margin_bottom=24, margin_start=24, margin_end=24)
    box.append(qr_code(text, size=260, description=_("QR code for {name}").format(name=title)))
    label = Gtk.Label(label=text, selectable=True, wrap=True, justify=Gtk.Justification.CENTER)
    label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    label.add_css_class("monospace")
    box.append(label)
    caption = Gtk.Label(label=hint or _("Scan it with the camera of the other device."), wrap=True, justify=Gtk.Justification.CENTER)
    caption.add_css_class("dim-label")
    box.append(caption)
    toolbar = Adw.ToolbarView()
    toolbar.add_top_bar(Adw.HeaderBar())
    toolbar.set_content(box)
    dialog = Adw.Dialog(title=title, child=toolbar)
    dialog.add_css_class("brp-dialog")
    dialog.set_content_width(380)
    dialog.present(parent)
    return dialog


def add_qr_button(row: Adw.ActionRow, title: str, text: str, *, hint: str = "") -> Gtk.Button:
    """Add a labelled "QR code" button to a copy row."""
    button = Gtk.Button(label=_("QR code"), valign=Gtk.Align.CENTER)
    button.add_css_class("flat")
    button.update_property([Gtk.AccessibleProperty.DESCRIPTION], [_("Show {name} as a QR code").format(name=title)])
    button.connect("clicked", lambda widget: show_qr_dialog(widget, title, text, hint=hint))
    row.add_suffix(button)
    return button
