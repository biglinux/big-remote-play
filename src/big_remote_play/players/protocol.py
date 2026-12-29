"""What two players' devices say to each other, and what is refused.

The contract, shared with the Android application, is described in
``docs/comunicacao/02-arquitetura-e-protocolo.md``; both programs run the same
test vectors (``tests/fixtures/players-protocol.json``). Every message is one
JSON object behind a four-byte length, inside TLS.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import re
import ssl
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

VERSION = 1
OLDEST_VERSION = 1
DEFAULT_PORT = 48210
MAX_FRAME = 128 * 1024
MAX_TEXT = 4000
MAX_NAME = 48
MAX_MEMBERS = 16
MAX_IN_CALL = 4
INVITE_PREFIX = "brpplayers://invite/"
# The offer of a WebRTC connection comes from the higher rank, so that the two
# media stacks always meet in the same roles.
RANK_DESKTOP = 20
RANK_ANDROID = 10

_HEADER = struct.Struct(">I")
_DEVICE_ID = re.compile(r"[0-9a-f]{64}\Z")
_ITEM_ID = re.compile(r"[0-9a-f]{32}\Z")
_WORD = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")
_SHARED_ADDRESS_SPACE = ipaddress.ip_network("100.64.0.0/10")


class ProtocolError(ValueError):
    """The other side sent something this version does not accept."""


def _device_id(value: object) -> bool:
    return isinstance(value, str) and _DEVICE_ID.match(value) is not None


def _item_id(value: object) -> bool:
    return isinstance(value, str) and _ITEM_ID.match(value) is not None


def _word(value: object) -> bool:
    return isinstance(value, str) and _WORD.match(value) is not None


def _flag(value: object) -> bool:
    return isinstance(value, bool)


def _number(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53


def _text(limit: int, *, empty: bool = False) -> Callable[[object], bool]:
    """At most ``limit`` Unicode code points."""
    return lambda value: isinstance(value, str) and len(value) <= limit and (empty or value.strip() != "") and _LONE_SURROGATE.search(value) is None


def _list(item: Callable[[object], bool], limit: int) -> Callable[[object], bool]:
    return lambda value: isinstance(value, list) and len(value) <= limit and all(item(entry) for entry in value)


def _signal(value: object) -> bool:
    """Addresses come only as ``ice`` signals, where each is checked, never inside a description."""
    return isinstance(value, dict) and "candidate:" not in str(value.get("sdp", ""))


def _conversation(value: object) -> bool:
    return value == "direct" or _item_id(value)


def _person(value: object) -> bool:
    return isinstance(value, dict) and _device_id(value.get("id")) and _NAME(value.get("name")) and _DEVICE_NAME(value.get("device"))


def _member(value: object) -> bool:
    return _person(value) and isinstance(value, dict) and _number(value.get("rank")) and all(_flag(value.get(key)) for key in ("joined", "muted", "camera", "away"))


_NAME = _text(MAX_NAME)
_DEVICE_NAME = _text(MAX_NAME, empty=True)
_IDENTITY = {"name": _NAME, "device": _DEVICE_NAME, "platform": _word, "port": _number}
_CALL = {"call": _item_id}

# type -> (required fields, optional fields)
MESSAGES: Mapping[str, tuple[Mapping[str, Callable[[Any], bool]], Mapping[str, Callable[[Any], bool]]]] = {
    "hello": ({"v": _number, "min": _number, **_IDENTITY, "caps": _list(_word, 32), "rank": _number}, {"addrs": _list(_text(64), 16)}),
    "bye": ({"reason": _word}, {}),
    "ping": ({}, {}),
    "pong": ({}, {}),
    "pair": ({"v": _number, "min": _number, "invite": _item_id, "secret": _text(64), "cert": _text(4096), **_IDENTITY}, {"addrs": _list(_text(64), 16)}),
    "pair.wait": ({"name": _NAME, "device": _DEVICE_NAME, "platform": _word}, {}),
    "pair.done": ({}, {}),
    "pair.no": ({"reason": _word}, {}),
    "msg": ({"id": _item_id, "conv": _conversation, "text": _text(MAX_TEXT), "at": _number}, {"re": _item_id, "from": _person}),
    "msg.ok": ({"ids": _list(_item_id, 256)}, {}),
    "msg.no": ({"id": _item_id, "reason": _word}, {}),
    "group": ({"id": _item_id, "name": _NAME, "rev": _number, "members": _list(_person, MAX_MEMBERS)}, {}),
    "group.invite": ({"id": _item_id, "name": _NAME}, {}),
    "group.join": ({"id": _item_id}, {}),
    "group.leave": ({"id": _item_id}, {}),
    "group.gone": ({"id": _item_id}, {}),
    "call.start": ({**_CALL, "group": _item_id, "video": _flag}, {}),
    "call.ring": ({**_CALL, "from": _person, "video": _flag, "secs": _number}, {"group": _item_id}),
    "call.accept": (_CALL, {}),
    "call.decline": (_CALL, {}),
    "call.busy": (_CALL, {}),
    "call.leave": (_CALL, {}),
    "call.rejoin": (_CALL, {}),
    "call.self": ({**_CALL, "muted": _flag, "camera": _flag}, {}),
    "call.stage": ({**_CALL, "on": _flag}, {}),
    "call.roster": ({**_CALL, "rev": _number, "members": _list(_member, MAX_MEMBERS)}, {"presenter": _device_id}),
    "call.signal": ({**_CALL, "peer": _device_id, "kind": _word, "gen": _number, "body": _signal}, {}),
    "call.end": ({**_CALL, "reason": _word}, {}),
}


def check(message: object) -> dict[str, Any] | None:
    """``message`` when it is one of ours, ``None`` for a type only a newer version knows."""
    if not isinstance(message, dict) or not isinstance(message.get("t"), str):
        raise ProtocolError("not a message")
    contract = MESSAGES.get(message["t"])
    if contract is None:
        return None
    required, optional = contract
    for name, valid in required.items():
        if not valid(message.get(name)):
            raise ProtocolError(f"{message['t']}: {name}")
    for name, valid in optional.items():
        if name in message and not valid(message[name]):
            raise ProtocolError(f"{message['t']}: {name}")
    return message


def encode(message: Mapping[str, Any]) -> bytes:
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
    if len(body) > MAX_FRAME:
        raise ProtocolError("message too long")
    return _HEADER.pack(len(body)) + body


def frame_length(header: bytes) -> int:
    (length,) = _HEADER.unpack(header)
    if not 2 <= length <= MAX_FRAME:
        raise ProtocolError("frame length")
    return length


def decode(body: bytes) -> dict[str, Any] | None:
    """One frame's message; ``None`` when a newer version's type is to be ignored."""
    try:
        message = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise ProtocolError("not JSON") from error
    return check(message)


def common_version(theirs: int, their_oldest: int) -> int | None:
    """The version both speak, or ``None`` when one side is too old for the other."""
    version = min(VERSION, theirs)
    return version if version >= max(OLDEST_VERSION, their_oldest) else None


def device_id(certificate: bytes) -> str:
    """A device is its key: the SHA-256 of its certificate (DER)."""
    return hashlib.sha256(certificate).hexdigest()


def certificate_text(certificate: bytes) -> str:
    return base64.b64encode(certificate).decode("ascii")


def certificate_bytes(text: str) -> bytes:
    """A DER certificate as sent while pairing; only one that TLS can load is kept."""
    try:
        certificate = base64.b64decode(text, validate=True)
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=certificate)
    except (binascii.Error, ValueError, ssl.SSLError) as error:
        raise ProtocolError("certificate") from error
    return certificate


def safety_code(one: str, other: str) -> str:
    """Six digits both people see while they trust each other's devices."""
    low, high = sorted((one, other))
    digest = hashlib.sha256(f"brp-players-pair:{low}:{high}".encode("ascii")).digest()
    code = int.from_bytes(digest[:4], "big") % 1_000_000
    return f"{code // 1000:03d} {code % 1000:03d}"


