"""Bounded, read-only checks used to explain why a connection can or cannot work.

Nothing in this module changes the system: no firewall rule, route, service or
router mapping is touched. Every network operation has a short timeout.
"""

from __future__ import annotations

import errno
import html
import http.client
import ipaddress
import json
import re
import socket
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from big_remote_play.integration_contracts import SUNSHINE_DEFAULT_BASE_PORT

from .http import TimedResponse

# Project heuristic for the latency label, documented in
# docs/private-network-architecture.md. The measured value is always shown too.
LATENCY_EXCELLENT_MS = 30.0
LATENCY_GOOD_MS = 60.0

NAME_LIMIT = 64

_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_OVERLAY_PREFIXES = ("tailscale", "zt", "ztr")
_VIRTUAL_PREFIXES = ("lo", "docker", "veth", "br-", "virbr", "vnet", "vmnet", "vboxnet", "podman", "cni", "flannel")
_HOSTNAME_RE = re.compile(r"<hostname>([^<]{1,253})</hostname>")
_UNIQUEID_RE = re.compile(r"<uniqueid>([0-9A-Fa-f-]{8,64})</uniqueid>")
_CODEC_MODES_RE = re.compile(r"<ServerCodecModeSupport>(\d{1,10})</ServerCodecModeSupport>")

Runner = Callable[..., subprocess.CompletedProcess]


def classify_latency(milliseconds: float | None) -> str:
    """``excellent``, ``good``, ``high`` or ``unknown``."""
    if milliseconds is None or milliseconds < 0:
        return "unknown"
    if milliseconds <= LATENCY_EXCELLENT_MS:
        return "excellent"
    if milliseconds <= LATENCY_GOOD_MS:
        return "good"
    return "high"


def clean_name(name: str) -> str:
    """A computer's name from the network, without control or direction characters, and short."""
    return "".join(ch for ch in name if ch.isprintable()).strip()[:NAME_LIMIT]


def valid_host(address: str) -> bool:
    """A literal IP (IPv6 also in brackets or with its interface) or a DNS name, never an option, URL or path."""
    text = (address or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if not text or len(text) > 253 or text.startswith("-"):
        return False
    try:
        zone = getattr(ipaddress.ip_address(text), "scope_id", None)
        return zone is None or re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,14}", zone) is not None
    except ValueError:
        pass
    return re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,62})(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}))*\.?", text) is not None


def tcp_outcome(address: str, port: int, *, timeout: float = 1.5) -> str:
    """How a TCP connection attempt ended, from the kernel's answer.

    ``open``; ``refused`` — the computer answered that nothing listens there;
    ``timeout`` — nothing answered (a firewall that drops, or the computer is
    away); ``unreachable`` — refused with an ICMP error (a firewall that
    rejects, or no route); ``error`` otherwise.
    """
    if not valid_host(address) or not 1 <= int(port) <= 65_535:
        return "error"
    try:
        with socket.create_connection((address.strip("[]"), int(port)), timeout=timeout):
            return "open"
    except ConnectionRefusedError:
        return "refused"
    except TimeoutError:
        return "timeout"
    except OSError as error:
        if error.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EACCES, errno.EPERM):
            return "unreachable"
        return "error"


@dataclass(frozen=True)
class SunshineProbe:
    listening: bool
    answered: bool = False
    hostname: str = ""
    uniqueid: str = ""  # the host's identity, as Moonlight records it (``uuid``)
    tcp: str = ""  # tcp_outcome() when Sunshine did not answer
    codec_modes: int = -1  # ServerCodecModeSupport flags; -1 when not reported


