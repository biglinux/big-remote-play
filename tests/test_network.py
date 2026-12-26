"""NetworkDiscovery.parse_avahi_output (pure parsing, no network)."""

import select
import socket
import subprocess
import threading
from pathlib import Path

import pytest

from big_remote_play.private_network import discovery
from big_remote_play.utils import network
from big_remote_play.utils.network import NetworkDiscovery

REAL_START_PIN_LISTENER = NetworkDiscovery.start_pin_listener  # conftest replaces it: no test listens on the network

# avahi-browse -p fields: =;iface;proto;name;type;domain;hostname;ip;port;txt
_IPV4_LINE = '=;eth0;IPv4;MyHost;_nvstream._tcp;local;myhost.local;192.168.1.50;47989;"x"'
# Empty hostname avoids the IPv4-enrichment DNS lookup, keeping the test offline.
_IPV6_LL_LINE = '=;eth0;IPv6;V6Host;_nvstream._tcp;local;;fe80::1;47989;"x"'


def test_parse_ipv4(fake_home: Path) -> None:
    hosts = NetworkDiscovery().parse_avahi_output(_IPV4_LINE)
    assert len(hosts) == 1
    assert hosts[0]["ip"] == "192.168.1.50"
    assert hosts[0]["port"] == 47989
    assert hosts[0]["name"] == "MyHost"


# As avahi_escape_label (libavahi-common) writes them: "\\." and "\\\\", then "\\DDD" for every other byte.
@pytest.mark.parametrize(
    "escaped,name",
    [
        (r"PC\032da\032Sala", "PC da Sala"),
        (r"Jo\195\163o", "João"),
        (r"\227\130\178\227\131\188\227\131\160", "ゲーム"),
        (r"living\.room\032\0591\041", "living.room ;1)"),
        (r"back\\slash", r"back\slash"),
        (r"odd\027\091x\999\255", "odd[x999\ufffd"),
        ("game-pc", "game-pc"),
    ],
)
def test_names_come_without_avahi_escapes(fake_home: Path, escaped: str, name: str) -> None:
    hosts = NetworkDiscovery().parse_avahi_output(f'=;eth0;IPv4;{escaped};_nvstream._tcp;local;{escaped}.local;192.168.1.50;47989;"x"')
    assert [(host["name"], host["hostname"]) for host in hosts] == [(name, f"{name}.local")]


class Responder:
    """A computer that shares, on a loopback port of its own; ``~`` marks an answer another program sends."""

    def __init__(self, *answers: bytes | None) -> None:
        self.questions: list[str] = []
        self._answers = list(answers)
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.settimeout(5)
        self.port = self._socket.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        with self._socket:
            try:
                for answer in self._answers:
                    question, sender = self._socket.recvfrom(1024)
                    self.questions.append(question.decode())
                    for datagram in answer.split(b"|") if answer else ():
                        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as stranger:
                            (stranger if datagram.startswith(b"~") else self._socket).sendto(datagram.removeprefix(b"~"), sender)
            except TimeoutError:
                pass


@pytest.mark.parametrize(
    "answers,found",
    [
        ((b"I_HAVE_PIN living-room", b"BRP_SHARING 1 50000 living-room"), ("living-room", 50000)),
        ((b"I_HAVE_PIN Sala|I_HAVE_PIN Sala", b"BRP_SHARING 1 50000 Sala"), ("Sala", 50000)),
        ((b"I_HAVE_PIN Sala", b"~BRP_SHARING 1 6666 evil|BRP_SHARING 1 50000 Sala"), ("Sala", 50000)),
        ((b"I_HAVE_PIN older version", None), ("older version", 47989)),
        ((b"I_HAVE_PIN Sala\x1b[2J", b"BRP_SHARING 1 0 x"), ("Sala[2J", 47989)),
        ((b"I_HAVE_PIN", b"BRP_SHARING 1 50000 "), ("Host", 50000)),
    ],
    ids=["with port", "answered twice", "stranger", "older version", "no real port", "no name"],
)
def test_search_code_finds_name_and_port(fake_home: Path, monkeypatch, answers, found) -> None:
    computer = Responder(*answers)
    monkeypatch.setattr(discovery, "DISCOVERY_PORT", computer.port)
    monkeypatch.setattr(network, "_PIN_TARGETS", ((socket.AF_INET, "127.0.0.1"),))
    name, port = found
    assert network.resolve_pin_to_ip("1234") == {"ip": "127.0.0.1", "hostname": name, "port": port}
    assert computer.questions == ["WHO_HAS_PIN 1234", discovery.QUESTION]


