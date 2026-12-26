import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
import ipaddress
import logging
import re
from collections.abc import Callable

from gi.repository import Adw, Gtk

_log = logging.getLogger("big-remoteplay")

from html import unescape

from big_remote_play import paths
from big_remote_play.host.sunshine_manager import SunshineHost
from big_remote_play.utils import sunshine_conf
from big_remote_play.utils.i18n import _
from big_remote_play.utils.icons import create_icon_widget
from big_remote_play.utils.sunshine_credentials import LEGACY_SECRET_KEYS, load_sunshine_credentials
from big_remote_play.utils.system_check import SystemCheck
from big_remote_play.utils.uri import open_path

from .components import set_row_icon, sidebar_dialog
from .network_common import Worker, confirm, message_row, turn_on_again


def live_apply_blocked() -> str | None:
    """Why settings cannot be pushed to the running server now, if they cannot.

    During a Game Window share the running server is the private screen's. A
    pushed capture method (KMS, auto) would let it read the real monitors."""
    from big_remote_play.host.sunshine_manager import game_window_screen

    if game_window_screen()[0]:
        return _("Game Window is sharing: the settings are saved and apply the next time you share.")
    return None


def web_ui_origin(anyone: bool, current: str) -> str:
    """Who may open Sunshine's web interface: "wan" when the person allows
    anyone; otherwise their own narrower choice ("pc", this computer only) is
    kept rather than widened to the local network, also when a comment after it
    left a space that makes Sunshine ignore it."""
    if anyone:
        return "wan"
    current = current.strip()
    return current if current in ("pc", "lan") else "lan"


def current_web_ui_origin() -> str:
    try:
        return SunshineConfigManager().config.get("origin_web_ui_allowed", "lan")
    except OSError:
        return "lan"


# Sunshine 0.23 refuses a second player unless "channels" (Maximum Connected
# Clients) is raised; releases from 2025 on have no limit and ignore it. Four
# covers the local-multiplayer games people share (two to four players).
CONNECTED_CLIENTS = 4


def connected_clients(current: object) -> str:
    """How many devices may play at once: several, never fewer than the person chose."""
    try:
        chosen = int(str(current).strip())
    except (TypeError, ValueError):
        chosen = 0
    return str(max(chosen, CONNECTED_CLIENTS))


def current_connected_clients() -> str:
    try:
        return connected_clients(SunshineConfigManager().config.get("channels"))
    except OSError:
        return str(CONNECTED_CLIENTS)


class SunshineConfigManager:
    def __init__(self):
        self.config_dir = paths.SUNSHINE_CONFIG_DIR
        self.config_file = self.config_dir / "sunshine.conf"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.config = {}
        self.load()

    def load(self):
        self.config = {}
        # An unreadable file is never taken as empty: saving would replace it
        # with only the keys this page knows, losing the user's own.
        self.load_error = ""
        try:
            self.config = sunshine_conf.values(sunshine_conf.read(self.config_file))
        except OSError as e:
            self.load_error = str(e)
            _log.error("Error loading Sunshine config: %s", e)

    def get(self, key, default=None):
        return self.config.get(key, str(default))

    def set(self, key, value) -> bool:
        return self.update({key: value})

    def update(self, values: dict) -> bool:
        """Set these options (``None`` removes one) in one write; every other line stays as it is.

        The previous file is kept as ``sunshine.conf.previous``.
        """
        # An older version's password is moved to the keyring, and removed here, by SunshineCredentials.
        changes = {key: None if value is None else str(value) for key, value in values.items() if key not in LEGACY_SECRET_KEYS}
        try:
            sunshine_conf.update(self.config_file, changes)
            return True
        except OSError as error:
            _log.error("Sunshine config not saved: %s", error)
            return False
        finally:
            self.load()


_HTTPS_ORIGIN = re.compile(r"https://(\[[0-9A-Fa-f:.]+\]|[\w.-]+)(:\d{1,5})?")


