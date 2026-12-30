"""“We need to install a few things”: the one installation interface.

``ComponentChecklist`` shows what a task needs with a check or a cross and its
state in words, offers one button that installs exactly what is missing and,
once everything is there, calls ``on_ready`` so the flow continues by itself.
It is used by the task prompt, the guided setup and the private-network
pages, so an installation looks and behaves the same everywhere.

The work runs in :mod:`big_remote_play.utils.dependencies` on a worker; the
widget only shows its result. One installation runs at a time in the whole
application: a second button waits instead of starting another transaction.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango

from big_remote_play.utils import dependencies
from big_remote_play.utils.i18n import _, ngettext
from big_remote_play.utils.icons import create_icon_widget, set_icon

from .components import close_now, on_removed, weakly
from .network_common import Worker, take_lost_focus, turn_on_again

# One package transaction at a time, whichever page started it.
_INSTALLING = threading.Lock()
# Lines kept for Technical details; a package manager can print thousands.
_MAX_LOG_LINES = 400


def installation_running() -> bool:
    return _INSTALLING.locked()


class _InstallSession:
    """The running (or last) installation, seen by every checklist (GTK thread).

    A page can be rebuilt while Pamac waits for the password. Every checklist
    follows the same session: its log, its packages, and its end, which makes
    each one look at the computer again.
    """

    def __init__(self) -> None:
        self.summary = ""
        self.lines: list[str] = []
        self.result = ""
        self._listeners: list[Callable[[str], object]] = []

    def subscribe(self, listener: Callable[[str], object]) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def unsubscribe(self, listener: Callable[[str], object]) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def _emit(self, event: str) -> None:
        for listener in list(self._listeners):
            listener(event)

    def begin(self) -> None:
        self.summary, self.lines, self.result = "", [], ""
        self._emit("begin")

    def set_summary(self, text: str) -> None:
        self.summary = text
        self._emit("update")

    def add_line(self, text: str) -> None:
        self.lines.append(text)
        del self.lines[:-_MAX_LOG_LINES]
        self._emit("update")

    def finish(self, result: str) -> None:
        self.result = result
        self._emit("finish")

    def text(self) -> str:
        return "\n".join(self.lines)


_SESSION = _InstallSession()


class ComponentChecklist(Gtk.Box):
    """What a task needs, what is missing, and one button to install it."""

    __gtype_name__ = "BrpComponentChecklist"

    def __init__(
        self,
        component_ids: Sequence[str],
        *,
        on_ready: Callable[[], object] | None = None,
        install_label: str = "",
        show_heading: bool = True,
        on_busy: Callable[[bool], object] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.add_css_class("brp-checklist")
        self.component_ids = tuple(dict.fromkeys(component_ids))
        self.on_ready = on_ready
        self.on_busy = on_busy
        self.states: list[dependencies.ComponentState] = []
        self.busy = False
        self.ready = False
        # True once this checklist installed something: only then does a
        # caller continue with steps that change something (a sign-in).
        self.installed_here = False
        self._ready_reported = False
        self._look_again = False  # the button checks this computer instead of installing
        self._worker = Worker()
        self._install_label = install_label or _("Install what's needed")

        self.heading = Gtk.Label(xalign=0, wrap=True, visible=show_heading)
        self.heading.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.heading.add_css_class("title-3")
        self.append(self.heading)

        self.rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.rows.add_css_class("boxed-list")
        self.rows.add_css_class("brp-boxed")
        self.rows.update_property([Gtk.AccessibleProperty.LABEL], [_("Components")])
        self._row_widgets: dict[str, tuple[Adw.ActionRow, Gtk.Image, Gtk.Label]] = {}
        for component_id in self.component_ids:
            component = dependencies.COMPONENTS[component_id]
            row = Adw.ActionRow(use_markup=False, title=component.name, subtitle=dependencies.purpose(component_id))
            row.set_subtitle_lines(0)
            icon = create_icon_widget("brp-media-record-symbolic", size=16, css_class="brp-check-icon")
            icon.set_valign(Gtk.Align.CENTER)
            row.add_prefix(icon)
            state = Gtk.Label(label=_("Checking…"), valign=Gtk.Align.CENTER, wrap=True, justify=Gtk.Justification.RIGHT, max_width_chars=16)
            # Short words: wrap only when there is really no room.
            state.set_natural_wrap_mode(Gtk.NaturalWrapMode.NONE)
            state.add_css_class("caption-heading")
            row.add_suffix(state)
            self.rows.append(row)
            self._row_widgets[component_id] = (row, icon, state)
        self.append(self.rows)

        # The live region: a screen reader hears each step as it happens.
        self.status = Gtk.Label(xalign=0, wrap=True, visible=False, accessible_role=Gtk.AccessibleRole.STATUS)
        self.status.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.append(self.status)

        self.button = Gtk.Button(halign=Gtk.Align.START, visible=False)
        self.button.add_css_class("suggested-action")
        self.button.add_css_class("brp-primary")
        inner = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        self.spinner = Adw.Spinner(visible=False)
        self.button_label = Gtk.Label(label=self._install_label, wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=32)
        self.button_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.button_label.set_natural_wrap_mode(Gtk.NaturalWrapMode.NONE)
        inner.append(self.spinner)
        inner.append(self.button_label)
        self.button.set_child(inner)
        self.button.connect("clicked", weakly(self._on_button))
        self.append(self.button)

        # Package names, the method and the package manager's own words: for
        # someone helping, never needed to install.
        self.details = Gtk.Expander(label=_("Technical details"), visible=False)
        details_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.details_summary = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.details_summary.add_css_class("caption")
        details_box.append(self.details_summary)
        self.log = Gtk.TextView(editable=False, cursor_visible=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.log.update_property([Gtk.AccessibleProperty.LABEL], [_("Installation log")])
        log_scroll = Gtk.ScrolledWindow(min_content_height=120, max_content_height=220, propagate_natural_height=True)
        log_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        log_scroll.set_child(self.log)
        log_scroll.add_css_class("brp-terminal")
        details_box.append(log_scroll)
        self.details.set_child(details_box)
        self.append(self.details)

        # Removed from the window (page replaced, window closed): nothing it
        # started may continue a flow afterwards.
        on_removed(self, weakly(self.close))
        _SESSION.subscribe(self._on_session)
        self._show_session()
        self.refresh()

    # ── checking ───────────────────────────────────────────────────────────
    def refresh(self) -> None:
        """Look again at this computer (worker), then show what is missing."""
        if self.busy:
            return
        self.heading.set_label(_("Checking this computer…"))
        for _row, icon, state in self._row_widgets.values():
            state.set_label(_("Checking…"))
            set_icon(icon, "brp-media-record-symbolic")
        ids = self.component_ids
        self._worker.submit(lambda: dependencies.check(ids), self._show_states, failed=lambda _error: self._show_states([]))

    def _show_states(self, states: list[dependencies.ComponentState]) -> None:
        known = {state.id: state for state in states}
        self.states = [known[component_id] for component_id in self.component_ids if component_id in known]
        for component_id, (row, icon, label) in self._row_widgets.items():
            state = known.get(component_id)
            for css in ("success", "warning"):
                icon.remove_css_class(css)
            if state is None:
                label.set_label(_("State unknown"))
                set_icon(icon, "brp-media-record-symbolic")
                row.update_property([Gtk.AccessibleProperty.DESCRIPTION], [_("State unknown")])
                continue
            words = _("Installed") if state.installed else _("Not installed")
            label.set_label(words)
            set_icon(icon, "brp-emblem-ok-symbolic" if state.installed else "dialog-warning-symbolic")
            icon.add_css_class("success" if state.installed else "warning")
            row.update_property([Gtk.AccessibleProperty.DESCRIPTION], [f"{words}. {dependencies.purpose(component_id)}"])
        if len(self.states) < len(self.component_ids):
            self.ready = False
            self.heading.set_label(_("This computer could not be checked."))
            self._offer(_("Check again"))
            self._look_again = True
            return
        self._look_again = False
        absent = dependencies.missing(self.states)
        self.ready = not absent
        if self.ready:
            self.heading.set_label(_("Everything is ready"))
            self.button.set_visible(False)
            self._report_ready()
            return
        self.heading.set_label(
            ngettext(
                "{count} component is needed to continue.",
                "{count} components are needed to continue.",
                len(absent),
            ).format(count=len(absent))
        )
        self._offer(self._install_label)
        self.button.set_sensitive(not installation_running())
        if installation_running():
            self._say_other_installation()

    def _offer(self, action: str) -> None:
        self.button_label.set_label(action)
        self.button.set_visible(True)
        turn_on_again(self.button)

    def _on_button(self) -> None:
        if self._look_again:
            self._look_again = False
            self._say("")
            self.button.set_sensitive(False)  # a second press would install, with nothing known yet
            self.refresh()
        else:
            self.install()

    # ── installing ─────────────────────────────────────────────────────────
    def install(self) -> None:
        if self.busy or self.ready:
            return
        targets = dependencies.missing(self.states)
        if not _INSTALLING.acquire(blocking=False):
            self._say_other_installation()
            return
        self._set_busy(True)
        self.button.set_sensitive(False)
        self.spinner.set_visible(True)
        self.button_label.set_label(_("Installing…"))
        self._say(_("Confirm with your password in the window that opens."))
        self._owns_session = True
        _SESSION.begin()
        self.details.set_visible(True)
        take_lost_focus(self.details)
        generation = self._worker.generation

        def add_line(text: str) -> bool:
            _SESSION.add_line(text)
            if not text.lower().startswith(("error", "warning")):
                self._say(_("Installing…"))
            return False

        def work():
            plan = dependencies.plan_for(targets)
            GLib.idle_add(self._show_plan, plan)
            if plan is None:
                return None
            return dependencies.install(plan, on_line=lambda line: GLib.idle_add(add_line, line))

        def finish(outcome: dependencies.InstallOutcome | None, *, broke: bool = False) -> bool:
            _INSTALLING.release()
            self._set_busy(False)
            self.spinner.set_visible(False)
            alive = generation == self._worker.generation
            if alive and broke:
                self._not_finished()
            elif alive:
                self._installed(outcome, targets)
            # Then every other page showing a checklist looks again.
            _SESSION.finish("ok" if outcome is not None and outcome.ok else "failed")
            return False

        def run() -> None:
            try:
                outcome = work()
            except Exception as error:  # noqa: BLE001 - reported in words; the next refresh looks again
                GLib.idle_add(add_line, str(error))
                GLib.idle_add(lambda: finish(None, broke=True))
                return
            GLib.idle_add(finish, outcome)

        threading.Thread(target=run, daemon=True).start()

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        if self.on_busy is not None:
            self.on_busy(busy)

    def _show_plan(self, plan: dependencies.InstallPlan | None) -> bool:
        if plan is None:
            packages = ", ".join(dependencies.COMPONENTS[component_id].package for component_id in self.component_ids)
            _SESSION.set_summary(_("Packages: {packages}").format(packages=packages))
            return False
        method = "Pamac" if plan.method == "pamac" else "pacman (PolicyKit)"
        _SESSION.set_summary(_("Packages: {packages}").format(packages=", ".join(plan.packages)) + "\n" + _("Installed with: {method}").format(method=method))
        return False

    # ── the shared installation ────────────────────────────────────────────
    def _show_session(self) -> None:
        """Technical details of the running or last installation, on every page."""
        if not (_SESSION.summary or _SESSION.lines):
            return
        self.details_summary.set_label(_SESSION.summary)
        self.details_summary.set_visible(bool(_SESSION.summary))
        buffer = self.log.get_buffer()
        buffer.set_text(_SESSION.text())
        self.log.scroll_to_iter(buffer.get_end_iter(), 0.0, False, 0.0, 0.0)
        self.details.set_visible(True)

    def _on_session(self, event: str) -> None:
        if self._worker_closed:
            return
        self._show_session()
        if event == "begin" and not self.busy:
            self.button.set_sensitive(False)
            self._say_other_installation()
        elif event == "finish" and not self.busy:
            if getattr(self, "_owns_session", False):
                self._owns_session = False  # this page already said how it went
                return
            # Whatever the other page installed may be what this one needs.
            self._say("" if _SESSION.result == "ok" else _("The other installation did not finish. Technical details say what happened; you can try again here."))
            self.refresh()

    def _say_other_installation(self) -> None:
        self.button.set_sensitive(False)
        self.details.set_visible(bool(_SESSION.summary or _SESSION.lines))
        self._say(_("Another installation is running. This page continues by itself when it finishes; Technical details shows its progress."))

    def _installed(self, outcome: dependencies.InstallOutcome | None, targets: Sequence[str]) -> None:
        if outcome is None:
            packages = ", ".join(dependencies.COMPONENTS[component_id].package for component_id in targets)
            self._say(_("Big Remote Play cannot install programs on this system. Install these packages with your software center: {packages}").format(packages=packages))
            self._offer(_("Check again"))
            self._look_again = True
            return
        self._show_states(list(outcome.states))
        if outcome.ok:
            self.installed_here = True
            if outcome.service_failed:
                self._say(_("Installed. Its background service did not start yet; the next step starts it again."))
            else:
                self._say(_("All set!"))
            return
        if outcome.cancelled or outcome.unavailable:
            self._offer(_("Try again"))
        if outcome.cancelled:
            self._say(_("The installation was cancelled. Nothing was changed."))
        elif outcome.unavailable:
            self._say(
                _("{packages} is not in this system's repositories. On Arch Linux it comes from the AUR or from its own project's package: install it that way, then try again.").format(
                    packages=", ".join(outcome.unavailable)
                )
            )
        else:
            self._not_finished()

    def _not_finished(self) -> None:
        self._offer(_("Try again"))
        self._say(_("The installation did not finish. Check your internet connection and try again. The technical details say what happened."))

    def _say(self, text: str) -> None:
        self.status.set_label(text)
        self.status.set_visible(bool(text))

    def _report_ready(self) -> None:
        if self._ready_reported or self.on_ready is None:
            return
        self._ready_reported = True
        callback = self.on_ready

        def report() -> bool:
            # A page closed meanwhile continues nothing.
            if not self._worker_closed:
                callback()
            return False

        # After this paint: the person sees the checks turn green first.
        GLib.timeout_add(600, report)

    @property
    def _worker_closed(self) -> bool:
        return self._worker._closed

    def close(self) -> None:
        _SESSION.unsubscribe(self._on_session)
        self._worker.close()


class InstallDialog(Adw.Dialog):
    """The prompt a task shows when something it needs is missing."""

    __gtype_name__ = "BrpInstallDialog"

    def __init__(self, component_ids: Sequence[str], *, title: str, description: str, on_ready: Callable[[], object] | None = None) -> None:
        super().__init__(title=title)
        self.add_css_class("brp-dialog")
        self.set_content_width(560)  # alone: the height still follows what it says
        self._continue = on_ready
        toolbar = Adw.ToolbarView()
        self._header = Adw.HeaderBar()
        toolbar.add_top_bar(self._header)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        for edge in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{edge}")(20)
        intro = Gtk.Label(label=description, xalign=0, wrap=True)
        intro.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        intro.add_css_class("dim-label")
        box.append(intro)
        # A package transaction cannot be abandoned half-way from here.
        self.checklist = ComponentChecklist(component_ids, on_ready=weakly(self._ready), on_busy=weakly(self._follow_busy))
        box.append(self.checklist)
        scroll = Gtk.ScrolledWindow(child=box, propagate_natural_height=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        toolbar.set_content(scroll)
        self.set_child(toolbar)
        self.connect("closed", lambda *_args: self.checklist.close())

    def _follow_busy(self) -> None:
        self.set_can_close(not self.checklist.busy)
        self._header.set_show_end_title_buttons(not self.checklist.busy)
        self._header.set_show_start_title_buttons(not self.checklist.busy)

    def _ready(self) -> None:
        callback, self._continue = self._continue, None
        close_now(self)
        if callback is not None:
            callback()


__all__ = ["ComponentChecklist", "InstallDialog", "installation_running"]