def ask(port: int, question: str) -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(2)
        sock.sendto(question.encode(), ("127.0.0.1", port))
        return sock.recvfrom(1024)[0].decode()


def test_a_sharing_computer_answers_until_it_stops(fake_home: Path, monkeypatch) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    monkeypatch.setattr(discovery, "DISCOVERY_PORT", port)
    running = set(threading.enumerate())
    stop = REAL_START_PIN_LISTENER(NetworkDiscovery(), "1234", "Sala", 50000)
    listener = next(thread for thread in threading.enumerate() if thread not in running)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.sendto(b"\xff\xfe", ("127.0.0.1", port))
        other.sendto(b"WHO_HAS_PIN 4321", ("127.0.0.1", port))
        assert ask(port, "WHO_HAS_PIN 1234") == "I_HAVE_PIN Sala"
        assert not select.select([other], [], [], 0)[0]  # asked first, and told nothing
    assert ask(port, discovery.QUESTION) == "BRP_SHARING 1 50000 Sala"
    stop()
    listener.join(2)
    assert not listener.is_alive()


def test_a_port_in_use_is_written_to_the_log(fake_home: Path, monkeypatch, caplog) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.bind(("0.0.0.0", 0))
        monkeypatch.setattr(discovery, "DISCOVERY_PORT", other.getsockname()[1])
        with caplog.at_level("WARNING", "big-remoteplay"):
            REAL_START_PIN_LISTENER(NetworkDiscovery(), "1234", "Sala")()
    assert "0.0.0.0" in caplog.text


def test_search_code_nobody_has(fake_home: Path, monkeypatch) -> None:
    computer = Responder(b"SOMETHING else")
    monkeypatch.setattr(discovery, "DISCOVERY_PORT", computer.port)
    monkeypatch.setattr(network, "_PIN_TARGETS", ((socket.AF_INET, "127.0.0.1"),))
    assert network.resolve_pin_to_ip("1234") is None
    assert network.resolve_pin_to_ip("12") is None


def test_parse_ipv6_link_local_gets_scope_id(fake_home: Path) -> None:
    hosts = NetworkDiscovery().parse_avahi_output(_IPV6_LL_LINE)
    assert len(hosts) == 1
    assert hosts[0]["ip"] == "fe80::1%eth0"
    assert hosts[0]["name"] == "V6Host"


def test_parse_ignores_malformed_lines(fake_home: Path) -> None:
    assert NetworkDiscovery().parse_avahi_output("garbage;line\nanother") == []


def test_parse_drops_virtual_interfaces(fake_home: Path) -> None:
    # Same host announced over physical + docker veth ifaces: only physical kept.
    lines = '=;eth0;IPv4;MyHost;_nvstream._tcp;local;;192.168.1.50;47989;"x"\n=;veth71621c2;IPv6;MyHost;_nvstream._tcp;local;;fe80::1;47989;"x"\n=;docker0;IPv6;MyHost;_nvstream._tcp;local;;fe80::2;47989;"x"\n=;br-abc123;IPv6;MyHost;_nvstream._tcp;local;;fe80::3;47989;"x"'
    hosts = NetworkDiscovery().parse_avahi_output(lines)
    assert len(hosts) == 1
    assert hosts[0]["ip"] == "192.168.1.50"


def test_parse_caps_link_local_to_one_per_host(fake_home: Path) -> None:
    # Two physical interfaces, both link-local: only one entry survives.
    lines = '=;eth0;IPv6;V6Host;_nvstream._tcp;local;;fe80::1;47989;"x"\n=;wlan0;IPv6;V6Host;_nvstream._tcp;local;;fe80::2;47989;"x"'
    hosts = NetworkDiscovery().parse_avahi_output(lines)
    assert len(hosts) == 1
    assert hosts[0]["name"] == "V6Host"


