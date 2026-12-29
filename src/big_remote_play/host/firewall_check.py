"""Does this computer's firewall let other computers reach a program here?

The checks change nothing and ask for no password: only :func:`allow` does.
The answer comes from what the firewall itself stores or reports to an
ordinary user:

* **ufw** (BigLinux, Manjaro, Ubuntu): ``/etc/ufw/ufw.conf`` says whether it
  is enabled, ``/etc/default/ufw`` gives the incoming policy, and
  ``/etc/ufw/user.rules`` holds one ``### tuple ###`` line per rule, in the
  order ufw applies them (the first match decides). These files are
  world-readable on those systems.
* **firewalld**: ``firewall-cmd`` answers zone queries without privileges.
* anything else (plain nftables/iptables rules need root to read) is
  reported as unknown, never as blocking.

Each network the computer is on — the local network, ZeroTier, Tailscale —
is checked separately, because an interface can have rules of its own.
"""

from __future__ import annotations

import ipaddress
import json
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from big_remote_play import paths
from big_remote_play.integration_contracts import SUNSHINE_DEFAULT_BASE_PORT, sunshine_stream_ports

Runner = Callable[..., subprocess.CompletedProcess]

UFW_CONF = Path("/etc/ufw/ufw.conf")
UFW_DEFAULTS = Path("/etc/default/ufw")
UFW_RULES = Path("/etc/ufw/user.rules")

_DIRECTION = re.compile(r"^in(?:_(\S+))?$")


@dataclass(frozen=True)
class Network:
    """One network this computer is on: its kind, interface and IPv4 network."""

    kind: str  # "local" | "zerotier" | "tailscale"
    interface: str
    network: ipaddress.IPv4Network
    address: ipaddress.IPv4Address  # this computer's own


