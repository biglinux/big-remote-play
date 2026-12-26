"""headscale-server-helper.sh, run for real in a sandbox: what it refuses, what it leaves behind.

It changes a computer's settings as root, so each refusal is checked together
with the files: a run that did not succeed leaves /etc and the services as it
found them.
"""

from __future__ import annotations

import fcntl
import signal
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from big_remote_play.private_network.headscale_server import HELPER as INSTALLED
from big_remote_play.private_network.headscale_server import pinned_names
from root_sandbox import LANGUAGES, RootSandbox, markers, needs_sandbox

pytestmark = needs_sandbox

HELPER = "headscale-server-helper.sh"
HOST = "hs.example.net"
PACKAGE_CONFIG = """server_url: http://127.0.0.1:8080
listen_addr: 127.0.0.1:8080
metrics_listen_addr: 127.0.0.1:9090
grpc_listen_addr: 127.0.0.1:50443
dns:
  base_domain: example.com
"""
OURS = "# Written by Big Remote Play: Headscale behind HTTPS. Remove this file to undo.\n"
PIN = f"127.0.0.1 {HOST} # big-remote-play headscale\n"


@pytest.fixture
def computer(tmp_path):
    box = RootSandbox(tmp_path)
    prepare(box)
    return box


def prepare(box, config=PACKAGE_CONFIG):
    (box.etc / "headscale").mkdir()
    (box.etc / "headscale/config.yaml").write_text(config)
    (box.etc / "caddy/conf.d").mkdir(parents=True)
    (box.etc / "caddy/Caddyfile").write_text("import /etc/caddy/conf.d/*\n")
    (box.etc / "hosts").write_text("127.0.0.1 localhost\n")


def config(box):
    return (box.etc / "headscale/config.yaml").read_text()


def site(box):
    return box.etc / "caddy/conf.d/big-remote-play-headscale.caddy"


def test_setup_then_undo_restores_the_original(computer):
    result = computer.run(HELPER, "configure", HOST)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr == "" and markers(result) == {"LISTEN": "127.0.0.1:8080", "RESULT": "ok"}
    assert f"server_url: https://{HOST}\n" in config(computer) and "base_domain: brp.internal" in config(computer)
    assert f"{HOST} {{\n\treverse_proxy 127.0.0.1:8080\n}}" in site(computer).read_text()
    assert computer.unit_states() == {"enabled-headscale", "active-headscale", "enabled-caddy", "active-caddy"}
    edited = config(computer) + "log_level: debug\n"
    (computer.etc / "headscale/config.yaml").write_text(edited)

    undone = computer.run(HELPER, "unconfigure")
    assert undone.returncode == 0 and markers(undone) == {"RESULT": "ok"}
    assert config(computer) == PACKAGE_CONFIG and not site(computer).exists()
    # What the person changed after the setup is kept beside it.
    assert (computer.etc / "headscale/config.yaml.brp-before-undo").read_text() == edited
    assert sorted(computer.files()) == ["caddy/Caddyfile", "headscale/config.yaml", "headscale/config.yaml.brp-before-undo", "hosts"]
    assert computer.unit_states() == set()


@pytest.mark.parametrize(
    ("change", "result", "exit_code"),
    [
        (lambda box: prepare_config(box, "server_url: http://127.0.0.1:8080", "server_url: https://other.example.net"), "other_server", 4),
        (lambda box: prepare_config(box, "\nlisten_addr: 127.0.0.1:8080", "\nlisten_addr: 0.0.0.0:8080"), "custom_listen", 4),
        (lambda box: site(box).write_text("someone.else.example {\n}\n"), "caddy_conflict", 4),
        (lambda box: (box.state / "listening").write_text("80 nginx 41\n443 docker-proxy 42\n"), "ports_busy", 4),
        (lambda box: (box.state / "listening").write_text("443\n"), "ports_busy", 4),
        (lambda box: (box.state / "listening").write_text("".join(f"{port} other 41\n" for port in (8080, *range(18080, 18090)))), "ports_busy", 4),
        (lambda box: (box.etc / "headscale/config.yaml").unlink(), "no_config", 3),
    ],
    ids=["another address", "a custom listen address", "someone else's site file", "busy web ports", "a web port of an unknown program", "no free local port", "no configuration"],
)
def test_someone_elses_setup_is_refused(computer, change, result, exit_code):
    change(computer)
    before = computer.files()
    refused = computer.run(HELPER, "configure", HOST)
    assert (refused.returncode, markers(refused)["RESULT"]) == (exit_code, result)
    assert computer.files() == before
    assert not [line for line in computer.commands if line.startswith(("systemctl enable", "systemctl restart", "systemctl reload"))]


