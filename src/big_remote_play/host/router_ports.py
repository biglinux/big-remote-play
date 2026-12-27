"""Open Sunshine's game ports on the home router (UPnP IGD), checked, and close them again.

Playing over the internet without a VPN needs the router to forward the game
ports to this computer. UPnP lets a program ask for that.

A router that supports UPnP can still look absent: the firewall of this
computer (ufw) drops its SSDP answers, and ``upnpc`` and Sunshine then find "no
IGD". Asking the router directly at its description address works without
opening anything in the firewall, so discovery tries SSDP first, then the
description addresses common routers use, on the default gateway only. Every
mapping is then read back from the router: "open" is said only when the router
lists it pointing at this computer. Mappings have a lease and carry the
description :data:`DESCRIPTION`; only those are ever removed. Sunshine's web UI
port is never mapped.

The router's external address is compared with the public address seen from
outside: when they differ (CGNAT, two routers), opening ports here cannot
work, and that is said instead.

Blocking (worker threads); commands use explicit argv with validated values.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field

from big_remote_play.integration_contracts import SUNSHINE_DEFAULT_BASE_PORT, sunshine_stream_ports
from big_remote_play.utils.flatpak_host import host_which

DESCRIPTION = "Big Remote Play"
LEASE_SECONDS = 7200  # renewed while sharing; gone by itself when nobody renews it
RENEW_SECONDS = 1800
TIMEOUT = 12

# Where routers publish their UPnP description, tried in order on the gateway.
DESCRIPTION_PATHS = (
    (52869, "/gatedesc.xml"),  # ZTE, Realtek SDK
    (52869, "/picsdesc.xml"),
    (5000, "/rootDesc.xml"),  # miniupnpd (OpenWrt, many TP-Link, ASUS)
    (1900, "/rootDesc.xml"),
    (1900, "/igd.xml"),  # TP-Link
    (49000, "/igddesc.xml"),  # AVM FRITZ!Box
    (49152, "/IGDdevicedesc_brlan0.xml"),  # Arris, Technicolor
    (49152, "/gatedesc.xml"),
    (2869, "/upnphost/udhisapi.dll?content=uuid"),
    (80, "/rootDesc.xml"),
)

Runner = Callable[..., subprocess.CompletedProcess]
Fetcher = Callable[[str], str]


@dataclass(frozen=True)
class Mapping:
    external_port: int
    protocol: str  # TCP | UDP
    client: str
    internal_port: int
    description: str


@dataclass(frozen=True)
class RouterState:
    found: bool = False
    url: str = ""  # the router's description address
    model: str = ""
    external_ip: str = ""
    connected: bool = False
    mappings: tuple[Mapping, ...] = ()
    problem: str = ""  # "" | no_upnpc | no_gateway | no_router | not_connected | refused
    listed_all: bool = True  # False when the router refused its list, or a part of it

    @property
    def cgnat(self) -> bool:
        """The router itself is behind another NAT: ports opened here are not reachable."""
        try:
            address = ipaddress.ip_address(self.external_ip)
        except ValueError:
            return False
        return address.is_private or address in ipaddress.ip_network("100.64.0.0/10")


@dataclass(frozen=True)
class Outcome:
    state: RouterState
    opened: tuple[tuple[int, str], ...] = ()
    failed: tuple[tuple[int, str], ...] = ()
    asked: tuple[tuple[int, str], ...] = ()  # forwards the router accepted, listed or not
    lines: tuple[str, ...] = field(default=(), compare=False)
    address: str = ""  # of this computer towards the router

    @property
    def ok(self) -> bool:
        return self.state.found and not self.failed and bool(self.opened)


def wanted_ports(base_port: int = SUNSHINE_DEFAULT_BASE_PORT) -> list[tuple[int, str]]:
    ports = sunshine_stream_ports(base_port)
    return [(port, "TCP") for port in ports["tcp"]] + [(port, "UDP") for port in ports["udp"]]


def _run(argv: list[str], timeout: float = TIMEOUT) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, env={**os.environ, "LC_ALL": "C"})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


# The gateway itself is asked: never a proxy, nor an address it points to.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _fetch(url: str) -> str:
    with _opener.open(url, timeout=3) as response:
        return response.read(65536).decode("utf-8", errors="replace")


def default_route(runner: Runner | None = None) -> tuple[str, str]:
    """(gateway, this computer's address towards it), both private IPv4, or ("", "")."""
    runner = runner or _run
    try:
        routes = json.loads(runner(["ip", "-j", "-4", "route", "show", "default"]).stdout or "[]")
    except (OSError, subprocess.SubprocessError, ValueError):
        return "", ""
    for route in routes if isinstance(routes, list) else []:
        gateway, device = str(route.get("gateway", "")), str(route.get("dev", ""))
        if not gateway or not device or device.startswith(("tailscale", "zt", "wg", "tun")):
            continue
        try:
            if not ipaddress.ip_address(gateway).is_private:
                continue
            source = json.loads(runner(["ip", "-j", "-4", "route", "get", gateway]).stdout or "[]")
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        local = str(source[0].get("prefsrc", "")) if source and isinstance(source, list) else ""
        if local:
            return gateway, local
    return "", ""


def _is_igd(text: str) -> bool:
    return "InternetGatewayDevice" in text and ("WANIPConnection" in text or "WANPPPConnection" in text)


def _model(text: str) -> str:
    maker = re.search(r"<manufacturer>([^<]{1,64})</manufacturer>", text)
    model = re.search(r"<modelName>([^<]{1,64})</modelName>", text)
    return " ".join(part.group(1).strip() for part in (maker, model) if part)


def _is_on(url: str, address: str) -> bool:
    """``http://address:port/…`` alone: upnpc takes the text before an ``@`` for the host."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return "@" not in parts.netloc and parts.hostname == address


def find_router(gateway: str, *, runner: Runner | None = None, fetch: Fetcher | None = None) -> tuple[str, str]:
    """(description URL, model) of the gateway's UPnP service, or ("", "")."""
    runner = runner or _run
    fetch = fetch or _fetch
    try:
        if not ipaddress.ip_address(gateway).is_private:
            return "", ""
    except ValueError:
        return "", ""
    try:
        found = runner(["upnpc", "-s"]).stdout or ""
    except (OSError, subprocess.SubprocessError):
        found = ""
    match = re.search(r"desc: (http://[^\s]+)", found)
    if match and _is_on(match.group(1), gateway):
        url = match.group(1)
        try:
            return url, _model(fetch(url))
        except (OSError, http.client.HTTPException):
            return url, ""
    for port, path in DESCRIPTION_PATHS:
        url = f"http://{gateway}:{port}{path}"
        try:
            text = fetch(url)
        except (OSError, http.client.HTTPException):
            continue
        if _is_igd(text):
            return url, _model(text)
    return "", ""


_MAPPING = re.compile(r"^\s*\d+\s+(TCP|UDP)\s+(\d+)->([\d.]+):(\d+)\s+'([^']*)'", re.MULTILINE)


def parse_mappings(text: str) -> tuple[Mapping, ...]:
    return tuple(Mapping(int(port), proto, client, int(internal), description) for proto, port, client, internal, description in _MAPPING.findall(text))


# How a router ends its list: SpecifiedArrayIndexInvalid or NoSuchEntryInArray.
_END_OF_LIST = {"713", "714"}


def _listed_all(listing: subprocess.CompletedProcess) -> bool:
    """upnpc answers success for a list the router refused, with the UPnP error in its text."""
    error = re.search(r"GetGenericPortMappingEntry\(\) returned (-?\d+)", _said(listing))
    return listing.returncode == 0 and (error is None or error.group(1) in _END_OF_LIST)


def _said(result: subprocess.CompletedProcess) -> str:
    return (result.stdout or "") + (result.stderr or "")


def _done(result: subprocess.CompletedProcess) -> bool:
    return result.returncode == 0 and "failed with code" not in _said(result)


def _added(result: subprocess.CompletedProcess) -> bool:
    """upnpc also reports as failed a forward that was made but cannot be read back."""
    return _done(result) or "GetSpecificPortMappingEntry() failed" in _said(result)


def _removed(result: subprocess.CompletedProcess) -> bool:
    return _done(result) or re.search(r"DeletePortMapping\(\) failed with code : 714\b", _said(result)) is not None  # it was not there


def read_state(url: str, model: str = "", *, runner: Runner | None = None) -> RouterState:
    runner = runner or _run
    try:
        status = runner(["upnpc", "-u", url, "-s"]).stdout or ""
        listing = runner(["upnpc", "-u", url, "-l"])
    except (OSError, subprocess.SubprocessError):
        return RouterState(found=True, url=url, model=model, problem="refused", listed_all=False)
    mappings = parse_mappings(listing.stdout or "")
    listed_all = _listed_all(listing)
    if not listed_all and not mappings:
        return RouterState(found=True, url=url, model=model, problem="refused", listed_all=False)
    external = re.search(r"ExternalIPAddress = ([\d.]+)", status)
    external_ip = external.group(1) if external else ""
    connected = bool(re.search(r"Status : Connected", status)) if "Status :" in status else bool(external_ip)
    if external_ip == "0.0.0.0":  # no internet link, or bridge mode, whatever the status says
        external_ip, connected = "", False
    return RouterState(
        found=True,
        url=url,
        model=model,
        external_ip=external_ip,
        connected=connected,
        mappings=mappings,
        problem="" if connected else "not_connected",
        listed_all=listed_all,
    )


def locate(*, runner: Runner | None = None, fetch: Fetcher | None = None, which: Callable[[str], str | None] | None = None) -> tuple[RouterState, str]:
    """The router and this computer's address towards it."""
    runner = runner or _run
    fetch = fetch or _fetch
    which = which or host_which
    if not which("upnpc"):
        return RouterState(problem="no_upnpc"), ""
    gateway, local = default_route(runner)
    if not gateway:
        return RouterState(problem="no_gateway"), ""
    url, model = find_router(gateway, runner=runner, fetch=fetch)
    if not url:
        return RouterState(problem="no_router"), local
    return read_state(url, model, runner=runner), local


def _ours(mapping: Mapping, addresses: Collection[str]) -> bool:
    return mapping.description == DESCRIPTION and mapping.client in addresses


def _open_for(state: RouterState, addresses: Collection[str]) -> set[tuple[int, str]]:
    return {(item.external_port, item.protocol) for item in state.mappings if _ours(item, addresses)}


def _remove(url: str, port: int, proto: str, runner: Runner) -> bool:
    try:
        return _removed(runner(["upnpc", "-u", url, "-d", str(port), proto]))
    except (OSError, subprocess.SubprocessError):
        return False


def open_ports(
    ports: Iterable[tuple[int, str]],
    *,
    earlier: Collection[str] = (),
    runner: Runner | None = None,
    fetch: Fetcher | None = None,
    which: Callable[[str], str | None] | None = None,
    lease: int = LEASE_SECONDS,
) -> Outcome:
    """Ask the router to forward ``ports`` to this computer, then read them back.

    ``earlier`` are the addresses it had when it opened ports before: its forwards
    to them are replaced, never taken for those of another device.
    """
    runner = runner or _run
    fetch = fetch or _fetch
    which = which or host_which
    state, local = locate(runner=runner, fetch=fetch, which=which)
    if not state.found or not local:
        return Outcome(state)
    ports = [(int(port), proto) for port, proto in ports if proto in ("TCP", "UDP") and 0 < int(port) < 65536]
    lines: list[str] = []
    asked: list[tuple[int, str]] = []
    for port, proto in ports:
        taken = next((item for item in state.mappings if item.external_port == port and item.protocol == proto and not _ours(item, (local,))), None)
        if taken is not None and not (_ours(taken, earlier) and _remove(state.url, port, proto, runner)):
            lines.append(f"{proto} {port} already forwarded to {taken.client} ({taken.description})")
            continue
        try:
            result = runner(["upnpc", "-u", state.url, "-e", DESCRIPTION, "-a", local, str(port), str(port), proto, str(int(lease))])
            if _added(result):
                asked.append((port, proto))
            lines.extend(line for line in (result.stdout or "").splitlines() if "failed" in line.lower() or "error" in line.lower())
        except subprocess.TimeoutExpired as error:
            asked.append((port, proto))  # the router may have done it before it stopped answering
            lines.append(str(error))
        except (OSError, subprocess.SubprocessError) as error:
            lines.append(str(error))
    after = read_state(state.url, state.model, runner=runner)
    present = {(item.external_port, item.protocol) for item in after.mappings if item.client == local and item.internal_port == item.external_port}
    opened = tuple(item for item in ports if item in present)
    failed = tuple(item for item in ports if item not in present)
    return Outcome(after, opened, failed, tuple(asked), tuple(lines), local)


def close_ports(
    ports: Iterable[tuple[int, str]],
    *,
    earlier: Collection[str] = (),
    runner: Runner | None = None,
    fetch: Fetcher | None = None,
    which: Callable[[str], str | None] | None = None,
) -> Outcome:
    """Remove the forwards Big Remote Play made for this computer, and nothing else.

    ``ports`` are the ones the router accepted (:attr:`Outcome.asked`): those it refuses
    to list are removed without being seen. ``earlier`` as in :func:`open_ports`.
    """
    runner = runner or _run
    fetch = fetch or _fetch
    which = which or host_which
    wanted = {(int(port), proto) for port, proto in ports}
    state, local = locate(runner=runner, fetch=fetch, which=which)
    if not state.found or not local:
        return Outcome(state, failed=tuple(sorted(wanted)))
    addresses = {local, *earlier}
    others = {(item.external_port, item.protocol) for item in state.mappings if not _ours(item, addresses)}
    wanted = wanted & _open_for(state, addresses) if state.listed_all else wanted - others
    removed = {(port, proto) for port, proto in sorted(wanted) if _remove(state.url, port, proto, runner)}
    after = read_state(state.url, state.model, runner=runner)
    left = wanted & _open_for(after, addresses)
    if not after.listed_all:
        left |= wanted - removed
    return Outcome(after, tuple(sorted(wanted - left)), tuple(sorted(left)))


__all__ = ["DESCRIPTION", "LEASE_SECONDS", "RENEW_SECONDS", "Mapping", "Outcome", "RouterState", "close_ports", "locate", "open_ports", "parse_mappings", "wanted_ports"]