def offers(my_rank: int, my_id: str, their_rank: int, their_id: str) -> bool:
    """Whether this side makes the WebRTC offer."""
    return my_id < their_id if my_rank == their_rank else my_rank > their_rank


def keeps_own_call(my_id: str, their_id: str) -> bool:
    """Two people called each other at the same moment: whose call stays."""
    return my_id < their_id


def clean_name(text: str) -> str:
    """A name as shown: one line, no control or direction-changing characters."""
    return " ".join(_CONTROL.sub("", text).split())[:MAX_NAME]


def clean_text(text: str) -> str:
    return _CONTROL.sub("", text.replace("\r\n", "\n")).strip()[:MAX_TEXT]


def split_address(text: str) -> tuple[str, int] | None:
    """``host:port`` or ``[host]:port`` on a private network, or ``None``."""
    host, _, port = text.rpartition(":")
    host = host.removeprefix("[").removesuffix("]")
    if not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535 or not private_host(host):
        return None
    return host, int(port)


def join_address(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def private_host(host: str) -> bool:
    """Whether ``host`` is on a local or private network; nothing else is dialed or answered."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    address = mapped or address
    if address.is_unspecified or address.is_multicast:
        return False
    return address.is_private or address.is_link_local or (address.version == 4 and address in _SHARED_ADDRESS_SPACE)


@dataclass(frozen=True)
class Invite:
    """One use of trust, handed over by a channel the two people already have."""

    id: str
    secret: str
    device: str
    name: str
    addresses: tuple[str, ...]
    expires: int  # seconds since the epoch, on the inviter's clock, which alone decides

    def to_uri(self) -> str:
        payload = {"v": VERSION, "i": self.id, "s": self.secret, "k": self.device, "n": self.name, "a": list(self.addresses), "e": self.expires}
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        return INVITE_PREFIX + base64.urlsafe_b64encode(body).decode().rstrip("=")

    @classmethod
    def from_uri(cls, text: str) -> Invite:
        text = "".join(text.split())
        if not text.startswith(INVITE_PREFIX) or len(text) > 4096:
            raise ProtocolError("not an invitation")
        body = text.removeprefix(INVITE_PREFIX)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", body):
            raise ProtocolError("invitation alphabet")
        try:
            data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8"))
        except (binascii.Error, ValueError, RecursionError) as error:
            raise ProtocolError("invitation is damaged") from error
        if not isinstance(data, dict) or not _number(data.get("v")):
            raise ProtocolError("invitation is damaged")
        if data["v"] > VERSION:
            raise ProtocolError("newer invitation")
        checks = {"i": _item_id, "s": _text(64), "k": _device_id, "n": _NAME, "a": _list(_text(64), 16), "e": _number}
        if not all(valid(data.get(key)) for key, valid in checks.items()):
            raise ProtocolError("invitation is damaged")
        addresses = tuple(address for address in data["a"] if split_address(address))
        if not addresses:
            raise ProtocolError("invitation has no usable address")
        return cls(data["i"], data["s"], data["k"], clean_name(data["n"]), addresses, data["e"])