def prepare_config(box, old, new):
    text = config(box)
    assert old in text
    (box.etc / "headscale/config.yaml").write_text(text.replace(old, new))


def test_written_files_keep_their_modes(computer):
    """Headscale and Caddy read them as their own users, and every program reads /etc/hosts."""
    hosts = computer.etc / "hosts"
    (computer.etc / "headscale/config.yaml").chmod(0o640)
    hosts.chmod(0o644)
    hosts.rename(computer.etc / "hosts.shared")
    hosts.symlink_to("hosts.shared")
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert computer.run(HELPER, "hosts-pin", HOST).returncode == 0
    modes = {path.name: path.stat().st_mode & 0o777 for path in (computer.etc / "headscale/config.yaml", site(computer), hosts)}
    assert modes == {"config.yaml": 0o640, site(computer).name: 0o644, "hosts": 0o644}
    assert hosts.is_symlink() and PIN in hosts.read_text()


def test_busy_ports_name_the_programs(computer):
    (computer.state / "listening").write_text("80 nginx 41\n443 docker-proxy 42\n")
    data = markers(computer.run(HELPER, "configure", HOST))
    assert data["BUSY_PORTS"] == "80,443" and data["BUSY_BY"] == "nginx,docker-proxy"


VALIDATE = "caddy: caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile"
FAILURES = {
    "caddy refuses the site": ([VALIDATE], "caddy_invalid", None),
    "headscale is not enabled": (["systemctl enable headscale.service"], "not_running", "headscale"),
    "caddy is not enabled": (["systemctl enable caddy.service"], "not_running", "caddy"),
    "headscale does not start": (["systemctl restart headscale.service"], "not_running", "headscale"),
    "caddy does not start": (["systemctl reload-or-restart caddy.service"], "not_running", "caddy"),
    "headscale does not answer": (["curl -fsS --max-time 2 http://127.0.0.1:8080/health"], "not_running", "headscale"),
}


@pytest.mark.parametrize("failure", FAILURES)
def test_failed_first_setup_is_undone(computer, failure):
    commands, result, service = FAILURES[failure]
    computer.fail(*commands)
    before = computer.files()
    failed = computer.run(HELPER, "configure", HOST)
    assert (failed.returncode, markers(failed)["RESULT"], markers(failed).get("SERVICE")) == (1, result, service)
    assert computer.files() == before
    assert computer.unit_states() == set()
    assert failed.stdout.splitlines()[-1] == "The previous settings are put back."


@pytest.mark.parametrize("failure", FAILURES)
def test_failed_attempt_keeps_the_working_server(computer, failure):
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    # A line of the person's own shows whether the earlier file came back.
    site(computer).write_text(site(computer).read_text() + "extra.example.net {\n}\n")
    before, units = computer.files(), computer.unit_states()
    computer.fail(*FAILURES[failure][0])
    assert computer.run(HELPER, "configure", HOST).returncode == 1
    assert computer.files() == before
    assert computer.unit_states() == units


def test_unfinished_rollback_names_what_stays(computer):
    """The person is told, and finds the copy of the file that is not back."""
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    working = config(computer)
    (computer._bin / "mv").write_text('#!/usr/bin/bash\ncase "$*" in *.config-before.*) exit 1 ;; esac\nexec /host-bin/mv "$@"\n')
    computer.fail("systemctl restart headscale.service", "systemctl reload-or-restart caddy.service")
    failed = computer.run(HELPER, "configure", HOST)
    copy, _arrow, rest = markers(failed)["NOT_RESTORED"].partition(" → ")
    assert rest == "/etc/headscale/config.yaml, headscale.service, caddy.service"
    assert (computer.etc / copy.removeprefix("/etc/")).read_text() == working
    assert "are put back" not in failed.stdout


def test_error_before_any_change_says_so(computer):
    (computer._bin / "cp").unlink()
    (computer._bin / "cp").write_text("#!/usr/bin/bash\nexit 1\n")
    (computer._bin / "cp").chmod(0o755)
    failed = computer.run(HELPER, "configure", HOST)
    assert (failed.returncode, markers(failed)["RESULT"]) == (1, "error") and "Nothing was changed." in failed.stdout


