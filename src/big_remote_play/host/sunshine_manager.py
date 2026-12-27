import base64
import hashlib
import http.client
import json
import logging
import os
import re
import select
import signal
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from big_remote_play import paths
from big_remote_play.host.controllers import tail
from big_remote_play.integration_contracts import SUNSHINE_DEFAULT_BASE_PORT, SUNSHINE_SERVICE_UNITS, sunshine_web_ui_port
from big_remote_play.utils import sunshine_conf
from big_remote_play.utils.flatpak_host import host_config_home, inside_flatpak
from big_remote_play.utils.i18n import _
from big_remote_play.utils.secure_io import secure_write_text

_log = logging.getLogger("big-remoteplay")


class PendingPairing(NamedTuple):
    """A Moonlight client waiting for its PIN (Sunshine ``GET /api/pin``)."""

    pairing_id: str
    name: str
    address: str


class PinResult(NamedTuple):
    """Outcome of send_pin(). ``status`` is the HTTP status (0 = transport/cert
    failure); callers branch on it instead of parsing the localized ``message``.

    ``PIN_CHOOSE`` means several clients are waiting: ``pending`` lists them
    and the caller asks which one to approve. ``PIN_NONE_WAITING`` means no
    client has started pairing yet.
    """

    ok: bool
    status: int
    message: str
    pending: tuple[PendingPairing, ...] = ()


# Sunshine config web server. 127.0.0.1 avoids IPv6 (::1) quirks when Sunshine
# binds 0.0.0.0, and a name would be decided by /etc/hosts. The self-signed
# certificate is checked by its fingerprint (see _trust_fingerprint).
API_HOST = "127.0.0.1"
BASE_PORTS = range(1024 - 5, 65535 - 21 + 1)  # what Sunshine accepts as port: its others are counted from it
# In quotes or not. Sunshine reads hexadecimal digits in pairs and drops an odd one.
_PORT_NUMBER = re.compile(r"(?P<quote>\"?)(?:0x(?P<hex>(?:[0-9A-Fa-f]{2}){1,4})|(?P<decimal>[0-9]{1,9}))(?P=quote)")


def sunshine_executable() -> str | None:
    """The Sunshine executable, also outside a desktop session's PATH."""
    from big_remote_play.utils.dependencies import COMPONENTS, find_executable

    return find_executable(COMPONENTS["sunshine"].executables)


def _cert_fingerprint(cert_der: bytes) -> str:
    """SHA-256 hex of a DER-encoded certificate."""
    return hashlib.sha256(cert_der).hexdigest()


def _process_name(pid: int) -> str:
    """The kernel's short command name for ``pid`` (``""`` if unknown)."""
    try:
        return Path(f"/proc/{int(pid)}/comm").read_text(encoding="utf-8", errors="replace").strip()
    except (OSError, ValueError):
        return ""


def _is_zombie(pid: int) -> bool:
    """True for an exited process its parent has not collected yet."""
    try:
        stat = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return False
    # The state letter follows the parenthesised command name, which may itself contain spaces.
    return stat.rpartition(")")[2].split()[:1] == ["Z"]


def _is_live_sunshine(pid: int) -> bool:
    return _process_name(pid) == "sunshine" and not _is_zombie(pid)


def _own_sunshine_pids() -> list[int]:
    """This user's running Sunshine processes, never those of someone else logged in here.

    ``pgrep`` also lists exited processes nobody collected (zombies), which
    must not block a new start.
    """
    try:
        if inside_flatpak():
            return _sunshine_pids_outside()
        result = subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "sunshine"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return [int(pid) for pid in (result.stdout or "").split() if pid.isdigit() and _is_live_sunshine(int(pid))]


def _sunshine_pids_outside() -> list[int]:
    """The same from inside the Flatpak, whose ``/proc`` shows no program of the computer.

    ``OSError`` or ``SubprocessError`` when the computer did not answer.
    """
    result = subprocess.run(["ps", "-C", "sunshine", "-o", "pid=,uid=,state="], capture_output=True, text=True, timeout=5, check=False)
    if result.stderr or result.returncode not in (0, 1):  # 1 is also the answer for none
        raise subprocess.SubprocessError(f"ps failed: {result.stderr.strip()}")
    rows = [line.split() for line in result.stdout.splitlines()]
    return [int(pid) for pid, uid, state in rows if uid == str(os.getuid()) and state != "Z"]


def _end_sunshine_outside(process: subprocess.Popen | None) -> bool:
    """End Sunshine from inside the Flatpak and wait for its exit.

    ``process`` is the bridge to the one this program started: it passes TERM on
    and exits with it. Without a bridge, and to force the end, Sunshine is
    signaled by its name, since the sandbox knows no PID of the computer.
    """
    steps = [("-TERM", STOP_GRACE_SECONDS), ("-KILL", 5.0)]
    try:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=steps.pop(0)[1])
                return True
            except subprocess.TimeoutExpired:
                pass
        for signum, seconds in steps:
            subprocess.run(["pkill", signum, "-u", str(os.getuid()), "-x", "sunshine"], capture_output=True, timeout=5, check=False)
            deadline = time.monotonic() + seconds
            while _sunshine_pids_outside() or (process is not None and process.poll() is None):
                if time.monotonic() > deadline:
                    break
                time.sleep(0.2)
            else:
                return True
    except (OSError, subprocess.SubprocessError) as error:
        _log.error("Sunshine could not be stopped: %s", error)
    return False


