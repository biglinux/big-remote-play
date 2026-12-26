"""Private-network pages: dashboard states, joining, disconnecting.

Service adapters are fakes; no VPN client, keyring or API is contacted.
"""

import json
import types

import pytest

import big_remote_play.ui.private_network_view as pnv
from big_remote_play.utils.vpn_accounts import TailscaleConnection


def _gtk_or_skip():
    from gi.repository import Gdk

    if Gdk.Display.get_default() is None:
        pytest.skip("GTK display required")


def _window(**extra):
    calls = []
    window = types.SimpleNamespace(
        system_check=types.SimpleNamespace(tailscale_cmd=lambda: ["tailscale"], zerotier_cmd=lambda: ["zerotier-cli"]),
        network_return_label=lambda: "Access shared game",
        return_from_network=lambda: calls.append("return"),
        navigate_to=lambda page: calls.append(("navigate", page)),
        show_toast=lambda message: calls.append(("toast", message)),
        show_vpn_accounts=lambda: None,
        calls=calls,
    )
    for key, value in extra.items():
        setattr(window, key, value)
    return window


@pytest.mark.parametrize(
    "connection,expected",
    [
        (TailscaleConnection(False, "NeedsMachineAuth", auth_url="https://login.tailscale.com/a/abc"), "The network owner still needs to approve this computer."),
        (TailscaleConnection(False, "NeedsLogin", auth_url="https://login.tailscale.com/a/abc"), "Sign-in was not completed in the browser."),
        (TailscaleConnection(False, "Stopped"), "Connection failed"),
    ],
    ids=["approval", "sign-in", "failure"],
)
def test_a_join_that_did_not_end_connected_says_why(navigator, monkeypatch, connection, expected):
    monkeypatch.setattr(pnv, "_load_history", list)
    said = []
    page = pnv.ConnectPage("tailscale", _window(show_toast=said.append), navigator=navigator)
    page._c_done(False, connection)
    assert len(said) == 1 and expected in said[0]


def test_settings_of_the_old_network_offer_the_way_out_on_this_page(navigator, monkeypatch):
    monkeypatch.setattr(pnv, "_load_history", list)
    monkeypatch.setattr(pnv, "provider_connected", lambda *_args: False)  # Headscale holds the shared app
    said = []
    page = pnv.ConnectPage("tailscale", _window(show_toast=said.append), navigator=navigator)
    row = page._accounts.another_row
    assert not row.get_visible()
    page._c_done(False, TailscaleConnection(False, "Running", other_network=True))
    assert row.get_visible() and row.get_title() in said[0]


def test_a_page_without_accounts_names_the_row_of_the_method(navigator, monkeypatch):
    monkeypatch.setattr(pnv, "_load_history", list)
    said = []
    pnv.ConnectPage("tailscale", _window(show_toast=said.append), navigator=navigator, add_account=True)._c_done(False, TailscaleConnection(False, "Running", other_network=True))
    assert "Use another account" in said[0]


def test_waiting_for_approval_stays_on_screen(navigator, monkeypatch):
    monkeypatch.setattr(pnv, "_load_history", list)
    page = pnv.ConnectPage("tailscale", _window(), navigator=navigator)
    said = []
    monkeypatch.setattr(page._c_progress, "update", lambda _fraction, text: said.append(text))
    for line in ("To approve your machine, visit (as admin):", "https://login.tailscale.com/admin/machines"):
        page._report_connect_output(line)
    assert said == ["The network owner still needs to approve this computer."]


def test_resolution_regex_accepts_and_rejects():
    from big_remote_play.ui.guest_view import GuestView

    assert GuestView._RESOLUTION_RE.match("1920x1080")
    assert GuestView._RESOLUTION_RE.match(" 2560 X 1440 ")
    assert GuestView._RESOLUTION_RE.match("junk") is None
    assert GuestView._RESOLUTION_RE.match("1920") is None


def test_previous_networks_never_store_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(pnv, "HISTORY_FILE", str(tmp_path / "history.json"))
    pnv._save_history({"vpn": "headscale", "domain": "vpn.example.test", "auth_key": "hskey-auth-SECRET", "api_key": "SECRET2", "public_ip": "198.51.100.7"})
    raw = (tmp_path / "history.json").read_text()
    assert "SECRET" not in raw and "198.51.100.7" not in raw
    assert json.loads(raw)["history"][0]["domain"] == "vpn.example.test"


def test_legacy_plaintext_secrets_move_to_the_keyring_and_files_become_private(tmp_path):
    import stat

    from big_remote_play.private_network.legacy import migrate_legacy_secrets
    from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretStore

    history = tmp_path / "history.json"
    history.write_text(json.dumps({"history": [{"id": 1, "vpn": "headscale", "domain": "vpn.example.test", "auth_key": "AUTHSECRET", "cf_token": "CFSECRET", "public_ip": "198.51.100.7"}]}))
    history.chmod(0o644)
    backend = InMemorySecretBackend()
    report = migrate_legacy_secrets(SecretStore(backend), tmp_path)
    raw = history.read_text()
    assert "AUTHSECRET" not in raw and "CFSECRET" not in raw
    assert json.loads(raw)["history"][0]["domain"] == "vpn.example.test"  # entry kept
    assert sorted(backend._values.values()) == ["AUTHSECRET", "CFSECRET"]  # value kept, safely
    assert stat.S_IMODE(history.stat().st_mode) == 0o600
    assert report.moved == 2
    assert migrate_legacy_secrets(SecretStore(backend), tmp_path).moved == 0  # idempotent


def test_legacy_file_behind_a_link_is_left_alone(tmp_path):
    from big_remote_play.private_network.legacy import migrate_legacy_secrets
    from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretStore

    target = tmp_path / "elsewhere.json"
    content = json.dumps({"history": [{"id": 1, "vpn": "headscale", "auth_key": "AUTHSECRET"}]})
    target.write_text(content)
    target.chmod(0o644)
    folder = tmp_path / "private_network"
    folder.mkdir()
    (folder / "history.json").symlink_to(target)
    backend = InMemorySecretBackend()
    assert migrate_legacy_secrets(SecretStore(backend), folder).files == 0
    assert target.read_text() == content and target.stat().st_mode & 0o777 == 0o644
    assert (folder / "history.json").is_symlink() and backend._values == {}


def test_legacy_migration_keeps_secrets_in_place_when_the_keyring_is_unavailable(tmp_path):
    import stat

    from big_remote_play.private_network.legacy import migrate_legacy_secrets
    from big_remote_play.utils.secret_store import SecretStore, SecretStoreUnavailable

    class Locked:
        def is_available(self):
            return False

        def store(self, *args):
            raise SecretStoreUnavailable("locked")

    history = tmp_path / "history.json"
    history.write_text(json.dumps({"history": [{"id": 1, "vpn": "tailscale", "auth_key": "AUTHSECRET"}]}))
    history.chmod(0o644)
    report = migrate_legacy_secrets(SecretStore(Locked()), tmp_path)
    assert "AUTHSECRET" in history.read_text()  # never lost
    assert stat.S_IMODE(history.stat().st_mode) == 0o600  # but no longer world-readable
    assert report.kept_in_file == 1
