"""Players, conversations and the call of one running program.

:class:`Players` is what the window talks to. Its public methods return at once
and may be called from the GTK thread; the work happens on one asyncio thread
that owns the connections, the database and the call. What the window has to
know comes back through :class:`Window`, on the thread ``to_window`` leads to.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import socket
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from big_remote_play.players import protocol, requirements
from big_remote_play.players.calls import CallClient, Callee, CallHost, CallView, Media, new_call
from big_remote_play.players.chat import Chat, now_ms
from big_remote_play.players.discovery import NAME_LENGTH, Discovery
from big_remote_play.players.identity import Identity, KeyMissing
from big_remote_play.players.link import SECOND_DIALER_WAITS, Contact, Link, PairError, PairRequest
from big_remote_play.players.store import ChatMessage, Group, Player, Store
from big_remote_play.utils.network import is_virtual_interface
from big_remote_play.utils.secret_store import SecretStore, SecretStoreUnavailable

_log = logging.getLogger("big-remoteplay")

INVITE_SECONDS = 15 * 60
SETTLE_SECONDS = 1  # one network change arrives as several address events
_ADDRESS_GROUPS = 0x10 | 0x100  # RTMGRP_IPV4_IFADDR | RTMGRP_IPV6_IFADDR of linux/rtnetlink.h
MAX_INVITES = 8
DAY_MS = 24 * 60 * 60 * 1000
ON, OFF, STARTING, FAILED = "on", "off", "starting", "failed"
KEYRING = "keyring"  # Overview.error: the keyring is locked, waits for its password or refused
KEY_MISSING = "key-missing"  # Overview.error: the keyring answered without the key of this device

Message = dict[str, Any]


@dataclass(frozen=True)
class PlayerView:
    player: Player
    online: bool = False
    problem: str = ""  # why it is offline: "no-route", "refused", "removed", "version" or ""
    abilities: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Overview:
    """Everything the list of players and conversations shows."""

    state: str = OFF
    error: str = ""
    my_id: str = ""
    port: int = 0
    addresses: tuple[str, ...] = ()
    abilities: frozenset[str] = frozenset()
    missing: tuple[str, ...] = ()  # packages without which there are no calls
    players: tuple[PlayerView, ...] = ()
    groups: tuple[Group, ...] = ()
    last: dict[str, ChatMessage] = field(default_factory=dict)
    unread: dict[str, int] = field(default_factory=dict)
    quiet: frozenset[str] = frozenset()

    def player(self, device: str) -> PlayerView | None:
        return next((view for view in self.players if view.player.id == device), None)

    def group(self, group: str) -> Group | None:
        return next((each for each in self.groups if each.id == group), None)


class Window:
    """What the window hears, always on its own thread. Override what is needed."""

    def overview_changed(self, overview: Overview) -> None: ...

    def conversation_changed(self, conversation: str) -> None: ...

    def message_arrived(self, message: ChatMessage) -> None: ...

    def call_changed(self, view: CallView) -> None: ...

    def speaking_changed(self, speaking: frozenset[str]) -> None:
        """Who speaks now; ``""`` is this person."""

    def picture_changed(self, device: str, kind: str, sink: Any) -> None: ...

    def source_ended(self, kind: str, reason: str) -> None: ...

    def storage_failed(self) -> None:
        """Something could not be read or written; what was typed is not lost from the window."""

    def no_room(self, conversation: str) -> None:
        """A message was not sent: too many already wait there."""

    def pair_asked(self, request: PairRequest, code: str) -> None: ...

    def pair_gone(self, device: str) -> None: ...


def parse_addresses(payload: str) -> tuple[str, ...]:
    """The addresses other people can reach, from ``ip -j addr``."""
    addresses = []
    for interface in json.loads(payload):
        if "UP" not in interface.get("flags", []) or is_virtual_interface(str(interface.get("ifname", ""))):
            continue
        for info in interface.get("addr_info", []):
            local = str(info.get("local", ""))
            if info.get("scope") == "global" and not info.get("temporary") and protocol.private_host(local):
                addresses.append(local)
    return tuple(dict.fromkeys(addresses))


def local_addresses() -> tuple[str, ...] | None:
    """What :func:`parse_addresses` finds; ``None`` when it could not be read."""
    try:
        return parse_addresses(subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, encoding="utf-8", timeout=5, check=True).stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        _log.warning("[PLAYERS] The network addresses could not be read: %s", type(error).__name__)
        return None


def address_events() -> socket.socket:
    """Readable when an address of this computer comes or goes.

    Gio.NetworkMonitor says nothing when only the address of a VPN changes.
    """
    events = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW | socket.SOCK_NONBLOCK, socket.NETLINK_ROUTE)
    try:
        events.bind((0, _ADDRESS_GROUPS))
    except OSError:
        events.close()
        raise
    return events


@dataclass
class _Invitation:
    secret: str
    until: float  # monotonic
    used: bool = False


class _LazyMedia:
    """Loads GStreamer when a call really begins; without it the call ends and everything else goes on."""

    def __init__(self, make: Callable[[], Media], failed: Callable[[], None]) -> None:
        self._make = make
        self._failed = failed
        self.engine: Any = None
        self.microphone = self.speaker = ""
        self.volume = 1.0
        self.playing = False

    def begin(self) -> None:
        try:
            if self.engine is None:
                self.engine = self._make()
            self.engine.use_devices(self.microphone, self.speaker)
            self.engine.set_voice_volume(self.volume)
            self.engine.set_playing(self.playing)
            self.engine.begin()
        except (ImportError, ValueError, RuntimeError) as error:
            _log.error("[PLAYERS] No sound or picture for the call: %s", error)
            self.engine = None
            self._failed()

    def end(self) -> None:
        if self.engine is not None:
            self.engine.end()

    def add_peer(self, peer: str, *, offer: bool, gen: int) -> None:
        if self.engine is not None:
            self.engine.add_peer(peer, offer=offer, gen=gen)

    def remove_peer(self, peer: str) -> None:
        if self.engine is not None:
            self.engine.remove_peer(peer)

    def signal(self, peer: str, kind: str, gen: int, body: Message) -> None:
        if self.engine is not None:
            self.engine.signal(peer, kind, gen, body)

    def set_microphone(self, on: bool) -> None:
        if self.engine is not None:
            self.engine.set_microphone(on)

    def set_camera(self, on: bool) -> None:
        if self.engine is not None:
            self.engine.set_camera(on)

    def set_viewers(self, viewers: frozenset[str]) -> None:
        if self.engine is not None:
            self.engine.set_viewers(viewers)

    def stop_screen(self) -> None:
        if self.engine is not None:
            self.engine.stop_screen()


@dataclass(frozen=True)
class Profile:
    """What the person chose; read again whenever it is needed."""

    name: str
    device: str
    keep_days: int = 0  # 0: until deleted
    discoverable: bool = True


class Players:
    def __init__(
        self,
        folder: Path,
        window: Window,
        to_window: Callable[..., object],
        *,
        profile: Callable[[], Profile],
        make_media: Callable[[Players], Media] | None = None,
        make_keyring: Callable[..., SecretStore] = SecretStore,
        addresses: Callable[[], tuple[str, ...] | None] = local_addresses,
        missing: Callable[[], list[str]] = lambda: requirements.missing_packages(requirements.NEEDED),
        port: int = protocol.DEFAULT_PORT,
    ) -> None:
        self._folder = folder
        self._window = window
        self._to_window = to_window
        self._profile_now = profile
        self._make_keyring = make_keyring
        self._find_addresses = addresses
        self._find_missing = missing
        self._wanted_port = port
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._media = _LazyMedia(lambda: (make_media or _gstreamer)(self), self._media_failed)
        self._told = False
        self._speaking: set[str] = set()
        # Everything below belongs to the asyncio thread.
        self.overview = Overview()
        self._profile = profile()
        self.call_addresses: tuple[str, ...] = ()
        self._missing: tuple[str, ...] = ()
        self._hellos: dict[str, Message] = {}
        self._invitations: dict[str, _Invitation] = {}
        self._approvals: dict[str, asyncio.Future[bool]] = {}
        self._discovery: Discovery | None = None
        self._redeeming: asyncio.Task | None = None
        self._events: socket.socket | None = None
        self._settling: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task] = set()

    # Starting and stopping

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._thread = threading.Thread(target=lambda: asyncio.run(self._main()), name="players", daemon=True)
        self._thread.start()

    def stop(self) -> threading.Thread | None:
        """Leave the call and close every connection; the thread that is finishing, to be waited for."""
        loop, stop = self._loop, self._stop
        if loop is not None and stop is not None:
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                _log.debug("[PLAYERS] Stopped already")
        return self._thread

    def _load_identity(self, folder: Path) -> Identity:
        return Identity.load(folder, self._make_keyring(on_late=lambda: self._to_window(self._start_again)))

    def start_over(self) -> None:
        """Start as a device that nobody knows yet, after :data:`KEY_MISSING`."""
        if not self.running:
            Identity.start_over(self._folder)
            self.start()

    def _start_again(self) -> None:
        """The person answered the keyring after this gave up on it."""
        if self.overview.state == FAILED:
            self.start()

    def _do(self, work: Callable[..., object], *arguments: Any) -> bool:
        """Run ``work`` on the asyncio thread; ``False`` before it is ready or once it stopped."""
        loop = self._loop
        if loop is None or self.overview.state != ON:
            return False
        try:
            loop.call_soon_threadsafe(self._guarded, work, *arguments)
        except RuntimeError:
            _log.debug("[PLAYERS] Asked for something after the end")
            return False
        return True

    def _guarded(self, work: Callable[..., object], *arguments: Any) -> None:
        try:
            work(*arguments)
        except sqlite3.Error as error:
            _log.error("[PLAYERS] The conversations could not be read or saved: %s", error)
            self._to_window(self._window.storage_failed)

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        self._announcing = asyncio.Lock()  # guards _discovery while an earlier one still ends
        self._reading = asyncio.Lock()  # guards call_addresses: a slow look must not end after a newer one
        self._publish(Overview(state=STARTING))
        try:
            self._events = address_events()  # before the first look, so that no change falls between them
            identity, addresses, missing = await asyncio.gather(asyncio.to_thread(self._load_identity, self._folder), asyncio.to_thread(self._find_addresses), asyncio.to_thread(self._find_missing))
            self._store = Store(self._folder / "players.db")
        except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
            _log.error("[PLAYERS] Not started: %s: %s", type(error).__name__, error)
            self._loop = None
            self._stop_watching()
            reason = KEY_MISSING if isinstance(error, KeyMissing) else KEYRING if isinstance(error, SecretStoreUnavailable) else str(error)
            self._publish(Overview(state=FAILED, error=reason))
            return
        self.call_addresses, self._missing = addresses or (), tuple(missing)
        self._id = identity.id
        self._link = Link(identity, self)
        self._chat = Chat(
            self._me,
            self._store,
            self._link,
            changed=self._conversation_changed,
            arrived=lambda message: self._to_window(self._window.message_arrived, message),
            no_room=lambda conversation: self._to_window(self._window.no_room, conversation),
        )
        self._host = CallHost(self._from_host, self._loop.call_later)
        self._client = CallClient(identity.id, protocol.RANK_DESKTOP, self._to_host, self._media, self._loop.call_later, self._call_changed)
        self._chat.end_groups_without_me()
        for player in self._store.players():
            if not player.blocked:
                self._link.trust(Contact(player.id, player.certificate, player.addresses))
        try:
            await self._link.start(self._wanted_port)
            await self._announce()
            self._refresh_now()
            self._loop.add_reader(self._events, self._address_event)
            self._spawn(self._expire_daily())
            await self._stop.wait()
        finally:
            await self._close()

    async def _close(self) -> None:
        self._stop_watching()
        self._client.leave()
        self._client.decline()
        self._host.stop()
        await asyncio.sleep(0)  # what the call still says to itself
        self._media.end()
        for task in list(self._tasks):
            task.cancel()
        if self._discovery is not None:
            await self._discovery.stop()
        await self._link.stop()
        self._store.close()
        self._loop = None
        self._publish(Overview())

    def _spawn(self, coroutine: Any) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _expire(self) -> None:
        days = self._profile_now().keep_days
        if days and self._store.expire(now_ms() - days * DAY_MS):
            for conversation in self.overview.last:
                self._to_window(self._window.conversation_changed, conversation)
            self._refresh()

    async def _expire_daily(self) -> None:
        while True:
            self._guarded(self._expire)
            await asyncio.sleep(DAY_MS / 1000)

    def keep_days_changed(self) -> None:
        self._do(self._expire)

    async def _announce(self) -> None:
        async with self._announcing:
            if self._discovery is not None:
                await self._discovery.stop()
                self._discovery = None
            if self._profile_now().discoverable:
                self._discovery = Discovery(self._id, self._link.port, self._found)
                self._discovery.start()

    def _found(self, start: str, address: str) -> None:
        for player in self._store.players():
            if player.id[:NAME_LENGTH] == start and not self._link.online(player.id):
                self._link.look_again(player.id, address)

    # Telling the window

    def _publish(self, overview: Overview) -> None:
        self.overview = overview
        self._to_window(self._window.overview_changed, overview)

    def _refresh(self) -> None:
        """Tell the window how everything stands, once for all changes of the same moment."""
        if not self._told and self._loop is not None:
            self._told = True
            self._loop.call_soon(self._refresh_now)

    def _refresh_now(self) -> None:
        self._told = False
        if self._loop is None:
            return
        self._publish(
            Overview(
                state=ON,
                my_id=self._id,
                port=self._link.port,
                addresses=self.call_addresses,
                abilities=self._abilities(),
                missing=self._missing,
                players=tuple(
                    PlayerView(
                        player,
                        self._link.online(player.id),
                        self._link.problems.get(player.id, ""),
                        frozenset(self._hellos.get(player.id, {}).get("caps", ())),
                    )
                    for player in self._store.players()
                ),
                groups=tuple(self._store.groups()),
                last=self._store.last_messages(),
                unread=self._store.unread(),
                quiet=frozenset(self._store.quiet()),
            )
        )

    def _conversation_changed(self, conversation: str) -> None:
        self._to_window(self._window.conversation_changed, conversation)
        self._refresh()

    def _call_changed(self, view: CallView) -> None:
        if view.state == "idle" and self._speaking:
            self._speaking.clear()
            self._to_window(self._window.speaking_changed, frozenset())
        self._to_window(self._window.call_changed, view)

    # Who this is

    def _abilities(self) -> frozenset[str]:
        return frozenset({"chat"} if self._missing else {"chat", "voice", "camera", "screen"})

    def _me(self) -> dict[str, str]:
        return {"id": self._id, "name": self._profile.name, "device": self._profile.device}

    def profile_changed(self) -> None:
        def apply() -> None:
            self._profile = self._profile_now()
            # A new name reaches people with the next hello.
            self._spawn(self._announce())
            self._refresh()

        self._do(apply)

    def network_changed(self) -> None:
        self._do(lambda: self._spawn(self._read_addresses()))

    async def _read_addresses(self, *, only_new: bool = False) -> None:
        async with self._reading:
            addresses = await asyncio.to_thread(self._find_addresses)
            if addresses is None:  # the known ones are a better guess than none
                addresses = self.call_addresses
            if only_new and addresses == self.call_addresses:
                return
            self.call_addresses = addresses
        self._link.look_again()
        self._refresh()

    def _address_event(self) -> None:
        assert self._events is not None and self._loop is not None
        try:
            self._events.recv(65536)
        except OSError as error:  # ENOBUFS: events were lost, so there is something to look at
            _log.debug("[PLAYERS] Address events: %s", error)
        if self._settling is None:
            self._settling = self._loop.call_later(SETTLE_SECONDS, self._settled)

    def _settled(self) -> None:
        self._settling = None
        self._spawn(self._read_addresses(only_new=True))

    def _stop_watching(self) -> None:
        if self._settling is not None:
            self._settling.cancel()
            self._settling = None
        if self._events is not None:
            asyncio.get_running_loop().remove_reader(self._events)
            self._events.close()
            self._events = None

    # From the connections (link.Listener)

    def my_hello(self) -> Message:
        port = self._link.port
        return {
            "t": "hello",
            "v": protocol.VERSION,
            "min": protocol.OLDEST_VERSION,
            "name": self._profile.name,
            "device": self._profile.device,
            "platform": "linux",
            "port": port,
            "caps": sorted(self._abilities()),
            "rank": protocol.RANK_DESKTOP,
            "addrs": [protocol.join_address(address, port) for address in self.call_addresses][:16],
        }

    def player_online(self, device: str, hello: Message, address: str) -> None:
        self._hellos[device] = hello
        player = self._store.player(device)
        if player is not None:
            here = [protocol.join_address(address, hello["port"])] if hello["port"] else []
            addresses = [each for each in dict.fromkeys((*here, *hello.get("addrs", []), *player.addresses)) if protocol.split_address(each)][:8]
            player = replace(player, name=protocol.clean_name(hello["name"]) or player.name, device=protocol.clean_name(hello["device"]), platform=hello["platform"], addresses=tuple(addresses))
            self._store.save_player(player)
            self._link.trust(Contact(device, player.certificate, player.addresses))
        self._chat.online(device)
        self._client.online(device)
        self._refresh()

    def player_offline(self, device: str, reason: str) -> None:
        self._hellos.pop(device, None)
        self._host.offline(device)
        self._client.offline(device)
        self._refresh()

    def player_unreachable(self, device: str) -> None:
        self._refresh()

    def player_said(self, device: str, message: Message) -> None:
        self._guarded(self._heard, device, message)

    def player_heard(self, device: str, mark: str) -> None:
        self._guarded(self._chat.heard, device, mark)

    def _heard(self, device: str, message: Message) -> None:
        kind = message["t"]
        if kind.startswith(("msg", "group")):
            self._chat.said(device, message)
        elif kind == "call.start":
            self._start_group_call(device, message)
        elif kind.startswith("call."):
            self._call_message(device, message)

    def _call_message(self, device: str, message: Message) -> None:
        if message["t"] == "call.ring" and self._missing:
            self._link.send(device, {"t": "call.decline", "call": message["call"]})
        elif message["t"] in ("call.accept", "call.decline", "call.busy", "call.leave", "call.rejoin", "call.self", "call.stage") or (
            message["t"] == "call.signal" and self._host.hosts(message["call"])
        ):
            self._host.said(device, message)
        else:
            group = self._store.group(message.get("group", "")) if "group" in message else None
            if "group" in message and (group is None or group.state != "joined" or group.owner != device):
                return
            if message["t"] == "call.ring" and group is None:
                # Outside a group the caller is the device that hosts, under the name known here.
                message = {**message, "from": {key: getattr(self._callee(device), key) for key in ("id", "name", "device")}}
            self._client.said(device, message, group_name=group.name if group is not None else "")

    def _media_failed(self) -> None:
        asyncio.get_running_loop().call_soon(self._client.leave)
        self._to_window(self._window.source_ended, "call", "failed")

    # Calls: the host and the person's own part, which may be on this same device

    def _from_host(self, device: str, message: Message) -> bool:
        if device != self._id:
            return self._link.send(device, message)
        group = self._store.group(message.get("group", ""))
        asyncio.get_running_loop().call_soon(lambda: self._client.said(self._id, message, group_name=group.name if group is not None else ""))
        return True

    def _to_host(self, host: str, message: Message) -> bool:
        if host != self._id:
            return self._link.send(host, message)
        asyncio.get_running_loop().call_soon(self._host.said, self._id, message)
        return True

    def _callee(self, device: str) -> Callee:
        if device == self._id:
            return Callee(device, self._profile.name, self._profile.device, protocol.RANK_DESKTOP, device)
        player = self._store.player(device)
        assert player is not None
        return Callee(device, player.name, player.device, self._hellos.get(device, {}).get("rank", 0), player.person)

    def _can_call(self, device: str) -> bool:
        return self._link.online(device) and "voice" in self._hellos.get(device, {}).get("caps", ())

    def call(self, device: str, *, video: bool = False) -> None:
        """Ring every device of this person; the first to answer takes the call."""

        def start() -> None:
            player = self._store.player(device)
            if player is None or player.blocked:
                return
            devices = [each.id for each in self._store.players() if each.person == player.person and not each.blocked and self._can_call(each.id)]
            call = new_call()
            if self._client.calling(call, self._id, name=player.name, device=player.device if len(devices) < 2 else "", called=devices, video=video):
                self._host.start(call, self._callee(self._id), [self._callee(each) for each in devices], video=video)

        self._do(start)

    def call_group(self, group_id: str, *, video: bool = False) -> None:
        """Start the group's call, or enter the one that is going on."""

        def start() -> None:
            group = self._store.group(group_id)
            if group is None or group.state != "joined":
                return
            call = new_call()
            if not self._client.calling(call, group.owner, name=group.name, device="", called=(), group=group.id, video=video):
                return
            message = {"t": "call.start", "call": call, "group": group.id, "video": video}
            if group.owner == self._id:
                self._start_group_call(self._id, message)
            elif not self._link.send(group.owner, message):
                self._client.said(group.owner, {"t": "call.end", "call": call, "reason": "unreachable"})

        self._do(start)

    def _start_group_call(self, device: str, message: Message) -> None:
        """This device keeps the group: ring its members for ``device``, or let it into the call that is on."""
        group = self._store.group(message["group"])
        members = [member["id"] for member in group.members] if group is not None else []
        if group is None or group.owner != self._id or device not in members:
            self._from_host(device, {"t": "call.end", "call": message["call"], "reason": "unknown"})
            return
        going_on = self._host.group_call(group.id)
        if going_on and self._host.enter(going_on, self._callee(device)):
            return
        if self._host.hosts(going_on):
            self._from_host(device, {"t": "call.end", "call": message["call"], "reason": "full"})
            return
        others = [each for each in members if each != device and (each == self._id and not self._missing or self._can_call(each))]
        self._host.start(message["call"], self._callee(device), [self._callee(each) for each in others], group=group.id, video=message["video"])

    def add_to_call(self, device: str) -> None:
        self._do(lambda: self._can_call(device) and self._host.add(self._client.view.call, self._callee(device)))

    def remove_from_call(self, device: str) -> None:
        self._do(lambda: self._host.remove(self._client.view.call, device))

    def accept_call(self, *, microphone: bool = True) -> None:
        self._do(lambda: self._client.accept(microphone=microphone))

    def decline_call(self) -> None:
        self._do(lambda: self._client.decline())

    def leave_call(self) -> None:
        self._do(lambda: self._client.leave())

    def set_muted(self, muted: bool) -> None:
        self._do(lambda: self._client.set_muted(muted))

    def set_camera(self, make: Callable[[], Any] | None) -> None:
        """Turn the camera on with ``make``, change to it, or turn it off with ``None``."""

        def change() -> None:
            if self._client.view.state != "active":
                return
            if make is not None and self._media.engine is not None:
                self._media.engine.use_camera(make)
            self._client.set_camera(make is not None)

        self._do(change)

    def open_screen(self, make: Callable[[], list[Any]]) -> None:
        """Capture for this person's own preview; :meth:`present` shows it to others."""

        def open_it() -> None:
            if self._client.view.state != "active" or self._media.engine is None:
                self._to_window(self._window.source_ended, "screen", "call-over")
                return
            try:
                self._media.engine.open_screen(make)
            except RuntimeError as error:
                _log.warning("[PLAYERS] The screen could not be captured: %s", error)
                self._media.engine.stop_screen()
                self._to_window(self._window.source_ended, "screen", "failed")

        self._do(open_it)

    def present(self, audience: Iterable[str] | None) -> None:
        chosen = None if audience is None else tuple(audience)
        self._do(lambda: self._client.present(chosen))

    def stop_presenting(self) -> None:
        self._do(lambda: self._client.stop_presenting())

    def watch(self, on: bool) -> None:
        self._do(lambda: self._client.watch(on))

    def set_devices(self, microphone: str, speaker: str, volume: float) -> None:
        """Which sound devices the call uses (``""``: the system's), and how loud the voices are."""

        def change() -> None:
            self._media.microphone, self._media.speaker, self._media.volume = microphone, speaker, volume
            if self._media.engine is not None:
                self._media.engine.set_voice_volume(volume)
                self._media.engine.use_devices(microphone, speaker)

        self._do(change)

    def set_playing(self, playing: bool) -> None:
        """A game is being streamed to or from this computer: it comes before the pictures of the call."""

        def change() -> None:
            self._media.playing = playing
            if self._media.engine is not None:
                self._media.engine.set_playing(playing)

        self._do(change)

    # From the media (media.Reports), on the asyncio thread

    def signal(self, peer: str, kind: str, gen: int, body: Message) -> None:
        self._client.media_signal(peer, kind, gen, body)

    def link(self, peer: str, gen: int, state: str) -> None:
        self._client.peer_link(peer, gen, state)

    def speaking(self, peer: str, speaking: bool) -> None:
        (self._speaking.add if speaking else self._speaking.discard)(peer)
        self._to_window(self._window.speaking_changed, frozenset(self._speaking))

    def picture(self, peer: str, kind: str, sink: Any) -> None:
        self._to_window(self._window.picture_changed, peer, kind, sink)

    def source_ended(self, kind: str, reason: str) -> None:
        if kind == "screen":
            self._client.stop_presenting()
        elif kind == "camera":
            self._client.set_camera(False)
        elif kind == "voice":
            self._client.set_muted(True)
        self._to_window(self._window.source_ended, kind, reason)

    # Messages

    def write(self, conversation: str, text: str, reply_to: str = "", kept: Callable[[bool], object] = lambda _kept: None) -> None:
        """Send ``text``; ``kept`` hears whether it is in the conversation, also when it could not be sent."""

        def send() -> None:
            message = None
            try:
                message = self._chat.write(conversation, text, reply_to)
            finally:
                self._to_window(kept, message is not None)
            if message is not None:
                self._chat.send(message)

        if not self._do(send):
            self._to_window(kept, False)

    def write_again(self, seq: int) -> None:
        self._do(lambda: self._chat.write_again(seq))

    def read(self, conversation: str, answer: Callable[[list[ChatMessage]], object], *, before: int = 0, limit: int = 60) -> None:
        self._do(lambda: self._to_window(answer, self._store.messages(conversation, before=before, limit=limit)))

    def mark_seen(self, conversation: str) -> None:
        self._do(lambda: self._store.mark_seen(conversation) and self._refresh())

    def clear(self, conversation: str) -> None:
        def forget() -> None:
            self._store.clear(conversation)
            self._conversation_changed(conversation)

        self._do(forget)

    def set_quiet(self, conversation: str, quiet: bool) -> None:
        def change() -> None:
            self._store.set_quiet(conversation, quiet)
            self._refresh()

        self._do(change)

    def create_group(self, name: str, devices: Iterable[str]) -> None:
        wanted = tuple(devices)

        def create() -> None:
            group = self._chat.create_group(name)
            if group is not None:
                self._invite(group.id, wanted)

        self._do(create)

    def invite_to_group(self, group: str, devices: Iterable[str]) -> None:
        wanted = tuple(devices)
        self._do(lambda: self._invite(group, wanted))

    def _invite(self, group: str, devices: Iterable[str]) -> None:
        for device in devices:
            player = self._store.player(device)
            if player is not None:
                self._chat.invite_to_group(group, player)

    def answer_group(self, group: str, accept: bool) -> None:
        self._do(lambda: self._chat.answer_invitation(group, accept))

    def remove_from_group(self, group: str, device: str) -> None:
        def remove() -> None:
            self._chat.remove_member(group, device)
            going_on = self._host.group_call(group)
            if going_on:
                self._host.remove(going_on, device)

        self._do(remove)

    def leave_group(self, group: str) -> None:
        def leave() -> None:
            if self._client.view.group == group:
                self._client.leave()
            going_on = self._host.group_call(group)
            if going_on:
                self._host.end(going_on)
            self._chat.leave_group(group)

        self._do(leave)

    # Players

    def _shut_out(self, device: str) -> None:
        """No longer trusted: out of the call, the groups kept here and the connection, now."""
        self._host.forget(device)
        if self._client.view.host == device:
            self._client.leave()
            self._client.decline()
        for group in self._store.groups():
            if group.owner == self._id:
                self._chat.shut_out(group.id, device)
        self._chat.stop_delivery(device)
        self._link.distrust(device)
        self._refresh()

    def block(self, device: str, blocked: bool) -> None:
        def change() -> None:
            player = self._store.player(device)
            if player is None:
                return
            self._store.save_player(replace(player, blocked=blocked))
            if blocked:
                self._shut_out(device)
            else:
                self._link.trust(Contact(device, player.certificate, player.addresses))
                self._refresh()

        self._do(change)

    def remove_player(self, device: str) -> None:
        def remove() -> None:
            self._shut_out(device)
            self._store.remove_player(device)

        self._do(remove)

    def same_person(self, device: str, other: str) -> None:
        """``device`` belongs to the person of ``other``, or to nobody else with ``""``: they ring together."""

        def change() -> None:
            player, known = self._store.player(device), self._store.player(other) if other else None
            if player is not None:
                self._store.save_player(replace(player, person=known.person if known is not None else secrets.token_hex(16)))
                self._refresh()

        self._do(change)

    # Invitations

    def invite(self, answer: Callable[[protocol.Invite | None], object]) -> None:
        """Make an invitation for one person; ``None`` without a network others can reach."""

        def make() -> None:
            now = time.monotonic()
            self._invitations = {key: each for key, each in self._invitations.items() if each.until > now - INVITE_SECONDS}
            while len(self._invitations) >= MAX_INVITES:
                self._invitations.pop(next(iter(self._invitations)))
            addresses = tuple(protocol.join_address(address, self._link.port) for address in self.call_addresses)[:16]
            if not addresses:
                self._to_window(answer, None)
                return
            made = protocol.Invite(secrets.token_hex(16), secrets.token_urlsafe(24), self._id, self._profile.name, addresses, int(time.time()) + INVITE_SECONDS)
            self._invitations[made.id] = _Invitation(made.secret, now + INVITE_SECONDS)
            self._to_window(answer, made)

        self._do(make)

    def revoke(self, invite: str) -> None:
        self._do(lambda: self._invitations.pop(invite, None))

    def redeem(self, invite: str, secret: str, request: PairRequest) -> str:
        known = self._invitations.get(invite)
        if known is None or not secrets.compare_digest(known.secret.encode(), secret.encode()):
            return "unknown"
        if known.used:
            return "used"
        if time.monotonic() >= known.until:
            return "expired"
        if request.id in self._approvals or request.id == self._id:
            return "busy"
        known.used = True
        return ""

    async def approve(self, request: PairRequest) -> bool:
        answer = asyncio.get_running_loop().create_future()
        self._approvals[request.id] = answer
        self._to_window(self._window.pair_asked, request, protocol.safety_code(self._id, request.id))
        try:
            accepted = await answer
        finally:
            del self._approvals[request.id]
            self._to_window(self._window.pair_gone, request.id)
        if accepted:
            self._befriend(request, wait=SECOND_DIALER_WAITS)
        return accepted

    def answer_pair(self, device: str, accept: bool) -> None:
        def settle() -> None:
            waiting = self._approvals.get(device)
            if waiting is not None and not waiting.done():
                waiting.set_result(accept)

        self._do(settle)

    def _befriend(self, request: PairRequest, *, wait: float) -> None:
        known = self._store.player(request.id)
        person = known.person if known is not None else secrets.token_hex(16)
        self._store.save_player(Player(request.id, request.name, request.device, request.platform, person, request.certificate, request.addresses[:8]))
        self._link.trust(Contact(request.id, request.certificate, request.addresses[:8]), wait=wait)
        self._refresh()

    def accept_invite(self, text: str, waiting: Callable[[str, str], object], done: Callable[[str, str], object]) -> None:
        """Redeem an invitation. ``waiting(name, code)``, then ``done(device, reason)`` with an empty reason when it worked."""

        async def redeem() -> None:
            try:
                invite = protocol.Invite.from_uri(text)
                code = protocol.safety_code(self._id, invite.device)
                request = await self._link.accept_invite(invite, lambda who: self._to_window(waiting, protocol.clean_name(who["name"]) or invite.name, code))
            except protocol.ProtocolError as error:
                self._to_window(done, "", "newer" if str(error) == "newer invitation" else "damaged")
            except PairError as error:
                self._to_window(done, "", error.reason)
            else:
                self._befriend(request, wait=0)  # the inviter accepted this device already
                self._refresh_now()  # the window knows the player before it opens the conversation
                self._to_window(done, request.id, "")

        def begin() -> None:
            self._stop_redeeming()
            self._redeeming = self._spawn(redeem())

        self._do(begin)

    def _stop_redeeming(self) -> None:
        if self._redeeming is not None:
            self._redeeming.cancel()
            self._redeeming = None

    def cancel_invite(self) -> None:
        self._do(self._stop_redeeming)


def _gstreamer(players: Players) -> Media:
    from big_remote_play.players.media import MediaEngine

    loop = players._loop
    assert loop is not None

    def post(work: Callable[..., object], *arguments: Any) -> None:
        try:
            loop.call_soon_threadsafe(work, *arguments)
        except RuntimeError:
            pass  # a last message of a pipeline after the program's part ended

    return MediaEngine(players, post, loop.call_later, local_addresses=lambda: list(players.call_addresses))
