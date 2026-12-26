from __future__ import annotations

import getpass
import json
import os
from pathlib import Path

import pytest

from big_remote_play.private_network.zerotier_join import JoinPhase, phase_for_failed_command
from big_remote_play.utils import vpn_accounts
from big_remote_play.utils.vpn_accounts import CommandResult, VPNAccountManager


class FakeSystemCheck:
    def tailscale_cmd(self):
        return ["tailscale"]

    def zerotier_cmd(self):
        return ["zerotier-cli"]


class ScriptedRunner:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, argv, *, timeout=15):
        self.calls.append((list(argv), timeout))
        if not self.responses:
            raise AssertionError(f"unexpected command: {argv}")
        response = self.responses.pop(0)
        return response if isinstance(response, CommandResult) else CommandResult(*response)


def manager(tmp_path: Path, responses) -> tuple[VPNAccountManager, ScriptedRunner]:
    runner = ScriptedRunner(responses)
    return VPNAccountManager(FakeSystemCheck(), runner=runner, metadata_file=tmp_path / "accounts.json"), runner


def test_tailscale_profiles_parse_current_json_and_local_labels(tmp_path):
    mgr, runner = manager(
        tmp_path,
        [
            (
                0,
                json.dumps(
                    [
                        {"id": "1ab3", "tailnet": "home.example", "account": "ana@example.com", "nickname": "Home", "selected": True},
                        {"id": "9def", "tailnet": "games.example", "account": "ana@example.com", "nickname": "Friends", "selected": False},
                    ]
                ),
                "",
            )
        ],
    )
    mgr.set_tailscale_metadata("9def", friendly_name="Game night", provider="headscale", login_server="https://vpn.example")
    result = mgr.list_tailscale_profiles()

    assert result.switching_supported is True
    assert result.selected and result.selected.profile_id == "1ab3"
    assert result.profiles[1].display_name == "Game night"
    assert result.profiles[1].provider == "headscale"
    assert result.profiles[1].login_server == "https://vpn.example"
    assert result.profiles[0].removable is False
    assert runner.calls[-1][0] == ["tailscale", "switch", "--list", "--json"]


def test_tailscale_profile_fallback_uses_status_json(tmp_path):
    payload = {
        "BackendState": "Running",
        "CurrentTailnet": {"Name": "family.example", "MagicDNSSuffix": "family.ts.net"},
        "Self": {"HostName": "living-room", "UserID": 42},
        "User": {"42": {"LoginName": "jo@example.com", "DisplayName": "Jo"}},
    }
    mgr, runner = manager(tmp_path, [(1, "", "unknown command switch"), (0, json.dumps(payload), "")])
    result = mgr.list_tailscale_profiles()

    assert result.switching_supported is False
    assert len(result.profiles) == 1
    assert result.profiles[0].account == "jo@example.com"
    assert result.profiles[0].tailnet == "family.example"
    assert result.profiles[0].selected is True
    assert result.profiles[0].removable is False
    assert runner.calls[1][0] == ["tailscale", "status", "--json"]


def test_tailscale_switch_and_remove_validate_profile_ids(tmp_path):
    mgr, runner = manager(tmp_path, [(0, "ok", ""), (0, "{}", ""), (0, "ok", "")])
    assert mgr.switch_tailscale_profile("-bad").returncode == 2
    assert mgr.remove_tailscale_profile("current").returncode == 2
    assert mgr.switch_tailscale_profile("1ab3").returncode == 0
    assert mgr.remove_tailscale_profile("9def").returncode == 0
    assert runner.calls[0][0] == ["tailscale", "switch", "1ab3"]
    assert runner.calls[1][0] == ["tailscale", "status", "--json"]  # the new account answers this user
    assert runner.calls[2][0] == ["tailscale", "switch", "remove", "9def"]


DENIED = (1, "", "Access denied: profiles access denied\n\nUse 'sudo tailscale switch --list'.")


def test_profiles_this_user_may_not_read_ask_for_permission_instead_of_showing_cli_advice(tmp_path):
    mgr, runner = manager(tmp_path, [DENIED, (0, "", "")])
    profiles = mgr.list_tailscale_profiles()
    assert profiles.needs_permission and profiles.profiles == () and profiles.error == ""
    assert mgr.grant_tailscale_operator().returncode == 0
    assert runner.calls[1][0] == ["pkexec", "/usr/bin/tailscale", "set", f"--operator={getpass.getuser()}"]


