# Troubleshooting

## Host input priority does not pause the other device

- **Host input priority is not working — not allowed to notice…**: the desktop user cannot read input devices and the installed helper is missing or was refused. Install Big Remote Play from its package (it ships the PolicyKit rule that allows it for the person at the computer); a source checkout works only for members of the `input` group.
- **Guests can still use the mouse and keyboard**: another program on this computer, usually a key remapper, holds Sunshine's mouse and keyboard, and only one program can. Close it, or tell it to leave Sunshine's devices alone, then stop and start sharing.
- **Waiting for Sunshine's mouse and keyboard…**: Sunshine has not created its virtual devices yet, or uses its X11 fallback, which cannot be paused. Stop and start sharing.
- A key the other person kept holding while paused has to be pressed again after the pause. Controllers are never paused, by design.

## Connect your devices says something is wrong

Each card on **Connect your devices** says its state in one word. Select the card to open the method: its **Connection** section names the problem and has the button that fixes it.

- **Off → Start.** The account or network is kept; it only reconnects. If the service was stopped it is started and kept enabled (your password may be requested once).
- **Needs attention → Sign in, Allow or Try again.** *Sign in to finish* opens the browser sign-in; *Big Remote Play needs your permission* asks once to read ZeroTier networks; *… reported a problem* keeps what the program said under **Advanced → Service details**.
- **Not installed → Install and continue.** Installs the program and continues to the sign-in or the network code by itself.
- **Headscale is off although the server works.** Tailscale and Headscale share the Tailscale app on this computer: starting one turns the other off. The page says so before you press **Start**.
- **The full device list could not be read.** The method's API (under **Advanced → API access**) answered with an error; the list shows what this computer knows. Check or replace the credential there.

## A card's switch goes back to Off

The switch shows the real connection: after **Start** it stays on only if the provider reports a working connection. **Could not connect** means it did not: select **See what happened** — the method's page names the problem (sign-in, permission, service) and **Advanced → Service details** keeps what the program said. Turning Headscale on while Tailscale is active (or the other way round) asks first, because both use the same Tailscale app on this computer.

## Headscale setup

- **We could not find your public address** — this computer has no internet connection, or both the STUN and the HTTPS lookups were blocked. Check the connection and **Check again**, or use another server.
- **Your internet provider may block incoming connections** — evidence of CGNAT (a shared address on this computer, or the router reporting a different internet address). A server here would not be reachable from outside; a small VPS is the reliable way.
- **We are still waiting for DNS** — the record was not found yet; changes can take from a minute to a few hours. **Your domain is not pointing to this server yet** shows where it points now; fix the record's address. **Cloudflare's proxy is on** — click the orange cloud so it turns gray (**DNS only**).
- **Your domain still uses other nameservers** — the two Cloudflare nameservers were not saved at the registrar (DigitalPlat) yet, or the change has not reached the resolvers.
- **Your router needs one more step** — the certificate could not be obtained because the internet cannot reach ports 80 and 443 of this computer. Add the two port-forwarding rules shown, then **Check again**.
- **Headscale on this computer is already set up for another address** — nothing was changed; your existing server configuration is kept. See the Headscale page's **Advanced**.
- **The server's secure certificate is not valid** (another server) — HTTPS is not set up for that name on the server; **Guided server setup** shows the Caddy step.
- **This computer could not join** — check **Advanced → Test connection**. If it says the server works but this computer still cannot join, your router may not let this computer reach its own public name (no "hairpin NAT"); other devices still work.

## Share keeps asking to install Sunshine, or an installation does not finish

Big Remote Play looks for the program again every time you choose the task and whenever its window comes back to the front, so a program installed with another tool is recognized without restarting. If the prompt still appears, Sunshine's executable is not on the system path: on BigLinux and Manjaro install the repository package (`sunshine-bin`, which provides `sunshine`), not the AUR source package.

The installation runs through Pamac (or pacman with PolicyKit where Pamac is absent) and asks for your password in the system's own window; no terminal opens. **The installation was cancelled** means the password window was closed: choose **Try again**. **The installation did not finish** usually means no internet connection or another program updating the system: wait for it, then **Try again**. When a component is not in the system's repositories at all (Sunshine on Arch Linux, which is in the AUR), the page says so and installs nothing: install it from the AUR or its project's own package, then **Try again**. **Technical details** shows Pamac's own messages. See [installing what a task needs](dependency-installer.md).

## A device wants to connect, but nothing appears on the sharing computer

