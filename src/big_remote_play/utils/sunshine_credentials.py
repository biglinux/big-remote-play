"""Sunshine admin credential storage.

The Sunshine server owns its credential database. Big Remote Play only needs a
local copy to authenticate API calls; that copy belongs in the user's Secret
Service wallet, not in ``sunshine.conf``.

Without any Secret Service (a Window Maker/wlmaker session: libsecret loads
but every lookup fails), the copy is kept in a private file instead:
``~/.config/big-remote-play/sunshine/api-password``, mode 0600 in a 0700
directory, written atomically. Without the password Big Remote Play cannot ask
Sunshine who is waiting to pair, and the "New connection request" PIN window
does not open. When a keyring appears later, the password moves into it and the
file is removed. Every save to the keyring removes it, but a file left by an
older version can hold an older password than the keyring: when the two differ,
the file's is tried first and the one Sunshine accepts replaces the other.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from big_remote_play import paths
from big_remote_play.utils import sunshine_conf
from big_remote_play.utils.secret_store import SecretKey, SecretServiceMissing, SecretStore, SecretStoreTimeout, SecretStoreUnavailable, retry_keyring
from big_remote_play.utils.secure_io import secure_write_text
from big_remote_play.utils.sunshine_conf import LEGACY_SECRET_KEYS

_log = logging.getLogger("big-remoteplay")

SUNSHINE_PASSWORD_KEY = SecretKey("sunshine", "api_password", "default")
SUNSHINE_PASSWORD_LABEL = "Big Remote Play Sunshine API password"
# The administrator user Big Remote Play creates on a Sunshine that has none.
DEFAULT_SUNSHINE_USER = "sunshine"


def default_sunshine_conf_path() -> Path:
    return paths.SUNSHINE_CONF


def default_local_password_path() -> Path:
    return paths.SUNSHINE_CONFIG_DIR / "api-password"


def read_local_credentials(path: Path) -> tuple[str, str] | None:
    """The user and password kept in the private file, or ``None``.

    A file that is not ours (unparseable, wrong shape) is ignored, never
    rewritten; a file others could read is first made owner-only.
    """
    try:
        info = path.stat()
    except OSError:
        return None
    if info.st_uid != os.getuid():
        _log.warning("Ignoring %s: it belongs to another user", path)
        return None
    if info.st_mode & 0o077:
        try:
            os.chmod(path, 0o600)
        except OSError:
            return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _log.warning("Cannot read the saved Sunshine password file; it was left as it is.")
        return None
    if not isinstance(data, dict):
        return None
    user, password = data.get("user"), data.get("password")
    if isinstance(user, str) and isinstance(password, str) and user.strip() and password:
        return user.strip(), password
    return None


def write_local_credentials(path: Path, user: str, password: str) -> None:
    """Owner-only (0600) and atomic: a half-written password never exists."""
    secure_write_text(str(path), json.dumps({"user": user, "password": password}), durable=True)


def clear_local_credentials(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _parse_config(text: str) -> dict[str, str]:
    """The options as Big Remote Play wrote them: a ``#`` in a saved password is part of it."""
    config: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        config[key.strip()] = value.strip()
    return config


def _legacy_credentials(config: dict[str, str]) -> tuple[str, str] | None:
    user = config.get("sunshine_user", "").strip()
    password = config.get("sunshine_password", "").strip()
    if user and password:
        return (user, password)

    credentials = config.get("credentials", "").strip()
    if ":" not in credentials:
        return None
    legacy_user, legacy_password = credentials.split(":", 1)
    legacy_user = legacy_user.strip()
    legacy_password = legacy_password.strip()
    return (legacy_user, legacy_password) if legacy_user and legacy_password else None


def _name_user(conf_path: Path, user: str) -> None:
    """Keep the user in ``sunshine.conf`` and take an older version's password out of it."""
    sunshine_conf.update(conf_path, {"sunshine_user": user, **dict.fromkeys(LEGACY_SECRET_KEYS)})


