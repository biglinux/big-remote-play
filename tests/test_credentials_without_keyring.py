"""Network administration keys without a keyring (Window Maker/wlmaker sessions).

Headscale's setup on this computer created an API key it
could not keep (no Secret Service), and the wizard then asked the person for a
key they never had.
"""

from __future__ import annotations

import stat
import threading
from pathlib import Path

import pytest

from big_remote_play.private_network.credentials import CredentialKind, CredentialStore, CredentialsUnreadable
from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretServiceMissing, SecretStore, SecretStoreTimeout, SecretStoreUnavailable
from big_remote_play.utils.sunshine_credentials import LOCATION_FILE, LOCATION_KEYRING

KEY = "hskey-api-" + "A" * 40


class NoKeyring(InMemorySecretBackend):
    def store(self, key, value, label):
        raise SecretServiceMissing("no service")

    def lookup(self, key):
        raise SecretServiceMissing("no service")

    def clear(self, key):
        raise SecretServiceMissing("no service")


class Refusing(InMemorySecretBackend):
    """A keyring that answers lookups but refuses to save (its prompt dismissed)."""

    def store(self, key, value, label):
        raise SecretStoreUnavailable("dismissed")


class Locked(InMemorySecretBackend):
    def store(self, key, value, label):
        raise SecretStoreTimeout("locked")


def _store(tmp_path: Path, backend) -> CredentialStore:
    return CredentialStore(SecretStore(backend), metadata_file=tmp_path / "pn" / "credentials.json")


def test_without_any_keyring_the_key_is_kept_in_an_owner_only_file(tmp_path):
    _store(tmp_path, NoKeyring()).save(CredentialKind.HEADSCALE_API_KEY, KEY, scope="https://hs.example")
    secrets = tmp_path / "pn" / "secrets.json"
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600
    assert KEY not in (tmp_path / "pn" / "credentials.json").read_text()
    # A new session reads it back.
    assert _store(tmp_path, NoKeyring()).secret(CredentialKind.HEADSCALE_API_KEY, "https://hs.example") == KEY
    _store(tmp_path, NoKeyring()).remove(CredentialKind.HEADSCALE_API_KEY, "https://hs.example")
    assert not secrets.exists()


@pytest.mark.parametrize("backend", [Refusing, Locked])
def test_a_keyring_that_is_there_never_sends_the_key_to_a_file(tmp_path, backend):
    with pytest.raises(SecretStoreUnavailable):
        _store(tmp_path, backend()).save(CredentialKind.HEADSCALE_API_KEY, KEY, scope="https://hs.example")
    assert not (tmp_path / "pn" / "secrets.json").exists()


def test_a_keyring_that_appears_later_takes_the_key_over(tmp_path):
    _store(tmp_path, NoKeyring()).save(CredentialKind.HEADSCALE_API_KEY, KEY, scope="s")
    keyring = InMemorySecretBackend()
    assert _store(tmp_path, keyring).secret(CredentialKind.HEADSCALE_API_KEY, "s") == KEY
    assert not (tmp_path / "pn" / "secrets.json").exists()
    assert _store(tmp_path, keyring).secret(CredentialKind.HEADSCALE_API_KEY, "s") == KEY


def test_the_local_server_is_recognised_from_its_configuration(tmp_path):
    from big_remote_play.private_network.headscale_server import serves_here

    config = tmp_path / "config.yaml"
    config.write_text("server_url: https://ruscher.example.org\nlisten_addr: 127.0.0.1:8080\n")
    assert serves_here("https://ruscher.example.org", config=config, active=lambda: True) == "127.0.0.1:8080"
    assert serves_here("https://ruscher.example.org/", config=config, active=lambda: True) == "127.0.0.1:8080"
    assert serves_here("https://other.example.org", config=config, active=lambda: True) == ""
    assert serves_here("https://ruscher.example.org", config=config, active=lambda: False) == ""
    config.write_text("server_url: https://ruscher.example.org\nlisten_addr: 0.0.0.0:8080\n")
    assert serves_here("https://ruscher.example.org", config=config, active=lambda: True) == ""
    assert serves_here("https://x", config=tmp_path / "missing.yaml") == ""


class RefusesEverything(InMemorySecretBackend):
    """Present (it answers for Sunshine's password) but refusing this program's network keys."""

    def store(self, key, value, label):
        raise SecretStoreUnavailable("refused")

    def lookup(self, key):
        if key.provider == "sunshine":
            return
        raise SecretStoreUnavailable("refused")

    def clear(self, key):
        raise SecretStoreUnavailable("refused")


def _in_file(tmp_path: Path) -> Path:
    _store(tmp_path, NoKeyring()).save(CredentialKind.HEADSCALE_API_KEY, KEY, scope="s")
    return tmp_path / "pn" / "secrets.json"


def test_key_in_file_replaces_keyring_value(tmp_path):
    keyring = InMemorySecretBackend()
    _store(tmp_path, keyring).save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-OLD", scope="s")
    secrets = _in_file(tmp_path)
    assert _store(tmp_path, keyring).secret(CredentialKind.HEADSCALE_API_KEY, "s") == KEY
    assert list(keyring._values.values()) == [KEY]
    assert not secrets.exists()