def test_interrupted_setup_is_undone(computer):
    before = computer.files()
    (computer._bin / "caddy").write_text(f"#!/usr/bin/bash\nkill -{int(signal.SIGTERM)} $PPID\n")
    assert computer.run(HELPER, "configure", HOST).returncode != 0
    assert computer.files() == before


@pytest.mark.parametrize("name", ["HUP", "INT", "TERM", "PIPE"])
def test_second_signal_leaves_no_half_undo(computer, name):
    """Closing the application and logging out can each send one."""
    before = computer.files()
    (computer._bin / "caddy").write_text("#!/usr/bin/bash\ntouch /state/undoing\nkill -TERM $PPID\n")
    (computer._bin / "mv").write_text(f'#!/usr/bin/bash\n[ ! -e /state/undoing ] || kill -{name} $PPID\nexec /host-bin/mv "$@"\n')
    assert computer.run(HELPER, "configure", HOST).returncode != 0
    assert computer.files() == before


def test_unwritable_site_changes_nothing(computer):
    before = computer.files()
    (computer._bin / "mv").write_text('#!/usr/bin/bash\ncase "${!#}" in *.caddy) exit 1 ;; esac\nexec /host-bin/mv "$@"\n')
    failed = computer.run(HELPER, "configure", HOST)
    assert (failed.returncode, markers(failed)["RESULT"]) == (1, "error")
    assert computer.files() == before


def test_undo_keeps_an_earlier_headscale_running(computer):
    """A first attempt that Caddy refuses must not hide what was enabled from the second."""
    computer.units(headscale="enabled active")
    computer.fail(VALIDATE)
    assert computer.run(HELPER, "configure", HOST).returncode == 1
    computer.fail()
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert computer.run(HELPER, "unconfigure").returncode == 0
    assert computer.unit_states() == {"enabled-headscale", "active-headscale"}
    assert config(computer) == PACKAGE_CONFIG


@pytest.mark.parametrize("before", ["", "enabled", "active", "enabled active"])
@pytest.mark.parametrize("unit", ["headscale", "caddy"])
def test_undo_returns_each_service(computer, unit, before):
    computer.units(**{unit: before})
    units = computer.unit_states()
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert computer.run(HELPER, "unconfigure").returncode == 0
    assert computer.unit_states() == units


def test_undo_returns_caddy_as_first_found(computer):
    """A second setup finds Caddy as the first one left it, or as the person changed it since."""
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    (computer.state / "active-caddy").unlink()
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert computer.run(HELPER, "unconfigure").returncode == 0
    assert computer.unit_states() == set()


def test_setup_leaves_chosen_service_addresses(computer):
    """Only their defaults move to a free port: someone may read the metrics from another computer."""
    chosen = ("metrics_listen_addr: 0.0.0.0:9090\n", "grpc_listen_addr: 10.0.0.1:50443\n")
    for default, mine in zip(("metrics_listen_addr: 127.0.0.1:9090\n", "grpc_listen_addr: 127.0.0.1:50443\n"), chosen, strict=True):
        prepare_config(computer, default, mine)
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert all(line in config(computer) for line in chosen)


@pytest.mark.parametrize("marks", [(), (".brp-headscale-was-enabled",), (".brp-enabled-caddy",)])
def test_setup_by_earlier_version_is_undone(computer, marks):
    """The marks were empty files, and no firewall rule was recorded."""
    computer.units(headscale="enabled active", caddy="enabled active")
    (computer.etc / "headscale/config.yaml.brp-backup").write_text(PACKAGE_CONFIG)
    prepare_config(computer, "http://127.0.0.1:8080", f"https://{HOST}")
    site(computer).write_text(OURS + f"{HOST} {{\n}}\n")
    for mark in marks:
        (computer.etc / "headscale" / mark).touch()
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "ok"}
    kept = [unit for unit, stays in (("headscale", ".brp-headscale-was-enabled" in marks), ("caddy", ".brp-enabled-caddy" not in marks)) if stays]
    assert computer.unit_states() == {f"{word}-{unit}" for unit in kept for word in ("enabled", "active")}
    assert config(computer) == PACKAGE_CONFIG and not site(computer).exists()


