# Big Remote Play

<p align="center">
  <img src="usr/share/icons/hicolor/scalable/apps/br.com.biglinux.remoteplay.svg" width="168" alt="Big Remote Play logo">
</p>

<p align="center">
  <b>Play your computer's games on any screen, near or far, alone or with friends.</b><br>
  One friendly Linux app for Sunshine, Moonlight, secure private networks and talking while you play.
</p>

<p align="center">
  <a href="https://github.com/ruscher/big-remote-play/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/ruscher/big-remote-play?label=release&color=e66100"></a>
  <img alt="License GPL-3.0-or-later" src="https://img.shields.io/badge/license-GPL--3.0--or--later-3da639">
  <img alt="Wayland and X11" src="https://img.shields.io/badge/session-Wayland%20%7C%20X11-1D99F3">
  <img alt="GTK 4 and libadwaita" src="https://img.shields.io/badge/GTK%204-libadwaita-4a86cf?logo=gtk&logoColor=white">
  <img alt="Python 3.11 or newer" src="https://img.shields.io/badge/Python-3.11%2B-3776ab?logo=python&logoColor=white">
  <img alt="32 languages" src="https://img.shields.io/badge/i18n-32%20languages-6f42c1">
</p>

<p align="center">
  <a href="#-install">📦 Install</a> ·
  <a href="#-try-it-in-three-steps">🚀 How to use</a> ·
  <a href="#-screenshots">📸 Screenshots</a> ·
  <a href="#-players-talk-while-you-play">💬 Players</a> ·
  <a href="#your-phone-as-a-controller-multi-touch">📱 Phone</a> ·
  <a href="#-whats-new">🆕 What's new</a> ·
  <a href="docs/user-guide.md">📖 User guide</a> ·
  <a href="docs/troubleshooting.md">🩺 Troubleshooting</a>
</p>

<p align="center">
  <img src="docs/screenshots/home.png" width="860" alt="Home: the sidebar lists Home, then Streaming with Share and Connect marked Stopped and Players, and Secure connection with Connect your devices marked Running; the page shows the logo, Your games. Any screen. Anywhere., Start with the guided setup, and two cards, Share and Connect">
</p>

## 👀 At a glance