def test_parse_prefers_ipv4_then_global_then_link_local(fake_home: Path) -> None:
    lines = '=;eth0;IPv6;Multi;_nvstream._tcp;local;;fe80::9;47989;"x"\n=;eth0;IPv6;Multi;_nvstream._tcp;local;;2001:db8::5;47989;"x"\n=;eth0;IPv4;Multi;_nvstream._tcp;local;;192.168.1.7;47989;"x"'
    hosts = NetworkDiscovery().parse_avahi_output(lines)
    # One row per PC: retain alternative addresses for bounded fallback attempts.
    assert len(hosts) == 1
    assert hosts[0]["ip"] == "192.168.1.7"
    assert hosts[0]["addresses"] == ["192.168.1.7", "2001:db8::5", "fe80::9%eth0"]


def test_discovery_never_offers_the_local_pc(monkeypatch):
    # Sunshine announces itself over mDNS and answers on loopback, so the PC
    # running the server used to list itself as a connection target.
    discovery = NetworkDiscovery()
    monkeypatch.setattr(NetworkDiscovery, "local_addresses", lambda self: {"127.0.0.1", "::1", "192.168.1.41", "fd7a:115c:a1e0::6"})
    monkeypatch.setattr(NetworkDiscovery, "local_names", lambda self: {"i5", "i5.local"})

    hosts = [
        {"name": "i5", "ip": "192.168.1.41", "hostname": "i5.local"},
        {"name": "i5 (IPv6 Global)", "ip": "fd7a:115c:a1e0::6", "hostname": "i5.local"},
        {"name": "i5", "ip": "100.64.0.6", "hostname": "i5.local"},
        {"name": "loopback", "ip": "127.0.0.1", "hostname": ""},
        {"name": "other", "ip": "192.168.1.99", "hostname": "other.local"},
    ]
    assert [host["name"] for host in discovery.drop_this_machine(hosts)] == ["other"]


def test_a_slow_mdns_browse_keeps_the_computers_already_resolved():
    """One stale announcement made avahi-browse time out and every result was lost."""
    import subprocess

    from big_remote_play.utils.network import NetworkDiscovery

    lines = "\n".join(f"=;eth0;IPv4;PC {index};_nvstream._tcp;local;pc{index}.local;192.168.50.{index + 10};47989;" for index in range(4))

    def slow(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 5), output=lines)

    hosts = NetworkDiscovery().browse_avahi(runner=slow)
    assert [host["name"] for host in hosts] == ["PC 0", "PC 1", "PC 2", "PC 3"]


def test_mdns_browse_without_avahi_finds_nothing_quietly():
    from big_remote_play.utils.network import NetworkDiscovery

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("avahi-browse")

    assert NetworkDiscovery().browse_avahi(runner=missing) == []


def test_mdns_name_reads_the_announced_name_of_an_address():
    from types import SimpleNamespace

    from big_remote_play.utils.network import mdns_name

    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="192.168.0.121\tgaming-laptop.local\n")

    assert mdns_name("192.168.0.121", runner=runner) == "gaming-laptop"
    assert calls == [["avahi-resolve-address", "192.168.0.121"]]


def test_mdns_name_asks_only_for_ip_literals_and_tolerates_failures():
    from types import SimpleNamespace

    from big_remote_play.utils.network import mdns_name

    def never(*_args, **_kwargs):
        raise AssertionError("avahi must not run")

    assert mdns_name("-x; rm", runner=never) == ""
    assert mdns_name("host.example", runner=never) == ""
    assert mdns_name("10.0.0.5", runner=lambda *a, **k: SimpleNamespace(returncode=1, stdout="")) == ""
    assert mdns_name("10.0.0.5", runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout="10.0.0.5\tbad name;x.local\n")) == ""


@pytest.mark.parametrize("port", ["0", "65536", "-1", "http"])
def test_an_impossible_port_is_no_computer(fake_home: Path, port: str) -> None:
    assert NetworkDiscovery().parse_avahi_output(_IPV4_LINE.replace(";47989;", f";{port};")) == []


@pytest.mark.parametrize("answer, name", [("sala.local", "sala"), ("sala\x1b[2J.local", ""), ("<b>sala</b>.local", "")])
def test_only_a_plain_mdns_name_is_shown(answer: str, name: str) -> None:
    reply = subprocess.CompletedProcess([], 0, f"192.0.2.7\t{answer}\n", "")
    assert network.mdns_name("192.0.2.7", runner=lambda *_args, **_kwargs: reply) == name