@pytest.mark.parametrize("mark", ["", "enabled active\n", "enabled\n", None], ids=["released version", "running", "stopped", "off"])
def test_undo_after_the_package_is_removed(computer, mark):
    """Its service has nothing left to restore."""
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    if mark is not None:
        (computer.etc / "headscale/.brp-headscale-was-enabled").write_text(mark)
    computer.units(headscale="unknown", caddy="unknown")
    for state in ("enabled-headscale", "active-headscale", "enabled-caddy", "active-caddy"):
        (computer.state / state).unlink()
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "ok"}
    assert not site(computer).exists() and not list((computer.etc / "headscale").glob(".brp-*"))


def test_refused_caddy_reload_leaves_it_alone(computer):
    """It still runs with its earlier settings; a second refusal would say that it is not back."""
    computer.units(caddy="active")
    computer.fail("systemctl reload-or-restart caddy.service")
    failed = computer.run(HELPER, "configure", HOST)
    assert markers(failed) == {"SERVICE": "caddy", "RESULT": "not_running"}
    assert computer.commands.count("systemctl reload-or-restart caddy.service") == 1
    assert computer.unit_states() == {"active-caddy"}


def test_saved_site_stays_outside(computer):
    """The Caddyfile may import every file there, and the copy would answer for the same address."""
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    (computer._bin / "caddy").write_text("#!/usr/bin/bash\nprintf '%s\\n' /etc/caddy/conf.d/* /etc/caddy/conf.d/.[!.]* >/state/seen\n")
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert (computer.state / "seen").read_text().splitlines() == [f"/etc/caddy/conf.d/{site(computer).name}", "/etc/caddy/conf.d/.[!.]*"]


def test_undo_reports_a_site_that_stays(computer):
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    (computer._bin / "rm").unlink()
    (computer._bin / "rm").write_text('#!/usr/bin/bash\ncase "$*" in *.caddy) exit 1 ;; esac\nexec /host-bin/rm "$@"\n')
    (computer._bin / "rm").chmod(0o755)
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "error"}
    assert (computer.etc / "headscale/config.yaml.brp-backup").exists()  # the next attempt finishes it


def test_original_copy_survives_failed_attempt(computer):
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    computer.fail(VALIDATE)
    assert computer.run(HELPER, "configure", HOST).returncode == 1
    assert (computer.etc / "headscale/config.yaml.brp-backup").read_text() == PACKAGE_CONFIG


@pytest.mark.parametrize(
    ("server_url", "base", "expected"),
    [
        ("http://127.0.0.1:8080", "example.com", "brp.internal"),
        (f"https://{HOST}", "example.com", "example.com"),  # an administrator's network keeps its names
        (f"https://{HOST}", "example.net", "brp.internal"),  # Headscale refuses a base that contains the server
        (f"https://{HOST}", HOST, "brp.internal"),
        ("http://127.0.0.1:8080", "home.internal", "home.internal"),
        ("http://127.0.0.1:8080", "ple.net", "ple.net"),
    ],
)
def test_network_name_changes_when_needed(computer, server_url, base, expected):
    prepare_config(computer, "server_url: http://127.0.0.1:8080", f"server_url: {server_url}")
    prepare_config(computer, "base_domain: example.com", f"base_domain: {base}")
    result = computer.run(HELPER, "configure", HOST)
    assert result.returncode == 0 and f"  base_domain: {expected}\n" in config(computer)
    # A name someone chose does not change unsaid.
    said = expected != base and base != "example.com"
    assert markers(result).get("OLD_NETWORK_NAME") == (base if said else None)
    assert markers(result).get("NETWORK_NAME") == (expected if said else None)


CHANGES = [("configure", HOST), ("firewall",), ("unconfigure",), ("hosts-pin", HOST), ("hosts-unpin", HOST)]


