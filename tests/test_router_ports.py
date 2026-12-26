"""Game ports on the home router without a VPN (UPnP IGD), checked.

With a ZTE F6645P, the router supports UPnP, but its
SSDP answers were dropped by this computer's firewall (ufw), so `upnpc -s` and
Sunshine's own UPnP found "no IGD". Asking the router at its description
address opened, listed and removed the six game ports.
"""

from __future__ import annotations

import http.client
import http.server
import importlib.util
import json
import subprocess
import sys
import threading

import pytest

from big_remote_play.host import router_ports as rp

REAL_RUN = rp._run  # conftest replaces it in every test

DESC = "<root><device><deviceType>urn:schemas-upnp-org:device:InternetGatewayDevice:1</deviceType><manufacturer>ZTE</manufacturer><modelName>F6645P</modelName><serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType></device></root>"


class Router:
    """A fake router behind a firewall that drops SSDP: only the direct address works."""

    def __init__(self, external="8.8.8.8", refuse=(), others=()):
        self.external = external
        self.refuse = set(refuse)
        self.mappings = {(port, proto): (client, desc) for port, proto, client, desc in others}
        self.calls = []

    def fetch(self, url):
        if url == "http://192.168.0.1:52869/gatedesc.xml":
            return DESC
        raise OSError("closed")

    def run(self, argv, **_kwargs):
        self.calls.append(argv)
        out = ""
        if argv[:3] == ["ip", "-j", "-4"] and argv[3] == "route" and argv[4] == "show":
            out = json.dumps([{"dst": "default", "gateway": "192.168.0.1", "dev": "enp7s0"}])
        elif argv[:4] == ["ip", "-j", "-4", "route"]:
            out = json.dumps([{"dst": "192.168.0.1", "dev": "enp7s0", "prefsrc": "192.168.0.235"}])
        elif argv == ["upnpc", "-s"]:
            out = "No IGD UPnP Device found on the network !"
        elif argv[0] == "upnpc" and argv[3] == "-s":
            out = f"Found valid IGD : x\nStatus : Connected, uptime=1s\nExternalIPAddress = {self.external}\n"
        elif argv[0] == "upnpc" and argv[3] == "-l":
            out = "\n".join(f" {i} {proto} {port}->{client}:{port} '{desc}' '' 100" for i, ((port, proto), (client, desc)) in enumerate(sorted(self.mappings.items())))
        elif argv[0] == "upnpc" and argv[3] == "-e":
            local, port, proto = argv[6], int(argv[7]), argv[9]
            if (port, proto) not in self.refuse:
                self.mappings[(port, proto)] = (local, argv[4])
        elif argv[0] == "upnpc" and argv[3] == "-d":
            self.mappings.pop((int(argv[4]), argv[5]), None)
        return subprocess.CompletedProcess(argv, 0, out, "")

    def kwargs(self):
        return {"runner": self.run, "fetch": self.fetch, "which": lambda name: f"/usr/bin/{name}"}


def test_the_router_is_found_even_when_the_firewall_drops_ssdp():
    router = Router()
    state, local = rp.locate(**router.kwargs())
    assert (state.found, state.model, state.external_ip, local, state.cgnat) == (True, "ZTE F6645P", "8.8.8.8", "192.168.0.235", False)


def test_the_six_game_ports_open_and_are_read_back_never_the_admin_panel():
    router = Router(others=[(54873, "UDP", "192.168.0.235", "ZeroTier")])
    outcome = rp.open_ports(rp.wanted_ports(), **router.kwargs())
    assert outcome.ok and len(outcome.opened) == 6 and not outcome.failed
    assert (47990, "TCP") not in router.mappings
    assert all(desc == rp.DESCRIPTION for key, (client, desc) in router.mappings.items() if key != (54873, "UDP"))
    added = [call for call in router.calls if "-e" in call]
    assert all(call[-1] == str(rp.LEASE_SECONDS) for call in added)  # a lease, never forever
    closed = rp.close_ports(rp.wanted_ports(), **router.kwargs())
    assert len(closed.opened) == 6 and not closed.failed
    assert list(router.mappings) == [(54873, "UDP")]  # someone else's forward is kept


