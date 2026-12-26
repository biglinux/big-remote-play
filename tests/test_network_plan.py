"""The simple network page: next-step decision, one-click recovery, device names.

No real VPN client, network or keyring: commands go to scripted runners and
files to temporary directories.
"""

from __future__ import annotations

import json
import stat
from types import SimpleNamespace

import pytest

from big_remote_play.private_network import devices
from big_remote_play.private_network.devices import NAME_LIMIT, DevicePreferences
from big_remote_play.private_network.diagnostics import NetworkFacts, local_network_facts
from big_remote_play.private_network.models import ConnectionState as S
from big_remote_play.private_network.models import PeerDevice, ProviderStatus
from big_remote_play.private_network.models import ProviderId as P
from big_remote_play.private_network.models import Recovery as R
from big_remote_play.private_network.plan import PlanKind, plan_connection
from big_remote_play.private_network.service import OfflinePrivateNetworkService
from big_remote_play.utils.vpn_accounts import CommandResult, VPNAccountManager, suggested_up_settings

MISSING = [ProviderStatus(p, S.UNAVAILABLE, installed=False, recovery=R.INSTALL) for p in P]


def with_status(status: ProviderStatus) -> list[ProviderStatus]:
    return [status, *[s for s in MISSING if s.provider is not status.provider]]


# ── next step ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "status, kind",
    [
        (ProviderStatus(P.TAILSCALE, S.CONNECTED, peers=(PeerDevice("pc", ("100.64.0.2",), online=True),)), PlanKind.READY),
        (ProviderStatus(P.TAILSCALE, S.DISCONNECTED, recovery=R.RECONNECT), PlanKind.TURNED_OFF),
        (ProviderStatus(P.ZEROTIER, S.UNAVAILABLE, recovery=R.START_SERVICE), PlanKind.SERVICE_STOPPED),
        (ProviderStatus(P.ZEROTIER, S.UNAVAILABLE, recovery=R.GRANT_ACCESS), PlanKind.ALLOW),
        (ProviderStatus(P.ZEROTIER, S.NEEDS_AUTHORIZATION, recovery=R.AUTHORIZE_DEVICE), PlanKind.WAITING),
        (ProviderStatus(P.TAILSCALE, S.NEEDS_AUTHENTICATION, recovery=R.SIGN_IN), PlanKind.SIGN_IN),
        (ProviderStatus(P.TAILSCALE, S.ERROR), PlanKind.PROBLEM),
        (ProviderStatus(P.ZEROTIER, S.DISCONNECTED, recovery=R.JOIN_NETWORK), PlanKind.SET_UP),
        (ProviderStatus(P.TAILSCALE, S.CONNECTING), PlanKind.WAITING),
    ],
)
def test_each_state_has_exactly_one_next_step(status, kind):
    plan = plan_connection(with_status(status))
    assert plan.kind is kind
    assert plan.provider is status.provider


def test_nothing_installed_recommends_installing_the_easiest_method():
    plan = plan_connection(MISSING)
    assert plan.kind is PlanKind.INSTALL and plan.provider is P.TAILSCALE
    assert plan_connection(MISSING, preferred=P.ZEROTIER).provider is P.ZEROTIER


def test_what_already_works_beats_what_was_remembered():
    working = ProviderStatus(P.ZEROTIER, S.CONNECTED)
    off = ProviderStatus(P.TAILSCALE, S.DISCONNECTED, recovery=R.RECONNECT)
    plan = plan_connection([off, working, MISSING[2]], preferred=P.TAILSCALE)
    assert plan.kind is PlanKind.READY and plan.provider is P.ZEROTIER


def test_a_configured_method_is_turned_on_instead_of_installing_another():
    """The development machine: Tailscale signed in but off, ZeroTier stopped."""
    statuses = [ProviderStatus(P.TAILSCALE, S.DISCONNECTED, recovery=R.RECONNECT), ProviderStatus(P.ZEROTIER, S.UNAVAILABLE, recovery=R.START_SERVICE), ProviderStatus(P.HEADSCALE, S.DISCONNECTED)]
    plan = plan_connection(statuses)
    assert plan.kind is PlanKind.TURNED_OFF and plan.provider is P.TAILSCALE


