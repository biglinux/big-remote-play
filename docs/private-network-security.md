# Private-network security

How Big Remote Play handles credentials, privileges and personal data for Tailscale, Headscale and ZeroTier. The repository-wide rules are in [AGENTS.md](../AGENTS.md); this document explains how the private-network code meets them and what it deliberately does not do.

## Two kinds of keys

| | Administrative credential | Provisioning key |
|---|---|---|
| Examples | ZeroTier API token, Tailscale API access token, Tailscale OAuth client, Headscale API key | Tailscale auth key, Headscale pre-auth key |
| Purpose | Lets Big Remote Play *manage* a network | Adds *one computer* to a network |
| Stored | Secret Service only, until removed | Never stored; shown once and forgotten |
| UI | Settings → **API access** | **Add device** creates it; **I have a key from the server owner** in the Headscale setup uses it |

The API access dialog refuses an auth key pasted into an API field (`tskey-auth-…`, `hskey-auth-…`) and explains the difference, because that is the most common mix-up. The [Headscale setup wizard](headscale-setup-wizard.md) refuses each kind in the other's field the same way, stores an API key it created or received only in the keyring, and shows a pre-auth key it creates for another device only behind **Copy** (one use, one hour).

A credential that replaces one already saved is tried first. When the provider refuses it, or cannot be reached, nothing is saved and the one in use stays; a Tailscale one that works but lacks a permission is accepted. The first credential is saved without a trial: **Test connection** checks it.

## Where secrets can and cannot be

- **Keyring:** `credentials.py` stores administrative credentials with attributes `provider/kind/id`. The ZeroTier token uses the attributes `zerotier/api_token/default`. Only a masked hint (`tskey-api-••••••••3FxQ`), the kind, the scope and the creation time go to `private_network/credentials.json` (0600).
- **No keyring at all:** only when D-Bus answers that nobody provides the Secret Service, or that it cannot start (Window Maker/wlmaker on BigLinux), secrets go to `private_network/secrets.json`: 0600 in a 0700 folder, written atomically, read only when owned by the user (looser modes are tightened first). A keyring that is locked or refuses a save (its prompt dismissed) never sends a secret there. A secret in the file is always newer than the keyring's, so a save that cannot remove the file's older copy fails. When a keyring appears, each secret replaces the keyring's value on its next read and leaves the file; the file is removed when empty. Backups leave it out for the same reason. Sunshine's password follows the same rule in `sunshine/api-password`, except that a file left by an older version may hold the older password: when it differs from the keyring's, the one Sunshine accepts is kept ([pairing requests](pairing-requests.md#without-any-system-keyring)).
- **Never in JSON settings, history or logs:** the connection history (`history/sessions.json`) and “Previous networks” (`private_network/history.json`) write an allowlist of non-secret fields. Tests assert that no credential appears in either file.
- **Never in argv:** a Tailscale auth key is written to a 0600 file under `$XDG_RUNTIME_DIR` and passed as `--auth-key=file:<path>`, then deleted. REST credentials travel only in HTTP headers of this process. No shipped shell helper accepts or forwards an API token.
- **Never followed through redirects:** `http.py` refuses 3xx responses, so an `Authorization` header is never replayed to another host. Only `https` is accepted, except `http` to a loopback address for a Headscale server on the same computer, which is asked directly and never through a proxy.
- **Never displayed again:** entry fields are never pre-filled, are cleared after saving, and use `Adw.PasswordEntryRow`. Status rows show only the masked hint.
- **Redacted everywhere text leaves the process:** `redaction.py` removes `tskey-*`, `hskey-*`, `Authorization` headers, credential-like JSON or dictionary members (`newPassword`, `client_secret`), `key=value` pairs, the value after options such as `--auth-key`, and the user and password of a URL. The application logger and its handlers install `RedactingFilter`, which formats the message (including `%s` arguments and tracebacks) before redacting it. API error details are additionally stripped of the exact credential that was sent, before they are shortened.

## Legacy plain-text files

Older installations may hold auth keys, Headscale API keys and Cloudflare API tokens in plain text in `private_network/history.json` and `private_network/private_network.json`, with mode 0644. On startup, three seconds after the window appears, `legacy.py`:

1. makes both files owner-only (0600) at once;
2. moves every legacy secret value into the keyring, labelled “Big Remote Play legacy …”, so nothing is lost, or into `secrets.json` when there is no keyring at all;
3. removes each value from the JSON file only after it was saved there.

If the keyring is locked or refuses, only the permissions change and the values stay where they were. A restore, which replaces `history.json`, runs the same migration first and stops if a value stays. The migration is idempotent and logs counts, never values. **Credentials that sat in a world-readable file should be treated as exposed: revoke them at the provider** (Tailscale admin console, ZeroTier Central, `headscale apikeys expire`, Cloudflare API tokens) and create new ones if needed.

## Privileges

Each privileged step is a single, explicit, PolicyKit-authorized command started by a person's click:

| Action | Command | Why |
|---|---|---|
| Start a VPN daemon | `pkexec /usr/share/big-remote-play/scripts/vpn-service-helper.sh start tailscaled` or `zerotier-one` (action `br.com.biglinux.remoteplay.vpn-service`, active local session only, no password); `pkexec /usr/bin/systemctl enable --now <unit>` when the helper is not installed | The helper accepts only `start`/`stop` and these two units, before running anything; see [ZeroTier and Tailscale without repeated passwords](zerotier-permissions.md) |
| Stop ZeroTier (**Stop** in its dialog, or the card's switch) | `pkexec …/vpn-service-helper.sh stop zerotier-one`; `pkexec /usr/bin/systemctl stop zerotier-one` without the helper | Same allowlist; confirmed first when other networks would disconnect. Tailscale and Headscale stop with `tailscale down` as the user |
| Host input priority | `pkexec /usr/share/big-remote-play/scripts/input-priority-helper.sh` (action `br.com.biglinux.remoteplay.input-priority`, active local session only, no password) | Only when the user cannot open `/dev/input`; reports pauses, never keys; see [host input priority](host-input-priority.md) |
| Tailscale operator | `pkexec /usr/bin/tailscale set --operator=$USER` | Only after the CLI refused an unprivileged command |
| ZeroTier user access | `pkexec /usr/bin/cat /var/lib/zerotier-one/authtoken.secret` | The token reaches this process through a pipe; the user writes `~/.zeroTierOneAuthToken` (0600) without following links |
| Join/leave ZeroTier before access was granted | `pkexec zerotier-cli join|leave <validated id>` | Only a 16-hex-digit Network ID reaches argv |
| Firewall | `pkexec configure_firewall.sh <base port>` | Confirmed first, listing every port and saying the rule is permanent; the web UI port is never opened. In firewalld the ports are added to the permanent and the running rules without a reload, which would drop rules that only run. Without firewalld and ufw it uses iptables, whose rules last until the computer restarts (the script says so). `--players <port>` opens only the TCP port of **Players** (48210 to 48219), offered from that page. Offered from **Share** when the read-only check (`host/firewall_check.py`: ufw's world-readable rule files, or unprivileged `firewall-cmd` zone queries) finds Sunshine's ports blocked; nothing is changed without this confirmation |
| Install a component | `pamac install --no-confirm <packages>` as the user (Pamac's own PolicyKit action), or without Pamac `pkexec install-components.sh <component ids>` | Only after **Install what's needed**; the helper accepts only known component ids and maps them to packages itself; no terminal, no password field |
| Headscale server on this computer | `pkexec headscale-server-helper.sh configure HOST · firewall · create-user NAME · create-apikey · status · unconfigure · hosts-pin HOST · hosts-unpin HOST` (action `br.com.biglinux.remoteplay.headscale-server`, administrator password, kept a few minutes, local active session only) | Only from **Set up the server** in the [Headscale wizard](headscale-setup-wizard.md). Arguments validated in the script; refuses when another program already serves ports 80/443; a Headscale or Caddy configuration it did not write is never changed; the original config is kept as `config.yaml.brp-backup`; a setup that fails puts back everything it changed; Caddy's configuration is checked as the `caddy` user; undoing the setup also closes the web ports it opened; Headscale stays on 127.0.0.1; the new API key leaves only through the pipe to the keyring |

A server on *another* computer is a guide with commands its administrator runs there ([VPS and Headscale](vps-headscale.md)); Big Remote Play never connects to it over SSH. A server on *this* computer uses the distribution's `headscale` and `caddy` packages through the reviewed helper above; no Cloudflare or other token is ever handled, and the page says before **Set up the server** that it opens the web ports (80 and 443) in the firewall.

## Input validation

- ZeroTier Network IDs: exactly 16 hexadecimal digits; Node IDs: 10.
- Server URLs: `https` origin, no user info, query or whitespace.
- Host addresses for probes, history and Moonlight: an IP literal or a DNS name, never beginning with `-`, never containing `/`, `@`, whitespace or control characters.
- Emails for invitations: a conservative pattern, checked before any request.
- API path segments are percent-encoded; `.` and `..` are refused.
- Every dynamic string (network, device, account, host names) is rendered with markup disabled. Toasts disable markup too.

## What is sent where

- **Nothing** is sent to Big Remote Play servers; there are none.
- Status comes from the local VPN clients. REST calls go only to the provider the person configured (`api.tailscale.com`, `api.zerotier.com` or `central.zerotier.com`, their own Headscale server).
- **Headscale setup**, only when the person uses the wizard: the public address is asked of STUN servers (`stun.cloudflare.com`, `stun.l.google.com`: a 20-byte request with no content) and, if UDP is blocked, of `1.1.1.1/cdn-cgi/trace` or `api.ipify.org`; only for **This computer**, cached 5 minutes. Domain checks send the name being checked to DNS-over-HTTPS at `cloudflare-dns.com` (falling back to `dns.google`). `upnpc -s` asks the local router its internet address. Caddy obtains the HTTPS certificate from Let's Encrypt. The server check contacts only the address typed.
- Connect contacts only addresses the VPN clients report, on the Sunshine HTTP port. The connection check page reads local interfaces only; public-address lookups remain the existing opt-in “IPv4/IPv6 Global” rows under Share.

## Reporting

Report a vulnerability privately through the [security policy](https://github.com/biglinux/big-remote-play/security/policy). Never attach real tokens, keys or unredacted history files to an issue.

## Pairing requests

Nothing is approved without the PIN the person types from the other screen, and the PIN goes only to this computer's Sunshine; see [pairing requests](pairing-requests.md#safety-rules).

While sharing, and right before a code is sent, Big Remote Play reads Sunshine's waiting pairing requests (`GET /api/pin`) with the credentials from the keyring and cancels the abandoned ones (`DELETE /api/pin` with a validated 32-hex `pairing_id`, the same call as Sunshine's web panel). A request counts as abandoned only when its address has fewer open TCP connections to Sunshine's HTTP port (read with `ss -tan`, no privileges) than it has requests; if the connections cannot be read, nothing is cancelled. Addresses are not logged.