The request dialog needs Sunshine's password to read the waiting devices. On a first Sunshine without any user, Big Remote Play creates the user `sunshine` with a random password and keeps it in the keyring. Otherwise, when **Needs attention** shows **Sunshine's password is needed to approve devices**, choose **Enter Sunshine password** once; when it shows **The system keyring did not answer**, unlock the keyring (KWallet or GNOME Keyring) and choose **Try the keyring again**. With an older Sunshine that does not list waiting devices, type the PIN in **Pair a new device** on **Overview**. Requests expire after two minutes: start pairing again on the other device. **Support → Common problems → The PIN does not appear** shows the current state. See [pairing requests](pairing-requests.md).

## Share says “Sunshine's certificate changed”

Sunshine proves who it is with a certificate, and Big Remote Play sends Sunshine's password only to the one it knows. A new certificate is accepted by itself when it is the one in your own Sunshine folder (`~/.config/sunshine/credentials/cacert.pem`, or the `cert` option), as after a reinstall. When that file cannot confirm it, devices cannot be approved until you choose **Trust the new certificate** in **Needs attention** or in **Support → Check this computer**. Do it only if you reinstalled or reset Sunshine, or if your Sunshine keeps its files in another folder: otherwise another program, or another person logged in to this computer, may be answering in its place.

## Connection history is empty

**Support → Connection history** fills in as devices play here: a session appears when it ends (shorter than five seconds is not kept). The live chart above it, **Latency in the last 3 minutes**, draws only ping replies; Windows, phones and TVs often do not answer ping, and the chart then says so — the game is not affected. See [connection history](connection-status.md#connection-history-share).

## Colors look grey or washed out on the other computer

The shared screen is almost certainly in HDR (KDE: **System Settings → Display** shows HDR on). Sunshine captures HDR pixels and sends them as SDR, without converting them. Keep **Share → Image and capture → Correct colors of HDR screens** on and start sharing again: the screen uses SDR during the session and HDR afterwards. On desktops other than KDE Plasma, turn HDR off on that screen by hand before sharing. Measurements and details: [video quality](video-quality.md).

## Small text is blurry on the other computer

Text is sharp when the stream has the sharing screen's resolution. A wide or high-resolution screen sent to a smaller screen is scaled down (for example 3440×1440 to 1920×1080). Choose the screen in **Share → Image and capture**, then **Screen resolution while sharing → 1920 × 1080 — best for TVs** (or the size of the device), and start sharing again. Raising the bitrate does not bring back detail lost to scaling. Lag and stutter on a car screen or other 2.4 GHz Wi-Fi device come from the connection: **Share → Connected now** shows **Unstable** when replies vary a lot; lower the device's resolution or bitrate in its Moonlight settings.

## Connected now is empty, or a card says “Not responding”

**Connected now** lists only devices Sunshine reports as streaming; paired devices that are not playing are not listed. A device listed as **Connected device** without an address started its stream without a handshake the program could see. **Not responding** means pings got no reply for a while: the stream may still work if that device's firewall blocks ping. See [connection status](connection-status.md).

## No computer found

On a ZeroTier network joined from someone else, use **Find computers to play on** on the ZeroTier page; see [finding computers on a ZeroTier network](zerotier-discovery.md) for what it can and cannot find.

First start sharing on the game PC. Every computer found gets its own card under **Connect → Computers**; the other ways to connect are on the **Advanced options** tab. Check that both PCs are reachable on the same home or private network. Search again. Across a VPN, use the game PC's private IP address; broadcast discovery is not universally supported. A search code does not create network connectivity.

## The browser sign-in for the private network did not open, or the PC is not really connected

The sign-in page opens in your own browser and is brought to the front; if a
browser window was never raised, check that a default browser is set. Closing
the page without finishing the sign-in leaves the PC authenticated but
disconnected — the program reports "Sign-in was not completed in the browser"
and Tailscale's own status reads `Stopped`, not `Running`. Choose Connect again
and finish the sign-in. The password prompt appears at most once per PC, to
start the `tailscaled` service and to authorize your user to control it;
connecting afterwards needs no password.

## ZeroTier says “Needs attention” and asks for permission

ZeroTier's control key is readable only by the system. Choose **Allow** once: Big Remote Play copies it to a private file in your home folder, as ZeroTier documents for desktop users, and then lists and joins networks without a password. Until then, joining asks for your password every time.

## ZeroTier: joining failed, or showed “0 join connection failed”

`0 join connection failed` is what `zerotier-cli join` prints when it cannot reach the local `zerotier-one` service — not an answer from the network. It happens when the service is stopped, for example by **Stop** on the ZeroTier page. The join starts the service first and says **ZeroTier is not running** only if it cannot. Right after ZeroTier is installed or enabled for the first time, the service runs but this user may not use it yet: the join then asks for the one-time permission (**Allow**). To check by hand: `systemctl is-active zerotier-one`, then `zerotier-cli -j listnetworks`.

Without a network code, choose **I don't have a code**: in the guided setup and on the ZeroTier connection page it explains how the owner creates a free network in ZeroTier Central, where the 16-character code is shown, and how each computer is approved under **Members**.

## ZeroTier shows “Waiting for authorization”

The network is private: its owner must authorize this computer. Send them the **Node ID** under **Your device**. The owner approves it in **Connect your devices → ZeroTier → Add device** (with a ZeroTier API token) or on the ZeroTier website (**Approve on the ZeroTier website**). Keep the page open: it checks again by itself and turns into **Connected** without joining again. A network that approves the computer but assigns no address shows **Almost there**; the owner must assign an address or enable automatic IPv4 assignment.

## ZeroTier says “Network code not found” or “The network has not answered yet”

**Network code not found** comes from the network's controller: the network does not exist (a typo in a real owner's code, or a deleted network). **The network has not answered yet** after a minute usually means the code points to no controller at all, so nobody can say “not found”; check the code, or choose **Cancel the request** so the computer stops trying.

