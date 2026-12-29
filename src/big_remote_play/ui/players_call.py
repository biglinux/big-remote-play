"""The call on screen: who is in it, what they show, and the buttons that matter during a game."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk, Pango

from big_remote_play.players.calls import CallView
from big_remote_play.utils.i18n import _
from big_remote_play.utils.icons import create_icon_widget, set_icon

from .components import name_icon_button, note, weakly, wrapping_button
from .players_words import call_state

if TYPE_CHECKING:
    from .players_page import PlayersPage


def _action(icon: str, words: str, action: Callable[..., object], *classes: str) -> Gtk.Button:
    """A button of the call: its icon with the word under it, large enough to hit during a game."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    image = create_icon_widget(icon, size=20)
    label = Gtk.Label(label=words, wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=14)
    label.add_css_class("caption")
    box.append(image)
    box.append(label)
    button = Gtk.Button(child=box)
    button.brp_image, button.brp_label = image, label
    for name in ("brp-call-action", *classes):
        button.add_css_class(name)
    button.connect("clicked", action)
    return button


def _say(button: Gtk.Button, icon: str, words: str) -> None:
    set_icon(button.brp_image, icon)
    button.brp_label.set_label(words)


class _Person(Gtk.Box):
    """One person of the call. Speaking is said in words and with a ring, never with color alone."""

    __gtype_name__ = "BrpCallPerson"

    def __init__(self, name: str, remove: Callable[[], object]) -> None:
        super().__init__(spacing=8)
        self.add_css_class("brp-call-person")
        self.append(Adw.Avatar(size=28, text=name, show_initials=True))
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        title = Gtk.Label(label=name, xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=18)
        title.add_css_class("caption-heading")
        self._state = Gtk.Label(xalign=0, wrap=True, max_width_chars=36)
        self._state.add_css_class("caption")
        words.append(title)
        words.append(self._state)
        self.append(words)
        self._remove = Gtk.Button(icon_name="window-close-symbolic", valign=Gtk.Align.CENTER, visible=False)
        for style in ("flat", "circular"):
            self._remove.add_css_class(style)
        # TRANSLATORS: {name} is someone in the call.
        name_icon_button(self._remove, _("Remove {name} from the call").format(name=name))
        self._remove.connect("clicked", lambda _button: remove())
        self.append(self._remove)

    def show_state(self, text: str, speaking: bool, removable: bool) -> None:
        self._remove.set_visible(removable)
        if self._state.get_label() != text:
            self._state.set_label(text)
        if speaking:
            self.add_css_class("speaking")
        else:
            self.remove_css_class("speaking")


class PictureWindow(Adw.Window):
    """What someone shows, in a window of its own that can fill the screen while the call goes on."""

    __gtype_name__ = "BrpPictureWindow"

    def __init__(self, page: PlayersPage, title: str, paintable: Gdk.Paintable) -> None:
        super().__init__(title=title, default_width=960, default_height=600)
        self.add_css_class("brp-window")
        toolbar = Adw.ToolbarView(top_bar_style=Adw.ToolbarStyle.RAISED)
        header = Adw.HeaderBar()
        self.mute = Gtk.Button(icon_name="brp-audio-input-microphone-symbolic")
        self.mute.connect("clicked", weakly(page.toggle_mute))
        header.pack_start(self.mute)
        full = Gtk.Button(icon_name="brp-view-fullscreen-symbolic")
        name_icon_button(full, _("Fullscreen"))
        full.connect("clicked", weakly(self.toggle_fullscreen))
        header.pack_end(full)
        toolbar.add_top_bar(header)
        self.picture = Gtk.Picture(paintable=paintable, content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, vexpand=True, hexpand=True)
        self.picture.add_css_class("brp-shared-screen")
        self.picture.update_property([Gtk.AccessibleProperty.LABEL], [title])
        twice = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        reference = self.weak_ref()
        twice.connect("pressed", lambda _gesture, count, _x, _y: count == 2 and (alive := reference()) and alive.toggle_fullscreen())
        self.picture.add_controller(twice)
        toolbar.set_content(self.picture)
        self.set_content(toolbar)
        self.connect("notify::fullscreened", lambda window, _property: toolbar.set_reveal_top_bars(not window.is_fullscreen()))
        keys = Gtk.ShortcutController(scope=Gtk.ShortcutScope.MANAGED)
        for trigger, action in (("F11", "toggle"), ("Escape", "leave")):
            keys.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string(trigger), Gtk.CallbackAction.new(lambda window, _args, action=action: window._keyboard(action))))
        self.add_controller(keys)

    def _keyboard(self, action: str) -> bool:
        if action == "leave" and not self.is_fullscreen():
            self.close()
        else:
            self.toggle_fullscreen()
        return True

    def toggle_fullscreen(self) -> None:
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()


