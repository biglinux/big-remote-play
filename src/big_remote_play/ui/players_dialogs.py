"""The dialogs of the Players page: inviting, details of a player or group, and the choices kept for calls."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from big_remote_play.players import protocol
from big_remote_play.players.session import Overview, PlayerView
from big_remote_play.players.store import Group
from big_remote_play.utils.i18n import _
from big_remote_play.utils.qr import QrTooLong

from .components import note, preferences_dialog, set_row_icon, wrapping_button
from .network_common import qr_code
from .players_words import pair_problem, presence

if TYPE_CHECKING:
    from .players_page import PlayersPage


def spaced(code: str) -> str:
    """A safety code as people read it aloud."""
    return f"{code[:3]} {code[3:]}"


class _NaturalWidth(Gtk.LayoutManager):
    """Its one child asks for ``width`` and still fits a narrower window; a dialog that follows its content ignores ``content_width``."""

    def __init__(self, width: int) -> None:
        super().__init__()
        self._width = width

    def do_get_request_mode(self, _widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, widget: Gtk.Widget, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        least, natural, _least_baseline, _baseline = widget.get_first_child().measure(orientation, for_size)
        if orientation == Gtk.Orientation.HORIZONTAL:
            natural = max(natural, self._width)
        return least, natural, -1, -1

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, baseline: int) -> None:
        widget.get_first_child().allocate(width, height, baseline, None)


def _sheet(title: str, box: Gtk.Box, *, width: int = 460) -> Adw.Dialog:
    toolbar = Adw.ToolbarView()
    toolbar.add_top_bar(Adw.HeaderBar())
    scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True, child=box)
    toolbar.set_content(scroll)
    dialog = Adw.Dialog(title=title, child=Adw.Bin(child=toolbar, layout_manager=_NaturalWidth(width)), follows_content_size=True)
    dialog.add_css_class("brp-dialog")
    return dialog


def _column() -> Gtk.Box:
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, margin_top=12, margin_bottom=24, margin_start=20, margin_end=20)


def _text(words: str, *classes: str, **properties: Any) -> Gtk.Label:
    label = Gtk.Label(label=words, wrap=True, **properties)
    for name in classes:
        label.add_css_class(name)
    return label


class InviteDialog:
    """An invitation for one person, as a code to scan and a text to send."""

    def __init__(self, page: PlayersPage) -> None:
        self._players = page.players
        self._invite: protocol.Invite | None = None
        self._box = _column()
        self._box.append(Adw.Spinner(height_request=48))
        self.dialog = _sheet(_("Invite someone"), self._box)
        self.dialog.present(page)
        self._players.invite(self._made)

    def _made(self, invite: protocol.Invite | None) -> None:
        self._box.remove(self._box.get_first_child())
        if invite is None:
            self._box.append(_text(_("This computer is not on a network that others can reach. Connect it to a network or open Connect your devices."), justify=Gtk.Justification.CENTER))
            return
        self._invite = invite
        link = invite.to_uri()
        self._box.append(_text(_("Send this invitation to one person, or let their phone scan it. It works once, for 15 minutes, while Big Remote Play is open here."), xalign=0))
        try:
            self._box.append(qr_code(link, size=280, description=_("QR code of the invitation")))
        except QrTooLong:
            pass  # many networks: the text below has all of them
        copy = wrapping_button(_("Copy invitation"), halign=Gtk.Align.CENTER)
        copy.add_css_class("suggested-action")
        copy.add_css_class("pill")
        copy.connect("clicked", lambda button: (button.get_clipboard().set(link), button.get_child().set_label(_("Copied"))))
        self._box.append(copy)
        self._box.append(note(_("Both people see the same six digits before anything is accepted, and you confirm on this computer.")))
        cancel = wrapping_button(_("Cancel this invitation"), halign=Gtk.Align.CENTER)
        cancel.add_css_class("flat")
        cancel.connect("clicked", lambda *_args: (self._players.revoke(invite.id), self.dialog.close()))
        self._box.append(cancel)
        copy.grab_focus()


class AcceptInviteDialog:
    """Use an invitation that someone sent."""

    def __init__(self, page: PlayersPage, text: str = "") -> None:
        self._page, self._players = page, page.players
        self._box = _column()
        group = Adw.PreferencesGroup(description=_("Paste the invitation you received."))
        self._entry = Adw.EntryRow(title=_("Invitation"))
        self._entry.set_text(text)
        self._entry.connect("changed", lambda _entry: self._problem.set_visible(False))
        self._entry.connect("entry-activated", lambda _entry: self._begin())
        group.add(self._entry)
        self._box.append(group)
        self._problem = _text("", "error", xalign=0, visible=False)
        self._box.append(self._problem)
        self._code = _text("", "title-1", "numeric", visible=False)
        self._told = _text("", visible=False, justify=Gtk.Justification.CENTER)
        self._box.append(self._told)
        self._box.append(self._code)
        self._go = wrapping_button(_("Continue"), halign=Gtk.Align.CENTER)
        self._go.add_css_class("suggested-action")
        self._go.add_css_class("pill")
        self._go.connect("clicked", lambda _button: self._begin())
        self._box.append(self._go)
        self._open = True
        self.dialog = _sheet(_("Use an invitation"), self._box)
        self.dialog.connect("closed", lambda _dialog: self._closed())
        self.dialog.present(page)
        self._entry.grab_focus()

    def _closed(self) -> None:
        self._open = False
        self._players.cancel_invite()

    def _begin(self) -> None:
        text = self._entry.get_text().strip()
        if not text or not self._go.get_sensitive():
            return
        self._entry.set_editable(False)
        self._go.set_sensitive(False)
        self._told.set_label(_("Connecting…"))
        self._told.set_visible(True)
        self._players.accept_invite(text, self._waiting, self._done)

    def _waiting(self, name: str, code: str) -> None:
        # TRANSLATORS: {name} is the person who made the invitation.
        self._told.set_label(_("{name} must accept now. Check together that both screens show these digits:").format(name=name))
        self._code.set_label(spaced(code))
        self._code.set_visible(True)
        self._page.announce(f"{self._told.get_label()} {' '.join(code)}", Gtk.AccessibleAnnouncementPriority.MEDIUM)

    def _done(self, device: str, reason: str) -> None:
        if not self._open:
            return
        if not reason:
            self.dialog.close()
            self._page.open_conversation(device)
            return
        self._told.set_visible(False)
        self._code.set_visible(False)
        self._entry.set_editable(True)
        self._go.set_sensitive(True)
        self._problem.set_label(pair_problem(reason))
        self._problem.set_visible(True)
        self._entry.grab_focus()
        self._page.announce(self._problem.get_label(), Gtk.AccessibleAnnouncementPriority.MEDIUM)


def pair_request_dialog(name: str, device: str, code: str, answer: Callable[[bool], object]) -> Adw.AlertDialog:
    """Someone uses an invitation made here: accept only the person who was invited."""
    # TRANSLATORS: {name} is the person's name and {device} their device, as they typed them.
    body = _("{name} ({device}) uses your invitation. Accept only if their screen shows the same digits.").format(name=name, device=device)
    words, digits = _text(body, justify=Gtk.Justification.CENTER), _text(spaced(code), "title-1", "numeric")
    digits.update_property([Gtk.AccessibleProperty.LABEL], [" ".join(code)])
    column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
    column.append(words)
    column.append(digits)
    dialog = Adw.AlertDialog(heading=_("Accept this player?"), extra_child=column)
    # A screen reader says the digits together with the question: they are what has to be compared.
    dialog.update_relation([Gtk.AccessibleRelation.DESCRIBED_BY], [Gtk.AccessibleList.new_from_list([words, digits])])
    dialog.add_response("refuse", _("Reject"))
    dialog.add_response("accept", _("Accept"))
    dialog.set_response_appearance("accept", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_close_response("refuse")
    dialog.connect("response", lambda _dialog, response: answer(response == "accept"))
    return dialog


def confirm(parent: Gtk.Widget, heading: str, body: str, action: str, then: Callable[[], object]) -> None:
    dialog = Adw.AlertDialog(heading=heading, body=body, heading_use_markup=False, body_use_markup=False)
    dialog.add_response("cancel", _("Cancel"))
    dialog.add_response("go", action)
    dialog.set_response_appearance("go", Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.set_default_response("cancel")
    dialog.set_close_response("cancel")
    dialog.connect("response", lambda _dialog, response: then() if response == "go" else None)
    dialog.present(parent)


def _button_row(title: str, action: Callable[[], object], *, destructive: bool = False) -> Adw.ButtonRow:
    row = Adw.ButtonRow(title=title, use_underline=False)
    if destructive:
        row.add_css_class("destructive-action")
    row.connect("activated", lambda _row: action())
    return row


def player_dialog(page: PlayersPage, view: PlayerView, overview: Overview) -> Adw.PreferencesDialog:
    players, player = page.players, view.player
    about = Adw.PreferencesGroup()
    for title, text in (
        (_("Device"), player.device or player.platform),
        (_("State"), presence(view)),
        # TRANSLATORS: six digits that are the same on both devices when nobody is in between.
        (_("Security digits"), spaced(protocol.safety_code(overview.my_id, player.id))),
    ):
        row = Adw.ActionRow(title=title, subtitle=text, use_markup=False, subtitle_selectable=True)
        row.add_css_class("property")
        about.add(row)

    others = [other for other in overview.players if other.player.id != player.id]
    if others:
        names = Gtk.StringList.new([_("No"), *(f"{other.player.name} · {other.player.device}" for other in others)])
        same = Adw.ComboRow(title=_("Another device of someone here"), subtitle=_("Their devices ring together, and the first to answer takes the call."), model=names)
        same.set_selected(next((index + 1 for index, other in enumerate(others) if other.player.person == player.person), 0))
        same.connect("notify::selected", lambda row, _property: players.same_person(player.id, others[row.get_selected() - 1].player.id if row.get_selected() else ""))
        about.add(same)

    actions = Adw.PreferencesGroup()
    dialog = preferences_dialog(player.name, [about, actions], height=460)

    def change(work: Callable[[], object]) -> None:
        dialog.close()
        work()

    if player.blocked:
        actions.add(_button_row(_("Unblock"), lambda: change(lambda: players.block(player.id, False))))
    else:
        actions.add(_button_row(_("Block"), lambda: change(lambda: players.block(player.id, True))))
    actions.add(
        _button_row(
            _("Remove"),
            lambda: confirm(
                dialog,
                _("Remove {name}?").format(name=player.name),
                _("They can no longer write, call or see your screen. The messages with them are deleted from this computer. A new invitation is needed to talk again."),
                _("Remove"),
                lambda: change(lambda: players.remove_player(player.id)),
            ),
            destructive=True,
        )
    )
    return dialog


def _checks(views: Iterable[PlayerView]) -> tuple[Adw.PreferencesGroup, Callable[[], list[str]], list[Gtk.CheckButton]]:
    group = Adw.PreferencesGroup()
    chosen: dict[str, Gtk.CheckButton] = {}
    for view in views:
        check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        row = Adw.ActionRow(title=view.player.name, subtitle=f"{view.player.device} · {presence(view)}", use_markup=False, activatable_widget=check)
        row.add_prefix(check)
        group.add(row)
        chosen[view.player.id] = check
    return group, lambda: [device for device, check in chosen.items() if check.get_active()], list(chosen.values())


def new_group_dialog(page: PlayersPage, overview: Overview) -> Adw.Dialog:
    box = _column()
    names = Adw.PreferencesGroup()
    entry = Adw.EntryRow(title=_("Name of the group"), max_length=protocol.MAX_NAME)
    names.add(entry)
    box.append(names)
    group, chosen, checks = _checks(view for view in overview.players if not view.player.blocked)
    group.set_title(_("Who to invite"))
    box.append(group)
    create = wrapping_button(_("Create group"), halign=Gtk.Align.CENTER, sensitive=False)
    create.add_css_class("suggested-action")
    create.add_css_class("pill")
    box.append(create)
    dialog = _sheet(_("New group"), box)

    def look(*_signal: object) -> None:
        create.set_sensitive(bool(entry.get_text().strip()) and 0 < len(chosen()) < protocol.MAX_MEMBERS)

    entry.connect("changed", look)
    for check in checks:
        check.connect("toggled", look)
    create.connect("clicked", lambda _button: (page.players.create_group(entry.get_text().strip(), chosen()), dialog.close()))
    return dialog


def group_dialog(page: PlayersPage, group: Group, overview: Overview) -> Adw.PreferencesDialog:
    players, mine = page.players, group.owner == overview.my_id
    people = Adw.PreferencesGroup(title=_("Members"))
    for member in group.members:
        text = _("Keeps the group on this device") if member["id"] == group.owner else member.get("device", "")
        row = Adw.ActionRow(title=_("You") if member["id"] == overview.my_id else member["name"], subtitle=text, use_markup=False)
        if mine and member["id"] != overview.my_id:
            remove = Gtk.Button(label=_("Remove"), valign=Gtk.Align.CENTER)
            remove.add_css_class("flat")
            remove.connect("clicked", lambda _button, device=member["id"], row=row: (players.remove_from_group(group.id, device), people.remove(row)))
            row.add_suffix(remove)
        people.add(row)
    groups = [people]
    members = {member["id"] for member in group.members}
    others = [view for view in overview.players if view.player.id not in members and not view.player.blocked]
    if mine and others:
        add, chosen, _boxes = _checks(others)
        add.set_title(_("Who to invite"))
        add.add(_button_row(_("Send invitation"), lambda: (players.invite_to_group(group.id, chosen()), dialog.close())))
        groups.append(add)
    end = Adw.PreferencesGroup()
    groups.append(end)
    dialog = preferences_dialog(group.name, groups)
    body = _("You keep this group: leaving ends it for everyone.") if mine else _("You can come back only with a new invitation.")
    end.add(
        _button_row(
            _("Leave the group"), lambda: confirm(dialog, _("Leave {name}?").format(name=group.name), body, _("Leave"), lambda: (players.leave_group(group.id), dialog.close())), destructive=True
        )
    )
    return dialog


KEEP_DAYS = (0, 30, 90)


def settings_dialog(page: PlayersPage) -> Adw.PreferencesDialog:
    """What this person is called, what notifications say and what the call uses."""
    settings, save = page.settings, page.save_setting

    def switch(key: str, title: str, subtitle: str) -> Adw.SwitchRow:
        row = Adw.SwitchRow(title=title, subtitle=subtitle, active=bool(settings()[key]))
        row.connect("notify::active", lambda row, _property: save(key, row.get_active()))
        return row

    you = Adw.PreferencesGroup()
    name = Adw.EntryRow(title=_("Your name for other players"), text=settings()["name"], max_length=protocol.MAX_NAME, show_apply_button=True)
    name.connect("apply", lambda row: save("name", row.get_text().strip()) if row.get_text().strip() else None)
    you.add(name)
    you.add(
        switch("discoverable", _("Found by your players on this network"), _("Announces this computer to the local network, without your name, so that your players find it when its address changes."))
    )

    told = Adw.PreferencesGroup(title=_("Notifications"))
    told.add(switch("quiet_in_game", _("Do not disturb during the game"), _("Messages arrive in silence while a game is shared or played here. Calls still show a notification.")))
    told.add(switch("previews", _("Show the text of messages"), _("Otherwise notifications only say who wrote.")))

    keep = Adw.ComboRow(title=_("Keep messages"), subtitle=_("Only on this computer."), model=Gtk.StringList.new([_("Until I delete them"), _("30 days"), _("90 days")]))
    keep.set_selected(KEEP_DAYS.index(settings()["keep_days"]) if settings()["keep_days"] in KEEP_DAYS else 0)
    keep.connect("notify::selected", lambda row, _property: save("keep_days", KEEP_DAYS[row.get_selected()]))
    history = Adw.PreferencesGroup(title=_("Messages"))
    history.add(keep)

    end = Adw.PreferencesGroup()
    dialog = preferences_dialog(_("Players"), [you, told, call_group(page), history, end], height=640)
    dialog.connect("closed", lambda _dialog: page.players.keep_days_changed())  # not at each choice: a wrong one would delete messages
    end.add(_button_row(_("Turn off players"), lambda: (dialog.close(), page.turn_off()), destructive=True))
    return dialog


def call_group(page: PlayersPage) -> Adw.PreferencesGroup:
    """Microphone, speaker and volume of the call. The game's own sound settings are others."""
    group = Adw.PreferencesGroup(title=_("Calls"), description=_("These choices are only for the call. The sound of the game does not change."))
    combos = {}
    for key, title, icon in (("microphone", _("Microphone"), "brp-audio-input-microphone-symbolic"), ("speaker", _("Voices play on"), "brp-audio-speakers-symbolic")):
        combos[key] = Adw.ComboRow(title=title, subtitle=_("Loading…"), sensitive=False, use_markup=False)
        set_row_icon(combos[key], icon)
        group.add(combos[key])

    def fill(devices: dict[str, list[tuple[str, str]]] | None) -> None:
        for key, row in combos.items():
            chosen = page.settings()[key]
            found = [("", _("System choice")), *(devices or {}).get(key, [])]
            if chosen and chosen not in [name for name, _title in found]:
                found.append((chosen, _("Not connected now")))
            row.set_model(Gtk.StringList.new([title for _name, title in found]))
            row.set_selected([name for name, _title in found].index(chosen))
            row.set_subtitle("")
            row.set_sensitive(True)
            row.connect("notify::selected", lambda row, _property, key=key, found=found: page.save_setting(key, found[row.get_selected()][0]))

    page.read_sound_devices(fill)

    volume = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 150, 5)
    volume.set_value(page.settings()["volume"] * 100)
    volume.set_hexpand(True)
    volume.set_size_request(160, -1)
    volume.update_property([Gtk.AccessibleProperty.LABEL], [_("Volume of the voices")])
    volume.connect("value-changed", lambda scale: page.save_setting("volume", scale.get_value() / 100))
    loud = Adw.ActionRow(title=_("Volume of the voices"))
    set_row_icon(loud, "brp-audio-volume-high-symbolic")
    loud.add_suffix(volume)
    group.add(loud)

    talk = Adw.SwitchRow(title=_("Push to talk"), subtitle=_("The microphone is open only while you hold the button of the call, or the space bar on it."), active=page.settings()["push_to_talk"])
    talk.connect("notify::active", lambda row, _property: page.save_setting("push_to_talk", row.get_active()))
    group.add(talk)
    return group
