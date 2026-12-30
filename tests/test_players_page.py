"""The Players page of a real session, with friends' devices on the loopback address."""

from __future__ import annotations

import threading
from functools import partial
from types import SimpleNamespace

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from big_remote_play.host import firewall_check
from big_remote_play.host.firewall_check import FirewallReport
from big_remote_play.players import protocol
from big_remote_play.players.calls import CallView
from big_remote_play.players.session import Players
from big_remote_play.ui import players_page, players_present
from big_remote_play.ui.components import close_now
from big_remote_play.ui.players_conversation import Conversation
from big_remote_play.ui.players_page import PlayersPage
from big_remote_play.utils.config import Config
from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretStore
from players_lab import Device, FakeMedia
from test_performance_monitor import wait
from test_sunshine_settings_page import wait_for, widgets


class Bench:
    """The page in a window, and the friends who talk to it."""

    def __init__(self, folder) -> None:
        self.folder = folder
        self.friends: list[Device] = []
        self.notices: dict[str, object] = {}
        self.keyring = SecretStore(InMemorySecretBackend())
        make = partial(Players, make_media=self._media, make_keyring=lambda **_: self.keyring, addresses=lambda: ("127.0.0.1",), missing=list, port=0)
        self.page = PlayersPage(Config(), open_page=lambda: None, sending_microphone=lambda: False, folder=folder / "me", make_players=make)
        self.page._notify = self.notices.__setitem__
        self.page._withdraw = lambda key: self.notices.pop(key, None)
        self.window = Adw.Window(content=self.page, default_width=1100, default_height=720)
        self.window.present()

    def _media(self, players: Players) -> FakeMedia:
        self.media = FakeMedia(players)
        return self.media

    def button(self, name: str) -> Gtk.Button | None:
        """The button a person would find by this name, if it can be pressed now."""
        roots = [self.window, *widgets(self.window, Adw.Dialog)]
        for root in roots:
            for button in widgets(root, Gtk.Button):
                texts = {button.get_label(), button.get_tooltip_text(), *(label.get_label() for label in widgets(button, Gtk.Label))}
                if name in texts and button.get_mapped() and button.get_sensitive():
                    return button
        return None

    def press(self, name: str) -> None:
        wait_for(lambda: self.button(name))
        self.button(name).emit("clicked")

    def turn_on(self) -> None:
        self.press("Turn on")
        wait_for(lambda: self.page.my_id)

    def friend(self, name: str) -> Device:
        friend = Device(self.folder / f"friend {len(self.friends)}", name).start()
        self.friends.append(friend)
        done: list = []
        made: list = []
        self.page.players.invite(made.append)
        wait_for(lambda: made)
        friend.players.accept_invite(made[0].to_uri(), lambda *_: None, lambda *result: done.append(result))
        wait_for(lambda: friend.id in self.page._requests)
        self.page.players.answer_pair(friend.id, True)
        wait_for(lambda: done and (player := self.page._overview.player(friend.id)) and player.online and friend.players.overview.player(self.page.my_id).online)
        return friend

    def call(self, *friends: Device) -> None:
        """A call this computer started, with everybody in it."""
        self.page.players.call(friends[0].id)
        for index, friend in enumerate(friends):
            if index:
                self.page.players.add_to_call(friend.id)
            wait_for(lambda friend=friend: friend.call.state == "ringing")
            friend.players.accept_call()
            wait_for(lambda count=index + 1: sum(member.joined and member.id != self.page.my_id for member in self.page._call.members) == count)


@pytest.fixture
def bench(tmp_path, monkeypatch):
    if Gdk.Display.get_default() is None:
        pytest.skip("Requires a GTK display (run under xvfb-run)")
    Adw.init()
    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
    monkeypatch.setattr("big_remote_play.paths.CONFIG_DIR", tmp_path / "config")
    bench = Bench(tmp_path)
    yield bench
    bench.page.cleanup()
    for friend in bench.friends:
        friend.stop()
    bench.window.destroy()


def test_nothing_listens_before_the_person_turns_it_on(bench):
    bench.page.start_if_enabled()
    assert not bench.page.players.running
    bench.turn_on()
    assert bench.page.players.running and bench.page.settings()["enabled"]


