"""What the Players pages say about a player, a message or a call. No widgets."""

from __future__ import annotations

from big_remote_play.players.calls import CallView
from big_remote_play.players.session import Overview, PlayerView
from big_remote_play.players.store import DELIVERED, FAILED, MISSED, PARTLY, SENT, WAITING, ChatMessage
from big_remote_play.utils.i18n import _, ngettext


def presence(view: PlayerView) -> str:
    if view.player.blocked:
        return _("Blocked")
    if view.online:
        return _("Online")
    return {
        "no-route": _("Not reachable from this network"),
        "removed": _("Removed you from their players"),
        "version": _("Needs an update of Big Remote Play"),
    }.get(view.problem, _("Offline"))


def conversation_name(overview: Overview, conversation: str) -> str:
    view = overview.player(conversation)
    if view is not None:
        return view.player.name
    group = overview.group(conversation)
    return group.name if group is not None else ""


def same_name(overview: Overview, view: PlayerView) -> bool:
    """Whether someone else uses this name too, so that the device has to be told as well."""
    return any(other.player.name.casefold() == view.player.name.casefold() and other.player.id != view.player.id for other in overview.players)


def message_state(message: ChatMessage) -> str:
    return {
        # TRANSLATORS: state of a chat message: the other device is offline, it will be sent later.
        WAITING: _("Waiting to be sent"),
        # TRANSLATORS: state of a chat message: it left this computer, but no device confirmed it.
        SENT: _("Sent"),
        PARTLY: _("Sent"),
        MISSED: _("Sent"),
        # TRANSLATORS: state of a chat message: it arrived on the other device. It does not say that anyone read it.
        DELIVERED: _("Delivered"),
        FAILED: _("Not sent"),
    }.get(message.state, "")


def pair_problem(reason: str) -> str:
    return {
        "damaged": _("This is not a complete invitation. Copy all of it and try again."),
        "newer": _("This invitation needs a newer version of Big Remote Play."),
        "version": _("One of the two devices needs an update of Big Remote Play."),
        "own": _("This invitation was made on this computer. Send it to the other person."),
        "unknown": _("This invitation was cancelled. Ask for a new one."),
        "used": _("This invitation was used already. Ask for a new one."),
        "expired": _("This invitation expired. Ask for a new one."),
        "declined": _("The other person did not accept."),
        "busy": _("The other device is answering another request. Try again in a moment."),
    }.get(reason, _("The other device could not be reached. Both must be on the same network or private network, with Big Remote Play open."))


def call_ended(reason: str) -> str:
    """Why a call ended, or ``""`` when nobody has to be told."""
    return {
        "declined": _("The call was declined."),
        "missed": _("Nobody answered the call."),
        "busy": _("The other person is in another call."),
        "unreachable": _("The other person cannot be reached now."),
        "elsewhere": _("The call was answered on another device."),
        "removed": _("You were removed from the call."),
        "full": _("The call is full."),
        "ended": _("The call is over."),
        "unknown": _("The call is over."),
        "lost": _("The connection of the call was lost."),
    }.get(reason, "")


def source_problem(kind: str, reason: str) -> str:
    if reason == "call-over":
        return _("The call is over.")
    return {
        "voice": _("The microphone stopped working. Check it and turn it on again."),
        "camera": _("The camera could not be used. Another program may have it open."),
        "screen": _("Your screen is no longer shown: the window was closed or the permission ended."),
        "call": _("This computer could not start the sound of the call."),
        "speaker": _("The voices of the call stopped. Check the speaker, then leave the call and enter it again."),
    }.get(kind, "")


def call_state(view: CallView) -> str:
    if view.state == "calling":
        return _("Calling…")
    if view.state == "ringing":
        return _("Is calling you")
    if view.reconnecting:
        return _("Connection lost. Trying again…")
    joined = 1 + sum(1 for member in view.members if member.joined)
    if joined == 1:
        return _("Waiting for others")
    # TRANSLATORS: how many people take part in the call, including this person.
    return ngettext("{count} in the call", "{count} in the call", joined).format(count=joined)