def test_no_internet_is_said_before_any_setup_but_never_hides_a_working_network():
    off = with_status(ProviderStatus(P.TAILSCALE, S.DISCONNECTED, recovery=R.RECONNECT))
    assert plan_connection(off, internet=False).kind is PlanKind.OFFLINE
    working = with_status(ProviderStatus(P.TAILSCALE, S.CONNECTED))
    assert plan_connection(working, internet=False).kind is PlanKind.READY
    assert plan_connection(None).kind is PlanKind.CHECKING


def test_online_devices_counts_only_other_online_devices():
    status = ProviderStatus(P.TAILSCALE, S.CONNECTED, self_device=PeerDevice("me", ("100.64.0.1",), is_self=True), peers=(PeerDevice("a", online=True), PeerDevice("b", online=False)))
    assert plan_connection(with_status(status)).online_devices == 1


# ── turning a signed-in client back on ────────────────────────────────────

NON_DEFAULT = """Error: changing settings via 'tailscale up' requires mentioning all
non-default flags. To proceed, either re-run your command with --reset or
use the command below to explicitly mention the current value of
all non-default settings:

\ttailscale up --login-server=https://hs.example.test --operator=player
"""


class Scripted:
    def __init__(self, *results):
        self.results = list(results)
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout=15):
        self.calls.append(list(argv))
        if argv[1:3] == ["status", "--json"]:
            return CommandResult(0, json.dumps({"BackendState": self.state}))
        return self.results.pop(0) if self.results else CommandResult(0)

    state = "Running"


def manager(runner):
    return VPNAccountManager(SimpleNamespace(tailscale_cmd=lambda: ["tailscale"]), runner=runner)


def test_turn_on_is_a_plain_up_when_nothing_else_is_needed():
    runner = Scripted(CommandResult(0))
    result = manager(runner).resume_tailscale()
    assert result.connected
    assert runner.calls[0] == ["tailscale", "up", "--timeout=30s"]


def test_turn_on_repeats_only_the_settings_the_client_asks_for():
    runner = Scripted(CommandResult(1, "", NON_DEFAULT), CommandResult(0))
    assert manager(runner).resume_tailscale().connected
    assert runner.calls[1] == ["tailscale", "up", "--timeout=30s", "--login-server=https://hs.example.test", "--operator=player"]


@pytest.mark.parametrize("flag", ["--auth-key=tskey-secret", "--reset", "--force-reauth", "--login-server=x; rm -rf /", "--unknown-flag"])
def test_turn_on_refuses_a_suggestion_that_would_change_the_account(flag):
    runner = Scripted(CommandResult(1, "", NON_DEFAULT.replace("--operator=player", flag)))
    runner.state = "Stopped"
    result = manager(runner).resume_tailscale()
    assert not result.connected
    assert len([c for c in runner.calls if c[1] == "up"]) == 1  # nothing else was run


def test_turn_on_reports_a_sign_in_instead_of_success():
    runner = Scripted(CommandResult(1, "", "not logged in"))
    runner.state = "NeedsLogin"
    result = manager(runner).resume_tailscale()
    assert not result.connected and result.backend_state == "NeedsLogin"


def test_turn_on_accepts_the_suggestion_that_repeats_our_timeout():
    """Tailscale 1.102 repeats `--timeout=30s` in the command it suggests; the
    whole suggestion used to be refused, so Start never reconnected Headscale
    after Stop ("Headscale could not be started")."""
    echoed = NON_DEFAULT.replace("tailscale up --login-server", "tailscale up --timeout=30s --login-server").replace(" --operator=player", "")
    runner = Scripted(CommandResult(1, "", echoed), CommandResult(0))
    assert manager(runner).resume_tailscale().connected
    assert runner.calls[1] == ["tailscale", "up", "--timeout=30s", "--login-server=https://hs.example.test"]


