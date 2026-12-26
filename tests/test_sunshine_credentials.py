"""Sunshine API credentials use the system secret store, not sunshine.conf."""

import stat
from pathlib import Path

from pytest import MonkeyPatch

from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretStore
from big_remote_play.utils.sunshine_credentials import (
    SUNSHINE_PASSWORD_KEY,
    load_sunshine_credentials,
    save_sunshine_credentials,
)


def test_sunshine_credentials_save_password_in_secret_store(tmp_path: Path) -> None:
    conf = tmp_path / "sunshine.conf"
    store = SecretStore(InMemorySecretBackend())

    save_sunshine_credentials("admin", "api-secret", conf_path=conf, secret_store=store)

    config_text = conf.read_text()
    assert "sunshine_user = admin" in config_text
    assert "api-secret" not in config_text
    assert "sunshine_password" not in config_text
    assert "credentials =" not in config_text
    assert "enable_api_endpoints" not in config_text
    assert store.lookup(SUNSHINE_PASSWORD_KEY) == "api-secret"
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600


def test_sunshine_credentials_migrate_legacy_plaintext(tmp_path: Path) -> None:
    conf = tmp_path / "sunshine.conf"
    conf.write_text("sunshine_user = legacy\nsunshine_password = legacy-secret\ncredentials = legacy:legacy-secret\nport = 47989\n")
    store = SecretStore(InMemorySecretBackend())

    assert load_sunshine_credentials(conf_path=conf, secret_store=store) == ("legacy", "legacy-secret")

    config_text = conf.read_text()
    assert "legacy-secret" not in config_text
    assert "sunshine_password" not in config_text
    assert "credentials =" not in config_text
    assert "sunshine_user = legacy" in config_text
    assert store.lookup(SUNSHINE_PASSWORD_KEY) == "legacy-secret"


