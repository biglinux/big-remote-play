# Controlling the game PC from a phone

You are playing on a phone or tablet with Moonlight and need a mouse click, the keyboard or a way out. This page lists what each Moonlight app really does. Everything here was checked against Moonlight's own guide and the source of Moonlight for Android and for iPhone/iPad. Big Remote Play shows the same list under **Connect → Shortcuts & Instructions**, where the **On the Phone** tab has a QR code that opens this page.

Big Remote Play does not run on the phone and cannot add buttons to the official Moonlight there. The keys and gestures below are Moonlight's own. **Big Remote Play Controller** (the project's Android app, [README](../README.md#your-phone-as-a-controller-multi-touch)) adds its own stream menu with the missing keys; it is described where it differs.

## Mouse by touch (Android and iPhone/iPad)

In trackpad mode (Android: Moonlight setting **Use the touchscreen as a trackpad**; iPhone/iPad: touchpad mode):

| Gesture | Result |
|---|---|
| Slide one finger | Move the pointer |
| Tap with one finger | Left click |
| Hold one finger, then tap with a second | Right click |
| Hold one finger for half a second, then move it | Click and drag (move a window, select text) |
| Drag two fingers up or down | Scroll |
| Tap with three fingers | Show or hide the keyboard |

**Big Remote Play Controller** starts with **Send touch to the computer** on: each finger is then a touch on the shared screen and the gestures above are off, the one with three fingers too. Turn that setting off to use them.

In touchscreen mode a tap clicks where you touch and a long press is a right click. On iPhone/iPad two fingers also zoom and move the picture.

## The mouse pointer

The pointer on the phone is drawn by the game PC into the picture; Moonlight on a phone has none of its own. If taps click but no pointer is visible, the game PC's screen capture leaves it out: see [the other device does not see the mouse pointer](troubleshooting.md#the-other-device-does-not-see-the-mouse-pointer). In an X11 session Big Remote Play uses a capture that draws it.

## Keyboard

**iPhone/iPad.** The keyboard opened with three fingers has a bar of extra keys: **Win, Esc, Tab, Shift, Ctrl, Alt, Delete**. Win, Shift, Ctrl and Alt stay pressed until you tap them again. For Ctrl+Alt+Delete, tap Ctrl, then Alt, then Delete.

**Android.** Three fingers open the phone's own keyboard, which has no Ctrl, Alt, Esc or function keys. For those, use a keyboard app that has them or a Bluetooth/USB keyboard. In **Big Remote Play Controller**, the stream menu's **Keyboard** page opens the phone's keyboard together with a bar of extra keys: **Esc, Tab, Ctrl, Alt, Shift, Win**, arrows, Home/End, Page Up/Down, Insert, Delete, Print Screen and **F1–F24**. Ctrl, Alt, Shift and Win lock with a tap (or work while held, a setting); they are let go when the bar closes, the menu opens or the stream ends. The page also sends shortcuts (Ctrl+C, Alt+Tab, Alt+F4, Ctrl+Alt+Del, Win+D) and types the text copied on the phone.

**Any phone with a Bluetooth or USB keyboard.** Every key and shortcut (Ctrl+C, Alt+Tab, F5) goes to the game PC.

## Leaving the game

| Phone | Leave the game (it keeps running on the game PC) | Close the game on the game PC |
|---|---|---|
| Android | Back button (in Big Remote Play Controller, Back opens the stream menu: **Disconnect**) | Moonlight's list of apps of that computer → **Quit Session** (Big Remote Play Controller: stream menu → **Session → Close on the computer**) |
| iPhone/iPad | Swipe from the left edge of the screen | Moonlight's list of apps → **Quit Session** |
| Apple TV | Press Menu twice on the remote | **Quit Session** |

## Controllers

A controller connected to the phone works as a controller on the game PC. Moonlight for Android adds:

| Buttons | Result |
|---|---|
| Start + Select | The guide (home) button |
| L1 + Start | Select, on controllers without that button |
| Hold Start | Use the controller as a mouse: a stick moves the pointer, A clicks, B right-clicks |

Moonlight for Android can also draw a controller on the screen: setting **Show on-screen controls**. Several of its buttons work at once, and it needs nothing on the game PC. Big Remote Play Controller turns it on and off during the stream and adds layouts for shooters, racing and fighting games (stream menu → **Controller**).

## A controller drawn by the game PC (Touch controls)

**Share → Preferences → Mouse, keyboard and controllers → Touch controls** puts
the Big WM Virtual Keyboard's on-screen controller on the shared screen. The
phone sees it in the picture, and each finger presses its own button: a
direction and A together, two sticks, triggers, up to five fingers. The game
sees an ordinary controller. It needs:

- **Big Remote Play Controller** on the phone (a Moonlight build that sends every finger
  as a touch, with its setting **Send touch to the computer** on). The
  official Moonlight for Android does not send touches yet. Download,
  checksum and installation steps are in the
  [README](../README.md#your-phone-as-a-controller-multi-touch).
- Sunshine 2026.914 or newer on the game PC. With 2026.914 the touch lands
  above the finger when the picture has black bars; the pre-releases from
  2026.1113 on fix it.
- The package `big-keyboard` on the game PC and **What touch does** set to
  **On-screen controller** (or **Controller and touch**).

The two controllers are different things: Moonlight's is drawn on the phone,
this one on the game PC. Use one at a time, or the game sees two
controllers. In **Game Window** the phone sees only the game, so use
Moonlight's own controls there: Big Remote Play does not open the game PC's
controller when a device starts playing, because its virtual gamepad would be
player 1 and the game would ignore the phone's controller (player 2). For
the same reason it is not opened while Sunshine still has the phone's own
controller (Sunshine keeps it until sharing stops), and turning the phone's
controller on while this one is open shows a warning. **Controller type** in
the same group chooses what the phone's controller becomes here (Xbox 360 by
default). Technical details: [touch controls](touch/03-arquitetura.md).

### Desktops that do not accept touch (wlmaker)

wlmaker drops touch devices (`WLR_INPUT_DEVICE_TOUCH` is ignored in its input manager), while it takes Sunshine's relative and absolute mice. Reported on 2026-11-17: on Big WindowMaker (Wayland) a phone sending native touch moved nothing, and the controller did not open in **Automatic**. There, **Automatic** now means:

- with the Big WM Virtual Keyboard installed: **Controller and touch**, with the keyboard opened beside the controller and every finger taken by it (`remote-touch = mouse`); fingers on the controller press its buttons, fingers anywhere else move the pointer (big-keyboard's direct-touch mouse). With **both hidden**, the whole screen is a touchpad: dragging a finger moves the pointer from where it is, a quick tap clicks, holding half a second then dragging drags, a tap with a second finger right-clicks and two fingers scroll (big-keyboard 0.2.4; 0.2.3 moved the pointer to the finger instead, which big-keyboard keeps as *Always direct touch*). Reported on 2026-11-17: hiding the keyboard and the controller stopped the phone's mouse, because big-keyboard read the phone only while one of them was open. The `mouse` mode (big-keyboard 0.2.3) keeps reading it; an older big-keyboard refuses the value and gets `exclusive` (the previous behaviour). It is also set when the controller is not opened by itself. **Close** in Touch controls only hides the windows: while a device plays, its mouse keeps working. When the last device leaves, the mode big-keyboard last received goes back from `mouse` to `exclusive` (also after the touch mode was changed during the session), so nothing reads Sunshine's touchscreen with nobody playing;
- without it: **Mouse** — Sunshine stops offering touch, and Moonlight sends a mouse, which wlmaker accepts.

A mode the person chose is never replaced. The mode row says what Automatic means on this desktop. Tests: `tests/test_touch_controls_ui.py`.

### The screen the session streams

The on-screen keyboard, the controller and the phone's pointer go to the screen the current session captures, not always the one chosen in Share. Reported on 2026-11-17: with a *02 - Monitor* entry (DP-2) they stayed on the main screen and the finger moved the pointer there. Sunshine runs the screen helper before every session; it now records the captured screen even where kscreen-doctor is not used (wlmaker), and Touch controls read it (only a report written during the current sharing session counts), translating the kernel's name (`DP-2`) to the session's (`DisplayPort-1` on X11). Tests: `tests/test_touch_controls_ui.py`, `tests/test_stream_display.py`.

## Moonlight on a computer

Moonlight on a computer handles these keys itself; they are not sent to the game PC.

| Keys | Result |
|---|---|
| Ctrl+Alt+Shift+Q | Leave the game (it keeps running on the game PC) |
| Ctrl+Alt+Shift+Z | Release or capture the mouse and keyboard |
| Ctrl+Alt+Shift+X | Switch between full screen and a window |
| Ctrl+Alt+Shift+D | Minimize the game window |
| Ctrl+Alt+Shift+S | Show or hide the connection statistics |
| Ctrl+Alt+Shift+M | Switch the mouse between game mode and desktop mode |
| Ctrl+Alt+Shift+V | Type the text copied on this computer into the game PC |
| Ctrl+Alt+Shift+C | Show this computer's pointer (desktop mouse mode) |
| Ctrl+Alt+Shift+L | Keep the pointer inside the game window (desktop mouse mode) |
| Ctrl+Alt+Shift+N | Show or hide the game PC's pointer in the picture (Sunshine handles it) |

## Sources and limits

- Moonlight setup guide (keyboard shortcuts and touch gestures): <https://github.com/moonlight-stream/moonlight-docs/wiki/Setup-Guide>.
- Moonlight for Android: three-finger tap and Back handling in `Game.java`; the gamepad combinations and settings in its strings.
- Moonlight for iPhone/iPad: the keyboard's extra-keys bar in `StreamView.m`.
- Native touch: Moonlight for Android 12.2 keeps sending touches to the computer disabled in `Game.java`; Big Remote Play Controller is that app with it fixed ([test plan](touch/08-validacao-android.md)).
- A virtual panel of keys on the phone has to be part of the app there: Big Remote Play Controller has one and sends the keys over Moonlight's own encrypted input channel. A separate service on the game PC that types keys sent from a phone would need its own authentication and pairing, and it is not provided.