@pytest.mark.parametrize("argv", CHANGES, ids=[argv[0] for argv in CHANGES])
def test_one_change_at_a_time(computer, argv):
    """A second setup would keep the first one's half-made files as the settings to put back."""
    before = computer.files()
    with (computer.runtime / "big-remote-play-headscale.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        refused = computer.run(HELPER, *argv)
    assert (refused.returncode, markers(refused)) == (4, {"RESULT": "in_progress"})
    assert computer.files() == before and computer.commands == []
    assert computer.run(HELPER, *argv).returncode == 0


def test_caddy_logs_belong_to_its_service(computer):
    """Caddy creates a site's log file while it validates: as the service's user, never as root."""
    logs = computer.var / "log/caddy"
    logs.mkdir(parents=True)
    for name, mode in (("access.log", 0o600), ("shared.log", 0o644)):
        (logs / name).touch()
        (logs / name).chmod(mode)
    (logs / "link.log").symlink_to("/etc/hosts")
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert VALIDATE in computer.commands and VALIDATE.removeprefix("caddy: ") not in computer.commands
    given = [line for line in computer.commands if line.startswith("chown -h")]
    assert given == ["chown -h --from=root caddy:caddy ./access.log"]


@pytest.mark.parametrize(
    ("before", "step"),
    [
        ("", "systemctl disable --now headscale.service"),
        ("", "systemctl disable --now caddy.service"),
        ("enabled active", "systemctl restart headscale.service"),
        ("enabled active", "systemctl reload-or-restart caddy.service"),
        ("", "ufw delete allow 80/tcp"),
        ("", "ufw delete allow 443/tcp"),
    ],
)
def test_unfinished_undo_can_be_repeated(computer, before, step):
    computer.units(headscale=before, caddy=before)
    units = computer.unit_states()
    for command in (("configure", HOST), ("firewall",)):
        assert computer.run(HELPER, *command).returncode == 0
    computer.fail(step)
    failed = computer.run(HELPER, "unconfigure")
    assert (failed.returncode, markers(failed)["RESULT"]) == (1, "error")
    computer.fail()
    done = len(computer.commands)
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "ok"}
    assert step in computer.commands[done:]
    assert computer.unit_states() == units and ufw_rules(computer) == set() and config(computer) == PACKAGE_CONFIG


def test_linked_configuration_stays_a_link(computer):
    """An administrator may keep the file elsewhere, for example in a repository."""
    link, target = computer.etc / "headscale/config.yaml", computer.etc / "mine.yaml"
    link.rename(target)
    link.symlink_to("../mine.yaml")
    target.chmod(0o640)
    computer.fail(VALIDATE)
    assert computer.run(HELPER, "configure", HOST).returncode == 1
    assert link.is_symlink() and target.read_text() == PACKAGE_CONFIG
    computer.fail()
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert link.is_symlink() and f"https://{HOST}" in target.read_text() and target.stat().st_mode & 0o777 == 0o640
    assert computer.run(HELPER, "unconfigure").returncode == 0
    assert link.is_symlink() and target.read_text() == PACKAGE_CONFIG


def test_every_undo_keeps_its_own_copy(computer):
    for edit in ("log_level: debug\n", "log_level: trace\n"):
        assert computer.run(HELPER, "configure", HOST).returncode == 0
        (computer.etc / "headscale/config.yaml").write_text(config(computer) + edit)
        assert computer.run(HELPER, "unconfigure").returncode == 0
    copies = {path.name: path.read_text().splitlines()[-1] for path in (computer.etc / "headscale").glob("*.brp-before-undo*")}
    assert copies == {"config.yaml.brp-before-undo": "log_level: trace", "config.yaml.brp-before-undo.~1~": "log_level: debug"}


def test_undo_leaves_other_setups_alone(computer):
    computer.units(headscale="enabled active", caddy="enabled active")
    site(computer).write_text("someone.else.example {\n}\n")
    before = computer.files()
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "nothing"}
    assert computer.files() == before
    assert computer.unit_states() == {"enabled-headscale", "active-headscale", "enabled-caddy", "active-caddy"}


def test_undo_first_keeps_present_settings(computer):
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    before = computer.files()
    (computer._bin / "cp").unlink()
    (computer._bin / "cp").write_text('#!/usr/bin/bash\ncase "${!#}" in *.brp-before-undo) exit 1 ;; esac\nexec /host-bin/cp "$@"\n')
    (computer._bin / "cp").chmod(0o755)
    failed = computer.run(HELPER, "unconfigure")
    assert (failed.returncode, markers(failed)["RESULT"]) == (1, "error")
    assert computer.files() == before


def firewalld_services(box, zone=""):
    """The (scope, service) pairs a zone allows; the zone public has no name in the files."""
    files = {scope: box.state / f"{scope}{zone}" for scope in ("permanent", "running")}
    return {(scope, rule.removeprefix("service=")) for scope, file in files.items() if file.exists() for rule in file.read_text().split()}