def probe_sunshine(address: str, port: int = SUNSHINE_DEFAULT_BASE_PORT, *, timeout: float = 2.0) -> SunshineProbe:
    """Ask the GameStream HTTP port for ``/serverinfo``.

    Sunshine answers this unauthenticated request with an XML document even
    before a client is paired, which distinguishes "Sunshine is sharing" from
    "some program listens on this port" and from "nothing answers".
    """
    if not valid_host(address):
        return SunshineProbe(False)
    host = address.strip().strip("[]")
    connection = http.client.HTTPConnection(host, int(port), timeout=timeout)
    connection.response_class = TimedResponse
    try:
        connection.request("GET", "/serverinfo", headers={"User-Agent": "BigRemotePlay"})
        response = connection.getresponse()
        body = response.read(64 * 1024).decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException):
        outcome = tcp_outcome(address, port, timeout=timeout)
        return SunshineProbe(outcome == "open", tcp=outcome)
    finally:
        connection.close()
    match = _HOSTNAME_RE.search(body)
    unique = _UNIQUEID_RE.search(body)
    codecs = _CODEC_MODES_RE.search(body)
    answered = "<root" in body or match is not None
    return SunshineProbe(
        True,
        answered=answered,
        hostname=clean_name(html.unescape(match.group(1))) if match else "",
        uniqueid=unique.group(1) if unique else "",
        tcp="open",
        codec_modes=int(codecs.group(1)) if codecs else -1,
    )


@dataclass(frozen=True)
class NetworkFacts:
    """What this computer's own interfaces reveal. No external lookup."""

    ipv4: tuple[str, ...] = ()
    ipv6_global: tuple[str, ...] = ()
    overlay_interfaces: tuple[str, ...] = ()
    cgnat_suspected: bool = False

    @property
    def stack(self) -> str:
        """``dual``, ``ipv4``, ``ipv6`` or ``none``."""
        if self.ipv4 and self.ipv6_global:
            return "dual"
        if self.ipv4:
            return "ipv4"
        if self.ipv6_global:
            return "ipv6"
        return "none"


UNREADABLE = (OSError, ValueError, subprocess.SubprocessError)


def parse_ip_json(payload: str) -> NetworkFacts:
    """Interpret ``ip -j addr`` output; ``ValueError`` when it is not that."""
    interfaces = json.loads(payload)
    if not isinstance(interfaces, list):
        raise ValueError("ip did not list the interfaces")  # noqa: TRY004 - an answer that is no JSON is one too
    ipv4: list[str] = []
    ipv6: list[str] = []
    overlay: list[str] = []
    cgnat = False
    for interface in interfaces:
        if not isinstance(interface, dict):
            continue
        name = str(interface.get("ifname") or "")
        flags = interface.get("flags") or []
        if name.startswith(_OVERLAY_PREFIXES):
            overlay.append(name)
            continue
        if name.startswith(_VIRTUAL_PREFIXES) or "UP" not in flags:
            continue
        for info in interface.get("addr_info") or []:
            if not isinstance(info, dict):
                continue
            local = str(info.get("local") or "")
            try:
                address = ipaddress.ip_address(local)
            except ValueError:
                continue
            if isinstance(address, ipaddress.IPv4Address):
                ipv4.append(local)
                # The carrier-grade NAT range on a physical interface means this
                # computer itself sits behind the provider's NAT (common on
                # mobile and some fibre links): inbound port forwarding cannot work.
                if address in _CGNAT:
                    cgnat = True
            elif info.get("scope") == "global" and address.is_global:
                ipv6.append(local)
    return NetworkFacts(tuple(ipv4), tuple(ipv6), tuple(overlay), cgnat)


def local_network_facts(runner: Runner = subprocess.run) -> NetworkFacts:
    """Raises one of :data:`UNREADABLE` when the interfaces cannot be read: that does not mean "no network"."""
    return parse_ip_json(runner(["ip", "-j", "addr"], capture_output=True, text=True, timeout=3, check=True).stdout)


def active_firewall(runner: Runner = subprocess.run, units: Sequence[str] = ("firewalld", "ufw")) -> str:
    """Name of an active firewall service, ``""`` when none is detected.

    nftables/iptables rules need root to read, so they are not inspected; the
    answer is limited to the two managers whose state a user can query.
    """
    for unit in units:
        try:
            if runner(["systemctl", "is-active", "--quiet", unit], timeout=3, check=False).returncode == 0:
                return unit
        except (OSError, subprocess.SubprocessError):
            continue
    return ""