@pytest.mark.parametrize(
    "command,settings",
    [
        ("tailscale up --timeout=30s --ssh", ["--ssh"]),
        ("tailscale up --timeout=30s; --ssh", None),
        ("tailscale up --timeout=x --ssh", None),
        ("no suggestion here", []),
        ("tailscale up --ssh --hostname=game-pc", ["--ssh", "--hostname=game-pc"]),
        ("tailscale up --hostname='unterminated", None),
    ],
)
def test_suggested_settings_parser(command, settings):
    assert suggested_up_settings(NON_DEFAULT.replace("tailscale up --login-server=https://hs.example.test --operator=player", command)) == settings


VERSIONS = 'Warning: client version "1.102.0" != tailscaled server version "1.100.0"\n'


@pytest.mark.parametrize(
    "output,run",
    [
        (VERSIONS + NON_DEFAULT, True),
        ("backend error: denied\n" + NON_DEFAULT, False),
        (VERSIONS + "backend error: denied\n" + NON_DEFAULT, False),
        (NON_DEFAULT + "backend error: denied\n", False),
        ("x requires mentioning all\n\ttailscale up --ssh\n", False),
        ("Success.\n" + NON_DEFAULT, False),
    ],
)
def test_turn_on_trusts_only_the_clients_own_refusal(output, run):
    runner = Scripted(CommandResult(1, "", output), CommandResult(0))
    manager(runner).resume_tailscale()
    assert len([call for call in runner.calls if call[1] == "up"]) == (2 if run else 1)


class ServiceClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


SUCCEEDED = CommandResult(0)


def starting_service(*, zerotier_reads=(), tailscale_reads=(), start=SUCCEEDED):
    """A service whose clients answer with ``*_reads`` in turn (the last repeats)."""
    from big_remote_play.utils.vpn_accounts import ZeroTierNode

    service = OfflinePrivateNetworkService()
    calls = []
    zt, ts = list(zerotier_reads) or [ZeroTierNode("8056c2e21c")], list(tailscale_reads) or [ProviderStatus(P.TAILSCALE, S.NEEDS_AUTHENTICATION)]
    service.manager = SimpleNamespace(
        resume_tailscale=lambda: SimpleNamespace(connected=True),
        start_service=lambda unit: calls.append(unit) or start,
        zerotier_info=lambda: zt.pop(0) if len(zt) > 1 else zt[0],
    )
    service._tailscale_cli = lambda: SimpleNamespace(status=lambda provider: ts.pop(0) if len(ts) > 1 else ts[0])
    clock = ServiceClock()
    service._clock, service._sleep = clock, clock.sleep
    return service, calls, clock


def test_service_turn_on_and_fix_use_the_allowlisted_units():
    service, calls, _clock = starting_service()
    assert service.turn_on(P.TAILSCALE)
    assert service.turn_on(P.ZEROTIER)
    assert service.start_service(P.HEADSCALE)
    assert calls == ["zerotier-one", "tailscaled"]


def test_starting_zerotier_waits_until_it_answers_even_if_this_user_is_refused():
    from big_remote_play.utils.vpn_accounts import ZeroTierNode

    stopped = ZeroTierNode("", error="Error connecting to the ZeroTier service: connection failed")
    refused = ZeroTierNode("", needs_privilege=True, error="authtoken.secret not found or readable in /var/lib/zerotier-one (try again as root)")
    service, calls, clock = starting_service(zerotier_reads=[stopped, stopped, refused])
    assert service.start_service(P.ZEROTIER)  # the next screen asks for access, not "stopped"
    assert calls == ["zerotier-one"] and clock.now == 1.0


def test_starting_tailscaled_waits_for_the_client_to_reach_it():
    down = ProviderStatus(P.HEADSCALE, S.UNAVAILABLE, technical_detail="tailscaled is not running", recovery=R.START_SERVICE)
    service, calls, clock = starting_service(tailscale_reads=[down, ProviderStatus(P.HEADSCALE, S.NEEDS_AUTHENTICATION)])
    assert service.start_service(P.HEADSCALE)
    assert calls == ["tailscaled"] and clock.now == 0.5


def test_a_service_that_starts_but_never_answers_is_not_reported_as_running():
    from big_remote_play.utils.vpn_accounts import ZeroTierNode

    service, _calls, clock = starting_service(zerotier_reads=[ZeroTierNode("", error="connection failed")])
    assert not service.start_service(P.ZEROTIER)
    assert clock.now >= 15.0


