"""Widgets are destroyed on the GTK thread, whichever thread allocates."""

from __future__ import annotations

import gc
import threading

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

from big_remote_play.app import BigRemotePlayApp
from big_remote_play.ui import garbage


@pytest.fixture
def freed_on():
    """The threads that destroyed a page which only a reference cycle keeps."""
    threads: list[int] = []

    class Mark:
        def __del__(self) -> None:
            threads.append(threading.get_ident())

    class Page(Gtk.Box):
        def __init__(self) -> None:
            super().__init__()
            self.cycle, self.mark = self, Mark()

    gc.collect()
    Page()
    return threads


def allocate() -> None:
    kept = [[] for _ in range(200_000)]
    assert kept


def test_a_worker_never_destroys_a_widget(freed_on, monkeypatch) -> None:
    checks = []
    monkeypatch.setattr(GLib, "timeout_add_seconds", lambda _seconds, check: checks.append(check))
    gc.enable()
    try:
        garbage.collect_on_this_thread()
        worker = threading.Thread(target=allocate)
        worker.start()
        worker.join()
        assert not freed_on

        allocate_here = [[] for _ in range(200_000)]
        assert allocate_here and checks[0]() == GLib.SOURCE_CONTINUE
        assert freed_on == [threading.get_ident()]
    finally:
        gc.disable()


def test_every_generation_is_collected_in_the_end(freed_on) -> None:
    gc.collect(1)
    gc.collect(1)  # the page is old now: only a pass over everything finds it
    for _ in range(garbage._PASSES_BEFORE_ALL + 1):
        kept = [[] for _ in range(garbage._YOUNG_OBJECTS + 1)]
        garbage.collect_when_due()
        assert kept
    assert freed_on


def test_the_program_collects_on_its_own_thread(monkeypatch) -> None:
    asked = []
    monkeypatch.setattr(garbage, "collect_on_this_thread", lambda: asked.append(True))
    app = BigRemotePlayApp()
    app.set_application_id("br.com.biglinux.remoteplay.test")
    app.register(None)
    assert asked == [True]