## Tailscale never shows “Select a tailnet”

Reconnecting (`tailscale up`) reuses the tailnet this computer is already on, so Tailscale has nothing to ask. To use a friend's tailnet, first accept their invitation with the same account, then on the Tailscale page choose **Use another tailnet**. The new sign-in shows **Select a tailnet** when your account belongs to more than one.

**“Access denied: profiles access denied”** (or *checkprefs access denied*) after `tailscale login`: Tailscale keeps its operator — the user allowed to use it without `sudo` — per account, and a sign-in started as a normal user creates a new account entry without one, then loses access to it halfway. The Tailscale page then shows **Permission is needed to see your Tailscale accounts**: choose **Allow** (your password is requested once), then **Switch** back to your account or finish the sign-in. **Use another tailnet** avoids the problem by signing in as administrator once, with you as the new account's operator. To play with a single friend, sharing one computer from their tailnet (**Share this computer**) avoids switching tailnets at all.

## “Could not connect” over ZeroTier, Tailscale or Headscale: the game PC's firewall

The private network can work (both computers listed, pings answered) while the game PC's firewall drops Sunshine's ports; the connecting computer then sees exactly what it would see if sharing were off. Big Remote Play tells the two apart:

- **On the game PC**, while sharing, **Share → Overview → Needs attention** says **The firewall blocks other computers**, naming the firewall (ufw or firewalld), the blocked ports and the networks affected (the local network, ZeroTier, Tailscale or Headscale). **Allow in firewall** first lists the ports it will open — TCP 47984, 47989, 48010 and UDP 47998–48000 for the default base port; never the administration page — then asks for your password. The check only reads: ufw's own rule files (`/etc/ufw/ufw.conf`, `/etc/default/ufw`, `/etc/ufw/user.rules`) or firewalld's zone queries. The first ufw rule that matches decides, as in ufw; a rule limited to the local network does not cover ZeroTier; an interface rule such as `allow in on tailscale0` covers only that interface. Plain nftables/iptables rules need root to read, so they are never reported as blocking.
- **On the connecting computer**, a refused connection means the game PC answered but sharing is not running; silence from a game PC that still answers a ping means its firewall filters the ports, and the message and **Diagnose** say so.

## “The connection to the game PC was lost” a few seconds after the game appears

Moonlight ends a running stream by itself (its window says “Connection terminated”, error code -1) when the game PC stops answering for about ten seconds. Big Remote Play then says which of two causes it saw:

- **The delay reached hundreds of milliseconds**: the stream asks for more than the network between the two computers carries. Over ZeroTier, Tailscale or Headscale that is the internet connection of both places, not the Wi-Fi to the router, so the automatic bitrate can be too high. **Lower quality and connect again** halves the bitrate and keeps it as a manual value; repeat until the stream holds. A screen share or video call running at the same time uses the same connection.
- **The network stopped answering**: both computers lost each other for several seconds. A computer with cable and Wi-Fi both connected to the same router can make ZeroTier switch between the two; when it uses the Wi-Fi one and that adapter pauses, everything stops. Turn off the connection it does not use, or tell ZeroTier to ignore it: add `{"settings": {"interfacePrefixBlacklist": ["wlp"]}}` to `/var/lib/zerotier-one/local.conf` (merge it with what is there) and restart `zerotier-one`.

## Players: the other device cannot be reached

