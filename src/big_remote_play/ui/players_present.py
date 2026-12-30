"""Show my screen: choose, look at what others would see, and only then show it."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk

from big_remote_play.players import capture
from big_remote_play.players.calls import CallView
from big_remote_play.utils.i18n import _

from .components import close_now, note, set_row_icon, wrapping_button

if TYPE_CHECKING:
    from .players_page import PlayersPage


def on_x11() -> bool:
    display = Gdk.Display.get_default()
    return display is not None and "X11" in type(display).__name__


class PresentDialog:
    """Nobody receives anything before **Start showing** is pressed; closing it ends the capture."""

    def __init__(self, page: PlayersPage, view: CallView) -> None:
        self._page, self._view = page, view
        self._picture: capture.Picture | None = None
        self._name = ""
        self._whole = False
        self._started = False
        self._navigation = Adw.NavigationView()
        self._choices = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self._choices.append(Adw.Spinner(height_request=48))
        self._navigation.add(self._page_of(_("Show my screen"), self._choices))
        self._navigation.connect("popped", lambda *_args: self._drop())
        self.dialog = Adw.Dialog(title=_("Show my screen"), child=self._navigation, content_width=560, content_height=560)
        self.dialog.add_css_class("brp-dialog")
        self.dialog.connect("closed", lambda _dialog: self._closed())
        self.dialog.present(page)
        self._open = True
        if on_x11():
            self._show_choices(0)
        else:
            capture.portal_kinds(self._show_choices)

    @staticmethod
    def _page_of(title: str, content: Gtk.Widget) -> Adw.NavigationPage:
        for edge in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{edge}")(20)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=content))
        return Adw.NavigationPage(title=title, child=toolbar)

    # Choosing

    def _show_choices(self, portal: int) -> None:
        if not self._open:
            return
        self._choices.remove(self._choices.get_first_child())
        windows = Adw.PreferencesGroup(title=_("One window"), description=_("The others see only this window. This is the safest choice."))
        screens = Adw.PreferencesGroup(title=_("The whole screen"), description=_("Everything on it is seen, also messages and passwords that appear."))

        def row(group: Adw.PreferencesGroup, title: str, icon: str, choose: Callable[[], object]) -> None:
            entry = Adw.ActionRow(title=title, activatable=True, use_markup=False, title_lines=1)
            set_row_icon(entry, icon)
            entry.add_suffix(Gtk.Image(icon_name="go-next-symbolic", accessible_role=Gtk.AccessibleRole.PRESENTATION))
            entry.connect("activated", lambda _row: choose())
            group.add(entry)

        listed = [] if portal & capture.WINDOW else self._x11_windows()
        if portal & capture.WINDOW:
            row(windows, _("Choose a window…"), "brp-window-symbolic", lambda: self._portal(capture.WINDOW, _("One window")))
        for xid, title in listed:
            row(windows, title, "brp-window-symbolic", lambda xid=xid, title=title: self._window(xid, title))
        if portal & capture.WINDOW or listed:
            self._choices.append(windows)
        elif os.environ.get("DISPLAY") or portal:
            self._choices.append(note(_("No window can be shown by itself now: this desktop only offers whole screens, and no open window of this kind was found.")))
        if portal & capture.MONITOR:
            row(screens, _("Choose a screen…"), "brp-video-display-symbolic", lambda: self._portal(capture.MONITOR, _("The whole screen")))
        elif on_x11():
            monitors = Gdk.Display.get_default().get_monitors()
            for index in range(monitors.get_n_items()):
                monitor = monitors.get_item(index)
                title = monitor.get_description() or monitor.get_connector() or _("The whole screen")
                row(screens, title, "brp-video-display-symbolic", lambda monitor=monitor, title=title: self._screen(monitor, title))
        if portal & capture.MONITOR or on_x11():
            self._choices.append(screens)
        elif not portal & capture.WINDOW and not listed:
            self._problem(_("This desktop does not let programs show windows or screens. Install its xdg-desktop-portal."))

    @staticmethod
    def _x11_windows() -> list[tuple[int, str]]:
        return capture.x11_choices() if os.environ.get("DISPLAY") else []

    def _problem(self, text: str) -> None:
        self._choices.prepend(Adw.Banner(title=text, revealed=True, use_markup=False))
        self._page.announce(text, Gtk.AccessibleAnnouncementPriority.MEDIUM)

    def _portal(self, kind: int, name: str) -> None:
        self._drop()
        self._name, self._whole = name, kind == capture.MONITOR
        self._picture = capture.PortalPicture(kind, ready=self._preview, failed=self._refused, ended=self._ended)

    def _window(self, xid: int, title: str) -> None:
        self._drop()
        self._name, self._whole = title, False
        picture = capture.X11WindowPicture(xid, ended=self._ended)
        self._picture = picture
        if picture.possible:
            self._preview()
        else:
            self._refused("unavailable")

    def _screen(self, monitor: Gdk.Monitor, title: str) -> None:
        self._drop()
        self._name, self._whole = title, True
        self._picture = capture.X11ScreenPicture(monitor, ended=self._ended)
        self._preview()

    def _refused(self, reason: str) -> None:
        self._picture = None
        if reason != "cancelled" and self._open:
            self._problem(_("This could not be captured. Choose another window or screen."))

    # Looking at it first

    def _preview(self) -> None:
        if not self._open or self._picture is None:
            return
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        heading = Gtk.Label(label=self._name, xalign=0, wrap=True)
        heading.add_css_class("title-3")
        box.append(heading)
        self._image = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, height_request=240)
        self._image.add_css_class("brp-shared-screen")
        self._image.update_property([Gtk.AccessibleProperty.LABEL], [_("What the others would see")])
        box.append(self._image)
        if self._whole:
            box.append(note(_("Everything on it is seen, also messages and passwords that appear."), "brp-view-reveal-symbolic"))
        others = [member for member in self._view.members if member.joined and member.id != self._page.my_id]
        if self._view.presenter and self._view.presenter != self._page.my_id:
            name = next((member.name for member in others if member.id == self._view.presenter), "")
            # TRANSLATORS: only one person of a call shows a screen at a time.
            box.append(note(_("{name} is showing a screen now. Yours takes its place.").format(name=name)))
        checks: dict[str, Gtk.CheckButton] = {}
        if len(others) > 1:
            group = Adw.PreferencesGroup(title=_("Who may watch"))
            for member in others:
                check = Gtk.CheckButton(active=True, valign=Gtk.Align.CENTER)
                row = Adw.ActionRow(title=member.name, subtitle=member.device, use_markup=False, activatable_widget=check)
                row.add_prefix(check)
                group.add(row)
                checks[member.id] = check
            box.append(group)
        self._go = wrapping_button(_("Start showing"), halign=Gtk.Align.CENTER, sensitive=False)
        self._go.add_css_class("suggested-action")
        self._go.add_css_class("pill")
        self._go.connect("clicked", lambda _button: self._start(checks))
        for check in checks.values():
            check.connect("toggled", lambda _check: self._go.set_sensitive(self._image.get_paintable() is not None and any(each.get_active() for each in checks.values())))
        box.append(self._go)
        self._navigation.push(self._page_of(_("Look first"), box))
        self._page.waiting_for_preview = self._arrived
        self._page.players.open_screen(self._picture.make)

    def _arrived(self, sink: Any) -> None:
        if self._open and sink is not None:
            self._image.set_paintable(sink.get_property("paintable"))
            self._go.set_sensitive(True)
            self._go.grab_focus()

    def _start(self, checks: dict[str, Gtk.CheckButton]) -> None:
        self._started = True
        chosen = [device for device, check in checks.items() if check.get_active()]
        self._page.presented_name = self._name
        self._page.present_to(chosen, of=len(checks))
        self.dialog.close()

    # Ending

    def _ended(self) -> None:
        """The window closed, the screen went away or the permission was taken back."""
        self._picture = None
        if self._started:
            self._page.picture_ended()
        else:
            self._page.players.stop_presenting()
            if self._open:
                self._navigation.pop()
                self._problem(_("Your screen is no longer shown: the window was closed or the permission ended."))

    @property
    def looking(self) -> bool:
        """Whether the person still looks at their choice, and nobody else does."""
        return self._open and not self._started

    def failed(self) -> None:
        """The choice gives no picture: back to the others."""
        self._navigation.pop()
        self._refused("failed")

    def _drop(self) -> None:
        """Give up the choice that was not started."""
        if self._picture is not None:
            self._page.players.stop_presenting()
            self._picture.close()
            self._picture = None

    def _closed(self) -> None:
        self._open = False
        self._page.waiting_for_preview = None
        if not self._started:
            self._drop()

    def release(self) -> None:
        """Presenting or the call is over: let go of the window or of the desktop's permission."""
        if self._open:
            close_now(self.dialog)
        picture, self._picture = self._picture, None
        if picture is not None:
            picture.close()