def _stop_sunshine_unit() -> None:
    """Ask systemd to stop a Sunshine it started, which it would start again if it were killed.

    With no such unit, or none running, nothing happens.
    """
    try:
        subprocess.run(["systemctl", "--user", "stop", *SUNSHINE_SERVICE_UNITS], capture_output=True, timeout=STOP_GRACE_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        _log.warning("systemd was not asked to stop Sunshine: %s", error)


def end_sunshine_process(pid: int, grace: float | None = None) -> bool:
    """End one Sunshine and wait for its exit: TERM, then KILL after ``grace``.

    The kernel's handle for the process is taken before its name is checked,
    so a signal never reaches another program that got the same PID.
    """
    try:
        handle = os.pidfd_open(pid)
    except OSError:
        return not _is_live_sunshine(pid)
    try:
        if not _is_live_sunshine(pid):
            return True
        for signum, seconds in ((signal.SIGTERM, STOP_GRACE_SECONDS if grace is None else grace), (signal.SIGKILL, 5.0)):
            signal.pidfd_send_signal(handle, signum)
            if select.select([handle], [], [], seconds)[0]:
                return True
        return False
    except ProcessLookupError:
        return True
    except OSError as error:
        _log.error("Sunshine (PID %d) could not be stopped: %s", pid, error)
        return False
    finally:
        os.close(handle)


# Sunshine restores the default output it switched to its own virtual sink only
# when it exits normally, so it gets time to finish before being killed.
STOP_GRACE_SECONDS = 10.0
# Sunshine validates capture and encoders before opening its local API.  Wait
# long enough to catch delayed probe crashes, but do not block indefinitely on
# a portal screen picker that still needs the user.
STARTUP_PROBE_SECONDS = 10.0
STARTUP_PROBE_INTERVAL = 0.1


# Sunshine's output is kept across starts, up to this size.
LOG_LIMIT = 5 * 1024 * 1024

# Sunshine's own files, with the names it uses when an option is not set.
DATA_FILES = {
    "file_apps": "apps.json",
    "file_state": "sunshine_state.json",
    "log_path": "sunshine.log",
    "pkey": "credentials/cakey.pem",
    "cert": "credentials/cacert.pem",
}
_PEM_CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL)

PIN_CHOOSE = 300
# Seconds Sunshine may take to answer a PIN (it waits for the device's check).
PIN_ANSWER_TIMEOUT = 20.0
PIN_NONE_WAITING = 409
_PAIRING_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_CURRENT_GAME_RE = re.compile(r"<currentgame>\s*(\d{1,10})\s*</currentgame>")


def game_window_screen() -> tuple[bool, str | None]:
    """Whether a Game Window share is live, and the private screen it uses."""
    from big_remote_play.host import window_capture

    state = window_capture.read_state()
    if not window_capture.helper_running(state):
        return False, None
    socket = str((state or {}).get("socket") or "")
    return True, socket or None


def _said_yes(answer: bytes) -> bool:
    """Whether Sunshine did what it was asked; versions that used Boost wrote the ``status`` as text."""
    try:
        status = json.loads(answer).get("status")
    except (ValueError, AttributeError):
        return False
    return status is True or status == "true"


_apps_file_lock = threading.Lock()  # the library and a start of sharing both edit it


