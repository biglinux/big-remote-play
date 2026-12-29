"""Messages between players and in groups.

A message counts as delivered once the other device stored it and said so. A
group is kept by the device that made it: members send to that device, which
passes messages on to the members it still accepts. Being removed therefore
takes effect at once, and members never need to know each other's devices.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Protocol

from big_remote_play.players import protocol, store
from big_remote_play.players.store import ChatMessage, Group, Player, Store

CLOCK_TOLERANCE_MS = 2 * 60 * 1000
BATCH = 50  # of what waited for a device, sent at once; the next follows when it confirmed the last

Message = dict[str, Any]


class Post(Protocol):
    def online(self, device: str) -> bool: ...

    def send(self, device: str, message: Message) -> bool: ...

    def mark(self, device: str, mark: str) -> None: ...


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def _group_message(group: Group) -> Message:
    return {"t": "group", "id": group.id, "name": group.name, "rev": group.rev, "members": list(group.members)}


class Chat:
    """Conversations of this device. ``changed(conversation)``, ``arrived(message)`` and ``no_room(conversation)`` tell the window."""

    def __init__(
        self,
        me: Callable[[], dict[str, str]],
        kept: Store,
        post: Post,
        *,
        changed: Callable[[str], None],
        arrived: Callable[[ChatMessage], None],
        no_room: Callable[[str], None],
        clock: Callable[[], int] = now_ms,
    ) -> None:
        self._me = me  # {"id", "name", "device"}
        self._store = kept
        self._post = post
        self._changed = changed
        self._arrived = arrived
        self._no_room = no_room
        self._clock = clock
        self._backlog: dict[str, ChatMessage] = {}  # device -> the message whose confirmation brings the next batch

    @property
    def my_id(self) -> str:
        return self._me()["id"]

    def _recipients(self, conversation: str) -> list[str]:
        group = self._store.group(conversation)
        if group is None:
            return [conversation]
        if group.owner == self.my_id:
            return [member["id"] for member in group.members if member["id"] != self.my_id]
        return [group.owner]

    def _may_write(self, conversation: str) -> bool:
        group = self._store.group(conversation)
        if group is not None:
            keeper = self._store.player(group.owner)
            return group.state == "joined" and (keeper is None or not keeper.blocked)
        player = self._store.player(conversation)
        return player is not None and not player.blocked

    def _with_room(self, devices: list[str]) -> list[str]:
        """A device that has been away for too long misses what is new; the others do not wait for it."""
        return [device for device in devices if not self._store.queue_full(device)]

    def _addressed(self, conversation: str) -> tuple[list[str], str]:
        """Who gets a message written now, and the state it begins with."""
        wanted = self._recipients(conversation)
        recipients = self._with_room(wanted)
        if len(recipients) == len(wanted):
            return recipients, store.WAITING if wanted else store.DELIVERED
        return recipients, store.MISSED if recipients else store.FAILED

    # Sending

    def write(self, conversation: str, text: str, reply_to: str = "") -> ChatMessage | None:
        """Store ``text`` for :meth:`send`; ``None`` when there is nothing to send or nobody to send it to."""
        text = protocol.clean_text(text)
        if not text or not self._may_write(conversation):
            return None
        recipients, state = self._addressed(conversation)
        if state == store.FAILED:
            self._no_room(conversation)
        now = self._clock()
        return self._store.add_message(ChatMessage(0, conversation, secrets.token_hex(16), "", "", text, now, now, reply_to, state), recipients)

    def send(self, message: ChatMessage) -> None:
        """Let a message just written leave; what fails here leaves with the queue."""
        try:
            for device in self._recipients(message.conversation):
                if self._store.still_queued(message.seq, device):
                    self._deliver_in_turn(device, message)
        finally:
            self._changed(message.conversation)

    def write_again(self, seq: int) -> None:
        message = self._store.message(seq)
        if message is None or message.state != store.FAILED or message.author or not self._may_write(message.conversation):
            return
        recipients, state = self._addressed(message.conversation)
        if state == store.FAILED:
            self._no_room(message.conversation)
            return
        message = replace(message, state=state)
        self._store.retry(message, recipients)
        for device in recipients:
            self._deliver(device, message)
        self._changed(message.conversation)

    def _deliver_in_turn(self, device: str, message: ChatMessage) -> None:
        """Send a new message now, or with what still waits before it."""
        if device not in self._backlog:
            self._deliver(device, message)

    def _deliver(self, device: str, message: ChatMessage) -> None:
        in_group = message.conversation != device
        group = self._store.group(message.conversation) if in_group else None
        wire: Message = {"t": "msg", "id": message.id, "conv": message.conversation if in_group else "direct", "text": message.text, "at": message.at}
        if message.reply_to:
            wire["re"] = message.reply_to
        if group is not None and group.owner == self.my_id:
            me = self._me()
            known = {member["id"]: member for member in group.members}.get(message.author, {"device": ""})
            wire["from"] = {"id": message.author, "name": message.author_name, "device": known["device"]} if message.author else {key: me[key] for key in ("id", "name", "device")}
        if self._post.send(device, wire) and message.state == store.WAITING and not message.author:
            self._store.set_state(message.seq, store.SENT)

    def end_groups_without_me(self) -> None:
        """A device that started over is in none of the groups of its old key: nothing written there would arrive."""
        for group in self._store.groups():
            if group.state == "joined" and not self._is_member(group, self.my_id):
                for member in group.members:
                    self.stop_delivery(member["id"], group.id)
                self.stop_delivery(group.owner, group.id)
                self._turned_away(group)

    def online(self, device: str) -> None:
        """``device`` is back: groups first, so that it accepts the messages after them."""
        for group in self._store.groups():
            if group.owner == self.my_id and any(member["id"] == device for member in group.members):
                self._post.send(device, _group_message(group))
            elif group.owner == self.my_id and self._store.invited(group.id, device):
                self._post.send(device, {"t": "group.invite", "id": group.id, "name": group.name})
            elif group.owner == device and group.state == "joining":
                self._post.send(device, {"t": "group.join", "id": group.id})
        for group_id in self._store.refused(device):
            known = self._store.group(group_id)
            if known is not None and known.state != "ended":
                self._store.end_refusal(group_id, device)  # an older version of this program took the invitation up
            else:
                self._tell_refusal(device, group_id)
        self._deliver_queued(device, 0)

    def _deliver_queued(self, device: str, after: int) -> None:
        batch = self._store.queued(device, after, BATCH)
        if len(batch) == BATCH:
            self._backlog[device] = batch[-1]
        else:
            self._backlog.pop(device, None)
        for message in batch:
            self._deliver(device, message)
        for conversation in {message.conversation for message in batch}:
            self._changed(conversation)

    # Receiving

    def said(self, device: str, message: Message) -> None:
        kind = message["t"]
        if kind == "msg":
            self._message(device, message)
        elif kind == "msg.ok":
            for item in message["ids"]:
                self._settle(self._store.delivered(device, item), stored=True)
                self._go_on(device, item)
        elif kind == "msg.no":
            for conversation in self._settle(self._store.delivered(device, message["id"]), stored=False):
                self._ended(device, conversation)
            self._go_on(device, message["id"])
        elif kind == "group.invite":
            self._invited(device, message)
        elif kind == "group":
            self._group_changed(device, message)
        elif kind == "group.gone":
            self._ended(device, message["id"])
        elif kind in ("group.join", "group.leave"):
            self._answered(device, message["id"], joined=kind == "group.join")

    def _ended(self, owner: str, group_id: str) -> None:
        """``owner`` closed the group or removed this device: what was said stays readable until the person deletes it."""
        group = self._store.group(group_id)
        if group is None or group.owner != owner:
            return
        self.stop_delivery(owner, group_id)
        self._turned_away(group)

    def _turned_away(self, group: Group) -> None:
        """Not in the group: what was said while this device was in it stays, a mere invitation does not."""
        if group.members:
            self._store.save_group(replace(group, state="ended"))
        else:
            self._store.remove_group(group.id)
        self._changed(group.id)

    def stop_delivery(self, device: str, conversation: str | None = None) -> None:
        """Nothing more leaves for ``device`` (in ``conversation``), and what waited for it says so."""
        self._settle(self._store.stop_delivery(device, conversation), stored=False)

    def _settle(self, messages: list[int], *, stored: bool) -> list[str]:
        """One device stored these messages, or never will: the conversations of those written here."""
        conversations = set()
        for seq in messages:
            message = self._store.message(seq)
            if message is None or message.author:
                continue
            reached = stored or message.state == store.PARTLY
            if message.state == store.MISSED:
                pass  # whoever had no room for it will never get it
            elif not self._store.still_queued(seq):
                self._store.set_state(seq, store.DELIVERED if reached else store.FAILED)
            elif reached:
                self._store.set_state(seq, store.PARTLY)
            conversations.add(message.conversation)
        for conversation in conversations:
            self._changed(conversation)
        return list(conversations)

    def _go_on(self, device: str, answered: str) -> None:
        last = self._backlog.get(device)
        if last is not None and last.id == answered:
            self._deliver_queued(device, last.seq)

    def _message(self, device: str, message: Message) -> None:
        player = self._store.player(device)
        if player is None:
            return
        author, name, conversation = device, player.name, device
        group = None
        if message["conv"] != "direct":
            group = self._store.group(message["conv"])
            allowed = group is not None and group.state == "joined" and (group.owner == device or (group.owner == self.my_id and self._is_member(group, device)))
            if group is None or not allowed:
                self._post.send(device, {"t": "msg.no", "id": message["id"], "reason": "not-member"})
                return
            conversation = group.id
            if group.owner == device and "from" in message:
                author, name = message["from"]["id"], protocol.clean_name(message["from"]["name"])
        if author == self.my_id:
            self._post.send(device, {"t": "msg.ok", "ids": [message["id"]]})
            return
        now = self._clock()
        at = message["at"] if message["at"] <= now + CLOCK_TOLERANCE_MS else now
        others = self._with_room([member["id"] for member in group.members if member["id"] not in (self.my_id, author)]) if group is not None and group.owner == self.my_id else []
        text = protocol.clean_text(message["text"])
        stored = self._store.add_message(ChatMessage(0, conversation, message["id"], author, name, text, at, now, message.get("re", ""), store.UNREAD), others) if text else None
        self._post.send(device, {"t": "msg.ok", "ids": [message["id"]]})
        if stored is None:
            return
        for other in others:
            self._deliver_in_turn(other, stored)
        self._changed(conversation)
        self._arrived(stored)

    @staticmethod
    def _is_member(group: Group, device: str) -> bool:
        return any(member["id"] == device for member in group.members)

    # Groups

    def create_group(self, name: str) -> Group | None:
        name = protocol.clean_name(name)
        if not name:
            return None
        me = self._me()
        group = Group(secrets.token_hex(16), name, me["id"], 1, "joined", ({key: me[key] for key in ("id", "name", "device")},))
        self._store.save_group(group)
        self._changed(group.id)
        return group

    def invite_to_group(self, group_id: str, player: Player) -> bool:
        """Ask ``player`` to join, now or when it is back; it becomes a member when it accepts."""
        group = self._store.group(group_id)
        if group is None or group.owner != self.my_id or player.blocked or self._is_member(group, player.id) or len(group.members) >= protocol.MAX_MEMBERS:
            return False
        self._store.invite(group.id, player.id)
        self._post.send(player.id, {"t": "group.invite", "id": group.id, "name": group.name})
        return True

    def _answered(self, device: str, group_id: str, *, joined: bool) -> None:
        group = self._store.group(group_id)
        player = self._store.player(device)
        if group is None or group.owner != self.my_id or player is None:
            return
        if joined and not self._is_member(group, device):
            if not self._store.invited(group_id, device) or len(group.members) >= protocol.MAX_MEMBERS:
                self._post.send(device, {"t": "group.gone", "id": group_id})
                return
            self._change_members(group, (*group.members, {"id": device, "name": player.name, "device": player.device}))
        elif not joined and self._is_member(group, device):
            self.remove_member(group_id, device)
        self._store.end_invitation(group_id, device)

    def _change_members(self, group: Group, members: tuple[dict, ...]) -> None:
        group = replace(group, members=members, rev=group.rev + 1)
        self._store.save_group(group)
        for member in members:
            if member["id"] != self.my_id:
                self._post.send(member["id"], _group_message(group))
        self._changed(group.id)

    def remove_member(self, group_id: str, device: str) -> None:
        group = self._store.group(group_id)
        if group is None or group.owner != self.my_id or device == self.my_id:
            return
        self.stop_delivery(device, group_id)
        self._post.send(device, {"t": "group.gone", "id": group_id})
        self._change_members(group, tuple(member for member in group.members if member["id"] != device))

    def shut_out(self, group_id: str, device: str) -> None:
        """Neither a member nor invited any more."""
        self._store.end_invitation(group_id, device)
        group = self._store.group(group_id)
        if group is not None and self._is_member(group, device):
            self.remove_member(group_id, device)

    def leave_group(self, group_id: str) -> None:
        """Leave it, or end it for everyone when this device keeps it."""
        group = self._store.group(group_id)
        if group is None:
            return
        if group.owner == self.my_id:
            for member in group.members:
                if member["id"] != self.my_id:
                    self._post.send(member["id"], {"t": "group.gone", "id": group_id})
        elif group.state != "ended":
            self._refuse(group)
        self._store.remove_group(group_id)
        self._changed(group_id)

    def _refuse(self, group: Group) -> None:
        """Out of ``group``, or never in it."""
        if group.state != "joined":  # a member's keeper announces the group at each return, and hears it then
            self._store.refuse(group.id, group.owner)
        self._tell_refusal(group.owner, group.id)

    def _tell_refusal(self, keeper: str, group_id: str) -> None:
        self._post.send(keeper, {"t": "group.leave", "id": group_id})
        self._post.mark(keeper, group_id)

    def heard(self, device: str, group_id: str) -> None:
        """``device`` knows of the refusal: an invitation from now on is a new one."""
        self._store.end_refusal(group_id, device)

    def _invited(self, device: str, message: Message) -> None:
        if message["id"] in self._store.refused(device):
            return  # asked before it heard the refusal, which is on its way
        name, group = protocol.clean_name(message["name"]) or "?", self._store.group(message["id"])
        if group is None and len(self._store.groups()) < 200:
            group = Group(message["id"], name, device, 0, "invited", ())
        elif group is not None and group.owner == device and group.state in ("ended", "joined"):
            self.stop_delivery(device, group.id)  # still "joined": removed while this device was away
            group = replace(group, name=name, rev=0, state="invited")
        else:
            return
        self._store.save_group(group)
        self._changed(group.id)

    def answer_invitation(self, group_id: str, accept: bool) -> None:
        group = self._store.group(group_id)
        if group is None or group.state != "invited":
            return
        if not accept:
            self._refuse(group)
            self._turned_away(group)
        else:
            self._post.send(group.owner, {"t": "group.join", "id": group_id})
            self._store.save_group(replace(group, state="joining"))
            self._changed(group_id)

    def _group_changed(self, device: str, message: Message) -> None:
        group = self._store.group(message["id"])
        if group is None:
            self._post.send(device, {"t": "group.leave", "id": message["id"]})  # left while that device was away
            return
        if group.owner != device or group.state in ("invited", "ended") or message["rev"] <= group.rev:
            return
        members = tuple({"id": member["id"], "name": protocol.clean_name(member["name"]) or "?", "device": protocol.clean_name(member["device"])} for member in message["members"])
        self._store.save_group(Group(group.id, protocol.clean_name(message["name"]) or "?", device, message["rev"], "joined", members))
        self._changed(group.id)