| | |
|---|---|
| **What it does** | Shares the games of one computer and plays them on another computer, a TV or a phone, on the same network or across the internet |
| **Works with** | [Sunshine](https://github.com/LizardByte/Sunshine) on the game computer and [Moonlight](https://moonlight-stream.org/) on the other device; [Tailscale](https://tailscale.com/), [Headscale](https://headscale.net/) or [ZeroTier](https://www.zerotier.com/) between places |
| **Systems** | BigLinux, Manjaro and Arch Linux packages; Nix flake; Flatpak built from this repository |
| **Desktops** | KDE Plasma, GNOME, Big WindowMaker and others, on Wayland or X11; Game Window needs KDE Plasma, Big WindowMaker or an X11 desktop |
| **Phone** | [Big Remote Play Controller](#your-phone-as-a-controller-multi-touch) for Android 5.0 or newer; Moonlight on Android, iPhone and iPad |
| **Price and accounts** | Free software, no ads, and neither an account nor a server of its own |
| **License** | GPL-3.0-or-later |

## ✨ Why Big Remote Play?

Remote play on Linux usually means learning several unrelated tools before the first connection works. Big Remote Play keeps those tools independent but gives you one task-oriented interface for the whole journey:

| | |
|---|---|
| 🎮 **Share a game** | Share the whole desktop with [Sunshine](https://github.com/LizardByte/Sunshine), start a Steam, Lutris or custom game, or send **only one game window**. The **Game Library** finds your installed Steam, Lutris and Heroic games and offers the ones you choose in Moonlight, plus ready-made entries: **Desktop Low**, **Steam Big Picture** and **one entry per screen** ([details](docs/moonlight-entries.md)). |
| 🖥️ **Connect from anywhere** | Find the game computer and play it with [Moonlight](https://moonlight-stream.org/) on another PC, a TV or a laptop. |
| 🔒 **Play across the internet** | Put both computers on the same private network with Tailscale, Headscale or ZeroTier. No open router ports needed. On a friend's ZeroTier network, **Find computers to play on** finds the game PC without the owner's account. |
| 🕵️ **Keep your desktop private** | **Game Window** streams one game through a private screen: notifications, chats and other windows never reach the other device. |
| 🧭 **Guided from the first click** | **Start with the guided setup** asks what you want to do and where the other device is, installs what this computer needs without a terminal, then opens the right page. |
| 🔑 **Pair in seconds** | **Start sharing** is one large button, and **Pair a new device** keeps the PIN field in view. When Moonlight asks to pair, the request opens by itself: type the four digits and choose **Approve**. The first time, Sunshine's administrator password is created for you and kept in the system keyring. |
| 👥 **Play together** | Several devices can play on the same computer at once, each with its own controller: invite friends to a local multiplayer game from wherever they are. |
| 🖱️ **The pointer you can see** | When the screen capture leaves the mouse pointer out (KMS on KDE and GNOME Wayland), Share notices it in Sunshine's log and offers the capture that draws it. |
| 📺 **Every screen in its place** | Choose which monitor of the game PC is shared and on which screen of this computer the game opens. |
| 💬 **Talk while you play** | **Players** has messages, voice and video calls and screen sharing for up to four people, directly between your devices and encrypted, with or without a game running ([how it works](#-players-talk-while-you-play)). |
| 📱 **Play from a phone** | Touch, keyboard and controller instructions for Moonlight on Android and iPhone/iPad, with a QR code to read them on the phone. **Touch controls** puts an on-screen controller on the shared screen that takes several fingers at once, with the **Big Remote Play Controller** app on the phone ([how to install](#your-phone-as-a-controller-multi-touch)). |
| 🩺 **Help when something fails** | **Support** checks this computer without changing anything and explains common problems. If a stream drops because the network cannot carry it, Connect says so and offers **Lower quality and connect again**. |
| 🕹️ **Controllers too** | Keyboard, mouse and controllers of the other device reach the game through Sunshine. While someone plays, **Share** says which controller arrived, or why none did. |
| 🔊 **Sound that just works** | Game audio is sent; the microphone and voice calls only when you turn them on. Everything returns to normal when sharing stops. |
| 🛡️ **Respects what you have** | Existing Sunshine libraries, paired devices, Moonlight identity and VPN profiles are preserved, never overwritten. |
| ♿ **Made for everyone** | Adaptive GTK 4/libadwaita interface for keyboard, touch, compact windows, high contrast, large text, RTL and CJK, in 32 languages. |

There is no proprietary game catalog and no requirement that the game came from a particular store. The game runs on your own computer; Big Remote Play coordinates the free-software components around it.

## 📸 Screenshots

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/connect.png" alt="Connect: Choose a computer with six computer cards in two columns, some on the local network and some over Tailscale, each saying where it is; an offline computer has a neutral icon; below, Talk with the other person; the sidebar lists Services with Moonlight Ready and Tailscale Connected"><br><sub><b>Connect</b>: each computer is a card that says where it is and what it is ready for.</sub></td>
    <td width="50%"><img src="docs/screenshots/share.png" alt="Share before sharing: Share from this PC, Stopped, What to share with the source Full Desktop, a Start sharing button, then Pair a new device with a four-digit PIN field and Approve, and Image and capture"><br><sub><b>Share</b>: the state in words, one main button and the PIN field always in view.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/players.png" alt="Players: Invite someone above three people, Ana, Leo and Bia, all online; the conversation with Ana with messages on both sides, the call and camera buttons, and the field to write"><br><sub><b>Players</b>: write to the people you play with, with or without a game.</sub></td>
    <td><img src="docs/screenshots/players-call.png" alt="A call with three people: Ana is speaking, Leo is showing a racing game, buttons Stop watching and Enlarge, then Mute, Turn camera on, Show my screen and Leave call; the conversation stays below"><br><sub><b>A call</b>: voices, cameras and one shown window or screen, with the conversation still in view.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/private-network.png" alt="Connect your devices: Tailscale and ZeroTier connected with their networks, this computer's address and devices, Headscale off, and Advanced links below"><br><sub><b>Connect your devices</b>: each method with a real switch, its address and its devices.</sub></td>
    <td><img src="docs/screenshots/support.png" alt="Support: Check this computer lists sharing, Moonlight, the desktop session, remote input, mouse pointer, keyring, firewall and video encoding, each with OK, Info or Check; Common problems below"><br><sub><b>Support</b>: read-only checks in plain words. Select any item for what is happening and what to do.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/preferences.png" alt="Share Preferences: How this computer shares, Picture and performance with Image and capture and Game Library, then Sound with the output, play sound on this computer, send only the game's sound, Microphone and Voice calls"><br><sub><b>Preferences</b>: grouped by purpose; most people keep the automatic choices.</sub></td>
    <td><img src="docs/screenshots/connect-pt-BR.png" alt="Connect in Brazilian Portuguese: Escolha um computador, with the sidebar headings Transmissão, Conexão segura and Serviços"><br><sub><b>32 languages</b>: here in Brazilian Portuguese.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/home-light.png" alt="Home in the Light appearance"><br><sub><b>Light</b>: Automatic follows the system; Light and Dark can be forced.</sub></td>
    <td><img src="docs/screenshots/home-gamer.png" alt="Home in the Gamer appearance: violet and cyan tones over the same layout, with a highlighted header panel"><br><sub><b>Gamer appearance</b>: a dark, colorful preset over the same layout.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/pairing.png" alt="New connection request dialog over Share: Living room PC wants to connect, a PIN field, the time left, and Approve, Reject and Not now"><br><sub><b>New connection request</b>: opens by itself when a device asks to pair.</sub></td>
    <td><img src="docs/screenshots/stream-lost.png" alt="The connection to the game PC was lost: the network could not carry 12 Mbps, the delay reached 372 ms; buttons Lower quality and connect again, and Close"><br><sub><b>A dropped stream, explained</b>: and one button to try again at a rate the network carries.</sub></td>
  </tr>
</table>

<sub>Screenshots use simulated games, people, devices and addresses.</sub>

## 🚀 Try it in three steps

### 1. 🎮 On the computer running the game

Open **Share**, choose what to share and press **Start sharing**. Under **What to share**, **Game Window** sends only the game you pick; **Full Desktop** sends the whole screen. The first time, Big Remote Play creates Sunshine's administrator password for you and keeps it in the system keyring.

### 2. 🖥️ On the computer that will play

Open **Connect** and choose the game computer. The first time, Moonlight shows a four-digit PIN, and the sharing computer opens **New connection request** by itself: type the PIN there and choose **Approve**. You can also type it any time under **Pair a new device**.

### 3. 🌍 When the computers are in different places

Open **Connect your devices**. Choose **Tailscale** (recommended), **ZeroTier** or **Headscale**: each opens its own page with one button for the next step (**Install and continue**, **Set up**, **Sign in**, **Start**), its devices with **Copy IP**, and **Add device**.

> [!TIP]
> Not sure where to start? **Start with the guided setup** on Home asks two questions, prepares this computer and takes you there.

> [!NOTE]
> **The PIN and the search code are different.** The PIN authorizes a device. A search code only helps find a Big Remote Play computer on a network that permits discovery.

### And then

| You want to | Do this |
|---|---|
| 👥 **Play with friends** | Each friend repeats step 2 on their own computer. Several devices can play at once, each with its own controller. |
| 💬 **Talk with them** | Open **Players**, choose **Turn on** and **Invite someone** ([Players](#-players-talk-while-you-play)). |
| 🪟 **Hide your desktop** | Choose **Game Window** in **What to share** ([Game Window](#-game-window-share-the-game-not-your-desktop)). |
| 📚 **Offer your games** | Open **Share → Preferences → Game Library** and pick them from Steam, Lutris and Heroic. |
| 📱 **Play on the phone** | Turn on **Touch controls** ([phone as a controller](#your-phone-as-a-controller-multi-touch)). |
| 🩺 **Fix something** | Open **Share → Support**, or read [troubleshooting](docs/troubleshooting.md). |

The full walkthrough, with audio, image quality, direct public access and safety limits, is in the [user guide](docs/user-guide.md).

## 📦 Install

### 🐧 BigLinux and Manjaro

Big Remote Play is in the BigLinux repositories. The package installs the application, launcher, icons, translations and desktop integration together:

```bash
sudo pacman -Syu big-remote-play
```

The repository can hold an older version than the one described here; **About** in the app shows yours. For the newest, download `big-remote-play-…-any.pkg.tar` and its `.sha256` from the [latest release](https://github.com/ruscher/big-remote-play/releases/latest), then, in the download folder:

```bash
sha256sum -c big-remote-play-*-any.pkg.tar.sha256
sudo pacman -U ./big-remote-play-*-any.pkg.tar
```

Then open the task you want: anything missing is listed in the app with **Install what's needed**, which installs it through Pamac or PolicyKit (your password is asked in the system's own window). It never installs software without that button. To install by hand instead:

```bash
sudo pacman -S --needed sunshine        # on the computer that shares games
sudo pacman -S --needed moonlight-qt    # on the computer that plays
```

Moonlight installed as a Flatpak (`com.moonlight_stream.Moonlight`) also works.

### 🏔 Arch Linux

Every dependency of the package is in Arch's own repositories; no extra repository has to be added. Moonlight, Tailscale, ZeroTier, Headscale and Caddy are in `extra`. Sunshine is not in the Arch repositories: on the computer that shares games, install it from the AUR or from Sunshine's own package first. **Install what's needed** says so instead of failing.

### 🔨 Build the package from source

`makepkg` run inside a checkout packages that checkout. Always build from an up-to-date checkout: an old clone carries an old recipe (one that copied only `usr/` installs a launcher without the application, which now says so in a window).

```bash
git clone https://github.com/ruscher/big-remote-play.git
cd big-remote-play/pkgbuild
makepkg -si
```

Set `BIGREMOTEPLAY_FROM_GIT=1` to build `ruscher/main` instead of the local checkout. The package version is dated automatically at build time (`YY.MM.DD`).

### 📦 Flatpak

There is no ready bundle to download; the repository has the manifest and the [development guide](docs/development.md) has the two commands that build and install it. It uses the Sunshine, Moonlight and network clients installed on your computer.

### ❄ Nix

```bash
nix run github:biglinux/big-remote-play
```

The flake dates each build from its commit (`YY.MM.DD`), like the native package. It includes the GStreamer plugins that calls and Game Window use. The PolicyKit helpers and their `/usr` paths are not installed by Nix: on NixOS the actions that need administrator rights (firewall rules, a Headscale server, host input priority) are unavailable.

### 🧑‍💻 Run from a checkout

With the GTK requirements installed from your distribution:

```bash
PYTHONPATH=src python3 -m big_remote_play
```

For an isolated editable environment that still uses the distribution's GI bindings:

```bash
uv venv --python /usr/bin/python3 --system-site-packages ../brp-dev-venv
uv pip install --python ../brp-dev-venv/bin/python --no-deps -e .
PYTHONPATH=src ../brp-dev-venv/bin/python -m big_remote_play
```

The Python wheel alone is not a complete desktop installation: icons, styles, translations and helpers live under `usr/share/`. See the [development guide](docs/development.md).

### 🧩 Requirements

The BigLinux, Manjaro and Arch package brings everything in **Required** and **Players**. The other rows are optional: install what you use, or let **Install what's needed** do it.

| | Packages (Arch/BigLinux names) |
|---|---|
| **Required** | `python` ≥ 3.11, `gtk4` ≥ 4.17, `libadwaita` ≥ 1.7, `glib2`, `gdk-pixbuf2`, `pango`, `python-gobject`, `python-cairo`, `bash`, `libsecret`, `avahi`, `curl`, `iproute2`, `iputils`, `jq`, `polkit`, `procps-ng`, `systemd`, `util-linux`, `hicolor-icon-theme` |
| **Share** | `sunshine`; for the Game Library, the launchers whose games you offer: `steam`, `lutris`, Heroic Games Launcher (native or Flatpak); `miniupnpc` to open the game ports on the router (play over the internet without a VPN) |
| **Connect** | `moonlight-qt` (or the Moonlight Flatpak with `flatpak`) |
| **Players** | `openssl`; for calls `gstreamer`, `gst-plugins-base`, `gst-plugins-base-libs`, `gst-plugins-good`, `gst-plugins-bad`, `gst-plugins-bad-libs`, `gst-plugin-gtk4`, `gst-plugin-pipewire` and `libnice`; to show a window or screen on Wayland, `xdg-desktop-portal` with the portal of your desktop (`xdg-desktop-portal-kde`, `-gnome` or `-wlr`) |
| **Game Window** | Sunshine ≥ 2026.516; KDE Plasma (`kwin`, `xdg-desktop-portal-kde`) on Wayland, Big WindowMaker (X11 or Wayland) or another X11 desktop; `kwin` (private screen); `libx11` on X11 and Big WindowMaker; the GStreamer packages above |
| **Touch controls** | `big-keyboard` ≥ 0.1.0-2 (remote touch; ≥ 0.2.4 for the phone's touchpad-style mouse on Big WindowMaker with the keyboard and controller hidden) and Sunshine ≥ 2026.914 on the game PC (pre-releases from 2026.1113 on place the touch right with black bars); the Big Remote Play Controller app on the phone ([install](#your-phone-as-a-controller-multi-touch)) |
| **Connect your devices** | one of `tailscale` or `zerotier-one`; to host your own Headscale server on this computer, `headscale` and `caddy` (`miniupnpc` reads the router's public address) |
| **Optional** | a Secret Service provider (GNOME Keyring or KWallet) for saved passwords, `libpulse`, `pipewire` and `pipewire-pulse` for sound, `libkscreen` (screen mode and HDR for the connecting device), `pciutils` (graphics detection), `xorg-xrandr` (monitors and the main screen on X11), `flatpak` (Moonlight, VPN clients, Steam, Lutris or Heroic installed as Flatpaks), `xdg-utils` (start Heroic games when only its link handler exists), `ufw` or `firewalld`, whose rules it checks and opens when you ask, `gettext` (translated messages in the administrator helpers), `pamac-cli` (installs components through Pamac when it is present). |

## 💬 Players: talk while you play

Open **Players** to write, call and show a window or a screen to the people you play with, with or without a game running.

| | |
|---|---|
| ✍️ **Write** | Conversations with one person or a group. A message written while the other device is off is delivered when it comes back. |
| 📞 **Call** | Voice or camera, up to four people, **Push to talk**, and the microphone and speaker of your choice. |
| 🪟 **Show** | One window or a whole screen, with a preview first and a list of who may watch. It stops when the window closes. |
| 🔒 **Private** | No server and no account: the devices talk to each other over your local or private network, encrypted. Nobody gets control of your computer. |

<p align="center">
  <img src="docs/screenshots/players-invite.png" width="640" alt="Invite someone: a QR code, Copy invitation, the note that both people see the same six digits before anything is accepted, and Cancel this invitation">
  <br><sub>One invitation for one person, by QR code or as text.</sub>
</p>

1. Choose **Turn on**, then **Invite someone**. Send the invitation, or let the other device read its QR code.
2. The other person opens **Players → Use an invitation**. Both screens show the same six digits; accept when they match.
3. Write, choose **Call**, and in the call **Show my screen**.

If the page says that the firewall blocks other players, choose **Allow in firewall**. For people in other places, first put both devices on the same private network in **Connect your devices**.

> [!IMPORTANT]
> Players needs this version of Big Remote Play on each computer. On an Android phone it comes with [Big Remote Play Controller](#players-on-the-phone) 12.2-brpc4 or newer.

How to use it, step by step: [user guide](docs/user-guide.md#talk-with-the-people-you-play-with). How it works and what was tested: [docs/comunicacao](docs/comunicacao/00-plano.md) (Portuguese).

<a id="players-on-the-phone-test-version"></a>
<a id="players-on-the-phone"></a>

### 📱 Players on the phone

Big Remote Play Controller 12.2-brpc4 has Players, the on-screen controller and the stream menu in one app: [download it](#1-download-the-app) and [install it on the phone](#2-install-it-on-the-phone). Open the app, tap the two people at the top and choose **Turn on**. Then [add someone](docs/user-guide.md#add-someone) as on the computer.

- **Players needs Android 8 or newer**; the rest works from Android 5.
- **You have 12.2-brpc3 or older**: install the new version over it. Pairing and settings are kept.
- **You tried the test version**: it is a separate app with the same name and icon, and the final one does not update it. Uninstall it, before you turn on **USB debugging** or **Wireless debugging**: with one of them on, a computer you allowed can read what the test version keeps. Its conversations and pairing go with it.

## 🪟 Game Window: share the game, not your desktop

Sunshine can only capture whole screens, so Game Window gives it a private one. A headless KWin screen holds nothing but a mirror of the chosen game; the desktop, panels, notifications and every window placed over the game simply do not exist there. If the game closes or crashes, its picture stops at once, never falling back to the desktop, and sharing waits for the game: it opens again by itself when a device connects, so the other person can keep playing.

```mermaid
flowchart LR
    G["Game window"] -->|"ScreenCast portal · KWin<br/>PipeWire DMA-BUF"| M["Mirror<br/>(GStreamer)"]
    M --> P["Private screen<br/>headless kwin_wayland"]
    P -->|"capture = kwin"| S["Sunshine<br/>hardware encoder"]
    S --> C["Moonlight"]
```

On X11 and Big WindowMaker the mirror reads the game window directly (`ximagesrc`); without a compositor, Big Remote Play redirects only that window off-screen so it is never covered.

Games are listed by name from their process tree (Steam, Proton, Wine, Lutris, Heroic, Gamescope and native games), and the private screen runs at 240 Hz so the game picture is not held back. Design, safety rules, measurements and limits: [Game Window](docs/game-window.md).

<a id="your-phone-as-a-controller-multi-touch"></a>

## 📱 Your phone as a controller (multi-touch)

**Touch controls** draws an on-screen controller on the shared screen of the game computer. You see it in the picture on your phone and press it with your fingers: a direction and **A** together, both sticks, triggers, up to five fingers at the same time. The game sees an ordinary controller, never a mouse.

<p align="center">
  <img src="docs/screenshots/touch-controls.png" width="520" alt="Touch controls sheet: What touch does set to On-screen controller, Open when a device starts playing turned on, the buttons Open, Close, Edit layout and Release all buttons, and Compatibility saying Ready to play, Touch from the phone turned on, the phone's touch present on this computer and Big WM Virtual Keyboard found">
  <br><sub><b>Share → Preferences → Mouse, keyboard and controllers → Touch controls</b>, with simulated checks.</sub>
</p>

The official Moonlight for Android turns every finger into the mouse, so it cannot press two buttons at once. The phone needs **Big Remote Play Controller**: a build of Moonlight for Android 12.2 that sends every finger to the computer as its own touch. It is unofficial, has its own name and application ID (`io.github.bigremoteplay.controller`) and installs **next to** the official Moonlight without changing it. Its pairing and settings are separate.

### What you need

| Where | What |
|---|---|
| Phone or tablet | Android 5.0 or newer, with **Big Remote Play Controller** |
| Game computer | Big Remote Play, **Big WM Virtual Keyboard** with remote touch (`big-keyboard` 0.1.0-2 or newer) and Sunshine |
| Sunshine | 2026.914 or newer. The current stable version, 2026.914, puts the touch above the finger when the picture has black bars, worst at the bottom of the screen. The fix (LizardByte/Sunshine@4062cb7) is in the [pre-releases](https://github.com/LizardByte/Sunshine/releases) from 2026.1113 on |

`big-keyboard` with remote touch is in the signed [Big WindowMaker repository](https://github.com/big-windowmaker/repo) (`big-wm`), not in the BigLinux ones. Big Remote Play says **Update Big WM Virtual Keyboard: this version cannot read touch from the phone** when the installed one is older.

### 1. Download the app

**[Download Big Remote Play Controller 12.2-brpc4 (APK)](https://github.com/ruscher/moonlight-android-touch/releases/download/controller-v12.2-brpc4/big-remote-play-controller-12.2-brpc4.apk)** · [release page](https://github.com/ruscher/moonlight-android-touch/releases/tag/controller-v12.2-brpc4) · [source code](https://github.com/ruscher/moonlight-android-touch/tree/brp/native-touch) (GPL-3.0)

Before installing, you can check the file:

| | |
|---|---|
| SHA-256 of the APK | `4088cccf76d98d49188c2f4446803455c003090982efce47b3e93a7dd0d3a1db` |
| Signing certificate (SHA-256) | `A2:8A:FA:C5:45:EC:5A:E3:5E:CC:87:F2:8E:BD:0A:69:90:F2:2F:C3:4B:3D:41:80:AD:3D:07:26:6C:71:C9:26` |

```bash
sha256sum big-remote-play-controller-12.2-brpc4.apk
apksigner verify --print-certs big-remote-play-controller-12.2-brpc4.apk   # from the Android SDK build-tools
```

### 2. Install it on the phone

**From the phone**

1. Open the download link above in the phone's browser and download the APK.
2. Open the downloaded file. Android asks to allow installing apps from this source (the browser or the file manager): allow it **only for that app**.
3. Tap **Install**, then **Open**.
4. Back in Android's settings, turn that permission off again.

**From a computer, with a USB cable**

1. On the phone: **Settings → About phone**, tap **Build number** seven times, then turn on **Developer options → USB debugging** (on Xiaomi phones also **Install via USB**).
2. Connect the cable, accept the computer's key on the phone, then on the computer:

```bash
sudo pacman -S --needed android-tools
adb devices
adb install big-remote-play-controller-12.2-brpc4.apk
```

To update, install the new APK over the old one (`adb install -r …`): pairing and settings are kept. 12.2-brpc4 is signed with the same key as 12.2-brpc2 and 12.2-brpc3, so it installs over them.

### 3. Turn it on

1. **Game computer**: open **Share → Preferences → Mouse, keyboard and controllers → Touch controls** and set **What touch does** to **On-screen controller**. Keep **Open when a device starts playing** on, then press **Start sharing** with **Full Desktop**.
2. **Phone**: open **Big Remote Play Controller**, choose the game computer and pair with the PIN, like in Moonlight.
3. In the app's **Settings**, **Send touch to the computer (multi-touch)** is already on. Leave the app's own on-screen controller off (**Controller** page of the stream menu), or the game sees two controllers.
4. Open **Desktop**. The controller appears on the shared screen when the phone starts playing, and closes when the last device leaves. **Edit layout** moves and resizes the buttons from the phone.

With **Game Window** the phone sees only the game, not this controller, so it does not open by itself: turn on the app's own controller instead.

Sunshine keeps the phone's own controller until sharing stops. After using it, Big Remote Play does not open this one by itself, and says so when both are on; stop and start sharing to switch back.

**Compatibility** in the same sheet says what is ready and what is missing, in words. **Release all buttons** lets go of anything still pressed after a network drop.

### The stream menu (Stream Control Center)

While streaming, pull the small bar at the top of the phone's screen down, or press **Back**, to open the app's own menu. Back no longer drops the stream: **Disconnect** is in the menu. Opening it first lets go of every finger, button and key on the computer.

<p align="center">
  <img src="docs/screenshots/android-control-center.png" width="520" alt="Big Remote Play Controller's stream menu on a phone: the computer and the screen being streamed, connection Excellent at 8 ms, the pages Quick, Keyboard, Controller, Screen, Video and Session, and quick actions Keyboard, On-screen controller, Statistics, Switch screen, Lower quality and reconnect and Disconnect">
  <img src="docs/screenshots/android-controller-layouts.png" width="520" alt="The Controller page: layouts Pad, Shooter, Racing and Fighting drawn as small previews, and Moonlight's original layout">
  <br><sub>The stream menu on a phone (Portuguese), streaming <b>01 - Monitor</b>. The computer's desktop around it is blurred.</sub>
</p>

| Page | What it does |
|---|---|
| **Quick** | Connection quality in words and real numbers: latency, frame rate, codec, decoding time, frames lost. Keyboard, controller, statistics on screen, switch screen, lower quality and reconnect, disconnect. |
| **Keyboard** | Opens the phone's keyboard with a bar of the keys it lacks: Esc, Tab, Ctrl, Alt, Shift, Win (tap to lock or hold), arrows, Home/End, Page Up/Down, Insert, Delete, Print Screen, F1–F24. Shortcuts (Ctrl+C, Alt+Tab, Alt+F4, Ctrl+Alt+Del, Win+D…) and **type the text copied on the phone**. |
| **Controller** | The controller drawn on the phone: show or hide it, layouts **Pad**, **Shooter**, **Racing**, **Fighting** or Moonlight's original, edit and reset the layout, opacity. |
| **Screen** | Switch to another screen of the computer (its **01 - Monitor**, **02 - Monitor**… entries), **Desktop Low** or **Steam Big Picture**; fit or stretch the picture. Shown only when the computer offers them. |
| **Video** | Bitrate (presets and slider), resolution, frame rate and the codecs this phone decodes. Sunshine fixes these when a stream starts, so the page says **Requires reconnecting** and applies them with **Apply and reconnect**. |
| **Session** | Reconnect, disconnect, close the game on the computer, Ctrl+Alt+Del, picture-in-picture, statistics on screen. |

When the connection drops, the app shows what it last measured and offers **Reconnect** and **Lower quality and reconnect**. Everything goes through the paired Sunshine connection; with a plain Sunshine computer the Big Remote Play extras simply do not appear. Details: [Big Remote Play Controller docs](https://github.com/ruscher/moonlight-android-touch/tree/brp/native-touch/docs/big-remote-play-controller).

### Resolution and black bars

The picture fills the phone without bars when the stream has the phone's shape and the shared monitor has a similar one. If the phone cannot decode the chosen resolution (many phones stop at 1920 pixels wide), the app now streams at the largest size with the same shape the phone accepts and says so, instead of failing with **error -5**. A monitor wider than the phone (for example 21:9) still leaves thin bars at the top and bottom, drawn by the computer.

Technical details, the test plan and measured results: [touch controls](docs/touch/03-arquitetura.md) and [phone controls](docs/mobile-controls.md#a-controller-drawn-by-the-game-pc-touch-controls).

## 🔧 Technologies

| Area | What Big Remote Play uses |
|---|---|
| Language and UI | Python 3.11+, [GTK 4](https://gtk.org/), [libadwaita](https://gnome.pages.gitlab.gnome.org/libadwaita/), [PyGObject](https://pygobject.gnome.org/) |
| Streaming | [Sunshine](https://github.com/LizardByte/Sunshine) server (NVENC, VAAPI, Vulkan and software encoders) and [Moonlight Qt](https://github.com/moonlight-stream/moonlight-qt) client, configured through their native files and APIs |
| Game Window | [xdg-desktop-portal](https://flatpak.github.io/xdg-desktop-portal/) ScreenCast, [KWin](https://invent.kde.org/plasma/kwin) scripting and a headless `kwin_wayland`, [PipeWire](https://pipewire.org/) DMA-BUF, [GStreamer](https://gstreamer.freedesktop.org/); EWMH through `libX11` on X11 |
| Screen and colors | `kscreen-doctor` for HDR-to-SDR and per-session resolution, restored after every session |
| Audio | PipeWire/PulseAudio through `pactl` and `pw-link`: automatic output capture, voice calls kept out and the microphone left out unless you choose otherwise, PipeWire port links ("bridges") made by the app, which removes only what it created |
| Players | Mutual TLS with a key per device for invitations and messages; WebRTC (GStreamer `webrtcbin`, Opus and VP8) for voice, camera and screen, directly between the devices |
| Networks | mDNS discovery with [Avahi](https://avahi.org/); [Tailscale](https://tailscale.com/), [Headscale](https://headscale.net/) and [ZeroTier](https://www.zerotier.com/) clients and APIs; a bounded, on-demand search of ZeroTier networks for Sunshine |
| Touch controls | Sunshine's native touch (`native_pen_touch`) and its virtual touchscreen, read by the [Big WM Virtual Keyboard](https://github.com/big-windowmaker/big-keyboard) on-screen controller through evdev and turned into a `uinput` gamepad; the [Big Remote Play Controller](https://github.com/ruscher/moonlight-android-touch/tree/brp/native-touch) Android app (Moonlight 12.2) sends every finger |
| Games | Steam (`libraryfolders.vdf`, `appmanifest_*.acf`), Lutris (`pga.db`) and Heroic (Legendary, GOG, Nile) libraries, read-only |
| Security | Secret Service keyring (`libsecret`) for passwords and tokens, narrowly scoped PolicyKit helpers, ufw/firewalld checks, owner-only atomic writes |
| Internationalization | gettext, 32 translated catalogs (distinct `pt`/`pt_BR` and `zh_CN`/`zh_TW`) |
| Packaging | PEP 517 build on `uv_build`, private `/usr/lib/big-remote-play` layout that survives Python upgrades, PKGBUILD and Nix flake, reproducible `YY.MM.DD` versions |
| Quality | pytest (over 3,500 tests, GTK task flows included), ruff, pyright, catalog and metadata validators |

How the pieces fit together is described in [architecture](docs/architecture.md) and the [host and network policy](docs/host-network-policy.md).

## 🆕 What's new

### Version 26.12.31

Your camera in a **Players** call is really your camera.

- 📷 **Virtual cameras work**: BigCam and other virtual cameras made with v4l2loopback can be used in a call. A screen being shared is never taken for a camera; before, the others could receive it, distorted, as your camera.
- 🩹 **Safer repair**: an installation without icons is repaired with one line, without removing the program first ([how to repair it](docs/troubleshooting.md#no-icon-in-the-application-menu-and-the-program-opens-without-icons)).

<details>
<summary><b>Earlier versions</b></summary>

#### Version 26.12.30

**Players** is now also on Android phones, and its invitations follow you when you change network.

- 📱 **Players on the phone**: [Big Remote Play Controller 12.2-brpc4](#players-on-the-phone) has messages, calls and screen sharing with the people you invite, on computers and on other phones.
- 🌐 **Invitations that reach you**: after you join or change a Tailscale, Headscale or ZeroTier network, the next invitation carries the new address; before, it could still carry the old one. An invitation made before the change does not follow you: make a new one.
- 🧩 **Icons and menu entry**: a package built from a clone that only its owner can read (`umask 077`) opened without icons and was missing from the application menu ([how to repair it](docs/troubleshooting.md#no-icon-in-the-application-menu-and-the-program-opens-without-icons)).
- ⌨️ **Keep typing**: after the emoji panel, **Send** or a button of the call, what you type goes to the message again. Before, it was lost until you clicked the field.
- 🪟 **Requests always appear**: on desktops that turn dialogs into windows, such as Big WindowMaker, a pairing request approved with Enter, or rejected on the **Share** page, kept the next one from being shown, and closing a window twice could end the program.
- 🩺 **Crashes leave a trace**: most crashes now leave in the system journal the place where they happened, so a report can be acted on ([how to read it](docs/troubleshooting.md#the-program-closed-by-itself)).

#### Version 26.12.29

**Players** is new: talk with the people you play with, without leaving Big Remote Play.

- 💬 **Messages**: conversations with one person or a group. What you write to a device that is off is delivered when it comes back.
- 📞 **Voice and video calls**: up to four people, with **Push to talk**, the microphone and speaker you choose, and **Only listen** for who prefers to.
- 🪟 **Show a window or a screen**: look first at what the others would see, choose who may watch, and stop at any time.
- 🔒 **Between your devices only**: an invitation works once, both sides compare six digits, and everything goes encrypted over your local or private network. No server, no account, no control of the computer.
- 🔕 **Quiet while you play**: messages arrive in silence during a game, unless you choose otherwise.
- 🧱 **Firewall**: when it blocks other players the page says so, and **Allow in firewall** opens only what Players needs.
- 📦 **Package**: it now brings everything the calls need and names every optional program.
- 🛠️ **Fixed in the second build**: an invitation to a group that you turned down while its owner was away no longer comes back, and a message that finds the queue full says why, each time you try.

#### Version 26.12.27

The Flatpak now works with the programs installed on your computer. Nothing changes in the BigLinux and Manjaro package.

- **Installed means installed**: Sunshine, Moonlight, Tailscale and ZeroTier are shown as installed only when the computer really has them.
- **Sunshine is seen and stopped**: after you close and reopen the app, it still shows that Sunshine is running and can stop it.
- **Your games reach the other device**: the app finds the games installed with Steam, Lutris and Heroic, and the ones you add go to the library Sunshine shows. It also edits the settings Moonlight really uses. Before, both went to a separate folder: add again the games you had added in the Flatpak. Games in an unusual folder need [one more permission](docs/game-library-detection.md#in-the-flatpak).
- **Moonlight closes when you disconnect**: also when it is installed as a Flatpak, and only the one the app opened.
- **Sound without `pactl`**: sharing sound no longer needs that program on the computer.
- **A supported base**: the bundle uses the GNOME 50 runtime, because GNOME 49 no longer receives fixes.

Thanks to [chmodmasx](https://github.com/chmodmasx), who reported these problems and sent the first corrections.

#### Version 26.12.26

What the app says about sharing, devices and networks is now what really happened.

- **Turn "Start with the session" on again**: if Sunshine already started with your session, select **Start with the session** once more in Sunshine's card in the sidebar. Sunshine then starts with the settings and paired devices you see in **Share**; before, it started with a separate configuration.
- **Sunshine's certificate is checked**: the app sends Sunshine's password only to the Sunshine it knows. When the certificate changes and your own files cannot confirm it, **Needs attention** says so and offers **Trust the new certificate** ([when to trust it](docs/troubleshooting.md#share-says-sunshines-certificate-changed)).
- **Disconnect tells what it does**: in **Support**, **Disconnect** ends the game through Sunshine, without the administrator password. Sunshine ends it for everyone who is playing, so the app asks first.
- **Router ports are closed when sharing stops**: also the ones the router refuses to list. When the router or the firewall cannot confirm the result, the app says that instead of reporting success.
- **Your screen comes back**: on KDE Plasma, the app checks after a stream that the screen returned to its own mode, tries again when it did not, and never gives a new monitor the mode of the one it replaced.
- **Private networks answer clearly**: a failed join or sign-in is never shown as connected, a new key or token replaces the saved one only after it works, and the Headscale setup refuses a server behind Cloudflare's proxy, where Tailscale cannot connect.
- **Backups follow your links**: when `config.json`, `sunshine.conf`, `apps.json`, `Moonlight.conf` or Moonlight's folder is a link, its settings are saved and restored in their real place ([details](docs/backup-restore.md)).
- **Easier with the keyboard, large text and narrow windows**: the focus stays where you were after an action, and buttons, help topics and messages are shown whole.
- **Flatpak reaches the computer's own programs**: graphics card, screens, sound and router checks now run on the computer instead of failing inside the sandbox.
- **Advanced options that work with the current Sunshine**: the switch that randomizes the DualSense controller's MAC address and the slowest Intel QuickSync preset had no effect, and some number fields accepted values Sunshine ignores. What you had chosen for the switch and the preset takes effect the next time you start sharing.
- **A closed password window is a cancellation**: with Pamac 12, closing it while installing a component says the installation was cancelled, not that it failed.

#### Version 26.12.25

Your passwords, settings and backups are safer, and the app tells you when something could not be saved.

- **Backups never carry a password**: Sunshine's password and the private-network tokens stay out of every backup, also on a computer without a system keyring. A restore never removes or replaces the ones saved on this computer ([details](docs/backup-restore.md)).
- **Restore only your own backups**: the restore dialog now says that a backup from someone else can run programs on this computer. Damaged files, and files made to unpack without end, are refused.
- **A file that could not be read is never written over**: this covers the settings, account names, device names and previous networks. A changed setting then lasts until you close the app; a new name or network is not saved. A damaged settings file is kept beside the new one.
- **You are told when settings cannot be saved**: a full disk or a folder without permission now shows a message. Before, the change was lost without a word when the app closed.
- **The right password is kept**: a password kept in a private file, because there was no keyring, moves into the keyring once one exists. If the keyring holds a different Sunshine password, the one Sunshine accepts is kept.
- **Clear Everything is all or nothing with a locked keyring**: when the keyring is locked or refuses, it stops before removing any file.
- **Restoring closes the app when it finishes**: the pages can no longer write the old settings over the restored ones.
- **Your folders stay as you left them**: saving keeps the permissions of folders that are not the app's own, such as Moonlight's, and keeps files that are links to another place.

#### Version 26.12.01

Game Window on more desktops and a game that opens again by itself, a smooth picture from small game PCs, and the phone's stream menu.

- **A smooth picture from a game PC that encodes on its processor**: when the game PC's Sunshine offers only H.264, as on small ARM boards, **Connect** asks for at most **1280x720, 60 FPS and 8 Mbps** and says so. The picture keeps your screen's shape, settings already lower are kept, and computers with a graphics card are not affected. Asking such a board for a 3440x1440 monitor gave under 10 FPS; at 720p it streams at about 30 to 60 FPS.
- **A closed game no longer ends Game Window**: quitting the shared game (or a crash) used to stop sharing, so the other device could not connect again. Now the picture stays black, sharing goes on and Share says **The game was closed**. When the device connects again, or is still connected, the same game opens and is shared again by itself; **Open the game again** does it by hand ([details](docs/game-window.md#when-the-game-is-closed)).
- **Game Window on Big WindowMaker**: **Share → Source → Game Window** now works on Big WindowMaker, on X11 and on Wayland (through Xwayland), and on X11 desktops without a compositor: Big Remote Play keeps the game's picture off-screen by itself, so nothing else is needed ([details](docs/game-window.md)).
- **Game Window with KWin 6.8 on hybrid graphics**: on a computer with two graphics adapters the private game screen and Sunshine now use the same one (the adapter driving the monitors), so the stream has a picture again instead of only sound ([details](docs/game-window.md)).
- **Controller type**: **Share → Preferences → Mouse, keyboard and controllers → Controller type** chooses what the other device's own controller is on this computer. **Xbox 360** is the default because it works with the most games; with the newer Xbox Series pad some games, such as Double Dragon Gaiden under Proton, read only the Guide button ([troubleshooting](docs/troubleshooting.md)).
- **One controller at a time**: with **Game Window**, or while Sunshine still has the phone's own controller, the on-screen controller is not opened by itself, and Big Remote Play says so when the phone's controller is turned on while the on-screen one is open; the game would see two controllers and follow only one.
- **Pending items you can see, with the fix next to them**: while **Share → Support → Check this computer** has an item marked **Check** or **Problem**, a yellow exclamation and the number of pending items appear on the **Support** tab, and a yellow exclamation appears next to **Share** in the sidebar. Every item opens what is happening and what to do, step by step, with its fix button. Without a system keyring, Sunshine's password kept in the owner-only file is no longer reported as a problem, and **Install** now appears when Sunshine is missing ([details](docs/user-guide.md)).
- **Headscale starts again after Stop**: **Start** reconnects this computer to your Headscale server again; Tailscale 1.102 repeats the command's own `--timeout` in the settings it asks for, and that suggestion used to be refused, so Start said **Headscale could not be started**.
- **The stream menu on the phone**: Big Remote Play Controller **12.2-brpc3** adds the Big Remote Play look and a stream menu: extra keys (Ctrl, Alt, Esc, F1–F24), controller layouts for shooters, racing and fighting games, switching between the computer's screens, bitrate and codec, statistics and reconnect ([what it does](#the-stream-menu-stream-control-center), [download](https://github.com/ruscher/big-remote-play/releases/tag/controller-v12.2-brpc3)).

#### Before 26.12.01

Before that: a calmer, native look and the phone as a controller. The phone part was checked on a real phone (Android, Redmi Note 11 Pro 5G) streaming a Wayland desktop (wlmaker, three monitors) with Shadow of the Tomb Raider through Steam; the full test plan, with what is still pending, is in [touch controls](docs/touch/08-validacao-android.md).

- **A calmer, native look**: the window now follows AshyWall's design: the menu at the top of the sidebar, places grouped under **Streaming** and **Secure connection**, each task's state as quiet text, services as ordinary rows, and plain native cards without gradients. Every page, setting and flow is the same ([design notes](docs/redesign/02-decisoes.md)).
- **Touch controls**: **Share → Preferences → Mouse, keyboard and controllers → Touch controls** opens the Big WM Virtual Keyboard's on-screen controller when a phone starts playing, releases it when a player leaves and closes it with the last one. Several fingers press several buttons; nothing becomes a mouse click ([details](#your-phone-as-a-controller-multi-touch)).
- **Big Remote Play Controller for Android**: a Moonlight 12.2 build that sends every finger as its own touch, installs next to the official Moonlight and picks a resolution the phone can decode instead of failing with error -5.
- **Host has priority keeps the controller working**: the host's mouse and keyboard still pause remote input, but never the touchscreen that drives the on-screen controller ([details](docs/host-input-priority.md)).
- **Touch where you put your finger**: with Sunshine 2026.914 the touch landed above the finger when the picture had black bars; Sunshine's pre-releases from 2026.1113 on fix it, and the [touch notes](docs/touch/06-testes.md) explain how to tell.

Before that, finding things by themselves: your installed games, the computers on a friend's ZeroTier network and the right screen.

- **A game library that finds your games**: Steam (native and Flatpak, every library on every disk), Lutris and Heroic (Epic, GOG, Amazon). Only installed games are listed, Proton and Steam runtimes are left out, and you choose which ones Moonlight offers. It works with sharing off ([details](docs/game-library-detection.md)).
- **Computers on someone else's ZeroTier network**: **Find computers to play on** asks the network which computers share games, without the owner's ZeroTier account; they appear in **Connect** as **Ready to play** ([how it works](docs/zerotier-discovery.md)).
- **ZeroTier on and off without a password**: a helper limited to starting and stopping the private-network service, allowed for the person at the computer; no sudoers rule ([details](docs/zerotier-permissions.md)).
- **Choose the screen where the game opens**: **Connect → Image → Open on** opens Moonlight on the chosen screen of this computer on X11 ([several screens](docs/moonlight-multi-monitor.md)).
- **The shared monitor you chose, really shared**: on X11 the game PC now sends the monitor picked in **Share**, and each monitor is listed once instead of twice.
- **The mouse pointer on the phone with an X11 desktop**: with **Capture Method** on **Automatic**, an X11 session now uses X11 capture, which draws the pointer into the picture; KMS capture on X11 sent none and is now reported in **Needs attention** ([details](docs/mouse-cursor-compatibility.md)).
- **Controls on the phone**: **Shortcuts & Instructions** has a tab for Moonlight on a computer, Android, iPhone/iPad and controllers, and a QR code that opens the guide on the phone ([guide](docs/mobile-controls.md)).

Earlier: a simpler Share page, automatic pairing with Sunshine's password kept in the keyring, several players at once, streams that drop explained with **Lower quality and connect again**, and the mouse pointer on Wayland.

</details>

## 📌 Project status

The source tree runs automated checks for Python, GTK task flows, translations, desktop metadata, shell helpers, packaging and release hygiene. A stable release still requires target-machine validation of real streaming, GPU capture and encoding, audio routing, VPN sign-in, PolicyKit, keyring behavior and assistive technologies. See [release acceptance](docs/release-testing.md).

Version fields in the checkout stay at `0.0.0`. Builds derive `YY.MM.DD` automatically from `SOURCE_DATE_EPOCH`, or from the current UTC date when no reproducible-build epoch is supplied. Maintainers never edit version strings by hand.

## 📚 Documentation

| Audience | Start here |
|---|---|
| Players and helpers | [User guide](docs/user-guide.md), [troubleshooting](docs/troubleshooting.md), [Game Window](docs/game-window.md), [game library](docs/game-library-detection.md), [phone controls](docs/mobile-controls.md), [Players](docs/user-guide.md#talk-with-the-people-you-play-with), [phone as a controller](#your-phone-as-a-controller-multi-touch), [several screens](docs/moonlight-multi-monitor.md) |
| ZeroTier | [Finding computers on a network](docs/zerotier-discovery.md), [no repeated passwords](docs/zerotier-permissions.md) |
| Playing over the internet | [Router, NAT and firewall](docs/router.md), [your own Headscale server](docs/vps-headscale.md), [Cloudflare](docs/cloudflare.md) |
| Contributors | [Contributing](CONTRIBUTING.md), [development](docs/development.md), [documentation index](docs/README.md) |
| UI contributors | [Visual design](docs/visual-design.md), [redesign notes](docs/redesign/01-auditoria.md), [UI instructions](src/big_remote_play/ui/AGENTS.md) |
| Touch controls (Portuguese) | [Architecture](docs/touch/03-arquitetura.md), [tests](docs/touch/06-testes.md), [Android test plan](docs/touch/08-validacao-android.md), [report](docs/touch/09-relatorio-final.md) |
| Players (Portuguese) | [Plan](docs/comunicacao/00-plano.md), [delivery and tests](docs/comunicacao/08-entrega.md) |
| Maintainers | [Architecture](docs/architecture.md), [maintainer guide](docs/maintainer-guide.md), [release testing](docs/release-testing.md) |
| Repository rules | [AGENTS.md](AGENTS.md) and the nested `AGENTS.md` files |

## 🤝 Contribute

Contributions are welcome in English or Portuguese. Good starting points:

- reproduce and document a bug;
- improve a confusing task flow;
- add a focused regression test;
- test real hardware, games or networks;
- review a translation in context;
- improve screenshots or user documentation.

Read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request. Reports are actionable when they include the versions, session type, network setup and sanitized evidence needed to reproduce the problem.

If Big Remote Play helps you, **star the repository**, test it on your hardware and share what worked: that feedback helps other Linux players find the project and helps maintainers prioritize real-world compatibility.

## 🔒 Security and privacy

Run the app as your normal user. Pair only trusted computers. **Full Desktop** can show notifications and other windows; use **Game Window** to send only the game. Backups may contain private certificates: protect them like passwords.

Never publish passwords, API tokens, authentication keys, private certificates, unredacted backups or private network addresses. Report sensitive vulnerabilities privately through the [security policy](https://github.com/biglinux/big-remote-play/security/policy), not a public issue.

## 🏆 Credits

**Author and lead developer:** [Rafael Ruscher](https://github.com/ruscher) · <rruscher@gmail.com>

| | |
|---|---|
| 🚀 **2026 improvements** | **Rafael Ruscher** (<rruscher@gmail.com>): the new interface and guided setup, Game Window, Game Library, private networks, sound, Support, Touch controls with the Big Remote Play Controller app, and Players with messages, calls and screen sharing |
| 🛠️ **Development** | Rafael Ruscher, with contributions from Bruno Gonçalves, Tales A. Mendonça, [chmodmasx](https://github.com/chmodmasx) and everyone in the [contributors list](https://github.com/biglinux/big-remote-play/graphs/contributors), for the **[BigLinux](https://www.biglinux.com.br/)** community |
| 💡 **The idea** | Alessandro e Silva Xavier and Alexasandro Pacheco Feliciano, who first put these tools together to play with friends |
| 🌍 **Translations, testing and feedback** | the BigLinux community, whose real computers, games and networks shape every release |

## 💜 Acknowledgements

Big Remote Play stands on the shoulders of excellent free software. Thank you to:

- **[LizardByte](https://github.com/LizardByte)** for Sunshine, and the **[Moonlight Game Streaming Project](https://moonlight-stream.org/)** for Moonlight, the streaming heart of this app;
- **[GNOME](https://www.gnome.org/)** for GTK, libadwaita and PyGObject;
- **[AshyWall](https://github.com/big-comm/ashywall)** (BigCommunity), whose calm native design the interface follows;
- **[KDE](https://kde.org/)** for Plasma, KWin and xdg-desktop-portal-kde, which make Game Window possible;
- **[PipeWire](https://pipewire.org/)**, **[GStreamer](https://gstreamer.freedesktop.org/)**, **[freedesktop.org](https://www.freedesktop.org/)** and **[Avahi](https://avahi.org/)**;
- **[Tailscale](https://tailscale.com/)**, **[Headscale](https://github.com/juanfont/headscale)** and **[ZeroTier](https://www.zerotier.com/)** for private networking;
- **[Valve](https://www.valvesoftware.com/)** (Steam, Proton, Gamescope), **[Lutris](https://lutris.net/)**, **[Heroic](https://heroicgameslauncher.com/)** and **[Wine](https://www.winehq.org/)** for bringing so many games to Linux.

Their names and trademarks belong to their respective projects. Big Remote Play does not replace their security models, protocols or documentation.

## 📄 License

Big Remote Play is free software, licensed under **GPL-3.0-or-later**. See [COPYING](COPYING).

---

<p align="center">Made with 💜 in Brazil by <a href="https://github.com/ruscher">Rafael Ruscher</a> and the <a href="https://www.biglinux.com.br/">BigLinux</a> community.</p>
