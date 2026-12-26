"""Support → Check this computer: each state in words, a safe action only when one exists."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from big_remote_play.host import health_checks as hc
from big_remote_play.host.firewall_check import FirewallReport


def by_key(facts):
    return {check.key: check for check in hc.checks(facts)}


def test_a_healthy_sharing_computer():
    rows = by_key(
        hc.Facts(
            sunshine_installed=True,
            sunshine_running=True,
            moonlight_installed=True,
            session="wayland",
            desktop="kde",
            keyring="available",
            password_known=True,
            password_persisted=True,
            firewall_blocked_ports=(),
            encoders=("AMD (VAAPI)",),
        )
    )
    assert {key: row.state for key, row in rows.items() if row.state != hc.INFO} == {key: hc.OK for key in ("sharing", "receiving", "input", "pointer", "keyring", "firewall", "picture")}
    assert all(not row.action for row in rows.values() if row.state == hc.OK)
    assert "KDE Plasma" in rows["session"].title and "Wayland" in rows["session"].title


def test_problems_offer_only_safe_actions():
    rows = by_key(
        hc.Facts(
            sunshine_installed=True,
            sunshine_running=True,
            unusable_devices=("/dev/uinput",),
            keyring="available",
            password_known=True,
            password_persisted=False,
            cursor_problem="No KMS cursor plane found",
            cursor_fix="kwin",
            firewall_blocked_ports=("47989/tcp",),
            firewall_tool="ufw",
        )
    )
    assert rows["input"].state == hc.PROBLEM and "/dev/uinput" in rows["input"].detail and not rows["input"].action
    assert (rows["pointer"].state, rows["pointer"].action) == (hc.WARNING, hc.ACTION_FIX_POINTER)
    assert (rows["keyring"].state, rows["keyring"].action) == (hc.WARNING, hc.ACTION_SAVE_KEYRING)
    assert (rows["firewall"].state, rows["firewall"].action) == (hc.PROBLEM, hc.ACTION_ALLOW_FIREWALL)


def test_checks_that_need_sharing_say_so_instead_of_guessing():
    rows = by_key(hc.Facts(sunshine_installed=True, sunshine_running=False))
    assert rows["sharing"].action == hc.ACTION_START
    assert rows["pointer"].state == rows["firewall"].state == hc.INFO


def test_rules_that_cannot_be_read_are_not_called_open():
    row = by_key(hc.Facts(sunshine_installed=True, sunshine_running=True, firewall_blocked_ports=None))["firewall"]
    waiting = by_key(hc.Facts(sunshine_installed=True))["firewall"]
    assert row.state == waiting.state == hc.INFO and row.detail != waiting.detail


@pytest.mark.parametrize("import_failed", [False, True])
def test_a_picture_that_never_started_is_a_problem(import_failed):
    rows = by_key(hc.Facts(sunshine_installed=True, sunshine_running=True, encoders=("AMD (VAAPI)",), no_picture=True, import_failed=import_failed))
    assert rows["picture"].state == hc.PROBLEM and rows["picture"].title == hc.no_picture_texts(import_failed)[0]
    assert rows["pointer"].state == hc.INFO


class FakeSunshine:
    api_port = 47990
    refused_is_foreign = False

    def __init__(self, folder, *, running=True):
        self.config_dir = folder
        self.running = running

    def is_running(self):
        return self.running

    def certificate_refused(self):
        return False


STATUS = SimpleNamespace(keyring="available", known=True, persisted=True, rejected=False, location="keyring")


@pytest.mark.parametrize(
    "report, known",
    [(FirewallReport("unknown", True), None), (FirewallReport("none"), ()), (FirewallReport("ufw", True, {"local": ("47989/tcp",)}), ("47989/tcp",)), (RuntimeError("broken"), None)],
)
def test_facts_keep_what_the_firewall_check_does_not_know(tmp_path, monkeypatch, report, known):
    monkeypatch.setattr("big_remote_play.host.firewall_check.check_firewall", Mock(side_effect=[report]))
    facts = hc.gather_facts(sunshine=FakeSunshine(tmp_path), credentials_status=STATUS, environ={})
    assert facts.firewall_blocked_ports == known
    assert hc.facts_without_secrets(facts)["firewall_known"] is (known is not None)


@pytest.mark.parametrize("running", [True, False])
def test_the_log_is_judged_only_while_sharing(tmp_path, monkeypatch, running):
    monkeypatch.setattr("big_remote_play.host.firewall_check.check_firewall", lambda _port: FirewallReport("none"))
    (tmp_path / "sunshine.log").write_text("Sunshine version: 1\nUnable to find display or encoder during startup\n", encoding="utf-8")
    assert hc.gather_facts(sunshine=FakeSunshine(tmp_path, running=running), credentials_status=STATUS, environ={}).no_picture is running


def test_keyring_states_are_distinct():
    assert by_key(hc.Facts(keyring="unresponsive"))["keyring"].action == hc.ACTION_RETRY_KEYRING
    assert by_key(hc.Facts(password_rejected=True))["keyring"].action == hc.ACTION_ENTER_PASSWORD
    # No keyring is not a pending problem: the password goes to an owner-only file.
    assert by_key(hc.Facts(keyring="unavailable"))["keyring"].state == hc.INFO


def test_a_password_kept_in_the_private_file_is_not_reported_as_unremembered():
    """It used to say "No system keyring: passwords cannot be remembered" with a
    warning, although the password was saved in the owner-only file."""
    row = by_key(hc.Facts(keyring="unavailable", password_known=True, password_persisted=True, password_location="file"))["keyring"]
    assert row.state == hc.OK and not row.needs_attention
    assert any("KWallet" in step or "GNOME Keyring" in step for step in row.steps)


SCENARIOS = (
    hc.Facts(),
    hc.Facts(sunshine_installed=True),
    hc.Facts(
        sunshine_installed=True,
        sunshine_running=True,
        moonlight_installed=True,
        keyring="available",
        password_known=True,
        password_persisted=True,
        firewall_blocked_ports=(),
        encoders=("AMD (VAAPI)",),
    ),
    hc.Facts(
        sunshine_installed=True,
        sunshine_running=True,
        unusable_devices=("/dev/uinput",),
        keyring="available",
        password_known=True,
        cursor_problem="No KMS cursor plane found",
        cursor_fix="kwin",
        firewall_blocked_ports=("47989/tcp",),
        firewall_tool="ufw",
    ),
    hc.Facts(sunshine_installed=True, sunshine_running=True, cursor_problem="cannot capture", firewall_blocked_ports=()),
    hc.Facts(sunshine_installed=True, sunshine_running=True, no_picture=True),
    hc.Facts(keyring="unresponsive"),
    hc.Facts(password_rejected=True),
    hc.Facts(keyring="unavailable"),
    hc.Facts(keyring="unavailable", password_known=True, password_persisted=True, password_location="file"),
)


def test_every_row_explains_what_is_happening_and_what_to_do():
    for facts in SCENARIOS:
        for row in hc.checks(facts):
            assert row.explanation.strip(), (row.key, row.state)
            assert row.steps and all(step.strip() for step in row.steps), (row.key, row.state)


def test_attention_is_exactly_the_warnings_and_problems():
    rows = hc.checks(SCENARIOS[3])
    assert {row.key for row in hc.attention(rows)} == {"sharing", "input", "pointer", "keyring", "firewall"} - {"sharing"}
    assert all(row.state in (hc.WARNING, hc.PROBLEM) for row in hc.attention(rows))
    assert hc.attention(hc.checks(SCENARIOS[2])) == []


def test_a_missing_sharing_program_offers_install_and_moonlight_is_optional():
    rows = by_key(hc.Facts())
    assert (rows["sharing"].state, rows["sharing"].action) == (hc.PROBLEM, hc.ACTION_INSTALL)
    assert (rows["receiving"].state, rows["receiving"].action) == (hc.INFO, hc.ACTION_INSTALL_RECEIVER)
    assert not rows["receiving"].needs_attention


def test_every_state_has_words():
    assert {hc.state_label(state) for state in (hc.OK, hc.WARNING, hc.PROBLEM, hc.INFO)} == {"OK", "Check", "Problem", "Info"}


def test_a_support_report_never_carries_secrets_or_addresses():
    report = hc.facts_without_secrets(hc.Facts(password_known=True, password_persisted=True, firewall_blocked_ports=("47989/tcp",)))
    text = repr(report)
    assert "password_saved" in report and "pw" not in text.replace("password_saved", "")
    assert all(isinstance(value, (bool, str, list)) for value in report.values())


def test_moonlight_found_by_command_or_flatpak(tmp_path):
    assert hc.moonlight_installed(lambda name: "/usr/bin/moonlight" if name == "moonlight" else None, home=tmp_path)
    assert not hc.moonlight_installed(lambda name: None, home=tmp_path)
    (tmp_path / ".local/share/flatpak/app/com.moonlight_stream.Moonlight").mkdir(parents=True)
    # The Flatpak counts only when flatpak itself can start it.
    assert not hc.moonlight_installed(lambda name: None, home=tmp_path)
    assert hc.moonlight_installed(lambda name: "/usr/bin/flatpak" if name == "flatpak" else None, home=tmp_path)


def test_a_flatpak_only_moonlight_is_started_through_flatpak(tmp_path):
    """It used to be reported as installed, then the client found nothing to run."""
    from big_remote_play.guest.moonlight_client import moonlight_command

    (tmp_path / ".local/share/flatpak/app/com.moonlight_stream.Moonlight").mkdir(parents=True)
    flatpak_only = lambda name: "/usr/bin/flatpak" if name == "flatpak" else None
    assert moonlight_command(flatpak_only, home=tmp_path) == ["/usr/bin/flatpak", "run", "com.moonlight_stream.Moonlight"]
    both = lambda name: f"/usr/bin/{name}"
    assert moonlight_command(both, home=tmp_path) == "moonlight-qt"
