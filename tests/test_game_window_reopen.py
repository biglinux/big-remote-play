"""Game Window: a closed game keeps the share open and comes back when someone connects.

Closing the shared game (from the other device, or a crash) used to stop
sharing, so nobody could connect again. Now the private screen stays empty
(nothing else on this computer can appear there), Sunshine stays reachable
while Big Remote Play runs, the game is opened again when a device connects,
and its new window is shown only when it is recognizably the same game.

No compositor, portal, game or Sunshine is started: the boundaries (KWin,
``/proc``, launchers, the helper's state) are fakes.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
from gi.repository import GLib

from big_remote_play.host import game_relaunch, game_windows
from big_remote_play.host import window_capture as wc
from big_remote_play.utils.connection_health import ConnectionInfo
from test_ui_task_flows import ui as _ui_fixture
from test_window_capture import NEW_UUID, OTHER_UUID, FakePortal, raw, session

ui = _ui_fixture


# ── the capture helper waits for the closed game ─────────────────────────────


def closed_game_session(monkeypatch, windows, *, identity="steam:750920", application=True):
    """A share whose game window closed and whose 15 s search found nothing."""
    listed = list(windows)
    monkeypatch.setattr(game_windows, "kwin_window_info", lambda uuid, connection=None: {})
    monkeypatch.setattr(game_windows, "kwin_windows", lambda timeout_ms=4000: list(listed))
    monkeypatch.setattr(game_windows, "read_process", lambda pid, proc=None: None)
    monkeypatch.setattr(game_windows, "all_processes", lambda proc=None: [])
    monkeypatch.setattr(game_windows, "game_process_family", lambda pid, **kwargs: frozenset({pid}))
    monkeypatch.setattr(wc, "_Portal", FakePortal)
    monkeypatch.setattr(wc, "save_restore_token", lambda identity, token, path=None: None)
    stopped = []
    monkeypatch.setattr(wc, "stop_private_sunshine", lambda socket, **kwargs: stopped.append(socket) or 1)
    item = session(_parent=os.getppid() if application else 0)
    item.spec = wc.Spec.from_mapping({**item.spec.to_mapping(), "version": 1, "identity": identity})
    mirrors, activated = [], []
    item._start_mirror = lambda node: mirrors.append((node, item.spec.handle))
    item._verify_window = lambda: None
    item._activate_game = lambda: activated.append(item.spec.handle)
    item._use_fast_refresh = lambda width, height: True
    item._find_window = lambda handle: next((window for window in listed if window.handle == handle), None)
    assert item._check() is True and item.phase == "reacquiring"
    item._reacquire_deadline = time.monotonic() - 1
    return item, listed, mirrors, activated, stopped


def test_a_closed_game_keeps_the_share_with_an_empty_screen(monkeypatch):
    item, _listed, mirrors, _activated, stopped = closed_game_session(monkeypatch, [])
    assert item._reacquire_tick() is False
    assert item.phase == "waiting" and not item.ended
    assert item.pipeline is None and mirrors == []  # nothing is shown meanwhile
    state = wc.read_state()
    assert state["state"] == "waiting" and state["reason"] == "window-closed" and state["identity"] == "steam:750920"
    assert stopped == []  # Sunshine stays reachable: the device can connect again
    monkeypatch.setattr(wc, "_is_helper", lambda pid: True)
    assert wc.helper_running(state)


def test_the_same_game_opened_again_is_shown_again(monkeypatch):
    item, listed, mirrors, activated, _stopped = closed_game_session(monkeypatch, [])
    item._reacquire_tick()
    assert item._wait_tick() is True and mirrors == []  # not open yet: still waiting
    listed.append(raw(NEW_UUID, 9001))  # the game's new process and window
    assert item._wait_tick() is False
    assert item.phase == "running" and not item.ended
    assert mirrors == [(66, NEW_UUID)] and activated == [NEW_UUID]
    assert item._family == frozenset({9001})  # its next window change follows the new processes
    state = wc.read_state()
    assert state["state"] == "running" and state["handle"] == NEW_UUID


def test_waiting_never_shows_another_program_even_with_a_reused_process_number(monkeypatch):
    item, listed, mirrors, _activated, _stopped = closed_game_session(monkeypatch, [])
    item._reacquire_tick()
    # 4242 was the game's process; the number now belongs to another program.
    listed.append(raw(NEW_UUID, 4242, app_id="org.mozilla.firefox"))
    assert item._wait_tick() is True
    assert item.phase == "waiting" and mirrors == []


def test_two_windows_of_the_game_are_never_guessed_between_while_waiting(monkeypatch):
    item, listed, mirrors, _activated, _stopped = closed_game_session(monkeypatch, [])
    item._reacquire_tick()
    listed.extend([raw(NEW_UUID, 9001), raw(OTHER_UUID, 9001)])
    assert item._wait_tick() is True and mirrors == [] and item.phase == "waiting"
    listed.pop()  # the launcher closed: one window left
    assert item._wait_tick() is False and mirrors == [(66, NEW_UUID)]


def test_without_the_application_a_closed_game_ends_the_share(monkeypatch):
    """Nobody could open the game again: Sunshine must not stay with a black screen."""
    item, _listed, _mirrors, _activated, _stopped = closed_game_session(monkeypatch, [], application=False)
    assert item._reacquire_tick() is False
    assert item.ended and item.reason == "window-closed"


def test_the_application_closing_while_waiting_ends_the_share(monkeypatch):
    item, _listed, _mirrors, _activated, _stopped = closed_game_session(monkeypatch, [])
    item._reacquire_tick()
    item._parent = -5  # no longer this helper's parent
    assert item._wait_tick() is False
    assert item.ended and item.reason == "window-closed"
    assert wc.read_state()["state"] == "ended"


def test_a_window_that_cannot_be_recognized_again_ends_as_before(monkeypatch):
    item, _listed, _mirrors, _activated, _stopped = closed_game_session(monkeypatch, [], identity="")
    assert item._reacquire_tick() is False
    assert item.ended and item.reason == "window-closed"


def test_the_private_screen_exiting_while_waiting_ends_the_share(monkeypatch):
    item, _listed, _mirrors, _activated, _stopped = closed_game_session(monkeypatch, [])
    item._reacquire_tick()
    item.compositor.alive = False
    assert item._wait_tick() is False and item.reason == "compositor-exited"


def test_stopping_a_waiting_helper_records_the_stop(monkeypatch):
    monkeypatch.setattr(wc, "_is_helper", lambda pid: False)
    wc.write_state({"version": 1, "state": "waiting", "pid": 0, "pgid": 0, "socket": ""})
    wc.stop_helper()
    assert wc.read_state()["state"] == "ended" and wc.read_state()["reason"] == "stopped"


# ── how the game is opened again ─────────────────────────────────────────────


def game(*, steam="", launcher="", wine=False, heroic="", app_id="", pid=0, name="Game", title="Game"):
    window = game_windows.RawWindow("kwin", NEW_UUID, title, pid, app_id, app_id, 1280, 720)
    launch = game_windows.Launch(launcher=launcher or ("steam" if steam else ""), steam_app_id=steam, wine=wine, proton=wine and bool(steam), heroic_app=heroic)
    return game_windows.GameWindow(window, name, launch, True)


def test_a_steam_game_opens_through_the_installed_steam():
    library = [{"id": "750920", "argv": ["flatpak", "run", "com.valvesoftware.Steam", "steam://rungameid/750920"]}]
    recipe = game_relaunch.recipe_for(game(steam="750920", wine=True), steam_games=lambda: library)
    assert recipe.argv == ("flatpak", "run", "com.valvesoftware.Steam", "steam://rungameid/750920") and recipe.source == "steam"
    # Not in a scanned library: the Steam on PATH, then the desktop's link handler.
    assert game_relaunch.recipe_for(game(steam="750920"), which=lambda tool: "/usr/bin/steam" if tool == "steam" else None).argv == ("/usr/bin/steam", "steam://rungameid/750920")
    assert game_relaunch.recipe_for(game(steam="750920"), which=lambda tool: "/usr/bin/xdg-open" if tool == "xdg-open" else None).argv == ("/usr/bin/xdg-open", "steam://rungameid/750920")


def test_heroic_and_lutris_games_open_through_their_launchers():
    heroic = [{"id": "Quail", "argv": ["heroic", "heroic://launch?appName=Quail&runner=legendary"]}]
    assert game_relaunch.recipe_for(game(launcher="heroic", heroic="Quail", wine=True), heroic_games=lambda: heroic).source == "heroic"
    lutris = [{"name": "Celeste", "argv": ["lutris", "lutris:rungameid/7"]}, {"name": "Hades", "argv": ["lutris", "lutris:rungameid/9"]}]
    recipe = game_relaunch.recipe_for(game(launcher="lutris", name="celeste", title="Celeste"), lutris_games=lambda: lutris)
    assert recipe.argv == ("lutris", "lutris:rungameid/7")


@pytest.mark.parametrize(
    "item, libraries",
    [
        (game(wine=True, pid=4242), {}),  # a Windows program without a launcher: its Wine settings are unknown
        (game(launcher="lutris", name="Celeste"), {"lutris_games": lambda: [{"name": "Celeste", "argv": ["lutris", "a"]}, {"name": "celeste", "argv": ["lutris", "b"]}]}),
        (game(launcher="heroic", heroic="Quail"), {"heroic_games": list}),
        (game(launcher="lutris", name="Celeste"), {"lutris_games": lambda: [{"name": "Celeste", "argv": []}]}),
    ],
)
def test_a_game_that_cannot_be_opened_reliably_is_left_to_the_person(item, libraries):
    assert game_relaunch.recipe_for(item, **libraries) is None


def test_an_application_opens_from_its_desktop_entry_before_its_process():
    recipe = game_relaunch.recipe_for(game(app_id="net.supertuxkart.SuperTuxKart", pid=4242), has_desktop_entry=lambda app_id: True)
    assert recipe.desktop_id == "net.supertuxkart.SuperTuxKart" and recipe.argv == ()


def fake_proc(tmp_path: Path, pid: int, argv: list[bytes], exe: Path, cwd: Path) -> Path:
    root = tmp_path / "proc" / str(pid)
    root.mkdir(parents=True)
    (root / "cmdline").write_bytes(b"\0".join(argv) + b"\0")
    (root / "exe").symlink_to(exe)
    (root / "cwd").symlink_to(cwd)
    return tmp_path / "proc"


def test_a_native_program_opens_again_with_the_same_arguments_and_folder(tmp_path):
    folder = tmp_path / "Game Folder"
    folder.mkdir()
    exe = folder / "game.x86_64"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    proc = fake_proc(tmp_path, 4242, [b"./game.x86_64", b"--name", b"", b"--level", b"two words"], exe, folder)
    recipe = game_relaunch.recipe_for(game(pid=4242), proc=proc)
    assert recipe.argv == ("./game.x86_64", "--name", "", "--level", "two words")  # one argument each: never a shell line
    assert recipe.executable == str(exe) and recipe.cwd == str(folder)
    assert recipe.describe() == "program game.x86_64"  # the arguments never reach the log


def test_a_deleted_or_temporary_program_is_not_started_again(tmp_path):
    exe = tmp_path / "AppRun"
    exe.write_text("")
    exe.chmod(0o755)
    proc = fake_proc(tmp_path, 4242, [b"AppRun"], exe, tmp_path)
    exe.unlink()  # an AppImage's mount went away with the game
    assert game_relaunch.recipe_for(game(pid=4242), proc=proc) is None


def running_program(tmp_path, argv=(b"game",), cwd=None):
    exe = tmp_path / "game"
    exe.write_text("")
    exe.chmod(0o755)
    return fake_proc(tmp_path, 4242, list(argv), exe, cwd or tmp_path)


@pytest.mark.parametrize("argv", [(b"game", b"x" * 9000), (b"game", *[b"x"] * 300)], ids=["too long", "too many"])
def test_an_overlong_command_line_is_not_copied(tmp_path, argv):
    assert game_relaunch.recipe_for(game(pid=4242), proc=running_program(tmp_path, argv)) is None


def test_a_deleted_folder_is_not_used(tmp_path):
    recipe = game_relaunch.recipe_for(game(pid=4242), proc=running_program(tmp_path, cwd=tmp_path / "gone"))
    assert recipe.source == "program" and recipe.cwd == ""


def test_a_running_windows_program_is_left_to_the_person(tmp_path):
    """Its process is Wine: started again alone it would miss its settings."""
    assert game_relaunch.recipe_for(game(wine=True, pid=4242), proc=running_program(tmp_path)) is None


@pytest.mark.parametrize(
    "item, libraries",
    [
        (game(launcher="heroic", heroic="Quail"), {"heroic_games": lambda: [{"id": "Quail", "argv": ["heroic", "a\0b"]}]}),
        (game(launcher="heroic", heroic="Quail&x=1"), {"heroic_games": lambda: [{"id": "Quail&x=1", "argv": ["heroic"]}]}),
        (game(app_id="../evil"), {"has_desktop_entry": lambda _app_id: True}),
    ],
    ids=["NUL in an argument", "Heroic name", "desktop id"],
)
def test_malformed_names_and_arguments_are_refused(item, libraries):
    assert game_relaunch.recipe_for(item, **libraries) is None


def test_launching_uses_an_explicit_argv_in_its_own_session(tmp_path):
    calls = []
    recipe = game_relaunch.Relaunch(argv=("steam", "steam://rungameid/750920"), source="steam")
    assert game_relaunch.launch(recipe, popen=lambda argv, **kwargs: calls.append((argv, kwargs))) is True
    argv, kwargs = calls[0]
    assert argv == ["steam", "steam://rungameid/750920"]
    assert kwargs["start_new_session"] is True and "shell" not in kwargs
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL


def test_launch_failures_are_reported_not_raised(tmp_path):
    def broken(*_args, **_kwargs):
        raise OSError("no such program")

    assert game_relaunch.launch(game_relaunch.Relaunch(argv=("missing",), source="program"), popen=broken) is False
    gone = game_relaunch.Relaunch(argv=("./game",), executable=str(tmp_path / "gone"), source="program")
    assert game_relaunch.launch(gone, popen=lambda *a, **k: pytest.fail("started a missing program")) is False
    entry = game_relaunch.Relaunch(desktop_id="net.supertuxkart.SuperTuxKart", source="desktop")
    assert game_relaunch.launch(entry, launch_desktop_entry=lambda desktop_id: desktop_id == "net.supertuxkart.SuperTuxKart") is True


def test_heroic_games_are_recognized_by_their_app_name():
    chain = [
        game_windows.ProcessInfo(pid=10, ppid=9, name="Quail.exe", exe="/usr/bin/wine64-preloader", argv0="Quail.exe", env={"HEROIC_APP_NAME": "Quail"}),
        game_windows.ProcessInfo(pid=9, ppid=1, name="heroic"),
    ]
    assert game_windows.classify_launch(chain).heroic_app == "Quail"
    chain[0] = game_windows.ProcessInfo(pid=10, ppid=9, name="Quail.exe", argv0="Quail.exe", env={"HEROIC_APP_NAME": "../../evil name"})
    assert game_windows.classify_launch(chain).heroic_app == ""


# ── the page: says what happened, opens the game when a device connects ──────


def wait(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def player(name="Living room", started_at=None):
    return ConnectionInfo(name, "192.168.1.30", started_at=started_at or time.time())


@pytest.fixture
def sharing_game(ui, monkeypatch):
    host = ui.host_view
    launched = []
    monkeypatch.setattr(game_relaunch, "launch", lambda recipe, **kwargs: launched.append(recipe) or True)
    monkeypatch.setattr(wc, "activate_game", lambda spec: True)
    stopped = []
    monkeypatch.setattr(host, "stop_hosting", lambda *args: stopped.append(True))
    state = {"state": "running", "pid": 1, "handle": NEW_UUID}
    monkeypatch.setattr(wc, "read_state", lambda path=None: dict(state))
    monkeypatch.setattr(wc, "helper_running", lambda state=None: True)
    recipe = game_relaunch.Relaunch(argv=("steam", "steam://rungameid/750920"), source="steam")
    host.is_hosting = True
    host._game_window_session = {"name": "SuperTuxKart", "spec": None, "relaunch": recipe, "phase": "running"}
    host._playing_starts = set()
    host._playing_count = 0
    yield host, state, launched, stopped, recipe
    host.is_hosting = False
    host._game_window_session = None
    host.sync_ui_state()


def test_a_closed_game_is_explained_and_sharing_goes_on(sharing_game):
    host, state, launched, stopped, _recipe = sharing_game
    state["state"] = "waiting"
    assert host._check_capture() is True
    assert not stopped and launched == []  # nothing is opened until someone wants to play
    assert host.game_closed_row.get_visible() and host.game_reopen_row.get_visible()
    assert host.attention_group.get_visible()
    assert host.overview_status_label.get_label() == "Waiting for the game to open again…"
    host.sync_ui_state()  # a later refresh keeps saying it
    assert host.overview_status_label.get_label() == "Waiting for the game to open again…"


def test_a_device_connecting_opens_the_closed_game_once(sharing_game):
    host, state, launched, _stopped, recipe = sharing_game
    state["state"] = "waiting"
    host._check_capture()
    first = player()
    host._refocus_game_when_someone_joins([first])
    assert wait(lambda: launched == [recipe])
    host._refocus_game_when_someone_joins([first])  # the same session: nothing more
    host._refocus_game_when_someone_joins([first, player("Laptop")])  # another one while it starts
    time.sleep(0.1)
    assert wait(lambda: True) and launched == [recipe]


def test_a_device_that_reconnected_before_the_game_was_given_up_opens_it(sharing_game):
    """Moonlight reconnects within the 15 s search: that device is already connected when waiting starts."""
    host, state, launched, _stopped, recipe = sharing_game
    state["state"] = "reacquiring"
    host._check_capture()
    host._refocus_game_when_someone_joins([player()])  # the reconnection, still while reacquiring
    assert launched == []
    state["state"] = "waiting"
    host._check_capture()
    assert wait(lambda: launched == [recipe])


def test_nobody_connected_when_the_game_closes_waits_for_a_device(sharing_game):
    host, state, launched, _stopped, _recipe = sharing_game
    state["state"] = "waiting"
    host._check_capture()
    time.sleep(0.1)
    assert wait(lambda: True) and launched == []


def test_a_device_that_left_and_came_back_between_readings_opens_the_game(sharing_game):
    host, state, launched, _stopped, recipe = sharing_game
    host._refocus_game_when_someone_joins([player(started_at=100.0)])  # playing when the game closed
    state["state"] = "waiting"
    host._check_capture()
    host._refocus_game_when_someone_joins([player(started_at=200.0)])  # same count, a new session
    assert wait(lambda: launched == [recipe])


def test_the_game_shown_again_clears_the_notice(sharing_game):
    host, state, _launched, stopped, _recipe = sharing_game
    state["state"] = "waiting"
    host._check_capture()
    state["state"] = "running"
    assert host._check_capture() is True
    assert not host.game_closed_row.get_visible() and not host.game_reopen_row.get_visible()
    assert host.overview_status_label.get_label() == "Sharing. Other devices can connect now."
    assert not stopped


def test_a_game_that_cannot_be_opened_again_asks_the_person(sharing_game):
    host, state, launched, _stopped, _recipe = sharing_game
    host._game_window_session["relaunch"] = None
    state["state"] = "waiting"
    host._check_capture()
    assert host.game_closed_row.get_visible() and not host.game_reopen_row.get_visible()
    assert "Open the game on this computer" in host.game_closed_row.get_subtitle()
    host._refocus_game_when_someone_joins([player()])
    time.sleep(0.1)
    assert wait(lambda: True) and launched == []


def test_open_the_game_again_button_starts_it(sharing_game):
    host, state, launched, _stopped, recipe = sharing_game
    state["state"] = "waiting"
    host._check_capture()
    host.game_reopen_row.emit("activated")
    assert wait(lambda: launched == [recipe])


def test_a_failed_start_can_be_tried_again(sharing_game, monkeypatch):
    host, state, _launched, _stopped, _recipe = sharing_game
    attempts = []
    monkeypatch.setattr(game_relaunch, "launch", lambda recipe, **kwargs: attempts.append(recipe) and False)
    state["state"] = "waiting"
    host._check_capture()
    host.reopen_game()
    assert wait(lambda: len(attempts) == 1 and "reopened_at" not in host._game_window_session)
    host.reopen_game()
    assert wait(lambda: len(attempts) == 2)


def test_a_game_that_ends_for_good_still_stops_sharing(sharing_game, monkeypatch):
    """The helper gave up (the application is needed, the compositor died): as before."""
    host, state, _launched, stopped, _recipe = sharing_game
    dialogs = []
    monkeypatch.setattr(host, "show_error_dialog", lambda heading, body: dialogs.append(heading))
    monkeypatch.setattr(wc, "helper_running", lambda state=None: False)
    state.update(state="ended", reason="window-closed")
    assert host._check_capture() is False
    assert stopped == [True] and dialogs == ["The game window closed"]


# ── the reopened game's sound is still sent ──────────────────────────────────


def test_only_the_games_sound_follows_the_reopened_game():
    from big_remote_play.utils.audio import AudioRoutingSession, GameScope

    audio = object.__new__(AudioRoutingSession)
    audio.game = GameScope(4242, ("SuperTuxKart",))
    assert audio.follow_game(9001) is True
    assert audio.game == GameScope(9001, ("SuperTuxKart",))
    assert audio.follow_game(9001) is False  # the same process: nothing to do
    assert audio.follow_game(0) is False and audio.game.pid == 9001  # a window without a process number
    audio.game = None  # all of this computer's sound is sent: nothing to follow
    assert audio.follow_game(9001) is False and audio.game is None


def test_the_helper_reports_the_process_of_the_window_it_shows(monkeypatch):
    item, listed, _mirrors, _activated, _stopped = closed_game_session(monkeypatch, [])
    item._reacquire_tick()
    listed.append(raw(NEW_UUID, 9001))
    item._wait_tick()
    assert wc.read_state()["game_pid"] == 9001


def test_the_page_points_the_sound_at_the_reopened_game(sharing_game):
    from big_remote_play.utils.audio import GameScope

    host, state, _launched, _stopped, _recipe = sharing_game
    requests = []
    audio = type("Audio", (), {"game": GameScope(4242, ())})()
    audio.follow_game = lambda pid: pid != audio.game.pid and setattr(audio, "game", GameScope(pid, ())) is None
    watcher = type("Watcher", (), {"request_check": lambda self: requests.append(True)})()
    host.audio_session, host.audio_watcher = audio, watcher
    try:
        state["state"] = "waiting"
        host._check_capture()
        state.update(state="running", game_pid=9001)
        host._check_capture()
        assert audio.game.pid == 9001 and requests == [True]
    finally:
        host.audio_session = host.audio_watcher = None