@dataclass(frozen=True)
class FirewallReport:
    tool: str  # "ufw" | "firewalld" | "none" | "unknown"
    active: bool = False
    # Blocked "port/proto" per network kind, e.g. {"zerotier": ("47989/tcp", …)}.
    blocked: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def blocks(self) -> bool:
        return self.active and any(self.blocked.values())

    @property
    def blocked_ports(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for ports in self.blocked.values():
            seen.update(dict.fromkeys(ports))
        return tuple(seen)


def required_ports(base_port: int = SUNSHINE_DEFAULT_BASE_PORT) -> list[tuple[int, str]]:
    ports = sunshine_stream_ports(base_port)
    return [(port, "tcp") for port in ports["tcp"]] + [(port, "udp") for port in ports["udp"]]


def networks_from_ip_json(payload: str) -> list[Network] | None:
    """The networks other computers can come from, from ``ip -j -4 addr``; None when unreadable."""
    try:
        interfaces = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(interfaces, list):
        return None
    found: list[Network] = []
    for item in interfaces:
        if not isinstance(item, dict):
            continue
        name = str(item.get("ifname") or "")
        if not name or name == "lo" or name.startswith(("docker", "br-", "veth", "virbr", "vnet", "podman", "cni", "flannel", "vmnet", "vboxnet")):
            continue
        kind = "zerotier" if name.startswith("zt") else "tailscale" if name.startswith("tailscale") else "local"
        for address in item.get("addr_info") or []:
            if not isinstance(address, dict) or address.get("family") not in (None, "inet"):
                continue
            try:
                own = ipaddress.IPv4Interface(f"{address.get('local')}/{address.get('prefixlen')}")
            except ValueError:
                continue
            found.append(Network(kind, name, own.network, own.ip))
    return found


# ── ufw ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class UfwRule:
    action: str  # allow | deny | reject | limit
    proto: str  # tcp | udp | any
    ports: tuple[tuple[int, int], ...] | None  # None = any port
    destination: ipaddress.IPv4Network | ipaddress.IPv6Network
    source: ipaddress.IPv4Network | ipaddress.IPv6Network
    interface: str  # "" = every interface

    def matches(self, port: int, proto: str, network: Network) -> bool:
        if self.proto not in ("any", proto):
            return False
        if self.ports is not None and not any(low <= port <= high for low, high in self.ports):
            return False
        if self.interface and self.interface != network.interface:
            return False
        # A rule for one address says nothing about the rest of its network.
        return isinstance(self.source, ipaddress.IPv4Network) and network.network.subnet_of(self.source) and network.address in self.destination


def _ports(text: str) -> tuple[tuple[int, int], ...] | None:
    if text == "any":
        return None
    ranges = []
    for part in text.split(","):
        low, _, high = part.partition(":")
        try:
            ranges.append((int(low), int(high or low)))
        except ValueError:
            continue
    return tuple(ranges)


def parse_ufw_rules(text: str) -> list[UfwRule]:
    """ufw's own record of its rules: ``### tuple ### action proto dport dst sport src [apps] direction``."""
    rules: list[UfwRule] = []
    for line in (text or "").splitlines():
        if not line.startswith("### tuple ###"):
            continue
        tokens = [token for token in line[len("### tuple ###") :].split() if not token.startswith("comment=")]
        if len(tokens) < 7:
            continue
        action, proto, dport, dst, sport, src = tokens[:6]
        if action.startswith("route:") or sport != "any":
            continue  # forwarded traffic, or only the packets sent from one port
        direction = next((_DIRECTION.match(token) for token in reversed(tokens[6:]) if _DIRECTION.match(token)), None)
        if direction is None:
            continue  # outgoing
        try:
            destination = ipaddress.ip_network(dst, strict=False)
            source = ipaddress.ip_network(src, strict=False)
        except ValueError:
            continue
        rules.append(UfwRule(action.split("_")[0], proto, _ports(dport), destination, source, direction.group(1) or ""))
    return rules


def _setting(text: str, key: str) -> str:
    for line in (text or "").splitlines():
        name, _, value = line.partition("=")
        if name.strip() == key:
            return value.strip().strip("\"'")
    return ""


def ufw_blocked(rules: Iterable[UfwRule], policy: str, networks: Iterable[Network], ports: Iterable[tuple[int, str]]) -> dict[str, tuple[str, ...]]:
    """First matching rule decides, as in ufw; without one, the incoming policy."""
    rules = list(rules)
    ports = list(ports)
    blocked: dict[str, list[str]] = {}
    for network in networks:
        for port, proto in ports:
            rule = next((rule for rule in rules if rule.matches(port, proto, network)), None)
            allowed = rule.action in ("allow", "limit") if rule is not None else policy.upper() == "ACCEPT"
            if not allowed:
                label = f"{port}/{proto}"
                entries = blocked.setdefault(network.kind, [])
                if label not in entries:
                    entries.append(label)
    return {kind: tuple(entries) for kind, entries in blocked.items()}


# ── firewalld ───────────────────────────────────────────────────────────────


def _source_zone(active_zones: str, network: Network) -> str:
    """The zone bound to this network by address: firewalld asks it before the interface's zone."""
    zone = ""
    for line in active_zones.splitlines():
        if line and not line[0].isspace():
            zone = line.split()[0]
        elif line.strip().startswith("sources:"):
            for source in line.split(":", 1)[1].split():
                try:
                    if network.network.subnet_of(ipaddress.IPv4Network(source, strict=False)):
                        return zone
                except ValueError:
                    continue  # IPv6, a MAC address or an ipset
    return ""


def _firewalld_ports(runner: Runner, zone: str) -> str | None:
    """Every ``port/proto`` the zone opens, by itself or through a service; None when it cannot be read."""
    listing = _run(runner, ["firewall-cmd", f"--zone={zone}", "--list-ports"])
    services = _run(runner, ["firewall-cmd", f"--zone={zone}", "--list-services"])
    if listing is None or listing.returncode != 0 or services is None or services.returncode != 0:
        return None
    ports = [listing.stdout]
    for service in services.stdout.split():
        details = _run(runner, ["firewall-cmd", f"--info-service={service}"])
        if details is None or details.returncode != 0:
            return None
        ports += [line.split(":", 1)[1] for line in details.stdout.splitlines() if line.strip().startswith("ports:")]
    return " ".join(ports)


def _rich_rules_may_allow(runner: Runner, zone: str) -> bool:
    """Whether the zone has accepting rules, which this check does not judge (or they cannot be read)."""
    rules = _run(runner, ["firewall-cmd", f"--zone={zone}", "--list-rich-rules"])
    return rules is None or rules.returncode != 0 or re.search(r"\baccept\b", rules.stdout) is not None


def _firewalld_zone_allows(zone_ports: str, target: str, port: int, proto: str) -> bool:
    if target.upper() == "ACCEPT":
        return True
    for item in zone_ports.split():
        span, _, item_proto = item.partition("/")
        low, _, high = span.partition("-")
        try:
            if item_proto == proto and int(low) <= port <= int(high or low):
                return True
        except ValueError:
            continue
    return False


# ── the check ───────────────────────────────────────────────────────────────


def _run(runner: Runner, argv: list[str]) -> subprocess.CompletedProcess | None:
    try:
        return runner(argv, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def check_firewall(
    base_port: int = SUNSHINE_DEFAULT_BASE_PORT,
    *,
    runner: Runner = subprocess.run,
    read: Callable[[Path], str | None] = _read,
) -> FirewallReport:
    return check_ports(required_ports(base_port), runner=runner, read=read)


def allow(*arguments: str) -> tuple[bool, str]:
    """Run ``configure_firewall.sh`` as root, after the person's password: (whether it worked, what it said)."""
    # Generous bound: pkexec waits on the person's polkit dialog.
    result = subprocess.run(["pkexec", paths.script_path("configure_firewall.sh"), *arguments], check=False, capture_output=True, text=True, timeout=300)
    return result.returncode == 0, result.stdout + result.stderr


def check_ports(ports: Iterable[tuple[int, str]], *, runner: Runner = subprocess.run, read: Callable[[Path], str | None] = _read) -> FirewallReport:
    ports = list(ports)
    result = _run(runner, ["ip", "-j", "-4", "addr"])
    networks = networks_from_ip_json(result.stdout if result is not None and result.returncode == 0 else "")
    if networks is None:
        return FirewallReport("unknown")

    # firewall-cmd waits ~10 s for a firewalld that is not running; ask systemd first.
    firewalld_unit = _run(runner, ["systemctl", "is-active", "--quiet", "firewalld"])
    firewalld = _run(runner, ["firewall-cmd", "--state"]) if firewalld_unit is not None and firewalld_unit.returncode == 0 else None
    if firewalld is not None and firewalld.returncode == 0 and firewalld.stdout.strip() == "running":
        default = _run(runner, ["firewall-cmd", "--get-default-zone"])
        default_zone = default.stdout.strip() if default is not None and default.returncode == 0 else ""
        active = _run(runner, ["firewall-cmd", "--get-active-zones"])
        active_zones = active.stdout if active is not None and active.returncode == 0 else ""
        blocked: dict[str, list[str]] = {}
        for network in networks:
            zone = _source_zone(active_zones, network)
            if not zone:
                zone_result = _run(runner, ["firewall-cmd", f"--get-zone-of-interface={network.interface}"])
                zone = zone_result.stdout.strip() if zone_result is not None and zone_result.returncode == 0 else default_zone
            if not zone:
                return FirewallReport("unknown", True)
            zone_ports = _firewalld_ports(runner, zone)
            target = _run(runner, ["firewall-cmd", "--permanent", f"--zone={zone}", "--get-target"])
            if zone_ports is None:
                return FirewallReport("unknown", True)
            zone_target = target.stdout.strip() if target is not None and target.returncode == 0 else ("ACCEPT" if zone == "trusted" else "")
            closed = [f"{port}/{proto}" for port, proto in ports if not _firewalld_zone_allows(zone_ports, zone_target, port, proto)]
            if closed and _rich_rules_may_allow(runner, zone):
                return FirewallReport("unknown", True)
            if closed:
                entries = blocked.setdefault(network.kind, [])
                entries += [item for item in closed if item not in entries]
        return FirewallReport("firewalld", True, {kind: tuple(entries) for kind, entries in blocked.items()})

    conf = read(UFW_CONF)
    if conf is not None:
        if _setting(conf, "ENABLED").lower() != "yes":
            return FirewallReport("ufw", False)
        service = _run(runner, ["systemctl", "is-active", "--quiet", "ufw"])
        if service is None or service.returncode != 0:
            return FirewallReport("unknown", True)  # "ufw enable" loads the rules without its unit
        rules_text = read(UFW_RULES)
        defaults = read(UFW_DEFAULTS)
        if rules_text is None or defaults is None:
            return FirewallReport("unknown", True)
        policy = _setting(defaults, "DEFAULT_INPUT_POLICY") or "DROP"
        return FirewallReport("ufw", True, ufw_blocked(parse_ufw_rules(rules_text), policy, networks, ports))

    own_rules = _run(runner, ["systemctl", "is-active", "--quiet", "nftables", "iptables"])
    return FirewallReport("unknown" if firewalld is not None or (own_rules is not None and own_rules.returncode == 0) else "none")