class SunshineHost:
    def __init__(self, cdir: Path | None = None):
        self.config_dir = cdir or paths.SUNSHINE_CONFIG_DIR
        self.config_dir.mkdir(parents=True, exist_ok=True)
        # Fingerprint of the certificate that is trusted as Sunshine's.
        self.cert_fp_file = self.config_dir / "sunshine_cert.sha256"
        self.process = None
        self.pid = None
        # Fingerprint of the certificate Sunshine answered the last request with, when it is not trusted.
        self.refused_certificate = ""
        self.refused_is_foreign = False  # and whether this user's Sunshine keeps another one in its folder

    def _config_value(self, key: str, default: str) -> str:
        """An option as Sunshine reads it: it takes the file's bytes as they are, UTF-8 or not."""
        try:
            return sunshine_conf.values(sunshine_conf.read(self.config_dir / "sunshine.conf", errors="surrogateescape")).get(key, default)
        except OSError:
            return default

    @property
    def base_port(self) -> int:
        """The port Sunshine counts its others from; its default when the file has no number it accepts.

        Not ``int()`` alone, which takes the space before a comment: for Sunshine that space spoils the number.
        """
        number = _PORT_NUMBER.fullmatch(self._config_value("port", ""))
        port = 0 if number is None else int(number["hex"], 16) if number["hex"] else int(number["decimal"])
        return port if port in BASE_PORTS else SUNSHINE_DEFAULT_BASE_PORT

    @property
    def api_port(self) -> int:
        return sunshine_web_ui_port(self.base_port)

    @property
    def web_ui_url(self) -> str:
        return f"https://localhost:{self.api_port}"

    def _api_is_reachable(self) -> bool:
        """Whether Sunshine has opened its local configuration endpoint."""
        try:
            with socket.create_connection((API_HOST, self.api_port), timeout=0.25):
                return True
        except OSError:
            return False

    def _wait_for_startup(self) -> int | None:
        """Return an early exit code, or None once ready/still starting."""
        process = self.process  # is_running() in another thread forgets one that exited
        if process is None:
            return 1
        deadline = time.monotonic() + STARTUP_PROBE_SECONDS
        while time.monotonic() < deadline:
            exit_code = process.poll()
            if exit_code is not None:
                return exit_code
            if self._api_is_reachable():
                # Close-to-ready crashes still win over the successful socket
                # probe when both happen in the same iteration.
                return process.poll()
            time.sleep(STARTUP_PROBE_INTERVAL)
        return process.poll()

    @staticmethod
    def sunshine_data_dir() -> Path:
        """Where Sunshine resolves relative paths from its configuration.

        Sunshine uses its own data directory (``$XDG_CONFIG_HOME/sunshine``)
        for relative ``file_apps``, ``file_state`` and similar paths, not the
        directory of the configuration file it was started with: with
        ``file_apps = apps.json`` the apps offered to devices come from
        ``~/.config/sunshine/apps.json``.
        """
        return host_config_home() / "sunshine"

    def data_file(self, option: str) -> Path:
        """The file Sunshine uses for one of :data:`DATA_FILES` or ``credentials_file``."""
        name = self._config_value(option, "")
        if not name and option == "credentials_file":
            return self.data_file("file_state")
        file = Path(name or DATA_FILES[option]).expanduser()
        return file if file.is_absolute() else self.sunshine_data_dir() / file

    def apps_file(self) -> Path:
        """The app library Sunshine really serves."""
        return self.data_file("file_apps")

    def ensure_desktop_app(self) -> bool:
        """Add Desktop without erasing the user's apps, environment or path."""

        def add(apps: list) -> bool:
            if any(isinstance(app, dict) and app.get("name") == "Desktop" for app in apps):
                return False
            apps.append({"name": "Desktop", "cmd": ""})
            return True

        return self.edit_apps_file(add)

    def read_apps_file(self) -> list[dict] | None:
        """The apps in the library file; ``None`` when it cannot be read as one."""
        app_file = self.apps_file()
        try:
            data = json.loads(app_file.read_text(encoding="utf-8")) if app_file.exists() else {"apps": []}
        except (OSError, ValueError):
            return None
        apps = data.get("apps") if isinstance(data, dict) else None
        return [app for app in apps if isinstance(app, dict)] if isinstance(apps, list) else None

    def edit_apps_file(self, change: Callable[[list], bool]) -> bool:
        """Apply ``change`` to the library's app list and save it atomically.

        ``change`` edits the list in place and says whether anything changed.
        The environment, every other app and every other key are kept; a file
        that is not a valid library is never replaced.
        """
        app_file = self.apps_file()
        with _apps_file_lock:
            try:
                data = json.loads(app_file.read_text(encoding="utf-8")) if app_file.exists() else {"env": {}, "apps": []}
                if not isinstance(data, dict) or not isinstance(data.get("apps"), list):
                    return False
                if change(data["apps"]):
                    secure_write_text(str(app_file), json.dumps(data, indent=2), durable=True)
                return True
            except (OSError, ValueError):
                return False

    def start(self, *, wayland_display: str | None = None, **kwargs):
        """Start Sunshine; ``wayland_display`` makes it see only that compositor.

        Game Window passes its private screen here: Sunshine then has no
        connection to the desktop's compositor at all.
        """
        if self.is_running():
            # A server already running sees the desktop: never report it as
            # the private Game Window server.
            if wayland_display:
                return False, _("Sunshine is already running.")
            return True, _("Sunshine is already running.")
        if not wayland_display:
            # A start without a screen during a Game Window share (a restart, a
            # password reset, the service dialog) would bring Sunshine up on
            # the desktop with KWin capture still configured: the private
            # desktop on the stream, labelled Game Window.
            live, private = game_window_screen()
            if live:
                if not private:
                    return False, _("Game Window is sharing, but its private screen was not found. Stop sharing, then start again.")
                wayland_display = private

        sc = sunshine_executable()
        if not sc:
            return False, _("Sunshine executable not found")
        _stop_sunshine_unit()  # one that waits to start would take the port later
        if self._api_is_reachable():
            # No Sunshine of this user runs, so what answers is another program or another person's Sunshine.
            return False, _("Another program on this computer already uses port {port}, which Sunshine needs. Close it, then start sharing again.").format(port=self.api_port)
        try:
            config_file = self.config_dir / "sunshine.conf"
            # Prepare environment
            env = os.environ.copy()
            # vkBasalt is a game post-processing layer.  A session-wide
            # ENABLE_VKBASALT=1 also injects it into Sunshine's Vulkan encoder
            # probe and can crash the server.  This copy is server-only: games
            # launched by Big Remote Play retain the user's original setting.
            env["ENABLE_VKBASALT"] = "0"
            if "DISPLAY" not in env:
                env["DISPLAY"] = ":0"

            if "XAUTHORITY" not in env:
                home = os.path.expanduser("~")
                xauth = os.path.join(home, ".Xauthority")
                if os.path.exists(xauth):
                    env["XAUTHORITY"] = xauth

            if "XDG_RUNTIME_DIR" not in env:
                uid = os.getuid()
                runtime_dir = f"/run/user/{uid}"
                if os.path.exists(runtime_dir):
                    env["XDG_RUNTIME_DIR"] = runtime_dir

            # Pass WAYLAND_DISPLAY if exists
            if "WAYLAND_DISPLAY" in os.environ:
                env["WAYLAND_DISPLAY"] = os.environ["WAYLAND_DISPLAY"]
            if wayland_display:
                env["WAYLAND_DISPLAY"] = wayland_display
                env.pop("WAYLAND_SOCKET", None)

            cmd = [sc, str(config_file)]

            # Start process redirecting logs to file
            log_path = self.config_dir / "sunshine.log"
            if log_path.exists() and log_path.stat().st_size > LOG_LIMIT:
                log_path.unlink()  # a new file, not a shorter one, tells its readers to start again
            self.log_file = open(log_path, "a", encoding="utf-8")  # noqa: SIM115 - Sunshine writes to it for as long as it runs

            process = self.process = subprocess.Popen(
                cmd,
                text=True,
                stdout=self.log_file,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=str(self.config_dir),  # Force CWD for local configs
                start_new_session=True,  # Create new group ID
            )

            self.pid = process.pid
            if wayland_display:
                from big_remote_play.host.window_capture import record_private_sunshine

                record_private_sunshine(process.pid, wayland_display)

            # Encoder/capture validation may fail a few seconds after exec.
            # Prefer API readiness, otherwise keep watching for a bounded time.
            exit_code = self._wait_for_startup()
            if exit_code is not None:
                self.log_file.flush()
                # Try to read the error from the log
                last_lines = tail(log_path).splitlines()[-10:]
                error_detail = next((line.strip() for line in last_lines if "error while loading shared libraries" in line or "symbol lookup error" in line), "")

                self.log_file.write(_("Sunshine failed to start (exit code {code}).\n").format(code=exit_code))
                if error_detail:
                    _log.error("Sunshine failed to start: %s", error_detail)
                else:
                    _log.error("Sunshine failed to start (Exit code %s). Check logs.", exit_code)

                self.log_file.close()
                del self.log_file
                self.process = None
                self.pid = None
                return False, error_detail if error_detail else _("Exit code {code}").format(code=exit_code)

            if not inside_flatpak():  # there it is the PID of the bridge to the computer
                (self.config_dir / "sunshine.pid").write_text(str(process.pid), encoding="utf-8")
            _log.info("Sunshine started (PID: %s)", process.pid)
            return True, None

        except Exception as e:  # noqa: BLE001 - told to the person as the reason sharing did not start
            _log.error("Error starting Sunshine: %s", e)
            return False, str(e)  # Return tuple (success, error_message)

    def stop(self) -> bool:
        """Stop this user's Sunshine and wait until it has exited; False when it did not.

        The server this object started comes first, then the one of the PID
        file. Only when neither exists is a Sunshine looked for by its name.
        """
        _stop_sunshine_unit()
        pids = self._running_pids()
        if not pids and not inside_flatpak():  # there an empty answer can also be no answer
            _log.info("Sunshine is not running")
            return True
        process = self.process
        if inside_flatpak():
            stopped = _end_sunshine_outside(process)
        elif process is not None:
            stopped = self._stop_child(process)
        else:
            ended = [end_sunshine_process(pid) for pid in pids]
            stopped = all(ended)
        if not stopped:
            return False
        if hasattr(self, "log_file"):
            self.log_file.close()
            del self.log_file
        (self.config_dir / "sunshine.pid").unlink(missing_ok=True)
        self.process = None
        self.pid = None
        return True

    @staticmethod
    def _stop_child(process: subprocess.Popen) -> bool:
        """End the server this object started, with its whole process group, and collect it."""
        for signum, seconds in ((signal.SIGTERM, STOP_GRACE_SECONDS), (signal.SIGKILL, 5.0)):
            try:
                os.killpg(process.pid, signum)  # start_new_session made it the group's leader
                process.wait(timeout=seconds)
                return True
            except ProcessLookupError:
                return process.poll() is not None
            except subprocess.TimeoutExpired:
                continue
            except OSError as error:
                _log.error("Sunshine could not be stopped: %s", error)
                return False
        return False

    def restart(self) -> tuple[bool, str | None]:
        """Stop then start the server; returns start()'s (ok, error) result."""
        if not self.stop():
            return False, _("{name} could not be stopped.").format(name="Sunshine")
        return self.start()

    def is_running(self) -> bool:
        """Whether a Sunshine of this user is running."""
        return bool(self._running_pids())

    def _running_pids(self) -> list[int]:
        """The Sunshine this object started, else the one of the PID file, else this user's others."""
        process = self.process
        if process is not None:
            if process.poll() is None:
                return [process.pid]
            # It exited: the kernel may give its PID to another program.
            self.process = None
            self.pid = None
        pid_file = self.config_dir / "sunshine.pid"
        try:
            pid = int(pid_file.read_text(encoding="utf-8"))
            os.kill(pid, 0)  # refused for another user's process, which can have the same name
            if _is_live_sunshine(pid):
                return [pid]
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            _log.info("The Sunshine of the last start has exited")
        pid_file.unlink(missing_ok=True)
        return _own_sunshine_pids()

    def configure(self, settings: dict) -> bool:
        """Set these options in ``sunshine.conf`` (``None`` removes one); every other line stays.

        False when the file could not be written. An ``OSError`` with words for
        the person when the existing file cannot be read: it is left as it is.
        """
        config_file = self.config_dir / "sunshine.conf"
        with sunshine_conf.lock:
            try:
                current = sunshine_conf.values(sunshine_conf.read(config_file))
            except OSError as error:
                _log.error("Error reading Sunshine's configuration: %s", error)
                raise OSError(_("Sunshine's settings file could not be read, so it was left as it is. Check its permissions or contents.")) from error
            try:
                # Options emitted by older Big Remote Play versions, ignored by Sunshine.
                changes: dict[str, str | None] = dict.fromkeys(
                    ("platform", "wayland.display", "fps", "bitrate", "videocodec", "webserver", "enable_api_endpoints", "audio", "log_level", "min_bitrate", "apps_file", "channels")
                )
                changes.update((key, None if value is None else str(value)) for key, value in settings.items() if key != "brp_stream_display")
                if "brp_stream_display" in settings:
                    # Our prep command replaces only our own entry.
                    from big_remote_play.host.stream_display import merge_prep_commands

                    changes["global_prep_cmd"] = merge_prep_commands(current.get("global_prep_cmd"), settings["brp_stream_display"])
                # Sunshine's documented key is file_apps; leave an explicit path intact.
                changes.setdefault("file_apps", current.get("file_apps", current.get("apps_file", "apps.json")))
                sunshine_conf.update(config_file, changes)
                return True
            except OSError as e:
                _log.error("Error configuring Sunshine: %s", e)
                return False

    def _own_certificate_fingerprint(self) -> str:
        """Of the certificate this user's Sunshine keeps in its own file; ``""`` when it cannot be read."""
        try:
            certificate = _PEM_CERTIFICATE.search(self.data_file("cert").read_text(encoding="ascii"))
            return _cert_fingerprint(ssl.PEM_cert_to_DER_cert(certificate.group())) if certificate else ""
        except (OSError, ValueError):
            return ""

    def _trust_fingerprint(self, fingerprint: str) -> bool:
        """Whether the certificate Sunshine answered with is the one of this user's Sunshine.

        It is when it is pinned already (0600 file) or equals the one in
        Sunshine's own file, which is then pinned: a reinstalled Sunshine makes
        a new one. Only without that file is the first certificate seen
        trusted. Anything else may be another program on Sunshine's port and
        is refused until the person trusts it (:meth:`trust_certificate`).
        """
        try:
            pinned = self.cert_fp_file.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            pinned = ""
        except (OSError, ValueError) as exc:
            _log.error("The trusted Sunshine certificate cannot be read: %s", exc)
            self.refused_certificate, self.refused_is_foreign = fingerprint, False
            return False
        trusted = pinned == fingerprint
        if not trusted:
            own = self._own_certificate_fingerprint()
            trusted = (own == fingerprint if own else not pinned) and self.trust_certificate(fingerprint)
            self.refused_is_foreign = own not in ("", fingerprint)
        if trusted:
            self.refused_certificate = ""
        elif self.refused_certificate != fingerprint:
            _log.warning("Sunshine answered with a certificate that is not trusted; nothing was sent to it.")
            self.refused_certificate = fingerprint
        return trusted

    def trust_certificate(self, fingerprint: str) -> bool:
        """Remember this certificate as Sunshine's; False when it could not be saved."""
        try:
            secure_write_text(str(self.cert_fp_file), fingerprint)
        except OSError as exc:
            _log.error("The trusted Sunshine certificate cannot be saved: %s", exc)
            return False
        if self.refused_certificate == fingerprint:
            self.refused_certificate = ""
        return True

    def _connect(self, timeout: float) -> http.client.HTTPSConnection | None:
        """A connection to Sunshine's API with its certificate checked, or ``None``; nothing was sent yet."""
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        # Self-signed cert: skip CA validation; we verify by pinned fingerprint.
        ctx.verify_mode = ssl.CERT_NONE
        # Some Sunshine builds negotiate legacy TLS renegotiation.
        ctx.options |= 0x4  # ssl.OP_LEGACY_SERVER_CONNECT, which Python names from 3.12 on
        conn = http.client.HTTPSConnection(API_HOST, self.api_port, context=ctx, timeout=timeout)
        try:
            conn.connect()
            cert_der = conn.sock.getpeercert(binary_form=True)
            if cert_der and self._trust_fingerprint(_cert_fingerprint(cert_der)):
                return conn
        except OSError as exc:
            _log.error("Sunshine API request failed: %s", exc)
            self.refused_certificate = ""  # the program that showed it may be gone
        conn.close()
        return None

    def certificate_refused(self) -> bool:
        """Ask Sunshine for its certificate only, no request: whether it is one nobody trusted (worker thread)."""
        conn = self._connect(5.0)
        if conn is None:
            return bool(self.refused_certificate)
        conn.close()
        return False

    def _api_request(self, method: str, path: str, payload: dict | None = None, auth: tuple[str, str] | None = None, timeout: float = 5.0) -> tuple[int, bytes]:
        """Calls the Sunshine config API over TLS, once its certificate is trusted.

        Returns (status_code, body_bytes). status 0 means the connection failed
        or the certificate was refused (:attr:`refused_certificate`).
        """
        conn = self._connect(timeout)
        if conn is None:
            return 0, b""
        try:
            headers = {"Content-Type": "application/json"}
            if auth:
                username, password = auth
                token = base64.b64encode(f"{username}:{password}".encode()).decode()
                headers["Authorization"] = f"Basic {token}"

            body = json.dumps(payload).encode("utf-8") if payload is not None else None
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, response.read()
        except (OSError, http.client.HTTPException) as exc:
            _log.error("Sunshine API request failed: %s", exc)
            return 0, b""
        finally:
            conn.close()

    def pending_pairings(self, auth: tuple[str, str] | None = None) -> tuple[list[PendingPairing] | None, int]:
        """Clients waiting for a PIN, or ``None`` when Sunshine predates the list.

        Current Sunshine answers ``GET /api/pin`` with ``[{id, name, address}]``
        and requires the chosen ``id`` as ``pairing_id`` when the PIN is sent.
        """
        status, data = self._api_request("GET", "/api/pin", None, auth)
        if status != 200:
            return None, status
        try:
            payload = json.loads(data)
        except (ValueError, TypeError):
            return None, status
        items = payload.get("pairings", payload.get("pending")) if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return None, status
        pending = [
            PendingPairing(str(item.get("id")), str(item.get("name") or ""), str(item.get("address") or ""))
            for item in items
            if isinstance(item, dict) and _PAIRING_ID_RE.fullmatch(str(item.get("id") or ""))
        ]
        return pending, status

    def cancel_pairing(self, pairing_id: str, auth: tuple[str, str] | None = None) -> bool:
        """Drop one waiting pairing (DELETE /api/pin), as Sunshine's web panel does."""
        if not _PAIRING_ID_RE.fullmatch(pairing_id or ""):
            return False
        status, data = self._api_request("DELETE", "/api/pin", {"pairing_id": pairing_id}, auth)
        return status == 200 and _said_yes(data)

    def discard_abandoned_pairings(self, auth: tuple[str, str] | None = None, *, ss: Callable[[list[str]], str] | None = None) -> int:
        """Cancel waiting pairings whose device is no longer waiting.

        Sunshine keeps a pairing request that the device abandoned (it was
        cancelled, the network dropped, a firewall cut it) until it restarts.
        Meanwhile the same Moonlight is refused with "A pairing session with
        this uniqueid already exists" and a PIN goes to the dead request. A
        device that is really waiting keeps its connection to the HTTP port
        open, so only requests without one are cancelled; if the connections
        cannot be read, nothing is.
        """
        from big_remote_play.host.sunshine_sessions import _ss, established_peers
        from big_remote_play.utils.connection_health import valid_address

        pending, status = self.pending_pairings(auth)
        if not pending or status != 200:
            return 0
        port = self.base_port
        output = (ss or _ss)(["ss", "-tan"])
        if not output.strip():
            return 0
        waiting = established_peers(output, port)
        by_address: dict[str, list[PendingPairing]] = {}
        for item in pending:
            address = valid_address(item.address.split("%", 1)[0].removeprefix("::ffff:")) or item.address
            by_address.setdefault(address, []).append(item)
        cancelled = 0
        for address, items in by_address.items():
            # Sunshine lists requests oldest first; more requests than open
            # connections from one address means the oldest were abandoned.
            for item in items[: max(0, len(items) - waiting[address])]:
                if self.cancel_pairing(item.pairing_id, auth):
                    cancelled += 1
        if cancelled:
            _log.info("Cancelled %d abandoned pairing request(s).", cancelled)
        return cancelled

    def send_pin(self, pin: str, name: str | None = None, auth: tuple[str, str] | None = None, pairing_id: str | None = None) -> PinResult:
        """Sends a pairing PIN to Sunshine (POST /api/pin).

        Returns a PinResult; ``status`` is the HTTP status so callers can branch
        (401 = bad credentials, 307 = no admin user yet) without reading prose.
        With current Sunshine the PIN belongs to one pending request: it is
        matched automatically when only one client is waiting.
        """
        payload: dict[str, str] = {"pin": pin}
        if pairing_id is None:
            pending, status = self.pending_pairings(auth)
            if status in (0, 401, 307):
                return self._pin_failure(status)
            if pending is not None:
                if not pending:
                    return PinResult(False, PIN_NONE_WAITING, _("No computer is waiting to pair. Choose this computer under Connect on the other PC, then enter the code it shows."))
                if len(pending) > 1:
                    return PinResult(False, PIN_CHOOSE, _("Several computers are waiting to pair."), tuple(pending))
                pairing_id = pending[0].pairing_id
                name = name or pending[0].name
        if pairing_id is not None:
            if not _PAIRING_ID_RE.fullmatch(pairing_id):
                return PinResult(False, 400, _("Sunshine rejected the PIN"))
            payload["pairing_id"] = pairing_id
            # The current API requires a device name of 1–128 bytes.
            payload["name"] = (name or "Big Remote Play").encode("utf-8")[:128].decode("utf-8", "ignore") or "Big Remote Play"
        elif name:
            payload["name"] = name

        # Sunshine answers only after the device checked the PIN: measured with
        # Sunshine 2026.914, a wrong PIN is refused after about 10 seconds.
        status, data = self._api_request("POST", "/api/pin", payload, auth, timeout=PIN_ANSWER_TIMEOUT)
        if status == 200:
            if _said_yes(data):
                return PinResult(True, 200, _("PIN sent successfully"))
            return PinResult(False, 200, _("The PIN did not match. On the other computer, start pairing again and type the new PIN here."))
        return self._pin_failure(status)

    @staticmethod
    def _pin_failure(status: int) -> PinResult:
        if status == 0:
            return PinResult(False, 0, _("Connection error: Sunshine is unreachable or its certificate does not match"))
        if status == 401:
            return PinResult(False, 401, _("Authentication Failed. Configure a user in Sunshine."))
        # 307 means no admin user exists yet; the caller offers to create one.
        return PinResult(False, status, _("API error: {status}").format(status=status))

    def set_credentials(self, new_username: str, new_password: str, current: tuple[str, str] | None = None) -> tuple[bool, str]:
        """Sets or changes the Sunshine admin credentials (POST /api/password).

        First-run create: leave current empty. Password change: pass the existing
        (username, password) as current; Sunshine requires it to authorize and
        authenticate the change.
        """
        current_user, current_password = current if current else ("", "")
        payload = {
            "currentUsername": current_user,
            "currentPassword": current_password,
            "newUsername": new_username,
            "newPassword": new_password,
            "confirmNewPassword": new_password,
        }
        # When current credentials exist, authenticate the request with them.
        auth = current if current else None
        status, data = self._api_request("POST", "/api/password", payload, auth)
        if status == 0:
            return False, _("Connection error: Sunshine is unreachable or its certificate does not match")
        if status == 401:
            return False, _("Authentication Failed. Check the current password.")
        if status == 200:
            return (True, _("Credentials updated successfully")) if _said_yes(data) else (False, _("Sunshine rejected the credentials"))
        return False, _("API error: {status}").format(status=status)

    def create_user(self, username: str, password: str) -> tuple[bool, str]:
        """Creates the Sunshine admin user (first-run, no existing credentials)."""
        return self.set_credentials(username, password)

    def reset_credentials(self, new_username: str, new_password: str) -> tuple[bool, str]:
        """Resets admin credentials WITHOUT the current password (`sunshine --creds`).

        For a lost/forgotten password: this writes Sunshine's credentials file
        directly via the CLI, bypassing the API auth. Restart Sunshine afterwards
        for a running instance to pick up the new credentials.
        """
        if not new_username or not new_password:
            return False, _("Username and password cannot be empty.")
        sc = sunshine_executable()
        if not sc:
            return False, _("Sunshine executable not found")
        env = os.environ.copy()
        try:
            # argv array, no shell; credentials are not logged.
            res = subprocess.run([sc, "--creds", new_username, new_password], check=False, capture_output=True, text=True, env=env, timeout=15)
        except subprocess.TimeoutExpired:
            # Never the exception's own text: it holds the command, password included.
            return False, _("Reset failed: {error}").format(error=_("Sunshine did not answer in time."))
        except OSError as error:
            return False, _("Reset error: {error}").format(error=error.strerror)
        if res.returncode == 0:
            return True, _("Credentials reset successfully")
        detail = (res.stderr or res.stdout or "").strip()
        return False, _("Reset failed: {error}").format(error=detail[:200]) if detail else _("Reset failed")

    def list_clients(self, auth: tuple[str, str] | None = None) -> list[dict[str, object]] | None:
        """Lists paired devices (GET /api/clients/list); None when Sunshine did not give the list.

        Each entry exposes name, uuid and enabled. Note: these are paired
        clients, not live stream sessions (Sunshine exposes no session API).
        """
        status, data = self._api_request("GET", "/api/clients/list", auth=auth)
        if status != 200:
            return None
        try:
            clients = json.loads(data).get("named_certs")
        except (AttributeError, ValueError):
            return None
        if clients == "":  # an empty list, as Sunshine wrote it with Boost
            return []
        return [client for client in clients if isinstance(client, dict)] if isinstance(clients, list) else None

    def unpair_client(self, uuid: str, auth: tuple[str, str] | None = None) -> bool:
        """Removes a single paired device (POST /api/clients/unpair)."""
        if not uuid:
            return False
        status, _data = self._api_request("POST", "/api/clients/unpair", {"uuid": uuid}, auth)
        return status == 200

    def unpair_all_clients(self, auth: tuple[str, str] | None = None) -> bool:
        """Removes all paired devices (POST /api/clients/unpair-all)."""
        status, _data = self._api_request("POST", "/api/clients/unpair-all", {}, auth)
        return status == 200

    def set_client_enabled(self, uuid: str, enabled: bool, auth: tuple[str, str] | None = None) -> bool:
        """Enables or disables a paired device (POST /api/clients/update)."""
        if not uuid:
            return False
        status, _data = self._api_request("POST", "/api/clients/update", {"uuid": uuid, "enabled": enabled}, auth)
        return status == 200

    def get_logs(self, auth: tuple[str, str] | None = None) -> str:
        """Fetches the Sunshine log (GET /api/logs, text/plain)."""
        status, data = self._api_request("GET", "/api/logs", auth=auth)
        if status != 200 or not data:
            return ""
        return data.decode("utf-8", errors="replace")

    def close_app(self, auth: tuple[str, str] | None = None) -> bool:
        """Closes the currently streaming app (POST /api/apps/close).

        Sunshine then ends the stream of every device; it offers no way to
        end only one.
        """
        status, _data = self._api_request("POST", "/api/apps/close", {}, auth)
        return status == 200

    def running_app_id(self, timeout: float = 2.0) -> int | None:
        """The app Sunshine streams now (0 = none), or ``None`` when unknown.

        Read from ``/serverinfo`` on the GameStream HTTP port, the value
        Moonlight checks: it refuses to pair while it is not 0 ("The computer
        is currently in a game"), even when nobody is connected any more.
        """
        port = self.base_port
        conn = http.client.HTTPConnection(API_HOST, port, timeout=timeout)
        try:
            conn.request("GET", "/serverinfo", headers={"User-Agent": "BigRemotePlay"})
            response = conn.getresponse()
            body = response.read(64 * 1024).decode("utf-8", errors="replace")
        except (OSError, http.client.HTTPException):
            return None
        finally:
            conn.close()
        match = _CURRENT_GAME_RE.search(body)
        return int(match.group(1)) if response.status == 200 and match else None

    def apps_with_status(self, auth: tuple[str, str] | None = None) -> tuple[int, list[dict] | None]:
        """GET /api/apps with its HTTP status (0: no answer); ``None`` if unusable."""
        status, data = self._api_request("GET", "/api/apps", auth=auth)
        if status != 200:
            return status, None
        try:
            obj = json.loads(data)
        except ValueError:
            return status, None
        apps = obj.get("apps") if isinstance(obj, dict) else None
        return status, [app for app in apps if isinstance(app, dict)] if isinstance(apps, list) else None

    def add_app(self, entry: dict, auth: tuple[str, str] | None = None) -> bool:
        """Adds or replaces a Sunshine app (POST /api/apps).

        entry must follow the Sunshine app schema (name, cmd, image-path,
        detached, prep-cmd, ...). index defaults to -1 (append); a real index
        replaces that slot. Apps are re-sorted by name server-side.
        """
        payload = dict(entry)
        payload.setdefault("index", -1)
        status, _data = self._api_request("POST", "/api/apps", payload, auth)
        return status == 200

    def delete_app(self, index: int, auth: tuple[str, str] | None = None) -> bool:
        """Removes a Sunshine app by index (DELETE /api/apps/{index})."""
        if index is None or index < 0:
            return False
        status, _data = self._api_request("DELETE", f"/api/apps/{index}", auth=auth)
        return status == 200

    def get_config(self, auth: tuple[str, str] | None = None) -> dict:
        """Fetches the canonical Sunshine config incl. defaults (GET /api/config).

        The response also carries status/platform/version metadata keys.
        """
        status, data = self._api_request("GET", "/api/config", auth=auth)
        if status != 200 or not data:
            return {}
        try:
            obj = json.loads(data)
        except ValueError:
            return {}
        return obj if isinstance(obj, dict) else {}

    def save_config(self, settings: dict, auth: tuple[str, str] | None = None) -> bool:
        """Updates Sunshine config while it runs (POST /api/config).

        Server skips null/empty values. Use only when Sunshine is up; the
        pre-start path stays in configure() (file write).
        """
        status, _data = self._api_request("POST", "/api/config", dict(settings), auth)
        return status == 200

    def restart_via_api(self, auth: tuple[str, str] | None = None) -> bool:
        """Restarts Sunshine through the API (POST /api/restart).

        The process restarts and the connection commonly drops mid-request, so
        a transport failure (status 0) is treated as a likely success here.
        """
        status, _data = self._api_request("POST", "/api/restart", {}, auth)
        return status in (200, 0)