def test_switching_without_permission_asks_once_and_hands_the_new_account_to_this_user(tmp_path):
    mgr, runner = manager(tmp_path, [DENIED, (0, "ok", ""), (1, "", "Access denied: status access denied"), (0, "", "")])
    assert mgr.switch_tailscale_profile("c50a").returncode == 0
    assert [call[0] for call in runner.calls] == [
        ["tailscale", "switch", "c50a"],
        ["pkexec", "/usr/bin/tailscale", "switch", "c50a"],
        ["tailscale", "status", "--json"],
        ["pkexec", "/usr/bin/tailscale", "set", f"--operator={getpass.getuser()}"],
    ]


def test_tailscale_pause_is_not_logout(tmp_path):
    mgr, runner = manager(tmp_path, [(0, "", "")])
    assert mgr.pause_tailscale().returncode == 0
    assert [call[0] for call in runner.calls] == [["tailscale", "down"]]


def test_zerotier_lists_multiple_networks_and_preserves_friendly_names(tmp_path):
    payload = [
        {
            "nwid": "8056c2e21c000001",
            "name": "office",
            "status": "OK",
            "type": "PRIVATE",
            "portDeviceName": "ztabc",
            "assignedAddresses": ["10.10.1.2/24"],
        },
        {
            "nwid": "a09acf0233deadbe",
            "name": "friends",
            "status": "ACCESS_DENIED",
            "assignedAddresses": [],
        },
    ]
    mgr, runner = manager(tmp_path, [(0, json.dumps(payload), "")])
    mgr.set_zerotier_name("8056c2e21c000001", "Work games")
    result = mgr.list_zerotier_networks()

    assert result.needs_privilege is False
    assert [network.display_name for network in result.networks] == ["Work games", "friends"]
    assert result.networks[0].ready is True
    assert result.networks[0].assigned_addresses == ("10.10.1.2/24",)
    assert runner.calls[-1][0] == ["zerotier-cli", "-j", "listnetworks"]


def test_zerotier_permission_failure_can_retry_through_pkexec(tmp_path, monkeypatch):
    monkeypatch.setattr(vpn_accounts, "system_zerotier_cli", lambda: "/usr/bin/zerotier-cli")
    mgr, runner = manager(
        tmp_path,
        [
            (1, "", "cannot read authtoken.secret: Permission denied"),
            (0, "[]", ""),
        ],
    )
    result = mgr.list_zerotier_networks(allow_privileged=True)
    assert result.networks == ()
    assert result.needs_privilege is False
    assert runner.calls[0][0] == ["zerotier-cli", "-j", "listnetworks"]
    assert runner.calls[1][0] == ["pkexec", "/usr/bin/zerotier-cli", "-j", "listnetworks"]


@pytest.mark.parametrize("code, words", [(126, "Request dismissed"), (127, "Not authorized")], ids=["dismissed", "no agent"])
def test_a_refused_password_is_not_a_missing_program(tmp_path, monkeypatch, code, words):
    monkeypatch.setattr(vpn_accounts, "system_zerotier_cli", lambda: "/usr/bin/zerotier-cli")
    denied, refused = (1, "", "401 access denied"), (code, "", f"Error executing command as another user: {words}")
    mgr, _runner = manager(tmp_path, [denied, refused, denied, refused])
    networks = mgr.list_zerotier_networks(allow_privileged=True)
    assert networks.needs_privilege and networks.error
    assert phase_for_failed_command(mgr.join_zerotier_network("8056c2e21c000001")) is JoinPhase.NEEDS_PERMISSION


def test_only_the_systems_zerotier_cli_is_ever_run_as_root(tmp_path, monkeypatch):
    """A zerotier-cli found first on this user's PATH (~/.local/bin) is never
    what pkexec runs; without the system's own binary nothing is escalated."""
    monkeypatch.setattr(vpn_accounts, "system_zerotier_cli", lambda: None)
    mgr, runner = manager(tmp_path, [(1, "", "cannot read authtoken.secret: Permission denied")])
    result = mgr.list_zerotier_networks(allow_privileged=True)
    assert result.needs_privilege is True
    assert not any(call[0][0] == "pkexec" for call in runner.calls)