def test_a_port_another_device_uses_is_left_alone_and_reported():
    router = Router(others=[(47998, "UDP", "192.168.0.50", "Xbox")])
    outcome = rp.open_ports(rp.wanted_ports(), **router.kwargs())
    assert not outcome.ok and outcome.failed == ((47998, "UDP"),)
    assert router.mappings[(47998, "UDP")] == ("192.168.0.50", "Xbox")
    rp.close_ports(rp.wanted_ports(), **router.kwargs())
    assert router.mappings == {(47998, "UDP"): ("192.168.0.50", "Xbox")}


def test_a_refused_port_is_not_reported_as_open():
    router = Router(refuse={(48010, "TCP")})
    outcome = rp.open_ports(rp.wanted_ports(), **router.kwargs())
    assert outcome.failed == ((48010, "TCP"),) and not outcome.ok


def test_cgnat_and_missing_router_are_told_apart():
    router = Router(external="100.70.1.2")
    assert rp.locate(**router.kwargs())[0].cgnat
    silent = Router()
    silent.fetch = lambda url: (_ for _ in ()).throw(OSError("no"))
    assert rp.locate(**silent.kwargs())[0].problem == "no_router"
    assert rp.locate(runner=router.run, fetch=router.fetch, which=lambda name: None)[0].problem == "no_upnpc"


def test_a_router_without_an_internet_address_gives_none():
    state = rp.locate(**Router(external="0.0.0.0").kwargs())[0]
    assert (state.external_ip, state.cgnat, state.problem) == ("", False, "not_connected")


def test_mappings_are_parsed_from_upnpc():
    text = " 0 UDP 54873->192.168.0.235:54873 'ZeroTier/e8b6@54873' '' 424407\n 1 TCP 47984->192.168.0.235:47984 'Big Remote Play' '' 7000"
    assert [(m.external_port, m.protocol, m.client, m.description) for m in rp.parse_mappings(text)] == [
        (54873, "UDP", "192.168.0.235", "ZeroTier/e8b6@54873"),
        (47984, "TCP", "192.168.0.235", "Big Remote Play"),
    ]


def test_only_our_own_forwards_are_removed():
    ours = [(47984, "TCP", "192.168.0.235", rp.DESCRIPTION), (50000, "TCP", "192.168.0.235", rp.DESCRIPTION)]
    others = [(47989, "TCP", "192.168.0.235", "Another program"), (48010, "TCP", "192.168.0.9", rp.DESCRIPTION)]
    router = Router(others=[*ours, *others])
    outcome = rp.close_ports(rp.wanted_ports(), **router.kwargs())
    assert [call[3:] for call in router.calls if "-d" in call] == [["-d", "47984", "TCP"]]
    assert outcome.opened == ((47984, "TCP"),) and not outcome.failed


EARLIER = "192.168.0.77"


def test_forwards_to_an_earlier_address_are_replaced():
    """From Wi-Fi to cable while sharing: the same computer, another address."""
    router = Router(others=[(47984, "TCP", EARLIER, rp.DESCRIPTION), (47989, "TCP", EARLIER, "Another program")])
    outcome = rp.open_ports(rp.wanted_ports(), earlier={EARLIER}, **router.kwargs())
    assert outcome.address == "192.168.0.235"
    assert (47984, "TCP") in outcome.opened and outcome.failed == ((47989, "TCP"),)
    assert router.mappings[(47989, "TCP")] == (EARLIER, "Another program")


def test_forwards_to_an_earlier_address_are_closed():
    router = Router(others=[(47984, "TCP", EARLIER, rp.DESCRIPTION), (47989, "TCP", "192.168.0.9", rp.DESCRIPTION)])
    assert rp.close_ports(rp.wanted_ports(), earlier={EARLIER}, **router.kwargs()).opened == ((47984, "TCP"),)
    assert set(router.mappings) == {(47989, "TCP")}


def test_ports_the_router_no_longer_lists_are_reported_as_open():
    router = Router(others=[(47984, "TCP", "192.168.0.235", rp.DESCRIPTION)])
    answers = {"lists": 0}

    def run(argv, **kwargs):
        result = router.run(argv, **kwargs)
        if argv[-1] == "-l":
            answers["lists"] += 1
            if answers["lists"] > answers["good"]:
                return subprocess.CompletedProcess(argv, 1, "", "")
        if "-d" in argv:
            return subprocess.CompletedProcess(argv, 0, "UPNP_DeletePortMapping() failed with code : 501\n", "")
        return result

    for good, left in ((1, {(47984, "TCP")}), (0, set(rp.wanted_ports()))):
        answers.update(lists=0, good=good)
        outcome = rp.close_ports(rp.wanted_ports(), **(router.kwargs() | {"runner": run}))
        assert set(outcome.failed) == left and not outcome.opened


