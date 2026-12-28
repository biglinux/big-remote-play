"""What calls need from GStreamer, checked without loading it.

GStreamer stays out of the program's memory until the first call; messages
never need it.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable

# element -> the Arch package that has it
NEEDED = {
    "webrtcbin": "gst-plugins-bad",
    "nicesrc": "libnice",
    "dtlsdec": "gst-plugins-bad",
    "srtpdec": "gst-plugins-bad",
    "opusenc": "gst-plugins-base",
    "audiomixer": "gst-plugins-base",
    "rtpopuspay": "gst-plugins-good",
    "vp8enc": "gst-plugins-good",
    "pulsesrc": "gst-plugins-good",
}
PICTURES = {"gtk4paintablesink": "gst-plugin-gtk4"}


def missing_packages(elements: dict[str, str], run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> list[str]:
    """Packages this computer lacks for ``elements``. Blocks for a moment."""
    missing = set()
    for element, package in elements.items():
        try:
            if run(["gst-inspect-1.0", "--exists", element], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False).returncode != 0:
                missing.add(package)
        except (OSError, subprocess.SubprocessError):
            return []  # without the tool nothing is known; the call itself then says what fails
    return sorted(missing)