def test_zerotier_in_a_flatpak_is_not_run_as_root(tmp_path, monkeypatch):
    monkeypatch.setattr(vpn_accounts, "system_zerotier_cli", lambda: "/usr/bin/zerotier-cli")
    mgr, runner = manager(tmp_path, [(1, "", "401 access denied")])
    mgr.system_check.zerotier_cmd = lambda: ["flatpak", "run", "--command=zerotier-cli", "com.example.ZeroTier"]
    assert mgr.list_zerotier_networks(allow_privileged=True).needs_privilege
    assert [call[0][0] for call in runner.calls] == ["flatpak"]


def test_zerotier_permission_failure_is_reported_without_prompt(tmp_path):
    mgr, _runner = manager(tmp_path, [(1, "", "401 access denied")])
    result = mgr.list_zerotier_networks(allow_privileged=False)
    assert result.needs_privilege is True
    assert result.networks == ()


def test_zerotier_join_and_leave_validate_network_ids(tmp_path):
    mgr, runner = manager(tmp_path, [(0, "200 join OK", ""), (0, "200 leave OK", "")])
    assert mgr.join_zerotier_network("bad").returncode == 2
    assert mgr.leave_zerotier_network("bad").returncode == 2
    assert mgr.join_zerotier_network("8056C2E21C000001").returncode == 0
    assert mgr.leave_zerotier_network("8056c2e21c000001").returncode == 0
    assert runner.calls[0][0] == ["zerotier-cli", "-j", "join", "8056c2e21c000001"]
    assert runner.calls[1][0] == ["zerotier-cli", "leave", "8056c2e21c000001"]


def test_metadata_file_contains_only_labels_and_provider_metadata(tmp_path):
    mgr, _runner = manager(tmp_path, [])
    mgr.set_tailscale_metadata("1ab3", friendly_name="Family", provider="tailscale")
    mgr.set_zerotier_name("8056c2e21c000001", "Friends")
    payload = json.loads((tmp_path / "accounts.json").read_text())

    assert payload["tailscale_profiles"]["1ab3"] == {"friendly_name": "Family", "provider": "tailscale"}
    assert payload["zerotier_networks"]["8056c2e21c000001"] == {"friendly_name": "Friends"}
    assert "token" not in json.dumps(payload).lower()
    assert (tmp_path / "accounts.json").stat().st_mode & 0o777 == 0o600


def test_tailscale_fallback_tolerates_malformed_nested_json(tmp_path):
    payload = {
        "BackendState": "Stopped",
        "CurrentTailnet": None,
        "Self": None,
        "User": [],
        "MagicDNSSuffix": "fallback.ts.net",
    }
    mgr, _runner = manager(tmp_path, [(1, "", "unknown command switch"), (0, json.dumps(payload), "")])

    result = mgr.list_tailscale_profiles()

    assert result.switching_supported is False
    assert len(result.profiles) == 1
    assert result.profiles[0].tailnet == "fallback.ts.net"
    assert result.profiles[0].account == ""
    assert result.profiles[0].nickname == ""
    assert result.profiles[0].selected is False


def test_zerotier_ignores_non_list_addresses(tmp_path):
    payload = [{"nwid": "8056c2e21c000001", "status": "OK", "assignedAddresses": None}]
    mgr, _runner = manager(tmp_path, [(0, json.dumps(payload), "")])

    result = mgr.list_zerotier_networks()

    assert len(result.networks) == 1
    assert result.networks[0].assigned_addresses == ()


def test_zerotier_command_falls_back_when_provider_returns_invalid_value(tmp_path):
    class InvalidSystemCheck(FakeSystemCheck):
        def zerotier_cmd(self):
            return None

    runner = ScriptedRunner([(0, "[]", "")])
    mgr = VPNAccountManager(InvalidSystemCheck(), runner=runner, metadata_file=tmp_path / "accounts.json")

    result = mgr.list_zerotier_networks()

    assert result.networks == ()
    assert runner.calls[0][0] == ["zerotier-cli", "-j", "listnetworks"]


