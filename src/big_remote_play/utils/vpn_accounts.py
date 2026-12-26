"""Manage the VPN accounts and network memberships available on this PC.

The VPN clients remain the source of truth:

* Tailscale/Headscale profiles come from ``tailscale switch --list --json``.
  Older clients fall back to the current ``tailscale status --json`` profile.
* ZeroTier memberships come from ``zerotier-cli -j listnetworks``.
* Big Remote Play stores only optional friendly names and provider metadata.

No reusable credential is written here. Authentication keys continue to use the
system keyring through :mod:`big_remote_play.utils.secret_store`.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
import re
import subprocess
import threading
import urllib.parse
import uuid
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from big_remote_play import paths
from big_remote_play.utils.secure_io import read_json_object, secure_write_text
from big_remote_play.utils.system_check import SystemCheck

_log = logging.getLogger("big-remoteplay")

# Status checks, the accounts dialog and a sign-in change accounts.json from different threads.
_METADATA_LOCK = threading.Lock()
_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9._:@+-]{1,256}$")
_ZEROTIER_NETWORK_ID_RE = re.compile(r"^[0-9a-fA-F]{16}$")
_ZEROTIER_NODE_ID_RE = re.compile(r"^[0-9a-f]{10}$")
_ZEROTIER_LOCAL_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{16,128}$")
ZEROTIER_SERVICE_TOKEN = "/var/lib/zerotier-one/authtoken.secret"
_STARTABLE_UNITS = frozenset({"tailscaled", "zerotier-one"})
# Starts/stops only those two units; see its PolicyKit action vpn-service.
VPN_SERVICE_HELPER = "/usr/share/big-remote-play/scripts/vpn-service-helper.sh"
# Settings `tailscale up` may be asked to repeat when a turned-off client is
# turned on again. Anything else it suggests (a key, --reset, --force-reauth)
# is refused: turning on must never change the account or the settings.
_RESUMABLE_SETTINGS = frozenset(
    {
        "accept-dns",
        "accept-risk",
        "accept-routes",
        "advertise-connector",
        "advertise-exit-node",
        "advertise-routes",
        "advertise-tags",
        "auto-update",
        "exit-node",
        "exit-node-allow-lan-access",
        "hostname",
        "login-server",
        "netfilter-mode",
        "operator",
        "report-posture",
        "shields-up",
        "snat-subnet-routes",
        "ssh",
        "stateful-filtering",
        "unattended",
        "webclient",
    }
)
_SETTING_RE = re.compile(r"^--([a-z][a-z0-9-]*)(?:=([^\s]*))?$")
_TIMEOUT_RE = re.compile(r"^--timeout=\d+(?:\.\d+)?(?:ms|s|m|h)$")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
_TAILSCALE_DENIED_RE = re.compile(r"permission denied|access denied")
_ZEROTIER_DENIED_RE = re.compile(r"permission denied|access denied|authtoken\.secret|not authorized|\b401\b")
# What the Tailscale client prints, never translated. After _SERVER_ERROR come
# the control server's own words, line breaks included: nothing there is the client's.
_SERVER_ERROR = "backend error:"
_SIGN_IN_LINE = "To authenticate, visit:"
APPROVAL_LINE = "To approve your machine, visit (as admin):"
_UP_REFUSAL = "Error: changing settings via 'tailscale up' requires mentioning all"
_VERSION_WARNING_RE = re.compile(r'Warning: client version "[^"]*" != tailscaled server version "[^"]*"')

_METADATA_FILE = paths.CONFIG_DIR / "private_network" / "accounts.json"
# Privileged Tailscale commands go through PolicyKit with an absolute path.
_ROOT_TAILSCALE = ("pkexec", "/usr/bin/tailscale")


ZEROTIER_CLI_PATHS = ("/usr/bin/zerotier-cli", "/usr/sbin/zerotier-cli")


def system_zerotier_cli() -> str | None:
    """The distribution's zerotier-cli, the only one ever run as root."""
    return next((path for path in ZEROTIER_CLI_PATHS if os.path.isfile(path) and os.access(path, os.X_OK)), None)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class TailscaleProfile:
    profile_id: str
    account: str
    tailnet: str
    nickname: str = ""
    selected: bool = False
    provider: str = "tailscale"
    login_server: str = ""
    friendly_name: str = ""
    removable: bool = True

    @property
    def display_name(self) -> str:
        return self.friendly_name or self.nickname or self.tailnet or self.account or self.profile_id


@dataclass(frozen=True)
class TailscaleProfiles:
    profiles: tuple[TailscaleProfile, ...]
    switching_supported: bool
    error: str = ""
    # The active profile has no operator: this user may not even list them.
    needs_permission: bool = False

    @property
    def selected(self) -> TailscaleProfile | None:
        return next((profile for profile in self.profiles if profile.selected), None)


