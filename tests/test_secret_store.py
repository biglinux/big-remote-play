"""SecretStore behavior without requiring a live Secret Service."""

from types import SimpleNamespace

import pytest

from big_remote_play.utils import secret_store
from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretKey, SecretStore


def test_store_lookup_and_clear_secret() -> None:
    store = SecretStore(InMemorySecretBackend())
    key = SecretKey("zerotier", "api_token", "default")

    store.store(key, "zt-token", "ZeroTier token")

    assert store.lookup(key) == "zt-token"
    assert store.clear(key) is True
    assert store.lookup(key) == ""


# ── a keyring that does not answer never blocks the caller ─────────────────


def _hanging_backend(release):
    from big_remote_play.utils.secret_store import InMemorySecretBackend

    class Hanging(InMemorySecretBackend):
        def lookup(self, key):
            release.wait(5)

        def store(self, key, value, label):
            release.wait(5)

    return Hanging()


def test_an_unanswered_keyring_call_times_out_and_later_calls_fail_fast():
    import threading
    import time

    import pytest

    from big_remote_play.utils.secret_store import SecretKey, SecretStore, SecretStoreTimeout, retry_keyring

    release = threading.Event()
    store = SecretStore(_hanging_backend(release), timeout=0.2)
    key = SecretKey("sunshine", "api_password", "default")
    started = time.monotonic()
    with pytest.raises(SecretStoreTimeout):
        store.lookup(key)
    assert time.monotonic() - started < 1.0
    assert secret_store._BREAKER.is_open()
    started = time.monotonic()
    with pytest.raises(secret_store.SecretStoreUnavailable):  # no second wait, no second prompt
        store.store(key, "secret", "label")
    assert time.monotonic() - started < 0.1
    release.set()
    retry_keyring()  # an explicit "try again"
    assert not secret_store._BREAKER.is_open()


def test_backend_errors_still_reach_the_caller_as_app_errors():
    import pytest

    from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretKey, SecretStore, SecretStoreUnavailable

    class Refuses(InMemorySecretBackend):
        def store(self, key, value, label):
            raise SecretStoreUnavailable("refused")

    with pytest.raises(secret_store.SecretStoreUnavailable):
        SecretStore(Refuses()).store(SecretKey("a", "b", "c"), "secret", "label")


def test_a_save_finished_after_the_timeout_counts_and_reopens_the_keyring():
    import threading

    import pytest

    from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretKey, SecretStore, SecretStoreTimeout

    release, late = threading.Event(), threading.Event()

    class Prompting(InMemorySecretBackend):
        def store(self, key, value, label):
            release.wait(5)  # KWallet's "create a wallet" window, finished later
            super().store(key, value, label)

    backend = Prompting()
    key = SecretKey("a", "b", "c")
    with pytest.raises(SecretStoreTimeout):
        SecretStore(backend, timeout=0.2).store(key, "secret", "label", on_late=late.set)
    assert secret_store._BREAKER.is_open()
    release.set()
    assert late.wait(3)
    assert backend.lookup(key) == "secret"
    assert not secret_store._BREAKER.is_open()


# libsecret skips a locked item without an error.


class _Libsecret:
    """``clear`` returns False for a locked item and leaves it; a search with UNLOCK may unlock it."""

    class SearchFlags:
        ALL, UNLOCK = 2, 4

    def __init__(self, locked, unlocks):
        self.items, self.locked, self.unlocks = [SecretKey(name, "api_token", "default").attributes for name in ("zerotier", "sunshine")], locked, unlocks
        self.prompts = 0

    def _matching(self, attributes):
        return [item for item in self.items if attributes.items() <= item.items()]

    def password_search_sync(self, _schema, attributes, flags, _cancellable):
        if flags & self.SearchFlags.UNLOCK:
            self.prompts += 1
            self.locked = self.locked and not self.unlocks
        return self._matching(attributes)

    def password_lookup_sync(self, _schema, attributes, _cancellable):
        return "secret" if self._matching(attributes) and not self.locked else None

    def password_clear_sync(self, _schema, attributes, _cancellable):
        found = [] if self.locked else self._matching(attributes)
        self.items = [item for item in self.items if item not in found]
        return bool(found)


def test_a_dismissed_unlock_is_not_an_absent_secret():
    kept, absent = SecretKey("sunshine", "api_token", "default"), SecretKey("players", "device", "key")
    backend = _libsecret_backend(_Libsecret(locked=True, unlocks=False))
    with pytest.raises(secret_store.SecretStoreUnavailable):
        backend.lookup(kept)
    assert backend.lookup(absent) is None
    assert _libsecret_backend(_Libsecret(locked=False, unlocks=False)).lookup(kept) == "secret"


def _libsecret_backend(secret):
    from big_remote_play.utils.secret_store import LibsecretBackend

    backend = LibsecretBackend.__new__(LibsecretBackend)
    backend._secret, backend._schema, backend._error = secret, object(), None
    return backend


