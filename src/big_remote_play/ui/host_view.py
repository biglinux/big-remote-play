import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

_log = logging.getLogger("big-remoteplay")

import json
import os
import random
import shlex
import socket
import string
import subprocess
import threading
import time
from pathlib import Path

from big_remote_play import paths
from big_remote_play.host import touch_control
from big_remote_play.host.sunshine_manager import PIN_CHOOSE, PIN_NONE_WAITING
from big_remote_play.integration_contracts import BRP_DISCOVERY_CODE_LENGTH
from big_remote_play.utils import auto_quality
from big_remote_play.utils.config import Config
from big_remote_play.utils.game_detector import GameDetector
from big_remote_play.utils.i18n import _, ngettext, pgettext
from big_remote_play.utils.icons import create_icon_widget, set_icon
from big_remote_play.utils.sunshine_credentials import DEFAULT_SUNSHINE_USER, SAVED, SAVED_LOCAL, SunshineCredentials
from big_remote_play.utils.uri import open_path, open_uri

if TYPE_CHECKING:
    from big_remote_play.host.health_checks import Facts
from .components import action_row, boxed_rows, content_dialog, intro, name_icon_button, physical_size, preferences_dialog, set_row_icon
from .connection_cards import DeviceConnectionCard, SessionKey, update_device_cards

# Source row order. Saved as the key, so a new source never shifts old choices.
# Full Desktop and Game Window share what is open; the others start something.
_SOURCE_KEYS = ("desktop", "game_window", "steam", "lutris", "custom")
# Versions before Game Window saved only the row position.
_LEGACY_SOURCE_BY_INDEX = {0: "desktop", 1: "steam", 2: "lutris", 3: "custom"}
_LAUNCH_PLATFORMS = {"steam": "Steam", "lutris": "Lutris"}
# Choices shown in Share as sunshine.conf has them, over what config.json saved.
_READ_FROM_SUNSHINE = ("address_family", "origin_web_ui_allowed", "hevc_mode", "av1_mode", "fec_percentage", "nvenc_preset", "max_bitrate")
# One symbolic icon per source, recoloured with the theme like every row icon.
_SOURCE_ICONS = {
    "desktop": "brp-view-fullscreen-symbolic",
    "game_window": "brp-window-symbolic",
    "steam": "brp-steam-symbolic",
    "lutris": "brp-lutris-symbolic",
    "custom": "brp-application-symbolic",
}
# The list follows games opening and closing while it is on screen.
_GAME_WINDOW_REFRESH_SECONDS = 8
# A closed Game Window game is started again at most this often (launchers can be slow).
_GAME_REOPEN_SECONDS = 45.0


def _parse_xrandr_monitor_names(output: str) -> list[str]:
    names: list[str] = []
    for line in output.splitlines()[1:]:
        parts = line.split()
        if parts:
            names.append(parts[-1])
    return names


def _unlisted_connectors(connected: list[str], listed: list[str], kms_names: dict[str, str]) -> list[str]:
    """Kernel connectors that are not a screen already listed under its X11 name."""
    known = set(listed) | {kms_names[name] for name in listed if name in kms_names}
    return [name for name in dict.fromkeys(connected) if name not in known]