class CallPanel(Gtk.Box):
    """The call in the Players page, from the first ring to its end."""

    __gtype_name__ = "BrpCallPanel"

    def __init__(self, page: PlayersPage) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12, visible=False)
        self.add_css_class("brp-call-panel")
        self._page = page
        self._players = page.players
        self._view = CallView()
        self._speaking: frozenset[str] = frozenset()
        self._sinks: dict[tuple[str, str], Any] = {}
        self._people: dict[str, _Person] = {}
        self._window: PictureWindow | None = None
        self._talking = False

        self._title = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self._title.add_css_class("heading")
        self._state = Gtk.Label(xalign=0, wrap=True, accessible_role=Gtk.AccessibleRole.STATUS)
        self._state.add_css_class("dim-label")
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        words.append(self._title)
        words.append(self._state)
        self._more = Gtk.Button(icon_name="brp-preferences-symbolic", valign=Gtk.Align.CENTER)
        self._more.add_css_class("flat")
        name_icon_button(self._more, _("Sound of the call"))
        self._more.connect("clicked", weakly(page.show_call_settings))
        self._add = Gtk.Button(icon_name="brp-add-person-symbolic", valign=Gtk.Align.CENTER, visible=False)
        self._add.add_css_class("flat")
        name_icon_button(self._add, _("Call someone else in"))
        self._add.connect("clicked", weakly(page.show_add_to_call))
        head = Gtk.Box(spacing=8)
        for widget in (words, self._add, self._more):
            head.append(widget)
        self.append(head)

        self._crowd = Adw.WrapBox(child_spacing=8, line_spacing=8)
        self.append(self._crowd)

        self._shown = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, visible=False)
        self._shown_words = Gtk.Label(xalign=0, wrap=True)
        self._screen = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, height_request=220, visible=False)
        self._screen.add_css_class("brp-shared-screen")
        self._watch = wrapping_button("")
        self._watch.connect("clicked", weakly(self._toggle_watch))
        self._enlarge = wrapping_button(_("Enlarge"), visible=False)
        self._enlarge.connect("clicked", weakly(self.enlarge))
        buttons = Adw.WrapBox(child_spacing=8, line_spacing=8)
        buttons.append(self._watch)
        buttons.append(self._enlarge)
        for widget in (self._shown_words, self._screen, buttons):
            self._shown.append(widget)
        self.append(self._shown)

        self._cameras = Adw.WrapBox(child_spacing=8, line_spacing=8, visible=False)
        self.append(self._cameras)

        self._mine = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, visible=False)
        self._mine.add_css_class("brp-note")
        self._mine_words = Gtk.Label(xalign=0, wrap=True, accessible_role=Gtk.AccessibleRole.STATUS)
        self._mine.append(self._mine_words)
        self._audience = Adw.WrapBox(child_spacing=16, line_spacing=4)
        self._audience_heading = Gtk.Label(label=_("Who may watch"), xalign=0)
        self._audience_heading.add_css_class("caption-heading")
        self._mine.append(self._audience_heading)
        self._mine.append(self._audience)
        self._may_watch: dict[str, Gtk.CheckButton] = {}
        self.append(self._mine)

        self._twice = note(_("Share also sends this computer's microphone with the game, so your friend can hear you twice. Turn off Microphone in Share while you talk here."))
        self._twice.set_visible(False)
        self.append(self._twice)

        self._answer_row = Adw.WrapBox(child_spacing=8, line_spacing=8, visible=False)
        self._answer_row.append(_action("brp-call-symbolic", _("Answer"), weakly(page.answer_call, True), "suggested-action"))
        self._answer_row.append(_action("brp-audio-speakers-symbolic", _("Only listen"), weakly(page.answer_call, False)))
        self._answer_row.append(_action("brp-call-end-symbolic", _("Decline"), weakly(page.decline_call), "destructive-action"))
        self.append(self._answer_row)

        self._row = Adw.WrapBox(child_spacing=8, line_spacing=8)
        self._mute = _action("brp-audio-input-microphone-symbolic", _("Mute"), weakly(page.toggle_mute))
        self._talk = _action("brp-audio-input-microphone-symbolic", _("Hold to talk"), lambda _button: None)
        self._camera = _action("brp-camera-symbolic", _("Turn camera on"), weakly(page.toggle_camera))
        self._present = _action("brp-screen-capture-symbolic", _("Show my screen"), weakly(page.toggle_presenting))
        self._leave = _action("brp-call-end-symbolic", _("Leave call"), weakly(page.leave_call), "destructive-action")
        for button in (self._mute, self._talk, self._camera, self._present, self._leave):
            self._row.append(button)
        self.append(self._row)
        self._hold_to_talk()

    # Push to talk: open only while something is really held

    def _hold_to_talk(self) -> None:
        reference = self.weak_ref()

        def talk(on: bool) -> None:
            alive = reference()
            if alive is not None:
                alive._talk_now(on)

        press = Gtk.GestureClick(button=0, propagation_phase=Gtk.PropagationPhase.CAPTURE)
        press.connect("pressed", lambda *_args: talk(True))
        for signal in ("released", "unpaired-release", "cancel"):
            press.connect(signal, lambda *_args: talk(False))
        self._talk.add_controller(press)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)

        def pressed(_keys: object, key: int, _code: int, _state: object) -> bool:
            if key in (Gdk.KEY_space, Gdk.KEY_KP_Space):
                talk(True)
                return True
            return False

        keys.connect("key-pressed", pressed)
        keys.connect("key-released", lambda *_args: talk(False))
        self._talk.add_controller(keys)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda *_args: talk(False))
        self._talk.add_controller(focus)
        self._talk.connect("unmap", lambda _button: talk(False))

    def _talk_now(self, on: bool) -> None:
        if on != self._talking and (self._page.settings()["push_to_talk"] or not on):
            self._talking = on
            self._players.set_muted(not on)

    def window_left(self) -> None:
        """The keyboard went to another window: nobody holds anything here any more."""
        self._talk_now(False)

    # What the call looks like now

    def show_call(self, view: CallView, title: str, *, sending_microphone: bool) -> None:
        before, self._view = self._view, view
        self.set_visible(view.state != "idle")
        if not view.presenting:
            self._may_watch = {}
        if view.state == "idle":
            self._talking = False
            self._close_window()
            return
        active = view.state == "active"
        self._title.set_label(title)
        self._state.set_label(call_state(view))
        self._answer_row.set_visible(view.state == "ringing")
        self._row.set_visible(view.state != "ringing")
        self._more.set_visible(active)
        self._add.set_visible(active and self._page.can_add_to_call(view))
        push = self._page.settings()["push_to_talk"]
        self._mute.set_visible(active and not push)
        self._talk.set_visible(active and push)
        _say(self._mute, "brp-microphone-off-symbolic" if view.muted else "brp-audio-input-microphone-symbolic", _("Unmute") if view.muted else _("Mute"))
        _say(self._talk, "brp-microphone-off-symbolic" if view.muted else "brp-audio-input-microphone-symbolic", _("Hold to talk") if view.muted else _("They hear you"))
        self._camera.set_visible(active)
        _say(self._camera, "brp-camera-symbolic", _("Turn camera off") if view.camera else _("Turn camera on"))
        self._present.set_visible(active)
        _say(self._present, "brp-screen-capture-symbolic", _("Stop presenting") if view.presenting else _("Show my screen"))
        self._leave.brp_label.set_label(_("Leave call") if active else _("Cancel"))
        self._twice.set_visible(active and sending_microphone and not view.muted)
        self._show_people()
        self._show_screen(before)
        self._show_my_screen(before)
        if self._window is not None:
            name_icon_button(self._window.mute, _("Unmute") if view.muted else _("Mute"))
            self._window.mute.set_icon_name("brp-microphone-off-symbolic" if view.muted else "brp-audio-input-microphone-symbolic")

    def show_speaking(self, speaking: frozenset[str]) -> None:
        self._speaking = speaking
        self._show_people()

    def _show_people(self) -> None:
        me = self._page.my_id
        members = {member.id: member for member in self._view.members if self._view.state == "active"}
        for device in [device for device in self._people if device not in members]:
            self._crowd.remove(self._people.pop(device))
        for device, member in members.items():
            person = self._people.get(device)
            if person is None:
                person = self._people[device] = _Person(_("You") if device == me else member.name, partial(self._players.remove_from_call, device))
                self._crowd.append(person)
            speaking = ("" if device == me else device) in self._speaking and not member.muted
            if not member.joined:
                text = _("Ringing…")
            elif member.away or (device != me and member.link == "failed"):
                text = _("Connection lost. Trying again…")
            elif device != me and member.link == "unreachable":
                text = _("No direct connection. You both need to be on the same network or VPN.")
            elif device != me and member.link != "connected":
                text = _("Connecting…")
            elif member.muted:
                text = _("Muted")
            else:
                # TRANSLATORS: next to a person of the call: their voice is heard now, or their microphone is on but quiet.
                text = _("Speaking") if speaking else _("Microphone on")
            # With one other person, Leave call says it better.
            person.show_state(text, speaking, removable=self._view.host == me != device and len(members.keys() - {me}) > 1)

    def _name(self, device: str) -> str:
        return next((member.name for member in self._view.members if member.id == device), "")

    def _show_screen(self, before: CallView) -> None:
        """What someone else shows."""
        view = self._view
        presenter = view.presenter if view.presenter and not view.presenting else ""
        self._shown.set_visible(bool(presenter))
        if not presenter:
            self._close_window()
            return
        name = self._name(presenter)
        # TRANSLATORS: {name} is the person of the call who shows a window or a whole screen.
        words = _("{name} is showing their screen").format(name=name)
        self._shown_words.set_label(words)
        self._watch.get_child().set_label(_("Stop watching") if view.watching else _("Watch"))
        if before.presenter != presenter:
            self._shown_words.announce(words, Gtk.AccessibleAnnouncementPriority.MEDIUM)
        sink = self._sinks.get((presenter, "screen"))
        paintable = sink.get_property("paintable") if sink is not None and view.watching else None
        self._screen.set_paintable(paintable)
        self._screen.update_property([Gtk.AccessibleProperty.LABEL], [words])
        self._screen.set_visible(paintable is not None)
        self._enlarge.set_visible(paintable is not None)
        if self._window is not None:
            if paintable is None:
                self._close_window()
            else:
                self._window.picture.set_paintable(paintable)

    def _show_my_screen(self, before: CallView) -> None:
        """Who can see this person's screen: said again whenever someone new starts watching."""
        view = self._view
        self._mine.set_visible(view.presenting)
        if not view.presenting:
            return
        names = [self._name(device) for device in view.viewers]
        # TRANSLATORS: {what} is the window or screen this person shows, {names} who is watching it.
        text = _("You are showing: {what}. Watching now: {names}.").format(what=self._page.presented_name, names=", ".join(names) if names else _("nobody"))
        self._mine_words.set_label(text)
        if set(view.viewers) - set(before.viewers):
            self._mine_words.announce(text, Gtk.AccessibleAnnouncementPriority.MEDIUM)
        self._show_audience()

    def _show_audience(self) -> None:
        others = {member.id: member.name for member in self._view.members if member.joined and member.id != self._page.my_id}
        for widget in (self._audience_heading, self._audience):
            widget.set_visible(len(others) > 1)
        if others.keys() == self._may_watch.keys():
            return
        self._audience.remove_all()
        chosen = self._page.presented_to
        self._may_watch = {device: Gtk.CheckButton(label=name, active=chosen is None or device in chosen) for device, name in others.items()}
        for check in self._may_watch.values():
            check.connect("toggled", weakly(self._choose_audience))
            self._audience.append(check)

    def _choose_audience(self) -> None:
        self._page.present_to([device for device, check in self._may_watch.items() if check.get_active()], of=len(self._may_watch))

    # Pictures

    def set_picture(self, device: str, kind: str, sink: Any) -> None:
        if sink is None:
            self._sinks.pop((device, kind), None)
        else:
            self._sinks[device, kind] = sink
        if kind == "screen":
            if device:
                self._show_screen(self._view)
            return
        child = self._cameras.get_first_child()
        while child is not None:
            following = child.get_next_sibling()
            if getattr(child, "brp_device", None) == device:
                self._cameras.remove(child)
            child = following
        if sink is not None:
            name = self._name(device) if device else _("You")
            picture = Gtk.Picture(paintable=sink.get_property("paintable"), content_fit=Gtk.ContentFit.COVER, width_request=200, height_request=150)
            picture.add_css_class("brp-camera")
            # TRANSLATORS: accessible name of the picture of a camera.
            picture.update_property([Gtk.AccessibleProperty.LABEL], [_("Camera of {name}").format(name=name)])
            picture.brp_device = device
            self._cameras.append(picture)
        self._cameras.set_visible(self._cameras.get_first_child() is not None)

    def preview(self) -> Any:
        """The sink of this person's own screen, before and while it is shown."""
        return self._sinks.get(("", "screen"))

    def _toggle_watch(self) -> None:
        self._players.watch(not self._view.watching)

    def enlarge(self) -> None:
        paintable = self._screen.get_paintable()
        if paintable is None:
            return
        if self._window is None:
            self._window = PictureWindow(self._page, self._shown_words.get_label(), paintable)
            reference = self.weak_ref()

            def closed(_window: Gtk.Window) -> bool:
                alive = reference()
                if alive is not None:
                    alive._window = None
                return False

            self._window.connect("close-request", closed)
            name_icon_button(self._window.mute, _("Unmute") if self._view.muted else _("Mute"))
        self._window.present()

    def _close_window(self) -> None:
        if self._window is not None:
            self._window.close()
            self._window = None