class Waiting(InMemorySecretBackend):
    """A keyring whose window waits for the person's password before it saves."""

    def __init__(self) -> None:
        super().__init__()
        self.answered = threading.Event()
        self.saved: list[str] = []

    def store(self, key, value, label) -> None:
        self.answered.wait(10)
        self.saved.append(value)
        super().store(key, value, label)


def test_an_answered_keyring_starts_players_by_itself(bench):
    keyring = Waiting()
    bench.page.players._make_keyring = lambda on_late: SecretStore(keyring, timeout=0.2, on_late=on_late)
    bench.press("Turn on")
    wait_for(lambda: bench.button("Try again"))
    assert "keyring" in bench.page._failed.get_description()
    bench.press("Try again")
    wait_for(lambda: bench.page._stack.get_visible_child_name() == "starting")
    wait_for(lambda: bench.button("Try again"))
    keyring.answered.set()
    wait_for(lambda: bench.page.my_id)
    wait_for(lambda: len(keyring.saved) == 2)
    assert len(set(keyring.saved)) == 1, "the key in use is the one that was saved"


def test_another_keyring_offers_to_start_over(bench):
    bench.turn_on()
    first = bench.page.my_id
    bench.page.turn_off()
    bench.keyring = SecretStore(InMemorySecretBackend())
    bench.press("Turn on")
    bench.press("Start over")
    asked = lambda: next(iter(widgets(bench.window, Adw.AlertDialog)), None)
    wait_for(asked)
    asked().emit("response", "go")
    wait_for(lambda: bench.page.my_id not in ("", first))


def test_a_closed_firewall_is_told_and_opened_only_when_asked(bench, monkeypatch):
    asked: list[tuple[str, ...]] = []
    monkeypatch.setattr(players_page, "_PORTS", range(65536))
    monkeypatch.setattr(firewall_check, "check_ports", lambda ports: FirewallReport("ufw", True, {} if asked else {"local": tuple(f"{port}/{kind}" for port, kind in ports)}))
    monkeypatch.setattr(firewall_check, "allow", lambda *arguments: (asked.append(arguments) or True, ""))
    bench.turn_on()
    bench.press("Allow in firewall")
    (dialog,) = widgets(bench.window, Adw.AlertDialog)
    port = str(bench.page._overview.port)
    assert port in dialog.get_body() and not asked
    bench.press("Allow")
    wait_for(lambda: not bench.button("Allow in firewall"))
    assert asked == [("--players", port)]


def test_the_whole_invitation_fits_its_dialog(bench):
    bench.turn_on()
    bench.press("Invite someone")
    wait_for(lambda: bench.button("Copy invitation"))
    (scroll,) = widgets(next(widgets(bench.window, Adw.Dialog)), Gtk.ScrolledWindow)
    wait_for(lambda: scroll.get_vadjustment().get_page_size() >= scroll.get_vadjustment().get_upper() > 400)
    assert scroll.get_width() >= 460


def test_an_account_without_a_full_name_is_called_by_its_login(bench, monkeypatch):
    monkeypatch.setattr(players_page.GLib, "get_real_name", lambda: "Unknown")
    assert bench.page._profile().name == GLib.get_user_name()