def test_sunshine_config_manager_save_filters_legacy_secrets(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    from big_remote_play.ui.sunshine_preferences import SunshineConfigManager

    manager = SunshineConfigManager()
    assert manager.update(
        {
            "sunshine_user": "admin",
            "sunshine_password": "plain-secret",
            "credentials": "admin:plain-secret",
            "min_log_level": "2",
        }
    )

    config_text = manager.config_file.read_text()
    assert "plain-secret" not in config_text
    assert "sunshine_password" not in config_text
    assert "credentials =" not in config_text
    assert "sunshine_user = admin" in config_text
    assert "min_log_level = 2" in config_text


# ── SunshineCredentials: one owner, read once, never blocking the window ───

import threading

import pytest

from big_remote_play.utils.secret_store import SecretServiceMissing, SecretStoreUnavailable
from big_remote_play.utils.sunshine_credentials import (
    KEYRING_AVAILABLE,
    KEYRING_UNAVAILABLE,
    KEYRING_UNRESPONSIVE,
    LOCATION_FILE,
    LOCATION_KEYRING,
    SAVED,
    SAVED_LOCAL,
    SESSION_ONLY,
    SunshineCredentials,
    default_local_password_path,
    read_local_credentials,
    write_local_credentials,
)


class CountingBackend(InMemorySecretBackend):
    def __init__(self):
        super().__init__()
        self.lookups = 0

    def lookup(self, key):
        self.lookups += 1
        return super().lookup(key)


class BrokenBackend(InMemorySecretBackend):
    def store(self, key, value, label):
        raise SecretServiceMissing("No session service")

    def lookup(self, key):
        raise SecretServiceMissing("No session service")


def service(tmp_path, backend):
    return SunshineCredentials(lambda: tmp_path / "sunshine.conf", store_factory=lambda: SecretStore(backend), local_path=lambda: tmp_path / "private" / "api-password")


def test_the_keyring_is_read_once_per_session(tmp_path: Path) -> None:
    backend = CountingBackend()
    save_sunshine_credentials("sunshine", "pw", conf_path=tmp_path / "sunshine.conf", secret_store=SecretStore(backend))
    creds = service(tmp_path, backend)
    assert creds.cached() is None  # memory only: nothing read on the GTK thread
    for _ in range(5):
        assert creds.get() == ("sunshine", "pw")
    assert backend.lookups == 1
    status = creds.status()
    assert status.persisted and status.keyring == KEYRING_AVAILABLE and status.user == "sunshine"
    assert "pw" not in repr(status)


def test_without_any_keyring_the_password_is_kept_in_an_owner_only_file(tmp_path: Path) -> None:
    """On wlmaker (no Secret Service) every new session forgot
    Sunshine's password, so waiting devices were never seen and the PIN window
    never opened."""
    conf = tmp_path / "sunshine.conf"
    conf.write_text("port = 47989\n")
    creds = service(tmp_path, BrokenBackend())
    assert creds.get() is None and creds.status().keyring == KEYRING_UNAVAILABLE
    assert creds.remember("sunshine", "pw") == SAVED_LOCAL
    secret = tmp_path / "private" / "api-password"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert stat.S_IMODE(secret.parent.stat().st_mode) == 0o700
    assert "pw" not in conf.read_text() and "sunshine_user = sunshine" in conf.read_text()
    status = creds.status()
    assert status.persisted and status.location == LOCATION_FILE
    # The next session (a new process) approves with the PIN alone.
    again = service(tmp_path, BrokenBackend())
    assert again.get() == ("sunshine", "pw") and again.status().location == LOCATION_FILE


def test_not_remembering_writes_nothing(tmp_path: Path) -> None:
    creds = service(tmp_path, BrokenBackend())
    assert creds.remember("sunshine", "pw", persist=False) == SESSION_ONLY
    assert not (tmp_path / "private" / "api-password").exists()


def test_a_locked_keyring_never_falls_back_to_the_file(tmp_path: Path, monkeypatch) -> None:
    from big_remote_play.utils import secret_store

    class Slow(InMemorySecretBackend):
        def store(self, key, value, label):
            raise secret_store.SecretStoreTimeout("locked")

    creds = service(tmp_path, Slow())
    assert creds.remember("sunshine", "pw") == SESSION_ONLY
    assert not (tmp_path / "private" / "api-password").exists()


def test_a_keyring_that_appears_later_takes_the_password_and_the_file_goes(tmp_path: Path) -> None:
    assert service(tmp_path, BrokenBackend()).save_local("sunshine", "pw")
    backend = InMemorySecretBackend()
    creds = service(tmp_path, backend)
    assert creds.get() == ("sunshine", "pw")
    assert backend.lookup(SUNSHINE_PASSWORD_KEY) == "pw"
    assert not (tmp_path / "private" / "api-password").exists()
    assert creds.status().location == LOCATION_KEYRING


def test_a_damaged_or_foreign_file_is_ignored_and_left_as_it_is(tmp_path: Path) -> None:
    secret = tmp_path / "private" / "api-password"
    secret.parent.mkdir()
    secret.write_text("{not json")
    assert service(tmp_path, BrokenBackend()).get() is None
    assert secret.read_text() == "{not json"
    secret.write_text('{"user": "sunshine", "password": "pw"}')
    secret.chmod(0o644)
    assert service(tmp_path, BrokenBackend()).get() == ("sunshine", "pw")
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600


def test_forget_local_removes_a_password_sunshine_refused(tmp_path: Path) -> None:
    creds = service(tmp_path, BrokenBackend())
    assert creds.save_local("sunshine", "pw")
    creds.forget_local()
    assert not (tmp_path / "private" / "api-password").exists() and not creds.status().persisted


def test_a_rejected_password_is_not_used_or_reread_until_a_new_one(tmp_path: Path) -> None:
    backend = CountingBackend()
    save_sunshine_credentials("sunshine", "old", conf_path=tmp_path / "sunshine.conf", secret_store=SecretStore(backend))
    creds = service(tmp_path, backend)
    assert creds.get() == ("sunshine", "old")
    creds.mark_rejected(("sunshine", "old"))
    assert creds.get() is None and creds.cached() is None and creds.status().rejected
    assert backend.lookups == 1  # no keyring hammering every few seconds
    assert creds.remember("sunshine", "new") == SAVED
    assert creds.get() == ("sunshine", "new") and not creds.status().rejected


def test_retry_reads_the_keyring_again(tmp_path: Path) -> None:
    backend = CountingBackend()
    creds = service(tmp_path, backend)
    assert creds.get() is None
    save_sunshine_credentials("sunshine", "pw", conf_path=tmp_path / "sunshine.conf", secret_store=SecretStore(backend))
    assert creds.get() is None  # still the first reading
    creds.retry()
    assert creds.get() == ("sunshine", "pw")


def test_an_unresponsive_keyring_is_reported_and_tried_again_later(tmp_path: Path, monkeypatch) -> None:
    from big_remote_play.utils import secret_store

    release = threading.Event()

    class Hanging(InMemorySecretBackend):
        def lookup(self, key):
            release.wait(5)

    (tmp_path / "sunshine.conf").write_text("sunshine_user = sunshine\n")
    creds = SunshineCredentials(lambda: tmp_path / "sunshine.conf", store_factory=lambda: SecretStore(Hanging(), timeout=0.2))
    assert creds.get() is None
    assert creds.status().keyring == KEYRING_UNRESPONSIVE
    release.set()
    secret_store.retry_keyring()


def test_concurrent_saves_never_interleave(tmp_path: Path) -> None:
    active, overlaps = [], []

    class Slow(InMemorySecretBackend):
        def store(self, key, value, label):
            active.append(1)
            if len(active) > 1:
                overlaps.append(1)
            threading.Event().wait(0.05)
            super().store(key, value, label)
            active.pop()

    creds = service(tmp_path, Slow())
    threads = [threading.Thread(target=creds.remember, args=("sunshine", f"pw{index}")) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert overlaps == []
    assert creds.cached() is not None


def test_remember_refuses_empty_credentials(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        service(tmp_path, InMemorySecretBackend()).remember("sunshine", "")


def test_a_configuration_without_legacy_secrets_is_left_untouched(tmp_path: Path) -> None:
    conf = tmp_path / "sunshine.conf"
    conf.write_text("port = 47989\n# comment kept\n")
    before = (conf.read_bytes(), conf.stat().st_mtime_ns)
    load_sunshine_credentials(conf_path=conf, secret_store=SecretStore(InMemorySecretBackend()))
    assert (conf.read_bytes(), conf.stat().st_mtime_ns) == before


def test_an_unreadable_configuration_is_never_replaced(tmp_path: Path) -> None:
    conf = tmp_path / "sunshine.conf"
    conf.mkdir()  # reading it fails
    creds = SunshineCredentials(lambda: conf, store_factory=lambda: SecretStore(InMemorySecretBackend()))
    assert creds.get() is None
    assert conf.is_dir()


def _two_passwords(tmp_path: Path) -> tuple[InMemorySecretBackend, SunshineCredentials]:
    """``in-file`` in the private file, ``in-keyring`` in the keyring; either can be the newer one."""
    backend = InMemorySecretBackend()
    save_sunshine_credentials("sunshine", "in-keyring", conf_path=tmp_path / "sunshine.conf", secret_store=SecretStore(backend))
    write_local_credentials(tmp_path / "private" / "api-password", "sunshine", "in-file")
    creds = service(tmp_path, backend)
    assert creds.get() == ("sunshine", "in-file")
    assert backend.lookup(SUNSHINE_PASSWORD_KEY) == "in-keyring"
    return backend, creds


def test_accepted_file_password_replaces_keyring(tmp_path: Path) -> None:
    backend, creds = _two_passwords(tmp_path)
    creds.mark_accepted(("someone", "else"))
    assert backend.lookup(SUNSHINE_PASSWORD_KEY) == "in-keyring"
    creds.mark_accepted(("sunshine", "in-file"))
    assert backend.lookup(SUNSHINE_PASSWORD_KEY) == "in-file"
    assert not (tmp_path / "private" / "api-password").exists()
    assert creds.status().location == LOCATION_KEYRING


def test_rejected_file_password_yields_to_keyring(tmp_path: Path) -> None:
    backend, creds = _two_passwords(tmp_path)
    creds.mark_rejected(("sunshine", "in-file"))
    creds.mark_rejected(("sunshine", "in-file"))  # a second answer to the same password
    assert creds.get() == ("sunshine", "in-keyring") and not creds.status().rejected
    creds.mark_accepted(("sunshine", "in-keyring"))
    assert backend.lookup(SUNSHINE_PASSWORD_KEY) == "in-keyring"
    assert not (tmp_path / "private" / "api-password").exists()


def test_both_rejected_asks_for_password(tmp_path: Path) -> None:
    _backend, creds = _two_passwords(tmp_path)
    creds.mark_rejected(("sunshine", "in-file"))
    creds.mark_rejected(("sunshine", "in-keyring"))
    assert creds.get() is None and creds.status().rejected


def test_save_fails_while_older_file_stays(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    local = tmp_path / "private" / "api-password"
    write_local_credentials(local, "sunshine", "old")

    def refuse(_path):
        raise PermissionError("read-only folder")

    monkeypatch.setattr("big_remote_play.utils.sunshine_credentials.clear_local_credentials", refuse)
    creds = service(tmp_path, InMemorySecretBackend())
    assert creds.remember("sunshine", "new") == SESSION_ONLY
    assert creds.get() == ("sunshine", "new") and not creds.status().persisted


def test_locked_keyring_writes_no_file(tmp_path: Path) -> None:
    class Locked(InMemorySecretBackend):
        def store(self, key, value, label):
            raise SecretStoreUnavailable("IsLocked")

        def lookup(self, key):
            raise SecretStoreUnavailable("IsLocked")

    assert service(tmp_path, Locked()).remember("sunshine", "pw") == SESSION_ONLY
    assert not (tmp_path / "private" / "api-password").exists()


def test_a_refusing_keyring_keeps_an_older_password_where_it_is(tmp_path: Path) -> None:
    class Locked(InMemorySecretBackend):
        def lookup(self, key):
            raise SecretStoreUnavailable("IsLocked")

    conf = tmp_path / "sunshine.conf"
    conf.write_text("sunshine_user = sunshine\nsunshine_password = pw\n")
    assert service(tmp_path, Locked()).get() == ("sunshine", "pw")
    assert "sunshine_password = pw" in conf.read_text() and not (tmp_path / "private").exists()


@pytest.mark.parametrize("user,password", [(" ", "pw"), ("sunshine", "")])
def test_an_incomplete_sign_in_replaces_nothing(tmp_path: Path, user: str, password: str) -> None:
    conf = tmp_path / "sunshine.conf"
    store = SecretStore(InMemorySecretBackend())
    save_sunshine_credentials("sunshine", "old", conf_path=conf, secret_store=store)
    with pytest.raises(ValueError):
        save_sunshine_credentials(user, password, conf_path=conf, secret_store=store)
    assert load_sunshine_credentials(conf_path=conf, secret_store=store) == ("sunshine", "old")


def test_legacy_password_moves_to_private_file(tmp_path: Path) -> None:
    conf = tmp_path / "sunshine.conf"
    conf.write_text("port = 1\nsunshine_user = sunshine\nsunshine_password = pw\n")
    creds = service(tmp_path, BrokenBackend())
    assert creds.get() == ("sunshine", "pw") and creds.status().location == LOCATION_FILE
    assert conf.read_text() == "port = 1\nsunshine_user = sunshine\n"


def test_keyring_save_removes_private_file(tmp_path: Path) -> None:
    """The automatic first password is saved without the owner object."""
    local = tmp_path / "api-password"
    write_local_credentials(local, "sunshine", "old")
    save_sunshine_credentials("sunshine", "new", conf_path=tmp_path / "sunshine.conf", secret_store=SecretStore(InMemorySecretBackend()), local_path=local)
    assert not local.exists()


@pytest.mark.parametrize("held,remains", [("new", True), ("old", False)])
def test_private_file_keeps_only_current_password(tmp_path: Path, held: str, remains: bool) -> None:
    """sunshine.conf cannot name the user: the file still does, unless its password is an older one."""
    conf = tmp_path / "sunshine.conf"
    conf.write_bytes("sunshine_name = João\n".encode("latin-1"))
    local = tmp_path / "api-password"
    write_local_credentials(local, "sunshine", held)
    with pytest.raises(OSError):
        save_sunshine_credentials("sunshine", "new", conf_path=conf, secret_store=SecretStore(InMemorySecretBackend()), local_path=local)
    assert local.exists() is remains


def test_plain_load_reads_private_file(tmp_path: Path) -> None:
    write_local_credentials(default_local_password_path(), "sunshine", "pw")
    assert load_sunshine_credentials(secret_store=SecretStore(BrokenBackend())) == ("sunshine", "pw")


def test_undecodable_configuration_left_untouched(tmp_path: Path) -> None:
    conf = tmp_path / "sunshine.conf"
    original = "sunshine_name = João\n".encode("latin-1")
    conf.write_bytes(original)
    assert service(tmp_path, InMemorySecretBackend()).get() is None
    assert service(tmp_path, BrokenBackend()).save_local("sunshine", "pw")
    assert service(tmp_path, BrokenBackend()).get() == ("sunshine", "pw")
    assert service(tmp_path, BrokenBackend()).remember("sunshine", "second") == SAVED_LOCAL
    assert conf.read_bytes() == original


def test_password_without_its_user_name_is_not_saved(tmp_path: Path) -> None:
    """The keyring took the password, but the next start would not know whose it is."""
    (tmp_path / "sunshine.conf").write_bytes("sunshine_name = João\n".encode("latin-1"))
    backend = InMemorySecretBackend()
    creds = service(tmp_path, backend)
    assert creds.remember("sunshine", "pw") == SESSION_ONLY and not creds.status().persisted
    assert service(tmp_path, backend).get() is None


def test_refusing_keyring_writes_no_file(tmp_path: Path) -> None:
    """Its prompt was dismissed: it still answers lookups, so it is there."""

    class Refusing(InMemorySecretBackend):
        def store(self, key, value, label):
            raise SecretStoreUnavailable("dismissed")

    assert service(tmp_path, Refusing()).remember("sunshine", "pw") == SESSION_ONLY
    assert not (tmp_path / "private" / "api-password").exists()


def test_foreign_password_file_ignored(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    local = tmp_path / "api-password"
    write_local_credentials(local, "sunshine", "pw")
    owner = local.stat().st_uid
    monkeypatch.setattr("os.getuid", lambda: owner + 1)
    assert read_local_credentials(local) is None