BOTH = {(scope, rule) for scope in ("permanent", "running") for rule in ("http", "https")}


@pytest.mark.parametrize(
    "mine",
    [set(), {("permanent", "http")}, {("running", "https")}, {("permanent", "http"), ("running", "http")}, BOTH],
    ids=["none", "permanent only", "running only", "one service", "both services"],
)
def test_undo_closes_only_opened_services(computer, mine):
    # A service that the permanent rules keep stays open in the running ones.
    left = mine | {("running", rule) for scope, rule in mine if scope == "permanent"}
    computer.units(firewalld="active")
    for scope, rule in sorted(mine):
        with (computer.state / scope).open("a") as file:
            file.write(f"service={rule}\n")
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    for _again in range(2):
        assert markers(computer.run(HELPER, "firewall")) == {"FIREWALL": "firewalld", "RESULT": "ok"}
    assert firewalld_services(computer) == BOTH
    # Another default zone since then: what it allows is not ours.
    (computer.state / "zone").write_text("home\n")
    (computer.state / "permanent-home").write_text("service=http\n")
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "ok"}
    assert firewalld_services(computer) == left
    assert firewalld_services(computer, "-home") == {("permanent", "http")}


@pytest.mark.parametrize("state", ["active", ""])
def test_undo_skips_a_deleted_zone(computer, state):
    computer.units(firewalld="active")
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert computer.run(HELPER, "firewall").returncode == 0
    (computer.state / "zones").write_text("home\n")
    (computer.state / "zone").write_text("home\n")
    if not state:
        (computer.state / "active-firewalld").unlink()
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "ok"}
    assert not (computer.etc / "headscale/.brp-opened-firewall").exists()


@pytest.mark.parametrize("command", ["--quiet --zone=public --remove-service-from-zone=https", "--get-zones"])
def test_stopped_firewalld_can_refuse(computer, command):
    computer.units(firewalld="active")
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert computer.run(HELPER, "firewall").returncode == 0
    (computer.state / "active-firewalld").unlink()
    computer.fail(f"firewall-offline-cmd {command}")
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "error"}
    computer.fail()
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "ok"}


def test_undo_closes_a_stopped_firewalld(computer):
    """The permanent rule would open the ports again when firewalld starts."""
    computer.units(firewalld="active")
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert computer.run(HELPER, "firewall").returncode == 0
    (computer.state / "active-firewalld").unlink()
    (computer.state / "running").unlink()
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "ok"}
    assert firewalld_services(computer) == set()


@pytest.mark.parametrize("scope", ["--permanent ", ""])
def test_unclosed_service_fails_the_undo(computer, scope):
    computer.units(firewalld="active")
    assert computer.run(HELPER, "configure", HOST).returncode == 0
    assert computer.run(HELPER, "firewall").returncode == 0
    computer.fail(f"firewall-cmd {scope}--quiet --zone=public --remove-service=http")
    assert markers(computer.run(HELPER, "unconfigure"))["RESULT"] == "error"
    assert firewalld_services(computer) == {("running", "http")} | ({("permanent", "http")} if scope else set())
    computer.fail()
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "ok"}
    assert firewalld_services(computer) == set()


@pytest.mark.parametrize("mine", ["allow 80/tcp", "allow 80/tcp comment 'my site'", "allow log 80/tcp", "allow 80"])
def test_open_ufw_port_keeps_its_rule(computer, mine):
    (computer.state / "ufw").write_text(mine + "\n")
    assert markers(computer.run(HELPER, "firewall")) == {"FIREWALL": "ufw", "RESULT": "ok"}
    assert ufw_rules(computer) == {mine, "allow 443/tcp"}
    assert markers(computer.run(HELPER, "configure", HOST))["RESULT"] == "ok"
    assert markers(computer.run(HELPER, "unconfigure")) == {"RESULT": "ok"}
    assert ufw_rules(computer) == {mine}


@pytest.mark.parametrize("mine", ["deny 80/tcp", "limit 80/tcp comment 'slow'", "reject log 80/tcp", "deny 80"])
def test_other_ufw_rule_is_named(computer, mine):
    """Allowing the port would replace what the person decided about it."""
    (computer.state / "ufw").write_text(mine + "\nallow from 192.168.1.0/24 to any port 80 proto tcp\n")
    before = ufw_rules(computer)
    result = computer.run(HELPER, "firewall")
    assert (result.returncode, markers(result)["RESULT"], markers(result)["KEPT_RULES"]) == (4, "own_rule", mine)
    assert ufw_rules(computer) == before | {"allow 443/tcp"}