@dataclass(frozen=True)
class ZeroTierNetwork:
    network_id: str
    name: str
    status: str
    assigned_addresses: tuple[str, ...] = ()
    device: str = ""
    network_type: str = ""
    friendly_name: str = ""

    @property
    def display_name(self) -> str:
        return self.friendly_name or self.name or self.network_id

    @property
    def ready(self) -> bool:
        return self.status.upper() == "OK"


@dataclass(frozen=True)
class ZeroTierNetworks:
    networks: tuple[ZeroTierNetwork, ...]
    needs_privilege: bool = False
    error: str = ""


@dataclass(frozen=True)
class ZeroTierNode:
    address: str
    online: bool = False
    version: str = ""
    needs_privilege: bool = False
    error: str = ""


def valid_zerotier_network_id(value: str) -> bool:
    return _ZEROTIER_NETWORK_ID_RE.fullmatch((value or "").strip()) is not None


def _write_private_file(path: Path, text: str) -> None:
    """Atomically create ``path`` (mode 0600) without touching its directory.

    The temporary file is created exclusively and not followed through a
    symlink; ``os.replace`` then swaps the name itself, never a link target.
    """
    directory = path.parent
    temporary = directory / f".{path.name}.{os.getpid()}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class TailscaleConnection:
    """Outcome of a connection attempt, judged by the daemon's own state."""

    connected: bool
    backend_state: str = ""
    auth_url: str = ""
    detail: str = ""
    # The client keeps settings of the network it was on, and would take them to this one.
    other_network: bool = False
    # This user may not control the client, and the permission was not given.
    denied: bool = False

    @property
    def awaiting_approval(self) -> bool:
        """Signed in; an administrator of the network must still accept this computer."""
        return self.backend_state == "NeedsMachineAuth"

    @property
    def awaiting_authentication(self) -> bool:
        """An auth URL was shown but the sign-in was never completed."""
        return not self.connected and not self.awaiting_approval and bool(self.auth_url)


# As a shell says it: the program is not on this computer.
_NOT_INSTALLED = 127
_NOT_ALLOWED = 126


def _exit_code(argv: Sequence[str], code: int) -> int:
    """pkexec answers 127 when the password is refused too, never only when a program is missing."""
    return _NOT_ALLOWED if code == _NOT_INSTALLED and argv[0] == "pkexec" else code


def _default_runner(argv: Sequence[str], *, timeout: float = 15.0) -> CommandResult:
    result = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)
    return CommandResult(result.returncode, result.stdout or "", result.stderr or "")


def _up_refusal(output: str) -> str:
    """The client's own refusal to drop settings, with the command it suggests, else ``""``.

    It must be the first thing printed: a control server chooses the text of
    its errors and could copy the refusal further down.
    """
    lines = [line for line in output.splitlines() if line.strip()]
    if lines and _VERSION_WARNING_RE.fullmatch(lines[0].strip()):
        del lines[0]
    if not lines or lines[0].strip() != _UP_REFUSAL or _SERVER_ERROR in output:
        return ""
    return "\n".join(lines)


def suggested_up_settings(output: str, *, given: Sequence[str] = ()) -> list[str] | None:
    """The flags of the ``tailscale up …`` line the client suggests, validated.

    ``given`` is the command it refused: the options already there are left out.
    ``[]`` when no command was suggested; ``None`` when it contains anything
    that is not a plain known setting (so nothing is run).
    """
    import shlex

    line = next((raw.strip() for raw in _up_refusal(output).splitlines() if raw.strip().startswith("tailscale up")), "")
    if not line:
        return []
    try:
        words = shlex.split(line)[2:]
    except ValueError:
        return None
    named = {word.partition("=")[0] for word in given if word.startswith("--")}
    settings: list[str] = []
    for word in words:
        if word.partition("=")[0] in named:
            continue
        if _TIMEOUT_RE.fullmatch(word):
            # The client repeats the command's own --timeout (ours): an option
            # of this run, not a saved setting. The caller already passes one.
            continue
        match = _SETTING_RE.fullmatch(word)
        if match is None or match.group(1) not in _RESUMABLE_SETTINGS:
            return None
        settings.append(word)
    return settings


def extract_auth_url(line: str, heading: str) -> str:
    """The sign-in page in ``line``, printed alone under its ``heading``, else ``""``.

    Any other address is part of a sentence or of a suggested command, or the
    administrator's page where this computer is approved.
    """
    text = line.strip()
    return text if heading == _SIGN_IN_LINE and text.startswith("https://") and _URL_RE.fullmatch(text) else ""


