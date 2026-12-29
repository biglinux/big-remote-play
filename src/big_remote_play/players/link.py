"""The authenticated connections between this device and its players.

Everything here runs on one asyncio loop. A connection is trusted because the
certificate it presented is one the person accepted before; an address or a
network never is. Two devices keep a single connection: when both dial at
once, the one dialed by the lower device id stays.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import random
import socket
import ssl
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from big_remote_play.players import protocol
from big_remote_play.players.identity import PEER_NAME, Identity, peer_id

_log = logging.getLogger("big-remoteplay")

PORTS_TRIED = 10
CONNECT_TIMEOUT = 6.0
# The lower device id dials first, so that two devices rarely meet halfway.
SECOND_DIALER_WAITS = 1.5
HELLO_TIMEOUT = 10.0
PING_EVERY = 20.0
SILENT_AFTER = 50.0
DUPLICATE_PROBE = 4.0
APPROVAL_TIMEOUT = 120.0
DIAL_DELAYS = (2.0, 5.0, 15.0, 45.0, 120.0)
MAX_PENDING_WRITE = 1024 * 1024
MAX_STRANGERS = 16
# A burst of WebRTC candidates or late messages is ordinary; a steady flood is read no faster than this.
RATE_PER_SECOND = 40
RATE_BURST = 400

Message = dict[str, Any]


@dataclass(frozen=True)
class Contact:
    """Someone's device, as the person accepted it."""

    id: str
    certificate: bytes
    addresses: tuple[str, ...]


@dataclass(frozen=True)
class PairRequest:
    """A device that redeems one of this device's invitations."""

    id: str
    certificate: bytes
    name: str
    device: str
    platform: str
    addresses: tuple[str, ...]


class Listener(Protocol):
    """Who the connections report to, always on the loop's thread."""

    def my_hello(self) -> Message: ...

    def player_online(self, device: str, hello: Message, address: str) -> None: ...

    def player_offline(self, device: str, reason: str) -> None: ...

    def player_unreachable(self, device: str) -> None:
        """Why ``device`` is not connected changed (:attr:`Link.problems`)."""
        ...

    def player_said(self, device: str, message: Message) -> None: ...

    def player_heard(self, device: str, mark: str) -> None:
        """``device`` handled everything sent to it before :meth:`Link.mark`."""
        ...

    def redeem(self, invite: str, secret: str, request: PairRequest) -> str:
        """``""`` when the invitation is good, else the reason to refuse it."""
        ...

    async def approve(self, request: PairRequest) -> bool: ...