@pytest.mark.parametrize("locked", [False, True])
def test_clear_all_unlocks_locked_items(locked):
    secret = _Libsecret(locked, unlocks=True)
    assert SecretStore(_libsecret_backend(secret)).clear_all() is True
    assert secret.items == []


def test_clear_all_reports_locked_keyring():

    secret = _Libsecret(locked=True, unlocks=False)
    with pytest.raises(secret_store.SecretStoreUnavailable):
        SecretStore(_libsecret_backend(secret)).clear_all()
    assert len(secret.items) == 2


def test_clearing_one_key_never_prompts():
    """Pages call it on the GTK thread, where an unlock prompt would freeze the window."""

    secret = _Libsecret(locked=True, unlocks=True)
    with pytest.raises(secret_store.SecretStoreUnavailable):
        SecretStore(_libsecret_backend(secret)).clear(SecretKey("zerotier", "api_token", "default"))
    assert secret.prompts == 0


def test_late_unlock_clears_nothing():
    import threading

    from big_remote_play.utils.secret_store import SecretStoreTimeout

    answered, unlocked = threading.Event(), threading.Event()

    class Prompting(_Libsecret):
        def password_search_sync(self, schema, attributes, flags, cancellable):
            if flags & self.SearchFlags.UNLOCK:
                answered.wait(5)
            found = super().password_search_sync(schema, attributes, flags, cancellable)
            unlocked.set()
            return found

    secret = Prompting(locked=True, unlocks=True)
    with pytest.raises(SecretStoreTimeout):
        SecretStore(_libsecret_backend(secret), timeout=0.2).clear_all()
    answered.set()
    assert unlocked.wait(3)
    for thread in threading.enumerate():
        if thread.name == "brp-keyring":
            thread.join(3)
    assert len(secret.items) == 2


@pytest.mark.parametrize(
    "name,missing",
    [
        ("org.freedesktop.DBus.Error.ServiceUnknown", True),
        ("org.freedesktop.DBus.Error.NameHasNoOwner", True),
        ("org.freedesktop.DBus.Error.Spawn.ChildExited", True),
        ("org.freedesktop.DBus.Error.UnknownObject", True),
        ("org.freedesktop.DBus.Error.UnknownMethod", True),
        ("org.freedesktop.Secret.Error.IsLocked", False),
        ("org.freedesktop.DBus.Error.NoReply", False),
        ("org.freedesktop.DBus.Error.AccessDenied", False),
    ],
)
def test_missing_service_told_from_refusal(name, missing):
    from gi.repository import Gio

    from big_remote_play.utils.secret_store import SecretServiceMissing

    class Fails:
        SearchFlags = _Libsecret.SearchFlags
        COLLECTION_DEFAULT = "default"

        def _fail(self, *_args):
            raise Gio.DBusError.new_for_dbus_error(name, "said so")

        password_lookup_sync = password_store_sync = password_clear_sync = password_search_sync = _fail

    store = SecretStore(_libsecret_backend(Fails()))
    key = SecretKey("a", "b", "c")
    for call in (lambda: store.lookup(key), lambda: store.store(key, "v", "l"), lambda: store.clear(key), store.clear_all):
        with pytest.raises(secret_store.SecretStoreUnavailable) as raised:
            call()
        assert isinstance(raised.value, SecretServiceMissing) is missing


def test_a_save_the_keyring_did_not_make_is_an_error():

    keyring = SimpleNamespace(COLLECTION_DEFAULT="default", password_store_sync=lambda *_args: False)
    with pytest.raises(secret_store.SecretStoreUnavailable):
        SecretStore(_libsecret_backend(keyring)).store(SecretKey("a", "b", "c"), "value", "label")


@pytest.mark.parametrize("bus,missing", [(False, True), (True, False)])
def test_no_session_bus_means_no_keyring(monkeypatch, bus, missing):
    from gi.repository import Gio, GLib

    from big_remote_play.utils.secret_store import SecretServiceMissing

    def connect(*_args):
        if not bus:
            raise GLib.Error("no bus")

    def fail(*_args):
        raise GLib.Error("cannot connect")

    monkeypatch.setattr(Gio, "bus_get_sync", connect)
    with pytest.raises(secret_store.SecretStoreUnavailable) as raised:
        SecretStore(_libsecret_backend(SimpleNamespace(password_lookup_sync=fail))).lookup(SecretKey("a", "b", "c"))
    assert isinstance(raised.value, SecretServiceMissing) is missing


def test_an_empty_value_removes_the_saved_one():
    backend = InMemorySecretBackend()
    store = SecretStore(backend)
    key = SecretKey("a", "b", "c")
    store.store(key, "value", "label")
    store.store(key, "", "label")
    assert backend.lookup(key) is None
