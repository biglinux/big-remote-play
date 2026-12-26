"""Open a shared game again after it was closed (Game Window).

When the game shared with Game Window is closed (quit from the other device,
or it crashed), sharing stays on with an empty private screen. To let the
other person keep playing, the application remembers here, while the game is
still running, *how* to start it again, and starts it when a device connects.
The capture helper then shows the same game's new window; nothing else is
ever shown meanwhile.

How a game is started again, most reliable first:

1. Steam: ``steam://rungameid/<AppID>`` through the installed Steam;
2. Heroic: its own ``heroic://launch`` link for the game's ``appName``;
3. Lutris: ``lutris:rungameid/<id>`` for the one library game of that name;
4. an application with a desktop entry: the entry itself;
5. a native program: the same program, arguments and folder as before.

A Windows program started without a launcher needs its Wine settings, which
are not known here: it is not started again (the person opens it).

Every recipe is an explicit argv (never a shell line); nothing about it is
stored on disk, and only the program's name reaches the log.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

_log = logging.getLogger("big-remoteplay")

_STEAM_APP_ID_RE = re.compile(r"^[1-9][0-9]{0,9}$")
_HEROIC_APP_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DESKTOP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_MAX_ARGV_BYTES = 8192
_MAX_ARGS = 256


@dataclass(frozen=True)
class Relaunch:
    """How to start the shared game again: an argv, or a desktop entry."""

    argv: tuple[str, ...] = ()
    cwd: str = ""
    executable: str = ""  # the program file for a native game (argv[0] may be relative)
    desktop_id: str = ""  # a desktop entry id, without ".desktop"
    source: str = ""  # "steam", "heroic", "lutris", "desktop" or "program" (logs and tests)

    def describe(self) -> str:
        """Only the kind and the program's name: arguments may hold private paths."""
        if self.desktop_id:
            return f"{self.source} {self.desktop_id}"
        return f"{self.source} {Path(self.argv[0]).name if self.argv else ''}".strip()


def _library_argv(games: Sequence[dict], match: Callable[[dict], bool]) -> tuple[str, ...] | None:
    found = [game for game in games if match(game)]
    if len(found) != 1:
        return None  # none, or two games of one name: never guessed between
    argv = tuple(str(part) for part in found[0].get("argv") or ())
    return argv if argv and all(part and "\0" not in part for part in argv) else None


def _program(pid: int, proc: Path) -> Relaunch | None:
    """The same native program again: its file, arguments and folder."""
    root = proc / str(int(pid))
    try:
        raw = (root / "cmdline").read_bytes()
        exe = os.readlink(root / "exe")
        cwd = os.readlink(root / "cwd")
    except (OSError, ValueError):
        return None
    argv = tuple(part.decode("utf-8", "surrogateescape") for part in raw.removesuffix(b"\0").split(b"\0"))
    if not argv[0] or len(argv) > _MAX_ARGS or len(raw) > _MAX_ARGV_BYTES:
        return None
    # A deleted or temporary program (an updated binary, an AppImage's mount) cannot start again.
    if exe.endswith(" (deleted)") or not os.path.isabs(exe) or not os.path.isfile(exe) or not os.access(exe, os.X_OK):
        return None
    if cwd.endswith(" (deleted)") or not os.path.isdir(cwd):
        cwd = ""
    return Relaunch(argv=argv, cwd=cwd, executable=exe, source="program")


def recipe_for(
    item,
    *,
    steam_games: Callable[[], Sequence[dict]] = lambda: (),
    lutris_games: Callable[[], Sequence[dict]] = lambda: (),
    heroic_games: Callable[[], Sequence[dict]] = lambda: (),
    has_desktop_entry: Callable[[str], bool] = lambda _app_id: False,
    which: Callable[[str], str | None] = shutil.which,
    proc: Path = Path("/proc"),
) -> Relaunch | None:
    """How to start ``item`` (a ``game_windows.GameWindow``) again, or ``None``.

    Blocking (reads the game libraries and ``/proc``): call it from a worker,
    while the game is still running.
    """
    launch, window = item.launch, item.window
    if launch.steam_app_id and _STEAM_APP_ID_RE.fullmatch(launch.steam_app_id):
        url = f"steam://rungameid/{launch.steam_app_id}"
        argv = _library_argv(steam_games(), lambda game: str(game.get("id") or "") == launch.steam_app_id)
        if argv is None:
            tool = which("steam") or which("xdg-open")
            argv = (tool, url) if tool else None
        if argv is not None:
            return Relaunch(argv=argv, source="steam")
    if launch.launcher == "heroic" and _HEROIC_APP_RE.fullmatch(launch.heroic_app):
        argv = _library_argv(heroic_games(), lambda game: str(game.get("id") or "") == launch.heroic_app)
        if argv is not None:
            return Relaunch(argv=argv, source="heroic")
    if launch.launcher == "lutris":
        names = {name.casefold() for name in (item.name, window.title) if name}
        argv = _library_argv(lutris_games(), lambda game: str(game.get("name") or "").casefold() in names)
        if argv is not None:
            return Relaunch(argv=argv, source="lutris")
    if launch.launcher or launch.wine or launch.proton:
        # A launcher game not found in its library, or a Windows program
        # without one: its settings are not known here.
        return None
    if window.app_id and _DESKTOP_ID_RE.fullmatch(window.app_id) and has_desktop_entry(window.app_id):
        return Relaunch(desktop_id=window.app_id, source="desktop")
    if window.pid > 1:
        return _program(window.pid, proc)
    return None


def resolve(item) -> Relaunch | None:
    """``recipe_for`` with the real game libraries, desktop entries and ``/proc``."""
    from big_remote_play.host import game_windows
    from big_remote_play.utils.game_detector import GameDetector

    detector = GameDetector()
    try:
        recipe = recipe_for(
            item,
            steam_games=detector.detect_steam,
            lutris_games=detector.detect_lutris,
            heroic_games=detector.detect_heroic,
            has_desktop_entry=lambda app_id: game_windows._desktop_info(app_id) is not None,
        )
    except Exception as error:  # noqa: BLE001 - never a reason not to share
        _log.warning("Game Window: could not work out how to open the game again: %s", error)
        return None
    _log.info("Game Window: the game can be opened again with %s", recipe.describe() if recipe else "nothing (the person opens it)")
    return recipe


def _launch_desktop_entry(desktop_id: str) -> bool:
    from big_remote_play.host import game_windows

    info = game_windows._desktop_info(desktop_id)
    return bool(info is not None and info.launch([], None))


def launch(
    recipe: Relaunch,
    *,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    launch_desktop_entry: Callable[[str], bool] = _launch_desktop_entry,
) -> bool:
    """Start the game in its own session (it outlives sharing). Blocking only briefly."""
    try:
        if recipe.desktop_id:
            started = launch_desktop_entry(recipe.desktop_id)
        else:
            if not recipe.argv or (recipe.executable and not os.path.isfile(recipe.executable)):
                return False
            popen(
                list(recipe.argv),
                executable=recipe.executable or None,
                cwd=recipe.cwd or None,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            started = True
    except Exception as error:  # noqa: BLE001 - OSError, GLib.Error: the game is simply not started
        _log.warning("Game Window: could not open the game again (%s): %s", recipe.describe(), error)
        return False
    _log.info("Game Window: opening the game again (%s)", recipe.describe())
    return started