def save_sunshine_credentials(
    user: str,
    password: str,
    *,
    conf_path: Path | None = None,
    secret_store: SecretStore | None = None,
    local_path: Path | None = None,
    on_late: Callable[[], object] | None = None,
) -> None:
    """Keep the password in the keyring, name the user in ``sunshine.conf``, remove the private file.

    If the keyring answers only after its timeout, the last two happen then
    and ``on_late()`` runs (on the keyring's helper thread).
    """
    user = user.strip()
    if not user or not password:
        raise ValueError("Sunshine username and password cannot be empty")
    path = conf_path or default_sunshine_conf_path()
    local = local_path or default_local_password_path()

    def finish() -> None:
        try:
            _name_user(path, user)
        except OSError:
            # The private file also names the user, so it stays; not with an older password.
            if read_local_credentials(local) != (user, password):
                clear_local_credentials(local)
            raise
        clear_local_credentials(local)

    def saved_late() -> None:
        finish()
        if on_late is not None:
            on_late()

    store = secret_store or SecretStore()
    store.store(SUNSHINE_PASSWORD_KEY, password, SUNSHINE_PASSWORD_LABEL, on_late=saved_late)
    finish()


def load_sunshine_credentials(
    *,
    conf_path: Path | None = None,
    secret_store: SecretStore | None = None,
    migrate_legacy: bool = True,
) -> tuple[str, str] | None:
    """The saved credentials, for a caller without the window's :class:`SunshineCredentials`."""
    local = read_local_credentials(default_local_password_path())
    if local is not None:
        return local
    path = conf_path or default_sunshine_conf_path()
    config = _parse_config(sunshine_conf.read(path))
    user = config.get("sunshine_user", "").strip()
    store = secret_store or SecretStore()

    if user:
        try:
            password = store.lookup(SUNSHINE_PASSWORD_KEY)
        except SecretStoreUnavailable:
            password = ""
        if password:
            if migrate_legacy and LEGACY_SECRET_KEYS.intersection(config):
                _name_user(path, user)
            return (user, password)

    legacy = _legacy_credentials(config)
    if not legacy:
        return None

    if migrate_legacy:
        try:
            save_sunshine_credentials(legacy[0], legacy[1], conf_path=path, secret_store=store)
        except (OSError, SecretStoreUnavailable):
            pass
    return legacy


# ── one owner for the credentials the app uses ─────────────────────────────

KEYRING_UNKNOWN = "unknown"  # not asked yet
KEYRING_AVAILABLE = "available"  # answered
KEYRING_UNAVAILABLE = "unavailable"  # no Secret Service (or it refused)
KEYRING_UNRESPONSIVE = "unresponsive"  # did not answer in time (locked, prompting)

SAVED = "saved"  # in the keyring, used from now on
SAVED_LOCAL = "local"  # no keyring exists: in the private owner-only file
SESSION_ONLY = "session"  # used until the app closes; nothing could keep it

LOCATION_KEYRING = "keyring"
LOCATION_FILE = "file"


@dataclass(frozen=True)
class CredentialStatus:
    """What the interface may say about the credentials, without the password."""

    user: str
    known: bool  # a password is held for this session
    persisted: bool  # the keyring holds it
    keyring: str
    rejected: bool  # Sunshine refused the held password
    location: str = ""  # LOCATION_KEYRING, LOCATION_FILE or "" (not kept)


