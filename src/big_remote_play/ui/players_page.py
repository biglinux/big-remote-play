"""Players: the people this person plays with, what they write, and the call with them."""

from __future__ import annotations

import logging
import platform
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from big_remote_play import paths
from big_remote_play.host import firewall_check
from big_remote_play.players import protocol, session
from big_remote_play.players.calls import CallView
from big_remote_play.players.link import PORTS_TRIED, PairRequest
from big_remote_play.players.session import Overview, Players, PlayerView, Profile
from big_remote_play.players.store import ChatMessage, Group
from big_remote_play.utils.audio import AudioManager
from big_remote_play.utils.config import Config
from big_remote_play.utils.i18n import _, ngettext
from big_remote_play.utils.secret_store import retry_keyring

from . import players_dialogs as dialogs
from .components import close_now, name_icon_button, preferences_dialog, show_split_content, weakly
from .network_common import Worker, confirm
from .players_call import CallBar, CallPanel
from .players_conversation import Conversation
from .players_present import PresentDialog
from .players_words import call_ended, call_state, conversation_name, message_state, presence, same_name, source_problem

_log = logging.getLogger("big-remoteplay")

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "name": "",
    "discoverable": True,
    "keep_days": 0,
    "previews": False,
    "quiet_in_game": True,
    "microphone": "",
    "speaker": "",
    "volume": 1.0,
    "push_to_talk": False,
}
_CALL_NOTICE = "players-call"
_ATTENTION_NOTICE = "players-request"
_PORTS = range(protocol.DEFAULT_PORT, protocol.DEFAULT_PORT + PORTS_TRIED)


