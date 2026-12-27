"""The dialog of the sidebar's Sunshine and Moonlight cards.

It starts, stops and restarts the program and, where Sunshine has a systemd
user unit, chooses whether it starts with the session. The result of each
action is told in words by the window (``show_toast``).
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gtk

from big_remote_play import paths
from big_remote_play.guest.moonlight_client import moonlight_command
from big_remote_play.host.sunshine_manager import SunshineHost, sunshine_executable
from big_remote_play.integration_contracts import SUNSHINE_SERVICE_UNITS
from big_remote_play.utils.flatpak_host import inside_flatpak
from big_remote_play.utils.i18n import _
from big_remote_play.utils.icons import create_icon_widget
from big_remote_play.utils.secure_io import secure_write_text
from big_remote_play.utils.system_check import SystemCheck

from .components import weakly, wrapping_button
from .network_common import Worker

MOONLIGHT_STOP_SECONDS = 5.0


class ServiceState(NamedTuple):
    running: bool
    unit: str = ""  # Sunshine's systemd user unit; empty when it has none
    enabled: bool = False
    own_settings: bool = False  # enabled outside this program: Sunshine starts without Share's settings


def _user_systemctl(*arguments: str) -> bool:
    try:
        return subprocess.run(["systemctl", "--user", *arguments], capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def read_state(service_id: str, system: SystemCheck) -> ServiceState:
    if service_id == "moonlight":
        return ServiceState(system.is_moonlight_running())
    if inside_flatpak():
        return ServiceState(system.is_sunshine_running())  # systemd reads no file this sandbox can write
    unit = next((name for name in SUNSHINE_SERVICE_UNITS if _user_systemctl("cat", name)), "")
    # A unit enabled without our settings would not start the Sunshine that Share shows.
    starts = bool(unit) and _user_systemctl("is-enabled", "--quiet", unit)
    ours = starts and _settings_file(unit).exists()
    return ServiceState(system.is_sunshine_running(), unit, enabled=ours, own_settings=starts and not ours)


def run_sunshine(action: str) -> str:
    """Start, stop or restart Sunshine as Share does; the sentence that tells how it ended."""
    server = SunshineHost()
    if action == "stop":
        return _("Sunshine stopped.") if server.stop() else _("{name} could not be stopped.").format(name="Sunshine")
    started, detail = server.restart() if action == "restart" else server.start()
    if not started:
        return detail or _("{name} could not be started.").format(name="Sunshine")
    return _("Sunshine restarted.") if action == "restart" else _("Sunshine started.")


def _stop_moonlight(system: SystemCheck) -> bool:
    for name in ("moonlight", "moonlight-qt"):
        subprocess.run(["pkill", "-u", str(os.getuid()), "-x", name], check=False, timeout=10)
    deadline = time.monotonic() + MOONLIGHT_STOP_SECONDS
    while system.is_moonlight_running():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)
    return True


def run_moonlight(action: str, system: SystemCheck) -> str:
    """Start, stop or restart Moonlight; the sentence that tells how it ended."""
    command = moonlight_command()
    if command is None and action != "stop":
        return _("Moonlight not found")
    if action != "start" and not _stop_moonlight(system):
        return _("{name} could not be stopped.").format(name="Moonlight")
    if command is None or action == "stop":
        return _("Moonlight stopped.")
    process = subprocess.Popen([command] if isinstance(command, str) else command, start_new_session=True)
    try:
        ended_well = process.wait(timeout=1) == 0
    except subprocess.TimeoutExpired:
        ended_well = True  # still open, as it should be
    if not ended_well:
        return _("{name} could not be started.").format(name="Moonlight")
    return _("Moonlight restarted.") if action == "restart" else _("Moonlight started.")


def _quoted(argument: str) -> str:
    """``argument`` as one literal word of a systemd command line."""
    for character, escaped in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%"), ("$", "$$")):
        argument = argument.replace(character, escaped)
    return f'"{argument}"'


def _settings_file(unit: str) -> Path:
    """What this program adds to the unit; the package's own file stays as it is."""
    return paths.CONFIG_DIR.parent / "systemd/user" / f"{unit}.d" / "big-remote-play.conf"


def _unit_settings(executable: str) -> str:
    """Make the unit's Sunshine the one Share starts: same settings, folder, environment and log."""
    folder = str(paths.SUNSHINE_CONFIG_DIR).replace("%", "%%")
    command = f"{_quoted(executable)} {_quoted(str(paths.SUNSHINE_CONF))}"
    return f"[Service]\nEnvironment=ENABLE_VKBASALT=0\nWorkingDirectory=-{folder}\nStandardOutput=append:{folder}/sunshine.log\nStandardError=inherit\nExecStart=\nExecStart={command}\n"