def ufw_rules(box):
    return set((box.state / "ufw").read_text().splitlines()) - {""}


@pytest.mark.parametrize(("firewalld", "rule"), [("", "ufw allow 443/tcp"), ("active", "firewall-cmd --quiet --zone=public --permanent --add-service=https")])
def test_refused_firewall_rule_fails(computer, firewalld, rule):
    computer.units(firewalld=firewalld)
    computer.fail(rule)
    result = computer.run(HELPER, "firewall")
    assert (result.returncode, markers(result)["RESULT"]) == (1, "error")


@pytest.mark.parametrize("ending", ["\n", ""])
def test_pin_and_unpin_touch_one_line(computer, ending):
    hosts = computer.etc / "hosts"
    mine = f"192.168.1.5 nas\n10.0.0.1 web # 127.0.0.1 {HOST} # big-remote-play headscale"
    hosts.write_text(mine + ending)
    assert markers(computer.run(HELPER, "hosts-pin", HOST)) == {"RESULT": "ok"}
    assert hosts.read_text() == mine + "\n" + PIN
    assert pinned_names(hosts) == (HOST,)  # what the application offers to remove
    assert markers(computer.run(HELPER, "hosts-pin", HOST)) == {"RESULT": "ok"}  # once is enough
    assert hosts.read_text() == mine + "\n" + PIN
    assert markers(computer.run(HELPER, "hosts-unpin", HOST)) == {"RESULT": "ok"}
    assert hosts.read_text() == mine + "\n"


def test_existing_hosts_name_is_refused(computer):
    (computer.etc / "hosts").write_text(f"192.168.1.5 nas {HOST}\n")
    refused = computer.run(HELPER, "hosts-pin", HOST)
    assert (refused.returncode, markers(refused)["RESULT"]) == (4, "hosts_conflict")
    assert (computer.etc / "hosts").read_text() == f"192.168.1.5 nas {HOST}\n"


@pytest.mark.parametrize("command", ["hosts-pin", "hosts-unpin"])
def test_unwritable_hosts_file_fails(computer, command):
    text = "127.0.0.1 localhost\n" + (PIN if command == "hosts-unpin" else "")
    (computer.etc / "hosts").write_text(text)
    (computer._bin / "mv").write_text("#!/usr/bin/bash\nexit 1\n")
    failed = computer.run(HELPER, command, HOST)
    assert (failed.returncode, markers(failed)["RESULT"]) == (1, "error")
    assert (computer.etc / "hosts").read_text() == text and len(computer.files()) == 3


@pytest.mark.skipif(not LANGUAGES, reason="only the C locale is installed")
@pytest.mark.parametrize("argv", [("configure", "é.example.net"), ("configure", "٣.1.1.1"), ("hosts-pin", "sé.example.net"), ("create-user", "josé")])
def test_accented_letters_are_refused(computer, argv):
    result = computer.run(HELPER, *argv, locale=LANGUAGES[0])
    assert result.returncode == 2 and markers(result) == {"RESULT": "invalid"}


def test_messages_work_without_gettext(tmp_path):
    box = RootSandbox(tmp_path, without=("gettext.sh", "envsubst", "gettext"))
    prepare(box, PACKAGE_CONFIG.replace("http://127.0.0.1:8080", "https://${current}.example.net", 1))
    result = box.run(HELPER, "configure", HOST)
    assert "set up for https://${current}.example.net. Nothing" in result.stdout


def test_policy_asks_an_administrator():
    path = Path(__file__).resolve().parents[1] / "usr/share/polkit-1/actions/br.com.biglinux.remoteplay.headscale-server.policy"
    (action,) = ET.parse(path).getroot().findall("action")
    assert action.get("id") == "br.com.biglinux.remoteplay.headscale-server"
    assert {rule.tag: rule.text for rule in action.find("defaults")} == {"allow_any": "no", "allow_inactive": "no", "allow_active": "auth_admin_keep"}
    assert {note.get("key"): note.text for note in action.findall("annotate")} == {"org.freedesktop.policykit.exec.path": INSTALLED}