class PlayersPage(Adw.Bin, session.Window):
    """Owns the players' session. It listens on the network only after the person turned it on here."""

    __gtype_name__ = "BrpPlayersPage"

    def __init__(self, config: Config, *, open_page: Callable[[], object], sending_microphone: Callable[[], bool], folder: Path | None = None, make_players: Callable[..., Players] = Players) -> None:
        super().__init__()
        self._config = config
        self._open_page = open_page
        self._sending_microphone = sending_microphone
        self._worker = Worker()
        self._firewall_worker = Worker()
        self._firewall_seen: tuple[int, tuple[str, ...]] = (0, ())  # the port and addresses it was asked about
        self._firewall_blocks = False
        self._overview = Overview()
        self._call = CallView()
        self._conversations: dict[str, Conversation] = {}
        self._current = ""
        self._requests: dict[str, Adw.AlertDialog] = {}
        self._incoming: Adw.AlertDialog | None = None
        self._present: PresentDialog | None = None
        self._cameras: list[tuple[str, Callable[[], Any]]] | None = None
        self._playing = False
        self._volume_timer = 0
        self._closed = False
        self._notified: set[str] = set()  # notifications that wait to be seen
        self._listeners: list[Callable[[], object]] = []
        self.presented_name = ""
        self.presented_to: frozenset[str] | None = None  # None: everyone in the call, also who joins later
        self.waiting_for_preview: Callable[[Any], object] | None = None
        self.players = make_players(folder or paths.CONFIG_DIR / "players", self, self._on_this_thread, profile=self._profile)
        self.call_bar = CallBar(self, open_page)
        self._stack = Gtk.Stack(vhomogeneous=False, hhomogeneous=False)
        self._stack.add_named(self._welcome(), "off")
        spinner = Adw.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, width_request=48, height_request=48)
        spinner.update_property([Gtk.AccessibleProperty.LABEL], [_("Starting…")])
        self._stack.add_named(spinner, "starting")
        failed = Adw.StatusPage(icon_name="brp-players-symbolic", title=_("Players could not start"))
        again = Gtk.Button(label=_("Try again"), halign=Gtk.Align.CENTER)
        again.add_css_class("pill")
        again.connect("clicked", weakly(self._try_again))
        self._start_over = Gtk.Button(label=_("Start over"), halign=Gtk.Align.CENTER)
        self._start_over.add_css_class("pill")
        self._start_over.connect("clicked", weakly(self._ask_start_over))
        choices = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        choices.append(again)
        choices.append(self._start_over)
        failed.set_child(choices)
        self._failed = failed
        self._stack.add_named(failed, "failed")
        self._stack.add_named(self._main(), "on")
        self.set_child(self._stack)
        self._stop_following_keys: Callable[[], object] = lambda: None
        self.connect("notify::root", lambda page, _property: page._follow_keys())
        self._network_timer = 0
        network = Gio.NetworkMonitor.get_default()
        handler = network.connect("network-changed", weakly(self._network_changed))
        self._stop_following_network = lambda: network.disconnect(handler)

    @staticmethod
    def _on_this_thread(function: Callable[..., object], *arguments: Any) -> None:
        def run() -> bool:
            function(*arguments)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(run, priority=GLib.PRIORITY_DEFAULT)

    # Settings

    def settings(self) -> dict[str, Any]:
        saved = self._config.get("players", {})
        known = {key: value for key, value in saved.items() if key in DEFAULTS and type(value) is type(DEFAULTS[key])} if isinstance(saved, dict) else {}
        return {**DEFAULTS, **known}

    def save_setting(self, key: str, value: Any) -> None:
        if key == "volume":
            # A slider moves in many steps: heard at once, saved when it rests.
            self.players.set_devices(self.settings()["microphone"], self.settings()["speaker"], value)
            if self._volume_timer:
                GLib.source_remove(self._volume_timer)
            self._volume_timer = GLib.timeout_add(500, self._save_volume, value)
            return
        self._config.set("players", {**self.settings(), key: value})
        if key in ("name", "discoverable"):
            self.players.profile_changed()
        elif key in ("microphone", "speaker"):
            self._use_devices()
        elif key == "push_to_talk" and self._call.state == "active":
            if value:
                self.players.set_muted(True)  # turned off, the microphone waits for the person to open it
            self._show_call()

    def _save_volume(self, value: float) -> bool:
        self._volume_timer = 0
        self._config.set("players", {**self.settings(), "volume": value})
        return GLib.SOURCE_REMOVE

    def _use_devices(self) -> None:
        settings = self.settings()
        self.players.set_devices(settings["microphone"], settings["speaker"], settings["volume"])

    def _profile(self) -> Profile:
        settings = self.settings()
        real = GLib.get_real_name()
        # "Unknown" is GLib's word for an account without a full name.
        name = protocol.clean_name(settings["name"]) or protocol.clean_name("" if real == "Unknown" else real) or GLib.get_user_name()
        return Profile(name[: protocol.MAX_NAME], protocol.clean_name(platform.node())[: protocol.MAX_NAME], settings["keep_days"], settings["discoverable"])

    def read_sound_devices(self, answer: Callable[[dict[str, list[tuple[str, str]]] | None], object]) -> None:
        def read() -> dict[str, list[tuple[str, str]]] | None:
            graph = AudioManager().snapshot(streams=False)
            if graph is None:
                return None
            return {
                "microphone": [(source.name, source.description or source.name) for source in graph.sources if not source.is_monitor],
                "speaker": [(output.name, output.description or output.name) for output in graph.outputs if output.is_real],
            }

        self._worker.submit(read, answer, failed=lambda _error: answer(None))

    # Turning on and off

    def start_if_enabled(self) -> None:
        if self.settings()["enabled"]:
            self.turn_on()

    def turn_on(self) -> None:
        name = self._name.get_text().strip() if self._stack.get_visible_child_name() == "off" else ""
        saved = self.settings()
        self._config.set("players", {**saved, "enabled": True, "name": name or saved["name"]})
        if not self.players.running:
            self._stack.set_visible_child_name("starting")
            self.players.start()

    def _try_again(self) -> None:
        retry_keyring()
        self.turn_on()

    def _ask_start_over(self) -> None:
        dialogs.confirm(
            self,
            _("Start over?"),
            _("This computer will be new to your friends: they need an invitation again, and your groups end. Your messages stay here."),
            _("Start over"),
            self.players.start_over,
        )

    def turn_off(self) -> None:
        self._config.set("players", {**self.settings(), "enabled": False})
        self.players.stop()

    def cleanup(self) -> None:
        """Say goodbye to the others before the program ends."""
        if self._closed:
            return
        self._closed = True
        self._worker.close()
        self._firewall_worker.close()
        if self._volume_timer:
            GLib.source_remove(self._volume_timer)
            self._volume_timer = 0
        if self._network_timer:
            GLib.source_remove(self._network_timer)
            self._network_timer = 0
        self._stop_following_network()
        self._withdraw(_CALL_NOTICE)
        for key in list(self._notified):
            self._notice_seen(key)
        self._let_go_of_screen()
        thread = self.players.stop()
        # The pictures of a call belong to this thread's main loop: it goes on, and stays here, until they ended.
        context, until = GLib.MainContext.default(), time.monotonic() + 3
        held = context.acquire()
        while thread is not None and thread.is_alive() and time.monotonic() < until:
            if not context.iteration(False):
                time.sleep(0.005)
        if held:
            context.release()

    def _network_changed(self) -> None:
        """One change arrives as many signals; what counts is where it settles."""
        if self._network_timer:
            GLib.source_remove(self._network_timer)

        def settled() -> bool:
            self._network_timer = 0
            self.players.network_changed()
            return GLib.SOURCE_REMOVE

        self._network_timer = GLib.timeout_add_seconds(2, settled)

    def add_listener(self, changed: Callable[[], object]) -> None:
        """``changed`` runs when the unread count or the call changes."""
        self._listeners.append(changed)

    @property
    def unread(self) -> int:
        return sum(count for conversation, count in self._overview.unread.items() if conversation not in self._overview.quiet)

    @property
    def in_call(self) -> bool:
        return self._call.state == "active"

    @property
    def my_id(self) -> str:
        return self._overview.my_id

    # Widgets

    def _welcome(self) -> Gtk.Widget:
        page = Adw.StatusPage(
            icon_name="brp-players-symbolic",
            title=_("Talk with the people you play with"),
            description=_("Write, call and show each other a window or a screen, also without a game. Only people you invite can reach you, and nobody controls your computer from here."),
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, halign=Gtk.Align.CENTER)
        group = Adw.PreferencesGroup(width_request=300)
        self._name = Adw.EntryRow(title=_("Your name for other players"), text=self._profile().name, max_length=protocol.MAX_NAME)
        self._name.connect("entry-activated", weakly(self.turn_on))
        group.add(self._name)
        box.append(group)
        on = Gtk.Button(label=_("Turn on"), halign=Gtk.Align.CENTER)
        on.add_css_class("suggested-action")
        on.add_css_class("pill")
        on.connect("clicked", weakly(self.turn_on))
        box.append(on)
        words = Gtk.Label(
            label=_("While Big Remote Play is open, it then waits for your players on your own networks. No server and no account are used."),
            wrap=True,
            justify=Gtk.Justification.CENTER,
            max_width_chars=52,
        )
        words.add_css_class("dim-label")
        words.add_css_class("caption")
        box.append(words)
        page.set_child(box)
        return page

    def _main(self) -> Gtk.Widget:
        self._notice = Adw.Banner(use_markup=False)
        self._notice.connect("button-clicked", weakly(self._ask_firewall))
        self._told = Adw.Banner(use_markup=False, button_label=_("Close"))
        self._told.connect("button-clicked", lambda banner: banner.set_revealed(False))
        self._told_no_room = ""  # the conversation that notice is about
        self.panel = CallPanel(self)

        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self._list.add_css_class("navigation-sidebar")
        self._list.update_property([Gtk.AccessibleProperty.LABEL], [_("Conversations")])
        self._list.connect("row-activated", self._row_activated)
        self._rows: dict[str, _ConversationRow] = {}
        invite = Gtk.Button(label=_("Invite someone"), hexpand=True)
        invite.add_css_class("suggested-action")
        invite.connect("clicked", lambda _button: dialogs.InviteDialog(self))
        menu = Gio.Menu()
        for label, action in ((_("Use an invitation"), "use-invitation"), (_("New group"), "new-group"), (_("Players settings"), "settings")):
            menu.append(label, f"players.{action}")
        more = Gtk.MenuButton(icon_name="brp-open-menu-symbolic", menu_model=menu)
        more.set_tooltip_text(_("More options"))
        more.update_property([Gtk.AccessibleProperty.LABEL], [_("More options")])
        actions = Gio.SimpleActionGroup()
        for name, work in (
            ("use-invitation", self.use_invitation),
            ("new-group", self._new_group),
            ("settings", self._show_settings),
            ("details", self._show_details),
            ("quiet", self._toggle_quiet),
            ("clear", self._ask_clear),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", weakly(work))
            actions.add_action(action)
        self.insert_action_group("players", actions)
        self._actions = actions
        top = Gtk.Box(spacing=8, margin_top=12, margin_bottom=6, margin_start=12, margin_end=12)
        top.append(invite)
        top.append(more)
        self._nobody = Gtk.Label(
            label=_("Nobody is here yet. Invite someone, or use the invitation you received."), wrap=True, justify=Gtk.Justification.CENTER, margin_top=24, margin_start=16, margin_end=16
        )
        self._nobody.add_css_class("dim-label")
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        side.append(top)
        side.append(self._nobody)
        side.append(Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, child=self._list))

        self._back = Gtk.Button(icon_name="go-previous-symbolic", visible=False)
        self._back.add_css_class("flat")
        name_icon_button(self._back, _("Back"), _("Back to the conversations"))
        self._title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self._title.add_css_class("heading")
        self._subtitle = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self._subtitle.add_css_class("caption")
        self._subtitle.add_css_class("dim-label")
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True)
        words.append(self._title)
        words.append(self._subtitle)
        self._voice = Gtk.Button(icon_name="brp-call-symbolic")
        name_icon_button(self._voice, _("Call"))
        self._voice.connect("clicked", weakly(self._start_call, False))
        self._video = Gtk.Button(icon_name="brp-camera-symbolic")
        name_icon_button(self._video, _("Call with camera"))
        self._video.connect("clicked", weakly(self._start_call, True))
        self._menu = Gio.Menu()
        self._menu_quiet: bool | None = None
        self._menu_button = Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=self._menu)
        self._menu_button.set_tooltip_text(_("More options"))
        self._menu_button.update_property([Gtk.AccessibleProperty.LABEL], [_("More options")])
        self._head = Gtk.Box(spacing=8, margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        for widget in (self._back, words, self._voice, self._video, self._menu_button):
            if widget is not words:
                widget.add_css_class("flat")
                widget.set_valign(Gtk.Align.CENTER)
            self._head.append(widget)
        self._answer_group = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER, visible=False, margin_bottom=12)
        for label, accept in ((_("Reject"), False), (_("Join the group"), True)):
            button = Gtk.Button(label=label)
            if accept:
                button.add_css_class("suggested-action")
            button.connect("clicked", weakly(self._answer_invitation, accept))
            self._answer_group.append(button)
        self._messages = Gtk.Stack(vexpand=True)
        empty = Adw.StatusPage(icon_name="brp-players-symbolic", title=_("Choose a conversation"))
        empty.add_css_class("compact")
        self._messages.add_named(empty, "")
        talk = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for widget in (self._head, self._messages, self._answer_group):
            talk.append(widget)
        self._head.set_visible(False)

        self._split = Adw.NavigationSplitView(min_sidebar_width=220, max_sidebar_width=300, sidebar_width_fraction=0.34, vexpand=True)
        self._split.set_sidebar(Adw.NavigationPage.new(side, _("Conversations")))
        self._split.set_content(Adw.NavigationPage.new(talk, _("Messages")))
        self._split.connect("notify::show-content", weakly(self._seen_now))
        self._back.connect("clicked", lambda _button: self._split.set_show_content(False))
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for widget in (self._notice, self._told, self.panel, self._split):
            column.append(widget)
        wide = Adw.BreakpointBin(child=column, width_request=300, height_request=200)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 640sp"))
        narrow.add_setter(self._split, "collapsed", True)
        narrow.add_setter(self._back, "visible", True)
        wide.add_breakpoint(narrow)
        return wide

    # What the session tells (session.Window)

    def overview_changed(self, overview: Overview) -> None:
        began = overview.state == session.ON != self._overview.state
        self._overview = overview
        if began:
            self._use_devices()
            self.players.set_playing(self._playing)
        self._stack.set_visible_child_name({session.ON: "on", session.STARTING: "starting", session.FAILED: "failed"}.get(overview.state, "off"))
        if overview.state == session.FAILED:
            locked = _("Your password keyring did not open. If a window asks for its password, answer it, then try again.")
            missing = _("Your friends know this computer by a key that is not in this keyring. Open the desktop session where you turned Players on, or start over.")
            self._failed.set_description(GLib.markup_escape_text({session.KEYRING: locked, session.KEY_MISSING: missing}.get(overview.error, overview.error)))
            self._start_over.set_visible(overview.error == session.KEY_MISSING)
        if overview.state != session.ON:
            self._clear_conversations()
        else:
            self._show_list()
            self._check_firewall()
            self._show_notice()
            self._show_head()
        for changed in self._listeners:
            changed()

    def conversation_changed(self, conversation: str) -> None:
        widget = self._conversations.get(conversation)
        if widget is not None:
            widget.refresh()
        self._seen_now()

    def message_arrived(self, message: ChatMessage) -> None:
        conversation = message.conversation
        if self._looking_at(conversation) or conversation in self._overview.quiet or (self._playing and self.settings()["quiet_in_game"]):
            return
        notice = Gio.Notification.new(message.author_name)
        # Nobody else at this screen reads the message unless the person asked for that.
        notice.set_body(message.text[:200] if self.settings()["previews"] else _("New message"))
        notice.set_default_action_and_target("app.players-open", GLib.Variant("s", conversation))
        notice.set_category("im.received")
        self._notify(f"players-{conversation}", notice)
        self._notified.add(f"players-{conversation}")

    def storage_failed(self) -> None:
        self._tell(_("The conversations could not be read or saved. Check the free disk space."))

    def no_room(self, conversation: str) -> None:
        # TRANSLATORS: {name} is a person or a group that has been away for a long time. Shown after a message could not be sent.
        self._tell(_("Not sent: too many messages already wait for {name}. Try again after some are delivered.").format(name=conversation_name(self._overview, conversation)))
        self._told_no_room = conversation

    def _no_room_over(self, conversation: str) -> None:
        if self._told_no_room == conversation:
            self._told.set_revealed(False)

    def pair_asked(self, request: PairRequest, code: str) -> None:
        dialog = dialogs.pair_request_dialog(request.name, request.device, code, lambda accept: self.players.answer_pair(request.id, accept))
        self._requests[request.id] = dialog
        self._open_page()
        dialog.present(self)
        self._attention(_("{name} wants to connect").format(name=request.name))

    def pair_gone(self, device: str) -> None:
        dialog = self._requests.pop(device, None)
        if dialog is not None:
            close_now(dialog)

    def call_changed(self, view: CallView) -> None:
        before, self._call = self._call, view
        if view.state == "ringing" and before.state != "ringing":
            self._ring(view)
        elif view.state != "ringing" and self._incoming is not None:
            close_now(self._incoming)
            self._incoming = None
        if view.state == "active" and view.video and before.state == "calling":
            self.toggle_camera()  # who called with the camera chose it; who answers turns on their own
        if before.state == "idle":
            self._told.set_revealed(False)  # about the call before
        elif view.state == "idle" and before.state == "ringing" and view.ended in ("missed", "cancelled"):
            # TRANSLATORS: {name} is the person who called, or a group.
            missed = _("Missed call from {name}").format(name=before.with_name)
            self._tell(missed)
            self._attention(missed)
        elif view.state == "idle" and call_ended(view.ended):
            self._tell(call_ended(view.ended))
        if view.state == "idle" or (before.presenting and not view.presenting):
            self._let_go_of_screen()
        self._show_call()
        self._show_head()
        for changed in self._listeners:
            changed()

    def speaking_changed(self, speaking: frozenset[str]) -> None:
        self.panel.show_speaking(speaking)

    def picture_changed(self, device: str, kind: str, sink: Any) -> None:
        self.panel.set_picture(device, kind, sink)
        if not device and kind == "screen" and self.waiting_for_preview is not None:
            self.waiting_for_preview(sink)

    def source_ended(self, kind: str, reason: str) -> None:
        if kind == "screen" and reason != "call-over" and self._present is not None and self._present.looking:
            self._present.failed()
            return
        text = source_problem(kind, reason)
        if text:
            self._tell(text)

    # The list

    def _show_list(self) -> None:
        overview = self._overview
        entries: list[tuple[str, PlayerView | Group]] = [(view.player.id, view) for view in overview.players]
        entries += [(group.id, group) for group in overview.groups]
        # The latest conversation first; people never written to in the order of their names.
        entries.sort(key=lambda entry: (-(overview.last[entry[0]].stored if entry[0] in overview.last else 0), conversation_name(overview, entry[0]).casefold()))
        self._nobody.set_visible(not entries)
        for conversation in [each for each in self._rows if each not in dict(entries)]:
            self._list.remove(self._rows.pop(conversation))
            self._forget(conversation)
        for index, (conversation, about) in enumerate(entries):
            row = self._rows.get(conversation)
            if row is None:
                row = self._rows[conversation] = _ConversationRow(conversation)
                self._list.insert(row, index)
            elif row.get_index() != index:
                focused = row.is_focus()  # has_focus() is false while another window is in front
                self._list.remove(row)
                self._list.insert(row, index)
                if focused:
                    row.grab_focus()
            row.describe(about, overview)
        self._actions.lookup_action("new-group").set_enabled(any(not view.player.blocked for view in overview.players))
        if self._current in self._rows:
            self._list.select_row(self._rows[self._current])

    def _show_notice(self) -> None:
        overview = self._overview
        if overview.missing:
            text = _("Calls need programs that are not installed: {packages}. Messages work without them.").format(packages=", ".join(overview.missing))
        elif not overview.addresses:
            text = _("This computer is not on a network that others can reach. Messages are sent when it is.")
        elif self._firewall_blocks:
            text = _("The firewall of this computer blocks other players: your invitations will not work.")
        else:
            text = ""
        self._notice.set_title(text)
        self._notice.set_button_label(_("Allow in firewall") if text and self._firewall_blocks and overview.addresses and not overview.missing else None)
        self._notice.set_revealed(bool(text))

    def _check_firewall(self, *, again: bool = False) -> None:
        now = (self._overview.port, self._overview.addresses)
        if now == self._firewall_seen and not again:
            return
        self._firewall_seen = now

        def show(report: firewall_check.FirewallReport | None) -> None:
            self._firewall_blocks = report is not None and report.blocks
            self._show_notice()

        self._firewall_blocks = False
        # Any other port was taken only for this time: a rule for it would help nobody.
        if now[0] in _PORTS:
            self._firewall_worker.submit(lambda: firewall_check.check_ports([(now[0], "tcp")]), show, failed=lambda _error: show(None), keep_previous=True)

    def _ask_firewall(self) -> None:
        port = self._overview.port
        body = _(
            "The firewall will allow incoming TCP {port}, where the players you invited reach this computer. The rule normally stays after a restart and applies to every network interface. Anyone you did not invite is still refused."
        ).format(port=port)
        confirm(self, _("Allow players through the firewall?"), body, _("Allow"), lambda: self._allow_in_firewall(port), destructive=False)

    def _allow_in_firewall(self, port: int) -> None:
        def done(result: tuple[bool, str]) -> None:
            worked, said = result
            if not worked:
                self._tell(said.strip() or _("Execution failed or cancelled."))
            elif "BRP_DATA UNTIL_RESTART=1" in said:
                self._tell(_("These rules last until this computer restarts."))
            self._check_firewall(again=True)

        self._firewall_worker.submit(lambda: firewall_check.allow("--players", str(port)), done, failed=lambda error: self._tell(str(error)))

    def _forget(self, conversation: str) -> None:
        widget = self._conversations.pop(conversation, None)
        if widget is not None:
            self._messages.remove(widget)
        if self._current == conversation:
            self._current = ""
            self._messages.set_visible_child_name("")
            self._head.set_visible(False)
            self._answer_group.set_visible(False)
            self._split.set_show_content(False)

    def _clear_conversations(self) -> None:
        for conversation in list(self._rows):
            self._list.remove(self._rows.pop(conversation))
            self._forget(conversation)
        for device in list(self._requests):
            self.pair_gone(device)

    def _row_activated(self, _list: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        if isinstance(row, _ConversationRow):
            self.open_conversation(row.conversation)

    def open_conversation(self, conversation: str) -> None:
        self._open_page()
        if self._overview.player(conversation) is None and self._overview.group(conversation) is None:
            return
        widget = self._conversations.get(conversation)
        if widget is None:
            widget = self._conversations[conversation] = Conversation(self.players, conversation, weakly(self._no_room_over, conversation))
            self._messages.add_named(widget, conversation)
        self._current = conversation
        self._messages.set_visible_child(widget)
        self._head.set_visible(True)
        self._show_head()
        if conversation in self._rows:
            self._list.select_row(self._rows[conversation])
        show_split_content(self._split)
        self._seen_now()
        widget.focus_entry()

    def _follow_keys(self) -> None:
        """Listen at the window: a button that turns insensitive when pressed leaves the keyboard to it."""
        self._stop_following_keys()
        self._stop_following_keys = lambda: None
        window = self.get_root()
        if window is None:
            return
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        reference = self.weak_ref()
        keys.connect("key-pressed", lambda keys, key, _code, state: bool((alive := reference()) and alive._typed(keys, key, state)))
        window.add_controller(keys)
        held = window.weak_ref()
        self._stop_following_keys = lambda: (alive := held()) and alive.remove_controller(keys)

    def _typed(self, keys: Gtk.EventControllerKey, key: int, state: Gdk.ModifierType) -> bool:
        window, widget = self.get_root(), self._conversations.get(self._current)
        focused = window.get_focus()
        here = window.get_visible_dialog() is None if focused is None else focused.is_ancestor(self)
        return here and widget is not None and widget.take_typing(keys, key, state)

    def _show_head(self) -> None:
        overview, conversation = self._overview, self._current
        view, group = overview.player(conversation), overview.group(conversation)
        if view is None and group is None:
            return
        self._title.set_label(conversation_name(overview, conversation))
        invited = group is not None and group.state == "invited"
        self._answer_group.set_visible(invited)
        if view is not None:
            self._subtitle.set_label(" · ".join(part for part in (view.player.device, presence(view)) if part))
            closed = _("This player is blocked. Nothing can be sent or received.") if view.player.blocked else ""
            can_call = view.online and not view.player.blocked and "voice" in view.abilities
        else:
            assert group is not None
            self._subtitle.set_label(ngettext("{count} person", "{count} people", len(group.members)).format(count=len(group.members)) if group.members else "")
            closed = {
                "invited": _("{name} invited you to this group.").format(name=conversation_name(overview, group.owner)),
                "joining": _("Waiting for the person who keeps the group."),
                "ended": _("You are no longer in this group. Its messages stay here until you clear them."),
            }.get(group.state, "")
            keeper = overview.player(group.owner)
            if keeper is not None and keeper.player.blocked:
                closed = _("You blocked {name}, who keeps this group. Nothing can be sent or received.").format(name=keeper.player.name)
            can_call = group.state == "joined" and (group.owner == overview.my_id or (keeper is not None and keeper.online))
        ready = "voice" in overview.abilities and can_call and self._call.state == "idle"
        for button in (self._voice, self._video):
            button.set_sensitive(ready)
        quiet = conversation in overview.quiet
        if quiet != self._menu_quiet:  # filling it again would close the menu the person has open
            self._menu_quiet = quiet
            self._menu.remove_all()
            self._menu.append(_("Details"), "players.details")
            self._menu.append(_("Turn notifications on") if quiet else _("Mute notifications"), "players.quiet")
            self._menu.append(_("Clear messages…"), "players.clear")
        widget = self._conversations.get(conversation)
        if widget is not None:
            widget.show_state(group=group is not None, closed=closed)

    def _looking_at(self, conversation: str) -> bool:
        root = self.get_root()
        shown = self._split.get_show_content() or not self._split.get_collapsed()
        return conversation == self._current and shown and self.get_mapped() and isinstance(root, Gtk.Window) and root.is_active()

    def _seen_now(self) -> None:
        if self._current and self._looking_at(self._current):
            self.players.mark_seen(self._current)
            self._notice_seen(f"players-{self._current}")

    def _notice_seen(self, key: str) -> None:
        if key in self._notified:
            self._notified.discard(key)
            self._withdraw(key)

    def window_active_changed(self, active: bool) -> None:
        if active:
            self._notice_seen(_ATTENTION_NOTICE)
            self._seen_now()
        else:
            self.panel.window_left()

    # The menus

    def use_invitation(self, text: str = "") -> None:
        dialogs.AcceptInviteDialog(self, text)

    def _new_group(self) -> None:
        dialogs.new_group_dialog(self, self._overview).present(self)

    def _show_settings(self) -> None:
        dialogs.settings_dialog(self).present(self)

    def show_call_settings(self) -> None:
        preferences_dialog(_("Sound of the call"), [dialogs.call_group(self)], height=480).present(self)

    def _show_details(self) -> None:
        view, group = self._overview.player(self._current), self._overview.group(self._current)
        if view is not None:
            dialogs.player_dialog(self, view, self._overview).present(self)
        elif group is not None:
            dialogs.group_dialog(self, group, self._overview).present(self)

    def _toggle_quiet(self) -> None:
        self.players.set_quiet(self._current, self._current not in self._overview.quiet)

    def _ask_clear(self) -> None:
        conversation = self._current
        dialogs.confirm(
            self,
            _("Delete these messages?"),
            _("They are deleted from this computer. The other devices keep theirs."),
            _("Delete"),
            lambda: self.players.clear(conversation),
        )

    def _answer_invitation(self, accept: bool) -> None:
        self.players.answer_group(self._current, accept)

    # The call

    def _call_title(self) -> str:
        view = self._call
        device = f" ({view.with_device})" if view.with_device and any(same_name(self._overview, each) for each in self._overview.players if each.player.name == view.with_name) else ""
        return view.with_name + device

    def _start_call(self, video: bool) -> None:
        if self._overview.group(self._current) is not None:
            self.players.call_group(self._current, video=video)
        elif self._current:
            self.players.call(self._current, video=video)
        if self.settings()["push_to_talk"]:
            self.players.set_muted(True)

    def _ring(self, view: CallView) -> None:
        title = self._call_title()
        words = _("{name} is calling").format(name=title)
        notice = Gio.Notification.new(words)
        notice.set_priority(Gio.NotificationPriority.URGENT)
        notice.set_category("call.incoming")
        notice.set_default_action_and_target("app.players-open", GLib.Variant("s", view.group or view.host))
        notice.add_button(_("Answer"), "app.players-answer")
        notice.add_button(_("Decline"), "app.players-decline")
        self._notify(_CALL_NOTICE, notice)
        root = self.get_root()
        if self._playing or not isinstance(root, Gtk.Window) or not root.is_active():
            return  # never over a game, and never taking the keyboard from another program
        dialog = Adw.AlertDialog(heading=words, heading_use_markup=False)
        for response, label in (("decline", _("Decline")), ("listen", _("Only listen")), ("answer", _("Answer"))):
            dialog.add_response(response, label)
        dialog.set_response_appearance("answer", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_response_appearance("decline", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("later")
        dialog.set_prefer_wide_layout(True)
        dialog.connect("response", weakly_response(self))
        self._incoming = dialog
        dialog.present(self)

    def answer_call(self, microphone: bool = True) -> None:
        self._open_page()
        self.players.accept_call(microphone=microphone and not self.settings()["push_to_talk"])

    def decline_call(self) -> None:
        self.players.decline_call()

    def leave_call(self) -> None:
        self.players.leave_call()

    def toggle_mute(self) -> None:
        self.players.set_muted(not self._call.muted)

    def toggle_camera(self) -> None:
        if self._call.camera:
            self.players.set_camera(None)
            return
        self._worker.submit(_find_cameras, self._choose_camera, failed=lambda _error: self._choose_camera([]))

    def _choose_camera(self, cameras: list[tuple[str, Callable[[], Any]]]) -> None:
        if self._call.state != "active":
            return
        if not cameras:
            self._tell(_("No camera was found on this computer."))
        elif len(cameras) == 1:
            self.players.set_camera(cameras[0][1])
        else:
            dialog = Adw.AlertDialog(heading=_("Which camera?"))
            for index, (name, _make) in enumerate(cameras):
                dialog.add_response(str(index), name)
            dialog.add_response("cancel", _("Cancel"))
            dialog.set_close_response("cancel")
            dialog.connect("response", lambda _dialog, response: self.players.set_camera(cameras[int(response)][1]) if response != "cancel" else None)
            dialog.present(self)

    def toggle_presenting(self) -> None:
        if self._call.presenting:
            self.stop_presenting()
        elif self._call.state == "active":
            self._let_go_of_screen()
            self._present = PresentDialog(self, self._call)

    def stop_presenting(self) -> None:
        self.players.stop_presenting()
        self._let_go_of_screen()

    def picture_ended(self) -> None:
        self.stop_presenting()
        self._tell(source_problem("screen", ""))

    def present_to(self, chosen: list[str], *, of: int) -> None:
        """Show the screen to ``chosen``; to everyone when nobody of the ``of`` people was left out."""
        self.presented_to = None if len(chosen) == of else frozenset(chosen)
        self.players.present(self.presented_to)

    def _let_go_of_screen(self) -> None:
        present, self._present = self._present, None
        if present is not None:
            present.release()

    def can_add_to_call(self, view: CallView) -> bool:
        return view.host == self.my_id and len(view.members) + 1 < protocol.MAX_IN_CALL and bool(self._callable(view))

    def _callable(self, view: CallView) -> list[PlayerView]:
        inside = {member.id for member in view.members}
        return [each for each in self._overview.players if each.online and "voice" in each.abilities and not each.player.blocked and each.player.id not in inside]

    def show_add_to_call(self) -> None:
        others = self._callable(self._call)
        dialog = Adw.AlertDialog(heading=_("Call someone else in"))
        for each in others:
            dialog.add_response(each.player.id, f"{each.player.name} · {each.player.device}")
        dialog.add_response("cancel", _("Cancel"))
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _dialog, response: self.players.add_to_call(response) if response != "cancel" else None)
        dialog.present(self)

    def _show_call(self) -> None:
        view, title = self._call, self._call_title()
        self.panel.show_call(view, title, sending_microphone=self._sending_microphone())
        self.call_bar.show_call(view, title, on_page=self.get_mapped())
        if view.state in ("idle", "calling"):
            self._withdraw(_CALL_NOTICE)
        elif view.state == "active":
            self._show_call_notice(view, title)

    def _show_call_notice(self, view: CallView, title: str) -> None:
        """During a game the notification is where the call is muted or left without leaving the game."""
        if not self._playing:
            self._withdraw(_CALL_NOTICE)
            return
        notice = Gio.Notification.new(title)
        notice.set_body(_("Your screen is being shown.") if view.presenting else call_state(view))
        notice.set_priority(Gio.NotificationPriority.LOW)
        notice.set_category("call.ongoing")
        notice.set_default_action_and_target("app.players-open", GLib.Variant("s", view.group or view.host))
        notice.add_button(_("Unmute") if view.muted else _("Mute"), "app.players-mute")
        if view.presenting:
            notice.add_button(_("Stop presenting"), "app.players-stop-presenting")
        notice.add_button(_("Leave call"), "app.players-leave")
        self._notify(_CALL_NOTICE, notice)

    def page_shown(self, shown: bool) -> None:
        self.call_bar.show_call(self._call, self._call_title(), on_page=shown)
        if shown:
            self._seen_now()

    def set_playing(self, playing: bool) -> None:
        """A game is shared or played on this computer: it comes before the pictures and the interruptions."""
        if playing != self._playing:
            self._playing = playing
            self.players.set_playing(playing)
            self._show_call()

    # Telling

    def _notify(self, key: str, notice: Gio.Notification) -> None:
        application = Gio.Application.get_default()
        if application is not None and application.get_is_registered():
            application.send_notification(key, notice)

    @staticmethod
    def _withdraw(key: str) -> None:
        application = Gio.Application.get_default()
        if application is not None and application.get_is_registered():
            application.withdraw_notification(key)

    def _attention(self, words: str) -> None:
        root = self.get_root()
        if isinstance(root, Gtk.Window) and not root.is_active():
            notice = Gio.Notification.new(words)
            notice.set_default_action_and_target("app.players-open", GLib.Variant("s", ""))
            self._notify(_ATTENTION_NOTICE, notice)
            self._notified.add(_ATTENTION_NOTICE)

    def _tell(self, text: str) -> None:
        self._told_no_room = ""
        self._told.set_title(text)
        self._told.set_revealed(True)
        self.announce(text, Gtk.AccessibleAnnouncementPriority.MEDIUM)

    def install_actions(self, application: Gio.Application) -> None:
        """What the notifications can do; each acts only on the call or conversation it was shown for."""
        for name, work in (
            ("players-answer", self.answer_call),
            ("players-decline", self.decline_call),
            ("players-mute", self.toggle_mute),
            ("players-leave", self.leave_call),
            ("players-stop-presenting", self.stop_presenting),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", weakly(work))
            application.add_action(action)
        reference = self.weak_ref()

        def open_it(_action: Gio.SimpleAction, conversation: GLib.Variant) -> None:
            alive = reference()
            if alive is not None:
                application.activate()
                alive.open_conversation(conversation.get_string())

        action = Gio.SimpleAction.new("players-open", GLib.VariantType.new("s"))
        action.connect("activate", open_it)
        application.add_action(action)


def _find_cameras() -> list[tuple[str, Callable[[], Any]]]:
    from big_remote_play.players.capture import cameras

    return cameras()


def weakly_response(page: PlayersPage) -> Callable[[Adw.AlertDialog, str], None]:
    reference = page.weak_ref()

    def answered(_dialog: Adw.AlertDialog, response: str) -> None:
        alive = reference()
        if alive is None:
            return
        if response == "decline":
            alive.decline_call()
        elif response in ("answer", "listen"):
            alive.answer_call(response == "answer")

    return answered


class _ConversationRow(Gtk.ListBoxRow):
    """A player or a group, with the last message and how many are new."""

    __gtype_name__ = "BrpConversationRow"

    def __init__(self, conversation: str) -> None:
        super().__init__()
        self.conversation = conversation
        self._avatar = Adw.Avatar(size=32, show_initials=True)
        self._name = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self._line = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self._line.add_css_class("caption")
        self._line.add_css_class("dim-label")
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        words.append(self._name)
        words.append(self._line)
        self._count = Gtk.Label(valign=Gtk.Align.CENTER, visible=False)
        self._count.add_css_class("brp-unread")
        self._count.add_css_class("numeric")
        box = Gtk.Box(spacing=12, margin_top=8, margin_bottom=8, margin_start=6, margin_end=6)
        for widget in (self._avatar, words, self._count):
            box.append(widget)
        self.set_child(box)

    def describe(self, about: PlayerView | Group, overview: Overview) -> None:
        name = conversation_name(overview, self.conversation)
        if isinstance(about, Group):
            state = {"invited": _("Invitation to a group"), "ended": _("You are no longer in this group")}.get(about.state, _("Group"))
            self._avatar.set_icon_name("brp-players-symbolic")
            self._avatar.set_show_initials(False)
        else:
            state = presence(about)
            if same_name(overview, about) and about.player.device:
                state = f"{about.player.device} · {state}"
        self._avatar.set_text(name)
        self._name.set_label(name)
        last = overview.last.get(self.conversation)
        self._line.set_label(state if last is None else f"{state} · {' '.join(last.text.split())[:80]}")
        unread = overview.unread.get(self.conversation, 0)
        self._count.set_visible(bool(unread))
        self._count.set_label(str(unread) if unread < 100 else "99+")
        news = ngettext("{count} new message", "{count} new messages", unread).format(count=unread) if unread else ""
        failed = message_state(last) if last is not None and last.state == "failed" else ""
        self.update_property([Gtk.AccessibleProperty.LABEL], [", ".join(part for part in (name, state, news, failed) if part)])