def test_a_router_that_refuses_its_list_still_closes_the_ports():
    """upnpc 2.3.3 exits 0 and writes the UPnP error of a refused list."""
    router = Router(refuse={(48010, "TCP")})

    def run(argv, **kwargs):
        result = router.run(argv, **kwargs)
        if argv[-1] == "-l":
            return subprocess.CompletedProcess(argv, 0, " i protocol exPort->inAddr:inPort description remoteHost leaseTime\nGetGenericPortMappingEntry() returned 606 (Action not authorized)\n", "")
        if "-e" in argv and "48010" in argv:
            return subprocess.CompletedProcess(argv, 0, "AddPortMapping(48010, 48010, 192.168.0.235) failed with code 718 (ConflictInMappingEntry)\n", "")
        return result

    kwargs = router.kwargs() | {"runner": run}
    outcome = rp.open_ports(rp.wanted_ports(), **kwargs)
    assert outcome.state.problem == "refused" and not outcome.opened
    assert set(outcome.asked) == set(rp.wanted_ports()) - {(48010, "TCP")}
    closed = rp.close_ports(outcome.asked, **kwargs)
    assert not router.mappings and not closed.failed
    assert ["-d", "48010", "TCP"] not in [call[3:] for call in router.calls]


def test_an_empty_list_is_not_a_refusal():
    router = Router()

    def run(argv, **kwargs):
        result = router.run(argv, **kwargs)
        if argv[-1] == "-l":
            result.stdout += "\nGetGenericPortMappingEntry() returned 713 (SpecifiedArrayIndexInvalid)\n"
        return result

    kwargs = router.kwargs() | {"runner": run}
    state, _local = rp.locate(**kwargs)
    assert state.problem == "" and state.listed_all
    assert rp.open_ports(rp.wanted_ports(), **kwargs).ok
    assert not rp.close_ports(rp.wanted_ports(), **kwargs).failed


class SecretiveRouter(Router):
    """It forwards ports, but lets nobody read them: ``shown`` ones come before its list fails."""

    def __init__(self, shown=(), silent=(), **kwargs):
        super().__init__(**kwargs)
        self.shown, self.silent = set(shown), set(silent)

    def run(self, argv, **kwargs):
        there = "-d" in argv and (int(argv[4]), argv[5]) in self.mappings
        result = super().run(argv, **kwargs)
        if argv[-1] == "-l":
            seen = [f" 0 {proto} {port}->{client}:{port} '{desc}' '' 100" for (port, proto), (client, desc) in self.mappings.items() if (port, proto) in self.shown]
            return subprocess.CompletedProcess(argv, 0, "\n".join([*seen, "GetGenericPortMappingEntry() returned 606 (Action not authorized)", ""]), "")
        if "-e" in argv and (int(argv[7]), argv[9]) in self.silent:
            raise subprocess.TimeoutExpired(argv, rp.TIMEOUT)
        if "-e" in argv:
            return subprocess.CompletedProcess(argv, 2, "GetSpecificPortMappingEntry() failed with code 606 (Action not authorized)\n", "")
        if "-d" in argv and not there:
            return subprocess.CompletedProcess(argv, 2, "UPNP_DeletePortMapping() failed with code : 714\n", "")
        return result


def test_forwards_that_cannot_be_read_back_are_closed():
    router = SecretiveRouter(silent={(47984, "TCP")})
    outcome = rp.open_ports(rp.wanted_ports(), **router.kwargs())
    assert set(outcome.asked) == set(rp.wanted_ports()) == set(router.mappings)
    assert not rp.close_ports(outcome.asked, **router.kwargs()).failed and not router.mappings
    assert not rp.close_ports(outcome.asked, **router.kwargs()).failed  # already gone


def test_a_list_that_breaks_off_hides_no_port():
    router = SecretiveRouter(shown={(47984, "TCP"), (48010, "TCP")}, others=[(48010, "TCP", "192.168.0.9", "Xbox")])
    outcome = rp.open_ports(rp.wanted_ports(), **router.kwargs())
    assert outcome.opened == ((47984, "TCP"),)
    assert not rp.close_ports(rp.wanted_ports(), **router.kwargs()).failed
    assert router.mappings == {(48010, "TCP"): ("192.168.0.9", "Xbox")}