def test_the_newest_message_stays_in_view_when_the_conversation_shrinks(bench):
    bench.turn_on()
    ana = bench.friend("Ana")
    bench.page.open_conversation(ana.id)
    view = bench.page._conversations[ana.id]
    for number in range(12):
        ana.players.write(bench.page.my_id, f"message {number}")
    rows = lambda: [row for row in widgets(view, Gtk.ListBoxRow) if row.get_mapped()]
    wait_for(lambda: len(rows()) == 12)

    def newest_is_in_view():
        _found, bounds = rows()[-1].compute_bounds(view._scroll)
        return 0 < bounds.get_y() + bounds.get_height() <= view._scroll.get_height() + 1

    wait_for(newest_is_in_view)
    tall = view._scroll.get_height()
    view.append(Gtk.Box(height_request=tall // 2))
    wait_for(lambda: view._scroll.get_height() < tall)
    wait_for(newest_is_in_view)


def test_a_message_is_shown_as_it_was_written_and_answered(bench):
    bench.turn_on()
    ana = bench.friend("Ana")
    text = "<b>hi</b> &amp; https://example.test 🎮"
    ana.players.write(bench.page.my_id, text)
    wait_for(lambda: bench.page.unread == 1)
    bench.page.open_conversation(ana.id)
    shown = lambda: next((label for label in widgets(bench.page, Gtk.Label) if label.get_label() == text and label.get_selectable()), None)
    wait_for(shown)
    assert not shown().get_use_markup()
    assert not any(isinstance(link, Gtk.LinkButton) for link in widgets(bench.page, Gtk.Button))

    field = next(view for view in widgets(bench.page, Gtk.TextView) if view.get_mapped())
    field.get_buffer().set_text("on my way")
    bench.press("Send")
    wait_for(lambda: ana.arrived)
    assert ana.arrived[-1].text == "on my way"


def test_a_message_that_could_not_be_stored_stays_in_the_field(bench, monkeypatch):
    bench.turn_on()
    ana = bench.friend("Ana")
    bench.page.open_conversation(ana.id)
    field = next(view for view in widgets(bench.page, Gtk.TextView) if view.get_mapped())
    chat = bench.page.players._chat
    write = chat.write
    refused = threading.Event()

    def refuse(*_message):
        refused.set()
        raise OSError("disk full")

    monkeypatch.setattr(chat, "write", refuse)
    field.get_buffer().set_text("worth keeping 🎮")
    bench.press("Send")
    wait_for(lambda: refused.is_set() and bench.button("Send"))
    monkeypatch.setattr(chat, "write", write)
    bench.press("Send")
    field.get_buffer().insert(field.get_buffer().get_end_iter(), " next")
    wait_for(lambda: ana.arrived)
    assert ana.arrived[0].text == "worth keeping 🎮"
    wait_for(lambda: field.get_buffer().props.text == " next")


def test_a_message_can_be_tried_again_only_where_it_can_be_written(bench):
    bench.turn_on()
    ana = bench.friend("Ana")
    ana.stop()
    wait_for(lambda: not bench.page._overview.player(ana.id).online)
    bench.page.open_conversation(ana.id)
    bench.page.players.write(ana.id, "hello?")
    bench.page.players.block(ana.id, True)
    wait_for(lambda: any(label.get_label() == "Not sent" for label in widgets(bench.page, Gtk.Label)))
    wait_for(lambda: bench.button("Try again") is None)
    bench.page.players.block(ana.id, False)
    wait_for(lambda: bench.button("Try again"))


def test_a_full_queue_is_told_until_the_next_attempt(bench, monkeypatch):
    bench.turn_on()
    ana, namesake = bench.friend("Ana"), bench.friend("Ana")
    ana.stop()
    wait_for(lambda: not bench.page._overview.player(ana.id).online)
    monkeypatch.setattr("big_remote_play.players.store.MAX_QUEUED", 0)
    bench.page.open_conversation(ana.id)
    bench.page.players.write(ana.id, "hello?")
    banner = bench.page._told
    wait_for(banner.get_revealed)
    assert "Ana" in banner.get_title()
    bench.page._no_room_over(namesake.id)
    assert banner.get_revealed()
    monkeypatch.setattr("big_remote_play.players.store.MAX_QUEUED", 1)
    bench.press("Try again")
    assert not banner.get_revealed()


def test_a_call_that_was_given_up_is_told_as_missed(bench):
    bench.turn_on()
    ana = bench.friend("Ana")
    ana.players.call(bench.page.my_id)
    wait_for(lambda: bench.page._call.state == "ringing")
    ana.players.leave_call()
    wait_for(lambda: any(label.get_label() == "Missed call from Ana" for label in widgets(bench.page, Gtk.Label)))


def test_a_call_made_here_uses_the_chosen_devices(bench, monkeypatch):
    used: list[tuple[str, str]] = []
    monkeypatch.setattr(FakeMedia, "use_devices", lambda _media, microphone, speaker: used.append((microphone, speaker)))
    bench.page.save_setting("microphone", "headset")
    bench.page.save_setting("speaker", "monitor")
    bench.turn_on()
    bench.call(bench.friend("Ana"))
    assert used[-1] == ("headset", "monitor")


def test_a_full_call_offers_no_more_places(bench, monkeypatch):
    bench.turn_on()
    ana, bia = bench.friend("Ana"), bench.friend("Bia")
    bench.call(ana)
    view: CallView = bench.page._call
    assert bench.page.can_add_to_call(view)
    monkeypatch.setattr(protocol, "MAX_IN_CALL", 2)
    assert bia.id and not bench.page.can_add_to_call(view)


def test_only_what_arrives_in_the_open_conversation_is_announced(bench, monkeypatch):
    said: list[str] = []
    monkeypatch.setattr(Conversation, "announce", lambda _page, text, _priority: said.append(text))
    bench.turn_on()
    ana = bench.friend("Ana")
    ana.players.write(bench.page.my_id, "before")
    wait_for(lambda: bench.page.unread == 1)
    bench.page.open_conversation(ana.id)
    wait_for(lambda: any(label.get_label() == "before" for label in widgets(bench.page, Gtk.Label)))
    ana.players.write(bench.page.my_id, "after")
    wait_for(lambda: said)
    assert said == ["Ana: after"]


def test_a_moved_conversation_keeps_the_focus(bench):
    bench.turn_on()
    bench.friend("Ana")
    bia = bench.friend("Bia")
    page = bench.page
    row = page._rows[bia.id]
    assert row.get_index() == 1 and row.grab_focus()
    other = Gtk.Window()
    other.present()
    wait_for(lambda: not bench.window.is_active())
    bia.players.write(page.my_id, "Hello")
    wait_for(lambda: row.get_index() == 0)
    # GTK gives the focus of a row that left to another widget only on a later turn of the loop.
    assert not wait(lambda: bench.window.get_focus() is not row, timeout=0.3)
    other.destroy()


def test_a_dialog_is_closed_once_also_when_the_person_may_not_close_it(bench):
    told: list = []
    dialog = Adw.Dialog(child=Gtk.Label(label="Busy"), can_close=False)
    dialog.connect("closed", lambda _dialog: told.append(True))
    close_now(dialog)  # never shown
    dialog.present(bench.page)
    wait_for(dialog.get_mapped)
    close_now(dialog)
    wait_for(lambda: dialog.get_root() is None)
    close_now(dialog)
    assert told == [True]


def test_the_emoji_panel_gives_the_keyboard_back_to_the_message(bench):
    bench.turn_on()
    ana = bench.friend("Ana")
    bench.page.open_conversation(ana.id)
    field = next(view for view in widgets(bench.page, Gtk.TextView) if view.get_mapped())
    button = next(button for button in widgets(bench.page, Gtk.MenuButton) if isinstance(button.get_popover(), Gtk.EmojiChooser))
    emoji = button.get_popover()
    button.popup()
    wait_for(lambda: emoji.get_mapped() and bench.window.get_focus() is not field)
    emoji.emit("emoji-picked", "🎮")
    emoji.popdown()
    wait_for(lambda: not emoji.get_mapped() and bench.window.get_focus() is field)
    assert not wait(lambda: bench.window.get_focus() is not field, timeout=0.3)
    assert field.get_buffer().props.text == "🎮"


def test_what_is_typed_on_a_button_goes_to_the_message(bench):
    bench.turn_on()
    ana = bench.friend("Ana")
    page = bench.page
    page.open_conversation(ana.id)
    field = next(view for view in widgets(page, Gtk.TextView) if view.get_mapped())
    call = next(button for button in widgets(page, Gtk.Button) if button.get_tooltip_text() == "Call")
    wait_for(call.get_sensitive)
    typed: list = []
    keys = SimpleNamespace(forward=lambda widget: not typed.append(widget))
    none, control = Gdk.ModifierType(0), Gdk.ModifierType.CONTROL_MASK
    for key, state, taken in (
        (Gdk.KEY_a, none, True),
        (Gdk.KEY_A, Gdk.ModifierType.SHIFT_MASK, True),
        (Gdk.KEY_ccedilla, none, True),
        (Gdk.KEY_dead_acute, none, True),
        (Gdk.KEY_Multi_key, none, True),
        (Gdk.KEY_space, none, False),
        (Gdk.KEY_Return, none, False),
        (Gdk.KEY_Tab, none, False),
        (Gdk.KEY_c, control, False),
    ):
        typed.clear()
        assert call.grab_focus()
        assert page._typed(keys, key, state) is taken, Gdk.keyval_name(key)
        assert (typed == [field], bench.window.get_focus() is field) == (taken, taken), Gdk.keyval_name(key)
    field.grab_focus()
    assert not page._typed(keys, Gdk.KEY_a, none)  # GTK writes it there by itself


@pytest.mark.parametrize("name", ["Call", "Call with camera", "Send"])
def test_a_button_that_turns_off_does_not_lose_what_is_typed(bench, name):
    bench.turn_on()
    ana = bench.friend("Ana")
    bench.page.open_conversation(ana.id)
    field = next(view for view in widgets(bench.page, Gtk.TextView) if view.get_mapped())
    field.get_buffer().set_text("hi")
    wait_for(lambda: bench.button(name))
    button = bench.button(name)
    assert button.grab_focus()
    button.emit("clicked")
    wait_for(lambda: not button.get_sensitive())
    if name != "Send":
        assert bench.window.get_focus() is not field  # Enter held on the button would send the draft
        none = Gdk.ModifierType(0)
        keys = SimpleNamespace(forward=lambda _widget: True)
        assert not bench.page._typed(keys, Gdk.KEY_Return, none)
        dialog = Adw.Dialog(child=Gtk.Label(label="Settings"))
        dialog.present(bench.page)
        wait_for(dialog.get_mapped)
        bench.window.set_focus(None)
        assert not bench.page._typed(keys, Gdk.KEY_a, none)
        dialog.force_close()
        wait_for(lambda: bench.window.get_visible_dialog() is None)
        bench.window.set_focus(None)
        assert bench.page._typed(keys, Gdk.KEY_a, none)
    assert not wait(lambda: bench.window.get_focus() is not field, timeout=0.3)


def test_the_emoji_panel_leaves_the_keyboard_in_the_conversation_opened_next(bench):
    bench.turn_on()
    ana, bia = bench.friend("Ana"), bench.friend("Bia")
    bench.page.open_conversation(ana.id)
    button = next(button for button in widgets(bench.page, Gtk.MenuButton) if isinstance(button.get_popover(), Gtk.EmojiChooser))
    button.popup()
    wait_for(button.get_popover().get_mapped)
    bench.page.open_conversation(bia.id)
    wait_for(lambda: not button.get_popover().get_mapped())
    assert not wait(lambda: (focus := bench.window.get_focus()) is None or not focus.get_mapped(), timeout=0.3)


def test_the_page_listens_for_typing_at_the_window_it_is_in(bench):
    def listening() -> int:
        controllers = bench.window.observe_controllers()
        capture = Gtk.PropagationPhase.CAPTURE
        return sum(isinstance(each, Gtk.EventControllerKey) and each.get_propagation_phase() == capture for each in controllers)

    with_page = listening()
    bench.window.set_content(None)
    without_page = listening()
    bench.window.set_content(bench.page)
    assert (with_page, listening()) == (without_page + 1, without_page + 1)


def test_a_game_is_not_interrupted_and_a_notice_hides_the_text(bench, monkeypatch):
    said: list[str] = []
    monkeypatch.setattr(Gio.Notification, "set_body", lambda _notice, text: said.append(text))
    bench.turn_on()
    ana = bench.friend("Ana")
    bench.page._attention = lambda _words: None
    bench.notices.clear()
    bench.window.set_visible(False)
    bench.page.set_playing(True)
    ana.players.write(bench.page.my_id, "secret one")
    wait_for(lambda: bench.page.unread == 1)
    assert not bench.notices
    bench.page.set_playing(False)
    ana.players.write(bench.page.my_id, "secret two")
    wait_for(lambda: bench.notices)
    assert said and "secret" not in str(said)


def test_push_to_talk_never_opens_the_microphone_by_itself(bench):
    opened: list[bool] = []
    bench.turn_on()
    ana = bench.friend("Ana")
    bench.page.save_setting("push_to_talk", True)
    bench.page.open_conversation(ana.id)
    media = FakeMedia.set_microphone
    bench.page.players._media.set_microphone = lambda on: (opened.append(on), media(bench.media, on))
    bench.press("Call")
    wait_for(lambda: ana.call.state == "ringing")
    ana.players.accept_call()
    wait_for(lambda: bench.page.in_call and opened)
    bench.page.save_setting("push_to_talk", False)
    bench.press("Unmute")
    wait_for(lambda: not bench.page._call.muted)
    assert opened == [False, True]


def test_only_who_started_a_call_of_three_removes_someone(bench):
    bench.turn_on()
    ana, bia = bench.friend("Ana"), bench.friend("Bia")
    bench.call(ana)
    assert bench.button("Remove Ana from the call") is None
    bench.press("Leave call")
    wait_for(lambda: bench.page._call.state == ana.call.state == "idle")
    bench.call(ana, bia)
    bench.press("Remove Ana from the call")
    wait_for(lambda: ana.call.state == "idle")
    assert ana.call.ended == "removed"
    wait_for(lambda: bench.button("Remove Bia from the call") is None)
    assert bia.call.state == bench.page._call.state == "active"


class Picture:
    """A window that can be shown, standing in for a real one."""

    possible = True

    def __init__(self, _xid: int, *, ended) -> None:
        self.ended, self.closed = ended, False
        Picture.last = self

    def make(self) -> list:
        return []

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def showing(bench, monkeypatch):
    """A call of three in which this person chose a window and looks at it first."""
    monkeypatch.setattr(players_present, "on_x11", lambda: True)
    monkeypatch.setattr(players_present.PresentDialog, "_x11_windows", staticmethod(lambda: [(7, "Family photos")]))
    monkeypatch.setattr(players_present.capture, "X11WindowPicture", Picture)
    bench.turn_on()
    bench.ana, bench.bia = bench.friend("Ana"), bench.friend("Bia")
    bench.call(bench.ana, bench.bia)
    bench.press("Show my screen")
    row = next(row for row in widgets(bench.window, Adw.ActionRow) if row.get_title() == "Family photos")
    row.activate()
    wait_for(lambda: bench.media.screen)
    return bench


def test_nobody_sees_a_window_before_start_showing(showing):
    assert not showing.page._call.presenting
    assert not showing.ana.call.presenter
    showing.page._present.dialog.force_close()
    wait_for(lambda: not showing.media.screen)
    assert Picture.last.closed


def test_who_may_watch_changes_while_showing(showing):
    page, ana, bia = showing.page, showing.ana, showing.bia
    page._present._go.set_sensitive(True)
    showing.press("Start showing")
    wait_for(lambda: ana.call.presenter == bia.call.presenter == page.my_id)
    ana.players.watch(True)
    bia.players.watch(True)
    wait_for(lambda: showing.media.viewers == {ana.id, bia.id})
    check = next(check for check in widgets(page.panel, Gtk.CheckButton) if check.get_label() == "Ana" and check.get_mapped())
    assert check.get_active()
    check.set_active(False)
    wait_for(lambda: showing.media.viewers == {bia.id})
    assert page._call.presenting


def test_a_closed_window_ends_what_is_shown_and_says_so(showing):
    page = showing.page
    page._present._go.set_sensitive(True)
    showing.press("Start showing")
    wait_for(lambda: showing.ana.call.presenter == page.my_id)
    Picture.last.ended()
    wait_for(lambda: not showing.ana.call.presenter)
    assert not showing.media.screen and page._call.state == "active"
    assert page._told.get_revealed()


def test_the_end_of_the_call_lets_go_of_a_window_being_looked_at(showing):
    showing.page.leave_call()
    wait_for(lambda: Picture.last.closed)
    assert not showing.page._present
    wait_for(lambda: not list(widgets(showing.window, Adw.Dialog)))


def test_a_window_without_picture_leads_back_to_the_others(showing):
    present = showing.page._present
    showing.page.source_ended("screen", "failed")
    wait_for(lambda: list(widgets(present.dialog, Adw.Banner)))
    assert Picture.last.closed and present._navigation.get_visible_page().get_title() == "Show my screen"
    assert not showing.page._told.get_revealed()
