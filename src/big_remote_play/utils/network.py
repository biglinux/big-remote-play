"""
Network host discovery
"""

import re
import select
import socket
import subprocess
import time

from big_remote_play.integration_contracts import BRP_DISCOVERY_CODE_LENGTH
from big_remote_play.utils.i18n import _
from big_remote_play.utils.logger import Logger

# Virtual/container interface prefixes that pollute discovery: a host running
# Docker (or VPN/bridges) exposes its Sunshine service over every one of these
# link-local interfaces, producing a duplicate entry per veth. Real LAN peers
# are reachable over physical interfaces, so these are dropped from discovery.
_VIRTUAL_IFACE_PREFIXES = (
    "veth",
    "docker",
    "br-",
    "virbr",
    "vnet",
    "vmnet",
    "lo",
)


# Who is asked for a search code: the whole network, over IPv4 and then IPv6.
_PIN_TARGETS = ((socket.AF_INET, "<broadcast>"), (socket.AF_INET6, "ff02::1"))
# A sharing computer answers its port at once; versions without that answer stay silent.
_PORT_ANSWER_SECONDS = 1.0

_AVAHI_ESCAPE_RE = re.compile(rb"\\([01]\d\d|2[0-4]\d|25[0-5]|.)", re.DOTALL)


def _avahi_name(text: str) -> str:
    """A name as people wrote it: ``avahi-browse -p`` prints most bytes as ``\\DDD``."""
    raw = _AVAHI_ESCAPE_RE.sub(lambda match: bytes([int(match[1])]) if len(match[1]) == 3 else match[1], text.encode())
    return "".join(character for character in raw.decode("utf-8", errors="replace") if character.isprintable())


def is_virtual_interface(iface: str) -> bool:
    """True for container/bridge/loopback interfaces that flood discovery."""
    name = iface.strip().lower()
    return name.startswith(_VIRTUAL_IFACE_PREFIXES)