def test_a_refused_start_does_not_wait():
    service, _calls, clock = starting_service(start=CommandResult(126, "", "Not authorized"))
    assert not service.start_service(P.TAILSCALE)
    assert clock.now == 0.0


def test_internet_check_reads_only_local_interfaces():
    service = OfflinePrivateNetworkService()
    service._network_facts = lambda: NetworkFacts()
    assert not service.internet_available()
    service._network_facts = lambda: local_network_facts(lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("ip")))
    assert service.internet_available()  # not read is not offline
    service._network_facts = lambda: NetworkFacts(ipv6_global=("2001:db8::1",))
    assert service.internet_available()


# ── friendly names, favourites, recent connections ───────────────────────


def test_device_names_and_favourites_are_private_and_allowlisted(tmp_path):
    prefs = DevicePreferences(tmp_path / "devices.json")
    prefs.rename("100.64.0.2", "  Notebook\nda   sala\x00 ")
    prefs.set_favorite("100.64.0.2", True)
    assert prefs.get("100.64.0.2").name == "Notebook da sala"
    assert prefs.display_name("100.64.0.9", "fallback") == "fallback"
    prefs.rename("100.64.0.3", "x" * 500)
    assert len(prefs.get("100.64.0.3").name) == NAME_LIMIT
    path = tmp_path / "devices.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    stored = json.loads(path.read_text())
    assert set(stored["devices"]["100.64.0.2"]) == {"name", "favorite"}
    prefs.rename("100.64.0.2", "")
    prefs.set_favorite("100.64.0.2", False)
    assert "100.64.0.2" not in json.loads(path.read_text())["devices"]  # nothing left to keep
    with pytest.raises(ValueError):
        prefs.rename("--option", "x")


def test_a_new_name_replaces_the_oldest_when_the_list_is_full(tmp_path, monkeypatch):
    monkeypatch.setattr(devices, "MAX_DEVICES", 2)
    prefs = DevicePreferences(tmp_path / "devices.json")
    for number in range(3):
        prefs.rename(f"100.64.0.{number}", f"PC {number}")
    assert [preference.name for preference in prefs.all().values()] == ["PC 1", "PC 2"]


def test_a_damaged_preferences_file_is_ignored_not_trusted(tmp_path):
    path = tmp_path / "devices.json"
    path.write_text(json.dumps({"devices": {"ok": {"name": "PC", "favorite": True}, "bad key": {"name": "x"}, "x": "not a dict", "y": {"favorite": "yes"}}}))
    found = DevicePreferences(path).all()
    assert set(found) == {"ok", "y"}
    assert found["y"].favorite is False
    path.write_text("{not json")
    assert DevicePreferences(path).all() == {}


def test_turn_on_without_operator_rights_asks_once_to_become_operator(monkeypatch):
    """`tailscale up` answers "Access denied: checkprefs access denied"."""
    monkeypatch.setattr("big_remote_play.utils.vpn_accounts.getpass.getuser", lambda: "player")
    denied = CommandResult(1, "", "Access denied: checkprefs access denied\n\nUse 'sudo tailscale up --timeout=30s'.")
    runner = Scripted(denied, CommandResult(0), CommandResult(0))
    assert manager(runner).resume_tailscale().connected
    commands = [c for c in runner.calls if c[1:3] != ["status", "--json"]]
    assert commands == [["tailscale", "up", "--timeout=30s"], ["pkexec", "/usr/bin/tailscale", "set", "--operator=player"], ["tailscale", "up", "--timeout=30s"]]
    assert not any(c[:2] == ["pkexec", "/usr/bin/tailscale"] and "up" in c for c in commands)  # never `up` as root


def test_turn_on_stops_when_the_password_is_refused():
    denied = CommandResult(1, "", "Access denied: checkprefs access denied")
    runner = Scripted(denied, CommandResult(126, "", "Not authorized"))
    runner.state = "Stopped"
    result = manager(runner).resume_tailscale()
    assert not result.connected
    assert len([c for c in runner.calls if "up" in c]) == 1
