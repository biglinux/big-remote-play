"""Versioned, bounded and transactional backup/restore support.

The archive contains only regular files owned or deliberately managed by Big
Remote Play.  Secret Service values are never read here, and the files that
keep passwords on a computer without a keyring stay out of the archive;
restoring on a new computer may require signing in again.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import stat
import tarfile
import tempfile
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import IO, cast

from .secure_io import sync_directory

FORMAT_NAME = "big-remote-play-backup"
FORMAT_VERSION = 1
MAX_ARCHIVE_SIZE = 64 * 1024 * 1024
MAX_CONTENT_SIZE = 128 * 1024 * 1024
MAX_FILE_SIZE = 32 * 1024 * 1024
MAX_ENTRIES = 4096
# What the headers of one member may take: its name, attributes and sparse map.
MAX_HEADER_SIZE = 64 * 1024
# The whole unpacked stream: the contents, and a tar header with a long name per entry.
MAX_STREAM_SIZE = MAX_CONTENT_SIZE + MAX_ENTRIES * 4096


class BackupError(Exception):
    """A backup could not be created or restored safely."""


class BackupValidationError(BackupError):
    """The selected archive is invalid or outside the supported contract."""


@dataclass(frozen=True)
class BackupSummary:
    components: tuple[str, ...]
    file_count: int


@dataclass(frozen=True)
class _Entry:
    archive_path: str
    component: str
    relative_path: str
    data: bytes
    mode: int = 0o600


# Players: conversations are private and belong to the device key, which is never saved.
_TRANSIENT_TOP_LEVEL = frozenset({"logs", "audio-session.json", "players"})
# Files that belong to this computer: neither saved, restored nor removed. A
# restored certificate pin would fail every call to Sunshine, and a restored
# plain-text password would replace a newer one in the keyring.
_TRANSIENT_NAMES = frozenset({"sunshine.log", "sunshine.pid", "sunshine_cert.sha256", "api-password", "secrets.json"})
# Settings a person may keep as links to their own copies; the program writes through these.
_LINKABLE = frozenset({("application", "config.json"), ("sunshine", "sunshine.conf"), ("sunshine", "apps.json"), ("moonlight", "Moonlight.conf")})
_LEGACY_JSON_SECRET_KEYS = frozenset({"auth_key", "api_key", "cf_token"})


def _is_temporary_name(name: str) -> bool:
    """Also the copies of older settings (.previous, .corrupt-<time>), which can still hold a password."""
    return name in _TRANSIENT_NAMES or name.startswith((".config-", ".brp-backup-", ".brp-restore-", ".tmp-")) or name.endswith((".tmp", ".part", ".previous")) or ".corrupt-" in name


def _remove_json_secrets(value):
    if isinstance(value, dict):
        return {key: _remove_json_secrets(item) for key, item in value.items() if key not in _LEGACY_JSON_SECRET_KEYS}
    if isinstance(value, list):
        return [_remove_json_secrets(item) for item in value]
    return value


def _sanitized_data(component: str, relative: Path, data: bytes) -> bytes | None:
    """Remove known pre-keyring credentials from the copy, never the source."""
    relative_name = relative.as_posix()
    if component == "application" and relative_name == "zerotier/api_token.txt":
        return None
    if component == "application" and relative_name in {
        "private_network/history.json",
        "private_network/private_network.json",
    }:
        try:
            payload = _remove_json_secrets(json.loads(data.decode("utf-8")))
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            # An unreadable legacy file may contain a token. Omitting it is
            # safer than exporting bytes that cannot be inspected.
            return None
        return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if component == "sunshine" and relative_name == "sunshine.conf":
        try:
            lines = data.decode("utf-8").splitlines(keepends=True)
        except UnicodeError:
            return None
        kept = []
        for line in lines:
            key = line.split("=", 1)[0].strip() if "=" in line else ""
            if key not in {"sunshine_password", "credentials"}:
                kept.append(line)
        return "".join(kept).encode("utf-8")
    return data


def _safe_relative(name: str) -> PurePosixPath:
    if not name or "\\" in name or name.startswith("/"):
        raise BackupValidationError("The backup contains an invalid path.")
    path = PurePosixPath(name)
    if str(path) != name or any(part in ("", ".", "..") for part in path.parts):
        raise BackupValidationError("The backup contains an invalid path.")
    return path


def _iter_regular_files(root: Path, *, application: bool = False) -> Iterable[tuple[Path, Path]]:
    """Yield safe regular files below *root*, following no link but the ones in ``_LINKABLE``."""
    component = "application" if application else "sunshine"
    if not root.exists():
        return
    if root.is_symlink() or not root.is_dir():
        raise BackupError(f"The backup source is not a safe directory: {root}")
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        relative_dir = current_path.relative_to(root)
        kept_directories: list[str] = []
        for name in sorted(directories):
            child = current_path / name
            if child.is_symlink():
                continue
            if application and relative_dir == Path(".") and (name == "sunshine" or name in _TRANSIENT_TOP_LEVEL):
                continue
            if _is_temporary_name(name):
                continue
            kept_directories.append(name)
        directories[:] = kept_directories
        for name in sorted(files):
            source = current_path / name
            relative = source.relative_to(root)
            if application and relative.parts and relative.parts[0] in _TRANSIENT_TOP_LEVEL:
                continue
            if _is_temporary_name(name):
                continue
            if source.is_symlink() and ((component, relative.as_posix()) not in _LINKABLE or not source.exists()):
                continue
            try:
                file_mode = source.stat().st_mode
            except OSError as error:
                raise BackupError(f"Could not inspect {source}: {error}") from error
            if not stat.S_ISREG(file_mode):
                continue
            yield source, relative


class _BoundedStream:
    """The unpacked archive as ``tarfile`` reads it, refusing the lengths a hostile header claims.

    ``tarfile`` reads a long name, a pax record or a sparse map whole, at the
    size its header states, before the member can be checked.
    """

    def __init__(self, stream: gzip.GzipFile) -> None:
        self._stream = stream
        self._left = MAX_HEADER_SIZE

    def allow(self, size: int) -> None:
        """Let the next reads take ``size`` bytes in all."""
        self._left = size

    def read(self, size: int) -> bytes:
        if not 0 <= size <= self._left:
            raise BackupValidationError("The backup contains a header that is too large.")
        self._left -= size
        if self._stream.tell() + size > MAX_STREAM_SIZE:
            raise BackupValidationError("The uncompressed backup is too large.")
        return self._stream.read(size)

    def tell(self) -> int:
        return self._stream.tell()

    def seek(self, position: int) -> int:
        return self._stream.seek(position)


class BackupManager:
    """Create and restore the supported configuration bundle."""

    def __init__(self, config_dir: Path, sunshine_dir: Path, moonlight_file: Path | None, *, app_version: str = ""):
        self.config_dir = Path(config_dir)
        self.sunshine_dir = Path(sunshine_dir)
        self.moonlight_file = Path(moonlight_file) if moonlight_file is not None else None
        self.app_version = app_version

    def _source_entries(self, excluded: set[Path]) -> list[_Entry]:
        result: list[_Entry] = []
        sources = (
            ("application", self.config_dir, True),
            ("sunshine", self.sunshine_dir, False),
        )
        for component, root, is_application in sources:
            for source, relative in _iter_regular_files(root, application=is_application):
                if source.resolve() in excluded:
                    continue
                data = _sanitized_data(component, relative, source.read_bytes())
                if data is None:
                    continue
                if len(data) > MAX_FILE_SIZE:
                    raise BackupError(f"A settings file is too large to back up: {relative}")
                archive_path = f"{component}/{relative.as_posix()}"
                result.append(_Entry(archive_path, component, relative.as_posix(), data))
        moonlight = self.moonlight_file
        if moonlight is not None and moonlight.exists():
            if not moonlight.is_file():
                raise BackupError("The Moonlight configuration is not a regular file.")
            data = moonlight.read_bytes()
            if len(data) > MAX_FILE_SIZE:
                raise BackupError("The Moonlight configuration is too large to back up.")
            result.append(_Entry("moonlight/Moonlight.conf", "moonlight", "Moonlight.conf", data))
        if len(result) > MAX_ENTRIES or sum(len(entry.data) for entry in result) > MAX_CONTENT_SIZE:
            raise BackupError("The settings exceed the supported backup size.")
        return sorted(result, key=lambda entry: entry.archive_path)

    @staticmethod
    def _manifest(entries: list[_Entry], app_version: str) -> bytes:
        document = {
            "format": FORMAT_NAME,
            "version": FORMAT_VERSION,
            "created_at": datetime.now(UTC).isoformat(),
            "app_version": app_version,
            "components": sorted({entry.component for entry in entries}),
            "files": [
                {
                    "path": entry.archive_path,
                    "size": len(entry.data),
                    "sha256": hashlib.sha256(entry.data).hexdigest(),
                }
                for entry in entries
            ],
        }
        return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")

    @staticmethod
    def _add_bytes(archive: tarfile.TarFile, name: str, data: bytes) -> None:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = 0o600
        info.mtime = 0
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        archive.addfile(info, io.BytesIO(data))

    def create(self, destination: Path) -> BackupSummary:
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(prefix=".brp-backup-", dir=destination.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as output:
                entries = self._source_entries({temporary.resolve(), destination.resolve()})
                with tarfile.open(fileobj=output, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
                    self._add_bytes(archive, "manifest.json", self._manifest(entries, self.app_version))
                    for entry in entries:
                        self._add_bytes(archive, entry.archive_path, entry.data)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary, 0o600)
            # Never replace a known-good destination until the completed file
            # has passed the exact same validation used during restore.
            self.inspect(temporary)
            os.replace(temporary, destination)
            os.chmod(destination, 0o600)
            sync_directory(destination.parent)
            return BackupSummary(tuple(sorted({entry.component for entry in entries})), len(entries))
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _read_member(archive: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
        stream = archive.extractfile(member)
        if stream is None:
            raise BackupValidationError("A file in the backup could not be read.")
        with stream:
            data = stream.read()
        if len(data) != member.size:
            raise BackupValidationError("A file in the backup is incomplete.")
        return data

    def _read_archive(self, archive_path: Path) -> tuple[dict[str, bytes], bool]:
        try:
            archive_stat = archive_path.stat()
        except OSError as error:
            raise BackupValidationError(f"Could not open the backup: {error}") from error
        if not stat.S_ISREG(archive_stat.st_mode) or archive_stat.st_size > MAX_ARCHIVE_SIZE:
            raise BackupValidationError("The backup file is too large or is not a regular file.")
        files: dict[str, bytes] = {}
        total = 0
        seen: set[str] = set()
        try:
            with gzip.open(archive_path, "rb") as unpacked:
                stream = _BoundedStream(unpacked)
                with tarfile.open(fileobj=cast(IO[bytes], stream), mode="r:") as archive:
                    while (member := archive.next()) is not None:
                        # tarfile keeps every member with its own copy of the global attributes.
                        archive.members.clear()
                        if archive.pax_headers:
                            raise BackupValidationError("The backup contains global attributes.")
                        if len(seen) == MAX_ENTRIES + 64:
                            raise BackupValidationError("The backup has an unsupported number of entries.")
                        normalized = _safe_relative(member.name).as_posix()
                        if normalized in seen:
                            raise BackupValidationError("The backup contains duplicate paths.")
                        seen.add(normalized)
                        if not member.isdir():
                            if not member.isfile() or member.issparse():
                                raise BackupValidationError("The backup contains links or special files.")
                            if not 0 <= member.size <= MAX_FILE_SIZE:
                                raise BackupValidationError("The backup contains a file that is too large.")
                            total += member.size
                            if total > MAX_CONTENT_SIZE:
                                raise BackupValidationError("The uncompressed backup is too large.")
                            stream.allow(member.size)
                            files[normalized] = self._read_member(archive, member)
                        stream.allow(MAX_HEADER_SIZE)
        except (OSError, EOFError, ValueError, zlib.error, tarfile.TarError) as error:
            raise BackupValidationError(f"The backup archive is damaged: {error}") from error
        if not seen:
            raise BackupValidationError("The backup has an unsupported number of entries.")
        return files, "manifest.json" in files

    def _new_entries(self, files: dict[str, bytes]) -> list[_Entry]:
        try:
            manifest = json.loads(files.pop("manifest.json").decode("utf-8"))
        except (KeyError, UnicodeError, json.JSONDecodeError, RecursionError) as error:
            raise BackupValidationError("The backup manifest is missing or damaged.") from error
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT_NAME or manifest.get("version") != FORMAT_VERSION:
            raise BackupValidationError("This backup format or version is not supported.")
        declared_components = manifest.get("components")
        if not isinstance(declared_components, list) or any(component not in ("application", "sunshine", "moonlight") for component in declared_components):
            raise BackupValidationError("The backup component list is malformed.")
        inventory = manifest.get("files")
        if not isinstance(inventory, list) or len(inventory) != len(files):
            raise BackupValidationError("The backup inventory does not match its contents.")
        expected: dict[str, tuple[int, str]] = {}
        for item in inventory:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise BackupValidationError("The backup inventory is malformed.")
            path = _safe_relative(item["path"]).as_posix()
            if path in expected or not isinstance(item.get("size"), int) or not isinstance(item.get("sha256"), str):
                raise BackupValidationError("The backup inventory is malformed.")
            expected[path] = (item["size"], item["sha256"])
        if set(expected) != set(files):
            raise BackupValidationError("The backup inventory does not match its contents.")
        entries: list[_Entry] = []
        components: set[str] = set()
        for name, data in files.items():
            parts = PurePosixPath(name).parts
            if len(parts) < 2 or parts[0] not in {"application", "sunshine", "moonlight"}:
                raise BackupValidationError("The backup contains an unknown component.")
            if parts[0] == "application" and (parts[1] == "sunshine" or parts[1] in _TRANSIENT_TOP_LEVEL):
                raise BackupValidationError("The backup contains an overlapping or transient application path.")
            if parts[0] == "moonlight" and tuple(parts[1:]) != ("Moonlight.conf",):
                raise BackupValidationError("The backup contains an unexpected Moonlight file.")
            size, digest = expected[name]
            if size != len(data) or digest != hashlib.sha256(data).hexdigest():
                raise BackupValidationError("The backup failed its integrity check.")
            components.add(parts[0])
            if any(_is_temporary_name(part) for part in parts[1:]):
                continue  # an older backup could hold these; the ones on this computer stay
            relative = PurePosixPath(*parts[1:]).as_posix()
            if _sanitized_data(parts[0], Path(relative), data) != data:
                raise BackupValidationError("The backup contains a plaintext credential.")
            entries.append(_Entry(name, parts[0], relative, data))
        if sorted(set(declared_components)) != sorted(components):
            raise BackupValidationError("The backup component list does not match its contents.")
        if not entries:
            raise BackupValidationError("The backup contains no settings.")
        return entries

    def _legacy_entries(self, files: dict[str, bytes]) -> list[_Entry]:
        """Map archives produced before the manifest format to safe namespaces."""
        config_root = self.config_dir.name
        sunshine_root = self.sunshine_dir.name
        moonlight_root = self.moonlight_file.parent.name if self.moonlight_file is not None else "Moonlight Game Streaming Project"
        if len({config_root, sunshine_root, moonlight_root}) != 3:
            raise BackupValidationError("Legacy backup namespaces are ambiguous on this system.")
        merged: dict[tuple[str, str], bytes] = {}
        recognized = False
        for name, data in files.items():
            parts = PurePosixPath(name).parts
            if len(parts) < 2:
                continue
            root, relative_parts = parts[0], parts[1:]
            component = ""
            if root == config_root:
                recognized = True
                if relative_parts[0] == "sunshine":
                    component, relative_parts = "sunshine", relative_parts[1:]
                else:
                    component = "application"
            elif root == sunshine_root:
                recognized = True
                component = "sunshine"
            elif root == moonlight_root:
                recognized = True
                if tuple(relative_parts) != ("Moonlight.conf",):
                    continue
                component = "moonlight"
            else:
                raise BackupValidationError("This file is not a Big Remote Play backup.")
            if not relative_parts:
                continue
            relative = PurePosixPath(*relative_parts).as_posix()
            if component == "application" and relative.split("/", 1)[0] in _TRANSIENT_TOP_LEVEL:
                continue
            if any(_is_temporary_name(part) for part in relative_parts):
                continue
            sanitized = _sanitized_data(component, Path(relative), data)
            if sanitized is None:
                continue
            key = (component, relative)
            previous = merged.get(key)
            if previous is not None and previous != sanitized:
                raise BackupValidationError("The legacy backup contains conflicting duplicate settings.")
            merged[key] = sanitized
        if not recognized or not merged:
            raise BackupValidationError("This file is not a Big Remote Play backup.")
        return [_Entry(f"{component}/{relative}", component, relative, data) for (component, relative), data in sorted(merged.items())]

    def inspect(self, archive_path: Path) -> BackupSummary:
        files, modern = self._read_archive(Path(archive_path))
        entries = self._new_entries(files) if modern else self._legacy_entries(files)
        return BackupSummary(tuple(sorted({entry.component for entry in entries})), len(entries))

    @staticmethod
    def _assert_safe_root(root: Path) -> None:
        if root.is_symlink():
            raise BackupError(f"A restore destination is a symbolic link: {root}")

    def _current_files(self, component: str) -> dict[str, Path]:
        if component == "moonlight":
            if self.moonlight_file is not None and self.moonlight_file.exists():
                if not self.moonlight_file.is_file():
                    raise BackupError("The Moonlight destination is not a regular file.")
                return {"Moonlight.conf": self.moonlight_file}
            return {}
        root = self.config_dir if component == "application" else self.sunshine_dir
        return {relative.as_posix(): source for source, relative in _iter_regular_files(root, application=component == "application")}

    def _target(self, component: str, relative: str) -> Path:
        relative_path = _safe_relative(relative)
        if component == "moonlight":
            if self.moonlight_file is None or relative != "Moonlight.conf":
                raise BackupError("Moonlight is not available as a restore destination.")
            return self.moonlight_file.parent.resolve() / self.moonlight_file.name  # Moonlight's own folder, which a person may link
        root = self.config_dir if component == "application" else self.sunshine_dir
        return root.joinpath(*relative_path.parts)

    @staticmethod
    def _atomic_write(target: Path, data: bytes, mode: int = 0o600) -> None:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary_name = tempfile.mkstemp(prefix=".brp-restore-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary_name, mode)
            os.replace(temporary_name, target)
            sync_directory(target.parent)
        finally:
            Path(temporary_name).unlink(missing_ok=True)

    def restore(self, archive_path: Path) -> BackupSummary:
        files, modern = self._read_archive(Path(archive_path))
        entries = self._new_entries(files) if modern else self._legacy_entries(files)
        components = tuple(sorted({entry.component for entry in entries}))
        for component in components:
            if component != "moonlight":
                self._assert_safe_root(self.config_dir if component == "application" else self.sunshine_dir)

        desired = {(entry.component, entry.relative_path): entry for entry in entries}
        current: dict[tuple[str, str], Path] = {}
        for component in components:
            current.update({(component, relative): path for relative, path in self._current_files(component).items()})
        affected = set(current) | set(desired)
        snapshots: dict[tuple[str, str], tuple[bytes, int] | None] = {}
        targets: dict[tuple[str, str], Path] = {}
        snapshot_size = 0

        links = [key for key in _LINKABLE if key[0] in components and self._target(*key).is_symlink()]
        # Of several links to one file, the one the archive holds names it.
        linked = {self._target(*key).resolve(): key for key in sorted(links, key=lambda key: (key in desired, key))}

        # Complete every read and path check before the first mutation.
        for key in sorted(affected):
            path = self._target(*key)
            if path.is_symlink() and key not in desired:
                continue  # an archive without it says nothing: older versions left links out
            link = linked.get(path.resolve(), key)
            if link != key and (link in desired or key not in desired):
                continue  # the same file as that link's, which is restored under the link's name
            target = targets[key] = path.resolve() if key in _LINKABLE and path.is_symlink() else path
            if target.exists():
                if target.is_symlink() or not target.is_file():
                    raise BackupError(f"A restore target is not a regular file: {target}")
                data = target.read_bytes()
                snapshot_size += len(data)
                if len(data) > MAX_FILE_SIZE or snapshot_size > MAX_CONTENT_SIZE:
                    raise BackupError("The current settings are too large to restore transactionally.")
                if key not in desired and _sanitized_data(key[0], Path(key[1]), data) is None:
                    continue  # create leaves it out, so its absence says nothing
                snapshots[key] = (data, stat.S_IMODE(target.stat().st_mode))
            else:
                snapshots[key] = None
            root = {"application": self.config_dir, "sunshine": self.sunshine_dir}.get(key[0], path.parent)
            for parent in path.parents:
                if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                    raise BackupError(f"A restore parent is unsafe: {parent}")
                if parent == root:
                    break

        changed: list[tuple[str, str]] = []
        try:
            for key in sorted(snapshots):
                target = targets[key]
                changed.append(key)
                if key in desired:
                    self._atomic_write(target, desired[key].data)
                elif target.exists():
                    target.unlink()
                    sync_directory(target.parent)
        except Exception as error:
            rollback_errors: list[str] = []
            for key in reversed(changed):
                target = targets[key]
                try:
                    original = snapshots[key]
                    if original is None:
                        target.unlink(missing_ok=True)
                    else:
                        self._atomic_write(target, original[0], original[1])
                except Exception as rollback_error:  # pragma: no cover  # noqa: BLE001 - every other file is still put back
                    rollback_errors.append(str(rollback_error))
            if rollback_errors:
                raise BackupError(f"Restore failed and rollback was incomplete: {error}; {'; '.join(rollback_errors)}") from error
            raise BackupError(f"Restore failed; the previous settings were restored: {error}") from error
        return BackupSummary(components, len(entries))
