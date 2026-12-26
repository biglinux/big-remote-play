"""One installation at a time, visible from every page that needs one."""

from __future__ import annotations

import pytest

pytest.importorskip("gi")
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from big_remote_play.ui import dependency_installer as installer
from big_remote_play.utils import dependencies
from test_sunshine_settings_page import wait_for


def _states(installed: bool):
    return [dependencies.ComponentState("headscale_server", installed, "")]


@pytest.fixture
def fake(monkeypatch):
    seen = {"installed": False}
    monkeypatch.setattr(dependencies, "_AUDIT", lambda ids: [dependencies.ComponentState(i, seen["installed"], "") for i in ids])
    monkeypatch.setattr(installer.Worker, "submit", lambda self, work, done, failed=None, **_k: done(work()))
    monkeypatch.setattr(installer, "_SESSION", installer._InstallSession())
    return seen


def test_a_page_built_during_an_installation_shows_its_details_and_continues_after(fake):
    owner = installer.ComponentChecklist(["headscale_server"])
    assert installer._INSTALLING.acquire(blocking=False)
    try:
        owner._owns_session = True
        installer._SESSION.begin()
        installer._SESSION.set_summary("Packages: headscale\nInstalled with: Pamac")
        installer._SESSION.add_line("Authentication failed")
        # The page is rebuilt while the first one waits.
        other = installer.ComponentChecklist(["headscale_server"])
        assert other.details.get_visible()
        buffer = other.log.get_buffer()
        assert "Authentication failed" in buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
        assert not other.button.get_sensitive()
    finally:
        installer._INSTALLING.release()
    installer._SESSION.finish("failed")
    # The button comes back without leaving the page, and the reason is said.
    assert other.button.get_visible() and other.button.get_sensitive()
    assert other.status.get_visible()
    owner.close()
    other.close()


def test_what_another_page_installed_is_seen_here(fake):
    page = installer.ComponentChecklist(["headscale_server"])
    assert not page.ready
    fake["installed"] = True
    installer._SESSION.begin()
    installer._SESSION.finish("ok")
    assert page.ready
    page.close()


def test_a_system_without_a_package_manager_can_look_again(fake):
    page = installer.ComponentChecklist(["headscale_server"])
    page._installed(None, ["headscale_server"])
    assert "headscale" in page.status.get_label()
    assert page.button.get_visible() and page.button.get_sensitive() and page.button_label.get_label() == "Check again"
    fake["installed"] = True  # installed by hand meanwhile
    page.button.emit("clicked")
    assert page.ready
    page.close()


def test_a_computer_that_could_not_be_checked_is_not_ready_and_can_be_checked_again(fake, monkeypatch):
    look = dependencies._AUDIT
    monkeypatch.setattr(dependencies, "_AUDIT", lambda ids: [])
    ready = []
    page = installer.ComponentChecklist(["headscale_server"], on_ready=lambda: ready.append(True))
    assert not page.ready and "could not be checked" in page.heading.get_label()
    assert page.button.get_sensitive() and page.button_label.get_label() == "Check again"
    monkeypatch.setattr(dependencies, "_AUDIT", look)
    page.button.emit("clicked")
    assert page.button_label.get_label() == "Install what's needed" and not page._look_again
    page.close()


def test_an_installation_that_broke_can_be_tried_again(fake, monkeypatch):
    def breaks(_plan, **_kwargs):
        raise OSError("no such program")

    plan = dependencies.InstallPlan("pamac", ("pamac",), ("headscale_server",), ("headscale",), ())
    monkeypatch.setattr(dependencies, "_PLAN", lambda ids: plan)
    monkeypatch.setattr(dependencies, "_RUN", breaks)
    page = installer.ComponentChecklist(["headscale_server"])
    page.button.emit("clicked")
    wait_for(lambda: not page.busy)
    assert page.status.get_label().startswith("The installation did not finish.")
    assert page.button.get_sensitive() and page.button_label.get_label() == "Try again"
    page.close()


def test_the_sentence_about_another_installation_ends_with_it(fake):
    page = installer.ComponentChecklist(["headscale_server"])
    installer._SESSION.begin()
    assert page.status.get_visible()
    installer._SESSION.finish("ok")  # of something this page does not need
    assert not page.status.get_visible() and page.button.get_visible()
    page.close()


def test_the_dialog_fits_a_low_window():
    dialog = installer.InstallDialog(["moonlight", "sunshine", "headscale_server"], title="Get ready", description="Needed to play " * 20)
    assert dialog.get_child().measure(Gtk.Orientation.VERTICAL, 360)[0] <= 300
    dialog.checklist.close()


def test_the_dialog_has_no_close_button_while_it_installs():
    dialog = installer.InstallDialog(["moonlight"], title="Get ready", description="Needed to play")
    for busy in (True, False):
        dialog.checklist._set_busy(busy)
        assert dialog.get_can_close() is not busy
        assert dialog._header.get_show_end_title_buttons() is not busy
    dialog.checklist.close()