def normalize_login_server(value: str) -> str:
    """Validate a Headscale/Tailscale control server before it reaches argv.

    Accepts a bare host or a full URL and always returns an https origin.
    Anything else raises: a malformed server silently falling back to
    tailscale.com would join the wrong tailnet.
    """
    text = value.strip()
    if not text:
        return ""
    candidate = text if "://" in text else f"https://{text}"
    parsed = urllib.parse.urlsplit(candidate)  # its port raises ValueError when it is none
    if parsed.scheme != "https" or not parsed.hostname or "@" in parsed.netloc or parsed.port == 0 or any(character.isspace() or character in "?#" for character in candidate):
        raise ValueError(f"invalid login server: {value}")
    return urllib.parse.urlunsplit(("https", parsed.netloc, parsed.path.rstrip("/"), "", ""))


def tailscale_connect_argv(tailscale_cmd: Sequence[str], *, login_server: str = "", auth_key_path: str = "", timeout: float = 300.0, add_account: bool = False, operator: str = "") -> list[str]:
    """Argv that joins a tailnet: ``up`` normally, ``login`` for a new account.

    ``up`` is what connects — ``login`` alone authenticates and can leave the
    node stopped, which is how a PC ended up signed in yet unreachable. But
    ``up`` on an already-connected node does not offer a second sign-in, so
    adding another account uses ``login`` (fast user switching) and is brought
    up afterwards. ``--timeout`` bounds the wait for the browser sign-in inside
    the CLI, so no watchdog is needed.
    """
    argv = [*tailscale_cmd, "login" if add_account else "up", f"--timeout={int(timeout)}s"]
    if operator:
        argv.append(f"--operator={operator}")
    if login_server:
        argv.append(f"--login-server={login_server}")
    if auth_key_path:
        # The key travels as a file reference: argv is world-readable in /proc.
        argv.append(f"--auth-key=file:{auth_key_path}")
    return argv


def _load_metadata(path: Path = _METADATA_FILE) -> dict[str, Any]:
    payload = read_json_object(path) or {}
    payload.setdefault("version", 1)
    for key in ("tailscale_profiles", "zerotier_networks"):
        if not isinstance(payload.get(key), dict):
            payload[key] = {}
    return payload