def mdns_name(address: str, *, runner=subprocess.run, timeout: float = 1.5) -> str:
    """The name a computer announces over mDNS for ``address`` ("ruscher-dell"), or "".

    Home routers rarely answer reverse DNS, while Linux desktops announce their
    name through Avahi. Read-only and bounded; only an IP literal is asked.
    """
    import ipaddress

    try:
        ipaddress.ip_address(address)
    except ValueError:
        return ""
    try:
        result = runner(["avahi-resolve-address", address], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == address:
            name = parts[1].rstrip(".")
            name = name.removesuffix(".local")
            if name and all(character.isalnum() or character in "-_." for character in name):
                return name
    return ""


class NetworkDiscovery:
    """Sunshine host discovery on network"""

    def __init__(self):
        self.hosts = []
        self.logger = Logger()

    def discover_hosts(self, callback=None, *, allow_scan=True):
        import threading

        def run():
            hosts = []
            try:
                hosts = self.browse_avahi()
                if not hosts and allow_scan:
                    hosts = self.manual_scan()
            except Exception:  # noqa: BLE001 - the search always answers
                hosts = self.manual_scan() if allow_scan else []
            hosts = self.drop_this_machine(hosts)
            if callback:
                from gi.repository import GLib

                GLib.idle_add(callback, hosts)

        threading.Thread(target=run, daemon=True).start()

    def browse_avahi(self, *, runner=subprocess.run, timeout: float = 5) -> list[dict]:
        """Computers announcing Sunshine over mDNS.

        ``avahi-browse`` resolves every announcement before it exits; one
        computer that no longer answers can keep it past the timeout. The
        computers already resolved are kept instead of discarding them all
        (which once made the list look limited to the fastest few).
        """
        try:
            res = runner(["avahi-browse", "-t", "-r", "-p", "_nvstream._tcp"], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as expired:
            partial = expired.stdout or ""
            if isinstance(partial, bytes):
                partial = partial.decode("utf-8", "replace")
            return self.parse_avahi_output(partial)
        except OSError:
            return []
        if res.returncode == 0 and res.stdout:
            return self.parse_avahi_output(res.stdout)
        return []

    def local_addresses(self) -> set:
        """Every address this machine answers on, plus loopback."""
        addresses = {"127.0.0.1", "::1"}
        try:
            res = subprocess.run(["ip", "-o", "addr", "show"], check=False, capture_output=True, text=True, timeout=3)
            for line in res.stdout.splitlines():
                parts = line.split()
                if len(parts) > 3 and parts[2] in ("inet", "inet6"):
                    addresses.add(parts[3].split("/")[0].split("%")[0].lower())
        except (OSError, subprocess.SubprocessError):
            pass
        return addresses

    def local_names(self) -> set:
        """Hostnames that resolve to this machine, as Avahi spells them."""
        names = set()
        try:
            hostname = socket.gethostname()
        except OSError:
            return names
        for name in (hostname, f"{hostname}.local", socket.getfqdn()):
            if name:
                names.add(name.lower().rstrip("."))
        return names

    def drop_this_machine(self, hosts: list[dict]) -> list[dict]:
        """Remove the local PC: streaming to itself is never the intent.

        Sunshine announces itself over mDNS and answers on loopback, so the PC
        running the server showed up as a connection target on its own screen.
        """
        addresses = self.local_addresses()
        names = self.local_names()
        remaining = []
        for host in hosts:
            ip = str(host.get("ip", "")).split("%")[0].strip("[]").lower()
            hostname = str(host.get("hostname", "")).lower().rstrip(".")
            if ip in addresses or (hostname and hostname in names):
                continue
            remaining.append(host)
        return remaining

    def parse_avahi_output(self, output: str) -> list[dict]:
        """
        One computer per service endpoint, with alternative addresses retained.
        """
        host_map: dict[tuple[str, str, int], dict] = {}

        for line in output.split("\n"):
            p = line.split(";")
            if len(p) >= 9 and p[0] == "=":
                service_name = _avahi_name(p[3])
                hostname = _avahi_name(p[6])
                ip = p[7]
                interface = p[1]
                try:
                    port = int(p[8])
                    if not 1 <= port <= 65535:
                        continue
                except ValueError:
                    continue

                # Skip container/bridge interfaces: the same host is announced
                # over every veth/docker iface, otherwise flooding the list.
                if is_virtual_interface(interface):
                    continue

                # Names are not globally unique; keep distinct host/port pairs.
                key = (service_name, hostname, port)
                if key not in host_map:
                    host_map[key] = {"name": service_name, "hostname": hostname, "port": port, "status": "online", "ips": []}

                # Classify IP
                ip_type = "ipv4"
                if ":" in ip:
                    if ip.startswith("fe80"):
                        ip_type = "ipv6_link_local"
                        # Fix scope ID
                        if "%" not in ip:
                            ip = f"{ip}%{interface}"
                    else:
                        ip_type = "ipv6_global"

                # Add formatted IP to list
                # User reported Moonlight CLI on Linux prefers raw IP without brackets
                formatted_ip = ip
                address = {"ip": formatted_ip, "type": ip_type, "raw": ip}
                if address not in host_map[key]["ips"]:
                    host_map[key]["ips"].append(address)

        final_hosts = []
        for data in host_map.values():
            type_rank = {"ipv4": 0, "ipv6_global": 1, "ipv6_link_local": 2}
            ordered = sorted(data["ips"], key=lambda i: type_rank.get(i["type"], 3))
            if not ordered:
                continue
            final_hosts.append(
                {
                    "name": data["name"],
                    "ip": ordered[0]["ip"],
                    "port": data["port"],
                    "status": "online",
                    "hostname": data["hostname"],
                    "addresses": [entry["ip"] for entry in ordered],
                }
            )
        return final_hosts

    def manual_scan(self) -> list[dict]:
        from concurrent.futures import ThreadPoolExecutor

        hosts = []
        local_ip = self.get_local_ip()
        targets = []

        # IPv4 scan
        if local_ip and "." in local_ip:
            subnet = ".".join(local_ip.split(".")[:-1])
            for i in range(1, 255):
                targets.append(f"{subnet}.{i}")

        # IPv6 Radical Scan: Check neighbor cache and active interfaces
        try:
            # 1. Check neighbor cache
            res = subprocess.run(["ip", "-6", "neigh", "show"], check=False, capture_output=True, text=True, timeout=2)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.split()
                    if len(parts) >= 3 and ":" in parts[0]:
                        ip = parts[0]
                        if ip.startswith("fe80"):
                            try:
                                dev_idx = parts.index("dev")
                                if dev_idx + 1 < len(parts):
                                    dev = parts[dev_idx + 1]
                                    if not is_virtual_interface(dev):
                                        targets.append(f"{ip}%{dev}")
                            except (OSError, ValueError):
                                pass
                        else:
                            targets.append(ip)

            # The neighbour table is used as-is: an `ip -6 neigh flush` needs root
            # (silently fails otherwise) and a loopback multicast ping populates
            # nothing useful, so both were removed.
        except (OSError, subprocess.SubprocessError):
            pass

        def check(ip):
            if self.check_sunshine_port(ip):
                # User reported Moonlight CLI on Linux prefers raw IP without brackets
                return {"name": _("Host ({address})").format(address=ip), "ip": ip, "port": 47989, "status": "online"}
            return None

        with ThreadPoolExecutor(max_workers=32) as ex:
            for r in ex.map(check, targets):
                if r:
                    hosts.append(r)
        return hosts

    def check_sunshine_port(self, ip: str, port: int = 47989, timeout: float = 0.5) -> bool:
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                return True
        except (OSError, ValueError):
            return False

    def get_local_ip(self) -> str:
        # Try IPv4
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                return s.getsockname()[0]
        except OSError:
            pass
        # Try IPv6
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
                s.connect(("2001:4860:4860::8888", 80))
                return s.getsockname()[0]
        except OSError:
            pass
        return ""

    def resolve_pin(self, pin: str, timeout: float = 3) -> dict | None:
        """The computer that shows this search code: its address, name and port."""
        if len(pin) != BRP_DISCOVERY_CODE_LENGTH:
            return None
        import threading

        answers: dict[int, dict | None] = {}

        def ask(family: int, destination: str) -> None:
            try:
                answers[family] = self._ask_for_pin(family, destination, pin, timeout)
            except OSError:
                pass  # nobody answered, or this computer has no such network

        threads = [threading.Thread(target=ask, args=target, daemon=True) for target in _PIN_TARGETS]
        for thread in threads:
            thread.start()
        for thread, (family, _destination) in zip(threads, _PIN_TARGETS, strict=True):
            thread.join(timeout + _PORT_ANSWER_SECONDS)
            if found := answers.get(family):
                return found
        return None

    @staticmethod
    def _ask_for_pin(family: int, destination: str, pin: str, timeout: float) -> dict | None:
        from big_remote_play.private_network.discovery import DISCOVERY_PORT, QUESTION, clean_name, parse_answer

        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            if family == socket.AF_INET:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(timeout)
            sock.sendto(f"WHO_HAS_PIN {pin}".encode(), (destination, DISCOVERY_PORT))
            data, sender = sock.recvfrom(1024)
            text = data.decode("utf-8", errors="replace")
            if not text.startswith("I_HAVE_PIN"):
                return None
            name, port = clean_name(text.removeprefix("I_HAVE_PIN").strip()), 47989
            sock.sendto(QUESTION.encode(), sender)
            deadline = time.monotonic() + _PORT_ANSWER_SECONDS
            while (left := deadline - time.monotonic()) > 0:
                sock.settimeout(left)
                try:
                    data, other = sock.recvfrom(1024)
                except TimeoutError:
                    break
                answer = parse_answer(data) if other == sender else None
                if answer is not None:
                    port, name = answer[0], answer[1] or name
                    break
            return {"ip": sender[0], "hostname": name or _("Host"), "port": port}

    def start_pin_listener(self, pin: str, name: str, port: int = 47989):
        """Answer, while sharing, the PIN question and the private-network search.

        ``BRP_WHO_SHARES`` comes from Connect's search of a private network
        (ZeroTier gives members no list of the others): the answer tells the
        asking computer only that this one shares, its name and its port.
        """
        import threading

        from big_remote_play.private_network.discovery import DISCOVERY_PORT, QUESTION, answer_for

        listening: list[socket.socket] = []
        for family, address in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):  # nosec B104 - any computer of the network may ask
            try:
                sock = socket.socket(family, socket.SOCK_DGRAM)
            except OSError:
                continue  # this computer has no such network
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)  # IPv4 has its own
                sock.setblocking(False)
                sock.bind((address, DISCOVERY_PORT))
                listening.append(sock)
            except OSError as error:
                sock.close()
                self.logger.warning(f"Other computers cannot find this one by its search code on {address}: {error}")

        def answer() -> None:
            while True:
                ready, _writable, _failed = select.select([wake, *listening], [], [])
                if wake in ready:
                    break
                for sock in ready:
                    try:
                        data, sender = sock.recvfrom(1024)
                        text = data.decode(errors="replace").strip()
                        if text == f"WHO_HAS_PIN {pin}":
                            sock.sendto(f"I_HAVE_PIN {name}".encode(), sender)
                        elif text == QUESTION:
                            sock.sendto(answer_for(name, port), sender)
                    except OSError:
                        pass  # that computer is gone; the next one may ask
            for sock in (wake, *listening):
                sock.close()

        stop, wake = socket.socketpair()
        threading.Thread(target=answer, daemon=True).start()
        return stop.close

    def get_global_ipv4(self) -> str:
        """Public IPv4, or "" if it cannot be determined.

        Uses `curl -4` to force the address family (no secret in the request).
        """
        for url in ["ipinfo.io/ip", "checkip.amazonaws.com"]:
            try:
                res = subprocess.run(["curl", "-fsS", "-4", "--connect-timeout", "3", "--max-time", "5", "https://" + url], check=False, capture_output=True, text=True, timeout=6)
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        return ""

    def get_global_ipv6(self) -> str:
        """Public IPv6, or "" if it cannot be determined."""
        for url in ["ifconfig.me", "icanhazip.com"]:
            try:
                res = subprocess.run(["curl", "-fsS", "-6", "--connect-timeout", "3", "--max-time", "5", "https://" + url], check=False, capture_output=True, text=True, timeout=6)
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        return ""


def resolve_pin_to_ip(pin: str) -> dict | None:
    """Helper for GuestView to resolve PIN to IP info"""
    return NetworkDiscovery().resolve_pin(pin)