class PairError(Exception):
    """Why an invitation did not work: a word of the protocol, or ``unreachable``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _read(reader: asyncio.StreamReader) -> Message | None:
    length = protocol.frame_length(await reader.readexactly(4))
    return protocol.decode(await reader.readexactly(length))


async def _read_known(reader: asyncio.StreamReader, timeout: float) -> Message:
    async with asyncio.timeout(timeout):
        while True:
            message = await _read(reader)
            if message is not None:
                return message


def _listen(port: int) -> socket.socket:
    """One port for IPv4 and IPv6, or for IPv4 alone where the computer has no IPv6."""
    if socket.has_dualstack_ipv6():
        return socket.create_server(("", port), family=socket.AF_INET6, dualstack_ipv6=True)
    return socket.create_server(("", port))


def _listen_near(port: int) -> socket.socket:
    """``port`` or one just after it, for a second person on this computer: friends remember it."""
    for each in range(port, port + PORTS_TRIED) if port else ():
        try:
            return _listen(each)
        except OSError:
            continue
    return _listen(0)


def _host_of(writer: asyncio.StreamWriter) -> str:
    peer = writer.get_extra_info("peername")
    return str(peer[0]).partition("%")[0].removeprefix("::ffff:") if peer else ""


@dataclass
class _Connection:
    device: str
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    dialed_by: str
    heard: float
    allowance: float = RATE_BURST
    closing: bool = False
    marks: deque[str] = field(default_factory=deque)  # of the pings without an answer; "" for a mere sign of life
    tasks: list[asyncio.Task] = field(default_factory=list)

    def send(self, message: Mapping[str, Any]) -> bool:
        if self.closing or self.writer.is_closing():
            return False
        if self.writer.transport.get_write_buffer_size() > MAX_PENDING_WRITE:
            self.writer.transport.abort()  # the other side stopped reading
            return False
        self.writer.write(protocol.encode(message))
        return True

    def ping(self, mark: str = "") -> None:
        if self.send({"t": "ping"}):
            self.marks.append(mark)

    def answered(self) -> str:
        """The mark of the ping that a pong answers."""
        return self.marks.popleft() if self.marks else ""


class Link:
    """This device's listening port and its connection to each known player."""

    def __init__(self, identity: Identity, listener: Listener, *, allowed: Callable[[str], bool] = protocol.private_host) -> None:
        self.identity = identity
        self._listener = listener
        self._allowed = allowed
        self._contacts: dict[str, Contact] = {}
        self._connections: dict[str, _Connection] = {}
        self._dialers: dict[str, asyncio.Task] = {}
        self._wake: dict[str, asyncio.Event] = {}
        self._tasks: set[asyncio.Task] = set()
        self._strangers = 0
        self._server: asyncio.Server | None = None
        self.port = 0
        self.problems: dict[str, str] = {}  # device -> why the last attempt failed

    async def start(self, port: int = protocol.DEFAULT_PORT) -> None:
        """Listen, on another free port when ``port`` is taken."""
        listening = _listen_near(port)
        self.port = listening.getsockname()[1]
        self._server = await asyncio.start_server(self._accept, sock=listening, limit=protocol.MAX_FRAME + 4)
        for device in self._contacts:
            self._dial(device)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for dialer in self._dialers.values():
            dialer.cancel()
        self._dialers.clear()
        for connection in list(self._connections.values()):
            connection.send({"t": "bye", "reason": "going"})
            self._drop(connection, "going")
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, coroutine) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # Contacts

    def trust(self, contact: Contact, *, wait: float | None = None) -> None:
        """Accept ``contact`` and look for it, after ``wait`` seconds when the caller knows who dials first."""
        self._contacts[contact.id] = contact
        if self._server is not None:
            self._dial(contact.id, wait)

    def distrust(self, device: str) -> None:
        self._contacts.pop(device, None)
        self.problems.pop(device, None)
        dialer = self._dialers.pop(device, None)
        if dialer is not None:
            dialer.cancel()
        connection = self._connections.get(device)
        if connection is not None:
            connection.send({"t": "bye", "reason": "removed"})
            self._drop(connection, "removed")

    def online(self, device: str) -> bool:
        return device in self._connections

    def send(self, device: str, message: Mapping[str, Any]) -> bool:
        connection = self._connections.get(device)
        return connection is not None and connection.send(message)

    def mark(self, device: str, mark: str) -> None:
        """Report ``mark`` once ``device`` handled what was sent until now; never, when the connection ends first."""
        connection = self._connections.get(device)
        if connection is not None:
            connection.ping(mark)

    def look_again(self, device: str | None = None, address: str = "") -> None:
        """The network changed, or ``device`` was seen at ``address``: try now instead of later."""
        if device is not None and address and device in self._contacts:
            known = self._contacts[device]
            self._contacts[device] = Contact(known.id, known.certificate, tuple(dict.fromkeys((address, *known.addresses)))[:8])
        for each in [device] if device is not None else list(self._wake):
            wake = self._wake.get(each)
            if wake is not None:
                wake.set()

    # Dialing

    def _dial(self, device: str, wait: float | None = None) -> None:
        dialer = self._dialers.get(device)
        if self._server is not None and device not in self._connections and (dialer is None or dialer.done()):
            self._wake[device] = asyncio.Event()
            self._dialers[device] = self._spawn(self._keep_dialing(device, wait if wait is not None else SECOND_DIALER_WAITS if self.identity.id > device else 0))

    async def _keep_dialing(self, device: str, wait: float) -> None:
        attempt = 0
        if wait:
            await self._pause(device, wait)
        while device in self._contacts and device not in self._connections:
            reason = "no-route"
            for address in self._contacts[device].addresses:
                reason = await self._dial_once(device, address)
                if reason == "":
                    self.problems.pop(device, None)
                    return
                if reason in ("version", "removed"):
                    break
            # What the other side said stands until it says something else.
            said = self.problems.get(device) in ("version", "removed") and reason in ("no-route", "refused")
            if not said and device not in self._connections and self.problems.get(device) != reason:
                self.problems[device] = reason
                self._listener.player_unreachable(device)
            woken = await self._pause(device, DIAL_DELAYS[min(attempt, len(DIAL_DELAYS) - 1)] * random.uniform(0.8, 1.2))
            attempt = 0 if woken else attempt + 1

    async def _pause(self, device: str, seconds: float) -> bool:
        """Wait, or go on at once when :meth:`look_again` says so (``True``)."""
        wake = self._wake[device]
        wake.clear()
        try:
            await asyncio.wait_for(wake.wait(), seconds)
        except TimeoutError:
            return False
        return True

    async def _dial_once(self, device: str, address: str) -> str:
        """``""`` once connected, else why not."""
        target = protocol.split_address(address)
        if target is None or not self._allowed(target[0]):
            return "no-route"
        try:
            context = self.identity.client_context(self._contacts[device].certificate)
            async with asyncio.timeout(CONNECT_TIMEOUT):
                reader, writer = await asyncio.open_connection(*target, ssl=context, server_hostname=PEER_NAME, limit=protocol.MAX_FRAME + 4)
        except ssl.SSLCertVerificationError:
            return "no-route"  # another device has this address now
        except ssl.SSLError:
            return "refused"
        except OSError:
            return "no-route"
        try:
            writer.write(protocol.encode(self._listener.my_hello()))
            hello = await _read_known(reader, HELLO_TIMEOUT)
        except ssl.SSLError:
            writer.transport.abort()
            return "removed"  # it no longer knows this device's certificate
        except (OSError, asyncio.IncompleteReadError, protocol.ProtocolError):
            writer.transport.abort()
            return "no-route"
        if hello["t"] == "bye":
            writer.transport.abort()
            return hello["reason"]
        if hello["t"] != "hello":
            writer.transport.abort()
            return "no-route"
        return self._adopt(device, reader, writer, hello, dialed_by=self.identity.id)

    # Answering

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._spawn(self._answer(reader, writer))

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        host = _host_of(writer)
        if not self._allowed(host) or self._strangers >= MAX_STRANGERS:
            writer.transport.abort()
            return
        self._strangers += 1
        try:
            async with asyncio.timeout(HELLO_TIMEOUT):
                await writer.start_tls(self.identity.server_context(contact.certificate for contact in self._contacts.values()))
            device = peer_id(writer.get_extra_info("ssl_object"))
            first = await _read_known(reader, HELLO_TIMEOUT)
            if device and first["t"] == "hello":
                self._welcome(device, reader, writer, first)
            elif not device and first["t"] == "pair":
                await self._answer_pair(reader, writer, first)
            else:
                writer.transport.abort()
        except (OSError, asyncio.IncompleteReadError, protocol.ProtocolError) as error:
            _log.info("[PLAYERS] A connection ended before it was accepted: %s", type(error).__name__)
            writer.transport.abort()
        finally:
            self._strangers -= 1

    def _welcome(self, device: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, hello: Message) -> None:
        # Forgotten between the handshake and now.
        if device not in self._contacts:
            self._refuse(writer, "removed")
        elif protocol.common_version(hello["v"], hello["min"]) is None:
            self.problems[device] = "version"
            self._refuse(writer, "version")
        else:
            writer.write(protocol.encode(self._listener.my_hello()))
            self._adopt(device, reader, writer, hello, dialed_by=device)

    @staticmethod
    def _refuse(writer: asyncio.StreamWriter, reason: str) -> None:
        writer.write(protocol.encode({"t": "bye", "reason": reason}))
        writer.close()

    def _adopt(self, device: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, hello: Message, *, dialed_by: str) -> str:
        """Make this the connection to ``device``; ``""`` or the reason it was not kept."""
        if protocol.common_version(hello["v"], hello["min"]) is None:
            self._refuse(writer, "version")
            return "version"
        old = self._connections.get(device)
        if old is not None:
            if old.dialed_by != dialed_by and old.dialed_by == min(self.identity.id, device):
                self._refuse(writer, "duplicate")
                # The other side dials only when it lost its end, or at the same moment as this one.
                asked = asyncio.get_running_loop().time()
                old.ping()
                asyncio.get_running_loop().call_later(DUPLICATE_PROBE, lambda: old.heard < asked and self._drop(old, "lost"))
                return ""
            self._drop(old, "replaced")
        connection = _Connection(device, reader, writer, dialed_by, asyncio.get_running_loop().time())
        self._connections[device] = connection
        self.problems.pop(device, None)
        connection.tasks = [self._spawn(self._receive(connection)), self._spawn(self._keep_alive(connection))]
        self._listener.player_online(device, hello, _host_of(writer))
        return ""

    async def _receive(self, connection: _Connection) -> None:
        loop = asyncio.get_running_loop()
        reason = "lost"
        try:
            while True:
                message = await _read(connection.reader)
                now = loop.time()
                connection.allowance = min(RATE_BURST, connection.allowance + (now - connection.heard) * RATE_PER_SECOND) - 1
                connection.heard = now
                if connection.allowance < 0:
                    await asyncio.sleep(-connection.allowance / RATE_PER_SECOND)
                if message is None:
                    continue
                if message["t"] == "pong":
                    if mark := connection.answered():
                        self._listener.player_heard(connection.device, mark)
                elif message["t"] == "ping":
                    connection.send({"t": "pong"})
                elif message["t"] == "bye":
                    reason = message["reason"]
                    break
                else:
                    self._listener.player_said(connection.device, message)
        except (OSError, asyncio.IncompleteReadError):
            pass  # the connection ended
        except protocol.ProtocolError as error:
            _log.warning("[PLAYERS] Connection closed: %s", error)
            reason = "protocol"
        self._drop(connection, reason)

    async def _keep_alive(self, connection: _Connection) -> None:
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(PING_EVERY)
            if loop.time() - connection.heard > SILENT_AFTER:
                self._drop(connection, "lost")
                return
            connection.ping()

    def _drop(self, connection: _Connection, reason: str) -> None:
        if connection.closing:
            return
        connection.closing = True
        connection.writer.close()
        current = asyncio.current_task()
        for task in connection.tasks:
            if task is not current:
                task.cancel()
        if self._connections.get(connection.device) is not connection:
            return
        del self._connections[connection.device]
        if reason in ("version", "removed"):
            self.problems[connection.device] = reason
        if reason != "replaced":
            self._listener.player_offline(connection.device, reason)
            if connection.device in self._contacts:
                self._dial(connection.device)

    # Invitations

    async def _answer_pair(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, first: Message) -> None:
        if protocol.common_version(first["v"], first["min"]) is None:
            self._no_pair(writer, "version")
            return
        try:
            certificate = protocol.certificate_bytes(first["cert"])
        except protocol.ProtocolError:
            self._no_pair(writer, "unknown")
            return
        host = _host_of(writer)
        offered = [protocol.join_address(host, first["port"]), *first.get("addrs", [])] if first["port"] else first.get("addrs", [])
        request = PairRequest(
            protocol.device_id(certificate),
            certificate,
            protocol.clean_name(first["name"]) or "?",
            protocol.clean_name(first["device"]),
            first["platform"],
            tuple(dict.fromkeys(address for address in offered if protocol.split_address(address))),
        )
        refusal = self._listener.redeem(first["invite"], first["secret"], request)
        if refusal:
            self._no_pair(writer, refusal)
            return
        hello = self._listener.my_hello()
        writer.write(protocol.encode({"t": "pair.wait", "name": hello["name"], "device": hello["device"], "platform": hello["platform"]}))
        # The person may take a while; the other side leaving ends the question.
        approval = asyncio.ensure_future(self._listener.approve(request))
        gone = asyncio.ensure_future(reader.read(1))
        try:
            await asyncio.wait((approval, gone), timeout=APPROVAL_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
            if approval.done() and approval.result():
                writer.write(protocol.encode({"t": "pair.done"}))
                writer.close()
            else:
                self._no_pair(writer, "declined")
        finally:
            for task in (approval, gone):
                task.cancel()
            await asyncio.gather(approval, gone, return_exceptions=True)

    @staticmethod
    def _no_pair(writer: asyncio.StreamWriter, reason: str) -> None:
        writer.write(protocol.encode({"t": "pair.no", "reason": reason}))
        writer.close()

    async def accept_invite(self, invite: protocol.Invite, waiting: Callable[[Message], None]) -> PairRequest:
        """Redeem ``invite``; the device to trust, or :class:`PairError`.

        ``waiting`` hears who answered while that person decides.
        """
        if invite.device == self.identity.id:
            raise PairError("own")
        reason = "unreachable"
        for address in invite.addresses:
            target = protocol.split_address(address)
            if target is None or not self._allowed(target[0]):
                continue
            try:
                certificate = ssl.PEM_cert_to_DER_cert(await asyncio.to_thread(ssl.get_server_certificate, target, timeout=CONNECT_TIMEOUT))
                if not hmac.compare_digest(protocol.device_id(certificate), invite.device):
                    reason = "interrupted"  # another device answered: it learns nothing of the invitation
                    continue
                context = self.identity.client_context(certificate, anonymous=True)
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    reader, writer = await asyncio.open_connection(*target, ssl=context, server_hostname=PEER_NAME)
            except (OSError, ValueError):
                continue
            try:
                return await self._redeem(invite, certificate, address, reader, writer, waiting)
            except (OSError, asyncio.IncompleteReadError, protocol.ProtocolError):
                reason = "interrupted"
            finally:
                writer.close()
        raise PairError(reason)

    async def _redeem(self, invite: protocol.Invite, certificate: bytes, address: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, waiting: Callable[[Message], None]) -> PairRequest:
        hello = self._listener.my_hello()
        request = {key: hello[key] for key in ("v", "min", "name", "device", "platform", "port", "addrs")}
        writer.write(protocol.encode({"t": "pair", "invite": invite.id, "secret": invite.secret, "cert": protocol.certificate_text(self.identity.certificate), **request}))
        answer = await _read_known(reader, HELLO_TIMEOUT)
        if answer["t"] == "pair.wait":
            who = answer
            waiting(who)
            answer = await _read_known(reader, APPROVAL_TIMEOUT + HELLO_TIMEOUT)
            if answer["t"] == "pair.done":
                addresses = tuple(dict.fromkeys((address, *invite.addresses)))
                return PairRequest(invite.device, certificate, protocol.clean_name(who["name"]) or invite.name, protocol.clean_name(who["device"]), who["platform"], addresses)
        if answer["t"] == "pair.no":
            raise PairError(answer["reason"])
        raise protocol.ProtocolError(answer["t"])
