"""One conversation: its messages, and the line to write the next one."""

from __future__ import annotations

from typing import TYPE_CHECKING

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from big_remote_play.players import protocol
from big_remote_play.players.store import DELIVERED, FAILED, WAITING, ChatMessage
from big_remote_play.utils.i18n import _

from .components import name_icon_button, weakly
from .players_words import message_state

if TYPE_CHECKING:
    from collections.abc import Callable

    from big_remote_play.players.session import Players

PAGE = 60  # messages read at a time
_STATE_ICONS = {WAITING: "brp-document-open-recent-symbolic", DELIVERED: "brp-emblem-ok-symbolic", FAILED: "brp-dialog-information-symbolic"}


def local_time(milliseconds: int) -> tuple[str, str]:
    """The day and the time of a message, on this computer's clock and in its language."""
    moment = GLib.DateTime.new_from_unix_local(milliseconds // 1000)
    return moment.format("%x") or "", moment.format("%H:%M") or ""


class _MessageRow(Gtk.ListBoxRow):
    __gtype_name__ = "BrpMessageRow"

    def __init__(self, conversation: Conversation, message: ChatMessage, quoted: ChatMessage | None, author: bool) -> None:
        super().__init__(selectable=False, activatable=False)
        self.add_css_class("brp-message")
        self.message = message
        self.shown_for = (author, conversation.can_write)
        mine = not message.author
        day, clock = local_time(message.at)
        bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, halign=Gtk.Align.END if mine else Gtk.Align.START)
        bubble.add_css_class("brp-bubble")
        bubble.add_css_class("mine" if mine else "theirs")
        if author and not mine:
            name = Gtk.Label(label=message.author_name, xalign=0, ellipsize=Pango.EllipsizeMode.END)
            name.add_css_class("caption-heading")
            bubble.append(name)
        if message.reply_to:
            text = " ".join((quoted.text if quoted is not None else _("Earlier message")).split())
            quote = Gtk.Label(label=text, xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=40)
            quote.add_css_class("brp-quote")
            quote.add_css_class("caption")
            bubble.append(quote)
        words = Gtk.Label(label=message.text, xalign=0, wrap=True, selectable=True, max_width_chars=56)
        words.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        bubble.append(words)
        foot = Gtk.Box(spacing=4, halign=Gtk.Align.END)
        time = Gtk.Label(label=clock, tooltip_text=f"{day} {clock}")
        time.add_css_class("caption")
        time.add_css_class("dim-label")
        foot.append(time)
        state = message_state(message) if mine else ""
        if state:
            told = Gtk.Label(label=state)
            told.add_css_class("caption")
            told.add_css_class("error" if message.state == FAILED else "dim-label")
            foot.append(told)
        if message.state == FAILED and conversation.can_write:
            again = Gtk.Button(label=_("Try again"))
            again.add_css_class("flat")
            again.connect("clicked", weakly(conversation.write_again, message.seq))
            foot.append(again)
        reply = Gtk.Button(icon_name="brp-reply-symbolic", valign=Gtk.Align.CENTER)
        reply.add_css_class("flat")
        reply.add_css_class("circular")
        reply.add_css_class("brp-reply")
        name_icon_button(reply, _("Reply"), message.text[:80])
        reply.connect("clicked", weakly(conversation.reply, message))
        foot.append(reply)
        bubble.append(foot)
        self.set_child(bubble)
        who = _("You") if mine else message.author_name
        self.update_property([Gtk.AccessibleProperty.LABEL], [f"{who}, {clock}: {message.text}. {state}"])


