"""configure_firewall.sh runs as root after **Allow in firewall**: which rules it adds, and what it refuses."""

from __future__ import annotations

import subprocess

import pytest

from root_sandbox import LANGUAGES, SCRIPTS, RootSandbox, needs_sandbox

SCRIPT = "configure_firewall.sh"
PORTS = [f"port={port}" for port in ("47984/tcp", "47989/tcp", "48010/tcp", "47998/udp", "47999/udp", "48000/udp", "5353/udp", "48011/udp")]


@pytest.mark.parametrize("argv", [("abc",), ("-1",), ("47989; id",), ("123456",), ("5",), ("0",), ("65515",), ("47989", "47989")])
def test_invalid_base_port_is_refused(argv):
    result = subprocess.run(["bash", str(SCRIPTS / SCRIPT), "--dry-run", *argv], capture_output=True, text=True, timeout=10, check=False)
    assert (result.returncode, result.stdout) == (2, "")


@pytest.mark.skipif(not LANGUAGES, reason="only the C locale is installed")
@pytest.mark.parametrize("port", ["4798²", "٣٣٣٣"])
def test_other_digits_are_refused(port):
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": LANGUAGES[0], "LANGUAGE": "C"}
    result = subprocess.run(["bash", str(SCRIPTS / SCRIPT), "--dry-run", port], capture_output=True, text=True, timeout=10, env=env, check=False)
    assert (result.returncode, result.stdout) == (2, "") and "Usage:" in result.stderr


@needs_sandbox
def test_firewalld_keeps_temporary_rules(tmp_path):
    """A reload would drop what the person added to the running firewall alone."""
    computer = RootSandbox(tmp_path)
    computer.units(firewalld="active")
    (computer.state / "running").write_text("port=8000/tcp\n")
    result = computer.run(SCRIPT, "47989")
    assert result.returncode == 0, result.stderr
    assert (computer.state / "permanent").read_text().splitlines() == PORTS
    assert (computer.state / "running").read_text().splitlines() == ["port=8000/tcp", *PORTS]


@needs_sandbox
def test_refused_firewalld_rule_fails(tmp_path):
    computer = RootSandbox(tmp_path)
    computer.units(firewalld="active")
    computer.fail("firewall-cmd " + " ".join(f"--add-{port}" for port in PORTS))
    assert computer.run(SCRIPT, "47989").returncode != 0


@needs_sandbox
def test_iptables_rules_are_called_temporary(tmp_path):
    computer = RootSandbox(tmp_path, without=("firewall-cmd", "ufw"))
    result = computer.run(SCRIPT, "47989")
    assert result.returncode == 0 and "BRP_DATA UNTIL_RESTART=1" in result.stdout
    assert "iptables -I INPUT -p tcp --dport 47989 -j ACCEPT" in computer.commands


@needs_sandbox
def test_no_firewall_program_is_a_failure(tmp_path):
    """Nothing was opened, so the page must not say that it was."""
    computer = RootSandbox(tmp_path, without=("firewall-cmd", "ufw", "iptables"))
    result = computer.run(SCRIPT, "47989")
    assert result.returncode == 1 and "BRP_DATA" not in result.stdout


@needs_sandbox
def test_players_open_only_their_port(tmp_path):
    computer = RootSandbox(tmp_path)
    computer.units(firewalld="active")
    result = computer.run(SCRIPT, "--players", "48210")
    assert result.returncode == 0, result.stderr
    assert (computer.state / "permanent").read_text().splitlines() == ["port=48210/tcp"]


@pytest.mark.parametrize("argv", [("22",), ("48209",), ("48220",), ("48210; id",), ("",), (), ("48210", "22")])
def test_other_players_ports_are_refused(argv):
    result = subprocess.run(["bash", str(SCRIPTS / SCRIPT), "--dry-run", "--players", *argv], capture_output=True, text=True, timeout=10, check=False)
    assert (result.returncode, result.stdout) == (2, "")
