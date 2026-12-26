"""Backup, restore and reset of everything this application stores."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

import logging

from gi.repository import Adw, GLib, Gtk

_log = logging.getLogger("big-remoteplay")

import shutil
import threading
from datetime import datetime
from pathlib import Path

from big_remote_play import __version__, paths
from big_remote_play.utils import logger
from big_remote_play.utils.backup_restore import BackupError, BackupManager, BackupValidationError
from big_remote_play.utils.i18n import _
from big_remote_play.utils.secret_store import SecretStoreUnavailable, retry_keyring

from .components import action_row, weakly
from .network_common import confirm


class PreferencesWindow(Adw.Window):
    """Preferences window"""

    def __init__(self, **kwargs):
        self.config = kwargs.pop("config", None)
        super().__init__(**kwargs)

        self.set_title(_("Backup and restore"))
        self.set_default_size(640, 520)
        self.add_css_class("brp-dialog")
        self.set_modal(True)

        self.logger = logger.Logger()
        if not self.config:
            from big_remote_play.utils.config import Config

            self.config = Config()

        self._storage_busy = False
        self.connect("close-request", lambda *_args: self._storage_busy)
        self.setup_ui()

    def setup_ui(self):
        """Backup, restore and reset — the three actions that are about the
        stored data itself. Everything that changes how the app behaves lives
        on the page it affects, not in a separate window."""
        page = Adw.PreferencesPage(title=_("Backup"), name="backup", icon_name="brp-document-properties-symbolic")
        # The window header already carries the title; repeating it as a page
        # heading printed the same words twice.
        backup_group = Adw.PreferencesGroup(
            title=_("Backup"),
            description=f"{_('Your settings, paired networks and preferences, in a single file.')} {_('Backups can contain private certificates. Keep the file safe.')}",
        )
        backup_group.add(action_row(_("Create a backup"), _("Save your settings to a file you choose"), "brp-document-properties-symbolic", weakly(self.on_create_backup_clicked)))
        backup_group.add(action_row(_("Restore a backup"), _("Replace the current settings with a saved file"), "brp-edit-undo-symbolic", weakly(self.on_restore_backup_clicked)))
        page.add(backup_group)

        reset_group = Adw.PreferencesGroup(title=_("Reset"), description=_("Review carefully: these actions change or remove saved data."))
        restore_row = Adw.ActionRow(title=_("Restore Defaults"), subtitle=_("Reset all settings to default"))
        restore_button = Gtk.Button(label=_("Restore"), valign=Gtk.Align.CENTER)
        restore_button.connect("clicked", weakly(self.on_restore_defaults_clicked))
        restore_row.add_suffix(restore_button)
        restore_row.set_activatable_widget(restore_button)
        reset_group.add(restore_row)

        clear_row = Adw.ActionRow(title=_("Clear Everything"), subtitle=_("Remove logs, settings, servers and saved data"))
        clear_button = Gtk.Button(label=_("Clear Everything"), valign=Gtk.Align.CENTER)
        clear_button.add_css_class("destructive-action")
        clear_button.connect("clicked", weakly(self.on_clear_all_clicked))
        clear_row.add_suffix(clear_button)
        clear_row.set_activatable_widget(clear_button)
        reset_group.add(clear_row)
        page.add(reset_group)

        self.toast_overlay = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        toolbar.set_top_bar_style(Adw.ToolbarStyle.FLAT)
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(page)
        self.toast_overlay.set_child(toolbar)
        self.set_content(self.toast_overlay)
        self._preferences_page = page

    def add_toast(self, toast: Adw.Toast) -> None:
        self.toast_overlay.add_toast(toast)

    # ── Backup ────────────────────────────────────────────────────────────

    def _backup_manager(self) -> BackupManager:
        from big_remote_play.utils.moonlight_config import MoonlightConfigManager

        return BackupManager(paths.CONFIG_DIR, paths.SUNSHINE_CONFIG_DIR, MoonlightConfigManager().config_file, app_version=__version__)

    def _run_storage_task(self, operation, *, progress: str, error_heading: str, success: str = "", on_success=None) -> None:
        """Run filesystem work away from GTK and marshal the result back.

        The window stays open until the result is in: a task that ended
        without it could neither report an error nor close the application.
        """
        self._storage_busy = True
        self._preferences_page.set_sensitive(False)
        self.add_toast(Adw.Toast.new(progress))

        def finish(error):
            self._storage_busy = False
            self._preferences_page.set_sensitive(True)
            if error is not None:
                _log.error("Storage operation failed: %s", error)
                body = str(error)
                if isinstance(error, BackupValidationError):
                    body = _("Choose a file created by “Create a backup”.")
                elif isinstance(error, SecretStoreUnavailable):
                    body = _("The system keyring is locked or unavailable. Unlock it and try again.")
                elif isinstance(error, BackupError):
                    body = _("A file or folder on this computer prevented it: {details}").format(details=error)
                self._show_error(error_heading, body)
            elif on_success is not None:
                on_success()
            else:
                self.add_toast(Adw.Toast.new(success))
            return False

        def work():
            error = None
            try:
                operation()
            except Exception as caught:  # noqa: BLE001 - reported by finish on the main loop
                error = caught
            GLib.idle_add(finish, error)

        threading.Thread(target=work, daemon=True).start()

    def _replace_stored_data(self, operation, *, progress: str, error_heading: str) -> None:
        """Run a task that replaces the saved files, then close the application.

        Its pages hold the older values: they save nothing from here on, or
        until the task fails and the application stays open.
        """
        application = self.get_application()
        hold = self.get_transient_for().hold_settings
        hold(True)

        def replace() -> None:
            try:
                operation()
            except Exception:
                GLib.idle_add(hold, False)
                raise

        self._run_storage_task(replace, progress=progress, error_heading=error_heading, on_success=application.quit)

    def on_create_backup_clicked(self) -> None:
        dialog = Gtk.FileDialog(title=_("Create a backup"), initial_name=f"big-remote-play-{datetime.now().astimezone():%Y-%m-%d}.tar.gz")

        def on_chosen(file_dialog, result):
            try:
                target = file_dialog.save_finish(result)
            except GLib.Error:
                return  # cancelled
            if target is None or target.get_path() is None:
                return
            destination = Path(target.get_path())
            self._run_storage_task(
                lambda: self._write_backup(destination),
                progress=_("Create a backup"),
                success=_("Backup saved."),
                error_heading=_("Could not create the backup"),
            )

        dialog.save(self, None, on_chosen)

    def _write_backup(self, destination: Path) -> None:
        self._backup_manager().create(destination)

    def on_restore_backup_clicked(self) -> None:
        dialog = Gtk.FileDialog(title=_("Restore a backup"))

        def on_chosen(file_dialog, result):
            try:
                chosen = file_dialog.open_finish(result)
            except GLib.Error:
                return  # cancelled
            if chosen is None or chosen.get_path() is None:
                return
            self._confirm_restore(Path(chosen.get_path()))

        dialog.open(self, None, on_chosen)

    def _confirm_restore(self, archive_path: Path) -> None:
        confirm(
            self,
            _("Replace the current settings?"),
            _(
                "The settings in the file you chose take the place of the current ones. Big Remote Play closes when it finishes; open it again to use them. Restore only a backup you made yourself: one from someone else can run programs on this computer."
            ),
            _("Restore"),
            lambda: self._start_restore(archive_path),
        )

    def _keep_legacy_secrets(self) -> None:
        """Move the passwords that older versions left in settings a restore replaces (worker thread)."""
        from big_remote_play.private_network.legacy import migrate_legacy_secrets
        from big_remote_play.utils.sunshine_credentials import SunshineCredentials

        retry_keyring()  # the person may have unlocked it since the last try
        sunshine = SunshineCredentials()
        if migrate_legacy_secrets().kept_in_file or (sunshine.get() is not None and not sunshine.status().persisted):
            raise SecretStoreUnavailable("A password is still in the settings that the restore replaces")

    def _restore_backup(self, archive_path: Path) -> None:
        self._keep_legacy_secrets()
        self._backup_manager().restore(archive_path)

    def _start_restore(self, archive_path: Path) -> None:
        self._replace_stored_data(lambda: self._restore_backup(archive_path), progress=_("Restore a backup"), error_heading=_("Could not restore the backup"))

    def _show_error(self, heading: str, body: str) -> None:
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("ok", _("OK"))
        dialog.present(self)

    def on_restore_defaults_clicked(self):
        confirm(
            self,
            _("Restore Defaults?"),
            _("All your changes in Big Remote Play will be restored! This includes Sunshine and Moonlight settings."),
            _("Restore"),
            self._restore_defaults,
        )

    def _restore_defaults(self) -> None:
        try:
            # Replace the file, including removal of obsolete keys.
            if not self.config.reset_defaults():
                raise OSError("Could not write the default application settings")
            (paths.CONFIG_DIR / "vpn_choice.json").unlink(missing_ok=True)

            # Sunshine's tuning goes; its identity, pairings, apps and
            # certificates stay, and the old file is kept beside it.
            from big_remote_play.ui.sunshine_preferences import reset_sunshine_settings

            if paths.SUNSHINE_CONF.exists() and not reset_sunshine_settings():
                raise OSError("Could not reset Sunshine's settings")

            from big_remote_play.utils.moonlight_config import MoonlightConfigManager

            if not MoonlightConfigManager().reset_streaming_settings():
                raise OSError("Could not reset Moonlight preferences")
        except Exception as e:  # noqa: BLE001 - told to the person
            _log.error(f"Error resetting configs: {e}")
            self.add_toast(Adw.Toast(use_markup=False, title=_("Error restoring: {error}").format(error=e)))
            return
        done = Adw.AlertDialog(heading=_("Restore Defaults"), body=_("Settings restored! Restart the application to apply all changes."))
        done.add_response("ok", _("OK"))
        done.present(self.get_transient_for())  # this window closes; a toast cuts the sentence in a narrow one
        self.close()

    def on_clear_all_clicked(self):
        confirm(
            self,
            _("Clear EVERYTHING?"),
            _(
                "WARNING: This will delete ALL data, logs, settings and saved servers, and remove saved passwords (Sunshine, ZeroTier, network auth keys) from the system keyring. The application will close."
            ),
            _("Delete All"),
            lambda: confirm(self, _("Are You Absolutely Sure?"), _("This action is IRREVERSIBLE. You will lose all configured data."), _("Yes, Delete All"), self._perform_clear_all),
        )

    def _wipe_keyring_secrets(self):
        """Clear every secret of this app from the Secret Service (worker thread).

        A keyring that is there but locked or refusing raises
        ``SecretStoreUnavailable``; without any keyring there is nothing to clear.
        """
        from big_remote_play.utils.secret_store import SecretServiceMissing, SecretStore

        retry_keyring()
        try:
            SecretStore().clear_all()
        except SecretServiceMissing:
            _log.info("No system keyring: no saved secret to clear from it.")

    def _perform_clear_all(self):
        self._replace_stored_data(self._clear_all_data, progress=_("Clear Everything"), error_heading=_("Error Clearing"))

    def _clear_all_data(self) -> None:
        try:
            # 0. Keyring secrets first: a keyring that refuses stops everything
            #    while the files are still there.
            self._wipe_keyring_secrets()

            # Moonlight owns its paired hosts and client identity. Clear only
            # the streaming preferences managed by Big Remote Play.
            from big_remote_play.utils.moonlight_config import MoonlightConfigManager

            if not MoonlightConfigManager().reset_streaming_settings():
                raise OSError("Could not reset Moonlight preferences")

            from big_remote_play.ui.streaming_service_dialog import forget_session_start

            forget_session_start()

            # 1. Config Dir (canonical + any leftover legacy dir)
            for config_dir in (paths.CONFIG_DIR, paths.legacy_config_dir()):
                if config_dir.exists():
                    shutil.rmtree(config_dir)

            # 2. Cache/Logs
            for cache_dir in (Path.home() / ".cache" / "big-remote-play", Path.home() / ".cache" / "big-remoteplay"):
                if cache_dir.exists():
                    shutil.rmtree(cache_dir)

            _log.info("All data cleared.")
        except Exception:
            _log.exception("Could not clear all Big Remote Play data")
            raise
