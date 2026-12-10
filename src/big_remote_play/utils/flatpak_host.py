"""Host queries for Flatpak; native installations keep their existing behaviour."""
from pathlib import Path
import shutil
import subprocess


def inside_flatpak() -> bool:
    return Path("/.flatpak-info").is_file()


def host_which(name: str) -> str | None:
    local = shutil.which(name)
    if not inside_flatpak():
        return local
    # A wrapper's existence is not proof that the real host tool exists.
    if not local:
        return None
    if not local.startswith("/app/libexec/host-tools/"):
        return local
    try:
        result = subprocess.run(
            ["flatpak-spawn", "--host", "sh", "-c", 'command -v "$1"', "sh", name],
            capture_output=True, text=True, timeout=3,
        )
        return local if result.returncode == 0 and result.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        return None


def host_running(name: str) -> bool:
    """Query the host PID namespace and disregard zombies/stopped tasks."""
    try:
        result = subprocess.run(
            ["flatpak-spawn", "--host", "ps", "-C", name, "-o", "stat="],
            capture_output=True, text=True, timeout=3,
        )
        return result.returncode == 0 and any(
            state.strip() and state.strip()[0] not in "ZTX"
            for state in result.stdout.splitlines()
        )
    except (OSError, subprocess.SubprocessError):
        return False


# Host-only code: never send a sandbox PID to the host. Verify the UID, exact
# process name and exact config argument, and signal the opened pidfd rather
# than a recycled numeric PID. Refuse ambiguity and never force-kill.
_STOP_CODE = """
import os, select, signal, sys
from pathlib import Path
config = os.fsencode(sys.argv[1])
matches = []
for proc in Path('/proc').iterdir():
    if not proc.name.isdecimal():
        continue
    fd = None
    try:
        if proc.stat().st_uid != os.getuid():
            continue
        fd = os.pidfd_open(int(proc.name))
        if (proc / 'comm').read_text().strip() != 'sunshine':
            continue
        argv = (proc / 'cmdline').read_bytes().split(bytes([0]))
        if config not in argv[1:]:
            continue
        matches.append(fd)
        fd = None
    except (OSError, ValueError):
        continue
    finally:
        if fd is not None:
            os.close(fd)
try:
    if len(matches) != 1:
        sys.exit(1)
    fd = matches[0]
    signal.pidfd_send_signal(fd, signal.SIGTERM)
    waiter = select.poll()
    waiter.register(fd, select.POLLIN)
    sys.exit(0 if waiter.poll(10000) else 1)
finally:
    for fd in matches:
        os.close(fd)
"""


def stop_managed_sunshine(config: Path) -> bool:
    try:
        result = subprocess.run(
            ["flatpak-spawn", "--host", "python3", "-c", _STOP_CODE, str(config)],
            capture_output=True, timeout=15,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
