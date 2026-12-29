# Backup and restore

This document records the production contract implemented by
`utils/backup_restore.py`. The GTK window chooses files and reports progress;
the utility module owns archive validation, atomic writes and rollback.

## Storage inventory and ownership

| Data | Location | Backup | Restore behavior |
|---|---|---:|---|
| Big Remote Play settings | `$XDG_CONFIG_HOME/big-remote-play/config.json` | Yes | Replaces the backed-up application scope |
| Selected VPN and non-secret network/account metadata | Files below the Big Remote Play configuration directory | Yes | Restored; a new machine may require sign-in again |
| The Sunshine settings Big Remote Play manages (`sunshine.conf` and the other files in its folder) | `big-remote-play/sunshine/` | Yes | Separate `sunshine/` namespace; never duplicated |
| Sunshine's own data: its application list, paired devices and the certificate it serves | `$XDG_CONFIG_HOME/sunshine/` | No | Untouched; after a restore on another computer, pair devices again |
| The pin of Sunshine's certificate on this computer (`sunshine_cert.sha256`) | `big-remote-play/sunshine/` | No | Kept; a pin in an older archive is not applied |
| Moonlight configuration, identity and paired hosts | The native or Flatpak `Moonlight.conf` actually selected by Moonlight support code | Yes | Only that file, in `moonlight/Moonlight.conf` |
| Players: the people, groups and messages of this computer | `big-remote-play/players/` | No | Kept; they belong to this computer's own key, which is never saved. On another computer, invite your players again |
| Application logs | `big-remote-play/logs/` | No | Preserved during restore |
| Runtime audio state, PID/log and temporary files | App/Sunshine runtime paths | No | Preserved or regenerated |
| Copies the application sets aside (`*.previous`, `*.corrupt-*`) | Beside the file they came from | No | Kept; one in an older archive is not applied |
| Sunshine password, VPN API tokens and auth keys | Secret Service/keyring; without a keyring, `sunshine/api-password` and `private_network/secrets.json` below the configuration directory | No | Never read by backup; the ones on this computer are kept, one in an older archive is not applied, and reauthentication may be required |
| General Moonlight directory contents other than `Moonlight.conf` | Moonlight-owned directory | No | Never copied or removed |
| Caches | User cache directory | No | Never restored |

The archive itself may contain private certificates and pairing identity. It is
created mode `0600` and must still be stored as a secret. Sunshine runs the
commands its restored settings name, so the restore dialog asks for a backup the
person made: one from someone else can run programs on this computer.

## Versioned archive contract

New archives contain `manifest.json`, `application/`, `sunshine/` and, when
present, `moonlight/Moonlight.conf`. The manifest records the format/version,
application version, UTC creation time, components, sizes and SHA-256 hashes.
Files are added once, in stable namespace order. `config.json`,
`sunshine.conf`, `apps.json` and `Moonlight.conf` may be links, as people who
keep their settings elsewhere make them: the file each one points to is
archived, and a restore writes that file and keeps the link. Moonlight's own
folder may be a link too. Every other link, a linked folder, and devices,
sockets and other special files are never followed or archived.

Pre-keyring plaintext is handled defensively too: the obsolete ZeroTier token
file is excluded, legacy auth/API fields are removed from the archived JSON
copy, and obsolete Sunshine password/credential lines are removed from the
archived `sunshine.conf`. Malformed legacy files that cannot be inspected are
omitted. The live source file is never modified by creating a backup.

A restore replaces those files, so it first moves the plaintext secrets still in
them to the keyring or, without any, to the owner-only files above. A keyring
that is locked or refuses them stops the restore before any setting is replaced;
a secret already moved stays in its new place.

Creation uses a random owner-only file beside the chosen destination, flushes
it, validates the completed archive with the restore parser, atomically replaces
the destination and flushes the parent directory. A failure leaves an existing
destination untouched.

## Restore validation and transaction

Before changing settings, restore verifies that the input is a regular gzip tar
within the compressed limit, bounds entry count, header size, individual size and
total uncompressed size while it reads, and rejects:

- absolute, non-normalized, traversal and backslash paths;
- duplicate names, unknown components and overlapping namespaces;
- symbolic/hard links, sparse files, devices and other special members;
- global pax attributes, which `tarfile` copies into every member;
- missing/malformed manifests, unsupported versions, unexpected files and hash
  or size mismatches;
- symbolic-link destinations, except the four settings files above, and
  non-directory ones.

Every affected current file is read before the first mutation. The restore then
atomically replaces files and removes obsolete files within each component in
the archive. If any operation fails, all changes already applied are rolled back
from the in-memory snapshot. A file that one of the four links points to is
never removed: archives made by older versions left linked files out.
Runtime/log exclusions and components absent from the archive remain untouched.
The pages save nothing while a restore runs, and a successful one closes the
application, so no stale in-memory setting can overwrite the restored files.

Legacy archives created by earlier Big Remote Play versions remain supported.
Their old top-level directories are mapped into the new namespaces, duplicate
Sunshine files are accepted only when their bytes agree, and transient legacy
content is ignored. Ambiguous namespaces, conflicting duplicates and guessed
Moonlight locations are rejected.

## Defaults and Clear Everything

**Restore Defaults** replaces `config.json` with the complete canonical default
object, removing unknown/obsolete keys. It also clears the selected VPN choice,
removes the Big Remote Play-managed Sunshine preferences and removes only the
Moonlight streaming keys managed by this app. Moonlight pairing and identity
are preserved.

**Clear Everything** has two destructive confirmations. It removes Big Remote
Play's Secret Service entries first, then its configuration, caches and
histories. A keyring that is locked or refuses stops it before any file is
removed; only a session without any Secret Service goes on without it. It does
not delete Moonlight's directory: only managed streaming preferences are reset,
so an external application's identity and paired hosts are not destroyed.
It also ends **Start with the session**, whose settings point into the removed
folder.

## Portability

Hardware-specific host/client choices can be restored to a different computer,
but their existing consumers must validate displays, encoders and devices at
use time and fall back when unavailable. Restore does not invent replacements or
silently rewrite the backup. Secret Service values are intentionally not
portable, so restored credential metadata may lead to a new sign-in prompt.