def test_a_router_that_is_gone_closed_nothing():
    router = Router()
    router.fetch = lambda url: (_ for _ in ()).throw(OSError("no"))
    assert rp.close_ports([(47984, "TCP")], **router.kwargs()).failed == ((47984, "TCP"),)


def test_something_else_on_a_router_port_does_not_end_the_search():
    router = Router()

    def fetch(url):
        if url.endswith("picsdesc.xml"):
            return "<root>InternetGatewayDevice</root>"  # no WAN service: not the router's description
        if url.startswith("http://192.168.0.1:5000/"):
            return DESC
        raise http.client.BadStatusLine("SSH-2.0")

    assert rp.find_router("192.168.0.1", runner=router.run, fetch=fetch) == ("http://192.168.0.1:5000/rootDesc.xml", "ZTE F6645P")


@pytest.mark.parametrize(
    "url", ["http://192.168.0.7:80/desc.xml", "http://192.168.0.7/x//192.168.0.1:1/", "http://192.168.0.1:80@192.168.0.7/", "http://192.168.0.7@192.168.0.1:5000/rootDesc.xml", "http://[broken/"]
)
def test_another_machine_never_answers_for_the_router(url):
    asked = []

    def fetch(address):
        asked.append(address)
        raise OSError("closed")

    found = rp.find_router("192.168.0.1", runner=lambda argv: subprocess.CompletedProcess(argv, 0, f" desc: {url}\n", ""), fetch=fetch)
    assert found == ("", "") and all(address.startswith("http://192.168.0.1:") for address in asked)


def test_a_public_gateway_is_never_asked():
    def fetch(_url):
        raise AssertionError("asked")

    assert rp.find_router("8.8.8.8", runner=Router().run, fetch=fetch) == ("", "")


@pytest.mark.parametrize(
    "route,expected",
    [
        ({"gateway": "10.8.0.1", "dev": "tun0"}, ("", "")),
        ({"gateway": "100.64.0.1", "dev": "tailscale0"}, ("", "")),
        ({"gateway": "8.8.8.8", "dev": "ppp0"}, ("", "")),
        ({"gateway": "192.168.0.1", "dev": "enp7s0"}, ("192.168.0.1", "192.168.0.235")),
    ],
)
def test_the_default_route_is_a_home_router(route, expected):
    def run(argv, **_kwargs):
        out = [route] if argv[4] == "show" else [{"prefsrc": "192.168.0.235"}]
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")

    assert rp.default_route(run) == expected


def test_ports_out_of_range_are_never_asked_for():
    router = Router()
    outcome = rp.open_ports([(0, "TCP"), (65536, "UDP"), (47989, "SCTP"), (47989, "TCP")], **router.kwargs())
    assert outcome.opened == ((47989, "TCP"),) and not outcome.failed


def test_the_router_is_asked_without_a_proxy_or_a_redirect(monkeypatch):
    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(302 if self.path == "/away" else 200)
            self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write(b"description")

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    # A copy of the module that starts with the proxy already in the environment.
    module = importlib.util.spec_from_file_location("router_ports_behind_a_proxy", rp.__file__)
    behind_a_proxy = importlib.util.module_from_spec(module)
    monkeypatch.setitem(sys.modules, module.name, behind_a_proxy)
    module.loader.exec_module(behind_a_proxy)
    fetch_page = behind_a_proxy._fetch
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        assert fetch_page(f"{base}/desc.xml") == "description"
        with pytest.raises(OSError):
            fetch_page(f"{base}/away")
    finally:
        server.shutdown()
        server.server_close()
    assert asked == ["/desc.xml", "/away"]


def test_programs_are_found_where_the_app_finds_them(tmp_path, monkeypatch):
    """In the Flatpak the first folder of PATH holds the wrappers of the computer's programs."""
    tool = tmp_path / "upnpc"
    tool.write_text('#!/bin/sh\necho "$LC_ALL $DBUS_SESSION_BUS_ADDRESS"\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/bus")
    assert REAL_RUN(["upnpc", "-s"]).stdout.split() == ["C", "unix:path=/run/bus"]