def _is_ip_address(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def entry_problem(key: str, text: str) -> str:
    """Why Sunshine could not use ``text`` as this option, or ``""``. Empty is its own default."""
    if key in ("bind_address", "external_ip") and text and not _is_ip_address(text):
        return _("This is not an IP address, so it was not saved.")
    if key == "csrf_allowed_origins" and text and not all(_HTTPS_ORIGIN.fullmatch(origin.strip()) for origin in text.split(",")):
        return _("Not saved: write each origin as https://name or https://name:port, separated by commas.")
    return ""


class SunshineSettings:
    """Builds the advanced server settings sheet and owns its config access.

    There are enough settings that a single scrolling page put every category
    behind an expander. The sheet uses a category sidebar instead, so each page
    stays short and the current category is always visible.
    """

    def __init__(self) -> None:
        self.config = SunshineConfigManager()
        # Shares the same config dir as SunshineHost; used for live API apply/reload.
        self.sunshine = SunshineHost()
        self._worker = Worker()

    def build_dialog(self) -> Adw.Dialog:
        pages = [(title, icon, self._build_page(description, fill)) for title, icon, description, fill in self._categories()]
        dialog = sidebar_dialog(_("Advanced server settings"), pages)
        content = dialog.get_child()
        dialog.set_child(None)
        dialog.set_child(Adw.ToastOverlay(child=content))  # the window's own toasts are behind the sheet
        dialog.connect("closed", lambda _dialog: self._worker.close())
        return dialog

    def _categories(self):
        return (
            # Explain which page owns each setting; the host must not claim to
            # set the resolution or frame rate requested by a client.
            (
                _("General"),
                "brp-preferences-symbolic",
                _("Expert settings. The sharing page controls capture, sound and the bitrate limit; the connecting PC controls resolution and frame rate."),
                lambda group: self._add_options(group, self.get_general_options()),
            ),
            (_("Input"), "brp-input-keyboard-symbolic", _("Keyboard, mouse and gamepad"), lambda group: self._add_options(group, self.get_input_options())),
            (_("Audio/Video"), "brp-video-display-symbolic", _("Capture, compression and stream limits"), lambda group: self._add_options(group, self.get_av_options())),
            (_("Network"), "brp-network-workgroup-symbolic", _("Ports and connectivity"), lambda group: self._add_options(group, self.get_network_options())),
            (_("Advanced"), "brp-preferences-other-symbolic", _("Advanced options"), lambda group: self._add_options(group, self.get_advanced_options())),
            (_("Config Files"), "brp-document-properties-symbolic", _("Configuration files and logs"), self.setup_config_files_tab),
            (_("Apply or reload"), "brp-service-symbolic", _("Push these settings to Sunshine and restart it (no manual stop)."), self.setup_maintenance_tab),
            (_("NVIDIA NVENC"), "brp-quality-symbolic", _("NVIDIA Encoder"), lambda group: self._add_options(group, self.get_nvenc_options())),
            (_("Intel QuickSync"), "brp-quality-symbolic", _("Intel Encoder"), lambda group: self._add_options(group, self.get_qsv_options())),
            (_("AMD AMF"), "brp-quality-symbolic", _("AMD Encoder"), lambda group: self._add_options(group, self.get_amf_options())),
            (_("VA-API"), "brp-quality-symbolic", _("VA-API Encoder (Linux)"), lambda group: self._add_options(group, self.get_vaapi_options())),
            (_("Software"), "brp-quality-symbolic", _("CPU Encoding"), lambda group: self._add_options(group, self.get_software_options())),
        )

    def _build_page(self, description, fill):
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(description=description)
        fill(group)
        if self.config.load_error:
            problem = Adw.PreferencesGroup()
            problem.add(message_row(_("Sunshine's settings file could not be read, so it was left as it is. Check its permissions or contents."), "", "dialog-warning-symbolic"))
            page.add(problem)
            group.set_sensitive(fill == self.setup_config_files_tab)  # the others would show Sunshine's defaults as the choices made
        page.add(group)
        return page

    def _add_options(self, group, options):
        for option in options:
            row = self.create_option_row(option)
            if row:
                group.add(row)

    def create_option_row(self, opt):
        # Unpack option tuple
        # Now supports optional description: (key, label, type, default, choices, description)
        if len(opt) == 6:
            key, label, type_, default, choices, description = opt
        else:
            key, label, type_, default, choices = opt
            description = None

        current_val = self.config.get(key, default)

        row = None
        if type_ == "switch":
            row = Adw.SwitchRow(use_markup=False)
            row.set_title(label)
            row.set_active(sunshine_conf.is_on(current_val))

            self._save_changes(row, "active", key, lambda active: str(active).lower())

        elif type_ == "entry":
            row = Adw.EntryRow(use_markup=False)
            row.set_title(label)
            row.set_text(str(current_val))
            row.set_show_apply_button(True)
            self._save_applied_text(row, key)

        elif type_ == "spin":
            lower, upper = choices or (0, 100000)  # Sunshine ignores a number outside its own limits
            row = Adw.SpinRow.new_with_range(lower, upper, 1)
            row.set_use_markup(False)
            row.set_title(label)
            try:
                val = float(current_val)
            except ValueError:
                val = float(default)
            row.set_value(val if lower <= val <= upper else float(default))
            self._save_changes(row, "value", key, int)

        elif type_ == "combo":
            row = Adw.ComboRow(use_markup=False, use_subtitle=True)  # a long choice would be cut beside the title
            row.set_title(label)

            choices = [choice if isinstance(choice, tuple) else (choice, choice) for choice in choices]
            if not current_val.strip():
                current_val = default
            if current_val not in dict(choices):
                choices.append((current_val, current_val))  # set by hand, or by a newer Sunshine
            keys = [value for value, _name in choices]
            row.set_model(Gtk.StringList.new([name for _value, name in choices]))
            row.set_selected(keys.index(current_val))

            self._save_changes(row, "selected", key, keys.__getitem__)

        if row and description:
            if isinstance(row, (Adw.EntryRow, Adw.ComboRow)):  # no subtitle, or one that shows the choice
                row.set_tooltip_text(unescape(description))
                row.update_property([Gtk.AccessibleProperty.DESCRIPTION], [unescape(description)])
            else:
                row.set_subtitle(unescape(description))

        return row

    def _save_changes(self, row: Gtk.Widget, prop: str, key: str, option_value: Callable) -> None:
        """Save each change of the row; one that cannot be saved is taken back."""
        saved = row.get_property(prop)

        def on_change(widget: Gtk.Widget, _pspec: object) -> None:
            nonlocal saved
            chosen = widget.get_property(prop)
            if chosen == saved:
                return
            if self.config.set(key, option_value(chosen)):
                saved = chosen
            else:
                widget.set_property(prop, saved)
                self._toast_not_saved(widget)

        row.connect(f"notify::{prop}", on_change)

    def _save_applied_text(self, row: Adw.EntryRow, key: str) -> None:
        """Save the text when the person applies it, if Sunshine can use it."""
        saved = row.get_text()

        def on_apply(entry: Adw.EntryRow) -> None:
            nonlocal saved
            text = entry.get_text().strip()
            problem = entry_problem(key, text)
            if problem:
                entry.add_css_class("error")
                self._toast(entry, problem)
                return
            entry.remove_css_class("error")
            if self.config.set(key, text or None):
                saved = text
            else:
                entry.set_text(saved)
                self._toast_not_saved(entry)

        row.connect("apply", on_apply)

    def _toast_not_saved(self, widget: Gtk.Widget) -> None:
        if self.config.load_error:
            self._toast(widget, _("Sunshine's settings file could not be read, so it was left as it is. Check its permissions or contents."))
        else:
            self._toast(widget, _("Could not save the server configuration."))

    def setup_config_files_tab(self, group):
        files = [
            (_("Apps File"), self.sunshine.data_file("file_apps"), _("The file that stores Sunshine's current app list.")),
            (_("Credentials File"), self.sunshine.data_file("credentials_file"), _("Store Username/Password separately from Sunshine's state file.")),
            (_("Logfile Path"), self.sunshine.data_file("log_path"), _("The file that stores Sunshine's current logs.")),
            (
                _("Private Key"),
                self.sunshine.data_file("pkey"),
                _("The private key used for the web UI and Moonlight client pairing. For best compatibility, this should be an RSA-2048 private key."),
            ),
            (
                _("Certificate"),
                self.sunshine.data_file("cert"),
                _("The certificate used for the web UI and Moonlight client pairing. For best compatibility, this should have an RSA-2048 public key."),
            ),
            (_("State File"), self.sunshine.data_file("file_state"), _("The file that stores Sunshine's current state.")),
            (_("Configuration file"), self.config.config_file, _("The main configuration file for Sunshine.")),
        ]

        for name, path, desc in files:
            exists = path.exists()
            row = Adw.ActionRow(use_markup=False, title=name, tooltip_text=desc)
            row.set_subtitle(str(path) if exists else _("Not created yet: {path}").format(path=path))

            btn = Gtk.Button(valign=Gtk.Align.CENTER, sensitive=exists)
            btn.set_child(create_icon_widget("brp-folder-open-symbolic", size=16))
            btn.add_css_class("flat")
            open_label = _("Open")
            btn.set_tooltip_text(open_label)
            btn.update_property([Gtk.AccessibleProperty.LABEL], [open_label])
            btn.connect("clicked", open_path, path)

            row.add_suffix(btn)
            group.add(row)

    def setup_maintenance_tab(self, group):
        runtime_row = Adw.ActionRow(use_markup=False, title=_("Sunshine Runtime"), subtitle=_("Checking…"))
        set_row_icon(runtime_row, "brp-service-symbolic")
        runtime_row.connect("map", self._read_runtime)
        group.add(runtime_row)

        # Live config via the Sunshine API (only meaningful while it runs). The
        # file (SunshineConfigManager) stays the pre-start source of truth.
        live_row = Adw.ActionRow(use_markup=False)
        live_row.set_title(_("Apply to Running Server"))
        live_row.set_subtitle(_("Push these settings to Sunshine and restart it (no manual stop)."))
        apply_btn = Gtk.Button(label=_("Apply"))
        apply_btn.add_css_class("suggested-action")
        apply_btn.set_valign(Gtk.Align.CENTER)
        apply_btn.connect("clicked", self.on_apply_live_clicked)
        live_row.add_suffix(apply_btn)
        group.add(live_row)

        reload_row = Adw.ActionRow(use_markup=False)
        reload_row.set_title(_("Reload from Running Server"))
        reload_row.set_subtitle(_("Read the server's current configuration into these settings."))
        reload_btn = Gtk.Button(label=_("Reload"))
        reload_btn.set_valign(Gtk.Align.CENTER)
        reload_btn.connect("clicked", self.on_reload_live_clicked)
        reload_row.add_suffix(reload_btn)
        group.add(reload_row)

        # NOTE: server password change/reset lives in the body (Server →
        # Management → Server Password). Not duplicated here.

    def _read_runtime(self, row: Adw.ActionRow) -> None:
        """Ask the program itself once the row can be seen: it may take seconds to answer."""

        def show(answer: tuple[bool, str]) -> None:
            available, detail = answer
            row.set_subtitle(detail)
            if available:
                row.remove_css_class("error")
            else:
                row.add_css_class("error")
            set_row_icon(row, "brp-service-symbolic" if available else "brp-network-offline-symbolic")

        self._worker.submit(SystemCheck().check_sunshine_runtime, show, keep_previous=True)

    def _refused(self) -> str:
        """Why nothing was sent to the Sunshine that answers, or ``""``."""
        return _("Sunshine's certificate changed, so nothing was sent to it. See Check this computer in Support.") if self.sunshine.refused_certificate else ""

    def _api_auth(self) -> tuple[str, str] | None:
        """Worker thread only: reads the keyring (bounded)."""
        return load_sunshine_credentials(conf_path=self.config.config_file)

    def _toast(self, widget: Gtk.Widget, message: str) -> None:
        overlay = widget.get_ancestor(Adw.ToastOverlay)
        if overlay is not None:  # None once the sheet is closed
            label = Gtk.Label(label=message, wrap=True, max_width_chars=36, xalign=0)  # a plain title is cut to one line
            label.add_css_class("heading")
            overlay.add_toast(Adw.Toast(custom_title=label, timeout=10))
            overlay.announce(message, Gtk.AccessibleAnnouncementPriority.MEDIUM)  # libadwaita reads only plain titles aloud

    def on_apply_live_clicked(self, btn: Gtk.Button) -> None:
        def ready() -> str | None:
            """Why the settings cannot be applied now, "" when a device may be playing, None to go on."""
            if not self.sunshine.is_running():
                return _("Sunshine is not running. Settings are saved to file.")
            blocked = live_apply_blocked()
            if blocked:
                return blocked
            return None if self.sunshine.running_app_id() == 0 else ""

        def decide(answer: str | None) -> None:
            if answer is None:
                self._apply_live(btn)
            elif answer:
                self._toast(btn, answer)
            elif btn.get_mapped():
                confirm(
                    btn,
                    _("Restart Sunshine now?"),
                    _("Every device playing now is disconnected and can reconnect right after. Without a restart, the saved settings apply the next time Sunshine starts."),
                    _("Restart"),
                    lambda: self._apply_live(btn),
                )

        self._work(btn, ready, decide)

    def _apply_live(self, btn: Gtk.Button) -> None:
        # Credentials are managed separately; do not push them as config keys.
        settings = {k: v for k, v in self.config.config.items() if k not in LEGACY_SECRET_KEYS}

        def apply() -> str:
            auth = self._api_auth()
            if not self.sunshine.save_config(settings, auth=auth):
                return self._refused() or _("Failed to apply settings (check credentials).")
            if not self.sunshine.restart_via_api(auth=auth):
                return _("The settings are saved, but Sunshine did not restart. They apply the next time it starts.")
            return _("Settings applied; server restarting.")

        self._work(btn, apply, lambda message: self._toast(btn, message))

    def on_reload_live_clicked(self, btn: Gtk.Button) -> None:
        def read() -> dict | None:
            return self.sunshine.get_config(auth=self._api_auth()) if self.sunshine.is_running() else None

        def show(cfg: dict | None) -> None:
            if cfg is None:
                self._toast(btn, _("Sunshine is not running."))
            elif not cfg:
                self._toast(btn, self._refused() or _("Could not read server configuration."))
            elif self.config.update({key: value for key, value in cfg.items() if key not in ("status", "platform", "version")}):
                self._toast(btn, _("Configuration reloaded. Reopen preferences to see updated values."))
            else:
                self._toast_not_saved(btn)

        self._work(btn, read, show)

    def _work(self, btn: Gtk.Button, work: Callable, done: Callable) -> None:
        """Run ``work`` in a worker, with the button out of use until ``done`` has its result."""

        def finish(result: object) -> None:
            turn_on_again(btn)
            done(result)

        def fail(_error: BaseException) -> None:  # the settings file, which names the account, cannot be read
            turn_on_again(btn)
            self.config.load()
            self._toast_not_saved(btn)

        btn.set_sensitive(False)
        self._worker.submit(work, finish, failed=fail, keep_previous=True)

    def get_general_options(self):
        return [
            (
                "locale",
                _("Locale"),
                "combo",
                "en",
                ["bg", "cs", "de", "en", "en_GB", "en_US", "es", "fr", "hu", "it", "ja", "ko", "pl", "pt", "pt_BR", "ru", "sv", "tr", "uk", "vi", "zh", "zh_TW"],
                _("The locale used for Sunshine's user interface."),
            ),
            ("notify_pre_releases", _("Pre-Release Notifications"), "switch", "false", None, _("Notify when new pre-release versions of Sunshine are available")),
            ("system_tray", _("Enable System Tray"), "switch", "true", None, _("Show icon in system tray and display desktop notifications")),
        ]

    def get_network_options(self):
        return [
            ("bind_address", _("Bind Address"), "entry", "0.0.0.0", None, _("IP address to bind the service to")),  # nosec B104 (Sunshine's documented default shown in a user-editable entry, not a bind)
            ("external_ip", _("External IP"), "entry", "", None, _("If no external IP address is provided, Sunshine detects it automatically.")),
            (
                "csrf_allowed_origins",
                _("Trusted Web UI Origins"),
                "entry",
                "",
                None,
                _("Comma-separated trusted HTTPS origins allowed to call Sunshine state-changing API endpoints. Leave empty to use Sunshine's built-in localhost defaults."),
            ),
            (
                "lan_encryption_mode",
                _("LAN Encryption"),
                "combo",
                "0",
                [("0", _("Disabled")), ("1", _("Mode 1")), ("2", _("Mode 2"))],
                _("This determines when encryption will be used when streaming over your local network. Encryption can reduce streaming performance, particularly on less powerful hosts and clients."),
            ),
            (
                "wan_encryption_mode",
                _("WAN Encryption"),
                "combo",
                "1",
                [("0", _("Disabled")), ("1", _("Mode 1")), ("2", _("Mode 2"))],
                _("This determines when encryption will be used when streaming over the Internet. Encryption can reduce streaming performance, particularly on less powerful hosts and clients."),
            ),
            ("ping_timeout", _("Ping Timeout (ms)"), "spin", "10000", None, _("How long to wait in milliseconds for data from Moonlight before shutting down the stream")),
            (
                "packetsize",
                _("Packet Size"),
                "spin",
                "0",
                (0, 65535),
                _("Limit UDP packet size to avoid fragmentation on low-MTU VPN links. Use 0 for Sunshine's default."),
            ),
        ]

    def get_input_options(self):
        return [
            ("controller", _("Enable Gamepad Input"), "switch", "true", None, _("Allows guests to control the host system with a gamepad / controller")),
            ("motion_as_ds4", _("Motion as DS4"), "switch", "true", None, _("Emulate motion controls as DS4")),
            ("touchpad_as_ds4", _("Touchpad as DS4"), "switch", "true", None, _("Emulate touchpad as DS4")),
            ("ds4_back_as_touchpad_click", _("Back Button as Touchpad Click"), "switch", "true", None, _("Use Back button for touchpad click on DS4")),
            ("virtualhid_randomize_mac", _("Randomize MAC (DS5)"), "switch", "true", None, _("Randomize virtual MAC address for DS5")),
            ("back_button_timeout", _("Home/Guide Timeout (ms)"), "spin", "-1", (-1, 100000), _("Hold Back/Select to emulate the Guide button. Use a value < 0 to disable.")),
            ("keyboard", _("Enable Keyboard Input"), "switch", "true", None, _("Allows guests to control the host system with the keyboard")),
            ("mouse", _("Enable Mouse Input"), "switch", "true", None, _("Allows guests to control the host system with the mouse")),
            ("always_send_scancodes", _("Always Send Scancodes"), "switch", "true", None, _("Always send raw key scancodes")),
            ("key_rightalt_to_key_win", _("Map Right Alt to Windows"), "switch", "false", None, _("Make Sunshine think the Right Alt key is the Windows key")),
            ("high_resolution_scrolling", _("High Resolution Scrolling"), "switch", "true", None, _("Pass through high resolution scroll events from Moonlight clients")),
        ]

    def get_av_options(self):
        # Capture, sink and bitrate have one owner: the sharing page. Offering
        # them here too silently lost edits on the next start/save.
        return [
            (
                "minimum_fps_target",
                _("Minimum FPS Target"),
                "spin",
                "0",
                (0, 1000),
                _("Minimum capture refresh target. Zero lets Sunshine choose it. This does not set the stream frame rate."),
            ),
        ]

    def get_advanced_options(self):
        return [
            (
                "qp",
                _("Quantization Parameter"),
                "spin",
                "28",
                None,
                _("Some devices may not support Constant Bit Rate. For those devices, QP is used instead. Higher value means more compression, but less quality."),
            ),
        ]

    def get_nvenc_options(self):
        return [
            ("nvenc_spatial_aq", _("Spatial AQ"), "switch", "false", None, _("Assign higher QP values to flat regions of the video. Recommended to enable when streaming at lower bitrates.")),
            (
                "nvenc_vbv_increase",
                _("Single-frame VBV/HRD percentage increase"),
                "spin",
                "0",
                (0, 400),
                _(
                    "By default sunshine uses single-frame VBV/HRD, which means any encoded video frame size is not expected to exceed requested bitrate divided by requested frame rate. Relaxing this restriction can be beneficial and act as low-latency variable bitrate, but may also lead to packet loss if the network doesn't have buffer headroom to handle bitrate spikes. Maximum accepted value is 400, which corresponds to 5x increased encoded video frame upper size limit."
                ),
            ),
            (
                "nvenc_h264_cavlc",
                _("Prefer CAVLC over CABAC in H.264"),
                "switch",
                "false",
                None,
                _("Simpler form of entropy coding. CAVLC needs around 10% more bitrate for same quality. Only relevant for really old decoding devices."),
            ),
        ]

    def get_qsv_options(self):
        return [
            ("qsv_preset", _("QuickSync Preset"), "combo", "medium", ["veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"], _("Performance preset")),
            ("qsv_coder", _("QuickSync Coder (H264)"), "combo", "auto", [("auto", _("Automatic")), ("cabac", "CABAC"), ("cavlc", "CAVLC")], _("Entropy coding mode")),
            ("qsv_slow_hevc", _("Allow Slow HEVC Encoding"), "switch", "false", None, _("This can enable HEVC encoding on older Intel GPUs, at the cost of higher GPU usage and worse performance.")),
        ]

    def get_amf_options(self):
        return [
            (
                "amd_usage",
                _("AMF Usage"),
                "combo",
                "ultralowlatency",
                [
                    ("transcoding", _("Transcoding")),
                    ("webcam", _("Webcam")),
                    ("lowlatency_high_quality", _("Low latency, high quality")),
                    ("lowlatency", _("Low latency")),
                    ("ultralowlatency", _("Ultra-low latency")),
                ],
                _(
                    "This sets the base encoding profile. All options presented below will override a subset of the usage profile, but there are additional hidden settings applied that cannot be configured elsewhere."
                ),
            ),
            (
                "amd_rc",
                _("AMF Rate Control"),
                "combo",
                "vbr_latency",
                [("cbr", "CBR"), ("cqp", "CQP"), ("vbr_latency", _("VBR, latency constrained")), ("vbr_peak", _("VBR, peak constrained"))],
                _(
                    "This controls the rate control method to ensure we are not exceeding the client bitrate target. 'cqp' is not suitable for bitrate targeting, and other options besides 'vbr_latency' depend on HRD Enforcement to help constrain bitrate overflows."
                ),
            ),
            (
                "amd_enforce_hrd",
                _("AMF Hypothetical Reference Decoder (HRD) Enforcement"),
                "switch",
                "false",
                None,
                _(
                    "Increases the constraints on rate control to meet HRD model requirements. This greatly reduces bitrate overflows, but may cause encoding artifacts or reduced quality on certain cards."
                ),
            ),
            ("amd_preanalysis", _("AMF Preanalysis"), "switch", "false", None, _("This enables rate-control preanalysis, which may increase quality at the expense of increased encoding latency.")),
            (
                "amd_vbaq",
                _("AMF Variance Based Adaptive Quantization (VBAQ)"),
                "switch",
                "true",
                None,
                _(
                    "The human visual system is typically less sensitive to artifacts in highly textured areas. In VBAQ mode, pixel variance is used to indicate the complexity of spatial textures, allowing the encoder to allocate more bits to smoother areas. Enabling this feature leads to improvements in subjective visual quality with some content."
                ),
            ),
            (
                "amd_coder",
                _("AMF Coder (H264)"),
                "combo",
                "auto",
                [("auto", _("Automatic")), ("cabac", "CABAC"), ("cavlc", "CAVLC")],
                _("Allows you to select the entropy encoding to prioritize quality or encoding speed. H.264 only."),
            ),
        ]

    def get_vaapi_options(self):
        return [
            (
                "vaapi_strict_rc_buffer",
                _("Strictly enforce frame bitrate limits for H.264/HEVC on AMD GPUs"),
                "switch",
                "false",
                None,
                _("Enabling this option can avoid dropped frames over the network during scene changes, but video quality may be reduced during motion."),
            ),
        ]

    def get_software_options(self):
        return [
            (
                "sw_tune",
                _("SW Tune"),
                "combo",
                "zerolatency",
                [
                    # TRANSLATORS: x264 tuning presets for kinds of picture.
                    ("film", _("Film")),
                    ("animation", _("Animation")),
                    ("grain", _("Film grain")),
                    ("stillimage", _("Still image")),
                    ("fastdecode", _("Fast decoding")),
                    ("zerolatency", _("Zero latency")),
                ],
                _("Tuning options, which are applied after the preset. Defaults to zerolatency."),
            ),
        ]


# What a reset keeps: the server's identity, its paired devices, its apps and
# its certificates. Without sunshine_user the saved password in the keyring
# cannot be used any more.
RESET_KEEPS = ("sunshine_user", "file_apps", "file_state", "credentials_file", "pkey", "cert", "port")


def reset_sunshine_settings(manager: SunshineConfigManager | None = None) -> bool:
    """Back to Sunshine's defaults except :data:`RESET_KEEPS`; the previous
    file stays as ``sunshine.conf.previous``. An unreadable file is left alone."""
    manager = manager or SunshineConfigManager()
    with sunshine_conf.lock:
        manager.load()
        return manager.update({key: None for key in manager.config if key not in RESET_KEEPS})