def _save_metadata(payload: dict[str, Any], path: Path = _METADATA_FILE) -> None:
    secure_write_text(str(path), json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


class VPNAccountManager:
    """Thin, testable wrapper around the installed Tailscale and ZeroTier CLIs."""

    def __init__(
        self,
        system_check: SystemCheck | None = None,
        *,
        runner: Callable[..., CommandResult] | None = None,
        metadata_file: Path | None = None,
        popen: Callable[..., Any] | None = None,
    ) -> None:
        self.system_check = system_check or SystemCheck()
        self._runner = runner or _default_runner
        self.metadata_file = metadata_file or _METADATA_FILE
        # ``tailscale up`` prints the sign-in URL long before it exits, so it is
        # streamed instead of captured like the other short-lived commands.
        self._popen = popen or subprocess.Popen
        self._signing_in: subprocess.Popen | None = None
        self._sign_in_cancelled = False

    def _run(self, argv: Sequence[str], *, timeout: float = 15.0) -> CommandResult:
        try:
            result = self._runner(list(argv), timeout=timeout)
        except FileNotFoundError as error:
            return CommandResult(_exit_code(argv, _NOT_INSTALLED), "", str(error))
        except (OSError, subprocess.SubprocessError) as error:
            return CommandResult(1, "", str(error))
        return CommandResult(_exit_code(argv, int(getattr(result, "returncode", 1))), str(getattr(result, "stdout", "") or ""), str(getattr(result, "stderr", "") or ""))

    def _metadata(self) -> dict[str, Any]:
        """The local names, for showing: none when their file cannot be read."""
        try:
            return _load_metadata(self.metadata_file)
        except OSError as error:
            _log.warning("Cannot read the names given to VPN accounts: %s", error)
            return {"version": 1, "tailscale_profiles": {}, "zerotier_networks": {}}

    @contextmanager
    def _changing_metadata(self) -> Generator[dict[str, Any]]:
        """Read, change and write as one step; ``OSError`` when the names could not be read or saved."""
        with _METADATA_LOCK:
            payload = _load_metadata(self.metadata_file)
            yield payload
            _save_metadata(payload, self.metadata_file)

    # ── Local labels/metadata ──────────────────────────────────────────────

    def set_tailscale_metadata(
        self,
        profile_id: str,
        *,
        friendly_name: str | None = None,
        provider: str | None = None,
        login_server: str | None = None,
    ) -> None:
        if not profile_id:
            return
        with self._changing_metadata() as payload:
            entries = payload["tailscale_profiles"]
            current = dict(entries.get(profile_id, {}) or {})
            if friendly_name is not None:
                value = friendly_name.strip()
                if value:
                    current["friendly_name"] = value
                else:
                    current.pop("friendly_name", None)
            if provider in {"tailscale", "headscale"}:
                current["provider"] = provider
            if login_server is not None:
                value = login_server.strip()
                if value:
                    current["login_server"] = value
                else:
                    current.pop("login_server", None)
            if current:
                entries[profile_id] = current
            else:
                entries.pop(profile_id, None)

    def _forget_name(self, table: str, key: str) -> None:
        """The account or network is gone: a name that stays behind is only logged."""
        try:
            with self._changing_metadata() as payload:
                payload[table].pop(key, None)
        except OSError as error:
            _log.warning("Cannot remove a name given to a VPN account: %s", error)

    def set_zerotier_name(self, network_id: str, friendly_name: str) -> None:
        if _ZEROTIER_NETWORK_ID_RE.fullmatch(network_id) is None:
            return
        with self._changing_metadata() as payload:
            entries = payload["zerotier_networks"]
            value = friendly_name.strip()
            if value:
                entries[network_id.lower()] = {"friendly_name": value}
            else:
                entries.pop(network_id.lower(), None)

    # ── Tailscale / Headscale ──────────────────────────────────────────────

    def list_tailscale_profiles(self) -> TailscaleProfiles:
        metadata = self._metadata()["tailscale_profiles"]
        command = [*self.system_check.tailscale_cmd(), "switch", "--list", "--json"]
        result = self._run(command, timeout=15)
        if result.returncode == _NOT_INSTALLED:
            return TailscaleProfiles((), switching_supported=False)
        if result.returncode != 0 and self._permission_error(result):
            return TailscaleProfiles((), switching_supported=True, needs_permission=True)
        if result.returncode == 0:
            try:
                payload = json.loads(result.stdout)
            except (TypeError, ValueError):
                payload = None
            if isinstance(payload, list):
                profiles: list[TailscaleProfile] = []
                for item in payload:
                    if not isinstance(item, dict):
                        continue
                    profile_id = str(item.get("id") or "").strip()
                    if not profile_id:
                        continue
                    local = metadata.get(profile_id, {}) if isinstance(metadata.get(profile_id), dict) else {}
                    profiles.append(
                        TailscaleProfile(
                            profile_id=profile_id,
                            account=str(item.get("account") or ""),
                            tailnet=str(item.get("tailnet") or ""),
                            nickname=str(item.get("nickname") or ""),
                            selected=bool(item.get("selected")),
                            provider=str(local.get("provider") or "tailscale"),
                            login_server=str(local.get("login_server") or ""),
                            friendly_name=str(local.get("friendly_name") or ""),
                            removable=not bool(item.get("selected")),
                        )
                    )
                return TailscaleProfiles(tuple(profiles), switching_supported=True)

        # ``tailscale switch`` is still marked alpha upstream. Older clients can
        # expose only the current profile through status JSON; keep that usable.
        fallback = self._run([*self.system_check.tailscale_cmd(), "status", "--json"], timeout=15)
        if fallback.returncode != 0:
            detail = (result.stderr or result.stdout or fallback.stderr or fallback.stdout).strip()
            return TailscaleProfiles((), switching_supported=False, error=detail)
        try:
            status = json.loads(fallback.stdout)
        except (TypeError, ValueError):
            return TailscaleProfiles((), switching_supported=False, error="invalid status JSON")
        if not isinstance(status, dict) or status.get("BackendState") not in {"Running", "Starting", "Stopped"}:
            return TailscaleProfiles((), switching_supported=False)

        raw_tailnet = status.get("CurrentTailnet")
        tailnet_data = raw_tailnet if isinstance(raw_tailnet, dict) else {}
        tailnet = str(tailnet_data.get("Name") or status.get("MagicDNSSuffix") or "")
        raw_self = status.get("Self")
        self_node = raw_self if isinstance(raw_self, dict) else {}
        user_id = str(self_node.get("UserID") or "")
        raw_users = status.get("User")
        user_map = raw_users if isinstance(raw_users, dict) else {}
        numeric_user_id: object = int(user_id) if user_id.isdigit() else user_id
        user = user_map.get(user_id) or user_map.get(numeric_user_id)
        user = user if isinstance(user, dict) else {}
        account = str(user.get("LoginName") or user.get("DisplayName") or "")
        profile_id = "current"
        local = metadata.get(profile_id, {}) if isinstance(metadata.get(profile_id), dict) else {}
        profile = TailscaleProfile(
            profile_id=profile_id,
            account=account,
            tailnet=tailnet,
            nickname=str(self_node.get("HostName") or ""),
            selected=status.get("BackendState") in {"Running", "Starting"},
            provider=str(local.get("provider") or "tailscale"),
            login_server=str(local.get("login_server") or ""),
            friendly_name=str(local.get("friendly_name") or ""),
            removable=False,
        )
        return TailscaleProfiles((profile,), switching_supported=False)

    def grant_tailscale_operator(self) -> CommandResult:
        """Make this user the operator of the active profile (one password).

        Tailscale keeps the operator per account profile, so a profile that
        was created without one denies even listing profiles to this user.
        """
        return self._run([*_ROOT_TAILSCALE, "set", f"--operator={getpass.getuser()}"], timeout=120)

    def switch_tailscale_profile(self, profile_id: str) -> CommandResult:
        if profile_id.startswith("-") or _PROFILE_ID_RE.fullmatch(profile_id) is None:
            return CommandResult(2, "", "invalid profile id")
        result = self._run([*self.system_check.tailscale_cmd(), "switch", profile_id], timeout=45)
        if result.returncode != 0 and self._permission_error(result):
            result = self._run([*_ROOT_TAILSCALE, "switch", profile_id], timeout=120)
        if result.returncode == 0 and self._permission_error(self._run([*self.system_check.tailscale_cmd(), "status", "--json"], timeout=15)):
            # The account switched to has no operator yet: give it this user.
            self.grant_tailscale_operator()
        return result

    def remove_tailscale_profile(self, profile_id: str) -> CommandResult:
        if profile_id.startswith("-") or _PROFILE_ID_RE.fullmatch(profile_id) is None or profile_id == "current":
            return CommandResult(2, "", "invalid profile id")
        result = self._run([*self.system_check.tailscale_cmd(), "switch", "remove", profile_id], timeout=45)
        if result.returncode == 0:
            self._forget_name("tailscale_profiles", profile_id)
        return result

    def pause_tailscale(self) -> CommandResult:
        """Temporarily disconnect while keeping every saved account."""
        result = self._run([*self.system_check.tailscale_cmd(), "down"], timeout=30)
        if result.returncode != 0 and self._permission_error(result):
            # Only PCs where the operator was never set still need a password.
            return self._run(["pkexec", "/usr/bin/tailscale", "down"], timeout=60)
        return result

    def resume_tailscale(self) -> TailscaleConnection:
        """Turn a signed-in client back on: the inverse of :meth:`pause_tailscale`.

        `tailscale up` refuses when the profile has non-default settings and
        prints the exact command that repeats them; that command is run only
        after every flag is checked against the settings allowlist.
        """
        base = [*self.system_check.tailscale_cmd(), "up", "--timeout=30s"]
        result = self._run(base, timeout=45)
        if result.returncode != 0 and self._permission_error(result):
            # Documented remedy, asked once: let this desktop user control
            # tailscaled; every later turn-on then needs no password.
            operator = self._run(["pkexec", "/usr/bin/tailscale", "set", f"--operator={getpass.getuser()}"], timeout=120)
            if operator.returncode != 0:
                return TailscaleConnection(False, backend_state=self.tailscale_backend_state(), detail=(operator.stderr or operator.stdout).strip()[-500:])
            result = self._run(base, timeout=45)
        settings = suggested_up_settings(result.stdout + "\n" + result.stderr) if result.returncode != 0 else []
        if settings is None:
            return TailscaleConnection(False, backend_state=self.tailscale_backend_state(), detail="refused an unexpected setting in the suggested command")
        if settings:
            result = self._run([*base, *settings], timeout=45)
        state = self.tailscale_backend_state()
        return TailscaleConnection(state == "Running", backend_state=state, detail=(result.stderr or result.stdout).strip()[-500:])

    def tailscale_backend_state(self) -> str:
        """The daemon's own verdict: ``Running`` only when actually connected."""
        result = self._run([*self.system_check.tailscale_cmd(), "status", "--json"], timeout=15)
        if result.returncode != 0:
            return ""
        try:
            status = json.loads(result.stdout)
        except (TypeError, ValueError):
            return ""
        return str(status.get("BackendState") or "") if isinstance(status, dict) else ""

    def connect_tailscale(
        self,
        *,
        login_server: str = "",
        auth_key: str = "",
        on_auth_url: Callable[[str], None] | None = None,
        on_output: Callable[[str], None] | None = None,
        timeout: float = 300.0,
        add_account: bool = False,
    ) -> TailscaleConnection:
        """Join the tailnet and report whether the daemon really connected.

        A failed command is never a connection: the daemon can still be running
        the network this computer was on before.

        The sign-in URL is handed to ``on_auth_url`` so the caller opens it in
        the user's session: the CLI may run privileged, and a browser started
        from a root process never reaches the desktop. With ``add_account`` the
        sign-in is for an additional profile on a PC that is already connected.
        """
        try:
            server = normalize_login_server(login_server)
        except ValueError as error:
            return TailscaleConnection(False, detail=str(error))

        self._ensure_tailscaled(on_output)
        key_path = self._write_auth_key(auth_key)
        try:
            if add_account and self.system_check.tailscale_cmd()[0] != "flatpak":
                # A new account becomes a new profile, and Tailscale keeps the
                # operator per profile: logged in as this user, the CLI loses
                # access to the half-created profile and leaves it empty
                # ("profiles access denied"). Signing in as administrator once,
                # with this user as the new profile's operator, avoids that.
                argv = [*_ROOT_TAILSCALE, *tailscale_connect_argv([], login_server=server, auth_key_path=key_path, timeout=timeout, add_account=True, operator=getpass.getuser())]
            else:
                argv = tailscale_connect_argv(self.system_check.tailscale_cmd(), login_server=server, auth_key_path=key_path, timeout=timeout, add_account=add_account)
            result, auth_url = self._join(argv, server, on_auth_url=on_auth_url, on_output=on_output)
            if self._permission_error(result) and not self._sign_in_cancelled:
                # Documented remedy: make this user the tailscaled operator once,
                # instead of running every future command through pkexec.
                operator = self._run(["pkexec", "/usr/bin/tailscale", "set", f"--operator={getpass.getuser()}"], timeout=120)
                if operator.returncode == 0:
                    result, retry_url = self._join(argv, server, on_auth_url=on_auth_url, on_output=on_output)
                    auth_url = auth_url or retry_url
                elif on_output is not None:
                    on_output((operator.stderr or operator.stdout).strip())
        finally:
            if key_path:
                try:
                    os.unlink(key_path)
                except OSError:
                    pass

        output = result.stdout
        state = self.tailscale_backend_state()
        if add_account and result.returncode == 0 and state not in {"Running", "NeedsLogin", "NeedsMachineAuth"}:
            # `login` authenticates the new profile; `up` is still what connects.
            up = tailscale_connect_argv(self.system_check.tailscale_cmd(), timeout=timeout)
            result = self._join(up, server, on_auth_url=on_auth_url, on_output=on_output)[0]
            output += "\n" + result.stdout
            state = self.tailscale_backend_state()
        connected = result.returncode == 0 and state == "Running"
        return TailscaleConnection(
            connected,
            backend_state=state,
            auth_url=auth_url,
            detail=output.strip()[-500:],
            other_network=bool(_up_refusal(result.stdout)),
            denied=result.returncode == _NOT_ALLOWED or self._permission_error(result),
        )

    def cancel_sign_in(self) -> bool:
        """End :meth:`connect_tailscale` from another thread; no later step of it starts.

        False: a sign-in running as administrator is not this user's to stop
        and ends by itself when its own wait for the browser is over.
        """
        self._sign_in_cancelled = True
        process = self._signing_in
        if process is not None:
            try:
                process.terminate()
            except PermissionError:
                return False
        return True

    def _service_argv(self, action: str, unit: str) -> list[str]:
        """The privileged command for one daemon: the narrow helper when installed.

        The helper's PolicyKit action lets the person at this computer turn
        the network on and off without a password (see
        docs/zerotier-permissions.md); a source checkout without it falls
        back to systemctl, which asks for the administrator password.
        """
        if self._service_helper_installed():
            return ["pkexec", VPN_SERVICE_HELPER, action, unit]
        return ["pkexec", "/usr/bin/systemctl", *(["enable", "--now"] if action == "start" else ["stop"]), unit]

    @staticmethod
    def _service_helper_installed() -> bool:
        return os.access(VPN_SERVICE_HELPER, os.X_OK)

    def start_service(self, unit: str) -> CommandResult:
        """Enable and start one VPN daemon through PolicyKit, on explicit request."""
        if unit not in _STARTABLE_UNITS:
            return CommandResult(2, "", "unsupported service")
        if self._run(["systemctl", "is-active", "--quiet", unit], timeout=15).returncode == 0:
            return CommandResult(0)
        return self._run(self._service_argv("start", unit), timeout=120)

    def stop_service(self, unit: str) -> CommandResult:
        """Stop one VPN daemon through PolicyKit, on explicit request (its networks disconnect)."""
        if unit not in _STARTABLE_UNITS:
            return CommandResult(2, "", "unsupported service")
        if self._run(["systemctl", "is-active", "--quiet", unit], timeout=15).returncode != 0:
            return CommandResult(0)
        return self._run(self._service_argv("stop", unit), timeout=60)

    def _ensure_tailscaled(self, on_output: Callable[[str], None] | None) -> None:
        """Start the daemon only when it is not already running."""
        if self._run(["systemctl", "is-active", "--quiet", "tailscaled"], timeout=15).returncode == 0:
            return
        result = self._run(self._service_argv("start", "tailscaled"), timeout=120)
        if result.returncode != 0 and on_output is not None:
            on_output((result.stderr or result.stdout).strip())

    def _write_auth_key(self, auth_key: str) -> str:
        key = auth_key.strip()
        if not key:
            return ""
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or str(paths.CONFIG_DIR)
        # A name of its own: an administrator sign-in can outlive the page that started it.
        path = os.path.join(runtime_dir, "big-remote-play", f"tailscale-auth-key-{uuid.uuid4().hex}")
        secure_write_text(path, key)
        return path

    def _join(self, argv: Sequence[str], server: str, *, on_auth_url: Callable[[str], None] | None, on_output: Callable[[str], None] | None) -> tuple[CommandResult, str]:
        """Run ``argv``, and once more with the settings of this account when the client asks for them.

        Only on the network this computer is already on: what it shares or
        accepts there is not offered to another ``server``.
        """
        result, auth_url = self._stream(argv, on_auth_url=on_auth_url, on_output=on_output)
        settings = suggested_up_settings(result.stdout, given=argv) if result.returncode != 0 else []
        if settings == [] or not self._uses_control(server):
            return result, auth_url
        if settings is None:
            return CommandResult(result.returncode, "refused an unexpected setting in the suggested command"), auth_url
        return self._stream([*argv, *settings], on_auth_url=on_auth_url, on_output=on_output)

    def _uses_control(self, server: str) -> bool:
        """Whether the client's control server is ``server`` (``""``: Tailscale's own)."""
        from big_remote_play.private_network.tailscale import TailscaleCli, is_tailscale_control

        current = TailscaleCli(self.system_check.tailscale_cmd(), self._run).control_url()
        if not server or is_tailscale_control(server):
            return is_tailscale_control(current)
        return current.rstrip("/").lower() == server.lower()

    def _stream(self, argv: Sequence[str], *, on_auth_url: Callable[[str], None] | None, on_output: Callable[[str], None] | None) -> tuple[CommandResult, str]:
        """Run a command, forwarding each line and the first sign-in URL."""
        if self._sign_in_cancelled:
            return CommandResult(130, "cancelled"), ""
        try:
            process = self._popen(list(argv), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        except (OSError, subprocess.SubprocessError) as error:
            return CommandResult(_exit_code(argv, _NOT_INSTALLED), str(error)), ""
        self._signing_in = process
        if self._sign_in_cancelled:  # cancelled while it was being started
            self.cancel_sign_in()
        collected: list[str] = []
        auth_url = heading = ""
        stream = getattr(process, "stdout", None)
        if stream is not None:
            try:
                for raw in stream:
                    line = raw.rstrip("\n")
                    collected.append(line)
                    if on_output is not None and line.strip():
                        on_output(line.strip())
                    if not auth_url:
                        auth_url = extract_auth_url(line, heading)
                        if auth_url and on_auth_url is not None:
                            on_auth_url(auth_url)
                    heading = line.strip() or heading
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
        return CommandResult(_exit_code(argv, process.wait()), "\n".join(collected)), auth_url

    # ── ZeroTier ───────────────────────────────────────────────────────────

    def _zerotier_cmd(self) -> list[str]:
        command = getattr(self.system_check, "zerotier_cmd", None)
        if callable(command):
            raw_command = command()
            if isinstance(raw_command, (list, tuple)):
                return [str(part) for part in raw_command]
        return ["zerotier-cli"]

    @staticmethod
    def _permission_error(result: CommandResult) -> bool:
        """The Tailscale client failed and says itself that this user may not."""
        said = (_URL_RE.sub("", text.partition(_SERVER_ERROR)[0]).lower() for text in (result.stdout, result.stderr))
        return result.returncode != 0 and any(_TAILSCALE_DENIED_RE.search(text) for text in said)

    @staticmethod
    def _zerotier_denied(result: CommandResult) -> bool:
        """``zerotier-cli`` failed because this user may not read the service's token."""
        return result.returncode != 0 and _ZEROTIER_DENIED_RE.search(_URL_RE.sub("", f"{result.stdout}\n{result.stderr}").lower()) is not None

    def _run_zerotier(self, args: Sequence[str], *, timeout: float = 20, allow_privileged: bool = False) -> tuple[CommandResult, bool]:
        command = [*self._zerotier_cmd(), *args]
        result = self._run(command, timeout=timeout)
        if result.returncode == 0 or not self._zerotier_denied(result):
            return result, False
        if not allow_privileged or command[:2] == ["flatpak", "run"]:
            return result, True
        # As root, only the system's own binary: pkexec would otherwise resolve
        # "zerotier-cli" through this user's PATH (~/.local/bin first).
        system_cli = system_zerotier_cli()
        if system_cli is None:
            return result, True
        privileged = self._run(["pkexec", system_cli, *args], timeout=max(timeout, 45))
        return privileged, privileged.returncode == _NOT_ALLOWED or self._zerotier_denied(privileged)

    def list_zerotier_networks(self, *, allow_privileged: bool = False) -> ZeroTierNetworks:
        result, needs_privilege = self._run_zerotier(["-j", "listnetworks"], timeout=20, allow_privileged=allow_privileged)
        if result.returncode == _NOT_INSTALLED:
            return ZeroTierNetworks(())
        if result.returncode != 0:
            return ZeroTierNetworks((), needs_privilege=needs_privilege, error=(result.stderr or result.stdout).strip())
        try:
            payload = json.loads(result.stdout)
        except (TypeError, ValueError):
            return ZeroTierNetworks((), error="invalid listnetworks JSON")
        if not isinstance(payload, list):
            return ZeroTierNetworks((), error="invalid listnetworks JSON")

        metadata = self._metadata()["zerotier_networks"]
        networks: list[ZeroTierNetwork] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            network_id = str(item.get("nwid") or item.get("id") or "").lower()
            if _ZEROTIER_NETWORK_ID_RE.fullmatch(network_id) is None:
                continue
            raw_addresses = item.get("assignedAddresses")
            addresses = raw_addresses if isinstance(raw_addresses, list) else []
            local = metadata.get(network_id, {}) if isinstance(metadata.get(network_id), dict) else {}
            networks.append(
                ZeroTierNetwork(
                    network_id=network_id,
                    name=str(item.get("name") or ""),
                    status=str(item.get("status") or "UNKNOWN"),
                    assigned_addresses=tuple(str(value) for value in addresses),
                    device=str(item.get("portDeviceName") or ""),
                    network_type=str(item.get("type") or ""),
                    friendly_name=str(local.get("friendly_name") or ""),
                )
            )
        return ZeroTierNetworks(tuple(networks))

    def zerotier_info(self) -> ZeroTierNode:
        """This computer's ZeroTier node address (the "Node ID" admins authorize)."""
        result, needs_privilege = self._run_zerotier(["-j", "info"], timeout=15)
        if result.returncode != 0:
            return ZeroTierNode("", needs_privilege=needs_privilege, error=(result.stderr or result.stdout).strip()[:300])
        try:
            payload = json.loads(result.stdout)
        except (TypeError, ValueError):
            return ZeroTierNode("", error="invalid info JSON")
        if not isinstance(payload, dict):
            return ZeroTierNode("", error="invalid info JSON")
        address = str(payload.get("address") or "").lower()
        if _ZEROTIER_NODE_ID_RE.fullmatch(address) is None:
            return ZeroTierNode("", error="invalid node address")
        return ZeroTierNode(address, online=bool(payload.get("online")), version=str(payload.get("version") or ""))

    def grant_zerotier_user_access(self) -> CommandResult:
        """Let the desktop user run ``zerotier-cli`` without a password.

        ``zerotier-cli`` reads ``~/.zeroTierOneAuthToken`` when the service
        token in /var/lib/zerotier-one is not readable. The service token is
        read once through PolicyKit into this process (a pipe, never argv) and
        written by the user, so root never writes into the home directory and
        cannot be tricked into following a planted symlink.
        """
        result = self._run(["pkexec", "/usr/bin/cat", ZEROTIER_SERVICE_TOKEN], timeout=120)
        token = result.stdout.strip()
        if result.returncode != 0 or _ZEROTIER_LOCAL_TOKEN_RE.fullmatch(token) is None:
            return CommandResult(result.returncode or 1, "", "could not read the ZeroTier service token")
        try:
            _write_private_file(self.zerotier_user_token_file, token)
        except OSError as error:
            return CommandResult(1, "", str(error))
        return CommandResult(0)

    @property
    def zerotier_user_token_file(self) -> Path:
        return Path.home() / ".zeroTierOneAuthToken"

    def join_zerotier_network(self, network_id: str, *, allow_privileged: bool = True) -> CommandResult:
        value = network_id.strip().lower()
        if _ZEROTIER_NETWORK_ID_RE.fullmatch(value) is None:
            return CommandResult(2, "", "invalid network id")
        # -j: on success the service answers with the network object (status,
        # addresses), which is structured and needs no parsing of prose.
        result, _needs_privilege = self._run_zerotier(["-j", "join", value], timeout=45, allow_privileged=allow_privileged)
        return result

    def list_zerotier_peers(self) -> list[dict[str, Any]]:
        """``zerotier-cli -j listpeers``: roles, paths and latencies, no secrets."""
        result, _needs_privilege = self._run_zerotier(["-j", "listpeers"], timeout=15)
        if result.returncode != 0:
            return []
        try:
            payload = json.loads(result.stdout)
        except (TypeError, ValueError):
            return []
        return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []

    def leave_zerotier_network(self, network_id: str, *, allow_privileged: bool = True) -> CommandResult:
        value = network_id.strip().lower()
        if _ZEROTIER_NETWORK_ID_RE.fullmatch(value) is None:
            return CommandResult(2, "", "invalid network id")
        result, _needs_privilege = self._run_zerotier(["leave", value], timeout=45, allow_privileged=allow_privileged)
        if result.returncode == 0:
            self._forget_name("zerotier_networks", value)
        return result
