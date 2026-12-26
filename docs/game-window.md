# Game Window

**Game Window** shares one game's window instead of a whole screen. The other
device sees only the game; the desktop, panels, other windows, pop-ups and
notifications of this computer are never part of the picture, even when they
are drawn on top of the game.

This page explains how that works, what it needs, what it guarantees and what
it does not. The normal steps are in the [user guide](user-guide.md#share-only-a-game-window).

## Why a separate design

Sunshine only captures whole screens. The installed version checked for this
feature (`2026.914.233613`, commit `63d35f7`) has no single-window capture in
any backend:

| Sunshine `capture` | What it reads |
|---|---|
| `kms` | a monitor as the GPU scans it out |
| `x11` | the X screen or a monitor rectangle |
| `wlr` | a wlroots output |
| `kwin` | `zkde_screencast_unstable_v1.stream_output` — a whole output |
| `portal` | the ScreenCast portal restricted to monitors |
| `nvfbc` | the NVIDIA framebuffer |

Cropping a monitor, moving other windows away or hiding the panel would still
send whatever covers the game. Game Window therefore gives Sunshine a screen of
its own that contains nothing but the game.

## How it works

```
game window on the desktop
  ├─ KDE Plasma Wayland: ScreenCast portal, window source → KWin stream_window → PipeWire (DMA-BUF)
  ├─ X11: the window's own contents (ximagesrc xid=…) while the window is kept off-screen
  └─ Big WindowMaker Wayland (wlmaker): the same X11 path, through Xwayland
        ↓ mirror (GStreamer: pipewiresrc/ximagesrc → videocrop → waylandsink)
private game screen: kwin_wayland --virtual on its own socket and D-Bus
        ↓ Sunshine capture = kwin, WAYLAND_DISPLAY = that socket
hardware encoder → Moonlight
```

- **The window's picture** comes from the desktop's own window capture. On
  Wayland KWin renders only that window off-screen, so windows above it are not
  in the stream. KDE asks the person to confirm the window the first time for
  each game (**Allow restoring on future sessions** keeps that choice) and
  restores it silently afterwards by application id and title. On X11 the
  window must keep its own off-screen picture: a compositing manager gives
  every window one; without one (Big WindowMaker on X11, Window Maker,
  Openbox…) the helper asks the X server for an *automatic Composite
  redirection* of the game window alone. The X server still draws it on the
  desktop, which looks exactly the same, and drops the redirection when
  sharing stops or the helper exits.
- **Big WindowMaker on Wayland** (wlmaker) runs Xwayland rootless, which keeps
  every X11 window off-screen, so games are listed and read through Xwayland.
  Windows of native Wayland programs are not listed there; most Windows games
  (Proton, Wine) and Steam games use X11. A native Linux game that opens a
  Wayland window can be asked to use X11, for SDL games with
  `SDL_VIDEODRIVER=x11` in its launch options.
- **The private game screen** is a headless KWin that runs no shell, panel or
  notification service; the only client is the mirror. It keeps its settings
  in its own folder of the session's runtime directory, never in the desktop's
  `kwinoutputconfig.json`. Its size is the game's
  size in device pixels (width rounded to a multiple of 8) and, when
  `kscreen-doctor` exists, it switches to a 240 Hz mode so a game frame waits
  about 2 ms instead of up to 16.7 ms for the next repaint.
- **Sunshine** is started with `capture = kwin` and only the private screen's
  socket. With a forced method Sunshine enables no other source, so it has no
  path to the real monitors. `adapter_name` is the private screen's GPU
  (the same one the screen is pinned to): a DMA-BUF made on one GPU cannot be
  imported by another GPU's encoder.
- **The title bar** is removed with crop metadata that the private screen
  applies (no copy). Fullscreen and borderless games have none.
- **Sound:** only the game's sound is sent (Preferences → Sound → **Send only
  the game's sound**, on by default). Big Remote Play links the game's own
  playback into its private output and Sunshine records that output; other
  programs, notifications and calls are not sent, and this computer still
  hears everything. The game is its window's process and everything started
  under the same game launch (Steam's per-game `reaper`, Lutris's wrapper,
  Wine/Proton and runtime wrappers). See
  [audio architecture](audio-architecture.md#game-window-only-the-games-sound).
- Input, pairing and the app library are unchanged. The Desktop entry of
  `apps.json` is used; no temporary app is created.
- When sharing starts the game window is made active, because Sunshine sends
  keyboard and mouse to the active window (right after **Start sharing** that
  would be Big Remote Play itself), and again every time a device starts
  playing (approving that device happened in Big Remote Play). Many games also
  slow down or mute themselves while they are not the active window; see
  [audio testing](audio-testing.md#game-window-with-real-games).

`host/game_windows.py` lists open windows (KWin scripting on Wayland, EWMH on
X11), reads each window's process tree and names it. `host/window_capture.py`
is the capture helper: a separate process, like Sunshine, that owns the portal
session, the private screen and the mirror, and stops them together.
`host/x11_windows.py` reads X11 windows through `libX11` with `ctypes`.

## Which windows are listed

Installed, running and capturable are different things. The list shows open,
capturable windows whose process tree says they are games:

- Steam (`SteamAppId`, the `reaper` launcher or the `steam_app_<AppID>` window
  class), named from the Steam library;
- Proton and Wine (`wine64-preloader`, `*.exe`, `STEAM_COMPAT_DATA_PATH`);
- Lutris and Heroic launches;
- Gamescope, where the game below the Gamescope window is named;
- native games whose desktop entry has the `Game` category or that run from a
  games folder.

Never listed: this application, Sunshine, Moonlight, the Steam, Lutris and
Heroic windows themselves, Plasma's shell, KRunner, System Settings, portal
dialogs, dialogs, splash screens, panels, notifications and minimized windows
(a minimized window has no picture). **Show all open windows** adds ordinary
application windows (emulators, custom executables), marked as not recognized.

Only a small set of launcher markers is read from a process environment. Window
ids are never saved: the settings keep the source and a game identity
(`steam:<AppID>`, `app:<id>` or `exe:<name>`). The same game is selected again
only when exactly one open window has that identity.

## Safety rules

- No fallback: if the game window cannot be shared, sharing does not start.
- The helper stops showing the game at once when the window closes or crashes,
  the portal session ends, the mirror fails, the private screen exits or, on
  X11, the window stops being kept off-screen (compositing suspended, or the
  helper's own redirection lost). The private screen then shows nothing.
- A game that replaces its window (many do when switching to fullscreen or
  another mode) is followed for up to 15 seconds, only to a single window of
  the same game ([when the game changes mode](#when-the-game-changes-mode)).
- A game that is closed (quit from the other device, or it crashed) does not
  end the share while Big Remote Play runs: see
  [when the game is closed](#when-the-game-is-closed).
- Otherwise (two windows of the game, a game that cannot be recognized again,
  Big Remote Play closed) Big Remote Play stops Sunshine and explains: **The
  game window closed** — *Sharing stopped so nothing else on this computer is
  shown.*
- If Big Remote Play was closed meanwhile, the next start stops Sunshine and
  says why.
- The private screen keeps KWin's permission checks and gets no desktop
  display, session bus or Wayland socket.
- Portal restore tokens are stored per game in
  `~/.config/big-remote-play/game-window-portal.json` (owner-only).

## When the game is closed

Quitting the game from the other device (its menu, Alt+F4) or a crash used to
stop sharing, so that device could not connect again. Now, when no window of
the same game appears within the 15-second search, the helper enters a
`waiting` phase instead of ending:

- the private screen stays empty (it holds no other window, so nothing else on
  this computer can appear) and Sunshine stays reachable;
- Share says **The game was closed** under **Needs attention**, with **Open
  the game again**;
- when a device is playing as the waiting starts (Moonlight usually reconnects
  within the 15-second search), or starts playing later (a new session in
  Sunshine's log, even one that left and came back between two readings), Big
  Remote Play opens the game again, at most once every 45 seconds;
- every 2 seconds the helper looks for a window with the same game identity
  (`steam:<AppID>`, `app:<id>`, `exe:<name>`). Process numbers of the closed
  game are no longer trusted (they may be reused), and two candidate windows
  are never guessed between. The window found is shown through the same path
  as a replaced window (portal restore on KDE). The helper reports the shown
  window's process (`game_pid`), so **Send only the game's sound** follows the
  reopened game's new process.

How the game is opened again is worked out when sharing starts, while the game
runs (`host/game_relaunch.py`), and only kept in memory: Steam through
`steam://rungameid/<AppID>` with the detected Steam (native or Flatpak);
Heroic and Lutris through their own links for the one library game that
matches; an application through its desktop entry; a native program with the
same file, arguments and folder. A Windows program started without a launcher
(its Wine settings are unknown) is not opened again: the page asks the person
to open it, and it is shared again as soon as its window appears. Everything is
started with an explicit argv in its own session; only the kind and program
name are logged.

The waiting phase needs the Big Remote Play process that started the helper:
if it is closed, the helper ends the share as before (Sunshine is stopped), so
nobody is left connected to a black screen nobody can fix.

## When the game changes mode

Switching between windowed, borderless and fullscreen, or changing resolution,
does one of two things to the window the capture follows. All of it is handled
in the capture helper (`host/window_capture.py`); the desktop is never a
fallback.

**The game keeps its window.** KWin keeps the same window id; only the size
changes (and the title bar disappears in fullscreen). The PipeWire stream is
renegotiated to the new size. The helper waits 0.8 s (`RESIZE_SETTLE_MS`) for
the size to settle, reads the window's size, title bar and fullscreen state
from KWin again and recomputes the crop, with one scale per axis for games
Xwayland shows scaled on one axis. If the private screen needs another size,
it disconnects the mirror, switches the screen to that size with
`kscreen-doctor` (the same path that sets its 240 Hz mode) and connects the
mirror again to the same portal session. Sunshine keeps its session and
re-creates its encoder for the new size by itself. The other device sees about
a second of black, then a 1:1 picture.

The mirror is disconnected first because GStreamer 1.28.6's `waylandsink`
segfaults in its display thread when its output reports a new mode while it is
connected, which leaves the stream black.

**The game replaces its window.** Wine/Proton, Unity and some SDL games
destroy the window and create a new one (a new KWin id). KWin ends that
stream: the portal session closes (`portal-closed`), the 1-second watch finds
the id gone (`window-closed`), the mirror errors or the stream ends. Unless
the helper was asked to stop, it then enters *reacquiring* instead of ending:

1. The picture stops at once; the private screen stays and shows black,
   because nothing else exists there. Sunshine keeps the session, and Share
   says **Reconnecting to the game window…**.
2. For up to 15 seconds (`REACQUIRE_SECONDS`) it looks for the **same game**:
   a window of the original game's process family (the window's process, the
   game's launcher root and everything started below it) or with the same
   game identity (`steam:<AppID>`, `app:<id>`, `exe:<name>`). It must be
   exactly one open, non-minimized candidate, never a guess between two, and
   the only open window of its application id, because KDE restores a saved
   permission by application id.
3. It opens a new portal session with the game's saved permission. When KDE
   falls back to its window dialog, the helper waits up to 60 seconds
   (`REACQUIRE_PORTAL_TIMEOUT`) for the person.
4. It checks that the new picture has the new window's shape, rebuilds the
   mirror and gives the game the keyboard again.

A share stopped from KDE while the window stays open is respected and not
restarted. When no window of the same game appears in time, sharing goes on
with a black picture and waits for the game
([when the game is closed](#when-the-game-is-closed)). It ends with the reason
explained when two windows could be the game, when the game cannot be recognized
again, or when Big Remote Play is closed.

**No silent black picture.** After the mirror (re)connects or the size
changes, a window that is shown but delivers no picture for 10 seconds
(`FIRST_PICTURE_SECONDS`) counts as a lost stream and is opened again, once
per window, so a game that simply draws nothing cannot keep reopening the
portal. No pixel is inspected; only the frame counter is read.

**Starting right after a change.** The size check at start compares the
stream with the window's size read *now* from KWin, not with the window list
(refreshed every few seconds), and accepts a picture whose aspect matches or
that matches one side exactly (Xwayland's one-axis scaling).

Covered by `tests/test_window_capture.py` (finding the replacement, never
guessing between two, the application-id rule, a share stopped from KDE, the
mirror reconnected only after the mode change, the once-per-window watchdog,
the private screen's own settings) and `tests/test_game_window_focus.py`
(Share keeps sharing while the helper reconnects and focuses the new window).
The portal part of a reacquisition, KDE restoring the saved permission for
the new window, needs a real game and a person
([release acceptance](release-testing.md#required-target-machine-checks)).

## Requirements

- KDE Plasma 6 on Wayland (ScreenCast portal with window sharing), Big
  WindowMaker on Wayland (wlmaker with Xwayland), or an X11 desktop whose X
  server has the Composite extension (all current Xorg servers), with or
  without a compositing manager.
- Sunshine **v2026.516 or newer**: its KWin capture method is the only way it can read the private screen. An older Sunshine starts without any video source, so devices connect and get sound but never a picture; Big Remote Play checks the version and says so instead.
- `kwin_wayland` (the private screen), GStreamer with `pipewiresrc`
  (`gst-plugin-pipewire`), `waylandsink` (`gst-plugins-bad`) and `videocrop`,
  `ximagesrc` (`gst-plugins-good`). Missing parts are named in the interface.
- Not available in the Flatpak: a sandbox cannot see other applications'
  windows, and Sunshine runs on the host.
- The Nix package does not pull GStreamer in; provide the plugins in the
  environment to use Game Window there.

## Limitations

- **Input goes to the desktop's active window.** Sunshine injects keyboard,
  mouse and controllers through `uinput` for the whole session, as with Full
  Desktop. Game Window activates the game when sharing starts, when a device
  starts playing and after the game's window was found again; if someone at
  this computer switches to another window, keys typed on the other device go
  there, without the other person seeing it — **Host input priority** pauses
  them while someone here uses the mouse or keyboard
  ([host input priority](host-input-priority.md)). Controllers are not
  paused, but many games read a controller only while their window is active,
  so the same applies to them.
- **Absolute mouse positions** (touch screens, Moonlight's remote-desktop mouse
  mode) are mapped to the private screen, not to where the game sits on the
  desktop. Games that capture the mouse (relative movement) are not affected.
- **SDR only.** Window capture is 8-bit SDR; HDR games are sent in SDR. The
  HDR and resolution options of **Image and capture** apply to Full Desktop and
  are disabled for Game Window.
- **The size follows the game.** When the game's picture changes size
  (fullscreen, a new resolution), the private screen switches to that size
  about a second later, so the picture stays 1:1; meanwhile it is scaled with
  its aspect ratio kept. This needs `kscreen-doctor`; without it the picture
  stays scaled.
- **Hybrid graphics.** With KWin 6.8 or newer the private screen renders on the
  boot GPU (the one driving the monitors, `boot_vga`), or libdrm's first GPU when
  none is marked, and Sunshine encodes there. The screen is pinned to it with
  `KWIN_DRM_DEVICES` (an inherited `KWIN_RENDER_NODES` is dropped). KWin 6.7
  ignores that variable and draws on libdrm's first GPU, so with it Sunshine
  encodes on the first GPU, as before. KWin 6.8 picks a GPU itself, and on a
  Renoir iGPU + RX 9060 XT machine the stream had sound and no picture (the
  encoder on the iGPU could not import the dGPU's frames; a private screen pinned
  to the iGPU reached Sunshine empty, black with VA-API and green with Vulkan).
  On the boot dGPU the game streamed again.
- **X11** (and Big WindowMaker on Wayland) copies each frame through the CPU
  (`ximagesrc`, 60 fps). It stops when the window can no longer be kept
  off-screen, because an X server returns whatever covers a window that has
  no off-screen picture of its own.
- A game that shows several top-level windows (a separate launcher, a video
  window) is shared one window at a time.
- A game that opens a *different* program for fullscreen (a separate process
  outside the game's process tree and without its identity) is not followed:
  Share says that the game was closed and waits for it.
- Exclusive fullscreen on an X11 desktop with a compositing manager (KDE
  Plasma X11) suspends compositing, so X11 Game Window stops then (privacy).
- With Gamescope the Gamescope window is the one followed; a Gamescope restart
  is a new process tree and is followed only by the game's identity.

## Older graphics cards: a black stream

Seen on 2026-11-04 with a Radeon RX 580 (Polaris, Mesa 26.2, KDE Plasma 6.7.5 Wayland, Sunshine 2026.914): the private screen rendered with OpenGL, but KWin handed its frames to Sunshine as PipeWire **memory buffers** instead of DMA-BUF, and Sunshine's VAAPI path could not import them — `Couldn't import RGB Image: 0000300C`, `Could not convert image`, the encoder re-created every 40 ms — so the other device saw only black while Full Desktop (KMS) worked on the same machine. Encoding in software (**Preferences → Image and capture**, automatic settings off, **Software (CPU)**) sends the picture; a 32-thread Xeon did it without strain. Share now recognises that loop in Sunshine's log and says so under **Needs attention → The picture could not start**. Software encoding costs processor time: on a slow processor prefer Full Desktop.

## Measured results

AMD RX 9060 XT + Renoir iGPU, KDE Plasma 6.7.4 Wayland, Sunshine
`2026.914.233613`, local Moonlight 1280×720 at 60 fps, `vkcube` animating,
30-second sessions (Moonlight's session statistics):

| | Full Desktop (KMS, dGPU) | Game Window (private screen, iGPU) |
|---|---|---|
| Frames received / rendered | 60.29 / 60.02 fps | 60.24 / 60.05 fps |
| Host processing latency (min/avg/max) | 1.0 / 1.3 / 9.6 ms | 2.0 / 2.7 / 6.7 ms |
| CPU: Sunshine | 2.0 % of a core | 1.5 % |
| CPU: capture helper + private screen | — | 1.4 % + 6.5 % |
| CPU: desktop KWin | 11.8 % | 14.2 % |
| Transport | DMA-BUF | DMA-BUF end to end |

Host processing latency starts when Sunshine captures; Game Window adds, before
that, one repaint of the private screen (about 2 ms on average at 240 Hz).