def _start_with_session(unit: str, settings: Path) -> bool:
    executable = sunshine_executable()
    if executable is None:
        return False
    paths.SUNSHINE_CONFIG_DIR.mkdir(parents=True, exist_ok=True)  # systemd does not create the log's folder
    secure_write_text(str(settings), _unit_settings(executable))
    if _user_systemctl("daemon-reload") and _user_systemctl("enable", unit):
        return True
    _forget_unit_settings(settings)
    return False


def _forget_unit_settings(settings: Path) -> None:
    settings.unlink(missing_ok=True)
    _user_systemctl("daemon-reload")


def set_starts_with_session(unit: str, enabled: bool) -> str:
    settings = _settings_file(unit)
    try:
        if enabled:
            saved = _start_with_session(unit, settings)
        else:
            saved = _user_systemctl("disable", unit)
            if saved:
                _forget_unit_settings(settings)
    except OSError:
        saved = False
    if not saved:
        return _("This choice could not be saved.")
    return _("Sunshine will start when you sign in to this computer.") if enabled else _("Sunshine will no longer start by itself.")


def forget_session_start() -> None:
    """Undo **Start with the session**: its settings name files of a folder that is being cleared."""
    for unit in SUNSHINE_SERVICE_UNITS:
        settings = _settings_file(unit)
        if settings.exists():
            _user_systemctl("disable", unit)  # refused when Sunshine was uninstalled meanwhile
            _forget_unit_settings(settings)


class StreamingServiceDialog(Adw.Dialog):
    def __init__(self, window, service_id: str, title: str, description: str, icon_name: str, state: ServiceState) -> None:
        super().__init__(title=title, content_width=400)
        self._service_id = service_id
        self._window = window

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20, margin_top=24, margin_bottom=24, margin_start=24, margin_end=24)
        icon = create_icon_widget(icon_name, size=48)
        icon.set_halign(Gtk.Align.CENTER)
        content.append(icon)
        heading = Gtk.Label(label=title, wrap=True, justify=Gtk.Justification.CENTER)
        heading.add_css_class("title-2")
        content.append(heading)
        about = Gtk.Label(label=description, wrap=True, justify=Gtk.Justification.CENTER)
        about.add_css_class("dim-label")
        content.append(about)

        status = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER)
        status.append(create_icon_widget("brp-media-record-symbolic", size=12, css_class=["status-dot", "status-online" if state.running else "status-offline"]))
        self.status_label = Gtk.Label(label=_("Running") if state.running else _("Stopped"))
        status.append(self.status_label)
        content.append(status)

        self.actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        if state.running:
            self._add_button(_("Stop"), weakly(self._on_action, "stop"), "destructive-action")
            self._add_button(_("Restart"), weakly(self._on_action, "restart"))
        else:
            self._add_button(_("Start"), weakly(self._on_action, "start"), "suggested-action")
        if state.unit:
            if not state.enabled:
                self._add_button(_("Start with the session"), weakly(self._on_session_choice, state.unit, True))
            if state.enabled or state.own_settings:
                self._add_button(_("Stop starting with the session"), weakly(self._on_session_choice, state.unit, False))
        content.append(self.actions)

        scroll = Gtk.ScrolledWindow(child=content, propagate_natural_height=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        toolbar = Adw.ToolbarView(content=scroll)
        toolbar.add_top_bar(Adw.HeaderBar())
        self.set_child(toolbar)

    def _add_button(self, text: str, clicked: Callable[..., object], css_class: str = "") -> None:
        button = wrapping_button(text)
        if css_class:
            button.add_css_class(css_class)
        button.connect("clicked", clicked)
        self.actions.append(button)

    def _on_action(self, action: str) -> None:
        self.status_label.set_label(_("Stopping…") if action == "stop" else _("Starting…"))
        system = self._window.system_check
        if self._service_id == "sunshine":
            self._run(lambda: run_sunshine(action))
        else:
            self._run(lambda: run_moonlight(action, system))

    def _on_session_choice(self, unit: str, enabled: bool) -> None:
        self._run(lambda: set_starts_with_session(unit, enabled))

    def _run(self, work) -> None:
        """Do ``work`` off the GTK thread; its sentence is told even when this dialog was closed."""
        self.actions.set_sensitive(False)
        window = self._window

        def done(message: str) -> None:
            self.close()
            window.show_toast(message)
            window.check_system()

        Worker().submit(work, done, failed=lambda error: done(str(error)))
