"""Calls: who rings, who is in, and who may see whom.

A call is hosted by one device: the caller's, or for a group the device that
keeps the group. :class:`CallHost` holds the member list there and is the only
one that changes it; everyone, the hosting person included, takes part through
a :class:`CallClient`. Hosting is not taking part: the person who hosts can
leave while the others go on, as long as the program stays open.

Sound and pictures never pass through the host. It only hands on the WebRTC
descriptions between members, over connections that are already authenticated.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from big_remote_play.players import protocol

RING_SECONDS = 45
AWAY_SECONDS = 30
RETRY_SECONDS = 2.0
CONNECT_SECONDS = 20.0

Message = dict[str, Any]


class Timer(Protocol):
    def cancel(self) -> None: ...


Schedule = Callable[[float, Callable[[], None]], Timer]


@dataclass
class _Member:
    id: str
    name: str
    device: str
    rank: int
    person: str
    joined: bool = False
    muted: bool = True
    camera: bool = False
    away: bool = False
    timer: Timer | None = None

    def stop_timer(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def public(self) -> Message:
        return {key: getattr(self, key) for key in ("id", "name", "device", "rank", "joined", "muted", "camera", "away")}


@dataclass
class _Hosted:
    id: str
    group: str
    starter: str
    video: bool
    members: dict[str, _Member]
    rev: int = 0
    presenter: str = ""
    talked: bool = False
    last_refusal: str = "unreachable"

    def joined(self) -> list[_Member]:
        return [member for member in self.members.values() if member.joined]


@dataclass(frozen=True)
class Callee:
    id: str
    name: str
    device: str
    rank: int
    person: str


class CallHost:
    """The calls this device hosts."""

    def __init__(self, send: Callable[[str, Message], bool], schedule: Schedule) -> None:
        self._send = send
        self._schedule = schedule
        self._calls: dict[str, _Hosted] = {}

    def start(self, call: str, starter: Callee, callees: Iterable[Callee], *, group: str = "", video: bool = False) -> None:
        if call in self._calls:
            return
        hosted = _Hosted(call, group, starter.id, video, {})
        self._calls[call] = hosted
        hosted.members[starter.id] = _Member(starter.id, starter.name, starter.device, starter.rank, starter.person, joined=True)
        for callee in callees:
            self._ring(hosted, callee)
        self._settle(hosted)

    def add(self, call: str, callee: Callee) -> bool:
        """Invite one more person into a call that is going on."""
        hosted = self._calls.get(call)
        if hosted is None or callee.id in hosted.members or len(hosted.members) >= protocol.MAX_MEMBERS:
            return False
        rang = self._ring(hosted, callee)
        self._settle(hosted)
        return rang

    def enter(self, call: str, callee: Callee) -> bool:
        """Let ``callee`` in at its own wish. It takes part in no call now: a place it still has is from before it was lost.

        A call that nobody else had joined ends here, for a new one.
        """
        hosted = self._calls.get(call)
        if hosted is not None and callee.id in hosted.members:
            self._remove(hosted, hosted.members[callee.id], "", settle=False)
            if not hosted.joined():
                self._end(hosted, "ended")
        return self.add(call, callee)

    def hosts(self, call: str) -> bool:
        return call in self._calls

    def group_call(self, group: str) -> str:
        """The call going on in ``group``, or ``""``."""
        return next((hosted.id for hosted in self._calls.values() if group and hosted.group == group), "")

    def _ring(self, hosted: _Hosted, callee: Callee) -> bool:
        starter = hosted.members[hosted.starter] if hosted.starter in hosted.members else next(iter(hosted.members.values()))
        ring: Message = {
            "t": "call.ring",
            "call": hosted.id,
            "from": {"id": starter.id, "name": starter.name, "device": starter.device},
            "video": hosted.video,
            "secs": RING_SECONDS,
        }
        if hosted.group:
            ring["group"] = hosted.group
        if callee.id in hosted.members or not self._send(callee.id, ring):
            return False
        member = _Member(callee.id, callee.name, callee.device, callee.rank, callee.person)
        member.timer = self._schedule(RING_SECONDS, lambda: self._refused(hosted, member, "missed"))
        hosted.members[callee.id] = member
        return True

    def said(self, device: str, message: Message) -> None:
        hosted = self._calls.get(message["call"])
        member = hosted.members.get(device) if hosted is not None else None
        kind = message["t"]
        if hosted is None or member is None:
            if kind in ("call.accept", "call.rejoin"):
                self._send(device, {"t": "call.end", "call": message["call"], "reason": "unknown"})
            return
        if kind == "call.accept":
            self._accept(hosted, member)
        elif kind == "call.decline":
            self._refused(hosted, member, "declined", person=True)
        elif kind == "call.busy":
            self._refused(hosted, member, "busy")
        elif not member.joined:
            return
        elif kind == "call.leave":
            self._remove(hosted, member, "")
        elif kind == "call.rejoin":
            member.away = False
            member.stop_timer()
            self._settle(hosted)
        elif kind == "call.self":
            member.muted, member.camera = message["muted"], message["camera"]
            self._settle(hosted)
        elif kind == "call.stage":
            self._stage(hosted, member, message["on"])
        elif kind == "call.signal":
            other = hosted.members.get(message["peer"])
            if other is not None and other.joined and other is not member:
                self._send(other.id, {**message, "peer": device})

    def _accept(self, hosted: _Hosted, member: _Member) -> None:
        if member.joined:
            return
        if len(hosted.joined()) >= protocol.MAX_IN_CALL:
            self._remove(hosted, member, "full")
            return
        member.stop_timer()
        member.joined = True
        hosted.talked = True
        for other in [each for each in hosted.members.values() if each is not member and each.person == member.person and not each.joined]:
            self._remove(hosted, other, "elsewhere", settle=False)
        self._settle(hosted)

    def _refused(self, hosted: _Hosted, member: _Member, reason: str, *, person: bool = False) -> None:
        if member.joined or hosted.members.get(member.id) is not member:
            return
        hosted.last_refusal = reason
        others = [each for each in hosted.members.values() if person and each is not member and each.person == member.person and not each.joined]
        for other in others:
            self._remove(hosted, other, "elsewhere", settle=False)
        self._remove(hosted, member, "missed" if reason == "missed" else "")

    def _stage(self, hosted: _Hosted, member: _Member, on: bool) -> None:
        if on:
            hosted.presenter = member.id  # whoever showed a screen before stops on seeing the roster
        elif hosted.presenter == member.id:
            hosted.presenter = ""
        self._settle(hosted)

    def remove(self, call: str, device: str) -> None:
        """The hosting person puts ``device`` out of the call."""
        hosted = self._calls.get(call)
        if hosted is not None and device in hosted.members:
            self._remove(hosted, hosted.members[device], "removed")

    def _remove(self, hosted: _Hosted, member: _Member, reason: str, *, settle: bool = True) -> None:
        member.stop_timer()
        hosted.members.pop(member.id, None)
        if hosted.presenter == member.id:
            hosted.presenter = ""
        if reason:
            self._send(member.id, {"t": "call.end", "call": hosted.id, "reason": reason})
        if settle:
            self._settle(hosted)

    def offline(self, device: str) -> None:
        for hosted in list(self._calls.values()):
            member = hosted.members.get(device)
            if member is None:
                continue
            if not member.joined:
                self._refused(hosted, member, "unreachable")
            elif not member.away:
                member.away = True
                member.timer = self._schedule(AWAY_SECONDS, lambda hosted=hosted, member=member: self._remove(hosted, member, ""))
                self._settle(hosted)

    def forget(self, device: str) -> None:
        """No longer trusted: out of every call at once."""
        for hosted in list(self._calls.values()):
            if device in hosted.members:
                self._remove(hosted, hosted.members[device], "removed")

    def _settle(self, hosted: _Hosted) -> None:
        """End the call when nobody is left to talk to, else tell everyone how it stands."""
        joined = hosted.joined()
        ringing = [member for member in hosted.members.values() if not member.joined]
        if not joined or (len(joined) == 1 and not ringing):
            self._end(hosted, "ended" if hosted.talked else hosted.last_refusal)
            return
        hosted.rev += 1
        roster: Message = {"t": "call.roster", "call": hosted.id, "rev": hosted.rev, "members": [member.public() for member in hosted.members.values()]}
        if hosted.presenter:
            roster["presenter"] = hosted.presenter
        for member in joined:
            self._send(member.id, roster)

    def _end(self, hosted: _Hosted, reason: str) -> None:
        self._calls.pop(hosted.id, None)
        for member in hosted.members.values():
            member.stop_timer()
            self._send(member.id, {"t": "call.end", "call": hosted.id, "reason": reason if member.joined else "cancelled"})

    def end(self, call: str) -> None:
        """End ``call`` for everyone."""
        hosted = self._calls.get(call)
        if hosted is not None:
            self._end(hosted, "ended")

    def stop(self) -> None:
        for call in list(self._calls):
            self.end(call)


class Media(Protocol):
    """The sound and pictures of the call, as :class:`CallClient` drives them."""

    def begin(self) -> None: ...

    def end(self) -> None: ...

    def add_peer(self, peer: str, *, offer: bool, gen: int) -> None: ...

    def remove_peer(self, peer: str) -> None: ...

    def signal(self, peer: str, kind: str, gen: int, body: Message) -> None: ...

    def set_microphone(self, on: bool) -> None: ...

    def set_camera(self, on: bool) -> None: ...

    def set_viewers(self, viewers: frozenset[str]) -> None:
        """Who receives this device's screen now."""
        ...

    def stop_screen(self) -> None: ...