- **Not reachable from this network**: the two devices see no way to each other. They must be on the same local network or the same private network, and Big Remote Play must be open on both. Some Wi-Fi networks, mostly guest and public ones, keep their devices apart: use a private network there. Two private networks do not meet: with one person on ZeroTier and the other on Tailscale, one of them has to join the network of the other. An invitation carries the addresses its computer had when it was made, so make a new one after joining a network.
- **A firewall on the computer**: Players receives connections on TCP port 48210 (or one of the nine after it). When ufw or firewalld blocks it, the page says so and offers **Allow in firewall**, which opens that one port after you confirm and type your password; people you did not invite are still refused. Whoever sends the invitation needs the port open. Afterwards one open side is enough, and the UDP ports of a call need no rule. Big Remote Play never opens router ports for Players. In the Flatpak the firewall cannot be read: run `sudo ufw allow 48210/tcp`.
- **No direct connection** (in a call): messages arrive but sound cannot. The two devices reach each other's port and no other: use the same local or private network, without a filter between them.
- **Removed you from their players**: the person removed you. Ask for a new invitation.
- **Needs an update of Big Remote Play**: the two versions do not understand each other. Update the one that says so.

## Players: "Your friends know this computer by a key that is not in this keyring"

Friends recognize a computer by a key kept in the desktop's keyring. KDE Plasma and GNOME each have their own, so a session of the other desktop does not find it. Big Remote Play never replaces the key by itself, because every friend would be lost.

- Open the desktop session where you turned **Players** on: everything is there as before.
- If that keyring no longer exists, choose **Start over**. The messages stay on the computer, each friend needs a new invitation, and the groups you were in end: create them again.

## Players: a call has no sound, camera or screen

- **Calls need programs that are not installed**: install the packages the page names and open Big Remote Play again. Messages work without them.
- **Nobody hears you**: check **Mute**, then **Sound of the call → Microphone**. With **Push to talk** on, the microphone is open only while you hold the button.
- **Your friend hears you twice**: turn off **Microphone** in **Share → Preferences → Sound** during the call.
- **The camera shows stripes, or a distorted picture of your screen**: in 26.12.30-2032 and earlier, a screen you were sharing could be taken for a camera, and the others saw it. Update, close Big Remote Play and open it again, then turn the camera on.
- **A virtual camera (BigCam, OBS) is not offered**: start it in its own program first, then turn the camera on in the call. Only one program at a time can use it: close the others, such as a browser tab, if the camera could not be used.
- **No window or screen can be chosen**: on Wayland the desktop needs its own `xdg-desktop-portal` with ScreenCast.
- **A window is not in the list**: some Wayland desktops, Window Maker for Wayland among them, let programs show whole screens but not one window. Then only windows that use X11 are listed, which includes most games. To show another program alone, start it under X11 when it allows that.
- **On Android, calls do not arrive with the app closed**: turn on **Stay reachable behind other apps** in **Players settings**. Android can still delay them while the phone rests.

## Several people cannot play at the same time

Sunshine sends each device its own stream and, from the 2025 releases on, sets no limit on how many. An older one refuses the second Moonlight: update Sunshine. What runs out first is the game PC's video encoder or its upload: lower the quality or the resolution on each device. Each player's controller becomes its own virtual controller on the game PC; games made for several players give each one the next player.

## A computer shows “Sign-in expired” or “Sharing not found”

“Sign-in expired” means that device's Tailscale key expired: sign in again on that device. “Sharing not found” means the private network reaches the computer but Sunshine did not answer: start sharing on it, and check its firewall allows the streaming ports on the VPN interface. Use **Diagnose** for details.

## An API credential is refused

**API access → Test connection** explains whether the credential was refused (wrong, expired or revoked), lacks permission, or the service was unreachable. Replace it with a new one: it takes the old one's place only after the service accepts it. Without a connection to the service, **Remove** the old one first, then save the new one. Tailscale OAuth clients cannot share a single computer or invite people; use a Tailscale API access token for those.

## “No computer is waiting to pair” or “The stream did not start”

The first appears when you enter a code on the game PC but no Moonlight is waiting: choose the game PC under Connect on the other computer first, then enter the code it shows. If several computers are waiting, Share asks which one shows your code. “The stream did not start” means the game PC answered but no video arrived — usually because this computer was removed from its paired devices; choose **Pair again**.

## Sharing never becomes ready on a PC with several GPUs or monitors

Sunshine probes every display and encoder when capture and encoder are set to automatic. On some multi-GPU, multi-monitor machines that probe can stall for minutes. In **Share → Image and capture**, choose the screen, the capture method and the encoder explicitly.

## Game Window: the game is not listed, or sharing stops

