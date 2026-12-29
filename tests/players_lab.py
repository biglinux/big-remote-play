"""Several players' devices in one process, talking over real TLS on the loopback address."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

from big_remote_play.players.calls import CallView
from big_remote_play.players.session import Players, Profile, Window
from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretStore


class FakeMedia:
    """The engine's side of a call without devices: two peers that greet each other are connected."""

    def __init__(self, players: Players) -> None:
        self.players = players
        self.began = False
        self.peers: dict[str, int] = {}
        self.microphone = self.camera = self.screen = False
        self.viewers: frozenset[str] = frozenset()

    def use_devices(self, microphone: str, speaker: str) -> None: ...

    def set_voice_volume(self, volume: float) -> None: ...

    def set_playing(self, playing: bool) -> None: ...

    def begin(self) -> None:
        self.began = True

    def end(self) -> None:
        self.began = self.microphone = self.camera = self.screen = False
        self.peers.clear()

    def add_peer(self, peer: str, *, offer: bool, gen: int) -> None:
        self.peers[peer] = gen
        if offer:
            self.players.signal(peer, "offer", gen, {"sdp": "x"})

    def remove_peer(self, peer: str) -> None:
        self.peers.pop(peer, None)

    def signal(self, peer: str, kind: str, gen: int, body: dict) -> None:
        self.peers[peer] = gen
        if kind == "offer":
            self.players.signal(peer, "answer", gen, {"sdp": "y"})
        self.players.link(peer, gen, "connected")

    def set_microphone(self, on: bool) -> None:
        self.microphone = on

    def use_camera(self, make: object) -> None: ...

    def set_camera(self, on: bool) -> None:
        self.camera = on

    def open_screen(self, make: Callable[[], list]) -> None:
        make()
        self.screen = True

    def set_viewers(self, viewers: frozenset[str]) -> None:
        self.viewers = viewers

    def stop_screen(self) -> None:
        self.screen = False
        self.viewers = frozenset()


class Device(Window):
    """One device and everything its window was told."""

    def __init__(self, folder: Path, name: str, *, missing: tuple[str, ...] = ()) -> None:
        self.name = name
        self.id = ""
        self.arrived: list = []
        self.asked: list = []
        self.ended: list = []
        self.full: list = []
        self.calls: list[CallView] = [CallView()]
        self.media: FakeMedia | None = None
        folder.mkdir(exist_ok=True)
        keyring = SecretStore(InMemorySecretBackend())
        self.players = Players(
            folder,
            self,
            lambda work, *arguments: work(*arguments),
            profile=lambda: Profile(self.name, f"{self.name}'s device", discoverable=False),
            make_media=self._make_media,
            make_keyring=lambda **_: keyring,
            addresses=lambda: ("127.0.0.1",),
            missing=lambda: list(missing),
            port=0,
        )

    def _make_media(self, players: Players) -> FakeMedia:
        self.media = FakeMedia(players)
        return self.media

    def message_arrived(self, message) -> None:
        self.arrived.append(message)

    def call_changed(self, view: CallView) -> None:
        self.calls.append(view)

    def pair_asked(self, request, code: str) -> None:
        self.asked.append((request, code))

    def source_ended(self, kind: str, reason: str) -> None:
        self.ended.append((kind, reason))

    def no_room(self, conversation: str) -> None:
        self.full.append(conversation)

    @property
    def call(self) -> CallView:
        return self.calls[-1]

    def start(self) -> Device:
        self.players.start()
        until(lambda: self.players.overview.state == "on", 30)  # so does creating it
        self.id = self.players.overview.my_id
        self.players._wanted_port = self.players.overview.port  # a device comes back where it was
        return self

    def stop(self) -> None:
        thread = self.players.stop()
        if thread is not None:
            thread.join(30)  # closing the history waits for a busy disk
            assert not thread.is_alive()

    def messages(self, conversation: str) -> list:
        found: list = []
        done = threading.Event()
        self.players.read(conversation, lambda messages: (found.extend(messages), done.set()))
        assert done.wait(5)
        return found

    def texts(self, conversation: str) -> list[str]:
        return [message.text for message in self.messages(conversation)]

    def online(self, other: Device) -> bool:
        view = self.players.overview.player(other.id)
        return view is not None and view.online


def until(true: Callable[[], object], seconds: float = 8.0) -> None:
    deadline = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.01)


def invitation(device: Device) -> str:
    made: list = []
    device.players.invite(made.append)
    until(lambda: made)
    return made[0].to_uri()


def befriend(inviter: Device, guest: Device) -> tuple[str, str]:
    """Pair them and wait for the connection; the codes both people saw."""
    seen: list[str] = []
    done: list[tuple[str, str]] = []
    asked = len(inviter.asked)
    guest.players.accept_invite(invitation(inviter), lambda _name, code: seen.append(code), lambda device, reason: done.append((device, reason)))
    until(lambda: len(inviter.asked) > asked or done)
    assert not done, done
    request, code = inviter.asked[-1]
    inviter.players.answer_pair(request.id, True)
    until(lambda: done)
    assert done == [(inviter.id, "")]
    until(lambda: inviter.online(guest) and guest.online(inviter))
    return code, seen[0]