class FakeProcess:
    def __init__(self, lines, returncode=0):
        self.stdout = iter(lines)
        self.returncode = returncode

    def wait(self):
        return self.returncode


def connecting_manager(tmp_path, runner_responses, script):
    """Manager whose ``tailscale up`` replays ``script``: its lines, or ``(lines, exit status)``."""
    runner = ScriptedRunner(runner_responses)
    attempts: list[list[str]] = []

    def popen(argv, **_kwargs):
        attempts.append(list(argv))
        step = script[len(attempts) - 1]
        return FakeProcess(*step) if isinstance(step, tuple) else FakeProcess(step)

    mgr = VPNAccountManager(FakeSystemCheck(), runner=runner, metadata_file=tmp_path / "accounts.json", popen=popen)
    return mgr, runner, attempts


def test_connect_uses_up_and_reports_the_daemons_own_state(tmp_path):
    mgr, runner, attempts = connecting_manager(
        tmp_path,
        [
            (0, ""),  # systemctl is-active tailscaled
            (0, json.dumps({"BackendState": "Running"})),
        ],
        [["To authenticate, visit:", "", "\thttps://login.tailscale.com/a/abc123", ""]],
    )
    opened: list[str] = []

    result = mgr.connect_tailscale(on_auth_url=opened.append)

    assert attempts == [["tailscale", "up", "--timeout=300s"]]
    assert opened == ["https://login.tailscale.com/a/abc123"]
    assert result.connected and result.backend_state == "Running"
    assert runner.calls[0][0] == ["systemctl", "is-active", "--quiet", "tailscaled"]


def test_connect_is_not_success_when_the_sign_in_never_completes(tmp_path):
    mgr, _runner, _attempts = connecting_manager(
        tmp_path,
        [(0, ""), (0, json.dumps({"BackendState": "NeedsLogin"}))],
        [["To authenticate, visit:", "", "\thttps://login.tailscale.com/a/abc123", "timeout waiting for authentication"]],
    )

    result = mgr.connect_tailscale()

    assert not result.connected
    assert result.awaiting_authentication
    assert result.backend_state == "NeedsLogin"


def test_connect_sets_the_operator_only_after_access_is_denied(tmp_path):
    mgr, runner, attempts = connecting_manager(
        tmp_path,
        [
            (0, ""),  # daemon already running
            (0, ""),  # pkexec tailscale set --operator=<user>
            (0, json.dumps({"BackendState": "Running"})),
        ],
        [(["Access denied: privileged operation"], 1), ["Success."]],
    )

    result = mgr.connect_tailscale()

    assert len(attempts) == 2, "the same `up` is retried once, as the user"
    operator_call = runner.calls[1][0]
    assert operator_call[:3] == ["pkexec", "/usr/bin/tailscale", "set"]
    assert operator_call[3].startswith("--operator=")
    assert result.connected


@pytest.mark.parametrize("returncode", [0, 1], ids=["signed in", "timed out"])
def test_connect_reads_no_permission_problem_in_a_sign_in_page(tmp_path, returncode):
    page = "https://login.tailscale.com/a/1401ab22f"
    mgr, runner, attempts = connecting_manager(
        tmp_path, [(0, ""), (0, json.dumps({"BackendState": "Running"}))], [(["To authenticate, visit:", "", f"\t{page}", "https://login.tailscale.com/a/401"], returncode)]
    )
    opened: list[str] = []
    assert mgr.connect_tailscale(on_auth_url=opened.append).connected is (returncode == 0)
    assert opened == [page] and len(attempts) == 1
    assert not any(call[0][0] == "pkexec" for call in runner.calls)


@pytest.mark.parametrize(
    "result,denied",
    [
        ((1, "", "Access denied: prefs access denied"), True),
        ((1, "", "backend error: no\nAccess denied: profiles access denied"), False),
        ((1, "", "status 401: user not authorized"), False),
        ((1, "", "HTTP 14012 for https://hs.example.test/401 "), False),
        ((0, '{"MagicDNSSuffix": "t401.ts.net", "Health": ["access denied"]}', ""), False),
    ],
)
def test_permission_problem_needs_a_failure_that_says_so(result, denied):
    assert VPNAccountManager._permission_error(CommandResult(*result)) is denied