class Conversation(Gtk.Box):
    """Messages of one player or group. Text is data: never markup, never a link that opens by itself."""

    __gtype_name__ = "BrpConversation"

    def __init__(self, players: Players, conversation: str, sending: Callable[[], object]) -> None:
        """``sending`` is called before each attempt: what was said of an earlier one is over."""
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._players = players
        self._before_sending = sending
        self.conversation = conversation
        self._messages: list[ChatMessage] = []
        self._told: int | None = None  # the newest message when this was last read
        self._limit = PAGE
        self._names = False
        self.can_write = True
        self._reply: ChatMessage | None = None
        self._stick = True
        self._sending = False

        self._older = Gtk.Button(label=_("Show earlier messages"), halign=Gtk.Align.CENTER, margin_top=6, visible=False)
        self._older.add_css_class("flat")
        self._older.connect("clicked", weakly(self._read_older))
        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, valign=Gtk.Align.END, vexpand=True)
        self._list.add_css_class("brp-messages")
        self._list.update_property([Gtk.AccessibleProperty.LABEL], [_("Messages")])
        self._list.set_header_func(self._day_header)
        placeholder = Gtk.Label(label=_("No messages yet"), margin_top=24, margin_bottom=24)
        placeholder.add_css_class("dim-label")
        self._list.set_placeholder(placeholder)
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        column.append(self._older)
        column.append(self._list)
        self._scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, child=column)
        adjustment = self._scroll.get_vadjustment()
        adjustment.connect("value-changed", weakly(self._scrolled))
        adjustment.connect("changed", weakly(self._grown))
        self._height = 0.0
        self.append(self._scroll)

        self._quote_label = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        drop_quote = Gtk.Button(icon_name="window-close-symbolic")
        drop_quote.add_css_class("flat")
        name_icon_button(drop_quote, _("Do not reply"))
        drop_quote.connect("clicked", weakly(self.reply, None))
        self._quote = Gtk.Box(spacing=8, margin_start=12, margin_end=12, visible=False)
        self._quote.append(self._quote_label)
        self._quote.append(drop_quote)
        self.append(self._quote)

        self._text = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False, top_margin=8, bottom_margin=8, left_margin=10, right_margin=10, hexpand=True)
        self._text.add_css_class("brp-entry")
        self._text.update_property([Gtk.AccessibleProperty.LABEL], [_("Message")])
        self._text.get_buffer().connect("changed", weakly(self._typed))
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        reference = self.weak_ref()
        keys.connect("key-pressed", lambda keys, key, _code, state: bool((alive := reference()) and alive._key(keys, key, state)))
        self._text.add_controller(keys)
        field = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True, max_content_height=120, child=self._text, valign=Gtk.Align.CENTER)
        field.add_css_class("card")

        def back_to_text() -> bool:
            alive = reference()
            if alive is not None and alive.get_mapped():
                alive.focus_entry()
            return GLib.SOURCE_REMOVE

        emoji = Gtk.MenuButton(icon_name="brp-emoji-symbolic", valign=Gtk.Align.END, popover=Gtk.EmojiChooser())
        emoji.add_css_class("flat")
        emoji.set_tooltip_text(_("Emoji"))
        emoji.update_property([Gtk.AccessibleProperty.LABEL], [_("Emoji")])
        emoji.get_popover().connect("emoji-picked", lambda _popover, text: (alive := reference()) and alive._insert(text))
        # GTK gives the keyboard to the button that opened the panel, and does so after this signal.
        emoji.get_popover().connect("closed", lambda _popover: GLib.idle_add(back_to_text))
        self._send = Gtk.Button(icon_name="brp-send-symbolic", valign=Gtk.Align.END, sensitive=False)
        self._send.add_css_class("suggested-action")
        self._send.add_css_class("circular")
        name_icon_button(self._send, _("Send"))
        self._send.connect("clicked", weakly(self.send))
        self._line = Gtk.Box(spacing=8, margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        for widget in (emoji, field, self._send):
            self._line.append(widget)
        self.append(self._line)
        self._closed_note = Gtk.Label(wrap=True, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12, visible=False)
        self._closed_note.add_css_class("dim-label")
        self.append(self._closed_note)
        self.refresh()

    def show_state(self, *, group: bool, closed: str) -> None:
        """``closed`` says why nothing can be written here, or is empty."""
        if (group, not closed) != (self._names, self.can_write):
            self._names, self.can_write = group, not closed
            self._fill()
        self._line.set_visible(not closed)
        self._closed_note.set_visible(bool(closed))
        self._closed_note.set_label(closed)

    def focus_entry(self) -> None:
        self._text.grab_focus()

    def take_typing(self, keys: Gtk.EventControllerKey, key: int, state: Gdk.ModifierType) -> bool:
        """Write here what is typed while a button or a list has the keyboard. Space stays with them: it presses them."""
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK) or not self._text.get_mapped():
            return False
        composes = key == Gdk.KEY_Multi_key or (Gdk.keyval_name(key) or "").startswith("dead_")
        if not (composes or GLib.unichar_isgraph(chr(Gdk.keyval_to_unicode(key)))):
            return False
        focused = self.get_root().get_focus()
        if isinstance(focused, (Gtk.Editable, Gtk.TextView)) or (focused is not None and focused.get_ancestor(Gtk.Popover)):
            return False
        self.focus_entry()
        return keys.forward(self._text)

    # Reading

    def refresh(self) -> None:
        reference = self.weak_ref()
        self._players.read(self.conversation, lambda messages: (alive := reference()) and alive._read(messages), limit=self._limit)

    def _read(self, messages: list[ChatMessage]) -> None:
        self._older.set_visible(len(messages) >= self._limit)
        if messages != self._messages:
            self._messages = messages
            self._fill()
        newest = messages[-1].seq if messages else 0
        if self._told is not None and self.get_mapped():
            for message in messages:
                if message.seq > self._told and message.author:
                    self.announce(f"{message.author_name}: {message.text}", Gtk.AccessibleAnnouncementPriority.MEDIUM)
        self._told = newest

    def _fill(self) -> None:
        """Bring the rows to what was read, touching only those that changed."""
        by_id = {message.id: message for message in self._messages}
        wanted = {message.seq: message for message in self._messages}
        rows: dict[int, _MessageRow] = {}
        child = self._list.get_first_child()
        while child is not None:
            following = child.get_next_sibling()
            if isinstance(child, _MessageRow):
                if wanted.get(child.message.seq) == child.message and child.shown_for == (self._names, self.can_write):
                    rows[child.message.seq] = child
                else:
                    self._list.remove(child)
            child = following
        for index, message in enumerate(self._messages):
            if message.seq not in rows:
                row = _MessageRow(self, message, by_id.get(message.reply_to), self._names)
                self._list.insert(row, index)
        self._list.invalidate_headers()

    @staticmethod
    def _day_header(row: Gtk.ListBoxRow, before: Gtk.ListBoxRow | None) -> None:
        if not isinstance(row, _MessageRow):
            return
        day = local_time(row.message.at)[0]
        if isinstance(before, _MessageRow) and local_time(before.message.at)[0] == day:
            row.set_header(None)
            return
        label = Gtk.Label(label=day, margin_top=8, margin_bottom=4)
        label.add_css_class("caption")
        label.add_css_class("dim-label")
        row.set_header(label)

    def _read_older(self) -> None:
        self._stick = False
        self._limit += PAGE
        self.refresh()

    def _scrolled(self) -> None:
        adjustment = self._scroll.get_vadjustment()
        self._stick = adjustment.get_value() + adjustment.get_page_size() >= adjustment.get_upper() - 24

    def _grown(self) -> None:
        """Stay at the end, or at the message being read when earlier ones came in above it."""
        adjustment = self._scroll.get_vadjustment()
        added, self._height = adjustment.get_upper() - self._height, adjustment.get_upper()
        if self._stick:
            value = adjustment.get_upper() - adjustment.get_page_size()
        elif added > 0 and adjustment.get_value() < 24:
            value = adjustment.get_value() + added
        else:
            return
        # The view is being laid out here, and GTK would drop the layout a new value asks for.
        GLib.idle_add(adjustment.set_value, value, priority=GLib.PRIORITY_HIGH_IDLE)

    # Writing

    def _current(self) -> str:
        buffer = self._text.get_buffer()
        return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)

    def _typed(self) -> None:
        text = self._current().strip()
        long = len(text) > protocol.MAX_TEXT
        self._send.set_sensitive(bool(text) and not long and not self._sending)
        self._send.set_tooltip_text(_("This message is too long") if long else _("Send"))

    def _insert(self, text: str) -> None:
        self._text.get_buffer().insert_at_cursor(text)
        self._text.grab_focus()

    def _key(self, keys: Gtk.EventControllerKey, key: int, state: Gdk.ModifierType) -> bool:
        if key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not state & (Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.CONTROL_MASK):
            # An input method that is composing takes Enter for itself.
            if not self._text.im_context_filter_keypress(keys.get_current_event()):
                self.send()
            return True
        if key == Gdk.KEY_Escape and self._reply is not None:
            self.reply(None)
            return True
        return False

    def reply(self, message: ChatMessage | None) -> None:
        self._reply = message
        self._quote.set_visible(message is not None)
        if message is not None:
            # TRANSLATORS: above the text being written: {text} is the message that is answered.
            self._quote_label.set_label(_("Reply to: {text}").format(text=" ".join(message.text.split())))
            self._text.grab_focus()

    def send(self) -> None:
        text = self._current()
        if not text.strip() or not self._send.get_sensitive():
            return
        self.focus_entry()  # the button that was pressed turns insensitive and would leave the keyboard nowhere
        self._before_sending()
        self._stick = True
        self._sending = True
        self._typed()
        reference = self.weak_ref()
        self._players.write(self.conversation, text, self._reply.id if self._reply is not None else "", lambda kept: (alive := reference()) and alive._sent(text, kept))

    def _sent(self, text: str, kept: bool) -> None:
        """Take what was sent out of the field, but not what was typed after it; keep all of it when it is stored nowhere."""
        self._sending = False
        buffer = self._text.get_buffer()
        if kept:
            self.reply(None)
            if self._current().startswith(text):
                buffer.delete(buffer.get_start_iter(), buffer.get_iter_at_offset(len(text)))
        self._typed()

    def write_again(self, seq: int) -> None:
        self._before_sending()
        self._players.write_again(seq)