class SunshineCredentials:
    """The Sunshine administrator credentials the app talks to Sunshine with.

    One instance per window. :meth:`get`, :meth:`remember` and the other
    methods that may touch the keyring or ``sunshine.conf`` block for up to
    the keyring timeout and must run on a worker thread. :meth:`cached` and
    :meth:`status` only read memory and are safe on the GTK main loop.

    The keyring is read once per session (again only after :meth:`retry`);
    the password is then served from memory, so a locked keyring is not
    asked again every few seconds. A password the keyring cannot keep goes to
    ``api-password``, which only this user can read.
    """

    def __init__(
        self,
        conf_path: Callable[[], Path] | None = None,
        *,
        store_factory: Callable[[], SecretStore] | None = None,
        local_path: Callable[[], Path] | None = None,
    ) -> None:
        self._conf_path = conf_path or default_sunshine_conf_path
        self._local_path = local_path or default_local_password_path
        self._location = ""
        self._store_factory = store_factory or SecretStore
        self._state_lock = threading.Lock()
        # Keyring and sunshine.conf writes happen one at a time.
        self._io_lock = threading.Lock()
        self._credentials: tuple[str, str] | None = None
        self._loaded = False
        self._persisted = False
        self._rejected = False
        self._keyring = KEYRING_UNKNOWN
        # The keyring and the private file hold different passwords: the
        # keyring's is the fallback until Sunshine accepts one of them.
        self._undecided = False
        self._fallback: tuple[str, str] | None = None
        # Called (from any thread) when the state changes by itself, e.g. a
        # keyring prompt finished after the timeout. Must be thread-safe.
        self.on_change: Callable[[], object] | None = None

    # GTK-safe -------------------------------------------------------------
    def cached(self) -> tuple[str, str] | None:
        with self._state_lock:
            return None if self._rejected else self._credentials

    def status(self) -> CredentialStatus:
        with self._state_lock:
            user = self._credentials[0] if self._credentials else ""
            return CredentialStatus(user, self._credentials is not None and not self._rejected, self._persisted, self._keyring, self._rejected, self._location if self._persisted else "")

    # worker thread --------------------------------------------------------
    def get(self) -> tuple[str, str] | None:
        """The credentials to use now, reading the keyring at most once."""
        with self._state_lock:
            if self._loaded:
                return None if self._rejected else self._credentials
        with self._io_lock:
            with self._state_lock:
                if self._loaded:  # another worker finished the read meanwhile
                    return None if self._rejected else self._credentials
            keyring = KEYRING_UNKNOWN
            found: tuple[str, str] | None = None
            fallback: tuple[str, str] | None = None
            persisted, location = False, ""
            password, missing = "", False
            config: dict[str, str] = {}
            store = self._store_factory()
            path = self._conf_path()
            try:
                config = _parse_config(sunshine_conf.read(path))
            except OSError as error:
                # An unreadable sunshine.conf is an error, never an empty file.
                _log.warning("Cannot read Sunshine's configuration: %s", type(error).__name__)
            user = config.get("sunshine_user", "").strip()
            try:
                # Asked even without a user name: the answer says whether the
                # keyring really works, which decides the first-run setup.
                password = store.lookup(SUNSHINE_PASSWORD_KEY)
                keyring = KEYRING_AVAILABLE
                if password and user:
                    found, persisted, location = (user, password), True, LOCATION_KEYRING
            except SecretStoreTimeout:
                keyring = KEYRING_UNRESPONSIVE
            except SecretStoreUnavailable as error:
                keyring, missing = KEYRING_UNAVAILABLE, isinstance(error, SecretServiceMissing)
            local = read_local_credentials(self._local_path())
            if local is not None:
                found, persisted, location = local, True, LOCATION_FILE
                if password and password != local[1]:
                    fallback = (user or local[0], password)
                elif keyring == KEYRING_AVAILABLE:
                    # A keyring exists now: the password moves into it.
                    try:
                        save_sunshine_credentials(local[0], local[1], conf_path=path, secret_store=store, local_path=self._local_path())
                        location = LOCATION_KEYRING
                    except (OSError, SecretStoreUnavailable):
                        pass
            legacy = _legacy_credentials(config)
            if found is None and legacy is not None:
                found = legacy
                if keyring == KEYRING_AVAILABLE:
                    # Move the plain-text password into the keyring; the file
                    # keeps it if the keyring cannot (never lose a credential).
                    try:
                        save_sunshine_credentials(legacy[0], legacy[1], conf_path=path, secret_store=store, local_path=self._local_path())
                        persisted, location = True, LOCATION_KEYRING
                    except (OSError, SecretStoreUnavailable):
                        pass
                elif missing and self._write_private_file(*legacy):
                    persisted, location = True, LOCATION_FILE
            with self._state_lock:
                self._keyring = keyring
                if keyring == KEYRING_UNRESPONSIVE and found is None and self._credentials is None:
                    # Try again after the keyring's cool-down, not on every call.
                    return None
                self._loaded = True
                if self._credentials is None and found:
                    self._credentials = found
                    self._persisted = persisted
                    self._location = location
                    self._fallback, self._undecided = fallback, fallback is not None
                return None if self._rejected else self._credentials

    def remember(self, user: str, password: str, *, persist: bool = True) -> str:
        """Use these (already verified) credentials; keep them in the keyring if asked.

        Returns :data:`SAVED`, :data:`SAVED_LOCAL` or :data:`SESSION_ONLY`. The password is held in
        memory first, so a keyring failure never undoes a working login and is
        never mistaken for a pairing failure.
        """
        user = user.strip()
        if not user or not password:
            raise ValueError("Sunshine username and password cannot be empty")
        with self._state_lock:
            self._credentials = (user, password)
            self._loaded = True
            self._rejected = False
            self._persisted = False
            self._location = ""
            self._fallback, self._undecided = None, False
        if not persist:
            return SESSION_ONLY
        return self.persist()

    def _write_private_file(self, user: str, password: str) -> bool:
        """With ``_io_lock`` held; ``sunshine.conf`` names the user too when it can be written."""
        try:
            write_local_credentials(self._local_path(), user, password)
        except OSError as error:
            _log.warning("Cannot keep the Sunshine password in a private file: %s", type(error).__name__)
            return False
        try:
            _name_user(self._conf_path(), user)
        except OSError as error:
            _log.warning("Sunshine user name not written to its configuration: %s", type(error).__name__)
        return True

    def save_local(self, user: str, password: str) -> bool:
        """No keyring exists: keep these credentials in the private file (worker thread).

        Used for the user Big Remote Play creates on a first Sunshine; the
        file is written before Sunshine gets the password, so it is never lost.
        """
        with self._io_lock:
            if not self._write_private_file(user, password):
                return False
        with self._state_lock:
            self._credentials = (user, password)
            self._loaded = True
            self._rejected = False
            self._persisted = True
            self._location = LOCATION_FILE
        return True

    def forget_local(self) -> None:
        """Remove the private file (a password Sunshine refused to take)."""
        with self._io_lock:
            try:
                clear_local_credentials(self._local_path())
            except OSError:
                pass
        with self._state_lock:
            if self._location == LOCATION_FILE:
                self._persisted = False
                self._location = ""

    def note_keyring(self, state: str) -> None:
        """Record what a keyring call made elsewhere found out."""
        with self._state_lock:
            self._keyring = state

    def adopt_saved(self, user: str, password: str) -> None:
        """Use credentials that are already in the keyring (no write)."""
        with self._state_lock:
            self._credentials = (user, password)
            self._loaded = True
            self._rejected = False
            self._persisted = True
            self._keyring = KEYRING_AVAILABLE
            self._location = LOCATION_KEYRING

    def persist(self) -> str:
        """Write the held credentials to the keyring (worker thread)."""
        with self._state_lock:
            credentials = self._credentials
        if credentials is None:
            return SESSION_ONLY
        with self._io_lock:
            keyring = KEYRING_AVAILABLE

            def saved_late() -> None:
                # The person finished the keyring's own prompt after the timeout.
                with self._state_lock:
                    self._keyring = KEYRING_AVAILABLE
                    self._persisted = self._credentials == credentials
                    if self._persisted:
                        self._location = LOCATION_KEYRING
                callback = self.on_change
                if callback is not None:
                    callback()

            try:
                save_sunshine_credentials(credentials[0], credentials[1], conf_path=self._conf_path(), secret_store=self._store_factory(), local_path=self._local_path(), on_late=saved_late)
            except SecretStoreTimeout:
                keyring = KEYRING_UNRESPONSIVE
            except SecretServiceMissing:
                keyring = KEYRING_UNAVAILABLE
                self._write_private_file(*credentials)
            except SecretStoreUnavailable:
                keyring = KEYRING_UNAVAILABLE  # it refused: the password never goes to a file
            except OSError as error:
                _log.warning("Sunshine user name not written, or an older password file not removed: %s", type(error).__name__)
            local_path = self._local_path()
            in_file = read_local_credentials(local_path) == credentials
            # The keyring holds only the password: get() reads the user name here.
            try:
                named = _parse_config(sunshine_conf.read(self._conf_path())).get("sunshine_user", "").strip() == credentials[0]
            except OSError:
                named = False
            # An older password left in the file would be tried first next time.
            stale_file = not in_file and local_path.exists()
            with self._state_lock:
                self._keyring = keyring
                # Saved only if these are still the credentials in use.
                current = self._credentials == credentials
                if keyring == KEYRING_AVAILABLE and current and named and not stale_file:
                    self._persisted, self._location = True, LOCATION_KEYRING
                    return SAVED
                if in_file and current:
                    self._persisted, self._location = True, LOCATION_FILE
                    return SAVED_LOCAL
                self._persisted, self._location = False, ""
                return SESSION_ONLY

    def mark_rejected(self, credentials: tuple[str, str]) -> None:
        """Sunshine answered 401 to these: use the fallback, or none until a new password is given."""
        with self._state_lock:
            if credentials != self._credentials:
                return
            if self._fallback is not None:
                self._credentials, self._fallback = self._fallback, None
                self._location = LOCATION_KEYRING
            else:
                self._rejected = True

    def mark_accepted(self, credentials: tuple[str, str] | None) -> None:
        """Sunshine took these: they replace the other saved ones, if there were two (worker thread)."""
        with self._state_lock:
            if credentials != self._credentials:
                return
            undecided, self._undecided, self._fallback = self._undecided, False, None
        if undecided:
            self.persist()

    def retry(self) -> None:
        """Read the keyring again on the next :meth:`get` (an explicit user action)."""
        retry_keyring()
        with self._state_lock:
            if self._credentials is None or self._rejected:
                self._loaded = False
                self._credentials = None
                self._rejected = False
