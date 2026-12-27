"""The computer outside the Flatpak's sandbox: what it has installed and where its programs keep settings.

Everywhere else these are the plain lookups.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

# The manifest's links to host-tool. They exist whether or not the computer has the program.
_HOST_TOOLS = Path("/app/libexec/host-tools")


def inside_flatpak() -> bool:
    return Path("/.flatpak-info").exists()


def host_which(name: str) -> str | None:
    """``shutil.which``, asking the computer about a program that the sandbox only links to."""
    found = shutil.which(name)
    if found is None or Path(found).parent != _HOST_TOOLS:
        return found
    try:
        result = subprocess.run(["flatpak-spawn", "--host", "sh", "-c", 'command -v "$1"', "sh", name], capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None  # without that bridge the program could not be started either
    return found if result.returncode == 0 else None


def host_config_home() -> Path:
    """Where Sunshine and Moonlight keep their settings; the sandbox has a folder of its own."""
    variable = "HOST_XDG_CONFIG_HOME" if inside_flatpak() else "XDG_CONFIG_HOME"
    return Path(os.environ.get(variable) or Path.home() / ".config")