@pytest.mark.parametrize("backend", [Refusing, Locked])
def test_key_stays_usable_when_keyring_refuses(tmp_path, backend):
    secrets = _in_file(tmp_path)
    assert _store(tmp_path, backend()).secret(CredentialKind.HEADSCALE_API_KEY, "s") == KEY
    assert secrets.exists()


def test_save_reports_key_location(tmp_path):
    assert _store(tmp_path, NoKeyring()).save(CredentialKind.HEADSCALE_API_KEY, KEY, scope="s").location == LOCATION_FILE
    assert _store(tmp_path, InMemorySecretBackend()).save(CredentialKind.HEADSCALE_API_KEY, KEY, scope="s").location == LOCATION_KEYRING


def test_refused_lookup_raises(tmp_path):
    with pytest.raises(SecretStoreUnavailable):
        _store(tmp_path, RefusesEverything()).secret(CredentialKind.HEADSCALE_API_KEY, "s")


def test_refused_removal_keeps_everything(tmp_path):
    secrets = _in_file(tmp_path)
    before = secrets.read_text()
    with pytest.raises(SecretStoreUnavailable):
        _store(tmp_path, RefusesEverything()).remove(CredentialKind.HEADSCALE_API_KEY, "s")
    assert secrets.read_text() == before


def test_foreign_secrets_file_ignored(tmp_path, monkeypatch):
    secrets = _in_file(tmp_path)
    owner = secrets.stat().st_uid
    monkeypatch.setattr("os.getuid", lambda: owner + 1)
    assert _store(tmp_path, NoKeyring()).secret(CredentialKind.HEADSCALE_API_KEY, "s") == ""


def test_open_secrets_file_tightened(tmp_path):
    secrets = _in_file(tmp_path)
    secrets.chmod(0o644)
    assert _store(tmp_path, NoKeyring()).secret(CredentialKind.HEADSCALE_API_KEY, "s") == KEY
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600


def test_unreadable_file_refuses_keyring_save(tmp_path):
    """Readable again, its older key would replace the one just saved."""
    secrets = _in_file(tmp_path)
    secrets.chmod(0)
    keyring = InMemorySecretBackend()
    with pytest.raises(CredentialsUnreadable):
        _store(tmp_path, keyring).save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-NEW", scope="s")
    assert keyring._values == {}
    with pytest.raises(CredentialsUnreadable):
        _store(tmp_path, keyring).secret(CredentialKind.HEADSCALE_API_KEY, "s")
    secrets.chmod(0o600)
    assert KEY in secrets.read_text()


def test_unreadable_folder_is_no_empty_one(tmp_path):
    folder = _in_file(tmp_path).parent
    folder.chmod(0)
    try:
        with pytest.raises(CredentialsUnreadable):
            _store(tmp_path, NoKeyring()).secret(CredentialKind.HEADSCALE_API_KEY, "s")
    finally:
        folder.chmod(0o700)


def test_unreadable_list_refuses_the_save_first(tmp_path):
    """The keyring would have a secret that the list does not name."""
    keyring = InMemorySecretBackend()
    _store(tmp_path, keyring).save(CredentialKind.ZEROTIER_API_TOKEN, "FAKE-token-value")
    before = dict(keyring._values)
    (tmp_path / "pn" / "credentials.json").chmod(0)
    with pytest.raises(CredentialsUnreadable):
        _store(tmp_path, keyring).save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-NEW", scope="s")
    assert keyring._values == before


def test_save_fails_while_older_copy_stays(tmp_path, monkeypatch):
    _in_file(tmp_path)
    _store(tmp_path, NoKeyring()).save(CredentialKind.ZEROTIER_API_TOKEN, "FAKE-token-value")

    def full(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("big_remote_play.private_network.credentials.secure_write_text", full)
    with pytest.raises(CredentialsUnreadable):
        _store(tmp_path, InMemorySecretBackend()).save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-NEW", scope="s")


class SlowFirstStore(InMemorySecretBackend):
    """Its first save, the move out of the file, waits until ``release``."""

    def __init__(self):
        super().__init__()
        self.moving, self.release = threading.Event(), threading.Event()

    def store(self, key, value, label):
        if not self.moving.is_set():
            self.moving.set()
            self.release.wait(5)
        super().store(key, value, label)


@pytest.mark.parametrize(
    "change,left",
    [(lambda store: store.save(CredentialKind.HEADSCALE_API_KEY, "hskey-api-NEW", scope="s"), ["hskey-api-NEW"]), (lambda store: store.remove(CredentialKind.HEADSCALE_API_KEY, "s"), [])],
    ids=["save", "remove"],
)
def test_change_waits_for_running_move(tmp_path, change, left):
    _in_file(tmp_path)
    keyring = SlowFirstStore()
    move = threading.Thread(target=_store(tmp_path, keyring).secret, args=(CredentialKind.HEADSCALE_API_KEY, "s"))
    move.start()
    assert keyring.moving.wait(3)
    later = threading.Thread(target=change, args=(_store(tmp_path, keyring),))
    later.start()
    later.join(0.3)
    keyring.release.set()
    move.join(3)
    later.join(3)
    assert list(keyring._values.values()) == left
    assert not (tmp_path / "pn" / "secrets.json").exists()