class CallBar(Adw.WrapBox):
    """The call on every other page: who it is with, the microphone, and the way back."""

    __gtype_name__ = "BrpCallBar"

    def __init__(self, page: PlayersPage, open_call: Callable[[], object]) -> None:
        super().__init__(child_spacing=8, line_spacing=6, justify=Adw.JustifyMode.FILL, visible=False)
        self.add_css_class("brp-call-bar")
        self._words = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self._mute = Gtk.Button()
        self._mute.connect("clicked", weakly(page.toggle_mute))
        self._stop = Gtk.Button(label=_("Stop presenting"))
        self._stop.connect("clicked", weakly(page.stop_presenting))
        back = Gtk.Button(label=_("Open call"))
        back.connect("clicked", lambda _button: open_call())
        leave = Gtk.Button(icon_name="brp-call-end-symbolic")
        name_icon_button(leave, _("Leave call"))
        leave.add_css_class("destructive-action")
        leave.connect("clicked", weakly(page.leave_call))
        buttons = Gtk.Box(spacing=8)
        for button in (self._mute, self._stop, back, leave):
            buttons.append(button)
        self.append(self._words)
        self.append(buttons)
        self._leave = leave

    def show_call(self, view: CallView, title: str, *, on_page: bool) -> None:
        self.set_visible(view.state != "idle" and not on_page)
        self._words.set_label(f"{title} · {call_state(view)}")
        self._mute.set_visible(view.state == "active")
        self._mute.set_icon_name("brp-microphone-off-symbolic" if view.muted else "brp-audio-input-microphone-symbolic")
        name_icon_button(self._mute, _("Unmute") if view.muted else _("Mute"))
        self._stop.set_visible(view.presenting)
        self._leave.set_visible(view.state != "ringing")