def _split_launch_command(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return []


def _low_bandwidth_label(kbps: int) -> str:
    """The badge drawn on Desktop Low's picture in Moonlight."""
    from big_remote_play.ui.game_library_dialog import bitrate_text

    # TRANSLATORS: drawn on Desktop Low's picture; {rate} is like "3 Mbit/s".
    return _("Low bandwidth · {rate}").format(rate=bitrate_text(kbps)) if kbps else _("Low bandwidth")


def _monitor_choice_label(number: int, name: str, connector: str) -> str:
    """Give identical displays a visible identity shared with the overlay."""
    return f"{number:02d} · {name} · {connector}"


def connection_information(endpoints) -> str:
    """What to send to the other person: this computer and how to reach it."""
    lines = []
    for provider, device in endpoints:
        # TRANSLATORS: one line of the text copied for the other person; {provider} is Tailscale, ZeroTier or Headscale.
        lines.append(_("{name} on {provider}: {address}").format(name=device.name or socket.gethostname(), provider=provider.display_name, address=device.dns_name or device.best_address))
    return "\n".join(lines)


def internet_access_rows(endpoints, *, toast=None) -> list[Gtk.Widget]:
    """Share → Overview: the facts that matter first, the addresses one click away."""
    from .network_common import copy_row, copy_to_clipboard

    endpoints = list(endpoints)
    if not endpoints:
        return []
    provider, device = endpoints[0]
    rows: list[Gtk.Widget] = []
    for title, value, icon in (
        (_("Secure connection"), " · ".join(dict.fromkeys(item.display_name for item, _device in endpoints)), "brp-network-private-symbolic"),
        (_("This computer"), device.name or socket.gethostname(), "brp-computer-symbolic"),
        # TRANSLATORS: state of this computer over the secure connection: other devices can connect now.
        (_("Status"), _("Ready"), "brp-emblem-ok-symbolic"),
    ):
        row = Adw.ActionRow(use_markup=False, title=title, subtitle=value)
        row.set_subtitle_lines(0)
        set_row_icon(row, icon)
        rows.append(row)
    # In sight, or people type the Headscale server's internet name in
    # Moonlight, which cannot connect to it.
    if device.best_address:
        moonlight = copy_row(_("Address for Moonlight"), device.best_address, icon="brp-network-private-symbolic", toast=toast)
        moonlight.set_subtitle(
            # TRANSLATORS: {address} is this computer's private address (100.64.0.1); {provider} is Tailscale, Headscale or ZeroTier.
            _("{address} — on devices connected to {provider}. A server's internet address does not work in Moonlight.").format(address=device.best_address, provider=provider.display_name)
        )
        moonlight.set_subtitle_lines(0)
        rows.append(moonlight)
    text = connection_information(endpoints)
    copy = Adw.ButtonRow(title=_("Copy connection information"))
    copy.update_property([Gtk.AccessibleProperty.DESCRIPTION], [_("Copies this computer's name and private address, to send to the other person")])
    copy.connect("activated", lambda row: copy_to_clipboard(row, text, toast))
    rows.append(copy)
    details = Adw.ExpanderRow(title=_("Connection details"), subtitle=_("Private addresses, for someone helping you"), use_markup=False)
    set_row_icon(details, "brp-dialog-information-symbolic")
    for item, peer in endpoints:
        address = peer.best_address
        if peer.dns_name and peer.dns_name != address:
            details.add_row(copy_row(item.display_name, peer.dns_name, icon="brp-network-private-symbolic", toast=toast))
            details.add_row(copy_row(_("Private address"), address, toast=toast))
        else:
            details.add_row(copy_row(item.display_name, address, icon="brp-network-private-symbolic", toast=toast))
    rows.append(details)
    return rows


CONTROLLER_GRACE_SECONDS = 20


def controller_connection_text(report, now=None) -> tuple[str, str] | None:
    """Title and explanation for the other computer's controllers, or ``None``.

    Read from Sunshine's log: a controller it created, one it could not
    create, or none sent at all some time after the connection began."""
    if report is None:
        return None
    if report.disabled:
        return (
            _("Controllers are turned off"),
            _("Sunshine's settings do not accept controllers from the other computer. Turn on “Enable Gamepad Input” in Share → Preferences → Advanced server settings."),
        )
    connection = report.connection
    if connection is None:
        return None
    if connection.failed:
        return (
            _("Sunshine could not create the controller"),
            _("The other computer's controller reached Sunshine, but it could not create one here. Restart this computer once after installing or updating Sunshine, then connect again."),
        )
    if connection.arrived:
        return (
            _("The other computer's controller is here"),
            _("It reached this computer as {controllers}.").format(controllers=", ".join(connection.arrived)),
        )
    if connection.connected_at is None:
        return None
    import datetime as _dt

    now = now or _dt.datetime.now().astimezone()
    if (now - connection.connected_at).total_seconds() < CONTROLLER_GRACE_SECONDS:
        return None
    return (
        _("No controller has arrived from the other computer"),
        _("Connect the controller to the other computer before starting, and keep Moonlight's window in front: Moonlight only sends controllers it recognises, and only while its window is active."),
    )


class HostView(Gtk.Box):
    def __init__(self):
        from .network_common import Worker

        self.loading_settings = True
        self._closed = False
        self._fetching_global_ips = False
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.config = Config()
        self.is_hosting = False
        # "starting"/"stopping" while this window's start or stop worker runs.
        self.sharing_transition: str | None = None
        # The window's sidebar shows whether Share is running.
        self._state_listeners: list[Callable[[], None]] = []
        # Check this computer: rows still needing something done, and the
        # pending scheduled check (GLib source id).
        self.support_attention: tuple = ()
        self._support_check_id: int | None = None
        self._support_checked_hosting: bool | None = None
        self._attention_listeners: list[Callable[[], None]] = []
        self.pin_code = None
        self.audio_devices = []
        self.audio_session = None
        self.audio_watcher = None
        self._audio_generation = 0
        self._audio_status = None
        self.stop_pin_listener = None
        self._launch_cancelled = threading.Event()  # set when sharing stops: a game still to open is not opened
        self._big_picture: list[str] = []  # the Steam command that opened it for this share
        self._sunshine_ended = False  # the stop under way was not asked for
        self._follow_worker = Worker()
        self._save_timer_id = None
        self._hosting_started_at = None
        self._monitor_identifier_windows: list[Gtk.Window] = []
        self._monitor_identifier_timeout_id = None
        # Game Window: the open windows last listed, the chosen one (this
        # session only) and the saved game identity used to find it again.
        self._game_windows: list = []
        self._game_window_key = ""
        self._game_window_identity = ""
        self._game_window_support = None
        self._game_window_busy = False
        self._game_window_timer_id = None
        self._game_window_rows: list[Gtk.Widget] = []
        self._game_window_shown: tuple | None = None  # what those rows say
        # While sharing: the readings in a row Sunshine did not answer, whether
        # its list of waiting devices was empty, and the readings nobody played.
        self._unanswered = 0
        self._nobody_waited = False
        self._quiet_readings = 0
        self._device_cards: dict[SessionKey, DeviceConnectionCard] = {}
        # This computer's private addresses on screen: (provider, device).
        self._internet_endpoints: list = []
        self._capture_process = None
        self._capture_watch_id = None
        self._game_window_session: dict | None = None
        from .input_priority import HostInputPriority

        # Share → Preferences → Host input priority, and its row in Connected now.
        self.input_priority = HostInputPriority(on_changed=lambda: self._schedule_save_host_settings())
        from .touch_controls import TouchControls

        # Share → Preferences → Touch controls (the phone's fingers, the on-screen controller).
        self.touch_controls = TouchControls(on_changed=self._on_touch_controls_changed, context=self._touch_context, notify=self.show_toast)

        from big_remote_play.host.sunshine_manager import SunshineHost

        self.sunshine = SunshineHost(paths.SUNSHINE_CONFIG_DIR)
        # The only owner of Sunshine's administrator password in this window.
        self.credentials = SunshineCredentials(self._get_sunshine_conf_path)
        # A keyring prompt finished late: show it on the GTK thread.
        self.credentials.on_change = lambda: GLib.idle_add(self._credentials_saved_late)

        if self.sunshine.is_running():
            self.is_hosting = True

        self.detected_games: dict[str, list[dict]] = {}  # by platform; missing until looked for
        self._games_worker = Worker()
        self._game_key = ""  # the chosen game (Game.key), also while it is not in the list
        self._game_position: int | None = None
        self._listed_games: list[dict | None] = []  # what each line of the list is
        self._showing_games = False
        self._kms_connectors: dict[str, str] = {}
        self.available_monitors = self.detect_monitors()
        self.available_gpus = self.detect_gpus()
        self.setup_ui()

        self.game_detector = GameDetector()
        self._steam_names: dict[str, str] | None = None
        self._auto_signature = ""
        self._hdr_outputs: set[str] = set()
        # First: a Game Window share never opens the router's ports.
        self._recover_game_window_capture()
        self.load_settings()
        self.connect_settings_signals()
        self.loading_settings = False
        # Detection runs after the saved values are in place, so it only writes
        # when the user wants automatic settings and the hardware moved.
        self._apply_auto_quality()
        self._probe_hdr_outputs()

        # Read the saved password (and move a legacy plain-text one) off the
        # GTK thread: a locked keyring must never delay the window.
        self._ensure_sunshine_config()

        if self.is_hosting:
            self._answer_searches()
        self.sync_ui_state()
        # Read-only: what still needs doing shows on Support and in the sidebar.
        self._schedule_support_check()
        self._recover_audio_session()
        if self._source() == "game_window":
            self.refresh_game_windows()
        # A server still running from before this window was opened.
        self.input_priority.sync(hosting=self.is_hosting, source=self._shared_source())

    def add_state_listener(self, callback: Callable[[], None]) -> None:
        """``callback()`` on the GTK thread when sharing starts, stops or changes phase."""
        self._state_listeners.append(callback)

    def add_attention_listener(self, callback: Callable[[], None]) -> None:
        """``callback()`` on the GTK thread when :attr:`support_attention` changes."""
        self._attention_listeners.append(callback)

    def _announce_state(self) -> None:
        for listener in list(self._state_listeners):
            listener()

    def _set_sharing_transition(self, transition: str | None) -> None:
        if transition != self.sharing_transition:
            self._follow_worker.cancel()
            self.sharing_transition = transition
            self._show_transition()
            self._announce_state()

    def _show_transition(self) -> None:
        """Starting or stopping: the hero says so in words; the button waits."""
        from .task_activity import TRANSITION_STARTING, TRANSITION_STOPPING

        if not hasattr(self, "overview_state_label") or self.sharing_transition not in (TRANSITION_STARTING, TRANSITION_STOPPING):
            return
        starting = self.sharing_transition == TRANSITION_STARTING
        self._set_state_pill(_("Starting…") if starting else _("Stopping…"), "starting")
        self.overview_status_label.set_label(_("Starting Sunshine and preparing the picture and sound…") if starting else _("Ending the stream and restoring this computer's settings…"))
        self.overview_start_label.set_label(_("Starting…") if starting else _("Stopping…"))
        self.overview_start_button.set_sensitive(False)
        self._lock_choices(True)

    def _lock_choices(self, locked: bool) -> None:
        """What a start reads once is not changed until sharing stops; nor is it reset."""
        # The firewall and the guide beside the network rows serve while sharing too.
        network = (self.upnp_row, self.ipv6_row, self.webui_anyone_row)
        for choice in (self.game_mode_row, self.hardware_group, self.streaming_group, *network, self.reset_group):
            choice.set_sensitive(not locked)

    def _show_server_answering(self, reachable: bool) -> None:
        """While sharing: "Sharing" only when Sunshine really serves.

        Two readings in a row (about six seconds) before saying it does not
        answer, so the seconds Sunshine needs to start never flicker.
        """
        if not self.is_hosting or self.sharing_transition is not None:
            self._unanswered = 0
            return
        self._unanswered = 0 if reachable else self._unanswered + 1
        if self._unanswered >= 2:
            self._set_state_pill(_("Not responding"), "attention")
            self.overview_status_label.set_label(_("Sunshine is not answering yet. If the desktop asks which screen to share, choose one; otherwise Support → Server log shows why."))
            if self._unanswered % 2 == 0:
                self._check_sunshine_runs()
        elif reachable and self.overview_state_label.has_css_class("attention"):
            self._set_state_pill(pgettext("sharing state", "Sharing"), "online")
            self._show_sharing_words()
            # It just started serving: its capture and encoders are known now.
            self._check_cursor()

    def _show_sharing_words(self) -> None:
        """While sharing and answering: what the other devices find now."""
        phase = (self._game_window_session or {}).get("phase")
        if phase == "waiting":
            words = _("Waiting for the game to open again…")
        elif phase == "reacquiring":
            words = _("Reconnecting to the game window…")
        elif self._internet_endpoints:
            words = _("Ready. This computer is also reachable over your private network.")
        else:
            words = _("Sharing. Other devices can connect now.")
        self.overview_status_label.set_label(words)

    def follow_sunshine(self, running: bool) -> None:
        """Sunshine was seen running or not: follow it when it was started or ended elsewhere."""
        if running != self.is_hosting and self.sharing_transition is None:
            self._check_sunshine_runs()

    def _check_sunshine_runs(self) -> None:
        """Ask again now: what was seen may be older than the last start or stop."""
        from big_remote_play.host import window_capture

        def done(running: bool) -> None:
            if running == self.is_hosting:
                return
            if running:
                self._adopt_sharing()
            elif self._capture_watch_id is None or window_capture.helper_running(window_capture.read_state()):
                self._sunshine_ended = True
                self.stop_hosting()
            # Otherwise the shared game's window ended: its own watch stops sharing and says why.

        self._follow_worker.submit(self.sunshine.is_running, done)

    def _adopt_sharing(self) -> None:
        """A Sunshine this window did not start is sharing: show it, and give it what this window adds."""
        self.is_hosting = True
        self._answer_searches()
        self.sync_ui_state()
        self._recover_audio_session()
        self.input_priority.sync(hosting=True, source=self._shared_source())

    def _answer_searches(self) -> None:
        """Find by code, and Connect's search of a private network (ZeroTier)."""
        from big_remote_play.utils.network import NetworkDiscovery

        if self.pin_code is None:
            self.pin_code = self._new_search_code()
        self.stop_pin_listener = NetworkDiscovery().start_pin_listener(self.pin_code, socket.gethostname(), self.sunshine.api_port - 1)

    @staticmethod
    def _new_search_code() -> str:
        return "".join(random.choices(string.digits, k=BRP_DISCOVERY_CODE_LENGTH))

    def _set_state_pill(self, text: str, tone: str) -> None:
        for css in ("online", "offline", "starting", "attention"):
            self.overview_state_label.remove_css_class(css)
        self.overview_state_label.set_label(text)
        self.overview_state_label.add_css_class(tone)

    def _recover_audio_session(self) -> None:
        """Adopt the audio session of a sharing that is still running, or undo
        what a crashed window left (only resources carrying our token)."""
        from big_remote_play.utils.audio import AudioRoutingSession

        sharing = self.is_hosting

        def work() -> None:
            try:
                session = AudioRoutingSession.recover(self.audio_manager, sunshine_running=sharing)
            except Exception as exc:  # pragma: no cover  # noqa: BLE001 - sharing works without the recovery
                _log.error("Audio recovery failed: %s", exc)
                session = None
            GLib.idle_add(self._adopt_audio_session, session)

        threading.Thread(target=work, daemon=True).start()

    def _recover_game_window_capture(self) -> None:
        """Adopt a Game Window share still running, or end one whose game went away meanwhile."""
        from big_remote_play.host import window_capture

        state = window_capture.read_state()
        if not state:
            return
        if self.is_hosting:
            # Running: adopt it. Ended (the game closed while this window was
            # closed) or a helper that died: the watch stops Sunshine and says why.
            if state.get("state") == "running" or state.get("reason") not in (None, "stopped"):
                self._game_window_session = {"name": str(state.get("name") or "")}
                self._watch_capture()
        else:
            # A private screen without a server serves nobody.
            threading.Thread(target=window_capture.stop_helper, args=(state,), daemon=True).start()
            ended_at = state.get("ended_at")
            reason = str(state.get("reason") or "")
            # The capture stopped Sunshine itself while this window was closed:
            # say why once, then forget it.
            if state.get("state") == "ended" and reason and reason != "stopped" and isinstance(ended_at, (int, float)) and time.time() - ended_at < 12 * 3600:
                window_capture.clear_state()
                GLib.timeout_add(800, self._explain_capture_end, reason)

    def _explain_capture_end(self, reason: str) -> bool:
        if not self._closed and self.get_root() is not None:
            heading, body = self._capture_stop_text(reason)
            self.show_error_dialog(heading, body)
        return False

    def _adopt_audio_session(self, session) -> bool:
        if self._closed:
            return False
        if session is not None and self.is_hosting and self.audio_session is None:
            self.audio_session = session
            self._start_audio_watch()
        else:
            self.refresh_audio_status()
        return False

    def _root_window(self):
        root = self.get_root()
        return root if isinstance(root, Gtk.Window) else None

    def _go_to_private_network(self) -> None:
        root = self._root_window()
        setup = getattr(root, "_go_to_private_network_setup", None)
        if callable(setup):
            setup()

    def detect_monitors(self):
        monitors = [(_("Automatic"), "auto")]
        is_wayland = os.environ.get("XDG_SESSION_TYPE") == "wayland"

        # Sunshine's KMS capture knows the kernel names, not X11's.
        self._kms_connectors = {} if is_wayland else self._x11_kms_connectors()

        # Method: GDK (Most consistent for labels and Wayland indices)
        from big_remote_play.utils.monitor_names import connector_edids, gdk_monitor_label, monitor_label

        edids = connector_edids()
        self._monitor_names = {}
        names = []
        try:
            display = Gdk.Display.get_default()
            if display:
                monitor_list = display.get_monitors()
                for i in range(monitor_list.get_n_items()):
                    monitor = monitor_list.get_item(i)
                    if monitor is None:
                        continue
                    conn = monitor.get_connector()
                    if conn:
                        # GTK may only know "Unknown" or the connector; the
                        # screen's EDID knows its real name.
                        label = gdk_monitor_label(monitor, edids, kernel_name=self._kms_connectors.get) or _("Monitor / Display")
                        self._monitor_names[conn] = label

                        # Connector names are stable across reorderings; GDK indices
                        # need not match Sunshine's capture backend indices.
                        val = conn
                        full_label = _monitor_choice_label(len(monitors), label, conn)
                        monitors.append((full_label, val))
                        names.append(conn)
        except Exception as e:  # noqa: BLE001 - the lists below are tried next
            _log.error(f"Error detecting GDK monitors: {e}")

        # Fallback for X11/DRM if GDK didn't find everything
        if not is_wayland:
            # Xrandr (Reinforcement for X11)
            try:
                res = subprocess.check_output(["xrandr", "--current", "--listmonitors"], text=True, timeout=5)
                for n in _parse_xrandr_monitor_names(res):
                    if n and n not in names:
                        label = monitor_label("", "", n, edid=edids.get(self._kms_connectors.get(n, n), b"")) or _("Monitor / Display")
                        self._monitor_names[n] = label
                        monitors.append((_monitor_choice_label(len(monitors), label, n), n))
                        names.append(n)
            except (OSError, subprocess.SubprocessError):
                pass

            # DRM (Reinforcement for KMS/DRM): only screens X11 does not
            # list. The kernel names of X11's screens would show each twice.
            try:
                from pathlib import Path

                connected = [p.name.split("-", 1)[1] for p in sorted(Path("/sys/class/drm").glob("card*-*")) if (p / "status").exists() and (p / "status").read_text().strip() == "connected"]
                for name in _unlisted_connectors(connected, names, self._kms_connectors):
                    label = monitor_label("", "", name, edid=edids.get(name, b"")) or _("Monitor / Display")
                    self._monitor_names[name] = label
                    monitors.append((_monitor_choice_label(len(monitors), label, name), name))
                    names.append(name)
            except OSError:
                pass

        return monitors

    @staticmethod
    def _x11_kms_connectors() -> dict[str, str]:
        from big_remote_play.host.display_connectors import drm_connector_edids, kms_connector_names, parse_xrandr_edids

        try:
            props = subprocess.run(["xrandr", "--current", "--props"], capture_output=True, text=True, timeout=5, check=False).stdout
            return kms_connector_names(parse_xrandr_edids(props), drm_connector_edids())
        except (OSError, subprocess.SubprocessError) as exc:
            _log.debug("Cannot pair X11 outputs with kernel connectors: %s", exc)
            return {}

    def _capture_output_name(self, output: str, capture: str | None) -> str:
        """The name Sunshine's capture finds ``output`` by (see host/display_connectors.py)."""
        if capture in (None, "kms"):
            return self._kms_connectors.get(output, output)
        return output

    def detect_gpus(self):
        from big_remote_play.host.graphics_cards import has_nvenc, render_nodes

        gpus = [{"label": "NVENC (NVIDIA)", "encoder": "nvenc", "adapter": "auto"}] if has_nvenc() else []
        # In the kernel's order: older versions saved a card by its place in this list.
        nodes = render_nodes()
        quick_sync = next((node for node in nodes if node.intel), None)
        for node in nodes:
            # TRANSLATORS: {device} is a render node name such as renderD129.
            label = "VAAPI (Intel Quick Sync)" if node is quick_sync else _("VAAPI (device {device})").format(device=os.path.basename(node.device))
            gpus.append({"label": label, "encoder": "vaapi", "adapter": node.device})
        gpus.extend(
            [
                {"label": _("Vulkan (experimental)"), "encoder": "vulkan", "adapter": "auto"},
                # TRANSLATORS: video encoding on the processor instead of the graphics card.
                {"label": _("Software (CPU)"), "encoder": "software", "adapter": "auto"},
            ]
        )
        # Append rather than prepend to preserve older saved GPU indices.
        gpus.append({"label": _("Automatic"), "encoder": "auto", "adapter": "auto"})
        return gpus

    def setup_ui(self) -> None:

        clamp = Adw.Clamp()
        clamp.set_maximum_size(820)
        self.content_clamp = clamp
        clamp.set_valign(Gtk.Align.START)
        for margin in ["top", "bottom", "start", "end"]:
            getattr(clamp, f"set_margin_{margin}")(20)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        self.loading_bar = Gtk.ProgressBar()
        self.loading_bar.add_css_class("osd")
        self.loading_bar.set_visible(False)
        content.append(self.loading_bar)

        from .performance_monitor import PerformanceMonitor

        self.perf_monitor = PerformanceMonitor(sunshine=self.sunshine, credentials=self.credentials, notify=self.show_toast, on_unpaired=self._refresh_paired_devices)
        self.perf_monitor.set_visible(True)
        self.perf_monitor.set_connection_status("Localhost", _("Sunshine Offline"), False)

        game_group = Adw.PreferencesGroup()
        self.game_group = game_group
        game_group.set_title(_("What to share"))
        game_group.set_description(_("Sharing the whole screen also shows notifications and other open windows."))

        self.game_mode_row = Adw.ComboRow()
        self.game_mode_row.set_title(_("Source"))
        self.game_mode_row.set_use_subtitle(True)
        modes = Gtk.StringList()
        for m in [_("Full Desktop"), _("Game Window"), "Steam", "Lutris", _("Custom App")]:
            modes.append(m)
        self.game_mode_row.set_model(modes)
        self.game_mode_row.set_list_factory(self._source_list_factory())
        self.game_mode_row.set_selected(0)
        set_row_icon(self.game_mode_row, _SOURCE_ICONS["desktop"])
        self.game_mode_row.connect("notify::selected", self.on_game_mode_changed)
        game_group.add(self.game_mode_row)
        self._create_game_window_selector(game_group)

        self.platform_games_expander = Adw.ExpanderRow()
        set_row_icon(self.platform_games_expander, _SOURCE_ICONS["steam"])
        self.platform_games_expander.set_title(_("Game Selection"))
        self.platform_games_expander.set_subtitle(_("Choose game from list"))
        self.platform_games_expander.set_visible(False)

        self.game_list_row = Adw.ComboRow()
        self.game_list_row.set_title(_("Select Game"))
        self.game_list_row.set_subtitle(_("Choose game from list"))
        self.game_list_row.set_model(Gtk.StringList())
        self.game_list_row.connect("notify::selected", self._on_game_selected)
        self.platform_games_expander.add_row(self.game_list_row)
        self.platform_games_expander.connect("map", self._look_for_games)
        game_group.add(self.platform_games_expander)

        self.custom_app_expander = Adw.ExpanderRow()
        set_row_icon(self.custom_app_expander, _SOURCE_ICONS["custom"])
        self.custom_app_expander.set_title(_("Application Details"))
        self.custom_app_expander.set_subtitle(_("Configure name and command"))
        self.custom_app_expander.set_visible(False)

        self.custom_name_entry = Adw.EntryRow()
        self.custom_name_entry.set_title(_("Application Name"))
        self.custom_app_expander.add_row(self.custom_name_entry)

        self.custom_cmd_entry = Adw.EntryRow()
        self.custom_cmd_entry.set_title(_("Command"))
        browse_btn = Gtk.Button()
        browse_btn.set_child(create_icon_widget("brp-folder-open-symbolic", size=16))
        browse_btn.add_css_class("flat")
        browse_btn.set_valign(Gtk.Align.CENTER)
        browse_btn.set_tooltip_text(_("Browse this computer for an executable"))
        browse_btn.update_property([Gtk.AccessibleProperty.LABEL], [_("Browse files on this computer")])
        browse_btn.connect("clicked", lambda _button: self.choose_custom_program())
        self.custom_cmd_entry.add_suffix(browse_btn)
        self.custom_app_expander.add_row(self.custom_cmd_entry)
        game_group.add(self.custom_app_expander)

        self.streaming_group = Adw.PreferencesGroup(title=_("Picture"))

        # Automatic first: the detected values are the ones most people should
        # keep, and every manual row below stays visible but locked while it is
        # on, so nothing is hidden and nothing invites a pointless decision.
        self.auto_quality_row = Adw.SwitchRow()
        self.auto_quality_row.set_title(_("Automatic capture and encoding"))
        self.auto_quality_row.set_subtitle(_("Checking…"))
        self.auto_quality_row.set_active(True)
        self.streaming_group.add(self.auto_quality_row)

        self.redetect_row = Adw.ActionRow(title=_("Reapply automatic settings"), subtitle=_("Keeps your screen choice and video bitrate ceiling."))
        set_row_icon(self.redetect_row, "brp-view-refresh-symbolic")
        redetect_button = Gtk.Button(label=_("Apply"), valign=Gtk.Align.CENTER)
        redetect_button.connect("clicked", lambda _b: self._apply_auto_quality(force=True))
        self.redetect_row.add_suffix(redetect_button)
        self.redetect_row.set_activatable_widget(redetect_button)
        self.auto_status_row = Adw.ActionRow(title=_("Configured for the next sharing session"), use_markup=False)
        self.auto_status_row.set_subtitle_lines(0)
        self.streaming_group.add(self.auto_status_row)

        # Sunshine takes no stream resolution: the guest asks for the picture it
        # wants, so a resolution control here decided nothing.

        # FPS Row
        self.fps_row = Adw.ComboRow()
        self.fps_row.set_title(_("Frame Rate (FPS)"))
        self.fps_row.set_subtitle(_("Frames per second"))
        fps_model = Gtk.StringList()
        for fps in ["30", "60", "120", "144", _("Custom")]:
            fps_model.append(fps)
        self.fps_row.set_model(fps_model)
        self.fps_row.set_selected(1)  # Default 60
        # Sunshine does not accept a fixed stream FPS here: Moonlight requests it.
        # Keep the old value in memory for legacy config/monitor compatibility,
        # but never show a control that cannot change the stream.

        # Bandwidth Row
        self.bandwidth_row = Adw.SpinRow()
        self.bandwidth_row.set_title(_("Maximum video bitrate (Mbps)"))
        self.bandwidth_row.set_subtitle(_("0 follows the other computer’s request. This limits video, not total network traffic."))

        # Use simple numeric adjustment
        adj = Gtk.Adjustment(value=0, lower=0, upper=500, step_increment=5, page_increment=10)
        self.bandwidth_row.set_adjustment(adj)
        self.streaming_group.add(self.bandwidth_row)

        self.hardware_group = Adw.PreferencesGroup(title=_("Hardware and Capture"), description=_("Monitor, GPU, and Capture Method"))

        self.monitor_row = Adw.ComboRow()
        self.monitor_row.set_title(_("Monitor / Display"))
        self.monitor_row.set_subtitle(_("Select the display to capture"))
        monitor_model = Gtk.StringList()
        for label, _val in self.available_monitors:
            monitor_model.append(label)
        self.monitor_row.set_model(monitor_model)
        self.monitor_row.set_selected(0)
        self.hardware_group.add(self.monitor_row)

        self.identify_monitors_row = Adw.ActionRow(
            title=_("Identify monitors"),
            subtitle=_("Show a number on every connected screen"),
            use_markup=False,
        )
        self.identify_monitors_button = Gtk.Button(label=_("Open"), valign=Gtk.Align.CENTER)
        self.identify_monitors_button.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [_("Identify monitors")],
        )
        self.identify_monitors_button.connect("clicked", self.identify_monitors)
        self.identify_monitors_row.add_suffix(self.identify_monitors_button)
        self.identify_monitors_row.set_activatable_widget(self.identify_monitors_button)
        self.hardware_group.add(self.identify_monitors_row)

        self.gpu_row = Adw.ComboRow()
        self.gpu_row.set_title(_("Graphics Card / Encoder"))
        self.gpu_row.set_subtitle(_("Choose hardware for video encoding"))
        gpu_model = Gtk.StringList()
        for gpu_info in self.available_gpus:
            gpu_model.append(gpu_info["label"])
        self.gpu_row.set_model(gpu_model)
        self.gpu_row.set_selected(0)
        self.hardware_group.add(self.gpu_row)

        self.platform_row = Adw.ComboRow()
        self.platform_row.set_title(_("Capture Method"))
        self.platform_row.set_subtitle(_("Automatic works across desktops. Select a specific method only for troubleshooting."))
        platform_model = Gtk.StringList()
        self._capture_values = ("", "wlr", "x11", "kms", "kwin", "nvfbc", "portal")
        for p in [_("Automatic"), "Wayland / wlroots", "X11", _("KMS (Direct)"), "KDE / KWin", "NVIDIA / NvFBC", _("Portal (screen picker)")]:
            platform_model.append(p)
        self.platform_row.set_model(platform_model)
        self.platform_row.set_selected(0)
        self.hardware_group.add(self.platform_row)

        # The picture the other computer sees, before any compression.
        self.hdr_sdr_row = Adw.SwitchRow(use_markup=False)
        self.hdr_sdr_row.set_title(_("Correct colors of HDR screens"))
        self.hdr_sdr_row.set_subtitle(
            _(
                "While sharing, the shared screen uses SDR and returns to HDR afterwards, so every device sees correct colors; devices that ask for HDR get SDR. Without it, devices without HDR see grey, washed-out colors."
            )
        )
        self.hdr_sdr_row.set_active(True)
        self.hardware_group.add(self.hdr_sdr_row)
        # Scaling a large screen down to a TV or car screen blurs small text
        # (measured: text SSIM 0.89 → 0.99 when a 3440x1440 screen used
        # 1920x1080 for a 1080p TV). One mode serves every device at once.
        self.share_resolution_values = ("", "client", "1920x1080", "2560x1440", "1280x720")
        self.share_resolution_row = Adw.ComboRow(use_markup=False)
        self.share_resolution_row.set_title(_("Screen resolution while sharing"))
        self.share_resolution_row.set_subtitle(
            _(
                "A screen larger than the other device is scaled down, which blurs small text. For TVs and car screens, 1920 × 1080 is sharpest. The chosen screen returns to normal afterwards. Choose a screen above first."
            )
        )
        self.share_resolution_row.set_model(
            Gtk.StringList.new(
                [
                    _("Keep this screen's resolution"),
                    _("Same as the first device that connects"),
                    _("1920 × 1080 — best for TVs"),
                    "2560 × 1440",
                    _("1280 × 720 — slow connections"),
                ]
            )
        )
        self.share_resolution_row.set_selected(0)
        self.hardware_group.add(self.share_resolution_row)

        self.codecs_row = Adw.SwitchRow()
        self.codecs_row.set_title(_("Efficient video compression"))
        self.codecs_row.set_subtitle(_("Allow HEVC/AV1 when supported. The other computer chooses a compatible codec."))
        self.codecs_row.set_active(True)
        self.hardware_group.add(self.codecs_row)

        self.optimization_row = Adw.ComboRow()
        self.optimization_row.set_title(_("Priority"))
        self.optimization_row.set_subtitle(_("Faster response, or better picture"))
        opt_model = Gtk.StringList()
        opt_model.append(_("Low Latency (Fastest)"))
        opt_model.append(_("Balanced (Default)"))
        opt_model.append(_("High Quality (Best Image)"))
        self.optimization_row.set_model(opt_model)
        self.optimization_row.set_selected(1)  # Balanced default
        self.hardware_group.add(self.optimization_row)

        self.wifi_row = Adw.SwitchRow()
        self.wifi_row.set_title(_("Unstable network mode"))
        self.wifi_row.set_subtitle(_("Adds error-correction data (FEC). Uses more bandwidth and does not fix a slow connection."))
        self.wifi_row.set_active(False)
        self.hardware_group.add(self.wifi_row)
        self.hardware_group.add(self.redetect_row)

        # --- Audio Group ---
        audio_group = Adw.PreferencesGroup()
        audio_group.set_title(_("Audio"))
        audio_group.set_description(_("The other computer hears the sound this computer plays."))

        # Measured, not configured: what the sound server and Sunshine report.
        self.audio_stream_row = Adw.ActionRow(title=_("Sound for the other computer"), use_markup=False)
        self.audio_stream_row.set_subtitle_lines(0)
        set_row_icon(self.audio_stream_row, "brp-audio-volume-high-symbolic")
        audio_group.add(self.audio_stream_row)

        self.audio_output_row = Adw.ComboRow()
        self.audio_output_row.set_title(_("Server output"))
        self.audio_output_row.set_tooltip_text(_("Automatic shares the output you are using now, including effects such as EasyEffects. Choose a device only to always share that one."))
        self.audio_output_row.set_use_subtitle(False)
        self.audio_output_row.set_subtitle_lines(0)
        set_row_icon(self.audio_output_row, "brp-audio-speakers-symbolic")
        self.audio_output_row.connect("notify::selected", self.on_audio_output_changed)
        audio_group.add(self.audio_output_row)

        self.audio_play_here_row = Adw.SwitchRow(title=_("Also play sound on this computer"))
        self.audio_play_here_row.set_subtitle(_("When off, only the other computer hears the game."))
        self.audio_play_here_row.set_subtitle_lines(0)
        self.audio_play_here_row.set_active(True)
        set_row_icon(self.audio_play_here_row, "brp-audio-volume-medium-symbolic")
        self.audio_play_here_row.connect("notify::active", self.on_audio_mode_changed)
        audio_group.add(self.audio_play_here_row)

        self.audio_game_only_row = Adw.SwitchRow(title=_("Send only the game's sound"))
        self.audio_game_only_row.set_subtitle(_("With Game Window, other programs and notifications stay on this computer. This computer still hears everything."))
        self.audio_game_only_row.set_subtitle_lines(0)
        self.audio_game_only_row.set_active(True)
        set_row_icon(self.audio_game_only_row, "brp-audio-x-generic-symbolic")
        self.audio_game_only_row.connect("notify::active", self.on_audio_mode_changed)
        audio_group.add(self.audio_game_only_row)

        # Off by default: the microphone is private. On, it is mixed into
        # what the other computer hears, never played on this computer.
        self.audio_microphone_row = Adw.SwitchRow(title=_("Microphone"), use_markup=False)
        self.audio_microphone_row.set_subtitle_lines(0)
        set_row_icon(self.audio_microphone_row, "brp-audio-input-microphone-symbolic")
        audio_group.add(self.audio_microphone_row)

        # A call program here plays everyone's voice, the other person's too:
        # sent back to them, they would hear themselves. Off by default.
        self.audio_calls_row = Adw.SwitchRow(title=_("Voice calls"), use_markup=False)
        self.audio_calls_row.set_subtitle_lines(0)
        set_row_icon(self.audio_calls_row, "brp-call-symbolic")
        audio_group.add(self.audio_calls_row)
        self._show_microphone_state(None)
        self._show_calls_kept_out(())

        self.audio_test_row = Adw.ActionRow(title=_("Test audio"), subtitle=_("Plays a short tone and checks that it reaches the shared sound."), use_markup=False)
        self.audio_test_row.set_subtitle_lines(0)
        set_row_icon(self.audio_test_row, "brp-audio-volume-high-symbolic")
        self.audio_test_button = Gtk.Button(label=_("Test"), valign=Gtk.Align.CENTER)
        self.audio_test_button.update_property([Gtk.AccessibleProperty.LABEL], [_("Test audio")])
        self.audio_test_button.connect("clicked", self.on_test_audio_clicked)
        self.audio_test_row.add_suffix(self.audio_test_button)
        self.audio_test_row.set_activatable_widget(self.audio_test_button)
        audio_group.add(self.audio_test_row)

        self.audio_details_row = Adw.ExpanderRow(title=_("Technical audio details"), subtitle=_("Read from the sound server when opened."))
        set_row_icon(self.audio_details_row, "brp-dialog-information-symbolic")
        self.audio_detail_rows: dict[str, Adw.ActionRow] = {}
        for key, title in (
            ("output", _("Current output")),
            ("monitor", _("Recorded source")),
            ("sunshine", _("Sunshine records now")),
            ("level", _("Sunshine recording level")),
            ("sunshine_log", _("Sunshine log")),
            ("microphone", _("Default microphone")),
            ("mic_sent", _("Microphone sent to Sunshine")),
            ("steam", _("Steam Remote Play")),
            ("game", _("Game sound sent")),
            ("calls", _("Calls kept out of the stream")),
            ("bridges", _("Routing added by Big Remote Play")),
        ):
            row = Adw.ActionRow(use_markup=False, title=title, subtitle="…")
            row.set_subtitle_lines(0)
            row.set_subtitle_selectable(True)
            self.audio_details_row.add_row(row)
            self.audio_detail_rows[key] = row
        self.audio_details_row.connect("notify::expanded", lambda row, _pspec: self.refresh_audio_status() if row.get_expanded() else None)
        audio_group.add(self.audio_details_row)

        self.load_audio_outputs()
        self._render_stream_audio()

        self.advanced_group = Adw.PreferencesGroup(title=_("Advanced Settings"), description=_("Input, Network, and Access"))

        self.upnp_row = Adw.SwitchRow()
        self.upnp_row.set_title(_("Open the game ports on the router (without a VPN)"))
        self.upnp_row.set_subtitle(_("While sharing, Big Remote Play asks the router (UPnP) to forward Sunshine's six game ports to this computer, checks them, and removes them when sharing stops."))
        self.upnp_row.set_subtitle_lines(0)
        self.upnp_row.set_active(False)
        self.upnp_row.connect("notify::active", lambda *_args: self._sync_router_ports())
        self.advanced_group.add(self.upnp_row)
        upnp_help = Adw.ActionRow(
            title=_("For direct internet access only"),
            subtitle=_(
                "Sunshine's administration panel is never opened, and every new device still needs your PIN. It does not work behind CGNAT or a second router; the result says so. A private network (VPN) needs no open ports."
            ),
            use_markup=False,
        )
        upnp_help.set_subtitle_lines(0)
        self.advanced_group.add(upnp_help)
        self.advanced_group.add(action_row(_("Connect without a VPN"), _("Domain, router ports and security precautions."), "brp-address-symbolic", self._show_direct_internet_guide))

        self.ipv6_row = Adw.SwitchRow()
        self.ipv6_row.set_title(_("Also use IPv6"))
        self.ipv6_row.set_subtitle(_("Enable simultaneous IPv4 and IPv6 support on server"))
        self.ipv6_row.set_active(False)
        self.advanced_group.add(self.ipv6_row)

        self.webui_anyone_row = Adw.SwitchRow()
        self.webui_anyone_row.set_title(_("Allow internet access to administration"))
        self.webui_anyone_row.set_subtitle(_("Keep off for normal play. From outside your network it is reached only if you forward its port on the router yourself."))
        self.webui_anyone_row.set_active(False)
        self.advanced_group.add(self.webui_anyone_row)

        self.firewall_row = Adw.ActionRow()
        self.firewall_row.set_title(_("Configure Firewall (IPv6)"))
        self.firewall_row.set_subtitle(_("Open TCP/UDP ports required for external connection"))
        set_row_icon(self.firewall_row, "brp-firewall-symbolic")

        fw_btn = Gtk.Button(label=_("Configure"))
        fw_btn.connect("clicked", self.on_configure_firewall_clicked)
        fw_btn.set_valign(Gtk.Align.CENTER)
        self.firewall_row.add_suffix(fw_btn)
        self.advanced_group.add(self.firewall_row)

        self.create_summary_box()

        # View Switcher and Stack
        self.view_stack = Adw.ViewStack()
        self.view_stack.set_hhomogeneous(False)
        self.view_stack.set_vhomogeneous(False)
        self.view_stack.set_vexpand(False)

        server_tools_group = Adw.PreferencesGroup()
        server_tools_group.add_css_class("brp-rounded-group")
        server_tools_group.set_title(_("Server tools"))
        server_tools_group.set_description(_("For a closer look when the checks above are not enough."))

        def _add_management_button(group: Adw.PreferencesGroup, title: str, subtitle: str, icon_name: str, callback: Callable[[Gtk.Widget], object]) -> None:
            # Use a native PreferencesRow instead of placing a Gtk.Button inside
            # the group.  This lets libadwaita own the grouped-list shape, hover,
            # focus and keyboard activation, and gives assistive technologies one
            # coherent row rather than a button containing duplicate text labels.
            row = Adw.ActionRow(use_markup=False, title=title, subtitle=subtitle)
            set_row_icon(row, icon_name)
            row.set_activatable(True)
            row.connect("activated", callback)
            row.update_property(
                [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
                [title, subtitle],
            )

            arrow = create_icon_widget("go-next-symbolic", size=16)
            arrow.set_valign(Gtk.Align.CENTER)
            row.add_suffix(arrow)
            group.add(row)

        _add_management_button(
            server_tools_group,
            _("Server log"),
            _("What the server recorded, for troubleshooting"),
            "brp-diagnostics-symbolic",
            self.open_logs_dialog,
        )

        def _create_overview_action_button(label: str, callback: Callable[[Gtk.Widget], None], primary: bool = False) -> Gtk.Button:
            button = Gtk.Button()
            button.update_property([Gtk.AccessibleProperty.LABEL], [label])
            button.set_valign(Gtk.Align.CENTER)
            if primary:
                button.add_css_class("suggested-action")
            button.connect("clicked", callback)
            return button

        self.overview_start_button = _create_overview_action_button(_("Start sharing"), self.toggle_hosting, primary=True)
        overview_start_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.CENTER)
        self.overview_start_icon = create_icon_widget("media-playback-start-symbolic", size=20)
        overview_start_content.append(self.overview_start_icon)
        self.overview_start_label = Gtk.Label(label=_("Start sharing"))
        overview_start_content.append(self.overview_start_label)
        self.overview_start_button.set_child(overview_start_content)
        self.overview_start_button.set_tooltip_text(_("Start sharing"))
        self.overview_start_button.update_property(
            [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
            [_("Start sharing"), _("Start sharing the game from this PC")],
        )

        # One session surface: who this computer is, its state in words, what
        # it shares and the one big action, in reading and keyboard order.
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        hero.add_css_class("session-hero")
        hero.set_halign(Gtk.Align.FILL)
        hero.set_hexpand(True)
        self.overview_hero = hero

        hero_identity = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        hero_identity.set_hexpand(True)
        hero_identity.set_valign(Gtk.Align.CENTER)

        hero_chip = Gtk.Box()
        hero_chip.add_css_class("hero-icon-chip")
        hero_chip.set_valign(Gtk.Align.CENTER)
        hero_icon = create_icon_widget("brp-host-symbolic", size=28)
        for margin in ("top", "bottom", "start", "end"):
            getattr(hero_icon, f"set_margin_{margin}")(10)
        hero_chip.append(hero_icon)
        hero_identity.append(hero_chip)

        hero_copy = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        hero_copy.set_hexpand(True)
        hero_copy.set_valign(Gtk.Align.CENTER)

        hero_title = Gtk.Label(label=_("Share from this PC"))
        hero_title.add_css_class("title-2")
        hero_title.set_halign(Gtk.Align.START)
        hero_title.set_xalign(0)
        hero_title.set_wrap(True)
        hero_copy.append(hero_title)

        self.overview_status_label = Gtk.Label(label=_("Choose a source, then start sharing."))
        self.overview_status_label.add_css_class("dim-label")
        self.overview_status_label.set_halign(Gtk.Align.START)
        self.overview_status_label.set_xalign(0)
        self.overview_status_label.set_wrap(True)
        hero_copy.append(self.overview_status_label)
        self.overview_hero_words = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.overview_hero_words.append(hero_copy)
        hero_identity.append(self.overview_hero_words)

        self.overview_hero_actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.overview_hero_actions.set_halign(Gtk.Align.END)
        self.overview_hero_actions.set_valign(Gtk.Align.CENTER)

        self.overview_state_label = Gtk.Label(label=_("Stopped"))
        self.overview_state_label.add_css_class("state-pill")
        self.overview_state_label.add_css_class("offline")
        self.overview_state_label.set_halign(Gtk.Align.END)
        self.overview_hero_actions.append(self.overview_state_label)
        self.overview_hero_words.append(self.overview_hero_actions)
        hero.append(hero_identity)

        self.overview_start_button.set_halign(Gtk.Align.FILL)
        self.overview_start_button.set_hexpand(True)
        # The primary action follows its input instead of preceding it, and is
        # the largest control of the page.
        self.overview_start_button.add_css_class("brp-primary")
        self.overview_start_button.add_css_class("brp-hero-action")

        # Everything that needs the person's attention, and only when it does:
        # an open stream blocking pairing, a missing password, the firewall,
        # controllers. Hidden as a whole when nothing applies.
        pin_group = Adw.PreferencesGroup()
        self.guest_access_group = pin_group
        self.attention_group = pin_group
        pin_group.set_title(_("Needs attention"))

        # Moonlight refuses to pair while Sunshine has an app open, even after
        # everyone disconnected; say so where pairing happens, with the way out.
        self.pair_busy_row = Adw.ActionRow(
            title=_("A stream is open on this computer"),
            subtitle=_(
                "New devices can pair only when no stream is open: they show “The computer is currently in a game”. End the stream for everyone, then start pairing again on the new device. Devices already paired can reconnect right after."
            ),
            use_markup=False,
        )
        self.pair_busy_row.set_title_lines(0)
        self.pair_busy_row.set_subtitle_lines(0)
        set_row_icon(self.pair_busy_row, "brp-dialog-information-symbolic")
        pin_group.add(self.pair_busy_row)
        # A row of its own: a suffix button would squeeze the text at phone width.
        self.end_for_everyone_row = Adw.ButtonRow(title=_("End for everyone"))
        self.end_for_everyone_row.add_css_class("destructive-action")
        self.end_for_everyone_row.update_property(
            [Gtk.AccessibleProperty.DESCRIPTION],
            [_("Close the stream on every device so a new device can pair")],
        )
        self.end_for_everyone_row.connect("activated", lambda _row: self._confirm_end_for_everyone())
        pin_group.add(self.end_for_everyone_row)

        # Game Window: the shared game was closed (from the other device, or it
        # crashed). Sharing goes on with an empty screen until the game is back.
        self.game_closed_row = Adw.ActionRow(title=_("The game was closed"), use_markup=False)
        self.game_closed_row.set_title_lines(0)
        self.game_closed_row.set_subtitle_lines(0)
        set_row_icon(self.game_closed_row, "brp-input-gaming-symbolic")
        self.game_closed_row.set_visible(False)
        pin_group.add(self.game_closed_row)
        self.game_reopen_row = Adw.ButtonRow(title=_("Open the game again"))
        self.game_reopen_row.add_css_class("suggested-action")
        self.game_reopen_row.update_property([Gtk.AccessibleProperty.DESCRIPTION], [_("Start the shared game on this computer now")])
        self.game_reopen_row.connect("activated", lambda _row: self.reopen_game())
        self.game_reopen_row.set_visible(False)
        pin_group.add(self.game_reopen_row)

        from .network_common import RowGroup, Worker

        self._pair_busy_worker = Worker()
        self._end_stream_worker = Worker()
        self._credentials_worker = Worker()
        self._pin_worker = Worker()

        # Approving a device needs Sunshine's password. It is normally created
        # and kept by the app; it is asked for only when that is impossible.
        self.sunshine_password_row = Adw.ActionRow(use_markup=False)
        self.sunshine_password_row.set_title_lines(0)
        self.sunshine_password_row.set_subtitle_lines(0)
        set_row_icon(self.sunshine_password_row, "brp-dialog-password-symbolic")
        pin_group.add(self.sunshine_password_row)
        self.sunshine_password_button = Adw.ButtonRow(title=_("Enter Sunshine password"))
        self.sunshine_password_button.add_css_class("suggested-action")
        self.sunshine_password_button.connect("activated", lambda _row: self._trust_new_certificate() if self._password_need == "certificate" else self.open_sunshine_credentials_dialog())
        pin_group.add(self.sunshine_password_button)
        self.keyring_retry_row = Adw.ButtonRow(title=_("Try the keyring again"))
        self.keyring_retry_row.update_property([Gtk.AccessibleProperty.DESCRIPTION], [_("Read the saved password again after unlocking the system keyring")])
        self.keyring_retry_row.connect("activated", lambda _row: self._retry_keyring())
        pin_group.add(self.keyring_retry_row)

        # A firewall that drops Sunshine's ports looks, from the other
        # computer, like sharing that is off; say it here, where it is fixed.
        self.firewall_block_row = Adw.ActionRow(title=_("The firewall blocks other computers"), use_markup=False)
        self.firewall_block_row.set_title_lines(0)
        self.firewall_block_row.set_subtitle_lines(0)
        set_row_icon(self.firewall_block_row, "brp-firewall-symbolic")
        pin_group.add(self.firewall_block_row)
        self.firewall_allow_row = Adw.ButtonRow(title=_("Allow in firewall"))
        self.firewall_allow_row.add_css_class("suggested-action")
        self.firewall_allow_row.update_property(
            [Gtk.AccessibleProperty.DESCRIPTION],
            [_("Shows the ports first; your password is requested")],
        )
        self.firewall_allow_row.connect("activated", lambda _row: self.on_configure_firewall_clicked(None))
        pin_group.add(self.firewall_allow_row)
        self._firewall_worker = Worker()

        # Neither problem shows on the other computer: its controller simply
        # does nothing in the game.
        self.controller_local_row = Adw.ActionRow(title=_("This computer's controller comes first"), use_markup=False)
        self.controller_blocked_row = Adw.ActionRow(title=_("Controllers of the other computer cannot work"), use_markup=False)
        # What Sunshine did with the controllers of the current connection.
        self.controller_remote_row = Adw.ActionRow(use_markup=False)
        for row in (self.controller_remote_row, self.controller_local_row, self.controller_blocked_row):
            row.set_title_lines(0)
            row.set_subtitle_lines(0)
            set_row_icon(row, "brp-input-keyboard-symbolic")
            pin_group.add(row)
        self._controllers_worker = Worker()
        self._cursor_worker = Worker()
        self._cursor_report = None
        # The mouse pointer the other device does not see (KMS capture).
        self.cursor_row = Adw.ActionRow(title=_("The other device may not see the mouse pointer"), use_markup=False)
        self.cursor_row.set_title_lines(0)
        self.cursor_row.set_subtitle_lines(0)
        set_row_icon(self.cursor_row, "brp-input-keyboard-symbolic")
        self.cursor_fix_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.cursor_fix_button.connect("clicked", lambda _button: self._apply_cursor_fix())
        self.cursor_row.add_suffix(self.cursor_fix_button)
        pin_group.add(self.cursor_row)
        self.cursor_row.set_visible(False)
        # Sunshine runs but found no capture or encoder: nobody would get a picture.
        self.picture_row = Adw.ActionRow(use_markup=False)
        self.picture_row.set_title_lines(0)
        self.picture_row.set_subtitle_lines(0)
        set_row_icon(self.picture_row, "dialog-warning-symbolic")
        restart_button = Gtk.Button(label=_("Restart sharing"), valign=Gtk.Align.CENTER)
        restart_button.connect("clicked", lambda _button: self._restart_sharing())
        self.picture_row.add_suffix(restart_button)
        pin_group.add(self.picture_row)
        self.picture_row.set_visible(False)
        self._show_pairing_busy(False)
        self._show_password_needed("")
        self._show_firewall_report(None)
        self._show_controller_report(None)

        # ── Pair a device: the PIN is the routine path, always in view ──────
        pair_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        pair_card.add_css_class("brp-pair-card")
        self.pair_card = pair_card
        pair_heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        pair_chip = Gtk.Box(valign=Gtk.Align.CENTER)
        pair_chip.add_css_class("icon-chip")
        pair_icon = create_icon_widget("brp-dialog-password-symbolic", size=18)
        for margin in ("top", "bottom", "start", "end"):
            getattr(pair_icon, f"set_margin_{margin}")(7)
        pair_chip.append(pair_icon)
        pair_heading.append(pair_chip)
        pair_copy = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        pair_title = Gtk.Label(label=_("Pair a new device"), xalign=0, wrap=True)
        pair_title.add_css_class("heading")
        pair_copy.append(pair_title)
        pair_hint = Gtk.Label(label=_("Type the 4-digit PIN that Moonlight shows on the other device."), xalign=0, wrap=True)
        pair_hint.add_css_class("dim-label")
        pair_copy.append(pair_hint)
        pair_heading.append(pair_copy)
        pair_card.append(pair_heading)

        pin_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.pair_entry_line = pin_line
        # One field drawn as four boxes: native editing, paste, selection and
        # screen-reader behavior stay those of a normal entry.
        self.pair_entry = Gtk.Entry()
        self.pair_entry.set_input_purpose(Gtk.InputPurpose.DIGITS)
        self.pair_entry.set_input_hints(Gtk.InputHints.NO_SPELLCHECK)
        self.pair_entry.set_placeholder_text("0000")
        self.pair_entry.set_alignment(0.5)
        self.pair_entry.set_width_chars(6)
        self.pair_entry.set_max_width_chars(9)
        self.pair_entry.set_hexpand(False)
        self.pair_entry.add_css_class("brp-code-entry")
        self.pair_entry.add_css_class("brp-pin-entry")
        self.pair_entry.update_property(
            [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
            [_("Pairing PIN"), _("Enter the four digits shown by Moonlight on the other computer.")],
        )
        self.pair_entry.connect("activate", lambda _entry: self.pair_with_entered_pin())
        self.pair_entry.connect("changed", lambda _entry: self._on_pair_entry_changed())
        pin_line.append(self.pair_entry)
        self.guest_pair_button = _create_overview_action_button(_("Approve"), lambda _button: self.pair_with_entered_pin(), primary=True)
        self.guest_pair_button.set_label(_("Approve"))
        self.guest_pair_button.add_css_class("brp-primary")
        self.guest_pair_button.update_property(
            [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
            [_("Approve this device"), _("Send the PIN shown on the other device to finish pairing")],
        )
        pin_line.append(self.guest_pair_button)
        self.pair_spinner = Adw.Spinner(visible=False, valign=Gtk.Align.CENTER)
        pin_line.append(self.pair_spinner)
        pair_card.append(pin_line)
        self.pair_status_label = Gtk.Label(xalign=0, wrap=True, accessible_role=Gtk.AccessibleRole.STATUS)
        self.pair_status_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.pair_status_label.add_css_class("caption")
        # Polite live region: the waiting state, a result or an error is read out.
        pair_card.append(self.pair_status_label)
        self._pair_feedback = ""
        self._pair_feedback_kind = ""
        self._pairing_busy = False

        # The discovery code is the fallback, and says so.
        self.pin_display_label = Gtk.Label(label="—" * BRP_DISCOVERY_CODE_LENGTH)
        self.pin_display_label.add_css_class("monospace")
        self.pin_display_label.set_selectable(True)

        copy_btn = Gtk.Button()
        copy_btn.set_child(create_icon_widget("brp-edit-copy-symbolic", size=16))
        copy_btn.add_css_class("flat")
        copy_btn.set_valign(Gtk.Align.CENTER)
        copy_btn.set_tooltip_text(_("Copy code"))
        copy_btn.update_property(
            [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
            [_("Copy code"), _("Copy this PC's discovery code to the clipboard")],
        )
        copy_btn.connect("clicked", lambda b: self.copy_field_value("pin"))

        fallback_row = Adw.ActionRow(
            title=_("Search code"),
            subtitle=_("In Big Remote Play on the other PC, choose Find by code. This is not the pairing code."),
            use_markup=False,
        )
        fallback_row.set_title_lines(0)
        fallback_row.set_subtitle_lines(0)
        set_row_icon(fallback_row, "brp-dialog-password-symbolic")
        pin_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        pin_box.append(self.pin_display_label)
        pin_box.append(copy_btn)
        fallback_row.add_suffix(pin_box)
        fallback = Adw.ExpanderRow(title=_("This PC did not appear in the list?"), use_markup=False)
        fallback.add_row(fallback_row)
        pair_card.append(boxed_rows(fallback))

        # Play over the internet is a sidebar destination; Share does not
        # repeat it. When this computer is reachable that way, the group below
        # says how, while sharing.
        # While sharing: the private addresses another computer can really use,
        # read from the VPN clients (never a guessed or public address).
        self.internet_access_group = RowGroup(title=_("Available over the internet"))
        self.internet_access_group.set_description(_("The other person picks this computer under Connect. If it is not listed, send them the connection information."))
        self.internet_access_group.set_visible(False)
        self._internet_worker = Worker()
        # Without a VPN: the game ports this computer asked the router for, checked.
        self.direct_access_group = RowGroup(title=_("Over the internet without a VPN"))
        self.direct_access_group.set_visible(False)
        self._router_worker = Worker()
        # Opening and closing run on different threads, one at a time. ``_router_wanted`` is
        # read under the lock: an opening asked for before sharing stopped opens nothing after.
        self._router_lock = threading.Lock()
        self._router_wanted = False
        self._router_ports_open: dict[tuple[int, str], float] = {}  # what the router accepted, and until when
        self._router_addresses: set[str] = set()  # of this computer when it opened them; a network can change it
        self._router_renew = 0

        # Register PIN for updates.
        self.field_widgets["pin"] = {"label": self.pin_display_label, "real_value": "", "revealed": True}

        overview_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        overview_body.append(hero)
        self.share_controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.share_controls.append(game_group)
        # The picture settings are stated on the page, so nobody has to open a
        # sheet to learn what they are about to send; below pairing, as detail.
        self.quality_card = self._create_quality_card()

        # While sharing, these controls decide nothing: the session is running
        # with the values it started with. The page states what is being sent
        # instead of showing a form that cannot be applied.
        self.session_summary_row = Adw.ActionRow(title=_("Sharing now"), subtitle=_("Checking…"), use_markup=False)
        self.session_summary_row.set_title_lines(0)
        self.session_summary_row.set_subtitle_lines(0)
        set_row_icon(self.session_summary_row, "brp-host-symbolic")
        # The same measured state as Preferences → Audio, where Test and the details are.
        self.session_audio_row = Adw.ActionRow(title=_("Sound"), subtitle=_("Checking…"), use_markup=False, activatable=True)
        self.session_audio_row.set_subtitle_lines(0)
        set_row_icon(self.session_audio_row, "brp-audio-volume-high-symbolic")
        arrow = create_icon_widget("go-next-symbolic", size=16)
        arrow.set_valign(Gtk.Align.CENTER)
        self.session_audio_row.add_suffix(arrow)
        self.session_audio_row.connect("activated", lambda _row: self.view_stack.set_visible_child_name("config"))
        self.session_summary_box = boxed_rows(self.session_summary_row, self.session_audio_row)
        self.session_summary_box.set_visible(False)
        self.share_controls.append(self.session_summary_box)
        self.share_controls.append(self.overview_start_button)
        hero.append(self.share_controls)
        # A device asking to pair comes first: it waits for an answer here.
        from big_remote_play.host.pairing_requests import RequestTracker

        from .pairing_prompt import PairingRequestsGroup

        self._pair_tracker = RequestTracker()
        self._pair_dialog = None
        self._pair_answer_worker = Worker()
        self.pair_requests_group = PairingRequestsGroup(on_approve=self._open_pair_request, on_reject=self._reject_pair_request)
        overview_body.append(self.pair_requests_group)
        overview_body.append(pair_card)
        overview_body.append(pin_group)
        # Right under pairing: who is playing now, then where the other person
        # can reach it. "Connected now" is live sessions only; pairings are
        # listed separately below.
        overview_body.append(self._create_connected_devices_group())
        overview_body.append(self.internet_access_group)
        overview_body.append(self.direct_access_group)
        overview_body.append(self.quality_card)
        overview_body.append(self._create_paired_devices_overview())
        overview_page = Adw.Clamp(maximum_size=820, tightening_threshold=560)
        overview_page.set_child(overview_body)
        self.view_stack.add_titled_with_icon(overview_page, "overview", _("Overview"), "brp-host-symbolic")
        self._sync_pair_status()

        # Preferences: everyday groups first, each named for what it changes;
        # technical controls live in searchable sheets opened by intent. Every
        # setting has one home: what to share and Start stay on Overview.
        config_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        config_page.append(intro(_("How this computer shares"), _("Most people can keep the automatic choices."), "brp-preferences-symbolic"))
        self.quality_sheet = preferences_dialog(
            _("Image and capture"),
            [self.streaming_group, self.hardware_group],
            description=_(
                "This computer captures and encodes the game. Under Connect → Image, the other computer requests resolution, frame rate and video bitrate. The bitrate ceiling here limits a higher request; 0 adds no ceiling. Codec and HDR also depend on both computers. Changes apply when sharing starts again."
            ),
            height=640,
        )
        self.streaming_group.set_title(_("Automatic settings and video limit"))
        self.hardware_group.set_title(_("Screen, graphics card and encoding"))
        self.hardware_group.set_description(_("Automatic options below are chosen by Sunshine when sharing starts, not measurements of an active stream."))
        self.settings_dialogs = {_("Image and capture"): self.quality_sheet}
        network_title = _("Network and access")
        network_description = _("Keep router port forwarding off when using a VPN. Changes apply when sharing starts again.")
        self.advanced_group.set_title("")
        self.advanced_group.set_description("")
        network_sheet = preferences_dialog(network_title, [self.advanced_group], description=network_description, height=600)
        self.settings_dialogs[network_title] = network_sheet

        # 🖼 Picture and performance
        picture_group = Adw.PreferencesGroup(title=_("Picture and performance"))
        picture_group.add(
            action_row(_("Image and capture"), _("Automatic quality, screen, graphics card, capture method and video limit."), "brp-preferences-symbolic", lambda: self.quality_sheet.present(self))
        )
        _add_management_button(picture_group, _("Game Library"), _("Games the other device can start from Moonlight"), "brp-library-symbolic", self.open_game_library_dialog)
        config_page.append(picture_group)

        # 🔊 Sound
        audio_group.set_title(_("Sound"))
        config_page.append(audio_group)

        # 🖱 Mouse, keyboard and controllers
        input_group = self.input_priority.group
        input_group.set_title(_("Mouse, keyboard and controllers"))
        self.pointer_capture_row = Adw.ActionRow(title=_("Screen capture for the mouse pointer"), use_markup=False)
        self.pointer_capture_row.set_subtitle_lines(0)
        set_row_icon(self.pointer_capture_row, "brp-input-keyboard-symbolic")
        automatic_button = Gtk.Button(label=_("Use automatic"), valign=Gtk.Align.CENTER)
        automatic_button.update_property([Gtk.AccessibleProperty.DESCRIPTION], [_("Let Sunshine choose the screen capture again")])
        automatic_button.connect("clicked", lambda _button: self._clear_pointer_capture())
        self.pointer_capture_row.add_suffix(automatic_button)
        self._pointer_automatic_button = automatic_button
        input_group.add(self.pointer_capture_row)
        input_group.add(
            action_row(
                _("Touch controls"),
                _("Mouse, direct touch or an on-screen controller for phones and tablets"),
                "brp-input-gaming-symbolic",
                lambda: self.touch_controls.present(self),
            )
        )
        # The controller Sunshine makes for the other device's own controls.
        gamepad_labels = {
            "x360": _("Xbox 360 (works with the most games)"),
            "xone": "Xbox One",
            "xseries": "Xbox Series",
            "switch": "Nintendo Switch Pro",
            "auto": _("Automatic"),
        }
        self.gamepad_row = Adw.ComboRow(title=_("Controller type"), use_markup=False)
        self.gamepad_row.set_subtitle(_("What the other device's own controller is on this computer. Applies the next time sharing starts."))
        self.gamepad_row.set_subtitle_lines(0)
        self.gamepad_row.set_model(Gtk.StringList.new([gamepad_labels[value] for value in touch_control.GAMEPAD_TYPES]))
        self.gamepad_row.set_selected(touch_control.GAMEPAD_TYPES.index(touch_control.DEFAULT_GAMEPAD))
        set_row_icon(self.gamepad_row, "brp-input-gaming-symbolic")
        input_group.add(self.gamepad_row)
        self._sync_pointer_capture_row()
        config_page.append(input_group)

        # 🔐 Security and access
        security_group = Adw.PreferencesGroup(title=_("Security and access"))
        self.security_group = security_group
        self.credentials_state_row = Adw.ActionRow(title=_("Sunshine password"), subtitle=_("Checking…"), use_markup=False)
        self.credentials_state_row.set_subtitle_lines(0)
        set_row_icon(self.credentials_state_row, "brp-dialog-password-symbolic")
        self.credentials_save_button = Gtk.Button(label=_("Save in keyring"), valign=Gtk.Align.CENTER, visible=False)
        self.credentials_save_button.connect("clicked", lambda _button: self._persist_credentials())
        self.credentials_state_row.add_suffix(self.credentials_save_button)
        security_group.add(self.credentials_state_row)
        _add_management_button(security_group, _("Change Sunshine password"), _("Or reset it if it was forgotten"), "brp-dialog-password-symbolic", self.open_password_dialog)
        _add_management_button(security_group, _("Paired devices"), _("Allow, pause or remove devices that can connect"), "brp-client-symbolic", self.open_paired_devices_dialog)
        security_group.add(action_row(network_title, network_description, "brp-network-private-symbolic", lambda: network_sheet.present(self)))
        config_page.append(security_group)

        # ⚙ Advanced
        advanced_links = Adw.PreferencesGroup(title=_("Advanced"), description=_("Expert Sunshine settings that are rarely needed."))
        _add_management_button(advanced_links, _("Advanced server settings"), _("Codecs, network, capture and recovery tools"), "brp-preferences-symbolic", self.open_advanced_settings)
        _add_management_button(advanced_links, _("Server control panel"), _("Advanced settings in your browser (Sunshine)"), "brp-host-symbolic", self.open_sunshine_config)
        self.reset_group = Adw.PreferencesGroup()
        _add_management_button(self.reset_group, _("Reset to Defaults"), _("Every choice of these preferences goes back to automatic"), "brp-edit-undo-symbolic", self.on_reset_clicked)
        config_page.append(advanced_links)
        config_page.append(self.reset_group)
        self.view_stack.add_titled_with_icon(config_page, "config", _("Preferences"), "brp-preferences-symbolic")

        # Support: a help center first (checks and common problems), then the
        # live monitor, history and the technical tools.
        support_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        support_page.append(intro(_("Help and diagnostics"), _("Check this computer, or choose a problem to see what to try."), "brp-support-symbolic"))
        from big_remote_play.host import health_checks

        from .support_center import SupportCenter

        self.support_center = SupportCenter(
            gather=self._support_facts_job,
            on_attention=self._show_support_attention,
            actions={
                health_checks.ACTION_INSTALL: lambda: self._install_from_support(("sunshine",)),
                health_checks.ACTION_INSTALL_RECEIVER: lambda: self._install_from_support(("moonlight",)),
                health_checks.ACTION_START: lambda: (self.view_stack.set_visible_child_name("overview"), None if self.is_hosting else self.toggle_hosting(self.overview_start_button)),
                health_checks.ACTION_ALLOW_FIREWALL: lambda: self.on_configure_firewall_clicked(None),
                health_checks.ACTION_FIX_POINTER: self._fix_pointer_from_support,
                health_checks.ACTION_SAVE_KEYRING: self._persist_credentials,
                health_checks.ACTION_RETRY_KEYRING: self._retry_keyring,
                health_checks.ACTION_ENTER_PASSWORD: lambda: self.open_sunshine_credentials_dialog(),
                health_checks.ACTION_TRUST_CERTIFICATE: self._trust_new_certificate,
                health_checks.ACTION_TEST_AUDIO: lambda: (self.view_stack.set_visible_child_name("config"), self.on_test_audio_clicked(self.audio_test_button)),
                health_checks.ACTION_OPEN_LOG: lambda: self.open_logs_dialog(None),
                health_checks.ACTION_PAIR: lambda: (self.view_stack.set_visible_child_name("overview"), self.pair_entry.grab_focus()),
            },
        )
        support_page.append(self.support_center)
        # The live monitor (shown while sharing), then what happened before.
        support_page.append(self.perf_monitor)
        from .connection_history import ShareHistoryCard

        # Kept between sessions and app restarts, unlike the live chart above.
        self.share_history_card = ShareHistoryCard()
        self._history_sessions: dict[tuple[str, float], str] = {}
        self._history_writer = Worker()
        support_page.append(self.share_history_card)
        support_page.append(self.summary_box)
        support_page.append(server_tools_group)
        support_page.append(self._create_app_diagnostics_group())
        self.support_page = support_page
        self.view_stack.add_titled_with_icon(support_page, "support", _("Support"), "brp-support-symbolic")
        # Check this computer runs (read-only) when the window opens, when
        # sharing starts or stops and whenever Support is shown, so the
        # Support tab and the sidebar can say that something needs doing.
        self.view_stack.connect("notify::visible-child-name", lambda stack, _pspec: self._on_tab_changed(stack.get_visible_child_name()))

        self.perf_monitor.set_visible(False)
        content.append(self.view_stack)

        clamp.set_child(content)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        scroll.set_child(clamp)
        # The tabs share this scroller: each one opens at its beginning.
        self.view_stack.connect("notify::visible-child-name", lambda *_args: scroll.get_vadjustment().set_value(0))
        self.append(scroll)

    # ------------------------------------------------------------------
    # Game Window: choose one open game; only that window is sent.
    # ------------------------------------------------------------------
    def _create_game_window_selector(self, group: Adw.PreferencesGroup) -> None:
        from .network_common import Worker

        self._game_window_worker = Worker()
        self.game_window_expander = Adw.ExpanderRow(title=_("Game Window"), use_markup=False)
        self.game_window_expander.set_subtitle_lines(0)
        set_row_icon(self.game_window_expander, _SOURCE_ICONS["game_window"])
        self.game_window_expander.set_visible(False)

        self.game_window_refresh_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.game_window_refresh_button.add_css_class("flat")
        self.game_window_refresh_icon = create_icon_widget("brp-view-refresh-symbolic", size=16)
        self.game_window_refresh_button.set_child(self.game_window_refresh_icon)
        name_icon_button(self.game_window_refresh_button, _("Refresh"), _("Look again for open games"))
        self.game_window_refresh_button.connect("clicked", lambda _button: self.refresh_game_windows())
        self.game_window_expander.add_suffix(self.game_window_refresh_button)

        # Emulators and games the list does not recognise are still shareable.
        self.game_window_all_row = Adw.SwitchRow(title=_("Show all open windows"), subtitle=_("For games that are not listed, such as emulators."), use_markup=False)
        self.game_window_all_row.set_subtitle_lines(0)
        self.game_window_all_row.connect("notify::active", lambda *_args: self.refresh_game_windows())
        self.game_window_expander.add_row(self.game_window_all_row)
        group.add(self.game_window_expander)
        # The list follows games opening and closing only while it is visible.
        self.game_window_expander.connect("map", lambda *_args: self._sync_game_window_timer())
        self.game_window_expander.connect("unmap", lambda *_args: self._sync_game_window_timer())

    @staticmethod
    def _source_list_factory() -> Gtk.SignalListItemFactory:
        """Source choices with their icon: the icon reinforces, the name says it."""
        factory = Gtk.SignalListItemFactory()

        def show_selected(item, *_args) -> None:
            check = item.get_child().get_last_child()
            check.set_opacity(1.0 if item.get_selected() else 0.0)

        def setup(_factory, item) -> None:
            box = Gtk.Box(spacing=12)
            image = create_icon_widget(_SOURCE_ICONS["desktop"], size=16)
            image.set_valign(Gtk.Align.CENTER)
            box.append(image)
            # Long translations wrap instead of being cut.
            label = Gtk.Label(xalign=0, hexpand=True, wrap=True, max_width_chars=32)
            label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            box.append(label)
            # The current choice keeps its checkmark, as in every other list of the app.
            box.append(create_icon_widget("object-select-symbolic", size=16))
            item.set_child(box)
            item.connect("notify::selected", show_selected)

        def bind(_factory, item) -> None:
            image = item.get_child().get_first_child()
            position = item.get_position()
            key = _SOURCE_KEYS[position] if 0 <= position < len(_SOURCE_KEYS) else "desktop"
            set_icon(image, _SOURCE_ICONS[key])
            image.get_next_sibling().set_label(item.get_item().get_string())
            show_selected(item)

        factory.connect("setup", setup)
        factory.connect("bind", bind)
        return factory

    def _source(self) -> str:
        index = self.game_mode_row.get_selected()
        return _SOURCE_KEYS[index] if 0 <= index < len(_SOURCE_KEYS) else "desktop"

    def _shared_source(self) -> str:
        """What is shared now, or would be: a Sunshine started elsewhere never shows a game window alone."""
        if self.is_hosting and self._game_window_session is not None:
            return "game_window"
        source = self._source()
        return "desktop" if self.is_hosting and source == "game_window" else source

    def _select_source(self, key: str) -> None:
        self.game_mode_row.set_selected(_SOURCE_KEYS.index(key) if key in _SOURCE_KEYS else 0)

    def _sync_game_window_timer(self) -> None:
        wanted = self._source() == "game_window" and not self.is_hosting and not self._closed and self.game_window_expander.get_mapped()
        if wanted and self._game_window_timer_id is None:
            self._game_window_timer_id = GLib.timeout_add_seconds(_GAME_WINDOW_REFRESH_SECONDS, self._on_game_window_tick)
        elif not wanted and self._game_window_timer_id is not None:
            GLib.source_remove(self._game_window_timer_id)
            self._game_window_timer_id = None

    def _on_game_window_tick(self) -> bool:
        if not self._game_window_busy:
            self.refresh_game_windows(quiet=True)
        return True

    def refresh_game_windows(self, *, quiet: bool = False) -> None:
        """List open games off the GTK thread; the selection survives if the game is still open."""
        if self._closed or self._source() != "game_window" or self.is_hosting:
            return
        from big_remote_play.host import game_windows

        self._game_window_busy = True
        if not quiet:
            self.game_window_refresh_button.set_sensitive(False)
            self.game_window_refresh_button.set_child(Adw.Spinner())
            if not self._game_windows:
                self.game_window_expander.set_subtitle(_("Looking for open games…"))
        include_all = self.game_window_all_row.get_active()
        support = self._game_window_support
        names = self._steam_names

        def work():
            found_support = support or game_windows.capture_support()
            if not found_support.available:
                return found_support, None, names
            steam = names
            if steam is None:
                steam = {game["id"]: game["name"] for game in self.game_detector.detect_steam() if game.get("id")}
            return found_support, game_windows.refresh(found_support.backend, include_other_windows=include_all, steam_names=steam), steam

        self._game_window_worker.submit(work, self._show_game_windows, failed=self._show_game_window_failure)

    def _finish_game_window_refresh(self) -> None:
        self._game_window_busy = False
        self.game_window_refresh_button.set_sensitive(True)
        self.game_window_refresh_button.set_child(self.game_window_refresh_icon)

    def _show_game_window_failure(self, error: BaseException) -> None:
        _log.warning("Game Window: could not list windows: %s", error)
        self._finish_game_window_refresh()
        self._game_windows = []
        self._show_game_window_rows([], problem=(_("Could not read the open windows"), _("Select Refresh to try again.")))

    def _show_game_windows(self, result) -> None:
        from big_remote_play.host import game_windows

        support, windows, steam_names = result
        self._finish_game_window_refresh()
        self._game_window_support = support
        self._steam_names = steam_names
        if windows is None:
            self._game_windows = []
            self._game_window_key = ""
            self._show_game_window_rows([], problem=self._game_window_unavailable_text(support))
            return
        previous = self._game_window_key
        chosen = game_windows.reselect(previous, self._game_window_identity, windows)
        if previous and chosen is None:
            _log.info("Game Window: the chosen window is no longer open")
        self._game_windows = list(windows)
        self._game_window_key = chosen.key if chosen is not None else ""
        self._show_game_window_rows(self._game_windows)

    @staticmethod
    def _game_window_unavailable_text(support) -> tuple[str, str]:
        title = _("Game Window is not available here")
        if support.problem == "missing-packages":
            return title, _("Install these packages, then open Big Remote Play again: {packages}").format(packages=", ".join(support.missing))
        if support.problem == "sunshine-too-old":
            return title, _("It needs Sunshine {version} or newer, which can capture the private game screen. Update Sunshine, then open Big Remote Play again.").format(version="2026.516")
        if support.problem == "sandboxed":
            return title, _("It cannot see other apps' windows from inside the Flatpak sandbox. Use the native package.")
        return title, _("It needs KDE Plasma on Wayland, Big WindowMaker (X11 or Wayland), or another X11 desktop.")

    def _game_window_subtitle(self, item) -> str:
        tags = item.tags()
        if item.is_game and not (item.launch.wine or item.launch.proton):
            tags.append(_("Linux native"))
        if not item.is_game:
            tags.append(_("Not recognized as a game"))
        return " · ".join(tags)

    def _game_window_icon(self, item) -> Gtk.Widget:
        display = Gdk.Display.get_default()
        theme = Gtk.IconTheme.get_for_display(display) if display is not None else None
        if item.icon_name and theme is not None and theme.has_icon(item.icon_name):
            image = Gtk.Image(icon_name=item.icon_name, accessible_role=Gtk.AccessibleRole.PRESENTATION)
            image.set_pixel_size(32)
        else:
            image = create_icon_widget("brp-input-gaming-symbolic", size=18, css_class="brp-row-icon")
        image.set_valign(Gtk.Align.CENTER)
        return image

    def _show_game_window_rows(self, windows, *, problem: tuple[str, str] | None = None) -> None:
        """Replace the listed rows, keeping keyboard focus on the chosen game when possible."""
        shown = (problem, [(item.key, item.name, self._game_window_subtitle(item), item.details(), item.icon_name) for item in windows], self._game_window_key)
        if shown == self._game_window_shown:
            self._sync_game_window_summary()
            return
        self._game_window_shown = shown
        focus_key = ""
        root = self.get_root()
        focused = root.get_focus() if isinstance(root, Gtk.Window) else None
        for row in self._game_window_rows:
            if focused is not None and (focused is row or focused.is_ancestor(row)):
                focus_key = getattr(row, "_brp_game_window_key", "") or "empty"
            self.game_window_expander.remove(row)
        self._game_window_rows = []
        rows: list[Gtk.Widget] = []
        if problem is not None or not windows:
            title, subtitle = problem or (_("No game windows found"), _("Open the game you want to share, then select Refresh."))
            row = Adw.ActionRow(use_markup=False, title=title, subtitle=subtitle)
            row.set_title_lines(0)
            row.set_subtitle_lines(0)
            rows.append(row)
        group_leader = None
        for item in windows:
            row = Adw.ActionRow(use_markup=False, title=item.name, subtitle=self._game_window_subtitle(item))
            row.set_title_lines(2)
            row.set_subtitle_lines(0)
            row.set_tooltip_text(item.details())
            check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            if group_leader is None:
                group_leader = check
            else:
                check.set_group(group_leader)
            check.set_active(item.key == self._game_window_key)
            check.update_property([Gtk.AccessibleProperty.LABEL], [item.name])
            check.connect("toggled", self._on_game_window_toggled, item.key)
            # add_prefix places each new widget first: the choice reads [○] [icon] Name.
            row.add_prefix(self._game_window_icon(item))
            row.add_prefix(check)
            row.set_activatable_widget(check)
            row._brp_game_window_key = item.key
            rows.append(row)
        for row in rows:
            # Rows go above the "Show all open windows" switch.
            self.game_window_expander.add_row(row)
            self._game_window_rows.append(row)
        switch_focused = focused is not None and (focused is self.game_window_all_row or focused.is_ancestor(self.game_window_all_row))
        self._reorder_game_window_switch()
        if switch_focused:
            focused.grab_focus()
        elif focus_key:
            target = next((row for row in rows if getattr(row, "_brp_game_window_key", "") == focus_key), rows[0] if rows else None)
            if target is not None:
                target.grab_focus()
        self._sync_game_window_summary()

    def _reorder_game_window_switch(self) -> None:
        self.game_window_expander.remove(self.game_window_all_row)
        self.game_window_expander.add_row(self.game_window_all_row)

    def _on_game_window_toggled(self, check: Gtk.CheckButton, key: str) -> None:
        if not check.get_active():
            return
        self._game_window_key = key
        if self._game_window_shown is not None:
            self._game_window_shown = (*self._game_window_shown[:2], key)
        item = self._selected_game_window()
        if item is not None:
            self._game_window_identity = item.identity
            _log.info("Game Window: selected %s (pid %s)", item.name, item.window.pid)
        self._sync_game_window_summary()
        self._schedule_save_host_settings()

    def _selected_game_window(self):
        return next((item for item in self._game_windows if item.key == self._game_window_key), None)

    def _sync_game_window_summary(self) -> None:
        item = self._selected_game_window()
        support = self._game_window_support
        unavailable = support is not None and not support.available
        self.game_window_all_row.set_visible(not unavailable)
        self.game_window_refresh_button.set_visible(not unavailable)
        if unavailable:
            self.game_window_expander.set_subtitle(_("Not available"))
        elif item is not None:
            self.game_window_expander.set_subtitle(item.name)
        elif self._game_windows:
            self.game_window_expander.set_subtitle(_("Choose the game to share"))
        elif not self._game_window_busy:
            self.game_window_expander.set_subtitle(_("No game windows found"))
        self._sync_source_description()
        self._sync_start_availability()

    def _sync_source_description(self) -> None:
        if self._source() == "game_window":
            self.game_group.set_description(_("Only the chosen game is sent. The desktop, other windows and notifications stay on this computer."))
        else:
            self.game_group.set_description(_("Sharing the whole screen also shows notifications and other open windows."))

    def _sync_start_availability(self) -> None:
        """Game Window starts only with a chosen, still open game: nothing else is ever shared instead."""
        if self.is_hosting or not hasattr(self, "overview_start_button") or self.loading_bar.get_visible():
            return  # sharing, or starting: the start sequence owns the button and the status
        waiting = self._source() == "game_window" and self._selected_game_window() is None
        self.overview_start_button.set_sensitive(not waiting)
        if waiting:
            self.overview_status_label.set_label(_("Choose the game window to share."))
        else:
            self.overview_status_label.set_label(_("Choose a source, then start sharing."))

    def _game_window_spec(self, item):
        from big_remote_play.host.window_capture import Spec

        window = item.window
        return Spec(
            backend=window.backend,
            handle=window.handle,
            width=window.width,
            height=window.height,
            scale=window.scale,
            decoration=window.decoration,
            identity=item.identity,
            display=os.environ.get("DISPLAY", "") if window.backend == "x11" else "",
            name=item.name,
        )

    @staticmethod
    def _capture_start_error(reason: str) -> str:
        texts = {
            "portal-cancelled": _("The game window was not confirmed, so sharing did not start."),
            "different-window": _("The window chosen in the system dialog is not the selected game. Try again and choose the same game."),
            "portal-unavailable": _("This desktop cannot share a single window. Update KDE Plasma, or choose Full Desktop."),
            "window-closed": _("The game closed before sharing started. Open it again, then select Refresh."),
            "portal-closed": _("The game closed before sharing started. Open it again, then select Refresh."),
            "compositing-off": _("Window effects (compositing) are off, so the game cannot be shown on its own. Turn them on, then share again."),
        }
        return texts.get(reason, _("The private game screen could not start. Check that KDE Plasma (kwin_wayland) and the GStreamer plugins are installed."))

    @staticmethod
    def _capture_stop_text(reason: str) -> tuple[str, str]:
        if reason in ("window-closed", "portal-closed", "window-unknown"):
            return _("The game window closed"), _("Sharing stopped so nothing else on this computer is shown. Open the game again to share it.")
        if reason == "window-ambiguous":
            return _("Sharing stopped to protect your privacy"), _(
                "The game opened more than one window, so Big Remote Play could not tell which one to show. Close the extra window, then share again."
            )
        if reason == "compositing-off":
            return _("Sharing stopped to protect your privacy"), _("Window effects (compositing) are off, so the game cannot be shown on its own. Turn them on, then share again.")
        return _("Sharing stopped to protect your privacy"), _("The game window could no longer be captured on its own, so sharing stopped. Nothing else on this computer was shown.")

    def _watch_capture(self) -> None:
        """While Game Window is shared: stop everything as soon as its helper stops."""
        if self._capture_watch_id is None:
            self._capture_watch_id = GLib.timeout_add_seconds(1, self._check_capture)

    def _stop_capture_watch(self) -> None:
        if self._capture_watch_id is not None:
            GLib.source_remove(self._capture_watch_id)
            self._capture_watch_id = None

    def _check_capture(self) -> bool:
        from big_remote_play.host import window_capture

        if self._closed or not self.is_hosting or self._game_window_session is None:
            self._capture_watch_id = None
            return False
        process = self._capture_process
        if process is not None:
            process.poll()  # collects the helper once it exits
        state = window_capture.read_state()
        if window_capture.helper_running(state):
            self._follow_capture_phase(state or {})
            return True
        reason = str(state.get("reason") or "capture-failed") if state else "capture-failed"
        self._capture_watch_id = None
        _log.warning("Game Window: capture ended (%s); stopping the server", reason)
        heading, body = self._capture_stop_text(reason)
        self.stop_hosting()
        self.show_error_dialog(heading, body)
        return False

    def _follow_capture_phase(self, state: dict) -> None:
        """The game replaced its window (fullscreen, a new mode): say so while
        the helper finds it again; afterwards, give the new window the keyboard."""
        session = self._game_window_session
        if session is None:
            return
        phase = str(state.get("state") or "")
        if phase == session.get("phase"):
            return
        previous, session["phase"] = session.get("phase"), phase
        if phase == "waiting":
            self._show_game_closed(True)
            if getattr(self, "_playing_count", 0) > 0:
                # Someone is still (or again) connected: Moonlight usually
                # reconnects within the 15 s the helper looks for a new window,
                # so that connection is not a new one later. Open the game now.
                self.reopen_game()
            return
        if previous == "waiting":
            self._show_game_closed(False)
            self.show_toast(_("{game} is shared again").format(game=session.get("name") or _("Game Window")))
        if phase == "reacquiring":
            _log.info("Game Window: waiting for the game's new window")
            self._show_sharing_words()
            return
        game_pid = state.get("game_pid")
        audio = self.audio_session
        if isinstance(game_pid, int) and audio is not None and audio.follow_game(game_pid):
            # The game was opened again: its sound comes from the new process.
            _log.info("Game Window: the game's sound now follows its new process")
            if self.audio_watcher is not None:
                self.audio_watcher.request_check()
        handle = str(state.get("handle") or "")
        spec = session.get("spec")
        if spec is not None and handle and handle != spec.handle:
            from dataclasses import replace

            try:
                session["spec"] = replace(spec, handle=handle)
            except (TypeError, ValueError):
                pass
        self._show_sharing_words()

    def _show_game_closed(self, closed: bool) -> None:
        """Game Window: say that the game was closed, and how it comes back."""
        session = self._game_window_session
        closed = closed and session is not None and self.is_hosting
        recipe = session.get("relaunch") if closed and session is not None else None
        self.game_closed_row.set_visible(closed)
        self.game_reopen_row.set_visible(closed and recipe is not None)
        if closed:
            _log.info("Game Window: the game was closed; sharing goes on with an empty screen")
            self.game_closed_row.set_subtitle(
                _("Sharing goes on and shows nothing else. The game opens again by itself when a device connects.")
                if recipe is not None
                else _("Sharing goes on and shows nothing else. Open the game on this computer and it is shared again.")
            )
        if self.is_hosting:
            self._show_sharing_words()
        self._sync_attention_group()

    def reopen_game(self) -> None:
        """Start the closed game again; the capture shows its next window by itself."""
        session = self._game_window_session
        if self._closed or session is None or not self.is_hosting or session.get("phase") != "waiting":
            return
        name = session.get("name") or _("Game Window")
        recipe = session.get("relaunch")
        if recipe is None:
            self.show_toast(_("Sharing goes on and shows nothing else. Open the game on this computer and it is shared again."))
            return
        # One start at a time: a launcher that takes a while is not started twice.
        now = time.monotonic()
        if now - session.get("reopened_at", -_GAME_REOPEN_SECONDS) < _GAME_REOPEN_SECONDS:
            return
        session["reopened_at"] = now
        from big_remote_play.host import game_relaunch

        def work() -> None:
            started = game_relaunch.launch(recipe)
            GLib.idle_add(self._game_reopened, session, name, started)

        threading.Thread(target=work, daemon=True).start()

    def _game_reopened(self, session: dict, name: str, started: bool) -> bool:
        if self._closed or session is not self._game_window_session:
            return False  # sharing stopped or restarted meanwhile
        if started:
            self.show_toast(_("Launching {game}…").format(game=name))
        else:
            session.pop("reopened_at", None)
            self.show_toast(_("Could not open {game}. Open it on this computer to share it again.").format(game=name))
        return False

    def _create_app_diagnostics_group(self) -> Adw.PreferencesGroup:
        """Log switch, log cleanup and the config path, beside the other
        troubleshooting tools instead of in a separate settings window."""
        from big_remote_play.utils.logger import Logger

        group = Adw.PreferencesGroup()
        group.add_css_class("brp-rounded-group")
        group.set_title(_("Application diagnostics"))
        group.set_description(_("Only needed when reporting a problem."))

        verbose_row = Adw.SwitchRow(title=_("Detailed Logs"), subtitle=_("Enable verbose logging for debugging"))
        verbose_row.set_active(bool(self.config.get("verbose_logging", False)))

        def on_verbose(row, _param):
            enabled = row.get_active()
            self.config.set("verbose_logging", enabled)
            logger = Logger(force_new=True)
            logger.set_verbose(enabled)

        verbose_row.connect("notify::active", on_verbose)
        group.add(verbose_row)

        clear_row = Adw.ActionRow(title=_("Clear Logs"), subtitle=_("Remove old log files"))
        clear_button = Gtk.Button(label=_("Clear"), valign=Gtk.Align.CENTER)
        clear_button.add_css_class("destructive-action")
        clear_button.connect("clicked", lambda _button: (Logger().clear_old_logs(), self.show_toast(_("Old log files have been removed."))))
        clear_row.add_suffix(clear_button)
        clear_row.set_activatable_widget(clear_button)
        group.add(clear_row)

        path_row = Adw.ActionRow(use_markup=False, title=_("Configuration Directory"), subtitle=str(paths.CONFIG_DIR))
        path_row.set_subtitle_lines(2)
        copy_button = Gtk.Button(valign=Gtk.Align.CENTER)
        copy_button.set_child(create_icon_widget("brp-edit-copy-symbolic", size=16))
        copy_button.add_css_class("flat")
        name_icon_button(copy_button, _("Copy Path"))
        copy_button.connect("clicked", lambda _button: self._copy_text(str(paths.CONFIG_DIR), _("Path copied!")))
        path_row.add_suffix(copy_button)
        path_row.set_activatable_widget(copy_button)
        group.add(path_row)
        return group

    def _copy_text(self, text: str, message: str) -> None:
        display = Gdk.Display.get_default()
        if display is not None:
            display.get_clipboard().set(text)
        self.show_toast(message)

    # ── Automatic quality ────────────────────────────────────────────────────

    # Image and capture card: (id, label). Values come from the sheet's own rows.
    _QUALITY_FACTS = ("screen", "encoding", "limit", "compression", "priority", "hdr", "resolution")

    def _create_quality_card(self) -> Gtk.Box:
        """A compact summary of the next session's picture; the controls stay in the sheet."""
        from .components import icon_tile

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, accessible_role=Gtk.AccessibleRole.GROUP)
        card.add_css_class("card")
        card.add_css_class("brp-capture-card")
        card.update_property([Gtk.AccessibleProperty.LABEL], [_("Image and capture")])
        header = Gtk.Box(spacing=12)
        tile = icon_tile("brp-screen-capture-symbolic")
        header.append(tile)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        title = Gtk.Label(label=_("Image and capture"), xalign=0, wrap=True)
        title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        title.add_css_class("heading")
        titles.append(title)
        subtitle = Gtk.Label(label=_("Configured for the next sharing session"), xalign=0, wrap=True)
        subtitle.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        subtitle.add_css_class("caption")
        subtitle.add_css_class("dim-label")
        titles.append(subtitle)
        header.append(titles)
        self.quality_configure_button = Gtk.Button(label=_("Configure"), valign=Gtk.Align.CENTER)
        self.quality_configure_button.update_property(
            [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
            [_("Configure image and capture"), _("Screen, graphics card, encoding and video limit")],
        )
        self.quality_configure_button.connect("clicked", lambda _button: self._open_quality_sheet())
        header.append(self.quality_configure_button)
        card.append(header)

        # Facts as small tiles, two per line: an even grid at every width and in every language.
        facts = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, column_spacing=8, row_spacing=8)
        facts.set_min_children_per_line(1)
        facts.set_max_children_per_line(2)
        facts.set_focusable(False)
        titles_by_fact = {
            "screen": _("Screen"),
            "encoding": _("Encoding"),
            "limit": _("Video limit"),
            "compression": _("Compression"),
            "priority": _("Priority"),
            "hdr": _("HDR screen"),
            "resolution": _("Screen resolution"),
        }
        self.quality_facts: dict[str, tuple[Gtk.FlowBoxChild, Gtk.Label]] = {}
        for key in self._QUALITY_FACTS:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            box.add_css_class("brp-metric")
            # A modest natural width lets two tiles share a phone-width line; text wraps.
            name = Gtk.Label(label=titles_by_fact[key], xalign=0, wrap=True, max_width_chars=12)
            name.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            name.add_css_class("caption")
            name.add_css_class("dim-label")
            box.append(name)
            value = Gtk.Label(label="…", xalign=0, wrap=True, max_width_chars=12)
            value.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            value.add_css_class("heading")
            box.append(value)
            child = Gtk.FlowBoxChild(child=box, focusable=False)
            facts.append(child)
            self.quality_facts[key] = (child, value)
        card.append(facts)
        # Configured values, not measurements; and what this computer does not decide.
        note = Gtk.Label(label=_("The other computer asks for the resolution and frame rate when it connects."), xalign=0, wrap=True)
        note.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        note.add_css_class("caption")
        note.add_css_class("dim-label")
        card.append(note)
        return card

    def quality_fact(self, key: str) -> str:
        """The value a fact of the Image and capture card shows, or "" when hidden."""
        child, value = self.quality_facts[key]
        return value.get_label() if child.get_visible() else ""

    def _sync_quality_card(self) -> None:
        game_window = self._shared_source() == "game_window"
        limit = self.bandwidth_row.get_value()
        hdr = ""
        if not game_window and self._hdr_summary():
            hdr = _("Shared in SDR") if self.hdr_sdr_row.get_active() else _("Washed out on devices without HDR")
        resolution = ""
        if self.share_resolution_row.get_sensitive() and self._share_resolution():
            resolution = self._choice_text(self.share_resolution_row)
        values = {
            "screen": _("Only the game window") if game_window else self._choice_text(self.monitor_row),
            "encoding": _("Automatic") if self.auto_quality_row.get_active() else self._choice_text(self.gpu_row),
            "limit": _("No limit") if limit <= 0 else f"{limit:g} Mbps",
            "compression": _("HEVC or AV1 when supported") if self.codecs_row.get_active() else _("H.264 only"),
            # Automatic always uses the balanced priority: only a manual choice is news.
            "priority": "" if self.auto_quality_row.get_active() else self._choice_text(self.optimization_row),
            "hdr": hdr,
            "resolution": resolution,
        }
        for key, text in values.items():
            child, label = self.quality_facts[key]
            child.set_visible(bool(text))
            label.set_label(text)
        self.quality_card.update_property([Gtk.AccessibleProperty.DESCRIPTION], [self._quality_summary()])

    def _open_quality_sheet(self) -> None:
        sheet = getattr(self, "quality_sheet", None)
        if sheet is not None:
            sheet.present(self)

    def _monitor_metrics(self) -> tuple[int, int, int]:
        """Pixel size and refresh rate of this computer's first display."""
        try:
            display = Gdk.Display.get_default()
            monitors = display.get_monitors() if display is not None else None
            monitor = monitors.get_item(0) if monitors is not None and monitors.get_n_items() else None
            if monitor is not None:
                width, height = physical_size(monitor)
                # get_refresh_rate() is in milli-Hz.
                return width, height, round((monitor.get_refresh_rate() or 60000) / 1000)
        except Exception as exc:  # noqa: BLE001 - the default size below serves a screen that cannot be read
            _log.debug(f"Cannot read monitor metrics: {exc}")
        return 1920, 1080, 60

    def _apply_auto_quality(self, force: bool = False) -> None:
        """Derive the picture settings from this machine, once per hardware change."""
        width, height, refresh = self._monitor_metrics()
        wireless = auto_quality.wireless_link()
        current_signature = auto_quality.signature(
            "sunshine-native-auto-v2",
            auto_quality.encoder_index(self.available_gpus),
            len(self.available_gpus),
            width,
            height,
            refresh,
            wireless,
        )
        settings = self.config.get("host", {})
        settings = settings if isinstance(settings, dict) else {}
        unchanged = settings.get("auto_signature") == current_signature
        if not force and (not self.auto_quality_row.get_active() or unchanged):
            self._auto_signature = settings.get("auto_signature", current_signature)
            self._sync_quality_controls()
            return

        defaults = auto_quality.host_defaults(gpus=self.available_gpus, refresh_hz=refresh, height=height, wireless=wireless)
        self._auto_signature = current_signature
        self.gpu_row.set_selected(next((i for i, gpu in enumerate(self.available_gpus) if gpu["encoder"] == "auto"), defaults["gpu_index"]))
        # Sunshine probes the actual encoder and codec capabilities. Let the
        # connecting PC request picture settings; a host display does not define
        # the guest's bandwidth ceiling or stream frame rate.
        # The video ceiling is an independent user limit, even in automatic mode.
        self.optimization_row.set_selected(1)
        self.codecs_row.set_active(True)
        self.wifi_row.set_active(defaults["wifi_mode"])
        self.platform_row.set_selected(0)  # Automatic: the session type decides.
        self._sync_quality_controls()
        self._schedule_save_host_settings()

    def _quality_summary(self) -> str:
        limit = self.bandwidth_row.get_value()
        cap = _("No video bitrate ceiling") if limit <= 0 else _("Video limit: {mbps:g} Mbps").format(mbps=limit)
        mode = _("Automatic capture and encoding") if self.auto_quality_row.get_active() else _("Manual capture and encoding")
        shown = _("Game Window") if self._shared_source() == "game_window" else self._choice_text(self.monitor_row)
        screen = _("Screen: {value}").format(value=shown)
        quality = _("{mode} · {limit}").format(mode=mode, limit=cap)
        hdr = self._hdr_summary() if self._shared_source() != "game_window" else ""
        return f"{screen} · {quality}" + (f" · {hdr}" if hdr else "")

    def _none_waiting_message(self, message: str) -> str:
        """Moonlight refuses to pair while the computer is "in a game": say why."""
        if getattr(self.perf_monitor, "connections", None):
            return _(
                "Another device is playing now, and Moonlight pairs only when nobody is playing: the new device shows “The computer is currently in a game”. End the stream on the other devices, pair the new one, then connect them again. Pairing is needed only once."
            )
        return message

    def _pairing_blocked(self, result) -> bool:
        """Worker thread: no device is waiting because Sunshine has a stream open."""
        return result is not None and result.status == PIN_NONE_WAITING and bool(self.sunshine.running_app_id())

    def _explain_none_waiting(self, message: str, blocked: bool) -> None:
        if not blocked:
            # Said under the PIN field (it stays editable); a dialog only when
            # someone else's stream blocks pairing and there is a way out.
            if getattr(self.perf_monitor, "connections", None):
                self._set_pair_feedback(self._none_waiting_message(message), error=True)
            return
        self._show_pairing_busy(self.is_hosting)
        self._confirm_end_for_everyone(
            _(
                "No device is waiting for this code because a stream is open on this computer: the new device shows “The computer is currently in a game”. End the stream for everyone, then start pairing again on the new device and enter its new code here."
            )
        )

    def _show_pairing_busy(self, visible: bool) -> None:
        self.pair_busy_row.set_visible(visible)
        self.end_for_everyone_row.set_visible(visible)
        self._sync_attention_group()

    def _sync_attention_group(self) -> None:
        """Needs attention is shown only while one of its rows applies."""
        if not hasattr(self, "cursor_row"):
            return  # still being built
        rows = (
            self.game_closed_row,
            self.pair_busy_row,
            self.sunshine_password_row,
            self.firewall_block_row,
            self.controller_remote_row,
            self.controller_local_row,
            self.controller_blocked_row,
            self.cursor_row,
            self.picture_row,
        )
        self.attention_group.set_visible(self.is_hosting and any(row.get_visible() for row in rows))

    def _on_pair_entry_changed(self) -> None:
        """Typing again after an error or a result starts over."""
        self.pair_entry.remove_css_class("error")
        if self._pair_feedback and not self._pairing_busy:
            self._pair_feedback = ""
            self._pair_feedback_kind = ""
            self._sync_pair_status()

    def _sync_pair_status(self) -> None:
        """The line under the PIN: what to do now, in words (never only a color)."""
        if not hasattr(self, "pair_status_label"):
            return
        label = self.pair_status_label
        for css in ("error", "success", "dim-label"):
            label.remove_css_class(css)
        waiting = list(self._pair_tracker.requests.values()) if hasattr(self, "_pair_tracker") else []
        if self._pair_feedback:
            text, kind = self._pair_feedback, self._pair_feedback_kind
        elif not self.is_hosting:
            text, kind = _("Start sharing first. Then choose this computer in Moonlight on the other device."), "dim-label"
        elif len(waiting) == 1:
            text, kind = _("{name} is waiting. Type the PIN it shows.").format(name=waiting[0].name), ""
        elif waiting:
            text, kind = (
                ngettext("{count} device is waiting. Approve each one from its request above.", "{count} devices are waiting. Approve each one from its request above.", len(waiting)).format(
                    count=len(waiting)
                ),
                "",
            )
        elif getattr(self, "_password_need", "") == "certificate":
            text, kind = _("Requests appear here once Sunshine's new certificate is trusted (see Needs attention)."), "dim-label"
        elif getattr(self, "_password_need", ""):
            # Without a working password Sunshine's waiting devices cannot be
            # read, so "waiting for a device" would be a guess.
            text, kind = _("Requests appear here once Sunshine's password works (see Needs attention). You can still type the PIN shown on the other device."), "dim-label"
        else:
            text, kind = _("Waiting for a device. On the other device, open Moonlight and choose this computer: it shows a PIN."), "dim-label"
        label.set_label(text)
        if kind:
            label.add_css_class(kind)
        ready = self.is_hosting and not self._pairing_busy
        self.guest_pair_button.set_sensitive(ready)
        self.pair_entry.set_sensitive(self.is_hosting)

    def _retry_keyring(self) -> None:
        """The person unlocked the keyring: read the saved password again (worker)."""
        self.credentials.retry()
        self._auto_create_paused = False
        self._credentials_need_keyring = False
        self._show_password_needed("")
        self._pair_busy_checking = False
        self._check_pairing_busy()

    def _trust_new_certificate(self) -> None:
        """Ask, then talk to the Sunshine that shows the new certificate."""
        from big_remote_play.host.health_checks import certificate_changed_texts, certificate_trust_condition

        from .network_common import confirm

        fingerprint = self.sunshine.refused_certificate
        if not fingerprint:
            self._schedule_support_check()
            return

        title, _detail, action = certificate_changed_texts(self.sunshine.refused_is_foreign)

        def trust() -> str:
            """Worker: why the certificate was not trusted, or ""."""
            if not self.sunshine.certificate_refused():
                return ""  # nobody shows it any more, or it is trusted by now
            if self.sunshine.refused_certificate != fingerprint:
                return title  # to yet another one, which the person has not seen
            return "" if self.sunshine.trust_certificate(fingerprint) else _("Could not save the server configuration.")

        def done(problem: str) -> None:
            if problem:
                self.show_toast(problem)
                return
            self._show_password_needed("")
            self._check_pairing_busy()
            self._schedule_support_check()

        confirm(
            self,
            _("Trust the new certificate?"),
            certificate_trust_condition(self.sunshine.refused_is_foreign) + " " + _("From then on, Sunshine's password is sent to the program that shows this certificate."),
            action,
            lambda: self._credentials_worker.submit(trust, done, keep_previous=True),
        )

    def _password_state(self) -> str:
        """Worker or GTK thread: why no password can be used now (memory only)."""
        from big_remote_play.utils.sunshine_credentials import KEYRING_UNRESPONSIVE

        if self.sunshine.refused_certificate:
            return "certificate"
        status = self.credentials.status()
        if status.rejected:
            return "rejected"
        if getattr(self, "_credentials_need_keyring", False):
            return "create"
        if status.keyring == KEYRING_UNRESPONSIVE:
            return "locked"
        return "missing"

    def _show_password_needed(self, state: str) -> None:
        """``""`` (nothing to ask), ``missing``, ``rejected``, ``create``, ``locked`` or ``certificate``."""
        from big_remote_play.host.health_checks import certificate_changed_texts

        texts = {
            "certificate": certificate_changed_texts(self.sunshine.refused_is_foreign),
            "missing": (
                _("Sunshine's password is needed to approve devices"),
                _("Enter it now, so a device is approved the moment you type its code. Otherwise Moonlight on the device may give up while you type it."),
                _("Enter Sunshine password"),
            ),
            "rejected": (
                _("Sunshine rejected the saved password"),
                _("Enter the current Sunshine user and password, so devices can be approved."),
                _("Enter Sunshine password"),
            ),
            "create": (
                _("Choose a password for sharing"),
                _("The system keyring is not available, so Big Remote Play cannot create one for you. Choose a password once; it works until you close Big Remote Play."),
                _("Choose password"),
            ),
            "locked": (
                _("The system keyring did not answer"),
                _("It may be locked. Unlock it and try again, or enter Sunshine's password for this session."),
                _("Enter Sunshine password"),
            ),
        }
        title, subtitle, action = texts.get(state, ("", "", ""))
        self._password_need = state
        self.sunshine_password_row.set_title(title)
        self.sunshine_password_row.set_subtitle(subtitle)
        self.sunshine_password_row.set_visible(bool(state))
        if action:
            self.sunshine_password_button.set_title(action)
        self.sunshine_password_button.set_visible(bool(state))
        self.keyring_retry_row.set_visible(state == "locked")
        self._sync_attention_group()
        self._sync_pair_status()

    @staticmethod
    def _firewall_network_label(kind: str) -> str:
        return {"local": _("the local network"), "zerotier": "ZeroTier", "tailscale": _("Tailscale or Headscale")}.get(kind, kind)

    def _show_firewall_report(self, report) -> None:
        blocked = bool(report is not None and report.blocks and self.is_hosting)
        if blocked and report is not None:
            networks = ", ".join(self._firewall_network_label(kind) for kind, ports in report.blocked.items() if ports)
            self.firewall_block_row.set_subtitle(
                _("{tool} is on and does not allow Sunshine's ports ({ports}) from {networks}. Devices there cannot connect until they are allowed.").format(
                    tool=report.tool, ports=", ".join(report.blocked_ports), networks=networks
                )
            )
        self.firewall_block_row.set_visible(blocked)
        self.firewall_allow_row.set_visible(blocked)
        self._sync_attention_group()

    def _check_firewall(self) -> None:
        """Read-only: whether this computer's firewall lets other computers reach Sunshine."""
        if not self.is_hosting:
            self._firewall_worker.cancel()
            self._show_firewall_report(None)
            return
        from big_remote_play.host.firewall_check import check_firewall

        base = self.sunshine.api_port - 1
        self._firewall_worker.submit(lambda: check_firewall(base), self._show_firewall_report, failed=lambda _error: self._show_firewall_report(None))

    def _show_controller_report(self, report) -> None:
        local = bool(report is not None and report.local and self.is_hosting)
        blocked = bool(report is not None and report.unusable and self.is_hosting)
        remote = controller_connection_text(report if self.is_hosting else None)
        if remote is not None:
            self.controller_remote_row.set_title(remote[0])
            self.controller_remote_row.set_subtitle(remote[1])
        self.controller_remote_row.set_visible(remote is not None)
        if local and report is not None:
            self.controller_local_row.set_subtitle(
                _(
                    "{controllers} is connected here. A game that uses one controller reads it instead of the controller of the person connecting. Unplug it while they play, or choose the “Sunshine” controller in the game's settings."
                ).format(controllers=", ".join(report.local))
            )
        if blocked and report is not None:
            self.controller_blocked_row.set_subtitle(
                _("Sunshine cannot create their virtual controller: this user cannot open {devices}. Restart this computer once after installing or updating Sunshine.").format(
                    devices=", ".join(report.unusable)
                )
            )
        self.controller_local_row.set_visible(local)
        self.controller_blocked_row.set_visible(blocked)
        self._sync_attention_group()

    # ------------------------------------------------------------------
    # The mouse pointer the other device does not see.
    # ------------------------------------------------------------------
    _POINTER_CAPTURES = ("kwin", "portal", "x11")

    def _pointer_capture(self) -> str:
        value = str(self.config.get("pointer_capture", "") or "")
        return value if value in self._POINTER_CAPTURES else ""

    @staticmethod
    def _session_capture() -> str:
        """The capture used when nothing else was chosen, for this kind of session.

        On X11 Sunshine prefers KMS (it has cap_sys_admin), which on a real
        X11 desktop (amdgpu, three monitors) streamed no mouse pointer even
        though its log said "Found cursor plane": a phone, which shows only
        the pointer drawn into the picture, saw none. X11 capture draws the
        pointer with XFixes; it costs more CPU (about 25 % of one core at
        1080p60 against 6 % for KMS there). Wayland keeps Sunshine's choice;
        Needs attention handles the KMS problems Sunshine reports there.
        """
        return "x11" if os.environ.get("XDG_SESSION_TYPE") == "x11" and os.environ.get("DISPLAY") else ""

    def _automatic_capture(self) -> str:
        """What Automatic means now: the pointer fix chosen before, else the session's."""
        return self._pointer_capture() or self._session_capture()

    def _pointer_capture_name(self, value: str) -> str:
        return {"kwin": _("KDE screen capture (KWin)"), "portal": _("Desktop screen capture (portal)"), "x11": _("X11 screen capture")}.get(value, _("Automatic"))

    def _check_cursor(self) -> None:
        """Read-only: does Sunshine's log say the pointer is missing from the picture?"""
        if not self.is_hosting:
            self._cursor_worker.cancel()
            self._show_cursor_report(None)
            return
        from big_remote_play.host.cursor_check import cursor_report

        index = self.platform_row.get_selected()
        configured = (self._capture_values[index] if 0 <= index < len(self._capture_values) else "") or self._automatic_capture()
        log_path = self.sunshine.config_dir / "sunshine.log"
        self._cursor_worker.submit(lambda: cursor_report(log_path, configured=configured), self._show_cursor_report, failed=lambda _error: self._show_cursor_report(None))

    def _show_cursor_report(self, report) -> None:
        self._cursor_report = report
        lost = bool(report is not None and report.lost and self.is_hosting and self._shared_source() != "game_window")
        if lost and report is not None:
            from big_remote_play.host.cursor_check import KMS_ON_X11

            if report.problem == KMS_ON_X11 and report.recommended:
                self.cursor_row.set_subtitle(
                    _("In this X11 session Sunshine uses KMS capture, which can leave the mouse pointer out of the picture: a phone then shows no pointer at all. {capture} draws it.").format(
                        capture=self._pointer_capture_name(report.recommended)
                    )
                )
                self.cursor_fix_button.set_label(_("Use it"))
                self.cursor_fix_button.update_property([Gtk.AccessibleProperty.LABEL], [_("Use {capture}").format(capture=self._pointer_capture_name(report.recommended))])
            elif report.recommended:
                self.cursor_row.set_subtitle(
                    _(
                        "Sunshine reports that it cannot capture the pointer with its automatic screen capture. The mouse still works, but the other device may not see where it is. {capture} draws the pointer into the picture."
                    ).format(capture=self._pointer_capture_name(report.recommended))
                )
                self.cursor_fix_button.set_label(_("Use it"))
                self.cursor_fix_button.update_property([Gtk.AccessibleProperty.LABEL], [_("Use {capture}").format(capture=self._pointer_capture_name(report.recommended))])
            else:
                self.cursor_row.set_subtitle(_("Sunshine reports that it cannot capture the pointer. Support → Common problems explains what to try."))
        self.cursor_fix_button.set_visible(lost and report is not None and bool(report.recommended))
        self.cursor_row.set_visible(lost)
        if report is not None and report.no_picture:
            from big_remote_play.host.health_checks import no_picture_texts

            title, detail = no_picture_texts(report.import_failed)
            self.picture_row.set_title(title)
            self.picture_row.set_subtitle(detail)
        self.picture_row.set_visible(bool(report is not None and report.no_picture and self.is_hosting))
        self._sync_attention_group()

    def _apply_cursor_fix(self) -> None:
        report = getattr(self, "_cursor_report", None)
        if report is None or not report.recommended:
            return
        capture = report.recommended
        dialog = Adw.AlertDialog(
            heading=_("Show the mouse pointer"),
            body=_(
                "Sharing restarts with {capture}; devices playing now reconnect by themselves in a few seconds. You can go back to Automatic in Preferences → Mouse, keyboard and controllers."
            ).format(capture=self._pointer_capture_name(capture)),
        )
        if capture == "portal":
            dialog.set_body(dialog.get_body() + "\n\n" + _("The desktop asks once which screen to share; choose the same screen."))
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("restart", _("Restart sharing"))
        dialog.set_response_appearance("restart", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("restart")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response: str) -> None:
            if response != "restart":
                return
            self.config.set("pointer_capture", capture)
            self._sync_pointer_capture_row()
            self._show_cursor_report(None)
            self._restart_sharing()

        dialog.connect("response", on_response)
        dialog.present(self)

    def _restart_sharing(self) -> None:
        if not self.is_hosting or self.sharing_transition is not None:
            return
        self.picture_row.set_visible(False)
        self._restart_after_stop = True
        self.stop_hosting()

    def _clear_pointer_capture(self) -> None:
        self.config.set("pointer_capture", "")
        self._sync_pointer_capture_row()
        self.show_toast(_("Automatic screen capture is used the next time sharing starts."))

    def _sync_pointer_capture_row(self) -> None:
        if not hasattr(self, "pointer_capture_row"):
            return
        chosen = self._pointer_capture()
        capture = chosen or self._session_capture()
        self.pointer_capture_row.set_visible(bool(capture))
        button = getattr(self, "_pointer_automatic_button", None)
        if button is not None:
            button.set_visible(bool(chosen))
        if chosen:
            self.pointer_capture_row.set_subtitle(_("{capture}, chosen so the other device sees the mouse pointer.").format(capture=self._pointer_capture_name(capture)))
        elif capture:
            self.pointer_capture_row.set_subtitle(
                _("{capture}, used automatically in this X11 session so the other device, a phone too, sees the mouse pointer. Capture Method in Image and capture can choose another.").format(
                    capture=self._pointer_capture_name(capture)
                )
            )

    # ------------------------------------------------------------------
    # Security and access, and Support's checks.
    # ------------------------------------------------------------------
    def _show_credentials_state(self) -> bool:
        """GTK thread: where Sunshine's password is, in words (never the password)."""
        from big_remote_play.utils.sunshine_credentials import KEYRING_UNAVAILABLE, KEYRING_UNRESPONSIVE, LOCATION_FILE

        if self._closed or not hasattr(self, "credentials_state_row"):
            return False
        status = self.credentials.status()
        session_only = status.known and not status.persisted
        if status.rejected:
            text = _("Sunshine rejected the saved password. Enter the current one to approve devices.")
        elif session_only:
            text = _("Kept only until you close Big Remote Play: the system keyring did not save it.")
        elif status.persisted and status.location == LOCATION_FILE:
            # TRANSLATORS: {user} is the Sunshine administrator user name, such as "sunshine".
            text = _("No system keyring is available, so it is saved in a file only your user can read, for the user “{user}”. Devices are approved with their PIN alone.").format(user=status.user)
        elif status.persisted:
            # TRANSLATORS: {user} is the Sunshine administrator user name, such as "sunshine".
            text = _("Saved in the system keyring for the user “{user}”. Devices are approved with their PIN alone.").format(user=status.user)
        elif status.keyring == KEYRING_UNRESPONSIVE:
            text = _("The system keyring did not answer. It may be locked.")
        elif status.keyring == KEYRING_UNAVAILABLE:
            text = _("No system keyring is available. Enter the password once and it is saved in a file only your user can read.")
        else:
            text = _("Created and saved automatically the first time sharing starts.")
        self.credentials_state_row.set_subtitle(text)
        self.credentials_save_button.set_visible(session_only)
        return False

    def _persist_credentials(self) -> None:
        """Save the password held for this session in the keyring (worker)."""
        from big_remote_play.utils.secret_store import retry_keyring
        from big_remote_play.utils.sunshine_credentials import SAVED as saved

        retry_keyring()  # an explicit request: ask the keyring even after a timeout
        self.credentials_save_button.set_sensitive(False)

        def done(result) -> None:
            self.credentials_save_button.set_sensitive(True)
            self._report_credentials_saved(result in (saved, SAVED_LOCAL))

        self._credentials_worker.submit(self.credentials.persist, done, failed=lambda _error: done(""), keep_previous=True)

    def _support_facts_job(self) -> Callable[[], "Facts"]:
        """GTK thread: read the widgets now; return the worker job for Check this computer."""
        from big_remote_play.host.health_checks import gather_facts

        index = self.platform_row.get_selected()
        configured = (self._capture_values[index] if 0 <= index < len(self._capture_values) else "") or self._automatic_capture()
        encoders = tuple(str(gpu.get("label", "")) for gpu in self.available_gpus if gpu.get("encoder") not in (None, "", "auto", "software") and not gpu.get("gone"))
        sunshine, credentials = self.sunshine, self.credentials

        def job() -> "Facts":
            credentials.get()  # bounded; read once per session
            return gather_facts(sunshine=sunshine, credentials_status=credentials.status(), configured_capture=configured, encoders=encoders)

        return job

    def _show_support_attention(self, attention: list) -> None:
        """GTK thread: Support's tab (and, through the listeners, the sidebar) shows what needs doing."""
        if self._closed:
            return
        self.support_attention = tuple(attention)
        from .support_center import ATTENTION_ICON

        page = self.view_stack.get_page(self.support_page)
        if page is not None:
            page.set_needs_attention(bool(attention))
            # The count as a native badge; the words are on Support itself and
            # in the sidebar's tooltip and accessible description.
            page.set_badge_number(len(attention))
            page.set_icon_name(ATTENTION_ICON if attention else "brp-support-symbolic")
        for listener in list(self._attention_listeners):
            listener()

    def _schedule_support_check(self, seconds: int = 0) -> None:
        """Check this computer again soon (read-only), once, whatever page is open."""
        if self._support_check_id is not None:
            GLib.source_remove(self._support_check_id)

        def run() -> bool:
            self._support_check_id = None
            if not self._closed:
                self.support_center.refresh()
            return False

        self._support_check_id = GLib.timeout_add_seconds(seconds, run) if seconds else GLib.idle_add(run)

    def _install_from_support(self, component_ids: tuple[str, ...]) -> None:
        """Install a missing program in place (shared installer), then check again."""
        from .dependency_installer import InstallDialog

        if component_ids == ("sunshine",):
            description = _("To share this computer, Big Remote Play needs one more program. It installs it for you after asking for your password once.")
        else:
            description = _("To play from this computer, Big Remote Play needs one more program. It installs it for you after asking for your password once.")

        def ready() -> None:
            root = self.get_root()
            if hasattr(root, "check_system"):
                root.check_system()
            self._schedule_support_check()

        dialog = InstallDialog(component_ids, title=_("Let's get this computer ready"), description=description, on_ready=ready)
        self._support_install_dialog = dialog
        dialog.present(self)

    def _fix_pointer_from_support(self) -> None:
        report = getattr(self, "_cursor_report", None)
        if report is not None and report.recommended:
            self._apply_cursor_fix()
            return
        self.view_stack.set_visible_child_name("overview")
        self._check_cursor()

    def _on_tab_changed(self, name: str | None) -> None:
        # A check already running elsewhere still finishes: the tab and the
        # sidebar need its answer even when Support is not open.
        if name == "support":
            self.support_center.refresh()
        if name == "config":
            self._show_credentials_state()

    def _check_controllers(self) -> None:
        """Read-only: what would keep the other computer's controller out of games here."""
        if not self.is_hosting:
            self._controllers_worker.cancel()
            self._show_controller_report(None)
            return
        from big_remote_play.host.controllers import controller_report

        self._controllers_worker.submit(controller_report, self._show_controller_report, failed=lambda _error: self._show_controller_report(None))

    def _pairing_upkeep(self, ask_who_waits: bool = True) -> tuple[int | None, str, list | None, dict[str, str]]:
        """Worker: the open app, whether devices can be approved, who is waiting.

        With working credentials it also cancels pairing requests the device
        abandoned, which would otherwise refuse its next attempt, and returns
        the requests still waiting with a name a person recognizes.
        """
        app_id = self.sunshine.running_app_id()
        # The process can run without serving yet (a screen picker waiting
        # for an answer, an encoder probe that hangs): the page must not say
        # that devices can connect then.
        self._api_reachable = app_id is not None or self.sunshine._api_is_reachable()
        if not ask_who_waits:
            return app_id, "", None, {}
        credentials = self._get_sunshine_creds() or self._create_sunshine_credentials()
        # ``None`` means "could not be read": requests on screen stay as
        # they are; only an answer from Sunshine can say nobody waits.
        if not credentials:
            return app_id, self._password_state(), None, {}
        pending, status = self.sunshine.pending_pairings(credentials)
        if status == 307:
            # Sunshine has no user yet, but the keyring already holds one of
            # ours (a save that finished after the person completed the
            # keyring's own prompt): give Sunshine exactly that user. No
            # existing Sunshine user can be replaced here.
            ok, _message = self.sunshine.create_user(*credentials)
            if ok:
                self._credentials_created = True
                _log.info("Created the Sunshine user from the password already in the keyring.")
                pending, status = self.sunshine.pending_pairings(credentials)
        if status == 401:
            # Not asked again every few seconds: a new password is needed.
            self.credentials.mark_rejected(credentials)
            return app_id, "" if self.credentials.cached() else "rejected", None, {}
        if status == 200:
            self.credentials.mark_accepted(credentials)
        if status == 200 and pending and self.sunshine.discard_abandoned_pairings(credentials):
            pending, status = self.sunshine.pending_pairings(credentials)
        if status != 200 or pending is None:
            return app_id, "certificate" if self.sunshine.refused_certificate else "", None, {}
        pending = list(pending)
        from big_remote_play.host.pairing_requests import friendly_name

        known = getattr(self, "_pair_tracker", None)
        names = {item.pairing_id: friendly_name(item, self.perf_monitor._display_name) for item in pending if known is None or item.pairing_id not in known.requests}
        return app_id, "", pending, names

    def _create_sunshine_credentials(self) -> tuple[str, str] | None:
        """Worker: give a Sunshine that has no user yet one, kept in the keyring.

        Only when Sunshine says no user exists (a first start) and the keyring
        really answers: an existing Sunshine user is never replaced, and a
        password nobody could recover is never created. The user is
        ``sunshine`` with a long random password the person never needs to
        know; Share → Preferences → Security and access changes it.
        """
        import secrets

        from big_remote_play.utils.secret_store import SecretServiceMissing, SecretStore, SecretStoreTimeout, SecretStoreUnavailable
        from big_remote_play.utils.sunshine_credentials import SUNSHINE_PASSWORD_KEY, save_sunshine_credentials

        if getattr(self, "_credentials_created", False) or getattr(self, "_auto_create_paused", False) or getattr(self, "_sunshine_has_user", False):
            return None
        _pending, status = self.sunshine.pending_pairings(None)
        if status == 401:
            # A user exists (one we do not know the password of). Asking again
            # every upkeep only filled Sunshine's log with "not authorized";
            # the next start of sharing asks once more.
            self._sunshine_has_user = True
            return None
        if status != 307:
            return None
        store = SecretStore()
        user, password = DEFAULT_SUNSHINE_USER, secrets.token_urlsafe(24)
        if not store.is_available():
            return self._create_sunshine_user_locally(user, password)
        # The keyring first, Sunshine second: a lookup can "succeed" after the
        # person cancelled the keyring's creation prompt, so only a password
        # the keyring really kept may become Sunshine's.
        try:
            save_sunshine_credentials(user, password, conf_path=self._get_sunshine_conf_path(), secret_store=store)
        except SecretStoreTimeout:
            # Its own prompt may still be open. Not asked again by itself
            # (that would open a new prompt every minute): "Try the keyring
            # again" resumes it.
            from big_remote_play.utils.sunshine_credentials import KEYRING_UNRESPONSIVE

            self._auto_create_paused = True
            self.credentials.note_keyring(KEYRING_UNRESPONSIVE)
            return None
        except SecretServiceMissing:
            # No keyring in this session (Window Maker, wlmaker…): a private
            # file keeps it, so devices are still approved with the PIN alone.
            return self._create_sunshine_user_locally(user, password)
        except (OSError, SecretStoreUnavailable):
            # A keyring that is there but refused (its prompt dismissed) is
            # not replaced by a file: the person chooses a password instead.
            self._credentials_need_keyring = True
            return None
        self._credentials_created = True
        if not self._may_have_created_user(user, password):
            try:
                store.clear(SUNSHINE_PASSWORD_KEY)  # never keep a password Sunshine does not use
            except SecretStoreUnavailable:
                pass
            return None
        self._credentials_need_keyring = False
        self.credentials.adopt_saved(user, password)
        _log.info("Created the Sunshine user for this computer; its password is in the keyring.")
        return user, password

    def _may_have_created_user(self, user: str, password: str) -> bool:
        """Worker: create Sunshine's first user; False only when Sunshine is known not to have it.

        A lost answer may hide a user that was created, whose password nobody
        else has. If it was not, the next upkeep creates it from the saved one.
        """
        ok, _message = self.sunshine.create_user(user, password)
        return ok or self.sunshine.pending_pairings((user, password))[1] in (200, 0)

    def _create_sunshine_user_locally(self, user: str, password: str) -> tuple[str, str] | None:
        """Worker: first Sunshine and no keyring at all; the owner-only file first, Sunshine second."""
        if not self.credentials.save_local(user, password):
            self._credentials_need_keyring = True
            return None
        self._credentials_created = True
        if not self._may_have_created_user(user, password):
            self.credentials.forget_local()  # never keep a password Sunshine does not use
            return None
        self._credentials_need_keyring = False
        _log.info("Created the Sunshine user for this computer; no keyring exists, its password is in a private file.")
        return user, password

    def _check_pairing_busy(self, *, ask_who_waits: bool = True) -> None:
        """Show the way out when an open stream would block pairing (off the GTK thread)."""
        if not self.is_hosting:
            self._pair_busy_worker.cancel()
            self._pair_busy_checking = False
            self._nobody_waited = False
            self._show_pairing_busy(False)
            self._show_password_needed("")
            return
        if getattr(self, "_pair_busy_checking", False) or getattr(self, "_ending_for_everyone", False):
            return
        self._pair_busy_checking = True

        def apply(result) -> None:
            self._pair_busy_checking = False
            app_id, password, pending, names = result
            if ask_who_waits:
                self._nobody_waited = pending == []
            self._show_server_answering(getattr(self, "_api_reachable", True))
            self._show_pairing_busy(self.is_hosting and bool(app_id))
            self._show_password_needed(password if self.is_hosting else "")
            if not self.is_hosting:
                self._end_pair_requests()
            elif pending is not None:
                self._update_pair_requests(pending, names)

        def failed(_error) -> None:
            self._pair_busy_checking = False

        self._pair_busy_worker.submit(lambda: self._pairing_upkeep(ask_who_waits), apply, failed=failed)

    # ------------------------------------------------------------------
    # Pairing requests: shown by themselves, answered here.
    # ------------------------------------------------------------------
    def _update_pair_requests(self, pending, names: dict[str, str] | None = None) -> None:
        events = self._pair_tracker.update(pending, names)
        for request in events.expired:
            # Nobody answered in time: the request is cancelled, never left open.
            self._pair_answer_worker.submit(lambda pairing_id=request.pairing_id: self.sunshine.cancel_pairing(pairing_id, self._get_sunshine_creds()), lambda _ok: None, keep_previous=True)
            self.show_toast(_("The connection request from {name} expired.").format(name=request.name))
        for request in (*events.gone, *events.expired):
            if self._pair_dialog is not None and self._pair_dialog.request.pairing_id == request.pairing_id:
                self._pair_dialog.force_close()
                self._pair_dialog = None
                if request in events.gone:
                    self.show_toast(_("{name} stopped waiting.").format(name=request.name))
        self.pair_requests_group.show_requests(self._pair_tracker.requests.values())
        if events.new and not self._pairing_busy:
            # A new device is waiting: an earlier attempt's result no longer applies.
            self._pair_feedback = ""
            self._pair_feedback_kind = ""
        self._sync_pair_status()
        if events.new:
            self._announce_pair_request(events.new[0])

    def _announce_pair_request(self, request) -> None:
        """Open the request at once; outside the window, a desktop notification too."""
        root = self._root_window()
        if root is not None and not root.is_active():
            application = root.get_application()
            if application is not None:
                from gi.repository import Gio

                notification = Gio.Notification.new(_("A computer wants to connect"))
                notification.set_body(_("{name} wants to play on this computer. Open Big Remote Play to approve it.").format(name=request.name))
                # Clicking it brings the request back, even after "Not now".
                self._install_pairing_action(application)
                notification.set_default_action("app.show-pairing-request")
                notification.set_priority(Gio.NotificationPriority.HIGH)
                application.send_notification("brp-pairing-request", notification)
        if self._pair_dialog is None:
            self._open_pair_request(request)

    def _install_pairing_action(self, application) -> None:
        from gi.repository import Gio

        if application.lookup_action("show-pairing-request") is not None:
            return
        action = Gio.SimpleAction.new("show-pairing-request", None)
        action.connect("activate", lambda *_args: self.show_waiting_request())
        application.add_action(action)

    def show_waiting_request(self) -> None:
        """Bring the window and the oldest waiting request to the front."""
        root = self._root_window()
        if root is None or self._closed:
            return
        navigate = getattr(root, "navigate_to", None)
        if callable(navigate):
            navigate("host")
        self.view_stack.set_visible_child_name("overview")
        root.present()
        request = self._pair_tracker.oldest()
        if request is not None and self._pair_dialog is None:
            self._open_pair_request(request)
        elif request is None:
            self.pair_entry.grab_focus()

    def _open_pair_request(self, request) -> None:
        from .pairing_prompt import PairingRequestDialog

        if self._pair_dialog is not None:
            if self._pair_dialog.request.pairing_id == request.pairing_id:
                return
            self._pair_dialog.force_close()
        dialog = PairingRequestDialog(request, on_approve=lambda pin, item=request: self._approve_pair_request(item, pin), on_reject=lambda item=request: self._reject_pair_request(item))
        dialog.connect("closed", lambda closed: self._pair_dialog_closed(closed))
        self._pair_dialog = dialog
        dialog.present_for(self)

    def _pair_dialog_closed(self, dialog) -> None:
        if self._pair_dialog is dialog:
            self._pair_dialog = None
            # Answered: the next device that is still waiting is asked at once.
            # "Not now" leaves the others on the page instead.
            if getattr(dialog, "_answered", False):
                GLib.idle_add(self._prompt_next_request)

    def _prompt_next_request(self) -> bool:
        if self._closed or self._pair_dialog is not None or not self.is_hosting:
            return False
        request = self._pair_tracker.oldest()
        if request is not None:
            self._open_pair_request(request)
        return False

    def _approve_pair_request(self, request, pin: str) -> None:
        # Answered here: not announced again while Sunshine checks the PIN.
        self._pair_tracker.forget(request.pairing_id)
        self.pair_requests_group.show_requests(self._pair_tracker.requests.values())

        def checked(credentials) -> None:
            if credentials:
                self._send_pin_async(pin, credentials, request)
            else:
                self._send_pin_with_new_password(pin, request)

        self._credentials_worker.submit(self._get_sunshine_creds, checked, failed=lambda _error: checked(None), keep_previous=True)

    def _send_pin_with_new_password(self, pin: str, request, *, create: bool | None = None) -> None:
        """No saved password works: ask for one, then send the same PIN to the same request."""

        def cancelled() -> None:
            if request is not None and self.is_hosting:  # the device still waits
                self._pair_tracker.put_back(request)
                self.pair_requests_group.show_requests(self._pair_tracker.requests.values())
                self._sync_pair_status()

        self._set_pair_feedback("")
        self.open_sunshine_credentials_dialog(then=lambda auth: self._send_pin_async(pin, auth, request), cancelled=cancelled, create=create)

    def _reject_pair_request(self, request) -> None:
        self._pair_tracker.forget(request.pairing_id)
        self.pair_requests_group.show_requests(self._pair_tracker.requests.values())
        self._sync_pair_status()
        if self._pair_dialog is not None and self._pair_dialog.request.pairing_id == request.pairing_id:
            self._pair_dialog.force_close()

        def done(ok) -> None:
            self.show_toast(_("Request rejected. {name} was not allowed to connect.").format(name=request.name) if ok else _("Sunshine did not answer. The request ends by itself when it expires."))

        self._pair_answer_worker.submit(lambda: self.sunshine.cancel_pairing(request.pairing_id, self._get_sunshine_creds()), done, failed=lambda _error: done(False), keep_previous=True)

    def _end_pair_requests(self) -> None:
        """Sharing stopped: nothing is waiting any more."""
        self._pair_tracker.clear()
        self.pair_requests_group.clear()
        if self._pair_dialog is not None:
            self._pair_dialog.force_close()
            self._pair_dialog = None

    def open_sunshine_credentials_dialog(self, then: Callable[[tuple[str, str]], object] | None = None, *, cancelled: Callable[[], None] | None = None, create: bool | None = None) -> None:
        """Ask for Sunshine's user and password once, check them, keep them.

        ``then(credentials)`` runs on the GTK thread once they work, so an
        approval waiting for them continues by itself; ``cancelled()`` runs when
        the person closes it instead. With ``create`` (a
        Sunshine without any user and no keyring to create one silently) the
        person chooses the password instead. Checking and saving run on a
        worker: a slow or locked keyring never freezes the window, and a
        keyring that cannot save does not undo a working password.
        """
        if create is None:
            create = getattr(self, "_password_need", "") == "create"
        saved = self.credentials.cached()
        dialog = Adw.Dialog(title=_("Choose a password for sharing") if create else _("Sunshine password"))
        dialog.set_content_width(440)
        dialog.add_css_class("brp-dialog")
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        for edge in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{edge}")(20)
        intro_label = Gtk.Label(
            label=_("Sunshine, the program that shares this computer, needs an administrator password. You do not need to remember it for normal use.")
            if create
            else _("The user and password of Sunshine on this computer, the ones of its web panel. Asked only once."),
            wrap=True,
            xalign=0,
        )
        intro_label.add_css_class("dim-label")
        box.append(intro_label)
        group = Adw.PreferencesGroup()
        user_row = Adw.EntryRow(title=_("Sunshine User"), use_markup=False)
        user_row.set_text(saved[0] if saved else self.credentials.status().user or DEFAULT_SUNSHINE_USER)
        pass_row = Adw.PasswordEntryRow(title=_("Sunshine password"), use_markup=False)
        confirm_row = Adw.PasswordEntryRow(title=_("Confirm password"), use_markup=False, visible=create)
        from big_remote_play.utils.sunshine_credentials import KEYRING_UNAVAILABLE

        # Without a keyring it is kept in a file only this user can read.
        keyring_missing = self.credentials.status().keyring == KEYRING_UNAVAILABLE
        remember_row = Adw.SwitchRow(
            title=_("Remember on this computer"),
            subtitle=_("Kept in a file only your user can read, because no system keyring is available.") if keyring_missing else _("Kept in the system keyring."),
            active=True,
        )
        remember_row.set_subtitle_lines(0)
        for row in (user_row, pass_row, confirm_row, remember_row):
            group.add(row)
        box.append(group)
        status = Gtk.Label(xalign=0, wrap=True, visible=False, accessible_role=Gtk.AccessibleRole.ALERT)
        box.append(status)
        actions = Gtk.Box(spacing=12, halign=Gtk.Align.END)
        cancel = Gtk.Button(label=_("Cancel"))
        cancel.connect("clicked", lambda _button: dialog.close())
        save = Gtk.Button(label=_("Create") if create else _("Save"))
        save.add_css_class("suggested-action")
        spinner = Adw.Spinner(visible=False)
        actions.append(spinner)
        actions.append(cancel)
        actions.append(save)
        box.append(actions)
        toolbar.set_content(box)
        dialog.set_child(toolbar)
        dialog.set_default_widget(save)
        dialog.save_button = save  # for tests and assistive navigation

        def say(text: str, error: bool = True) -> None:
            status.set_label(text)
            status.set_visible(bool(text))
            (status.add_css_class if error else status.remove_css_class)("error")

        def busy(value: bool) -> None:
            save.set_sensitive(not value)
            spinner.set_visible(value)
            for row in (user_row, pass_row, confirm_row, remember_row):
                row.set_sensitive(not value)

        def finished(result) -> None:
            outcome, user, password, kept, remember = result
            if getattr(dialog, "_gone", False):
                return
            busy(False)
            if outcome == 200:
                dialog._gone = True
                dialog.close()
                self._credentials_need_keyring = False
                self._show_password_needed("")
                self._report_credentials_saved(kept, wanted=remember)
                self._refresh_paired_devices()
                if then is not None:
                    then((user, password))
            elif outcome == 401:
                say(_("Sunshine did not accept this user and password. Check them and try again."))
                pass_row.grab_focus()
            elif outcome == 307 and not create:
                dialog._gone = True
                dialog.close()
                self.open_sunshine_credentials_dialog(then, cancelled=cancelled, create=True)
            elif outcome == "create-failed":
                say(_("Sunshine did not accept the new password. Start sharing, then try again."))
            else:
                say(_("Sunshine did not answer. Start sharing first, then try again."))

        def work(user: str, password: str, remember: bool):
            if create:
                ok, _message = self.sunshine.create_user(user, password)
                # Without its answer, only the new password tells whether the user was created.
                if not ok and self.sunshine.pending_pairings((user, password))[1] != 200:
                    return "create-failed", user, password, False, remember
                outcome = 200
            else:
                outcome = self.sunshine.pending_pairings((user, password))[1]
            if outcome != 200:
                return outcome, user, password, False, remember
            # In memory first, then (bounded) in the keyring.
            kept = self._save_sunshine_creds(user, password, persist=remember)
            return 200, user, password, kept, remember

        def on_save(*_args) -> None:
            if not save.get_sensitive():
                return
            user, password = user_row.get_text().strip(), pass_row.get_text()
            if not user or not password:
                say(_("Enter the user and the password."))
                (pass_row if user else user_row).grab_focus()
            elif create and password != confirm_row.get_text():
                say(_("The passwords do not match."))
                confirm_row.grab_focus()
            else:
                say(_("Checking with Sunshine…"), error=False)
                busy(True)
                remember = remember_row.get_active()
                self._credentials_worker.submit(lambda: work(user, password, remember), finished, failed=lambda _error: finished((0, user, password, False, remember)), keep_previous=True)

        save.connect("clicked", on_save)
        for row in (user_row, pass_row, confirm_row):
            row.connect("entry-activated", on_save)

        # A result arriving after the sheet was closed changes nothing on screen.
        def closed(sheet) -> None:
            if not getattr(sheet, "_gone", False):
                sheet._gone = True
                if cancelled is not None:
                    cancelled()

        dialog.connect("closed", closed)
        self._credentials_dialog = dialog
        dialog.present(self)
        GLib.idle_add(lambda: (pass_row if (saved or create) else user_row).grab_focus() and False)

    def _confirm_end_for_everyone(self, body: str | None = None) -> None:
        from .network_common import confirm

        confirm(
            self,
            _("End the stream for everyone?"),
            body or _("Every device playing now is disconnected. Then start pairing again on the new device and enter its code here. Devices already paired can reconnect right after."),
            _("End for everyone"),
            self._end_for_everyone,
        )

    def _end_for_everyone(self) -> None:
        """Close Sunshine's open app (POST /api/apps/close) so Moonlight can pair."""
        if getattr(self, "_ending_for_everyone", False):
            return
        self._ending_for_everyone = True
        self.end_for_everyone_row.set_sensitive(False)

        def work() -> bool:
            credentials = self._get_sunshine_creds()
            if not credentials or not self.sunshine.close_app(auth=credentials):
                return False
            for _attempt in range(20):  # Sunshine runs the app's undo commands first
                if self.sunshine.running_app_id() == 0:
                    return True
                time.sleep(0.25)
            return False

        def done(ok) -> None:
            self._ending_for_everyone = False
            self.end_for_everyone_row.set_sensitive(True)
            if ok:
                self._show_pairing_busy(False)
                self.pair_entry.set_text("")
                self.pair_entry.grab_focus()
                self.show_toast(_("No stream is open now. Start pairing again on the new device."))
            else:
                self.show_error_dialog(_("The stream is still open"), _("Sunshine did not close it. Try again, or stop sharing and start it again."))

        def failed(_error) -> None:
            done(False)

        self._end_stream_worker.submit(work, done, failed=failed)

    def _share_resolution(self) -> str:
        index = self.share_resolution_row.get_selected()
        return self.share_resolution_values[index] if 0 <= index < len(self.share_resolution_values) else ""

    def _touch_context(self) -> dict[str, object]:
        """Main-thread facts for Touch controls: sharing, Game Window, the shared screen, Sunshine's settings."""
        from .sunshine_preferences import SunshineConfigManager

        try:
            sunshine_config = dict(SunshineConfigManager().config)
        except OSError:
            sunshine_config = {}
        return {"sharing": self.is_hosting, "game_window": self._shared_source() == "game_window", "output": self._streamed_output() or "", "sunshine_config": sunshine_config}

    def _streamed_output(self) -> str | None:
        """The screen the current session really captures, by this session's name for it.

        A Moonlight entry such as "02 - Monitor" streams its own screen, not
        the one chosen in Share. Sunshine runs the screen helper before every
        session, which records the screen in its report; the report of an
        earlier sharing session is ignored.
        """
        from big_remote_play.host.stream_display import read_client_report

        report = read_client_report()
        started = getattr(self, "_hosting_started_at", 0.0)
        if report is not None and report.screen and started and report.started_at >= started:
            # Sunshine names screens the kernel's way (DP-2); X11 may call it DisplayPort-1.
            session_names = {kernel: name for name, kernel in (getattr(self, "_kms_connectors", None) or {}).items()}
            return session_names.get(report.screen, report.screen)
        return self._shared_output()

    def _on_touch_controls_changed(self) -> None:
        self.input_priority.set_pause_touch(touch_control.priority_pauses_touch(self.touch_controls.effective_mode))
        self._schedule_save_host_settings()

    def _shared_output(self) -> str | None:
        index = self.monitor_row.get_selected()
        monitors = getattr(self, "available_monitors", [])
        return monitors[index][1] if 0 < index < len(monitors) and monitors[index][1] != "auto" else None

    def _hdr_summary(self) -> str:
        """One phrase when the shared screen is in HDR, from the last probe."""
        hdr_outputs = getattr(self, "_hdr_outputs", set())
        target = self._shared_output()
        if not hdr_outputs or (target is not None and target not in hdr_outputs):
            return ""
        if self.hdr_sdr_row.get_active():
            return _("HDR screen: shared in SDR")
        return _("HDR screen: colors will look washed out on devices without HDR")

    def _probe_hdr_outputs(self) -> None:
        """Which screens use HDR now (kscreen-doctor, off the GTK thread)."""

        def work() -> None:
            from big_remote_play.host.stream_display import StreamDisplay

            display = StreamDisplay()
            # A session that ended without Sunshine's "undo" is put back first.
            if not self.sunshine.is_running():
                display.restore()
            names = {output.name for output in display.outputs() if output.enabled and output.hdr}

            def apply() -> bool:
                self._hdr_outputs = names
                self._sync_quality_controls()
                return False

            GLib.idle_add(apply)

        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _choice_text(row) -> str:
        item = row.get_selected_item()
        return item.get_string() if item is not None else _("Automatic")

    def _sync_quality_controls(self) -> None:
        """Display configured values without claiming a live hardware measurement."""
        automatic = self.auto_quality_row.get_active()
        for row in (self.fps_row, self.gpu_row, self.platform_row, self.codecs_row, self.wifi_row, self.optimization_row):
            row.set_sensitive(not automatic)
        self.bandwidth_row.set_sensitive(True)
        # Game Window has its own private screen: the real monitors, their HDR
        # and resolution, and the capture method are not used.
        desktop_screen = self._shared_source() != "game_window"
        for row in (self.monitor_row, self.identify_monitors_row, self.hdr_sdr_row):
            row.set_sensitive(desktop_screen)
        if not desktop_screen:
            self.platform_row.set_sensitive(False)
        # Matching needs one known screen; Automatic lets Sunshine pick it.
        self.share_resolution_row.set_sensitive(desktop_screen and self.monitor_row.get_selected() > 0)
        self.redetect_row.set_visible(automatic)
        self.auto_quality_row.set_subtitle(_("Sunshine chooses compatible capture and encoding at startup. You can still set a video bitrate ceiling."))
        configured = [
            _("Screen: {value}").format(value=self._choice_text(self.monitor_row)),
            _("Graphics card: {value}").format(value=self._choice_text(self.gpu_row)),
            _("Capture: {value}").format(value=self._choice_text(self.platform_row)),
            _("Compression: HEVC/AV1 when supported") if self.codecs_row.get_active() else _("Compression: H.264 only"),
            _("Encoding priority: {value}").format(value=self._choice_text(self.optimization_row)),
            _("Error correction: {value}%").format(value=30 if self.wifi_row.get_active() else 20),
        ]
        self.auto_status_row.set_subtitle("\n".join(configured))
        self._sync_quality_card()

    def _monitor_identifier_specs(self) -> list[tuple[object, str, str, str]]:
        """Return connected GDK monitors with the numbers shown in the selector."""
        specs: list[tuple[object, str, str, str]] = []
        try:
            display = Gdk.Display.get_default()
            monitor_list = display.get_monitors() if display is not None else None
            if monitor_list is None:
                return specs
            for position in range(monitor_list.get_n_items()):
                monitor = monitor_list.get_item(position)
                if monitor is None:
                    continue
                connector = monitor.get_connector() or _("Unknown")
                number = next(
                    (index for index, (_label, value) in enumerate(self.available_monitors) if value == connector),
                    position + 1,
                )
                name = getattr(self, "_monitor_names", {}).get(connector) or _("Monitor / Display")
                specs.append((monitor, f"{number:02d}", name, connector))
        except Exception as exc:  # noqa: BLE001 - sharing works without the numbers on the screens
            _log.error("Error preparing monitor identifiers: %s", exc)
        return specs

    def _create_monitor_identifier_window(self, monitor, number: str, name: str, connector: str) -> Gtk.Window:
        monitor_title = f"{_('Monitor / Display')} {number}"
        window = Gtk.Window(title=monitor_title, decorated=False)
        root = self._root_window()
        if root is not None:
            application = root.get_application()
            if application is not None:
                window.set_application(application)

        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            hexpand=True,
            vexpand=True,
        )
        content.add_css_class("brp-monitor-identifier")

        number_label = Gtk.Label(label=number)
        number_label.add_css_class("brp-monitor-identifier-number")
        number_label.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [monitor_title],
        )
        content.append(number_label)

        name_label = Gtk.Label(label=name, wrap=True, justify=Gtk.Justification.CENTER)
        name_label.add_css_class("brp-monitor-identifier-name")
        content.append(name_label)

        connector_label = Gtk.Label(label=connector)
        connector_label.add_css_class("monospace")
        content.append(connector_label)

        close_button = Gtk.Button(label=_("Close"), halign=Gtk.Align.CENTER)
        close_button.connect("clicked", lambda *_args: self._close_monitor_identifiers())
        content.append(close_button)
        window.set_child(content)
        window.add_css_class("brp-monitor-identifier")

        click = Gtk.GestureClick()
        click.connect("released", lambda *_args: self._close_monitor_identifiers())
        window.add_controller(click)

        keys = Gtk.EventControllerKey()

        def close_on_escape(_controller, keyval, _keycode, _state) -> bool:
            if keyval == Gdk.KEY_Escape:
                self._close_monitor_identifiers()
                return True
            return False

        keys.connect("key-pressed", close_on_escape)
        window.add_controller(keys)
        window.fullscreen_on_monitor(monitor)
        window.present()
        return window

    def identify_monitors(self, *_args) -> None:
        self._close_monitor_identifiers()
        specs = self._monitor_identifier_specs()
        if not specs:
            self.show_toast(_("No connected monitor could be identified."))
            return
        self._monitor_identifier_windows = [self._create_monitor_identifier_window(monitor, number, name, connector) for monitor, number, name, connector in specs]
        self._monitor_identifier_timeout_id = GLib.timeout_add(5000, self._monitor_identifier_timeout)

    def _monitor_identifier_timeout(self) -> bool:
        self._monitor_identifier_timeout_id = None
        self._close_monitor_identifiers()
        return False

    def _close_monitor_identifiers(self) -> None:
        timeout_id = self._monitor_identifier_timeout_id
        self._monitor_identifier_timeout_id = None
        if timeout_id is not None:
            GLib.source_remove(timeout_id)
        windows, self._monitor_identifier_windows = self._monitor_identifier_windows, []
        for window in windows:
            window.close()

    def _show_direct_internet_guide(self) -> None:
        from .connection_guides import build_direct_internet_dialog

        build_direct_internet_dialog().present(self)

    def _on_auto_quality_toggled(self, *_args) -> None:
        if getattr(self, "loading_settings", False):
            return
        if self.auto_quality_row.get_active():
            self._apply_auto_quality(force=True)
        else:
            self._sync_quality_controls()
            self._schedule_save_host_settings()

    def _get_sunshine_conf_path(self) -> Path:
        return paths.SUNSHINE_CONF

    def _get_sunshine_creds(self) -> tuple[str, str] | None:
        """Worker thread only: may wait for the keyring (bounded) the first time."""
        return self.credentials.get()

    def _save_sunshine_creds(self, user: str, password: str, *, persist: bool = True) -> bool:
        """Worker thread only: use these verified credentials; True when the keyring kept them.

        Never touches GTK: the caller reports the outcome on the main loop
        with :meth:`_report_credentials_saved`.
        """
        try:
            return self.credentials.remember(user, password, persist=persist) in (SAVED, SAVED_LOCAL)
        except ValueError:
            return False

    def _credentials_saved_late(self) -> bool:
        if not self._closed:
            self.show_toast(_("Password saved in the system keyring."))
            self._show_credentials_state()
        return False

    def _report_credentials_saved(self, kept: bool, *, wanted: bool = True) -> None:
        """GTK thread: say where the password is, never what it is."""
        from big_remote_play.utils.sunshine_credentials import KEYRING_UNRESPONSIVE, LOCATION_FILE

        if kept and self.credentials.status().location == LOCATION_FILE:
            self.show_toast(_("Password saved in a file only your user can read. Devices are approved with their PIN alone."))
        elif kept:
            self.show_toast(_("Password saved in the system keyring."))
        elif wanted and self.credentials.status().keyring == KEYRING_UNRESPONSIVE:
            # Often KWallet's own "create a wallet" or unlock window is open:
            # finishing it still saves the password (see _credentials_saved_late).
            self.show_toast(_("The system keyring did not answer. It may be locked."))
        elif wanted:
            self.show_toast(_("The system keyring could not save the password. It works until you close Big Remote Play."))
        self._show_credentials_state()

    def _ensure_sunshine_config(self) -> None:
        """Read the saved credentials once, on a worker (also moves legacy plain-text ones)."""
        self._credentials_worker.submit(self.credentials.get, lambda _credentials: self._show_credentials_state(), failed=lambda _error: None, keep_previous=True)

    def pair_with_entered_pin(self) -> None:
        """Approve the device whose PIN was typed on the Pair a device card.

        Only the PIN is asked for. The PIN goes to the request Sunshine says
        is waiting (one request: that one; several: the person picks which;
        none: nothing is sent and the page says how to start pairing).
        Sunshine's password is asked for only when none works yet, once.
        """
        from big_remote_play.host.pairing_requests import valid_pin

        pin = valid_pin(self.pair_entry.get_text())
        if not pin:
            self.pair_entry.add_css_class("error")
            self.pair_entry.grab_focus()
            self._set_pair_feedback(_("Type the four digits shown on the other device."), error=True)
            return
        self.pair_entry.remove_css_class("error")
        if not self.is_hosting:
            self._set_pair_feedback(_("Start sharing first. Then choose this computer in Moonlight on the other device."), error=True)
            return
        if getattr(self, "_pairing_busy", False):
            return
        self._set_pairing_busy(True)
        self._set_pair_feedback(_("Checking the PIN with the other device… This can take a few seconds."))

        def finish(result) -> None:
            credentials, outcome, error, blocked = result
            self._set_pairing_busy(False)
            if self._closed:
                return
            if error:
                self._set_pair_feedback(_("Pairing failed. Sunshine did not answer; check that sharing is on and try again."), error=True)
            elif not credentials:
                self._set_pair_feedback("")
                self.open_sunshine_credentials_dialog(then=lambda _auth: self.pair_with_entered_pin())
            else:
                self._pin_outcome(pin, credentials, outcome, blocked)

        def submit():
            credentials = self._get_sunshine_creds()
            if not credentials:
                return None, None, "", False
            # A request the device abandoned would take this PIN.
            self.sunshine.discard_abandoned_pairings(credentials)
            outcome = self.sunshine.send_pin(pin, name=_("Other computer"), auth=credentials)
            if outcome.ok:
                self.credentials.mark_accepted(credentials)
            return credentials, outcome, "", self._pairing_blocked(outcome)

        self._pin_worker.submit(submit, finish, failed=lambda error: finish((None, None, str(error) or "error", False)))

    def _set_pairing_busy(self, busy: bool) -> None:
        from .network_common import take_lost_focus

        self._pairing_busy = busy
        self.guest_pair_button.set_sensitive(self.is_hosting and not busy)
        self.pair_spinner.set_visible(busy)
        self.pair_entry.set_editable(not busy)
        if not busy:
            take_lost_focus(self.guest_pair_button)

    def _set_pair_feedback(self, text: str, *, error: bool = False, success: bool = False) -> None:
        """One line under the PIN field; empty restores the waiting state."""
        self._pair_feedback = text
        self._pair_feedback_kind = "error" if error else "success" if success else ""
        self._sync_pair_status()

    def _pin_outcome(self, pin: str, auth, result, blocked: bool, request=None) -> None:
        """GTK thread: tell what Sunshine answered for a PIN (for ``request``, when one was chosen), keep the field ready."""
        if result.ok:
            self.pair_entry.set_text("")
            message = _("{name} can now play on this computer.").format(name=request.name) if request is not None else _("Paired. The other device can play now.")
            self._set_pair_feedback(message, success=True)
            self.show_toast(message)
            self._refresh_paired_devices()
        elif result.status == 401:
            self.credentials.mark_rejected(auth)
            other = self.credentials.cached()
            if other:  # a second saved password that Sunshine has not been asked about
                self._send_pin_async(pin, other, request)
                return
            self._show_password_needed("rejected")
            self._send_pin_with_new_password(pin, request)
        elif result.status == 307:
            self._send_pin_with_new_password(pin, request, create=True)
        elif result.status == PIN_CHOOSE:
            self._set_pair_feedback("")
            self._choose_pending_pairing(pin, auth, result.pending)
        elif result.status == PIN_NONE_WAITING:
            self._set_pair_feedback(
                _("No device is waiting. On the other device, open Moonlight, choose this computer and use the new PIN it shows."),
                error=True,
            )
            self._explain_none_waiting(result.message, blocked)
        else:
            # A wrong PIN: the device shows a new one after it fails. Keep the
            # field focused with the old digits selected, ready to type over.
            self._set_pair_feedback(result.message, error=True)
            self.pair_entry.grab_focus()
            self.pair_entry.select_region(0, -1)

    def _choose_pending_pairing(self, pin: str, credentials, pending) -> None:
        """Several computers are waiting: approve only the one the person picks."""
        from big_remote_play.host.pairing_requests import PairRequest, friendly_name

        group = Adw.PreferencesGroup()
        dialog = Adw.AlertDialog(heading=_("Which computer shows this code?"), body=_("Several computers are waiting to pair. Approve only the one that shows the code you entered."))
        dialog.add_response("cancel", _("Cancel"))
        dialog.set_close_response("cancel")

        def approve(item) -> None:
            dialog.close()
            request = self._pair_tracker.requests.get(item.pairing_id) or PairRequest(item.pairing_id, friendly_name(item), item.address, time.monotonic())
            self._pair_tracker.forget(item.pairing_id)
            self.pair_requests_group.show_requests(self._pair_tracker.requests.values())
            self._send_pin_async(pin, credentials, request)

        for item in pending:
            row = Adw.ActionRow(use_markup=False, title=item.name or _("Unnamed device"), subtitle=item.address, activatable=True)
            button = Gtk.Button(label=_("Pair"), valign=Gtk.Align.CENTER)
            button.add_css_class("suggested-action")
            button.connect("clicked", lambda _button, entry=item: approve(entry))
            row.add_suffix(button)
            row.set_activatable_widget(button)
            group.add(row)
        dialog.set_extra_child(group)
        dialog.present(self)

    def _send_pin_async(self, pin: str, auth, request=None) -> None:
        """Send a PIN off the GTK thread, to ``request`` when one was chosen, and report the outcome."""
        name = request.name if request is not None else _("Other computer")
        pairing_id = request.pairing_id if request is not None else None
        # Sunshine answers once the device has checked the PIN (up to about ten seconds).
        self._set_pairing_busy(True)
        self._set_pair_feedback(_("Checking the PIN with {name}…").format(name=name))

        def done(result) -> None:
            outcome, blocked = result
            self._set_pairing_busy(False)
            if self._closed:
                return
            self._pin_outcome(pin, auth, outcome, blocked, request)

        def work():
            if auth and pairing_id is None:
                self.sunshine.discard_abandoned_pairings(auth)
            outcome = self.sunshine.send_pin(pin, name=name, auth=auth, pairing_id=pairing_id)
            if outcome.ok:
                self.credentials.mark_accepted(auth)
            return outcome, self._pairing_blocked(outcome)

        def failed(_error) -> None:
            self._set_pairing_busy(False)
            self._set_pair_feedback(_("Pairing failed. Sunshine did not answer; check that sharing is on and try again."), error=True)

        # Each PIN keeps its own answer: two devices approved one after the
        # other both get their result.
        self._pin_worker.submit(work, done, failed=failed, keep_previous=True)

    def _create_connected_devices_group(self) -> Adw.PreferencesGroup:
        from big_remote_play.host.connection_notices import ConnectionNotices

        # One desktop notification per new session, from the same list.
        self._connection_notices = ConnectionNotices()
        self._notice_count = 0
        group = Adw.PreferencesGroup(title=_("Connected now"), description=_("Devices playing on this computer at this moment."))
        group.set_visible(False)
        self.connected_devices_group = group
        self.connected_devices_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.connected_devices_list.add_css_class("boxed-list")
        self.connected_devices_list.add_css_class("brp-boxed")
        nobody = Adw.ActionRow(title=_("No one is playing yet"), subtitle=_("When another device starts playing, it appears here with its connection quality."), use_markup=False)
        nobody.set_subtitle_lines(0)
        set_row_icon(nobody, "brp-client-symbolic")
        self.connected_devices_list.set_placeholder(nobody)
        group.add(self.connected_devices_list)
        # Who has the mouse and keyboard now (Host input priority).
        group.add(self.input_priority.status_box)
        # The same measurements as Support → monitoring, never a second probe.
        self.perf_monitor.add_listener(self._show_connected_devices)
        self.perf_monitor.add_listener(lambda infos: self.touch_controls.on_connections(len(infos)))
        self._show_connected_devices([])
        return group

    def _refocus_game_when_someone_joins(self, infos) -> None:
        """Game Window: a device started playing, so the game gets the focus back.

        Approving the device happened in this window; left like that, the
        other person's keys would reach Big Remote Play and many games run
        slowed down or muted while they are not the active window.
        """
        count = len([info for info in infos if info.connected])
        previous, self._playing_count = getattr(self, "_playing_count", 0), count
        if count != previous:
            self._render_stream_audio()
        # A device that leaves and comes back between two readings keeps the
        # count the same, but its session starts again: that is a new start.
        starts = {(info.device_name or "", float(info.started_at or 0.0)) for info in infos if info.connected}
        known, self._playing_starts = getattr(self, "_playing_starts", set()), starts
        session = self._game_window_session
        if session is not None and session.get("phase") == "waiting" and self.is_hosting and starts - known:
            # The game was closed and someone connects to play: open it again.
            self.reopen_game()
            return
        spec = session.get("spec") if session else None
        if count <= previous or spec is None or not self.is_hosting:
            return
        from big_remote_play.host.window_capture import activate_game

        threading.Thread(target=activate_game, args=(spec,), daemon=True).start()

    def _record_history(self, infos) -> None:
        """Keep what Connected now showed: a start when a device appears, an end when it leaves."""
        history = self.share_history_card.history
        now = time.time()
        current = {(info.device_name or "", float(info.started_at or 0.0)): info for info in infos if info.connected}
        started = [(key, info) for key, info in current.items() if key not in self._history_sessions]
        ended = [(key, record) for key, record in self._history_sessions.items() if key not in current]
        if not started and not ended:
            return
        for key, _record in ended:
            del self._history_sessions[key]
        pending_keys = [key for key, _info in started]
        for key in pending_keys:
            self._history_sessions[key] = ""  # claimed; the id arrives from the worker

        def work():
            for _key, record in ended:
                history.finish(record, ended_at=now)
            return [(key, history.start(info.device_name, started_at=info.started_at or now)) for key, info in started]

        def done(ids) -> None:
            for key, record in ids:
                if key in self._history_sessions:
                    self._history_sessions[key] = record
                else:
                    # It ended before its start was written: close it now.
                    self._history_writer.submit(lambda record=record: history.finish(record, ended_at=now), lambda _value: None, keep_previous=True)
            if self.share_history_card.get_mapped():
                self.share_history_card.refresh()

        self._history_writer.submit(work, done, keep_previous=True)

    def _announce_connections(self, infos) -> None:
        """A desktop notification for each device that just started playing."""
        for notice in self._connection_notices.update(infos):
            self._notice_count += 1
            title, body = self._connection_notice_text(notice)
            self._deliver_notification(f"brp-device-connected-{self._notice_count}", title, body)

    @staticmethod
    def _connection_notice_text(notice) -> tuple[str, str]:
        from big_remote_play.utils.connection_health import Transport

        from .connection_cards import transport_words

        # TRANSLATORS: desktop notification title; {name} is the other device's name.
        title = _("{name} connected").format(name=notice.device_name) if notice.device_name else _("A device connected")
        lines = []
        if notice.transport is not Transport.UNKNOWN:
            # TRANSLATORS: desktop notification line; {method} is Local network, Internet, Tailscale, ZeroTier or Headscale.
            lines.append(_("Connection: {method}").format(method=transport_words(notice.transport)))
        if notice.address:
            # TRANSLATORS: desktop notification line; {address} is an IP address such as 192.168.1.45.
            lines.append(_("IP address: {address}").format(address=notice.address))
        return title, "\n".join(lines) or _("A device started playing on this computer.")

    def _deliver_notification(self, notification_id: str, title: str, body: str) -> None:
        """Send one desktop notification; nothing about the device is logged."""
        root = self._root_window()
        application = root.get_application() if root is not None else None
        if application is None:
            return
        from gi.repository import Gio

        # The title is plain text by specification; the body holds only
        # our own words and a validated address, never a device's text.
        notification = Gio.Notification.new(title)
        notification.set_body(body)
        application.send_notification(notification_id, notification)

    def _show_connected_devices(self, infos) -> None:
        # With nobody playing or waiting, half the readings ask Sunshine who
        # waits and one in ten looks at the controllers again.
        self._quiet_readings = 0 if infos or not self.is_hosting else self._quiet_readings + 1
        self._check_pairing_busy(ask_who_waits=not self._nobody_waited or self._quiet_readings % 2 == 0)
        if infos or not self.is_hosting or self._quiet_readings % 10 == 1:
            self._check_controllers()
        addresses = frozenset(info.address for info in infos)
        if addresses != getattr(self, "_cursor_checked_for", frozenset()):
            # Someone joined or left: Sunshine logs the capture it opened,
            # and a picture its encoder cannot take shows a moment later.
            self._cursor_checked_for = addresses
            self._check_cursor()
            if addresses:
                GLib.timeout_add_seconds(8, lambda: self._check_cursor() and False)
        self._announce_connections(infos)
        if hasattr(self, "share_history_card") and (infos or self._history_sessions):
            self._record_history(infos)
        self._refocus_game_when_someone_joins(infos)
        update_device_cards(self.connected_devices_list, self._device_cards, infos, lambda: DeviceConnectionCard(margin=12))

    def _create_paired_devices_overview(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title(_("Paired devices"))
        self.paired_devices_overview_group = group
        self._paired_devices_overview_rows: list[Gtk.Widget] = []
        self._set_paired_devices_overview_message(
            _("Start sharing to show paired devices"),
            _("Paired devices appear here."),
        )
        return group

    def _clear_paired_devices_overview(self) -> None:
        group = getattr(self, "paired_devices_overview_group", None)
        if group is None:
            return
        for row in getattr(self, "_paired_devices_overview_rows", []):
            group.remove(row)
        self._paired_devices_overview_rows = []

    def _add_paired_devices_overview_row(self, row: Gtk.Widget) -> None:
        group = getattr(self, "paired_devices_overview_group", None)
        if group is None:
            return
        group.add(row)
        self._paired_devices_overview_rows.append(row)

    def _set_paired_devices_overview_message(self, title: str, subtitle: str) -> bool:
        self._clear_paired_devices_overview()
        row = Adw.ActionRow(use_markup=False, title=title, subtitle=subtitle)
        set_row_icon(row, "brp-client-symbolic")
        self._add_paired_devices_overview_row(row)
        return False

    def _add_manage_paired_devices_row(self) -> None:
        row = Adw.ActionRow(
            title=_("Manage paired devices"),
            subtitle=_("Disable or remove devices that should no longer connect."),
        )
        set_row_icon(row, "brp-preferences-symbolic")

        manage_button = Gtk.Button(label=_("Manage"))
        manage_button.set_valign(Gtk.Align.CENTER)
        manage_button.update_property(
            [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
            [_("Manage paired devices"), _("Open paired device management")],
        )
        manage_button.connect("clicked", self.open_paired_devices_dialog)
        row.add_suffix(manage_button)
        row.set_activatable_widget(manage_button)
        self._add_paired_devices_overview_row(row)

    def _unreadable_devices_row(self) -> Adw.ActionRow:
        row = Adw.ActionRow(title=_("The paired devices could not be read"), subtitle=_("Sunshine did not answer, or it does not accept the saved password."), use_markup=False)
        row.set_title_lines(0)
        row.set_subtitle_lines(0)
        set_row_icon(row, "dialog-warning-symbolic")
        button = Gtk.Button(label=_("Enter password"), valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda _button: self.open_sunshine_credentials_dialog())
        row.add_suffix(button)
        return row

    def _populate_paired_devices_overview(self, clients: list[dict[str, object]] | None) -> bool:
        if not self.is_hosting:
            return False
        self._clear_paired_devices_overview()

        if clients is None:
            self._add_paired_devices_overview_row(self._unreadable_devices_row())
            return False
        if not clients:
            row = Adw.ActionRow(
                title=_("No paired devices yet"),
                subtitle=_("Paired devices appear here."),
            )
            set_row_icon(row, "brp-client-symbolic")
            self._add_paired_devices_overview_row(row)
            return False

        for client in clients[:3]:
            name = str(client.get("name") or _("Unknown device"))
            enabled = bool(client.get("enabled", True))
            row = Adw.ActionRow(use_markup=False, title=name, subtitle=_("Can connect without a new PIN") if enabled else _("Blocked until enabled again"))
            set_row_icon(row, "brp-computer-symbolic")

            status = Gtk.Label(label=_("Allowed") if enabled else _("Blocked"))
            status.add_css_class("caption")
            status.add_css_class("heading")
            status.add_css_class("success" if enabled else "error")
            status.set_valign(Gtk.Align.CENTER)
            row.add_suffix(status)
            self._add_paired_devices_overview_row(row)

        remaining = len(clients) - 3
        if remaining > 0:
            row = Adw.ActionRow(
                title=ngettext("{count} more paired device", "{count} more paired devices", remaining).format(count=remaining),
                subtitle=_("Open management to view all paired devices."),
            )
            set_row_icon(row, "view-more-symbolic")
            self._add_paired_devices_overview_row(row)

        self._add_manage_paired_devices_row()
        return False

    def create_summary_box(self):
        self.summary_box = Adw.PreferencesGroup()
        self.summary_box.add_css_class("brp-rounded-group")
        self.summary_box.set_visible(True)
        self.diagnostics_expander = Adw.ExpanderRow()
        self.diagnostics_expander.set_title(_("Connection information"))
        self.diagnostics_expander.set_subtitle(_("Advanced: IP addresses for manual connection when automatic discovery fails."))
        self.diagnostics_expander.set_expanded(False)
        self.summary_box.add(self.diagnostics_expander)
        self.field_widgets = {}
        # Local LAN addresses are low-sensitivity and need sharing to connect, so
        # they show in clear; global (public) addresses stay masked behind the eye.
        for l, k, i, r in [
            (_("This computer"), "hostname", "brp-computer-symbolic", True),
            ("IPv4", "ipv4", "brp-address-symbolic", True),
            ("IPv6", "ipv6", "brp-address-symbolic", True),
            (_("Internet address (IPv4)"), "ipv4_global", "brp-network-transmit-receive-symbolic", False),
            (_("Internet address (IPv6)"), "ipv6_global", "brp-network-transmit-receive-symbolic", False),
        ]:
            self.create_masked_row(l, k, i, r)
        self.diagnostics_expander.connect(
            "notify::expanded",
            lambda row, _pspec: self.populate_summary_fields() if row.get_expanded() else None,
        )

    def _selected_audio_sink(self) -> str:
        names = getattr(self, "_audio_choice_names", [""])
        index = self.audio_output_row.get_selected()
        return names[index] if 0 <= index < len(names) else ""

    def _sync_audio_controls(self) -> None:
        # A chosen device is always heard here: Sunshine makes it the output.
        explicit = bool(self._selected_audio_sink())
        self.audio_play_here_row.set_sensitive(not explicit)
        if explicit:
            self.audio_play_here_row.set_subtitle(_("The chosen device plays the sound here too. Choose Automatic to share without playing it here."))
        else:
            self.audio_play_here_row.set_subtitle(_("When off, only the other computer hears the game."))

    def on_audio_mode_changed(self, row, _param):
        if self.loading_settings:
            return
        self._sync_audio_controls()
        if self.is_hosting:
            self.show_toast(_("Audio changes apply the next time you start sharing. The current output is unchanged."))
        self._schedule_save_host_settings()

    def load_audio_outputs(self):
        from big_remote_play.utils.audio import AudioManager

        if not hasattr(self, "audio_manager"):
            self.audio_manager = AudioManager()
        was_loading = self.loading_settings
        self.loading_settings = True
        try:
            self.audio_devices = self.audio_manager.get_passive_sinks()
            settings = self.config.get("host", {})
            desired = settings.get("audio_output_name", "") if isinstance(settings, dict) else ""
            if not isinstance(desired, str):
                desired = ""
            self._audio_choice_names = [""] + [dev["name"] for dev in self.audio_devices]
            labels = [_("Automatic — use the current output")] + [dev.get("description") or dev["name"] for dev in self.audio_devices]
            if desired and desired not in self._audio_choice_names:
                # Never silently redirect to the first remaining device.
                self._audio_choice_names.append(desired)
                labels.append(_("Unavailable: {device}").format(device=desired))
            self.audio_output_row.set_model(Gtk.StringList.new(labels))
            self.audio_output_row.set_selected(self._audio_choice_names.index(desired))
            self._sync_audio_controls()
        finally:
            self.loading_settings = was_loading

    def on_audio_output_changed(self, row, _param):
        if self.loading_settings:
            return
        self._sync_audio_controls()
        if self.is_hosting:
            self.show_toast(_("Audio changes apply the next time you start sharing. The current output is unchanged."))
        self._schedule_save_host_settings()

    def on_configure_firewall_clicked(self, _widget):
        """Say exactly which ports open, and for how long, first."""
        from big_remote_play.integration_contracts import BRP_DISCOVERY_UDP_PORT, sunshine_stream_ports, sunshine_web_ui_port

        from .network_common import confirm

        base = self.sunshine.api_port - 1
        try:
            ports = sunshine_stream_ports(base)
        except ValueError:
            self.show_error_dialog(_("Firewall Error"), _("The Sunshine port is outside the supported range."))
            return
        body = _(
            "The firewall will allow incoming TCP {tcp} and UDP {udp}, plus 5353/UDP (local discovery) and {search}/UDP (search code). The rule normally stays after a restart and applies to every network interface. The administration panel ({web}) stays closed."
        ).format(tcp=", ".join(map(str, ports["tcp"])), udp=", ".join(map(str, ports["udp"])), search=BRP_DISCOVERY_UDP_PORT, web=sunshine_web_ui_port(base))
        confirm(self, _("Allow Sunshine through the firewall?"), body, _("Allow"), self._configure_firewall, destructive=False)

    def _configure_firewall(self):
        self.show_toast(_("Configuring the firewall… Your password may be requested."))

        try:
            # Resolve the bundled script (installed /usr/share path, dev fallback)
            script_path = paths.script_path("configure_firewall.sh")

            if not os.path.exists(script_path):
                self.show_error_dialog(_("Error"), _("The firewall helper was not found: {path}").format(path=script_path))
                return

            # Run with pkexec
            cmd = ["pkexec", script_path, str(self.sunshine.api_port - 1)]

            def on_done(ok, out):
                if ok:
                    message = _("The firewall now allows Sunshine's ports.")
                    if "BRP_DATA UNTIL_RESTART=1" in out:
                        message += " " + _("These rules last until this computer restarts.")
                    self.show_toast(message)
                    self._check_firewall()
                else:
                    self.show_error_dialog(_("Firewall Error"), out if out else _("Execution failed or cancelled."))

            def run():
                try:
                    # Generous bound: pkexec waits on the user's polkit dialog.
                    res = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=300)
                    GLib.idle_add(on_done, res.returncode == 0, res.stdout + res.stderr)
                except Exception as e:  # noqa: BLE001 - the end of the worker is always reported
                    GLib.idle_add(on_done, False, str(e))

            threading.Thread(target=run, daemon=True).start()

        except Exception as e:  # noqa: BLE001 - told to the person
            self.show_toast(_("Error executing script: {error}").format(error=e))

    def create_masked_row(self, title: str, key: str, icon_name: str = "brp-text-x-generic-symbolic", default_revealed: bool = False) -> None:
        row = Adw.ActionRow()
        row.set_title(title)
        row.add_prefix(create_icon_widget(icon_name, size=16))

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_valign(Gtk.Align.CENTER)

        value_lbl = Gtk.Label(label="••••••" if not default_revealed else "")
        value_lbl.set_margin_end(8)
        value_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        value_lbl.set_max_width_chars(18)
        value_lbl.set_width_chars(1)

        eye_btn = Gtk.Button()
        eye_btn.set_child(create_icon_widget("brp-view-reveal-symbolic" if not default_revealed else "brp-view-conceal-symbolic", size=16))
        eye_btn.add_css_class("flat")
        name_icon_button(
            eye_btn,
            _("Hide {field}").format(field=title) if default_revealed else _("Reveal {field}").format(field=title),
            _("Show or hide the {field} value").format(field=title),
        )
        copy_btn = Gtk.Button()
        copy_btn.set_child(create_icon_widget("brp-edit-copy-symbolic", size=16))
        copy_btn.add_css_class("flat")
        name_icon_button(
            copy_btn,
            _("Copy {field}").format(field=title),
            _("Copy the {field} value to the clipboard").format(field=title),
        )

        box.append(value_lbl)
        box.append(eye_btn)
        box.append(copy_btn)
        row.add_suffix(box)
        self.diagnostics_expander.add_row(row)

        self.field_widgets[key] = {"label": value_lbl, "real_value": "", "revealed": default_revealed, "btn_eye": eye_btn, "title": title}
        eye_btn.connect("clicked", lambda b: self.toggle_field_visibility(key))
        copy_btn.connect("clicked", lambda b: self.copy_field_value(key))

    def toggle_field_visibility(self, key: str) -> None:
        field = self.field_widgets[key]
        field["revealed"] = not field["revealed"]
        title = field.get("title", _("Value"))
        field["btn_eye"].set_child(create_icon_widget("brp-view-conceal-symbolic" if field["revealed"] else "brp-view-reveal-symbolic", size=16))
        action_label = _("Hide {field}").format(field=title) if field["revealed"] else _("Reveal {field}").format(field=title)
        field["btn_eye"].set_tooltip_text(action_label)
        field["btn_eye"].update_property([Gtk.AccessibleProperty.LABEL], [action_label])
        field["label"].set_text(field["real_value"] if field["revealed"] else "••••••")

    def copy_field_value(self, key):
        if val := self.field_widgets[key]["real_value"]:
            display = Gdk.Display.get_default()
            if display is not None:
                display.get_clipboard().set(val)
            self.show_toast(_("Copied"))

    def toggle_hosting(self, button: Gtk.Widget) -> None:
        if self.sharing_transition is not None:
            return
        self.show_toast(_("Stop sharing") if self.is_hosting else _("Starting game sharing…"))
        if hasattr(self, "overview_start_button"):
            self.overview_start_button.set_sensitive(False)

        # Defer action slightly to allow UI to paint
        GLib.timeout_add(100, self._perform_toggle_hosting)

    def _perform_toggle_hosting(self) -> bool:
        if self.sharing_transition is not None:
            return False  # asked twice before the first one began
        if self.is_hosting:
            self.stop_hosting()
        else:
            self.start_hosting()
        return False

    def _describe_session(self) -> str:
        """What this PC is sending right now, in one line."""
        session = self._game_window_session
        if session is not None:
            source = _("Game Window: {game}").format(game=session.get("name") or _("Game Window"))
        elif self._source() == "game_window":
            source = _("Full Desktop")  # see _shared_source()
        else:
            source = self.game_mode_row.get_subtitle() or self._selected_source_name()
        return _("{source} · {quality}").format(source=source, quality=self._quality_summary())

    def _selected_source_name(self) -> str:
        item = self.game_mode_row.get_selected_item()
        get_string = getattr(item, "get_string", None)
        return str(get_string()) if callable(get_string) else _("Full Desktop")

    def sync_ui_state(self) -> None:
        from .network_common import turn_on_again

        self.perf_monitor.set_visible(self.is_hosting)
        session = self._game_window_session
        game_closed = self.is_hosting and session is not None and session.get("phase") == "waiting"
        if not game_closed and hasattr(self, "game_closed_row") and self.game_closed_row.get_visible():
            self._show_game_closed(False)
        self._sync_attention_group()
        self.paired_devices_overview_group.set_visible(self.is_hosting)
        self.connected_devices_group.set_visible(self.is_hosting)
        if not self.is_hosting:
            self._show_connected_devices([])
        # Running: state, not a form. Stopped: the choices that start it.
        for widget in (self.game_group, self.quality_card):
            widget.set_visible(not self.is_hosting)
        self.session_summary_box.set_visible(self.is_hosting)
        if hasattr(self, "audio_stream_row"):
            self._render_stream_audio()
        if self.is_hosting:
            self.session_summary_row.set_subtitle(self._describe_session())
            self.perf_monitor.set_connection_status("", _("Active - Waiting for Connections"), True)
            self.perf_monitor.start_monitoring()

            # Button State: Hosting -> Stop
            if hasattr(self, "overview_start_button"):
                self.overview_start_label.set_label(_("Stop sharing"))
                set_icon(self.overview_start_icon, "media-playback-stop-symbolic")
                self.overview_start_button.set_tooltip_text(_("Stop sharing"))
                self.overview_start_button.remove_css_class("suggested-action")
                self.overview_start_button.add_css_class("destructive-action")
                turn_on_again(self.overview_start_button)
                self.overview_start_button.update_property(
                    [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
                    [_("Stop sharing"), _("Stop sharing the game from this PC")],
                )
            if hasattr(self, "overview_status_label"):
                self._show_sharing_words()
            if hasattr(self, "overview_state_label"):
                self._set_state_pill(pgettext("sharing state", "Sharing"), "online")
            if hasattr(self, "guest_pair_button"):
                self.guest_pair_button.set_sensitive(True)

            self._lock_choices(True)

            if hasattr(self, "summary_box"):
                self.summary_box.set_visible(True)
                self.populate_summary_fields()

            self._refresh_paired_devices()
            self._refresh_internet_access()
            self._check_firewall()
            self._sync_router_ports()
        else:
            self._unanswered = 0
            self._end_pair_requests()
            self._check_cursor()
            self.perf_monitor.set_connection_status("Sunshine", _("Inactive"), False)
            self.perf_monitor.stop_monitoring()
            self._check_firewall()
            if hasattr(self, "internet_access_group"):
                self._internet_worker.cancel()
                self._internet_endpoints = []
                self.internet_access_group.set_visible(False)
            self._sync_router_ports()
            self.pin_code = None
            if hasattr(self, "overview_status_label"):
                self.overview_status_label.set_label(_("Choose a source, then start sharing."))
            if hasattr(self, "overview_state_label"):
                self._set_state_pill(_("Stopped"), "offline")

            self._hosting_started_at = None

            if hasattr(self, "field_widgets") and "pin" in self.field_widgets:
                self.field_widgets["pin"]["real_value"] = ""
                self.pin_display_label.set_text("—" * BRP_DISCOVERY_CODE_LENGTH)
            if hasattr(self, "summary_box"):
                self.summary_box.set_visible(True)
                self.populate_summary_fields()

            # Button State: Stopped -> Start
            if hasattr(self, "overview_start_button"):
                self.overview_start_label.set_label(_("Start sharing"))
                set_icon(self.overview_start_icon, "media-playback-start-symbolic")
                self.overview_start_button.set_tooltip_text(_("Start sharing"))
                self.overview_start_button.remove_css_class("destructive-action")
                self.overview_start_button.add_css_class("suggested-action")
                turn_on_again(self.overview_start_button)
                self.overview_start_button.update_property(
                    [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
                    [_("Start sharing"), _("Start sharing the game from this PC")],
                )
            if hasattr(self, "guest_pair_button"):
                self.guest_pair_button.set_sensitive(False)

            self._lock_choices(False)
            self._set_paired_devices_overview_message(
                _("Start sharing to show paired devices"),
                _("Paired devices appear here."),
            )
            self._sync_start_availability()
        self._sync_quality_controls()  # a Sunshine started elsewhere shares the desktop, whatever source is chosen
        self._sync_game_window_timer()
        self._sync_pair_status()
        self._show_transition()
        if self.sharing_transition is None and self._support_checked_hosting is not None and self._support_checked_hosting != self.is_hosting:
            # Sharing started or stopped: the pointer and firewall rows change.
            # Sunshine opens (and logs) its screen capture a few seconds in.
            self._schedule_support_check(8 if self.is_hosting else 0)
        if self.sharing_transition is None:
            self._support_checked_hosting = self.is_hosting
        self._announce_state()

    # ── without a VPN: the router's game ports ───────────────────────────
    def _sunshine_base_port(self) -> int:
        return self.sunshine.base_port

    def _sync_router_ports(self) -> None:
        """GTK thread: open (and keep renewing) or close the router's game ports."""
        from .network_common import loading_row

        wanted_before = self._router_wanted
        settled = self.is_hosting and self.sharing_transition is None  # never opened again while sharing stops
        self._router_wanted = settled and self.upnp_row.get_active() and self._game_window_session is None
        if not self._router_wanted:
            self._stop_router_renewal()
            self.direct_access_group.set_visible(False)
            self._router_worker.cancel()
            # The second case: turned off during a stop that failed.
            if wanted_before or (settled and self._router_ports_open):
                # Not a daemon: a window closed now must not leave the ports open.
                threading.Thread(target=self._close_router_ports).start()
            return
        self.direct_access_group.replace([loading_row(_("Asking the router to open the game ports…"))])
        self.direct_access_group.set_visible(True)
        self._router_worker.submit(self._open_router_ports, self._show_router_ports, failed=lambda _error: self._show_router_ports(None))
        if not self._router_renew:
            from big_remote_play.host.router_ports import RENEW_SECONDS

            self._router_renew = GLib.timeout_add_seconds(RENEW_SECONDS, self._renew_router_ports)

    def _renew_router_ports(self) -> bool:
        if self._closed or not self.is_hosting or not self.upnp_row.get_active():
            self._router_renew = 0
            return False
        self._router_worker.submit(self._open_router_ports, self._show_router_ports, failed=lambda _error: None)
        return True

    def _stop_router_renewal(self) -> None:
        if self._router_renew:
            GLib.source_remove(self._router_renew)
            self._router_renew = 0

    def _open_router_ports(self):
        """Worker: forward the game ports, read them back, and gather what decides if it works.

        ``None`` when sharing stopped, or the option was turned off, meanwhile.
        """
        from big_remote_play.host import router_ports
        from big_remote_play.host.firewall_check import check_firewall
        from big_remote_play.private_network.public_address import cached_public_addresses

        base = self._sunshine_base_port()
        with self._router_lock:
            if not self._router_wanted:
                return None
            wanted = router_ports.wanted_ports(base)
            earlier = [port for port in self._router_ports_open if port not in wanted]
            if earlier:  # Sunshine moved to another port
                self._close_forwards(earlier)
            outcome = router_ports.open_ports(wanted, earlier=frozenset(self._router_addresses))
            until = time.time() + router_ports.LEASE_SECONDS
            self._router_ports_open.update(dict.fromkeys((*outcome.asked, *outcome.opened), until))
            if outcome.address:
                self._router_addresses.add(outcome.address)
        public = ""
        try:
            public = cached_public_addresses().ipv4
        except Exception:  # noqa: BLE001 - the address is left out
            public = ""
        blocked: tuple[str, ...] = ()
        try:
            report = check_firewall(base)
            blocked = tuple(report.blocked.get("local", ())) if report.blocked else ()
        except Exception:  # noqa: BLE001 - a check that cannot run claims nothing
            blocked = ()
        return outcome, public, blocked, self._domain_for(outcome.state.external_ip)

    @staticmethod
    def _domain_for(address: str) -> str:
        """A domain set up in Big Remote Play that leads to this address, for Moonlight by name."""
        import socket

        from big_remote_play.private_network.headscale_server import SetupStore

        if not address:
            return ""
        try:
            domain = SetupStore().load().domain
            return domain if domain and address in {item[4][0] for item in socket.getaddrinfo(domain, None, socket.AF_INET)} else ""
        except (OSError, ValueError):
            return ""

    def _close_router_ports(self) -> None:
        """Worker: remove only the forwards Big Remote Play made for this computer.

        Ports the router may still have open are told and stay remembered: the
        next time sharing stops tries again.
        """
        with self._router_lock:
            if self._router_wanted or not self._router_ports_open:
                return
            try:
                self._close_forwards(list(self._router_ports_open))
            except Exception as exc:  # noqa: BLE001 - the ports left open are told below
                _log.warning("Router ports not removed: %s", exc)
            GLib.idle_add(self._tell_ports_left_open, tuple(self._router_ports_open))

    def _close_forwards(self, ports: list[tuple[int, str]]) -> None:
        """Worker, holding the router lock: close these, and forget those closed or past their time."""
        from big_remote_play.host import router_ports

        left = router_ports.close_ports(ports, earlier=frozenset(self._router_addresses)).failed
        now = time.time()
        self._router_ports_open = {port: until for port, until in self._router_ports_open.items() if until > now and (port in left or port not in ports)}
        if not self._router_ports_open:
            self._router_addresses.clear()

    def _tell_ports_left_open(self, ports: tuple[tuple[int, str], ...]) -> bool:
        if ports and not self._closed:
            from big_remote_play.host.router_ports import LEASE_SECONDS

            hours = LEASE_SECONDS // 3600
            # TRANSLATORS: {ports} lists ports such as "TCP 47984, UDP 47998".
            self.show_toast(
                ngettext(
                    "The router did not confirm that it closed {ports}. It closes them by itself within {hours} hour.",
                    "The router did not confirm that it closed {ports}. It closes them by itself within {hours} hours.",
                    hours,
                ).format(ports=self._port_list(ports), hours=hours)
            )
        return False

    @staticmethod
    def _port_list(ports: tuple[tuple[int, str], ...]) -> str:
        return ", ".join(f"{proto} {port}" for port, proto in ports)

    def _show_router_ports(self, result) -> None:
        if self._closed or not self._router_wanted:
            return
        from .network_common import copy_row, message_row

        rows: list[Gtk.Widget] = []
        if result is None:
            rows.append(message_row(_("The router could not be asked"), _("Try again later, or forward the ports by hand (Connect without a VPN)."), "dialog-warning-symbolic"))
            self.direct_access_group.replace(rows)
            return
        outcome, public, blocked, domain = result
        state = outcome.state
        problems = {
            "no_upnpc": (_("A program is missing"), _("Install the miniupnpc package, then start sharing again.")),
            "no_gateway": (_("No router found"), _("This computer is not connected to a router.")),
            "no_router": (
                _("The router did not answer"),
                _("Turn on UPnP in the router's settings (often under Network or NAT), then start sharing again. Or forward the ports by hand: Connect without a VPN."),
            ),
            "not_connected": (_("The router is not connected to the internet"), ""),
            "refused": (_("The router did not answer"), _("Try again later.")),
        }
        # A router that lists only a part says nothing of a port it accepted.
        closed = outcome.failed if state.listed_all else tuple(port for port in outcome.failed if port not in outcome.asked)
        if outcome.asked and (state.problem == "refused" or (not state.problem and outcome.failed and not closed)):
            rows.append(
                message_row(
                    _("The router did not confirm the game ports"),
                    _("It accepted the request, but does not let this computer list its open ports. Test it from another network, such as the phone on mobile data."),
                    "dialog-warning-symbolic",
                )
            )
        elif state.problem in problems:
            title, text = problems[state.problem]
            rows.append(message_row(title, text, "dialog-warning-symbolic"))
        elif closed:
            # TRANSLATORS: {ports} lists ports such as "TCP 47984, UDP 47998".
            ports = self._port_list(closed)
            rows.append(
                message_row(
                    _("The router did not open every game port"),
                    _("Still closed: {ports}. Another device may use them, or the router refuses UPnP for them.").format(ports=ports),
                    "dialog-warning-symbolic",
                )
            )
        else:
            # TRANSLATORS: {router} is the router's maker and model, such as "ZTE F6645P".
            rows.append(
                message_row(
                    _("Game ports open on the router"),
                    _("{router}: forwarded to this computer, renewed while sharing and removed when it stops.").format(router=state.model or _("Router")),
                    "brp-emblem-ok-symbolic",
                )
            )
        reachable_address = state.external_ip if outcome.ok else ""
        if state.cgnat or (public and state.external_ip and public != state.external_ip):
            rows.append(
                message_row(
                    _("Another network sits in front of the router"),
                    _("The router's internet address is not the one the internet sees (CGNAT or a second router), so open ports cannot be reached. Use a private network (VPN) instead."),
                    "dialog-warning-symbolic",
                )
            )
            reachable_address = ""
        if blocked:
            rows.append(
                message_row(
                    _("This computer's firewall blocks some game ports"), _("Allow them in Share → Preferences → Network and access, or the router's forward stops here."), "dialog-warning-symbolic"
                )
            )
        if reachable_address:
            moonlight = copy_row(_("Address for Moonlight"), reachable_address, icon="brp-address-symbolic", toast=self.show_toast)
            # TRANSLATORS: {address} is this computer's internet address.
            moonlight.set_subtitle(_("{address} — from any network. Test it with the phone on mobile data, not on this Wi-Fi.").format(address=reachable_address))
            moonlight.set_subtitle_lines(0)
            rows.append(moonlight)
            if domain:
                rows.append(copy_row(_("Or by name"), domain, icon="brp-address-symbolic", toast=self.show_toast))
            rows.append(
                message_row(
                    _("What is open"),
                    _("Only Sunshine's six game ports. The administration panel stays closed, and every new device still needs your PIN."),
                    "brp-dialog-password-symbolic",
                )
            )
        self.direct_access_group.replace(rows)

    def _refresh_internet_access(self) -> None:
        """How the other person reaches this PC over a private network, in plain words."""
        from big_remote_play.private_network.service import default_service

        self._internet_worker.submit(lambda: default_service().share_endpoints(), self._show_internet_access)

    def follow_private_networks(self, statuses) -> None:
        """The window read the private networks again: show the addresses they give now."""
        if self.is_hosting:
            from big_remote_play.private_network.service import default_service

            self._internet_worker.cancel()  # a reading started before this one
            self._show_internet_access(default_service().share_endpoints(statuses))

    def _show_internet_access(self, endpoints) -> None:
        if not self.is_hosting or endpoints == self._internet_endpoints:
            return
        self._internet_endpoints = endpoints
        self.internet_access_group.replace(internet_access_rows(endpoints, toast=self.show_toast))
        self.internet_access_group.set_visible(bool(endpoints))
        if self.sharing_transition is None and not self.overview_state_label.has_css_class("attention"):
            self._show_sharing_words()

    def populate_summary_fields(self):
        import socket
        import threading

        from big_remote_play.utils.network import NetworkDiscovery

        self.update_field("hostname", socket.gethostname())
        if self.pin_code:
            self.update_field("pin", self.pin_code)
        ipv4, ipv6 = self.get_ip_addresses()
        self.update_field("ipv4", ipv4)
        self.update_field("ipv6", ipv6)

        # Public-IP services are diagnostic tools, not a startup dependency.
        # Fetch only when that disclosure is opened, with one worker at a time.
        if not self.diagnostics_expander.get_expanded() or self._fetching_global_ips:
            return
        self._fetching_global_ips = True

        def finish(g_ipv4, g_ipv6):
            self._fetching_global_ips = False
            self.update_field("ipv4_global", g_ipv4)
            self.update_field("ipv6_global", g_ipv6)
            return False

        def fetch_globals():
            g_ipv4, g_ipv6 = "", ""
            try:
                net = NetworkDiscovery()
                g_ipv4 = net.get_global_ipv4()
                g_ipv6 = net.get_global_ipv6()
                if g_ipv6 and ":" in g_ipv6 and not g_ipv6.startswith("["):
                    g_ipv6 = f"[{g_ipv6}]"
            finally:
                GLib.idle_add(finish, g_ipv4, g_ipv6)

        threading.Thread(target=fetch_globals, daemon=True).start()

    def update_field(self, key, value):
        if key in self.field_widgets:
            # Empty/"None" means the value could not be determined — show it as such.
            if not value or value == "None":
                value = _("Unavailable")
            self.field_widgets[key]["real_value"] = value
            if self.field_widgets[key]["revealed"]:
                self.field_widgets[key]["label"].set_text(value)

    # ------------------------------------------------------------------
    # Audio: event-driven checks while sharing, status shown in words.
    # ------------------------------------------------------------------
    def _start_audio_watch(self) -> None:
        """Re-check audio when the sound server reports a change (no polling)."""
        from big_remote_play.utils.audio import AudioWatcher

        self._stop_audio_watch()
        session = self.audio_session
        if session is None:
            return
        # The switches on screen are the person's choice, also one made while sharing started.
        session.set_options(send_microphone=self.audio_microphone_row.get_active(), send_calls=self.audio_calls_row.get_active())
        self._audio_generation += 1
        generation = self._audio_generation
        self._audio_status = None  # the previous sharing's facts no longer apply

        def check() -> None:
            status = self._with_sunshine_log(session.reconcile())
            GLib.idle_add(self._apply_audio_status, status, generation)

        self.audio_watcher = AudioWatcher(check)
        self.audio_watcher.start()

    def _stop_audio_watch(self) -> None:
        watcher, self.audio_watcher = self.audio_watcher, None
        self._audio_generation += 1
        if watcher is not None:
            watcher.stop()

    def refresh_audio_status(self) -> None:
        """Read the sound server off the main thread and show what it reports."""
        if getattr(self, "_audio_status_busy", False):
            return
        self._audio_status_busy = True
        manual = self._selected_audio_sink()
        generation = self._audio_generation

        def work() -> None:

            from big_remote_play.utils.audio import audio_status

            try:
                session = self.audio_session
                graph = self.audio_manager.snapshot()
                status = audio_status(graph, session.manual_output if session else manual, tuple(session.links) if session else ())
                if session is not None:
                    status = session.decorate(status, graph)
                status = self._with_sunshine_log(status)
            except Exception as exc:  # pragma: no cover  # noqa: BLE001 - the card then says the status is unknown
                _log.error("Could not read audio status: %s", exc)
                status = None
            GLib.idle_add(self._apply_audio_status, status, generation, True)

        threading.Thread(target=work, daemon=True).start()

    def _with_sunshine_log(self, status):
        """Worker: add what Sunshine logged about the sound of its latest session."""
        from dataclasses import replace

        from big_remote_play.utils.audio import read_sunshine_audio_log

        if not self.is_hosting:
            return status
        log = read_sunshine_audio_log(self.sunshine.config_dir / "sunshine.log")
        if log != getattr(self, "_logged_sunshine_audio", None):
            self._logged_sunshine_audio = log
            if log is not None:
                _log.info("[AUDIO] Sunshine log: source=%r encoder=%r failed=%s %s", log.source, log.encoder, log.failed, log.error)
        return replace(status, sunshine_log=log)

    def _render_stream_audio(self) -> None:
        """The first audio row: does this computer's sound reach the stream, in words."""
        from big_remote_play.utils import audio

        # Preferences is built before Overview: when Sunshine is already
        # running at startup, this runs once before Overview's row exists, and
        # sync_ui_state() renders both rows again right after.
        session_row = getattr(self, "session_audio_row", None)
        if not self.is_hosting:
            self.audio_stream_row.set_subtitle(_("Checked while sharing."))
            return
        if self._audio_status is None:
            self.audio_stream_row.set_subtitle(_("Checking…"))
            if session_row is not None:
                session_row.set_subtitle(_("Checking…"))
            return
        status = self._audio_status
        state = audio.stream_audio_state(status, getattr(self, "_playing_count", 0))
        if state == audio.STREAM_SENDING and status.game_only:
            text = _("Sending only the game's sound.")
            if not status.game_programs:
                text += " " + _("The game is not playing sound right now.")
            if status.level_restored:
                text += " " + _("Sunshine's recording had been muted or turned down in this computer's sound settings; Big Remote Play turned it back up.")
        elif state == audio.STREAM_SENDING:
            text = _("Sending the sound this computer plays.")
            if status is not None and status.level_restored:
                text += " " + _("Sunshine's recording had been muted or turned down in this computer's sound settings; Big Remote Play turned it back up.")
        else:
            text = {
                audio.STREAM_WAITING: _("Ready. Sound is sent when a device starts playing."),
                audio.STREAM_STARTING: _("A device is playing, but Sunshine is not recording sound yet."),
                audio.STREAM_CAPTURE_FAILED: _("Not sent: Sunshine could not open this computer's sound. Stop sharing and start again."),
                audio.STREAM_MUTED: _("Not sent: Sunshine's recording is muted in this computer's sound settings. Press Test to turn it back on."),
                audio.STREAM_MICROPHONE: _("Not sent: Sunshine is recording a microphone. Stop sharing and report it."),
                audio.STREAM_NOT_SEPARATED: _("Sending all of this computer's sound: the game's sound could not be separated."),
            }.get(state, _("System audio unavailable"))
        self.audio_stream_row.set_subtitle(text)
        if session_row is not None:
            session_row.set_subtitle(text)
            description = _("Details and a sound test are in Preferences.")
            session_row.update_property([Gtk.AccessibleProperty.DESCRIPTION], [f"{text} {description}"])

    def _apply_audio_status(self, status, generation: int, from_refresh: bool = False) -> bool:
        if from_refresh:
            self._audio_status_busy = False
        if self._closed or status is None or generation != self._audio_generation:
            return False
        self._audio_status = status
        plan = status.plan
        if plan.available and plan.output is not None:
            now = _("Now: {output}").format(output=plan.output.description)
        elif plan.problem == "missing-output":
            now = _("The selected output is not connected. Reconnect it or choose Automatic.")
        else:
            now = _("System audio unavailable: no output device was found.")
        self.audio_output_row.set_subtitle(now)
        rows = self.audio_detail_rows
        rows["output"].set_subtitle(plan.output.description if plan.output else _("None"))
        rows["monitor"].set_subtitle(plan.monitor or _("System audio unavailable"))
        if status.sunshine_source:
            rows["sunshine"].set_subtitle(self._describe_source(status.sunshine_source, bool(status.sunshine_records_monitor)))
        else:
            rows["sunshine"].set_subtitle(_("No client is receiving sound right now"))
        if status.sunshine_volume is None:
            rows["level"].set_subtitle(_("No client is receiving sound right now"))
        elif status.sunshine_muted:
            rows["level"].set_subtitle(_("Muted"))
        else:
            rows["level"].set_subtitle(_("{percent} %, not muted").format(percent=status.sunshine_volume))
        log = status.sunshine_log
        if log is None:
            rows["sunshine_log"].set_subtitle(_("No session since Sunshine started"))
        elif log.failed and log.error:
            rows["sunshine_log"].set_subtitle(_("Could not open the sound: {error}").format(error=log.error))
        elif log.failed:
            rows["sunshine_log"].set_subtitle(_("Could not open the sound"))
        else:
            rows["sunshine_log"].set_subtitle(" · ".join(part for part in (log.source or _("No source named"), log.encoder) if part))
        rows["microphone"].set_subtitle(status.default_source_description or status.default_source or _("None"))
        rows["mic_sent"].set_subtitle(_("Yes — this is an error; stop sharing and report it") if status.microphone_sent else _("No"))
        if status.steam_sources:
            rows["steam"].set_subtitle("\n".join(self._describe_source(s, monitor) for s, monitor in status.steam_sources))
        else:
            rows["steam"].set_subtitle(_("Steam is not recording sound"))
        if not status.game_only:
            rows["game"].set_subtitle(_("All sound this computer plays (Full Desktop, or the option is off)"))
        elif status.game_programs:
            rows["game"].set_subtitle(", ".join(status.game_programs))
        else:
            rows["game"].set_subtitle(_("The game is not playing sound right now."))
        if status.send_calls:
            rows["calls"].set_subtitle(_("None: voice calls are sent (Voice calls is on)"))
        else:
            rows["calls"].set_subtitle(", ".join(status.calls_kept_out) if status.calls_kept_out else _("No call app is playing into the shared sound"))
        self._show_calls_kept_out(status.calls_kept_out)
        self._show_microphone_state(status)
        if status.bridges:
            rows["bridges"].set_subtitle("\n".join(_("{source} → {target}").format(source=b.source, target=b.target_sink) for b in status.bridges))
        else:
            rows["bridges"].set_subtitle(_("None: the sound is captured directly"))
        if status.host_muted_by_client and not status.bridges:
            self.audio_play_here_row.set_subtitle(_("The connected client asked Sunshine not to play sound on this computer."))
        else:
            self._sync_audio_controls()
        self._render_stream_audio()
        return False

    def _show_calls_kept_out(self, programs) -> None:
        if self.audio_calls_row.get_active():
            self.audio_calls_row.set_subtitle(_("Sent: the other computer hears calls in Discord, Zoom, Teams and other call apps. Someone who is also in the call hears their own voice come back."))
        elif programs:
            self.audio_calls_row.set_subtitle(_("Not sent now: {programs}. The call plays only on this computer.").format(programs=", ".join(programs)))
        else:
            self.audio_calls_row.set_subtitle(
                _(
                    "Not sent. Calls in Discord, Zoom, Teams and other call apps play only on this computer, so nobody hears their own voice come back. A call in a web browser is sent with the browser's sound."
                )
            )

    def _show_microphone_state(self, status) -> None:
        """Microphone: the choice, then what the sound server shows while someone plays."""
        if not self.audio_microphone_row.get_active():
            text = _("Not sent. The other computer does not hear this computer's microphone; voice chat apps keep using it normally.")
        elif status is not None and status.microphone_in_mix:
            text = _("Sent now: {microphone}. Use headphones on this computer, or the other person hears the game twice.").format(microphone=status.microphone_in_mix)
        elif status is not None and "microphone-missing" in status.notes:
            text = _("On, but no microphone was found. Connect one or choose it as this computer's input.")
        elif status is not None and "microphone-not-sent" in status.notes:
            text = _("On, but this computer's sound system could not add the microphone. Sound is still sent without it.")
        else:
            text = _("On: the other computer hears this computer's microphone while it plays. Use headphones on this computer to avoid an echo.")
        self.audio_microphone_row.set_subtitle(text)

    def on_audio_sharing_choice_changed(self, *_args) -> None:
        """Microphone or Voice calls: saved, shown, and applied at once while sharing."""
        if self.loading_settings:
            return
        status = self._audio_status if self.is_hosting else None
        self._show_microphone_state(status)
        self._show_calls_kept_out(status.calls_kept_out if status is not None else ())
        session = self.audio_session
        if session is not None:
            session.set_options(send_microphone=self.audio_microphone_row.get_active(), send_calls=self.audio_calls_row.get_active())
            watcher = self.audio_watcher
            if watcher is not None:
                watcher.request_check()
        self._schedule_save_host_settings()

    @staticmethod
    def _describe_source(source: str, is_monitor: bool) -> str:
        if is_monitor:
            return _("{source} (sound this computer plays)").format(source=source)
        return _("{source} (a microphone)").format(source=source)

    def on_test_audio_clicked(self, button) -> None:
        button.set_sensitive(False)
        self.audio_test_row.set_subtitle(_("Playing a short tone…"))
        session = self.audio_session
        manual = session.manual_output if session is not None else self._selected_audio_sink()
        generation = self._audio_generation

        def work() -> None:
            try:
                if session is not None:
                    # Asked for by the person: a recording muted again is turned back on.
                    session.allow_level_restore()
                    session.reconcile()
                result = self.audio_manager.test_tone(manual, game_only=session is not None and session.game is not None)
            except Exception as exc:  # pragma: no cover  # noqa: BLE001 - told to the person as a test that did not play
                _log.error("Audio test failed: %s", exc)
                result = {"played": False, "detected": False, "level_db": None, "monitor": None, "output": ""}
            GLib.idle_add(self._apply_audio_test, button, result, generation)

        threading.Thread(target=work, daemon=True).start()

    def _apply_audio_test(self, button, result: dict, generation: int) -> bool:
        if self._closed:
            return False
        button.set_sensitive(True)
        if not result.get("monitor"):
            text = _("System audio unavailable: there is no output to test.")
        elif not result.get("played"):
            text = _("The tone could not be played on {output}.").format(output=result.get("output") or "?")
        elif result.get("detected") and result.get("capture") == "ok":
            text = _(
                "The tone reached the shared sound ({level:.0f} dB on {output}) and Sunshine is recording it. If the other device still hears nothing, the problem is on that device or the network."
            ).format(level=result["level_db"], output=result.get("output") or "?")
        elif result.get("detected") and result.get("capture") == "game-only":
            text = _("The tone reached this computer's sound ({level:.0f} dB on {output}). Only the game's sound is sent, so the other device does not hear the tone.").format(
                level=result["level_db"], output=result.get("output") or "?"
            )
        elif result.get("detected") and result.get("capture") == "muted":
            text = _("The tone reached the shared sound, but Sunshine's recording is muted in this computer's sound settings.")
        elif result.get("detected") and result.get("capture") == "elsewhere":
            text = _("The tone reached {output}, but Sunshine records another source: {source}.").format(output=result.get("output") or "?", source=result.get("capture_source") or "?")
        elif result.get("detected"):
            text = _("The tone reached the shared sound ({level:.0f} dB on {output}).").format(level=result["level_db"], output=result.get("output") or "?")
        else:
            text = _("The tone did not reach the shared sound. Check the output volume and that {output} is the output you hear.").format(output=result.get("output") or "?")
        self.audio_test_row.set_subtitle(text)
        if generation == self._audio_generation:
            self.refresh_audio_status()
        return False

    def start_hosting(self, b=None):
        self._sunshine_has_user = False  # this start may meet a Sunshine without a user
        from .task_activity import TRANSITION_STARTING

        self.loading_bar.set_visible(True)
        self.loading_bar.pulse()
        # Read all GTK-bound values on the main thread, then run the blocking
        # stop/audio/start sequence (~4s of subprocess + sleeps) off it.
        try:
            cfg = self._collect_hosting_config()
        except Exception as e:  # noqa: BLE001 - told to the person
            self._on_hosting_error(str(e))
            return
        self._set_sharing_transition(TRANSITION_STARTING)
        # Not a daemon: closing the window lets it finish, and undo what it began.
        threading.Thread(target=self._run_start_hosting, args=(cfg,)).start()

    def _resolve_game_launch_info(self) -> dict | None:
        """Read the selected game/app into a launch descriptor, or None (nothing to launch)."""
        source = self._source()
        if source in _LAUNCH_PLATFORMS:
            game = self._selected_game()
            if game is not None:
                if source == "steam":
                    # The detected launcher (native or Flatpak Steam), without the game URL.
                    launcher = list(game.get("argv") or ["steam", ""])[:-1] or ["steam"]
                    return {"type": "steam", "app_id": game.get("id", ""), "name": game["name"], "launcher": launcher}
                return {"type": "lutris", "cmd": game["cmd"], "name": game["name"]}
        elif source == "custom":
            name, cmd = self.custom_name_entry.get_text().strip(), self.custom_cmd_entry.get_text().strip()
            if name and cmd:
                return {"type": "custom", "cmd": cmd, "name": name}
        return None

    def _selected_gpu(self) -> dict:
        index = self.gpu_row.get_selected()
        return self.available_gpus[index] if 0 <= index < len(self.available_gpus) else {"encoder": "auto", "adapter": "auto"}

    def _encoding_settings(self) -> dict:
        """One mapping for saved settings and the worker's startup snapshot."""
        codecs = "0" if self.codecs_row.get_active() else "1"
        presets = {
            0: {"nvenc_preset": "1", "amd_quality": "speed", "sw_preset": "ultrafast"},
            1: {"nvenc_preset": "4", "amd_quality": "balanced", "sw_preset": "veryfast"},
            2: {"nvenc_preset": "7", "amd_quality": "quality", "sw_preset": "medium"},
        }
        return {
            "hevc_mode": codecs,
            "av1_mode": codecs,
            "fec_percentage": "30" if self.wifi_row.get_active() else "20",
            "nvenc_twopass": "quarter_res",
            **presets.get(self.optimization_row.get_selected(), presets[1]),
        }

    def _build_sunshine_config(self) -> dict:
        """Assemble the sunshine.conf mapping from the current widget state."""
        from big_remote_play.ui.sunshine_preferences import current_connected_clients, current_web_ui_origin, web_ui_origin

        bw_mbps = self.bandwidth_row.get_value()
        gpu = self._selected_gpu()
        config = {
            **self._encoding_settings(),
            # None removes the option so Sunshine performs normal automatic
            # selection.  An empty string is an explicit, invalid encoder name.
            "encoder": None if gpu["encoder"] == "auto" else gpu["encoder"],
            "max_bitrate": int(bw_mbps * 1000),
            # Big Remote Play forwards the ports itself and checks them (router_ports).
            "upnp": "disabled",
            "address_family": "both" if self.ipv6_row.get_active() else "ipv4",
            "origin_web_ui_allowed": web_ui_origin(self.webui_anyone_row.get_active(), current_web_ui_origin()),
            "channels": current_connected_clients(),
        }
        index = self.platform_row.get_selected()
        platform = self._capture_values[index] if 0 <= index < len(self._capture_values) else ""
        # Automatic, unless the person chose the capture that shows the
        # mouse pointer (Needs attention → the pointer row).
        config["capture"] = platform or self._automatic_capture() or None

        # The screen as this session names it, for the screen settings below;
        # Sunshine gets the name its capture method finds it by.
        shared = self._shared_output()
        config["output_name"] = self._capture_output_name(shared, config["capture"]) if shared else None

        config["adapter_name"] = gpu["adapter"] if gpu["encoder"] == "vaapi" and gpu["adapter"] != "auto" else None
        # Touch controls: whether Sunshine offers native touch (Automatic keeps the person's choice).
        config.update(touch_control.sunshine_settings(self.touch_controls.effective_mode))
        config["gamepad"] = self._gamepad_type()
        # Sunshine runs this before capture and after each session; merged
        # with any global_prep_cmd the person has (see host/stream_display.py).
        from big_remote_play.host.stream_display import prep_command

        config["brp_stream_display"] = prep_command(
            target=shared,
            sdr_for_sdr_clients=self.hdr_sdr_row.get_active(),
            resolution=self._share_resolution() if shared is not None else "",
        )
        return config

    def _collect_hosting_config(self) -> dict:
        """Main-thread snapshot of every widget value the start sequence needs."""
        source = self._source()
        game_window = None
        if source == "game_window":
            item = self._selected_game_window()
            if item is None:
                raise ValueError(_("Choose the game window to share."))
            game_window = {"spec": self._game_window_spec(item), "name": item.name, "item": item}
            if self.audio_game_only_row.get_active():
                # A window without a PID (X11 without _NET_WM_PID) is matched
                # by its names; skipping it would send every program's sound.
                names = [item.launch.executable, item.name, item.window.title]
                game_window["audio"] = {"pid": item.window.pid if item.window.pid > 1 else 0, "names": [name for name in dict.fromkeys(names) if name]}
            self._game_launch_info = None
        else:
            self._game_launch_info = self._resolve_game_launch_info()
            if source != "desktop" and self._game_launch_info is None:
                raise ValueError(_("Select a game or complete the app name and command. To share the whole screen instead, choose Full Desktop."))
        if self._game_launch_info and self._game_launch_info["type"] in ("custom", "lutris") and not _split_launch_command(self._game_launch_info["cmd"]):
            raise ValueError(_("The app command is not valid. Check its quotation marks and try again."))
        self.pin_code = self._new_search_code()
        self._launch_cancelled.clear()
        sunshine_config = self._build_sunshine_config()
        if game_window is not None:
            from big_remote_play.host.stream_display import prep_command

            # Only the private game screen exists for Sunshine: KWin capture of
            # that one screen, no fallback to another method (KMS would read
            # the real monitors). The real monitors are not changed either.
            sunshine_config["capture"] = "kwin"
            sunshine_config["output_name"] = None
            sunshine_config["adapter_name"] = None  # the private screen's GPU, set by the worker
            sunshine_config["brp_stream_display"] = prep_command(target=None, sdr_for_sdr_clients=False)
        return {
            "sunshine_config": sunshine_config,
            "moonlight_entries": None if game_window is not None else (self._moonlight_entry_settings(), self._moonlight_entry_screens()),
            "pin_code": self.pin_code,
            "audio_output_name": self._selected_audio_sink(),
            "audio_play_on_host": self.audio_play_here_row.get_active(),
            "audio_send_microphone": self.audio_microphone_row.get_active(),
            "audio_send_calls": self.audio_calls_row.get_active(),
            "game_window": game_window,
        }

    def _run_start_hosting(self, cfg: dict) -> None:
        """Worker: stop any running server, set up audio, configure and start."""
        sunshine_config = cfg["sunshine_config"]
        try:
            if self._closed:
                return
            if self.sunshine.is_running():
                if not self.sunshine.stop():
                    # This start took nothing yet that it would have to give back.
                    GLib.idle_add(self._on_hosting_error, _("{name} could not be stopped.").format(name="Sunshine"), self.sunshine.is_running())
                    return
                time.sleep(1)

            self._answer_searches()

            # Always Desktop in apps.json — games are launched directly.
            if not self.sunshine.ensure_desktop_app():
                raise RuntimeError(_("Could not update the game library. Existing games were preserved."))

            from big_remote_play.utils.audio import AudioRoutingSession, GameScope, capture_plan, sunshine_audio_sink

            manual = cfg.get("audio_output_name", "")
            play_on_host = bool(cfg.get("audio_play_on_host", True))
            graph = self.audio_manager.snapshot()
            plan = capture_plan(graph, manual)
            if manual and plan.problem in ("missing-output", "not-selectable"):
                raise RuntimeError(_("The selected audio output is unavailable. Choose Automatic or reconnect the device."))
            if not plan.available:
                # Sharing still starts; the interface says there is no system audio.
                _log.warning("System audio unavailable for sharing: %s", plan.problem)
            # Only audio_sink is managed; virtual_sink (unused by Sunshine on
            # Linux) and every other option the person set are left as they are.
            sunshine_config["stream_audio"] = "enabled"
            sunshine_config["audio_sink"] = sunshine_audio_sink(manual, play_on_host)
            # Records the output in use. Nothing is written to the sound server
            # here; loopbacks are added later only if Sunshine mutes this computer.
            game_audio = (cfg.get("game_window") or {}).get("audio")
            session = AudioRoutingSession(
                self.audio_manager,
                manual_output=manual,
                play_on_host=play_on_host,
                game=GameScope.from_state(game_audio),
                send_microphone=bool(cfg.get("audio_send_microphone", False)),
                send_calls=bool(cfg.get("audio_send_calls", False)),
            )
            session.begin(graph)
            self.audio_session = session

            if self._closed:
                self._rollback_start()
                return
            from big_remote_play.host import window_capture

            wayland_display = None
            game_window = cfg.get("game_window")
            if game_window:
                GLib.idle_add(self._show_capture_starting)
                # While the game still runs: how to open it again if it is closed.
                from big_remote_play.host import game_relaunch

                game_window["relaunch"] = game_relaunch.resolve(game_window["item"])
                try:
                    started, self._capture_process = window_capture.start_helper(game_window["spec"], cancelled=lambda: self._closed)
                except window_capture.CaptureError as error:
                    raise RuntimeError(self._capture_start_error(error.reason)) from error
                wayland_display = started.socket
                sunshine_config["adapter_name"] = started.render_node or None
            else:
                # A desktop share never keeps a private game screen around.
                window_capture.stop_helper()
                window_capture.clear_state()
            if self._closed:
                self._rollback_start()
                return
            if not self.sunshine.configure(sunshine_config):
                raise OSError(_("Could not save the server configuration."))
            # Desktop Low, Steam Big Picture and one entry per screen, as
            # chosen in Preferences → Game library (none for a Game Window).
            try:
                self._sync_moonlight_entries(cfg.get("moonlight_entries"))
            except Exception as exc:  # noqa: BLE001 - the entries are a convenience; sharing still starts
                _log.warning("Moonlight entries not updated: %s", exc)
            success, msg = self.sunshine.start(wayland_display=wayland_display) if wayland_display else self.sunshine.start()
            if self._closed:
                # One that does not stop is shared on without this window, as after any close.
                if not success or self.sunshine.stop():
                    self._rollback_start()
                return
            if not success:
                self._rollback_start()
            GLib.idle_add(
                self._on_hosting_started,
                {
                    "success": success,
                    "msg": msg,
                    "game_window": game_window["name"] if game_window else None,
                    "game_window_spec": game_window["spec"] if game_window else None,
                    "game_window_relaunch": game_window.get("relaunch") if game_window else None,
                },
            )
        except Exception as e:  # noqa: BLE001 - whatever failed, the start is undone and told
            self._rollback_start()
            GLib.idle_add(self._on_hosting_error, str(e))

    def _rollback_start(self) -> None:
        """Undo resources acquired by a failed start, on the start worker."""
        listener, self.stop_pin_listener = self.stop_pin_listener, None
        if callable(listener):
            listener()
        if self._capture_process is not None:
            from big_remote_play.host import window_capture

            self._capture_process = None
            window_capture.stop_helper()
        session, self.audio_session = self.audio_session, None
        if session is not None:
            try:
                session.end(sunshine_stopped=True)
            except Exception as exc:  # noqa: BLE001 - the rest of the undo still runs
                _log.warning("Could not restore audio after failed start: %s", exc)

    def _on_hosting_started(self, result: dict) -> bool:
        if self._closed:
            return False
        self.sharing_transition = None  # announced by sync_ui_state() below
        self.loading_bar.set_visible(False)

        if not result["success"]:
            self.is_hosting = False
            self.sync_ui_state()
            self.show_start_error_dialog(result["msg"])
            return False

        self.is_hosting = True
        self._hosting_started_at = time.time()
        name = result.get("game_window")
        self._game_window_session = {"name": name, "spec": result.get("game_window_spec"), "relaunch": result.get("game_window_relaunch")} if name is not None else None
        if self._game_window_session is not None:
            self._watch_capture()
        self._start_audio_watch()
        self._sync_audio_controls()
        self.input_priority.sync(hosting=True, source=self._shared_source())

        self.sync_ui_state()
        self.show_toast(_("Server started"))
        self._launch_game_direct()
        # Sunshine opens its screen capture (and logs it) shortly after starting.
        GLib.timeout_add_seconds(6, lambda: self._check_cursor() and False)
        return False

    def _show_capture_starting(self) -> bool:
        if not self._closed:
            # KDE asks once per game; afterwards it is restored silently.
            self.overview_status_label.set_label(_("Preparing the game window. If your system asks, choose the same game and select Share."))
        return False

    def _on_hosting_error(self, message: str, sunshine_running: bool = False) -> bool:
        if self._closed:
            return False
        self.sharing_transition = None  # announced by sync_ui_state() below
        self.loading_bar.set_visible(False)
        if sunshine_running:
            self._adopt_sharing()  # devices still reach one that did not stop
        else:
            self.is_hosting = False
            self.sync_ui_state()
        self.show_error_dialog(_("Error"), message)
        return False

    def _launch_game_direct(self):
        """Open the chosen game on this computer. It stays open when sharing stops."""
        info = getattr(self, "_game_launch_info", None)
        if not info:
            _log.debug("Game Mode: Desktop (no game to launch)")
            return

        env = os.environ.copy()

        try:
            if info["type"] == "steam":
                app_id = info["app_id"]
                game_name = info["name"]
                _log.debug(f"DIRECT LAUNCH: Steam Big Picture + {game_name} (ID: {app_id})")

                # 1. Open Steam Big Picture Mode
                steam = list(info.get("launcher") or ["steam"])
                subprocess.Popen([*steam, "steam://open/bigpicture"], env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._big_picture = steam
                self.show_toast(_("Opening Steam Big Picture…"))

                # 2. Launch the game after a delay (give Big Picture time to open)
                def _delayed_game_launch():
                    if self._launch_cancelled.wait(4):
                        return
                    try:
                        subprocess.Popen([*steam, f"steam://rungameid/{app_id}"], env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        GLib.idle_add(self.show_toast, _("Launching {game}…").format(game=game_name))
                    except OSError as e:
                        _log.error(f"Error launching game: {e}")
                        GLib.idle_add(self.show_toast, _("Error launching game: {error}").format(error=e))

                threading.Thread(target=_delayed_game_launch, daemon=True).start()

            elif info["type"] == "lutris":
                cmd = info["cmd"]
                game_name = info["name"]
                _log.debug(f"DIRECT LAUNCH: Lutris - {game_name} ({cmd})")
                argv = _split_launch_command(cmd)
                if not argv:
                    self.show_toast(_("Invalid launch command"))
                    return

                subprocess.Popen(argv, env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.show_toast(_("Launching {game}…").format(game=game_name))

            elif info["type"] == "custom":
                cmd = info["cmd"]
                game_name = info["name"]
                _log.debug(f"DIRECT LAUNCH: Custom - {game_name} ({cmd})")
                argv = _split_launch_command(cmd)
                if not argv:
                    self.show_toast(_("Invalid launch command"))
                    return

                subprocess.Popen(argv, env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.show_toast(_("Launching {game}…").format(game=game_name))

        except Exception as e:  # noqa: BLE001 - told to the person
            _log.error(f"Error in _launch_game_direct: {e}")
            self.show_toast(_("Error launching game: {error}").format(error=e))

    def _close_big_picture(self) -> None:
        """Close the Steam Big Picture this share opened, never the game: it may hold unsaved progress."""
        self._launch_cancelled.set()
        steam, self._big_picture = self._big_picture, []
        if steam:
            try:
                subprocess.Popen([*steam, "steam://close/bigpicture"], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as error:
                _log.warning("Could not close Steam Big Picture: %s", error)

    def stop_hosting(self, b=None) -> None:
        from .task_activity import TRANSITION_STOPPING

        self.show_toast(_("Stopping server…"))
        self.loading_bar.set_visible(True)
        self.loading_bar.pulse()
        self._set_sharing_transition(TRANSITION_STOPPING)

        # Main-thread teardown: stop the GLib timers.
        # The blocking audio-restore + server stop go to a worker.
        self._close_big_picture()
        self._stop_audio_watch()
        self._stop_capture_watch()
        self._stop_router_renewal()
        self._router_wanted = False
        # Before Sunshine stops: the other device's keys are released while it can still see them.
        self.input_priority.sync(hosting=False, source=self._shared_source())
        # No one can be playing now: the on-screen controller lets go of every button.
        self.touch_controls.on_connections(0)

        # Not a daemon: closing the window now must not leave the computer shared.
        threading.Thread(target=self._run_stop_hosting, args=(self._sunshine_ended,)).start()

    def _run_stop_hosting(self, ended: bool = False) -> None:
        """Worker: end Sunshine, unless it had ``ended`` by itself, then give back what sharing took."""
        session = self.audio_session
        if session is not None:
            try:
                # Who plays into Sunshine's outputs, to reconnect after they go.
                session.remember_feeders()
            except Exception as exc:  # noqa: BLE001 - stopping always goes on
                _log.warning("Could not read the audio links: %s", exc)
        stopped = False
        try:
            stopped = ended or self.sunshine.stop()
        except Exception as exc:  # noqa: BLE001 - stopping always goes on
            _log.error("Error stopping Sunshine: %s", exc)
        if not stopped:
            # It still needs its private screen, its audio and the search listener; the next stop ends them.
            GLib.idle_add(self._on_hosting_stopped, False)
            return
        self.audio_session = None
        listener, self.stop_pin_listener = self.stop_pin_listener, None
        if callable(listener):
            listener()
        try:
            # After Sunshine: its private game screen may go only once it stopped.
            from big_remote_play.host import window_capture

            window_capture.stop_helper()
            # This window already said why; the next start must not say it again.
            window_capture.clear_state()
            process, self._capture_process = self._capture_process, None
            if process is not None:
                process.poll()
        except Exception as exc:  # noqa: BLE001 - stopping always goes on
            _log.error("Error stopping the game window capture: %s", exc)
        try:
            # Normally Sunshine's "undo" already did this; after a crash it did not.
            from big_remote_play.host.stream_display import StreamDisplay

            StreamDisplay().restore()
        except Exception as exc:  # noqa: BLE001 - stopping always goes on
            _log.error("Error restoring the shared screen: %s", exc)
        if session is not None:
            try:
                # After Sunshine exited: remove our bridges and, if Sunshine
                # could not, put back the output it had switched away from.
                session.end(sunshine_stopped=not self.sunshine.is_running())
            except Exception as exc:  # noqa: BLE001 - stopping always goes on
                _log.error("Error restoring audio: %s", exc)
        # One running after it ended by itself was started by someone else: it is followed, not ended.
        GLib.idle_add(self._on_hosting_stopped, True, ended and self.sunshine.is_running())
        self._close_router_ports()  # last: a router can take seconds to answer

    def _on_hosting_stopped(self, stopped: bool, came_back: bool = False) -> bool:
        self.is_hosting = not stopped  # devices still reach a Sunshine that stayed
        self.sharing_transition = None  # announced by sync_ui_state() below
        self.loading_bar.set_visible(False)
        if stopped:
            self._game_window_session = None
        if came_back and not self._closed:
            self._sunshine_ended = False
            self._adopt_sharing()
            return False
        self.sync_ui_state()
        ended, self._sunshine_ended = self._sunshine_ended, False
        if not stopped:
            self._restart_after_stop = False
            if not self._closed:
                self._watch_again()
            self.show_toast(_("{name} could not be stopped.").format(name="Sunshine"))
            return False
        if getattr(self, "_restart_after_stop", False) and not self._closed:
            # A restart the person confirmed (a new capture method).
            self._restart_after_stop = False
            self.start_hosting()
            return False
        if ended and not self._closed:
            self.show_error_dialog(_("Sharing ended"), _("Sunshine is no longer running. If you did not stop it, Support → Server log shows why. Start sharing again to let devices connect."))
        else:
            self.show_toast(_("Sharing stopped"))
        return False

    def _watch_again(self) -> None:
        """Sharing goes on after a failed stop: so does what :meth:`stop_hosting` ended before it."""
        from big_remote_play.host import window_capture

        self._start_audio_watch()
        # A helper that is gone was already told, and was the reason for the stop.
        if self._game_window_session is not None and window_capture.helper_running():
            self._watch_capture()
        self.input_priority.sync(hosting=True, source=self._shared_source())

    def get_ip_addresses(self):
        ipv4 = ipv6 = "None"
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("1.1.1.1", 80))
                ipv4 = s.getsockname()[0]
        except OSError:
            pass
        try:
            res = subprocess.run(["ip", "-j", "addr"], check=False, capture_output=True, text=True, timeout=5)
            if res.returncode == 0:
                for iface in json.loads(res.stdout):
                    name = iface["ifname"]
                    # Not a way in from another computer: loopback, down or virtual.
                    if name == "lo" or "UP" not in iface["flags"]:
                        continue
                    # Overlay interfaces (tailscale0, zt…) are listed under
                    # "Available over the internet", not as the LAN address.
                    if name.startswith("zt") or any(x in name for x in ["docker", "veth", "virbr", "vboxnet", "tailscale", "zerotier", "br-"]):
                        continue
                    for addr in iface.get("addr_info", []):
                        if addr["family"] == "inet":
                            if ipv4 == "None":
                                ipv4 = addr["local"]
                        elif addr["family"] == "inet6":
                            # Prioritize global but accept link-local
                            if addr.get("scope") == "global":
                                ipv6 = addr["local"]
                                break  # Found global, stop searching for this interface
                            elif ipv6 == "None":
                                # Fallback to link-local with scope ID
                                ipv6 = f"{addr['local']}%{name}"
        except (OSError, subprocess.SubprocessError, ValueError, KeyError):
            pass

        return ipv4, ipv6

    def show_start_error_dialog(self, message):
        if not message:
            message = _("Check logs for details.")

        body = _("Sunshine failed to start.\n\nError: {error}\n\nSupport checks this computer and says what to fix.").format(error=message)

        dialog = Adw.AlertDialog(heading=_("Server Failed to Start"), body=body)
        dialog.add_response("cancel", _("Close"))
        dialog.add_response("logs", _("View Logs"))
        dialog.add_response("support", _("Open Support"))

        dialog.set_response_appearance("support", Adw.ResponseAppearance.SUGGESTED)

        def on_response(d, r):
            if r == "logs":
                try:
                    log_path = self.sunshine.config_dir / "sunshine.log"
                    open_path(self, log_path)
                except Exception:  # noqa: BLE001, S110 - the dialog closes even when the log cannot be opened
                    pass
            elif r == "support":
                self.view_stack.set_visible_child_name("support")

        dialog.connect("response", on_response)
        dialog.present(self)

    def show_error_dialog(self, title, message):
        dialog = Adw.AlertDialog(heading=title, body=message)
        dialog.add_response("ok", _("OK"))
        dialog.present(self)

    def show_toast(self, message):
        show_toast = getattr(self.get_root(), "show_toast", None)
        if callable(show_toast):
            show_toast(message)
        else:
            _log.info(f"Toast: {message}")

    def open_sunshine_config(self, button):
        # The web panel is served by Sunshine itself: opening it while the
        # server is stopped lands the browser on a connection error.
        if not self.sunshine.is_running():
            self.show_toast(_("Sunshine is not running."))
            return
        # Gtk.show_uri (not xdg-open) so the browser is raised under Wayland.
        open_uri(self, self.sunshine.web_ui_url)

    # --- Paired devices (Sunshine clients API) ---------------------------

    def open_paired_devices_dialog(self, _widget: Gtk.Widget) -> None:
        from .network_common import confirm

        group = Adw.PreferencesGroup()
        self._device_rows = []
        loading = Adw.ActionRow(title=_("Loading…"))
        group.add(loading)
        self._device_rows.append(loading)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.append(group)
        remove_all = Gtk.Button(label=_("Remove All"), halign=Gtk.Align.END)
        remove_all.add_css_class("destructive-action")
        box.append(remove_all)
        description = _("Devices paired with Sunshine. Disable to block access without re-pairing; remove to revoke (a new PIN will be required).")
        dialog = content_dialog(_("Paired devices"), box, description=description)

        remove_all.connect("clicked", lambda _button: confirm(self, _("Remove All"), description, _("Remove All"), self._unpair_all_devices))
        dialog.connect("closed", lambda _d: setattr(self, "_devices_dialog_group", None))
        self._devices_dialog_group = group
        self._refresh_paired_devices()
        dialog.present(self)

    def _refresh_paired_devices(self) -> None:
        has_dialog = getattr(self, "_devices_dialog_group", None) is not None
        has_overview = self.is_hosting and getattr(self, "paired_devices_overview_group", None) is not None
        if not has_dialog and not has_overview:
            return
        import threading

        if has_overview:
            self._set_paired_devices_overview_message(
                _("Loading paired devices…"),
                _("Checking which devices are already allowed."),
            )

        def work():
            auth = self._get_sunshine_creds()  # worker: may wait for the keyring
            clients = self.sunshine.list_clients(auth=auth)
            GLib.idle_add(self._populate_paired_devices_overview, clients)
            GLib.idle_add(self._populate_paired_devices, clients)

        threading.Thread(target=work, daemon=True).start()

    def _populate_paired_devices(self, clients: list[dict[str, object]] | None) -> bool:
        group = getattr(self, "_devices_dialog_group", None)
        if group is None:
            return False
        for row in getattr(self, "_device_rows", []):
            group.remove(row)
        self._device_rows = []

        if not clients:
            empty = Adw.ActionRow(title=_("No paired devices")) if clients is not None else self._unreadable_devices_row()
            group.add(empty)
            self._device_rows.append(empty)
            return False

        for client in clients:
            uuid = str(client.get("uuid", ""))
            name = str(client.get("name") or _("Unknown device"))
            enabled = bool(client.get("enabled", True))
            row = Adw.ActionRow(use_markup=False, title=name, subtitle=uuid)
            row.set_title_lines(0)

            switch = Gtk.Switch()
            switch.set_valign(Gtk.Align.CENTER)
            switch.set_active(enabled)
            switch.update_property([Gtk.AccessibleProperty.LABEL], [_("Device enabled")])
            switch.connect("notify::active", self._on_device_toggle, uuid)
            row.add_suffix(switch)

            remove = Gtk.Button()
            remove.set_child(create_icon_widget("brp-trash-symbolic", size=16))
            remove.add_css_class("flat")
            remove.set_valign(Gtk.Align.CENTER)
            remove.set_tooltip_text(_("Remove device"))
            remove.update_property([Gtk.AccessibleProperty.LABEL], [_("Remove device")])
            remove.connect("clicked", self._on_device_remove, uuid, name)
            row.add_suffix(remove)

            group.add(row)
            self._device_rows.append(row)
        return False

    def _on_device_toggle(self, switch: Gtk.Switch, _pspec: object, uuid: str) -> None:
        enabled = switch.get_active()
        import threading

        def work():
            auth = self._get_sunshine_creds()  # worker: may wait for the keyring
            GLib.idle_add(self._after_device_change, self.sunshine.set_client_enabled(uuid, enabled, auth=auth))

        threading.Thread(target=work, daemon=True).start()

    def _on_device_remove(self, _button: Gtk.Button, uuid: str, name: str) -> None:
        from .network_common import confirm

        def remove() -> None:
            threading.Thread(target=work, daemon=True).start()

        def work() -> None:
            auth = self._get_sunshine_creds()  # worker: may wait for the keyring
            ok = self.sunshine.unpair_client(uuid, auth=auth)
            GLib.idle_add(self._after_device_change, ok)

        confirm(self, _("Remove device"), _("Remove “{name}”? It will need to pair again with a new PIN.").format(name=name), _("Remove"), remove)

    def _unpair_all_devices(self) -> None:
        import threading

        def work():
            auth = self._get_sunshine_creds()  # worker: may wait for the keyring
            ok = self.sunshine.unpair_all_clients(auth=auth)
            GLib.idle_add(self._after_device_change, ok)

        threading.Thread(target=work, daemon=True).start()

    def _after_device_change(self, ok: bool) -> bool:
        self.show_toast(_("Devices updated") if ok else _("The operation failed."))
        self._refresh_paired_devices()
        return False

    # --- Sunshine logs (logs API) ----------------------------------------

    def open_logs_dialog(self, _widget):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        toolbar.set_halign(Gtk.Align.END)

        refresh = Gtk.Button()
        refresh.set_child(create_icon_widget("brp-view-refresh-symbolic", size=16))
        refresh.add_css_class("flat")
        refresh.set_tooltip_text(_("Refresh"))
        refresh.update_property([Gtk.AccessibleProperty.LABEL], [_("Refresh logs")])
        refresh.connect("clicked", lambda b: self._refresh_logs())
        toolbar.append(refresh)

        copy = Gtk.Button()
        copy.set_child(create_icon_widget("brp-edit-copy-symbolic", size=16))
        copy.add_css_class("flat")
        copy.set_tooltip_text(_("Copy"))
        copy.update_property([Gtk.AccessibleProperty.LABEL], [_("Copy logs")])
        copy.connect("clicked", lambda b: self._copy_logs())
        toolbar.append(copy)

        textview = Gtk.TextView()
        textview.set_editable(False)
        textview.set_monospace(True)
        textview.set_cursor_visible(False)
        self._logs_textview = textview

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(360)
        scroll.set_vexpand(True)
        scroll.set_child(textview)

        box.append(toolbar)
        box.append(scroll)
        dialog = content_dialog(_("Sunshine Logs"), box, height=560)
        self._refresh_logs()
        dialog.present(self)

    def _refresh_logs(self):
        tv = getattr(self, "_logs_textview", None)
        if tv is None:
            return
        tv.get_buffer().set_text(_("Loading…"))
        import threading

        def work():
            auth = self._get_sunshine_creds()  # worker: may wait for the keyring
            text = self.sunshine.get_logs(auth=auth)
            GLib.idle_add(self._set_logs_text, text)

        threading.Thread(target=work, daemon=True).start()

    def _set_logs_text(self, text):
        tv = getattr(self, "_logs_textview", None)
        if tv is None:
            return False
        tv.get_buffer().set_text(text or _("No logs available (Sunshine not running or no credentials)."))
        return False

    def _copy_logs(self):
        tv = getattr(self, "_logs_textview", None)
        if tv is None:
            return
        buf = tv.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        display = Gdk.Display.get_default()
        if display is not None:
            display.get_clipboard().set(text)
        self.show_toast(_("Copied"))

    # --- Game library (Sunshine apps API) --------------------------------

    def _moonlight_entry_settings(self) -> dict:
        """GTK thread: the choices saved in Preferences → Game library."""
        from big_remote_play.host.moonlight_entries import SETTINGS_KEY, settings_from

        return settings_from(self.config.get(SETTINGS_KEY))

    def _save_moonlight_entry_settings(self, settings: dict) -> None:
        from big_remote_play.host.moonlight_entries import SETTINGS_KEY, settings_from

        self.config.set(SETTINGS_KEY, settings_from(settings))

    def _moonlight_entry_screens(self) -> list:
        """GTK thread: the connected screens, numbered as Identify screens numbers them.

        Each one by the name Sunshine captures it by: on X11 the kernel's
        connector name, which can differ from X11's own (see display_connectors).
        """
        from big_remote_play.host.moonlight_entries import Screen

        kms = getattr(self, "_kms_connectors", None) or {}
        names = getattr(self, "_monitor_names", None) or {}
        return [Screen(kms.get(value, value), names.get(value) or value) for _label, value in getattr(self, "available_monitors", []) if value and value != "auto"]

    def _moonlight_entry_probe(self) -> tuple[bool, bool]:
        """Worker: (this Sunshine reads per-entry screen and bitrate, Steam is installed)."""
        from big_remote_play.host.moonlight_entries import sunshine_supports_app_overrides
        from big_remote_play.host.sunshine_manager import sunshine_executable
        from big_remote_play.utils.game_detector import STEAM_FLATPAK

        return sunshine_supports_app_overrides(sunshine_executable()), self.game_detector._launcher("steam", STEAM_FLATPAK) is not None

    def _sync_moonlight_entries(self, inputs) -> tuple:
        """Worker: offer exactly the chosen ready-made entries; ``inputs`` is (settings, screens) or None."""
        from big_remote_play.host.game_library import GameLibrary
        from big_remote_play.host.moonlight_entries import sunshine_supports_app_overrides, wanted_entries
        from big_remote_play.host.sunshine_manager import sunshine_executable
        from big_remote_play.utils.game_detector import STEAM_FLATPAK

        wanted: list[dict] = []
        if inputs is not None:
            settings, screens = inputs
            wanted = wanted_entries(
                settings,
                supported=sunshine_supports_app_overrides(sunshine_executable()),
                steam_launcher=self.game_detector._launcher("steam", STEAM_FLATPAK),
                screens=screens,
                global_prep_cmd=self.sunshine._config_value("global_prep_cmd", ""),
            )
        from big_remote_play.host import box_art

        screens_by_connector = {screen.connector: screen.label for screen in (inputs[1] if inputs is not None else [])}
        art = {"screens": screens_by_connector, "low_label": _low_bandwidth_label}
        for entry in wanted:
            picture = box_art.picture_for(entry, **art)
            if picture:
                entry["image-path"] = picture
        change, skipped = GameLibrary(self.sunshine, self._get_sunshine_creds).sync_entries(wanted)
        # Desktop and games without a picture of their own get theirs (Moonlight
        # showed every desktop entry as Sunshine's generic "DESKTOP" picture).
        if not self.sunshine.is_running():
            self.sunshine.edit_apps_file(lambda apps: box_art.decorate(apps, **art))
        if skipped:
            _log.info("Moonlight entries kept as the person made them: %s", ", ".join(skipped))
        return change, skipped

    def _moonlight_entries_backend(self):
        from .game_library_dialog import EntriesBackend

        return EntriesBackend(
            settings=self._moonlight_entry_settings,
            save_settings=self._save_moonlight_entry_settings,
            screens=self._moonlight_entry_screens,
            probe=self._moonlight_entry_probe,
            sync=lambda settings, screens: self._sync_moonlight_entries((settings, screens)),
        )

    def open_game_library_dialog(self, _widget=None):
        """Installed games offered in Moonlight; works with sharing on or off."""
        from big_remote_play.host.game_library import GameLibrary

        from .game_library_dialog import GameLibraryDialog

        dialog = GameLibraryDialog(GameLibrary(self.sunshine, self._get_sunshine_creds), self.game_detector, entries=self._moonlight_entries_backend())
        self._game_library_dialog = dialog
        dialog.present(self)
        return dialog

    def choose_custom_program(self) -> None:
        dialog = Gtk.FileDialog(title=_("Select executable"))

        def on_chosen(file_dialog, result) -> None:
            try:
                chosen = file_dialog.open_finish(result)
            except GLib.Error:
                return  # cancelled
            path = chosen.get_path()
            if path is not None:
                # The command is split as a shell line is: a space would end the path.
                self.custom_cmd_entry.set_text(shlex.quote(path))

        dialog.open(self._root_window(), None, on_chosen)

    # --- Server password (change / reset) --------------------------------

    def open_advanced_settings(self, _widget=None):
        """Full Sunshine server tuning + library fix, opened from the task itself."""
        from big_remote_play.ui.sunshine_preferences import SunshineSettings

        SunshineSettings().build_dialog().present(self)

    def open_password_dialog(self, _widget):
        # A form belongs in an adaptive sheet, not in a confirmation dialog.
        # Invalid input keeps the form open so credentials never need retyping.
        dialog = Adw.Dialog(title=_("Server password"))
        dialog.set_content_width(480)
        dialog.set_content_height(610)
        dialog.add_css_class("brp-dialog")
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        for edge in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{edge}")(20)
        description = Gtk.Label(
            label=_("Set the username and password used to manage the Sunshine server. If you forgot the current password, switch on “I forgot the current password” to reset it."),
            wrap=True,
            xalign=0,
        )
        description.add_css_class("dim-label")
        content.append(description)
        creds = self.credentials.cached()  # memory only: the form opens at once
        default_user = creds[0] if creds else DEFAULT_SUNSHINE_USER
        grp = Adw.PreferencesGroup()
        forgot_row = Adw.SwitchRow(title=_("I forgot the current password"))
        forgot_row.set_subtitle(_("Reset directly; the server will restart"))
        cur_user_row = Adw.EntryRow(title=_("Current Username"))
        cur_user_row.set_text(default_user)
        cur_pass_row = Adw.PasswordEntryRow(title=_("Current Password"))
        if creds:
            grp.set_description(_("Leave the current password empty to use the saved one."))
        new_user_row = Adw.EntryRow(title=_("New Username"))
        new_user_row.set_text(default_user)
        new_pass_row = Adw.PasswordEntryRow(title=_("New Password"))
        confirm_row = Adw.PasswordEntryRow(title=_("Confirm New Password"))
        forgot_row.set_title_lines(0)
        forgot_row.set_subtitle_lines(0)
        for row in (forgot_row, cur_user_row, cur_pass_row, new_user_row, new_pass_row, confirm_row):
            row.set_use_markup(False)
            grp.add(row)
        content.append(grp)
        error = Gtk.Label(wrap=True, xalign=0, visible=False)
        error.add_css_class("error")
        content.append(error)

        def on_forgot(switch, _pspec):
            reset = switch.get_active()
            cur_user_row.set_sensitive(not reset)
            cur_pass_row.set_sensitive(not reset)

        forgot_row.connect("notify::active", on_forgot)
        actions = Gtk.Box(spacing=12, halign=Gtk.Align.END)
        cancel = Gtk.Button(label=_("Cancel"))
        cancel.connect("clicked", lambda _button: dialog.close())
        save = Gtk.Button(label=_("Save"))
        save.add_css_class("suggested-action")
        actions.append(cancel)
        actions.append(save)
        content.append(actions)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_child(content)
        toolbar.set_content(scroll)
        dialog.set_child(toolbar)
        dialog.set_default_widget(save)

        def finished(ok: bool, message: str) -> None:
            save.set_sensitive(True)
            error.set_label(message)
            error.set_visible(not ok)
            if ok:
                dialog.close()
            if ok or not dialog.get_mapped():
                self.show_toast(message)

        def on_save(_button):
            new_user = new_user_row.get_text().strip()
            new_pass = new_pass_row.get_text()
            if not new_user or not new_pass:
                error.set_label(_("Username and password cannot be empty."))
                error.set_visible(True)
                (new_user_row if not new_user else new_pass_row).grab_focus()
                return
            if new_pass != confirm_row.get_text():
                error.set_label(_("New passwords do not match."))
                error.set_visible(True)
                confirm_row.grab_focus()
                return
            if forgot_row.get_active():
                if self._game_window_session is not None:
                    # Sunshine must restart, and only a new start captures the game again.
                    finished(False, _("Stop sharing the game window first."))
                    return
                self._reset_password_async(new_user, new_pass, finished)
            else:
                current = (cur_user_row.get_text().strip(), cur_pass_row.get_text())
                if creds and current == (creds[0], ""):
                    current = creds
                self._change_password_async(new_user, new_pass, current, finished)
            save.set_sensitive(False)

        save.connect("clicked", on_save)
        dialog.present(self)

    def _change_password_async(self, new_user, new_password, current, finished: Callable[[bool, str], None]):
        import threading

        def work():
            ok, message = self.sunshine.set_credentials(new_user, new_password, current=current)
            if ok:
                self._save_sunshine_creds(new_user, new_password)
            GLib.idle_add(finished, ok, message)
            GLib.idle_add(self._show_credentials_state)

        threading.Thread(target=work, daemon=True).start()

    def _reset_password_async(self, new_user, new_password, finished: Callable[[bool, str], None]):
        import threading

        def work():
            ok, message = self.sunshine.reset_credentials(new_user, new_password)
            if ok:
                self._save_sunshine_creds(new_user, new_password)
                if self.sunshine.is_running():
                    restarted, problem = self.sunshine.restart()
                    if not restarted:
                        ok, message = False, problem or message
            GLib.idle_add(finished, ok, message)
            GLib.idle_add(self._show_credentials_state)

        threading.Thread(target=work, daemon=True).start()

    def on_game_mode_changed(self, row, _param):
        source = self._source()
        launch = source in _LAUNCH_PLATFORMS
        if not self.loading_settings:
            self._game_position = None  # a place in the list of the source it was saved with
        games_were_shown = self.platform_games_expander.get_mapped()
        set_row_icon(self.game_mode_row, _SOURCE_ICONS[source])
        if launch:
            set_row_icon(self.platform_games_expander, _SOURCE_ICONS[source])
        self.platform_games_expander.set_visible(launch)
        self.platform_games_expander.set_expanded(launch)
        self.custom_app_expander.set_visible(source == "custom")
        self.custom_app_expander.set_expanded(source == "custom")
        self.game_window_expander.set_visible(source == "game_window")
        self.game_window_expander.set_expanded(source == "game_window")
        if launch:
            plat = _LAUNCH_PLATFORMS[source]
            # TRANSLATORS: {platform} is Steam or Lutris.
            self.platform_games_expander.set_title(_("{platform} games").format(platform=plat))
            if games_were_shown or not self.platform_games_expander.get_mapped():  # else showing it looked for them
                self.populate_game_list(plat)
        if source == "game_window" and not self.loading_settings:
            self.refresh_game_windows()
        self._sync_game_window_timer()
        self._sync_game_window_summary()
        self._sync_quality_controls()

    def populate_game_list(self, plat):
        """Show the games found earlier, and look for ones installed or removed since."""
        self._show_games(plat)
        find = {"Steam": self.game_detector.detect_steam, "Lutris": self.game_detector.detect_lutris}[plat]

        def found(games: list[dict]) -> None:
            if games != self.detected_games.get(plat):
                self.detected_games[plat] = games
                self._show_games(plat)

        def failed(_error: BaseException) -> None:
            if plat not in self.detected_games:
                # TRANSLATORS: {platform} is Steam or Lutris.
                self._show_games(plat, _("The {platform} games could not be read").format(platform=plat))

        self._games_worker.submit(find, found, failed=failed)

    def _show_games(self, plat: str, problem: str = "") -> None:
        games = self.detected_games.get(plat)
        if games and self._game_position is not None:
            if 0 <= self._game_position < len(games):
                self._game_key = games[self._game_position]["key"]
            self._game_position = None
            self._schedule_save_host_settings()
        chosen = next((index for index, game in enumerate(games or ()) if game["key"] == self._game_key), None)
        self._listed_games = list(games or ())
        if chosen is None:
            self._listed_games.insert(0, None)  # the row always has something selected
        if games:
            nothing = _("Choose game from list")
        else:
            # TRANSLATORS: {platform} is Steam or Lutris.
            nothing = problem or _("Checking…") if games is None else _("No games found in {platform}").format(platform=plat)
        self._showing_games = True  # not a choice of the person
        self.game_list_row.set_model(Gtk.StringList.new([nothing if game is None else game["name"] for game in self._listed_games]))
        self.game_list_row.set_selected(chosen or 0)
        self._showing_games = False

    def _selected_game(self) -> dict | None:
        index = self.game_list_row.get_selected()
        return self._listed_games[index] if index < len(self._listed_games) else None

    def _on_game_selected(self, *_args) -> None:
        if not self._showing_games:
            game = self._selected_game()
            self._game_key, self._game_position = game["key"] if game is not None else "", None
            self._schedule_save_host_settings()

    def _look_for_games(self, *_args) -> None:
        """Overview is shown again: a game may have been installed since."""
        if not self.loading_settings and self._source() in _LAUNCH_PLATFORMS:
            self.populate_game_list(_LAUNCH_PLATFORMS[self._source()])

    def save_host_settings(self, *_args):
        if getattr(self, "loading_settings", False):
            return
        h = self.config.get("host", {})
        if not isinstance(h, dict):
            h = {}
        monitor_idx = self.monitor_row.get_selected()
        monitor_output_name = self.available_monitors[monitor_idx][1] if 0 <= monitor_idx < len(self.available_monitors) else "auto"
        gpu = self._selected_gpu()
        source = self._source()
        legacy_index = {value: key for key, value in _LEGACY_SOURCE_BY_INDEX.items()}
        h.update(
            {
                "source": source,
                # Older versions read only this position; Game Window did not exist there.
                "mode_idx": legacy_index.get(source, 0),
                "game_window_identity": self._game_window_identity,
                "game_window_all": self.game_window_all_row.get_active(),
                "custom_name": self.custom_name_entry.get_text(),
                "custom_cmd": self.custom_cmd_entry.get_text(),
                "auto_quality": self.auto_quality_row.get_active(),
                "auto_signature": self._auto_signature,
                "fps_idx": self.fps_row.get_selected(),
                "bandwidth_mbps": self.bandwidth_row.get_value(),
                "monitor_idx": self.monitor_row.get_selected(),
                "monitor_output_name": monitor_output_name,
                "gpu_encoder": gpu["encoder"],
                "gpu_adapter": gpu["adapter"],
                "platform_idx": self.platform_row.get_selected(),
                "audio_play_on_host": self.audio_play_here_row.get_active(),
                "audio_game_only": self.audio_game_only_row.get_active(),
                "audio_send_microphone": self.audio_microphone_row.get_active(),
                "audio_send_calls": self.audio_calls_row.get_active(),
                "audio_output_name": self._selected_audio_sink(),
                "upnp": self.upnp_row.get_active(),
                "ipv6": self.ipv6_row.get_active(),
                "webui_anyone": self.webui_anyone_row.get_active(),
                "efficient_codecs": self.codecs_row.get_active(),
                "hdr_to_sdr": self.hdr_sdr_row.get_active(),
                "share_resolution": self._share_resolution(),
                "optimization_mode": self.optimization_row.get_selected(),
                "wifi_mode": self.wifi_row.get_active(),
                "gamepad_type": self._gamepad_type(),
                **self.input_priority.values(),
                **self.touch_controls.values(),
            }
        )

        h.pop("gpu_idx", None)
        if self._game_position is None:
            h["game_key"] = self._game_key
            h.pop("game_list_idx", None)

        self.config.set("host", h)

        # The host cannot infer the client-requested frame rate.
        self.perf_monitor.set_target_fps(0)  # Client FPS cannot be inferred on the host.

        # Update monitor target Bandwidth live
        self.perf_monitor.set_target_bandwidth(self.bandwidth_row.get_value())

        # Sync to Sunshine Config — build the full mapping, then write once.
        try:
            from big_remote_play.ui.sunshine_preferences import SunshineConfigManager, connected_clients, web_ui_origin

            scm = SunshineConfigManager()

            bw = int(self.bandwidth_row.get_value() * 1000)  # Mbps -> Kbps

            sunshine_settings = {
                # Big Remote Play forwards the ports itself and checks them (router_ports).
                "upnp": "disabled",
                "address_family": "both" if self.ipv6_row.get_active() else "ipv4",
                "origin_web_ui_allowed": web_ui_origin(self.webui_anyone_row.get_active(), scm.config.get("origin_web_ui_allowed", "lan")),
                "stream_audio": "enabled",
                "max_bitrate": str(bw) if bw > 0 else "0",
                "channels": connected_clients(scm.config.get("channels")),
                "gamepad": self._gamepad_type(),
                **self._encoding_settings(),
            }
            if not scm.update(sunshine_settings):
                self._tell_sunshine_settings_not_saved(scm.load_error)

        except Exception as e:  # noqa: BLE001 - the settings of this app are already saved
            _log.error(f"Error syncing to Sunshine config: {e}")

    @staticmethod
    def _select_saved_index(row, value, fallback=0) -> None:
        model = row.get_model()
        count = model.get_n_items() if model is not None else 0
        index = value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < count else fallback
        row.set_selected(index if index < count else Gtk.INVALID_LIST_POSITION)

    def _select_saved_gpu(self, saved: dict) -> None:
        encoder, adapter = saved.get("gpu_encoder"), saved.get("gpu_adapter")
        if not isinstance(encoder, str) or not isinstance(adapter, str):
            self._select_saved_index(self.gpu_row, saved.get("gpu_idx", 0))  # as older versions saved it
            return
        index = next((index for index, gpu in enumerate(self.available_gpus) if (gpu["encoder"], gpu["adapter"]) == (encoder, adapter)), None)
        if index is None:
            index = len(self.available_gpus)
            name = encoder.upper() if adapter == "auto" else f"{encoder.upper()} ({Path(adapter).name})"
            label = _("Unavailable: {device}").format(device=name)
            self.available_gpus.append({"label": label, "encoder": encoder, "adapter": adapter, "gone": "yes"})
            self.gpu_row.get_model().append(label)
        self.gpu_row.set_selected(index)

    def load_settings(self):
        self.loading_settings = True
        try:
            # Sync from Sunshine Config first
            try:
                from big_remote_play.ui.sunshine_preferences import SunshineConfigManager

                scm = SunshineConfigManager()

                # Sunshine's file decides these (_READ_FROM_SUNSHINE): Advanced server settings writes them too.
                h = self.config.get("host", {})
                if not isinstance(h, dict):
                    h = {}
                h["ipv6"] = scm.get("address_family", "ipv4") == "both"
                h["webui_anyone"] = scm.get("origin_web_ui_allowed", "lan") == "wan"

                # Reverse Map Codecs
                # 1 disables advertising; 0 means automatic capability detection.
                hevc = scm.get("hevc_mode", "0")
                av1 = scm.get("av1_mode", "0")
                h["efficient_codecs"] = hevc != "1" or av1 != "1"

                # Reverse Map Wi-Fi (FEC)
                # Values above the normal 20% setting mean extra correction.
                fec = int(scm.get("fec_percentage", "20"))
                h["wifi_mode"] = fec > 20

                # Reverse Map Optimization
                # Heuristic based on nvenc_preset
                nv_preset = scm.get("nvenc_preset", "4")
                if nv_preset in ["1", "2"]:
                    h["optimization_mode"] = 0  # Low Latency
                elif nv_preset in ["5", "6", "7"]:
                    h["optimization_mode"] = 2  # High Quality
                else:
                    h["optimization_mode"] = 1  # Balanced

                # Reverse Map Bandwidth
                bw_kbps = int(scm.get("max_bitrate", "0"))
                h["bandwidth_mbps"] = bw_kbps / 1000.0

                self.config.set("host", h)
            except Exception as e:  # noqa: BLE001 - one bad value never keeps the page from opening
                _log.error(f"Error syncing from Sunshine config: {e}")

            h = self.config.get("host", {})
            if not isinstance(h, dict):
                h = {}
            if not h:
                return
            source = h.get("source")
            if source not in _SOURCE_KEYS:
                source = _LEGACY_SOURCE_BY_INDEX.get(h.get("mode_idx", 0), "desktop")
            identity = h.get("game_window_identity", "")
            # Only a game identity is kept, never a window id from another session.
            self._game_window_identity = identity if isinstance(identity, str) and len(identity) <= 200 else ""
            self.game_window_all_row.set_active(h.get("game_window_all") is True)
            key, position = h.get("game_key"), h.get("game_list_idx")
            self._game_key = key if isinstance(key, str) else ""
            # Older versions saved the game by its position in the list.
            self._game_position = position if key is None and source in _LAUNCH_PLATFORMS and isinstance(position, int) else None
            self._select_source(source)
            if source in _LAUNCH_PLATFORMS:
                self.populate_game_list(_LAUNCH_PLATFORMS[source])
            self.custom_name_entry.set_text(h.get("custom_name", ""))
            self.custom_cmd_entry.set_text(h.get("custom_cmd", ""))

            # New Separate Settings
            # "fps_idx" only exists in a configuration a previous version wrote,
            # so an updating user keeps the picture they had chosen by hand.
            self.auto_quality_row.set_active(bool(h.get("auto_quality", "fps_idx" not in h)))
            self._auto_signature = str(h.get("auto_signature", ""))
            fps_idx = h.get("fps_idx", 1)
            self._select_saved_index(self.fps_row, fps_idx, 1)

            # Update monitor target FPS
            self.perf_monitor.set_target_fps(0)  # Client FPS cannot be inferred on the host.

            bw_val = h.get("bandwidth_mbps", 0)
            self.bandwidth_row.set_value(bw_val)
            self.perf_monitor.set_target_bandwidth(bw_val)

            saved_monitor = h.get("monitor_output_name")
            if isinstance(saved_monitor, str):
                # A screen saved under its kernel name (listed twice by older
                # versions) is the same screen as its X11 name.
                x11_names = {kms: x11 for x11, kms in self._kms_connectors.items()}
                values = [value for _label, value in self.available_monitors]
                if saved_monitor not in values:
                    saved_monitor = x11_names.get(saved_monitor, saved_monitor)
                monitor_idx = next(
                    (index for index, (_label, value) in enumerate(self.available_monitors) if value == saved_monitor),
                    0,
                )
                self._select_saved_index(self.monitor_row, monitor_idx)
            else:
                # Older versions only stored the list position. The next save
                # migrates it to the connector name, which survives reordering.
                self._select_saved_index(self.monitor_row, h.get("monitor_idx", 0))
            self._select_saved_gpu(h)
            self._select_saved_index(self.platform_row, h.get("platform_idx", 0))

            # Audio Mode
            play_on_host = h.get("audio_play_on_host")
            if not isinstance(play_on_host, bool):
                # Older versions stored "audio_mode", where 1 meant "Other computer" only.
                play_on_host = h.get("audio_mode") != 1
            self.audio_play_here_row.set_active(play_on_host)
            self.audio_game_only_row.set_active(h.get("audio_game_only", True) is not False)
            # Only an explicit choice turns either on.
            self.audio_microphone_row.set_active(h.get("audio_send_microphone") is True)
            self.audio_calls_row.set_active(h.get("audio_send_calls") is True)
            self._show_microphone_state(None)
            self._show_calls_kept_out(())
            desired_output = h.get("audio_output_name", "")
            if desired_output in self._audio_choice_names:
                self.audio_output_row.set_selected(self._audio_choice_names.index(desired_output))
            self._sync_audio_controls()

            self.upnp_row.set_active(h.get("upnp", False))
            self.ipv6_row.set_active(h.get("ipv6", False))
            self.webui_anyone_row.set_active(h.get("webui_anyone", False))

            self.codecs_row.set_active(h.get("efficient_codecs", True))
            self.hdr_sdr_row.set_active(h.get("hdr_to_sdr", True) is not False)
            # Older versions stored an on/off "match the device" switch.
            saved = h.get("share_resolution", "client" if h.get("match_client_resolution") is True else "")
            self.share_resolution_row.set_selected(self.share_resolution_values.index(saved) if saved in self.share_resolution_values else 0)
            self.optimization_row.set_selected(h.get("optimization_mode", 1))
            self.wifi_row.set_active(h.get("wifi_mode", False))
            self.gamepad_row.set_selected(touch_control.GAMEPAD_TYPES.index(touch_control.gamepad_setting(h.get("gamepad_type"))))
            self.input_priority.load(h)
            self.touch_controls.load(h)
            self.input_priority.set_pause_touch(touch_control.priority_pauses_touch(self.touch_controls.effective_mode))
        finally:
            self.loading_settings = False

    def _tell_sunshine_settings_not_saved(self, unreadable: str) -> None:
        if unreadable:
            self.show_toast(_("Sunshine's settings file could not be read, so it was left as it is. Check its permissions or contents."))
        else:
            self.show_toast(_("Could not save the server configuration."))

    def connect_settings_signals(self):
        for r in [self.upnp_row, self.ipv6_row, self.webui_anyone_row, self.codecs_row, self.wifi_row, self.audio_play_here_row, self.audio_game_only_row, self.hdr_sdr_row, self.game_window_all_row]:
            r.connect("notify::active", self._schedule_save_host_settings)
        for r in (self.audio_microphone_row, self.audio_calls_row):
            r.connect("notify::active", self.on_audio_sharing_choice_changed)

        for r in [
            self.game_mode_row,
            self.monitor_row,
            self.gpu_row,
            self.platform_row,
            self.audio_output_row,
            self.optimization_row,
            self.fps_row,
            self.share_resolution_row,
            self.gamepad_row,
        ]:
            r.connect("notify::selected", self._schedule_save_host_settings)

        for r in [self.bandwidth_row]:
            r.connect("notify::value", self._schedule_save_host_settings)

        self.auto_quality_row.connect("notify::active", self._on_auto_quality_toggled)
        # The page summary follows whatever the rows currently say, automatic or not.
        for row, signal in (
            (self.fps_row, "notify::selected"),
            (self.gpu_row, "notify::selected"),
            (self.bandwidth_row, "notify::value"),
            (self.monitor_row, "notify::selected"),
            (self.platform_row, "notify::selected"),
            (self.optimization_row, "notify::selected"),
            (self.codecs_row, "notify::active"),
            (self.wifi_row, "notify::active"),
            (self.hdr_sdr_row, "notify::active"),
            (self.share_resolution_row, "notify::selected"),
        ):
            row.connect(signal, lambda *_a: self._sync_quality_controls())
        for r in [self.custom_name_entry, self.custom_cmd_entry]:
            r.connect("notify::text", self._schedule_save_host_settings)

    def _gamepad_type(self) -> str:
        """Sunshine's ``gamepad`` value from Preferences → Controller type."""
        index = self.gamepad_row.get_selected()
        types = touch_control.GAMEPAD_TYPES
        return types[index] if 0 <= index < len(types) else touch_control.DEFAULT_GAMEPAD

    def _schedule_save_host_settings(self, *_args):
        """Coalesce a burst of row-change signals into a single settings write."""
        if getattr(self, "loading_settings", False):
            return
        if self._save_timer_id is not None:
            GLib.source_remove(self._save_timer_id)
        self._save_timer_id = GLib.timeout_add(300, self._flush_save_host_settings)

    def _flush_save_host_settings(self) -> bool:
        self._save_timer_id = None
        self.save_host_settings()
        return False

    def on_reset_clicked(self, button):
        from .network_common import confirm

        confirm(
            self,
            _("Restore Defaults"),
            _("What to share, picture, sound, controls, network and administration access go back to their defaults. Paired devices, the game library and the Sunshine password stay."),
            _("Restore"),
            self.reset_to_defaults,
        )

    def reset_to_defaults(self):
        from big_remote_play.ui.sunshine_preferences import SunshineConfigManager

        scm = SunshineConfigManager()
        if not scm.update(dict.fromkeys(_READ_FROM_SUNSHINE)):
            self._tell_sunshine_settings_not_saved(scm.load_error)
            return
        stored = self.config.set("host", self.config.default_config()["host"])
        stored = self.config.set("pointer_capture", "") and stored
        self._sync_pointer_capture_row()
        self.load_settings()
        self._apply_auto_quality(force=True)
        self.show_toast(_("Settings Restored") if stored else _("Could not save the change."))

    def cleanup(self):
        self._close_monitor_identifiers()
        # A Game Window share goes on like Sunshine does; only this window's
        # list refresh and its watch stop (the next window adopts the share).
        if hasattr(self, "_game_window_worker"):
            self._game_window_worker.close()
        if self._game_window_timer_id is not None:
            GLib.source_remove(self._game_window_timer_id)
            self._game_window_timer_id = None
        self._stop_capture_watch()
        # Sharing goes on without this window, without the priority it gave.
        self.input_priority.close()
        self.touch_controls.close()
        if hasattr(self, "_internet_worker"):
            self._internet_worker.close()
        if hasattr(self, "support_center"):
            self.support_center.close()
        if self._support_check_id is not None:
            GLib.source_remove(self._support_check_id)
            self._support_check_id = None
        for name in ("_pin_worker", "_cursor_worker"):
            worker = getattr(self, name, None)
            if worker is not None:
                worker.close()
        if hasattr(self, "_pair_busy_worker"):
            self._pair_busy_worker.close()
            self._end_stream_worker.close()
            self._credentials_worker.close()
            self._firewall_worker.close()
            self._controllers_worker.close()
        self._closed = True
        if hasattr(self, "perf_monitor"):
            self.perf_monitor.stop_monitoring()
        # Sessions still on screen end with this window, as far as it knows.
        for record in [record for record in getattr(self, "_history_sessions", {}).values() if record]:
            try:
                self.share_history_card.history.finish(record)
            except Exception as error:  # noqa: BLE001 - a history line never blocks closing
                _log.warning("Could not close a connection history entry: %s", error)
        if hasattr(self, "_history_sessions"):
            self._history_sessions.clear()
        self._follow_worker.close()
        self._games_worker.close()
        self._stop_router_renewal()
        stop_pin_listener = self.stop_pin_listener
        if callable(stop_pin_listener):
            stop_pin_listener()

        if self._save_timer_id is not None:
            # Flush a pending debounced save so edits aren't lost on close.
            GLib.source_remove(self._save_timer_id)
            self._save_timer_id = None
            self.save_host_settings()

        # Sharing continues after the window closes. The audio session keeps its
        # ownership record, so the next start adopts or cleans up its bridges.
        self._stop_audio_watch()
