"""Python's garbage collection, on the GTK thread only.

Python collects in whatever thread allocates at that moment. A closed dialog
is often a reference cycle, so a worker thread would destroy its widgets, and
GTK may only be used from its own thread: the interface then crashes later,
far from the cause.
"""

from __future__ import annotations

import gc

from gi.repository import GLib

CHECK_SECONDS = 30
# As in Python's own thresholds: young objects first, everything every tenth time.
_YOUNG_OBJECTS, _, _PASSES_BEFORE_ALL = gc.get_threshold()


def collect_when_due() -> bool:
    """Collect when Python would have done it by itself. GTK thread only."""
    young, _middle, passes = gc.get_count()
    if young > _YOUNG_OBJECTS:
        gc.collect(2 if passes >= _PASSES_BEFORE_ALL else 1)
    return GLib.SOURCE_CONTINUE


def collect_on_this_thread() -> None:
    """Stop the automatic collection and do it from the main loop instead."""
    gc.disable()
    GLib.timeout_add_seconds(CHECK_SECONDS, collect_when_due)
