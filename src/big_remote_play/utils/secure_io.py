"""Filesystem helpers for the program's own files: secrets, settings and histories.

Auth tokens, VPN history (contains secret references), and Sunshine config files
must not be world-readable. Writing creates the file mode 0o600 and keeps the
program's own folders at 0o700. Reading tells a missing file from one that could
not be read, so that nothing is saved over content nobody saw.
"""

import json
import logging
import os
import tempfile
import time
from typing import Any

from big_remote_play import paths

_log = logging.getLogger("big-remoteplay")


def _is_own_folder(directory: str) -> bool:
    """Whether the program made this folder; one it was only pointed to (Moonlight's, a shared one) keeps its mode."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    own = (os.path.abspath(paths.CONFIG_DIR), os.path.join(runtime, "big-remote-play"))
    return any(directory == root or directory.startswith(root + os.sep) for root in own)


def _secure_dir(path: str) -> None:
    """Make the folder of the file ``path`` ready for it."""
    directory = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(directory):
        os.makedirs(directory, mode=0o700, exist_ok=True)
    elif _is_own_folder(directory):
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass


def sync_directory(directory: str | os.PathLike[str]) -> None:
    """Wait for the disk to hold the names in ``directory``: a file replaced there stays replaced after a power cut."""
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def secure_write_text(path: str, text: str, *, durable: bool = False) -> None:
    """Atomically write text to a 0o600 file; a symbolic link stays one and its target is written.

    ``durable`` waits for the disk, which can take seconds: for what a power cut
    would lose for good (passwords, pairings, another program's own file).
    """
    _secure_dir(path)
    path = os.path.realpath(path)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if durable:
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp, path)
        if durable:
            sync_directory(os.path.dirname(path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json_object(path) -> dict[str, Any] | None:
    """The object in a JSON file the program keeps, or None when there is none yet.

    An ``OSError`` reaches the caller: a file that could not be read is not an
    empty one, and saving over it would lose it. A file that reads but holds no
    object is kept aside (:func:`set_aside_corrupt`) and counts as none.
    """
    try:
        with open(path, encoding="utf-8") as stream:
            value = json.load(stream)
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):  # UnicodeError, JSONDecodeError, or nested too deep
        value = None
    if isinstance(value, dict):
        return value
    if set_aside_corrupt(path) is None and os.path.lexists(path):
        raise OSError(f"{path} is damaged and could not be kept aside")
    return None


def set_aside_corrupt(path) -> str | None:
    """Rename a file that reads but does not parse to ``<name>.corrupt-<time>``.

    Called before the defaults it fell back to are saved over it: the person
    keeps the original to inspect or repair. Returns the new name, or None.
    """
    path = os.fspath(path)
    target = f"{path}.corrupt-{int(time.time())}"
    try:
        os.replace(path, target)
    except OSError:
        return None
    _log.warning("%s could not be read as settings; kept as %s", path, target)
    return target