- **No game windows found**: open the game first and select **Refresh**. Minimized windows are not listed (they have no picture); restore the game. For emulators and programs the list does not recognize, turn on **Show all open windows**.
- **Big WindowMaker on Wayland: a native Linux game is not listed**: there Game Window reads games through Xwayland, so only X11 windows are listed (Steam, Proton and Wine games are). Ask the game to use X11 — for SDL games add `SDL_VIDEODRIVER=x11 %command%` to its Steam launch options — or use Full Desktop.
- **Game Window is not available here**: the line below names what is missing. Game Window needs KDE Plasma on Wayland, Big WindowMaker (X11 or Wayland) or another X11 desktop, `kwin_wayland` and the GStreamer plugins `gst-plugin-pipewire`, `gst-plugins-bad` and `gst-plugins-good`. It is not available in the Flatpak.
- **The other device gets sound but a black picture** (Moonlight: *No video traffic was ever received from the host*): the sharing computer needs Sunshine v2026.516 or newer for Game Window. Update Sunshine; Big Remote Play also reports an older Sunshine in the Game window list.
- **The game window was not confirmed**: KDE's **Share screen with** dialog was cancelled or closed. Start again and choose the same game.
- **The window chosen in the system dialog is not the selected game**: a different window was chosen in KDE's dialog; start again and choose the game selected in Big Remote Play.
- **Reconnecting to the game window…** (the other device sees black for a few seconds): the game opened a new window, usually when switching to fullscreen or another resolution. It continues by itself when that window appears.
- **The game was closed** (under Needs attention, while sharing goes on): the game was quit from the other device or crashed. The other device can connect again: the game opens by itself when it does, or select **Open the game again**. A Windows game started without Steam, Heroic or Lutris cannot be opened by Big Remote Play; open it on this computer and it is shared again as soon as its window appears.
- **The game window closed**: the game was closed while Big Remote Play itself was closed, the game cannot be recognized again, or it could not be shown again. Nothing else was shown; open the game and share again.
- **The game opened more than one window**: Big Remote Play could not tell which one to show (a launcher and the game, or two windows of the same program). Close the extra window and share again.
- On X11, **Window effects (compositing) are off**: many games suspend compositing in fullscreen. In **System Settings → Display and Monitor → Compositor**, turn off *Allow applications to block compositing*, or play in borderless windowed mode.
- **Only the Guide button works** on the other device's controller (it opens Steam): the game cannot read the controller type Sunshine made. Keep **Preferences → Mouse, keyboard and controllers → Controller type** on **Xbox 360** and start sharing again.
- **The on-screen controller stopped working** after the phone's own controller was used: Sunshine keeps that controller until sharing stops, and many games follow only the first one. Stop and start sharing, then use one controller.
- Keys from the other device reach another program: Sunshine sends input to the active window. Click the game once on this computer.

See [Game Window](game-window.md) for what it guarantees and its limits.

## A device says “The computer is currently in a game” or asks to close the game