@dataclass(frozen=True)
class CallMember:
    id: str
    name: str
    device: str
    rank: int = 0
    joined: bool = False
    muted: bool = True
    camera: bool = False
    away: bool = False
    link: str = "connecting"  # "connecting", "connected", "failed", or "unreachable" when it never was connected


@dataclass(frozen=True)
class CallView:
    """What the window shows. ``state`` is idle, calling, ringing or active."""

    state: str = "idle"
    call: str = ""
    host: str = ""
    group: str = ""
    with_name: str = ""
    with_device: str = ""
    video: bool = False
    members: tuple[CallMember, ...] = ()
    presenter: str = ""
    muted: bool = True
    camera: bool = False
    presenting: bool = False
    viewers: tuple[str, ...] = ()
    watching: bool = False
    reconnecting: bool = False
    ended: str = ""  # why the last call ended


@dataclass
class _Peer:
    offer: bool
    gen: int = 1
    link: str = "connecting"
    reached: bool = False
    timer: Timer | None = field(default=None)


class CallClient:
    """This person's part in at most one call."""

    def __init__(self, my_id: str, my_rank: int, send: Callable[[str, Message], bool], media: Media, schedule: Schedule, changed: Callable[[CallView], None]) -> None:
        self._me = my_id
        self._rank = my_rank
        self._send = send  # (hosting device, message)
        self._media = media
        self._schedule = schedule
        self._changed = changed
        self.view = CallView()
        self._peers: dict[str, _Peer] = {}
        self._rev = 0
        self._called: frozenset[str] = frozenset()
        self._asked: set[str] = set()  # who wants to see this screen
        self._audience: frozenset[str] | None = None  # None: everyone in the call
        self._timer: Timer | None = None

    def _show(self, **changes: Any) -> None:
        self.view = replace(self.view, **changes)
        self._changed(self.view)

    def _tell_host(self, kind: str, /, **fields: Any) -> bool:
        return self._send(self.view.host, {"t": kind, "call": self.view.call, **fields})

    # Beginning

    def calling(self, call: str, host: str, *, name: str, device: str, called: Iterable[str], group: str = "", video: bool = False) -> bool:
        """This person starts ``call``; the host is told by the caller of this method."""
        if self.view.state != "idle":
            return False
        self._called = frozenset(called)
        self._rev = 0
        self.view = CallView(state="calling", call=call, host=host, group=group, with_name=name, with_device=device, video=video, muted=False)
        self._changed(self.view)
        return True

    def accept(self, *, microphone: bool = True) -> None:
        if self.view.state != "ringing":
            return
        self._stop_timer()
        if not self._tell_host("call.accept"):
            self._finish("lost")
            return
        self._show(state="active", muted=not microphone)
        self._begin()

    def decline(self) -> None:
        if self.view.state == "ringing":
            self._tell_host("call.decline")
            self._finish("")

    def leave(self) -> None:
        if self.view.state in ("calling", "active"):
            self._tell_host("call.leave")
            self._finish("")

    def _begin(self) -> None:
        self._media.begin()
        self._media.set_microphone(not self.view.muted)
        self._tell_self()

    def _tell_self(self) -> None:
        self._tell_host("call.self", muted=self.view.muted, camera=self.view.camera)

    # Choices during the call

    def set_muted(self, muted: bool) -> None:
        if self.view.state in ("active", "calling") and muted != self.view.muted:
            self._show(muted=muted)
            if self.view.state == "active":
                self._media.set_microphone(not muted)
                self._tell_self()

    def set_camera(self, on: bool) -> None:
        if self.view.state == "active" and on != self.view.camera:
            self._show(camera=on)
            self._media.set_camera(on)
            self._tell_self()

    def present(self, audience: Iterable[str] | None) -> None:
        """Ask to show this screen, already chosen and running, to ``audience`` (``None``: everyone in the call)."""
        if self.view.state == "active":
            self._audience = None if audience is None else frozenset(audience)
            self._update_viewers()  # at once, also when the host cannot be reached
            self._tell_host("call.stage", on=True)

    def stop_presenting(self) -> None:
        self._media.stop_screen()
        if self.view.state == "active":
            self._tell_host("call.stage", on=False)
        self._asked.clear()
        self._audience = None
        self._show(presenting=False, viewers=())

    def watch(self, on: bool) -> None:
        if self.view.state == "active" and self.view.presenter not in ("", self._me) and on != self.view.watching:
            self._show(watching=on)
            self._to_peer(self.view.presenter, "watch", {"on": on})

    def _to_peer(self, peer: str, kind: str, body: Message, gen: int = 0) -> None:
        self._tell_host("call.signal", peer=peer, kind=kind, gen=gen, body=body)

    # From the host

    def said(self, host: str, message: Message, *, group_name: str = "") -> None:
        kind = message["t"]
        if kind == "call.ring":
            self._rung(host, message, group_name)
            return
        if message["call"] != self.view.call or host != self.view.host or self.view.state == "idle":
            return  # late news of a call that is over here
        if kind == "call.end":
            self._finish(message["reason"])
        elif kind == "call.roster" and self.view.state in ("calling", "active"):
            self._roster(message)
        elif kind == "call.signal" and self.view.state == "active":
            self._signal(message)

    def _rung(self, host: str, message: Message, group_name: str) -> None:
        caller = message["from"]
        answer = {"t": "call.accept", "call": message["call"]}
        joining = self.view.state == "calling" and host == self.view.host and "group" in message and message["group"] == self.view.group
        crossed = self.view.state == "calling" and self.view.host == self._me and "group" not in message and caller["id"] in self._called and not self._peers
        if crossed and protocol.keeps_own_call(self._me, caller["id"]):
            return  # the other device gives its own call up and takes this one
        if crossed or joining:
            muted = self.view.muted
            if crossed:
                self._tell_host("call.leave")
            self._ring_view(host, message, group_name)
            self._send(host, answer)
            self._show(state="active", muted=muted)
            self._begin()
            return
        if self.view.state != "idle":
            if message["call"] != self.view.call:
                self._send(host, {"t": "call.busy", "call": message["call"]})
            return
        self._ring_view(host, message, group_name)
        self._timer = self._schedule(min(message["secs"], 120) + 5, lambda: self._finish("missed"))
        self._changed(self.view)

    def _ring_view(self, host: str, message: Message, group_name: str) -> None:
        caller = message["from"]
        self._rev = 0
        name = protocol.clean_name(caller["name"]) or "?"
        self.view = CallView(
            state="ringing",
            call=message["call"],
            host=host,
            group=message.get("group", ""),
            with_name=group_name or name,
            with_device=name if group_name else protocol.clean_name(caller["device"]),
            video=message["video"],
        )

    def _roster(self, message: Message) -> None:
        if message["rev"] <= self._rev:
            return
        self._rev = message["rev"]
        if not any(member["id"] == self._me for member in message["members"]):
            return
        others = [member for member in message["members"] if member["id"] != self._me]
        joined = {member["id"]: member for member in others if member["joined"]}
        if self.view.state == "calling" and joined:
            self._show(state="active")
            self._begin()
        for peer in [each for each in self._peers if each not in joined]:
            self._drop_peer(peer)
        for peer, member in joined.items():
            if peer not in self._peers and self.view.state == "active":
                self._peers[peer] = _Peer(offer=protocol.offers(self._rank, self._me, member["rank"], peer))
                self._await_link(peer)
                self._media.add_peer(peer, offer=self._peers[peer].offer, gen=1)
        presenter = message.get("presenter", "")
        presenting = presenter == self._me
        if self.view.presenting and not presenting:
            self._media.stop_screen()
            self._asked.clear()
        self._show(
            members=tuple(
                CallMember(
                    member["id"],
                    protocol.clean_name(member["name"]) or "?",
                    protocol.clean_name(member["device"]),
                    member["rank"],
                    member["joined"],
                    member["muted"],
                    member["camera"],
                    member["away"],
                    self._peers[member["id"]].link if member["id"] in self._peers else "connecting",
                )
                for member in others
            ),
            presenter=presenter,
            presenting=presenting,
            watching=self.view.watching and presenter == self.view.presenter,
            viewers=self.view.viewers if presenting else (),
        )
        self._update_viewers()

    def _drop_peer(self, peer: str) -> None:
        dropped = self._peers.pop(peer)
        if dropped.timer is not None:
            dropped.timer.cancel()
        self._asked.discard(peer)
        self._media.remove_peer(peer)

    def _signal(self, message: Message) -> None:
        peer, kind = message["peer"], message["kind"]
        known = self._peers.get(peer)
        if known is None:
            return
        if kind == "watch":
            if message["body"].get("on") is True:
                self._asked.add(peer)
            else:
                self._asked.discard(peer)
            self._update_viewers()
        elif kind == "renew":
            if known.offer and message["gen"] >= known.gen:
                self._offer_again(peer)
        else:
            if kind == "offer" and message["gen"] > known.gen:
                known.gen = message["gen"]
                self._await_link(peer)
            self._media.signal(peer, kind, message["gen"], message["body"])

    def _update_viewers(self) -> None:
        if not self.view.presenting:
            return
        allowed = {peer for peer in self._asked if self._audience is None or peer in self._audience}
        viewers = tuple(member.id for member in self.view.members if member.id in allowed)
        self._media.set_viewers(frozenset(viewers))
        if viewers != self.view.viewers:
            self._show(viewers=viewers)

    # From the media

    def media_signal(self, peer: str, kind: str, gen: int, body: Message) -> None:
        if self.view.state == "active" and peer in self._peers:
            self._to_peer(peer, kind, body, gen)

    def peer_link(self, peer: str, gen: int, link: str) -> None:
        """The direct connection to ``peer`` changed; a failed one is made anew, not patched."""
        known = self._peers.get(peer)
        if known is not None and link == "failed" and not known.reached:
            link = "unreachable"
        if known is None or gen != known.gen or link == known.link:
            return
        if link == "connecting":
            self._await_link(peer)
        elif link == "connected":
            self._next_step(known, None)
            known.reached = True
            if peer == self.view.presenter and self.view.watching:
                self._to_peer(peer, "watch", {"on": True})
        else:
            self._next_step(known, self._schedule(RETRY_SECONDS, lambda: self._renew(peer)))
        known.link = link
        self._show(members=tuple(replace(member, link=link) if member.id == peer else member for member in self.view.members))

    @staticmethod
    def _next_step(known: _Peer, timer: Timer | None) -> None:
        if known.timer is not None:
            known.timer.cancel()
        known.timer = timer

    def _await_link(self, peer: str) -> None:
        """A connection that says nothing for too long counts as failed: a lost signal leaves both sides waiting."""
        known = self._peers[peer]
        known.link = "connecting"
        self._next_step(known, self._schedule(CONNECT_SECONDS, lambda: self.peer_link(peer, known.gen, "failed")))

    def _renew(self, peer: str) -> None:
        known = self._peers.get(peer)
        if known is None:
            return
        if known.offer:
            self._offer_again(peer)
        else:
            self._to_peer(peer, "renew", {}, known.gen)
            self._await_link(peer)

    def _offer_again(self, peer: str) -> None:
        known = self._peers[peer]
        known.gen += 1
        self._await_link(peer)
        self._media.remove_peer(peer)
        self._media.add_peer(peer, offer=True, gen=known.gen)

    # The connection to the host

    def offline(self, device: str) -> None:
        if device != self.view.host or self.view.state == "idle":
            return
        if self.view.state == "ringing":
            self._finish("missed")
        elif not self.view.reconnecting:
            self._stop_timer()
            self._timer = self._schedule(AWAY_SECONDS, lambda: self._finish("lost"))
            self._show(reconnecting=True)

    def online(self, device: str) -> None:
        if device == self.view.host and self.view.reconnecting:
            self._stop_timer()
            self._rev = 0
            self._show(reconnecting=False)
            self._tell_host("call.rejoin")
            self._tell_self()

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _finish(self, reason: str) -> None:
        self._stop_timer()
        for peer in list(self._peers):
            self._drop_peer(peer)
        if self.view.state == "active":
            self._media.end()
        self._called = frozenset()
        self._asked.clear()
        self._audience = None
        self.view = CallView(ended=reason, with_name=self.view.with_name, group=self.view.group, call=self.view.call, host=self.view.host, video=self.view.video)
        self._changed(self.view)


def new_call() -> str:
    return secrets.token_hex(16)