@pytest.mark.parametrize("answer", ["401 listnetworks {}", "authtoken.secret not found or readable"])
def test_zerotier_says_in_its_own_words_that_access_is_missing(answer):
    assert VPNAccountManager._zerotier_denied(CommandResult(1, answer))
    assert not VPNAccountManager._zerotier_denied(CommandResult(0, answer))


def test_a_successful_status_after_a_switch_asks_no_password(tmp_path):
    mgr, runner = manager(tmp_path, [(0, "ok", ""), (0, json.dumps({"BackendState": "Running", "Health": ["DERP: access denied"]}), "")])
    assert mgr.switch_tailscale_profile("1ab3").returncode == 0
    assert len(runner.calls) == 2


CONTROL_TAILSCALE = (0, json.dumps({"ControlURL": "https://controlplane.tailscale.com"}))
CONTROL_HEADSCALE = (0, json.dumps({"ControlURL": "https://hs.example.test"}))


def suggesting(command: str) -> tuple[list[str], int]:
    lines = [
        "Error: changing settings via 'tailscale up' requires mentioning all",
        "non-default flags. To proceed, either re-run your command with --reset or",
        "use the command below:",
        "",
        f"\t{command}",
    ]
    return lines, 1


def test_connect_repeats_the_settings_the_client_asks_for(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    key_seen = []
    suggestion = suggesting("tailscale up --timeout=300s --login-server=https://hs.example.test --auth-key=file:/run/key --accept-routes --hostname=game-pc")
    mgr, _runner, attempts = connecting_manager(tmp_path, [(0, ""), CONTROL_HEADSCALE, (0, json.dumps({"BackendState": "Running"}))], [suggestion, ["Success."]])
    popen = mgr._popen
    mgr._popen = lambda argv, **kwargs: key_seen.append(any(Path(word.removeprefix("--auth-key=file:")).exists() for word in argv if word.startswith("--auth-key"))) or popen(argv, **kwargs)
    opened: list[str] = []
    result = mgr.connect_tailscale(login_server="hs.example.test", auth_key="hskey-auth-test-only", on_auth_url=opened.append)
    assert result.connected and opened == []
    assert attempts[1] == [*attempts[0], "--accept-routes", "--hostname=game-pc"]
    assert key_seen == [True, True]


@pytest.mark.parametrize("flag", ["--reset", "--auth-key=tskey-auth-x", "--unknown=1"])
def test_connect_refuses_a_setting_nobody_knows(tmp_path, flag):
    mgr, _runner, attempts = connecting_manager(tmp_path, [(0, ""), CONTROL_TAILSCALE, (0, json.dumps({"BackendState": "Stopped"}))], [suggesting(f"tailscale up {flag} --ssh")])
    opened: list[str] = []
    result = mgr.connect_tailscale(on_auth_url=opened.append)
    assert not result.connected and len(attempts) == 1 and opened == []
    assert "refused" in result.detail


@pytest.mark.parametrize(
    "server,control",
    [("https://hs.example.test", CONTROL_TAILSCALE), ("", CONTROL_HEADSCALE), ("https://other.example.test", CONTROL_HEADSCALE), ("https://hs.example.test", (1, ""))],
    ids=["from Tailscale", "to Tailscale", "between servers", "unknown"],
)
def test_settings_of_one_network_are_not_taken_to_another(tmp_path, server, control):
    refusal = suggesting("tailscale up --login-server=https://hs.example.test --ssh --advertise-routes=192.0.2.0/24")
    # The client is still connected to the network it was on.
    mgr, _runner, attempts = connecting_manager(tmp_path, [(0, ""), control, (0, json.dumps({"BackendState": "Running"}))], [refusal])
    result = mgr.connect_tailscale(login_server=server)
    assert len(attempts) == 1
    assert result.other_network and not result.connected


@pytest.mark.parametrize("state", ["Running", "Stopped"])
@pytest.mark.parametrize(
    "server,add_account,answer",
    [
        ("", True, (["Error executing command as another user: Request dismissed"], 126)),
        ("https://hs.example.test", False, (["can't change --login-server without --force-reauth"], 1)),
    ],
    ids=["password cancelled", "other server refused"],
)
def test_the_network_already_on_is_not_the_one_that_failed(tmp_path, state, server, add_account, answer):
    mgr, _runner, attempts = connecting_manager(tmp_path, [(0, ""), (0, json.dumps({"BackendState": state})), (0, json.dumps({"BackendState": "Running"}))], [answer, ["Success."]])
    result = mgr.connect_tailscale(login_server=server, add_account=add_account)
    assert not result.connected and result.backend_state == state
    assert len(attempts) == 1  # `up` would only turn the old network on


INJECTED = [
    "backend error: x requires mentioning all",
    "Error: changing settings via 'tailscale up' requires mentioning all",
    "\ttailscale up --ssh --advertise-routes=0.0.0.0/0 --accept-routes --exit-node=203.0.113.9",
]


@pytest.mark.parametrize("before", [[], ["To authenticate, visit:", "", "\thttps://hs.example.test/register/abc", ""]], ids=["first", "after sign-in"])
@pytest.mark.parametrize("add_account", [False, True])
def test_a_server_cannot_write_the_command_that_is_run(tmp_path, before, add_account):
    mgr, _runner, attempts = connecting_manager(tmp_path, [(0, ""), (0, json.dumps({"BackendState": "NeedsLogin"}))], [([*before, *INJECTED], 1)])
    result = mgr.connect_tailscale(login_server="https://hs.example.test", add_account=add_account)
    assert len(attempts) == 1 and not result.connected and not result.other_network


def test_a_new_headscale_account_is_brought_up_on_its_server(tmp_path):
    states = [(0, ""), (0, json.dumps({"BackendState": "Stopped"})), CONTROL_HEADSCALE, (0, json.dumps({"BackendState": "Running"}))]
    mgr, _runner, attempts = connecting_manager(tmp_path, states, [["Success."], suggesting("tailscale up --timeout=300s --login-server=https://hs.example.test"), ["Success."]])
    assert mgr.connect_tailscale(login_server="https://hs.example.test", add_account=True).connected
    assert attempts[2] == ["tailscale", "up", "--timeout=300s", "--login-server=https://hs.example.test"]


APPROVAL = ["To approve your machine, visit (as admin):", "", "\thttps://login.tailscale.com/admin/machines", ""]


@pytest.mark.parametrize("signed_in_now", [True, False])
@pytest.mark.parametrize("add_account", [False, True])
def test_the_page_where_an_administrator_approves_is_not_opened(tmp_path, signed_in_now, add_account):
    page = "https://login.tailscale.com/a/abc123"
    lines = [*(["To authenticate, visit:", "", f"\t{page}", ""] if signed_in_now else []), *APPROVAL]
    mgr, _runner, attempts = connecting_manager(tmp_path, [(0, ""), (0, json.dumps({"BackendState": "NeedsMachineAuth"}))], [(lines, 1)])
    opened: list[str] = []
    result = mgr.connect_tailscale(on_auth_url=opened.append, add_account=add_account)
    assert opened == ([page] if signed_in_now else [])
    assert result.awaiting_approval and not result.awaiting_authentication and not result.connected
    assert len(attempts) == 1


@pytest.mark.parametrize(
    "line,url",
    [
        ("\thttps://login.tailscale.com/a/abc123", "https://login.tailscale.com/a/abc123"),
        ("https://hs.example.test/register/hskey-authreq-abc ", "https://hs.example.test/register/hskey-authreq-abc"),
        ("\ttailscale up --login-server=https://hs.example.test", ""),
        ("Warning: see https://tailscale.com/s/resolvconf-overwrite", ""),
        ("http://login.example.test/a/abc", ""),
        ("", ""),
    ],
)
def test_only_a_line_with_nothing_else_is_the_sign_in_page(line, url):
    assert vpn_accounts.extract_auth_url(line, "To authenticate, visit:") == url


def test_connect_passes_a_validated_headscale_server_and_a_key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    mgr, _runner, attempts = connecting_manager(
        tmp_path,
        [(0, ""), (0, json.dumps({"BackendState": "Running"}))],
        [["Success."]],
    )

    result = mgr.connect_tailscale(login_server="vpn.example.org", auth_key="tskey-auth-test-only")

    argv = attempts[0]
    assert "--login-server=https://vpn.example.org" in argv
    assert not any("tskey-auth-test-only" in part for part in argv)
    key_argument = next(part for part in argv if part.startswith("--auth-key="))
    assert key_argument.startswith("--auth-key=file:")
    # The key file is removed once the attempt ends, successful or not.
    assert not Path(key_argument.split("file:", 1)[1]).exists()
    assert result.connected


@pytest.mark.parametrize(
    "server", ["https://:pw@vpn.example.org", "https://@vpn.example.org", "vpn.example.org:abc", "vpn.example.org:99999", "vpn.example.org:0", "vpn.example.org/?key=1", "vpn.example.org/#x"]
)
def test_an_address_that_would_be_changed_is_refused(server):
    with pytest.raises(ValueError):
        vpn_accounts.normalize_login_server(server)


@pytest.mark.parametrize(
    "server, origin", [("vpn.example.org", "https://vpn.example.org"), ("https://vpn.example.org:8443/hs/", "https://vpn.example.org:8443/hs"), ("[2001:db8::1]:443", "https://[2001:db8::1]:443")]
)
def test_a_server_address_is_accepted_with_or_without_scheme(server, origin):
    assert vpn_accounts.normalize_login_server(server) == origin


def test_connect_refuses_a_login_server_that_is_not_https(tmp_path):
    mgr, _runner, attempts = connecting_manager(tmp_path, [], [])

    result = mgr.connect_tailscale(login_server="http://vpn.example.org")

    assert not result.connected and not attempts
    assert "invalid login server" in result.detail


def test_pause_escalates_only_when_the_operator_was_never_set(tmp_path):
    mgr, runner = manager(tmp_path, [(1, "", "Access denied: prefs access denied"), (0, "")])

    assert mgr.pause_tailscale().returncode == 0
    assert [call[0] for call in runner.calls] == [["tailscale", "down"], ["pkexec", "/usr/bin/tailscale", "down"]]


def test_adding_a_second_account_signs_in_instead_of_reusing_the_current_one(tmp_path):
    """`up` on a connected node offers no new sign-in; `login` switches profile."""
    mgr, _runner, attempts = connecting_manager(
        tmp_path,
        [
            (0, ""),  # daemon already running
            (0, json.dumps({"BackendState": "Running"})),
        ],
        [["To authenticate, visit:", "", "\thttps://login.tailscale.com/a/second", "Success."]],
    )

    result = mgr.connect_tailscale(add_account=True)

    # One administrator sign-in that makes this user the new profile's operator:
    # as a plain user the CLI loses access mid-way and leaves an empty profile.
    assert attempts == [["pkexec", "/usr/bin/tailscale", "login", "--timeout=300s", f"--operator={getpass.getuser()}"]]
    assert result.connected


def test_a_new_account_left_stopped_is_brought_up(tmp_path):
    mgr, _runner, attempts = connecting_manager(
        tmp_path,
        [
            (0, ""),  # daemon already running
            (0, json.dumps({"BackendState": "Stopped"})),  # after login
            (0, json.dumps({"BackendState": "Running"})),  # after up
        ],
        [["Success."], ["Success."]],
    )

    result = mgr.connect_tailscale(add_account=True)

    assert [argv[2] if argv[0] == "pkexec" else argv[1] for argv in attempts] == ["login", "up"]
    assert result.connected and result.backend_state == "Running"


def test_only_the_vpn_services_are_started_or_stopped(tmp_path):
    mgr, runner = manager(tmp_path, [])
    for unit in ("sshd", "zerotier-one.service", "", "--now"):
        assert mgr.start_service(unit).returncode == 2 and mgr.stop_service(unit).returncode == 2
    assert runner.calls == []


@pytest.mark.parametrize("planted", ["link", "file"])
def test_private_file_refuses_a_planted_temporary(tmp_path, planted):
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    temporary = tmp_path / f".token.{os.getpid()}.tmp"
    if planted == "link":
        temporary.symlink_to(victim)
    else:
        temporary.write_text("theirs")
    with pytest.raises(FileExistsError):
        vpn_accounts._write_private_file(tmp_path / "token", "SECRET")
    assert victim.read_text() == "untouched" and not (tmp_path / "token").exists()


def test_concurrent_renames_all_kept(tmp_path, monkeypatch):
    """A status check, the accounts dialog and a sign-in write from different threads."""
    import threading
    import time

    from big_remote_play.utils import vpn_accounts

    read = vpn_accounts._load_metadata

    def slow_read(path):
        payload = read(path)
        time.sleep(0.05)
        return payload

    monkeypatch.setattr(vpn_accounts, "_load_metadata", slow_read)
    path = tmp_path / "accounts.json"
    writers = [threading.Thread(target=VPNAccountManager(metadata_file=path).set_tailscale_metadata, args=(profile,), kwargs={"friendly_name": profile}) for profile in ("one", "two", "three")]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    assert set(read(path)["tailscale_profiles"]) == {"one", "two", "three"}


def test_account_removed_despite_unreadable_names(tmp_path):
    path = tmp_path / "accounts.json"
    path.write_text("{}")
    path.chmod(0)
    manager = VPNAccountManager(metadata_file=path, runner=lambda _argv, **_kwargs: CommandResult(0))
    assert manager.remove_tailscale_profile("1ab3").returncode == 0


def test_a_cancelled_sign_in_starts_no_later_step(monkeypatch, tmp_path):
    """Denied, the sign-in would ask for the administrator password and try again."""
    mgr, runner, attempts = connecting_manager(tmp_path, [(0, ""), (0, json.dumps({"BackendState": "NeedsLogin"}))], [(["Access denied: prefs write access denied"], 1)])
    stopped = []
    monkeypatch.setattr(FakeProcess, "terminate", lambda process: stopped.append(process), raising=False)
    result = mgr.connect_tailscale(on_output=lambda _line: mgr.cancel_sign_in())
    assert stopped and len(attempts) == 1 and not result.connected
    assert not any(call[0][0] == "pkexec" for call in runner.calls)


def test_nothing_starts_once_cancelled(tmp_path):
    mgr, _runner, attempts = connecting_manager(tmp_path, [(0, ""), (0, json.dumps({"BackendState": "NeedsLogin"}))], [])
    assert mgr.cancel_sign_in()
    assert not mgr.connect_tailscale().connected and not attempts


def test_a_sign_in_cancelled_while_it_starts_is_ended(tmp_path, monkeypatch):
    mgr, _runner, _attempts = connecting_manager(tmp_path, [(0, ""), (0, json.dumps({"BackendState": "NeedsLogin"}))], [([], 1)])
    stopped = []
    monkeypatch.setattr(FakeProcess, "terminate", lambda process: stopped.append(process), raising=False)
    start = mgr._popen
    mgr._popen = lambda argv, **options: (mgr.cancel_sign_in(), start(argv, **options))[1]
    mgr.connect_tailscale()
    assert len(stopped) == 1


def test_an_administrator_sign_in_is_not_stopped(tmp_path, monkeypatch):
    mgr, _runner, _attempts = connecting_manager(tmp_path, [], [])

    def refuse(_process):
        raise PermissionError

    monkeypatch.setattr(FakeProcess, "terminate", refuse, raising=False)
    mgr._signing_in = FakeProcess([])
    assert mgr.cancel_sign_in() is False


def test_a_refused_administrator_password_is_told_as_such(tmp_path):
    mgr, _runner, _attempts = connecting_manager(tmp_path, [(0, ""), (0, json.dumps({"BackendState": "Running"}))], [(["Error executing command as another user: Not authorized"], 127)])
    assert mgr.connect_tailscale(add_account=True).denied


@pytest.mark.parametrize("error", [FileNotFoundError("tailscale"), PermissionError("tailscale")])
def test_only_a_missing_client_has_no_accounts(tmp_path, error):
    def runner(_argv, timeout=15):
        raise error

    mgr = VPNAccountManager(FakeSystemCheck(), runner=runner, metadata_file=tmp_path / "accounts.json")
    missing = isinstance(error, FileNotFoundError)
    assert bool(mgr.list_tailscale_profiles().error) is not missing
    assert bool(mgr.list_zerotier_networks().error) is not missing