Moonlight pairs only when Sunshine has no stream open, and Sunshine counts the shared **Desktop** as a game while it is open — also after every device disconnected, until it is closed. While a stream is open, **Share → Overview → Needs attention** says **A stream is open on this computer** with **End for everyone**, and a PIN sent then offers the same action instead of only *No device is waiting* under the PIN field. **End for everyone** asks first, closes the stream on every device (Sunshine's own close, as in its web panel) and checks that nothing is open any more; then start pairing again on the new device and enter its new code. The devices already paired reconnect afterwards without a new PIN.

To pair several new devices, pair them one at a time, each while nobody is playing; the devices already paired reconnect afterwards without a new PIN. A device that never lists the computer has not found it on the network (some TV apps keep an empty computer list): add it by the sharing computer's address, shown in **Share**, then pair.

When a device asks to close the game although nothing seems to be open, it asked for a different app than the one running for the other devices. Choose the app that is already running (usually **Desktop**) to join it; closing it ends the other devices' streams. A device that remembers an app the computer no longer offers (for example an old **Steam Big Picture** entry) fails to start it: refresh the app list on that device.

## Pairing does not finish, or Moonlight says “GeForce Experience returned error”

The connecting PC displays Moonlight's four-digit code. Enter it on the game PC under Share, not into the search-code field. Keep the connecting window open while approving.

A pairing that was cut before its code was entered — cancelled, dropped by the network or by a firewall — stays waiting in Sunshine until it restarts. Measured with Sunshine 2026.914: the next attempt of the same Moonlight is then refused at once with “A pairing session with this uniqueid already exists” (Moonlight shows it as *GeForce Experience returned error*), and a code entered on the game PC goes to the dead request. While sharing, Big Remote Play cancels such requests: a device that is really waiting keeps its connection to Sunshine's HTTP port open, one that gave up has none; with several requests from one address, only the newest is kept. It also does this right before sending a code. On the connecting computer, a failed pairing says where the code goes and offers **Try again**; after a refusal like this, wait a few seconds so the game PC has cleared the earlier attempt. This clean-up runs on the game PC, so it needs Big Remote Play sharing there.

Approving a device needs Sunshine's user and password. When they are not saved, or Sunshine rejects the saved ones, Share says so as soon as sharing starts, with **Enter Sunshine password**: they are checked with Sunshine before they are kept in the system keyring, so the code is approved the moment you type it instead of while the device waits.

On the connecting computer, a host that Moonlight only contacted — listed, discovered, or whose pairing failed — is recorded without a certificate (`srvcert=@ByteArray()`). That record is not a pairing: only a stored certificate for the same host (its Sunshine `uniqueid`) counts, so Connect starts pairing instead of a stream that Moonlight would refuse with “Computer … has not been paired. Please open Moonlight to pair before streaming.”

## Incorrect resolution, frame rate or sound

Set resolution and frame rate on the **connecting** PC under Image. Share's bitrate limit is a ceiling, not the requested video resolution. Its automatic mode leaves the request to the client. Check the selected display on the game PC.

For sound, look at **Sound** under *Sharing now* on the game PC (Share → Overview), then open **Share → Preferences → Sound**:

1. **Sound** says *Sending the sound this computer plays* while a device is connected: the game PC side works; look at the connecting computer. *Not sent: Sunshine's recording is muted…* means its recording was muted in a mixer three times during this session; press **Test** to turn it back on. *Not sent: Sunshine could not open this computer's sound* means Sunshine's log reports that the sound could not be opened; stop sharing and start again. Big Remote Play turns a recording that was saved as muted or turned down back up by itself and says so.
2. Press **Test audio**. "The tone reached the shared sound" means the game PC side works; check the connecting computer's volume and its **Audio** settings. "System audio unavailable" means no output device was found: connect or enable one.
3. Open **Technical audio details** while connected. **Sunshine records now** should name a source followed by "sound this computer plays", and **Sunshine recording level** should say 100 %, not muted. **Microphone sent to Sunshine** must say **No**; if it says otherwise, stop sharing and report it.
4. The game PC went silent when a client connected: that client asked Sunshine to mute the game PC. Keep **Also play sound on this computer** on. If your output is an effects program (EasyEffects, JamesDSP), this computer stays silent for that client; enable **Also play sound on the game PC** on the connecting computer instead.
5. No sound anywhere after sharing stopped unexpectedly: start Big Remote Play again; it puts back the output Sunshine left on its silent output and reconnects an effects program (JamesDSP, EasyEffects) left without an output. Otherwise choose your output in the system sound settings; if the right output is already chosen and there is still no sound, restart the effects program.
6. Steam Remote Play Together has no sound while sharing: the technical details show which source Steam records. Big Remote Play does not move application sound, so Steam's own capture is not undone. See [audio architecture](audio-architecture.md#coexisting-with-steam-remote-play-together).

7. The person connecting hears their own voice during a voice call with this computer: the call app here plays their voice, and Sunshine sends what this computer plays. Check that **Voice calls** under Audio is off; it then names the call apps kept out of the stream. If yours is not named, the call runs in a web browser (its sound cannot be separated) or in an app Big Remote Play does not recognize. Use the call app's desktop version, or headphones plugged into another output than the shared one.
8. With **Microphone** on, the other person hears the game twice or an echo: this computer's microphone hears its speakers. Use headphones on this computer, or turn **Microphone** off. If the row says no microphone was found, connect one or choose it as this computer's input in the system sound settings.
9. Game Window, the game plays here but the other device hears nothing: **Game sound sent** in the technical details names the game's streams. If it says the game is not playing sound while it is, the sound comes from a program outside the game's launch; turn off **Send only the game's sound** to send everything this computer plays.
10. On the connecting computer, Connect tells after the stream starts when Moonlight's sound was muted there (it is turned back on), when Moonlight could not open the sound device (check the output, connect again), when Moonlight is not playing sound at all, and when sound from the game PC is being lost on the way (use a wired or less busy connection). Details: [audio architecture](audio-architecture.md#on-the-connecting-computer).

**Check by hand** on the game PC while a device plays, when the steps above do not explain a silent stream:

```bash
LC_ALL=C pactl list sink-inputs        # the game's streams, their output, mute and volume
LC_ALL=C pactl list source-outputs     # sunshine-record: which source it records, Mute, Volume
pw-link -l                              # the real path game → effects → output → monitor
grep -n "application.name:sunshine" ~/.local/state/wireplumber/stream-properties
grep -n "New streaming session\|Found default monitor\|Opus initialized\|Unable to initialize audio" \
  ~/.config/big-remote-play/sunshine/sunshine.log
# The same monitor at the same moment, as "sunshine" (a saved mute applies) and as a control
parec --raw --format=s16le --rate=48000 --channels=2 -d <monitor> --client-name=sunshine --stream-name=probe > a.raw
parec --raw --format=s16le --rate=48000 --channels=2 -d <monitor> --client-name=control  --stream-name=probe > b.raw
```

Never give a probe the stream name `sunshine-record`: Big Remote Play would take it for Sunshine's own recording. If `a.raw` is silent while `b.raw` carries the game, a saved level is muting Sunshine's recording ([audio architecture](audio-architecture.md#sunshines-recording-level)); press **Test audio** so Big Remote Play restores it.

A configured value in the monitor is not a measured frame rate. Network ping is not end-to-end gaming latency. Test wired networking and the actual encoder/decoder before attributing low FPS to the interface.

## The other computer's controller does nothing in the game

Sunshine gives each controller of the connecting computer a virtual controller on the game PC. While someone is connected, **Share → Overview → Needs attention** reads Sunshine's log for this connection and says what happened:

- **The other computer's controller is here**: Sunshine created it, and names it. If the game still ignores it, see the next item or check that the game window is in front: many games read a controller only while their window is active.
- **No controller has arrived from the other computer** (20 seconds after the connection began): the other computer sent none. Connect the controller there before starting, and keep Moonlight's window in front; Moonlight sends only controllers it recognises.
- **Sunshine could not create the controller**: restart the game PC once after installing or updating Sunshine, then connect again.
- **Controllers are turned off**: turn on **Enable Gamepad Input** in **Share → Preferences → Advanced server settings**.

It also says when something on the game PC keeps the controller out of the game:

- **This computer's controller comes first**: a controller is plugged into the game PC. A game that uses one controller reads that one instead of the virtual one, which is always found after it. Unplug the game PC's controller while the other person plays, or choose the “Sunshine” controller in the game's settings. Games made for several players give the virtual controller the next player.
- **Controllers of the other computer cannot work**: this user cannot open `/dev/uinput` or `/dev/uhid`, so Sunshine cannot create the virtual controller. Sunshine's package loads `uhid` and opens it to the `input` group at startup; restart the game PC once after installing or updating Sunshine.

If neither appears, check on the connecting computer that Moonlight sees the controller (**Connect → Input → Controllers**) and that the Moonlight window is focused, or turn on **Keep controller input active in the background**.

## Unable to save credentials

Unlock or start the desktop's Secret Service keyring (KWallet on KDE, GNOME Keyring on GNOME). Every keyring call runs off the window and gives up after 10 seconds, so a locked or missing keyring never freezes Big Remote Play; after a call that did not answer, the keyring is not asked again for a minute unless you choose **Try the keyring again** or **Save in keyring**. A Sunshine password that works but cannot be saved is used until you close the app: **Preferences → Security and access** says *Kept only until you close Big Remote Play* and offers **Save in keyring**. On a system without any keyring it is kept in a file only your user can read ([pairing requests](pairing-requests.md#without-any-system-keyring)). The app never falls back to writing passwords into ordinary settings. Do not post passwords, tokens or the unredacted keyring error context publicly.

## Share says “Not responding” while sharing

Sunshine runs but does not accept connections yet. With the desktop portal (GNOME, or **Capture method → Portal**), Sunshine waits until the desktop's **Remote desktop** / screen-sharing window is answered: choose the screen and **Share**. Otherwise **Support → Server log** shows why it stopped (often an encoder or capture that could not open). The state returns to **Sharing** by itself as soon as Sunshine answers.

## The other device sees a black screen (Game Window)

On some graphics cards (seen with a Radeon RX 580) the game window's frames reach Sunshine in a form its hardware encoder cannot take: Sunshine's log repeats `Couldn't import RGB Image`, and **Needs attention** says **The picture could not start** with the explanation. In **Preferences → Image and capture**, turn off the automatic settings, choose **Software (CPU)** as the graphics card and restart sharing, or share the **Full Desktop** instead. See [Game Window](game-window.md#older-graphics-cards-a-black-stream).

## Share says “The picture could not start”

Sunshine runs and accepts connections, but it found no way to capture or encode the screen, so nobody would get a picture. The usual cause is the desktop's screen-sharing questions answered too late: Sunshine gives up the permission its screen capture needs shortly after starting. Choose **Restart sharing** and answer the questions right away. On a notebook with two graphics cards (Intel or AMD plus NVIDIA), a stream may also end at once with nothing on the other device; Sunshine's log then says `Couldn't find monitor`. That is a Sunshine limitation with hybrid graphics: see [mouse pointer compatibility](mouse-cursor-compatibility.md#a-real-hybrid-notebook-intel--nvidia).

## The other device does not see the mouse pointer

In Moonlight's normal mouse mode the other device hides its own pointer and shows the one this computer draws into the picture. When the pointer moves things but is invisible, the screen capture did not draw it. While sharing, **Needs attention** says **The other device may not see the mouse pointer** when Sunshine's log reports it (for example *No KMS cursor plane found*); **Use it** restarts sharing with the capture of this desktop that draws the pointer (KWin on KDE Plasma Wayland, the desktop portal on GNOME Wayland, X11 capture on X11). **Preferences → Mouse, keyboard and controllers → Use automatic** goes back. In Moonlight, Ctrl+Alt+Shift+N asks Sunshine to draw the pointer again, and in “Optimize mouse for remote desktop” mode Ctrl+Alt+Shift+C shows the other device's own pointer. If the pointer does not move at all, **Support → Check this computer** says whether Sunshine can open `/dev/uinput`. Details and the symptom table: [mouse pointer compatibility](mouse-cursor-compatibility.md).


On a phone the only pointer is the one the game PC draws into the picture. In an X11 session the game PC now uses X11 screen capture for that by itself; restart sharing once after updating. If **Capture Method** was set to KMS by hand, set it back to **Automatic**. In Moonlight on a computer, Ctrl+Alt+Shift+N shows or hides the drawn pointer, so pressing it by accident hides it. Details: [mouse pointer compatibility](mouse-cursor-compatibility.md#x11-sessions-x11-capture-by-default).

## Wrong colors or missing symbols

Install the native hicolor icon theme and keep the supplied relative symbolic links intact. Do not replace its directory index with a stripped custom index. Test the default Adwaita theme before diagnosing a third-party theme override. Reload the application after replacing resource files.

## No icon in the application menu, and the program opens without icons

The entry is missing from the menu and, started with `big-remote-play` in a terminal, the window shows a crossed circle where each icon should be. The package was built from a clone that only its owner can read (`umask 077`), and the installed files kept those permissions. Check it:

```bash
ls -ld /usr/share/big-remote-play
```

A line that starts with `drwx------` confirms it. Download the package from the [latest release](https://github.com/ruscher/big-remote-play/releases/latest), open a terminal in the download folder and run this line, with the name of the file you downloaded. Nothing is removed, and your settings stay:

```bash
sudo pacman -U ./big-remote-play-YY.MM.DD-HHMM-any.pkg.tar && sudo chmod -R u=rwX,go=rX /usr/share/big-remote-play
```

The second half is needed: pacman keeps the permissions of folders that already exist, so installing alone leaves the icons unreadable. If you build the package yourself, update your clone (`git pull`), run `makepkg -si` in `pkgbuild/` and then the `chmod` part.

## The program closed by itself

Open a terminal and read what the program wrote the last time it ended this way:

```bash
journalctl --user --since yesterday --no-pager -r | sed -n '/Extension modules:/,/Fatal Python error/p; /Fatal Python error/q' | tac
```

The report names the functions that were running, not your messages, addresses or passwords, but other log lines can fall in the middle of it. Read it, remove those lines and anything private, then add the rest to an [issue](https://github.com/ruscher/big-remote-play/issues) together with what you were doing. On Big WindowMaker and other desktops that use `gtk-nocsd`, the window can open again by itself right after.

No output means that nothing reached the journal: the system ended the program (for example, when memory ran out), it was started from a terminal, or it happened earlier. Start it from a terminal with `big-remote-play` (Flatpak: `flatpak run br.com.biglinux.remoteplay`), repeat what you were doing and look at the last lines.

## Settings are not saved

Check file ownership and permissions. An unreadable or malformed Moonlight/Sunshine file must be repaired or restored deliberately, not overwritten as though empty. Do not launch the app using sudo. If Moonlight is running, its own preferences may be written when it closes; configure between sessions where possible.

## Backup and rollback

Back up before testing a new build. Backups may contain native private keys and Moonlight identity; keyring secrets are separate. Restore checks the versioned inventory, paths, types, sizes and hashes before writing to the actual configuration locations, including Flatpak Moonlight. If applying any file fails, files already changed are rolled back and the error reports that the previous settings were restored.

If both legacy and current Big Remote Play config directories exist, the migration preserves conflicting old files rather than deleting them. Keep those files until a maintainer or administrator confirms which version is needed.

## The game library does not list a game

The library lists only games that are really installed: a Steam game still downloading, a game on a disk that is not mounted, a Lutris game marked as not installed or a Heroic catalog entry is left out. **Add Manually…** adds any program by name and command. Where each launcher is read: [game library](game-library-detection.md).

## Moonlight opens on the wrong screen

**Connect → Image → Open on** chooses the screen on X11. On Wayland the desktop opens Moonlight on the screen in use: move the window to the screen you want and press Ctrl+Alt+Shift+X twice. The shared screen of the game PC is chosen there, in **Share**. See [several screens](moonlight-multi-monitor.md).
