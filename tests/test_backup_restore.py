"""Hermetic behavioral coverage for the backup/restore boundary."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import stat
import tarfile
import tracemalloc
from contextlib import contextmanager
from pathlib import Path

import pytest

from big_remote_play.utils import backup_restore
from big_remote_play.utils.backup_restore import BackupError, BackupManager, BackupValidationError


def manager(tmp_path: Path) -> BackupManager:
    return BackupManager(
        tmp_path / "config" / "big-remote-play",
        tmp_path / "config" / "big-remote-play" / "sunshine",
        tmp_path / "moonlight" / "Moonlight.conf",
        app_version="test",
    )


def add_file(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    archive.addfile(info, io.BytesIO(data))


def test_round_trip_uses_namespaces_replaces_scope_and_skips_transient_data(tmp_path):
    backup = manager(tmp_path)
    backup.config_dir.mkdir(parents=True)
    backup.sunshine_dir.mkdir()
    backup.moonlight_file.parent.mkdir()
    (backup.config_dir / "config.json").write_text('{"theme":"gamer"}')
    (backup.config_dir / "vpn_choice.json").write_text('{"vpn_provider":"tailscale"}')
    (backup.config_dir / "private_network").mkdir()
    (backup.config_dir / "private_network" / "history.json").write_text('{"history":[{"name":"keep","auth_key":"NEVER_EXPORT"}]}')
    (backup.config_dir / "zerotier").mkdir()
    (backup.config_dir / "zerotier" / "api_token.txt").write_text("NEVER_EXPORT")
    (backup.config_dir / "audio-session.json").write_text("runtime")
    (backup.config_dir / "logs").mkdir()
    (backup.config_dir / "logs" / "app.log").write_text("private log")
    (backup.config_dir / "players").mkdir()
    (backup.config_dir / "players" / "players.db").write_text("conversations NEVER_EXPORT")
    (backup.sunshine_dir / "sunshine.conf").write_text("port = 50000\nsunshine_password = NEVER_EXPORT\n")
    (backup.sunshine_dir / "sunshine.log").write_text("runtime log")
    (backup.sunshine_dir / "ignored-link").symlink_to(backup.config_dir / "config.json")
    backup.moonlight_file.write_text("[General]\nfps=120\n[hosts]\n1\\uniqueId=KEEP\n")

    archive = tmp_path / "settings.tar.gz"
    summary = backup.create(archive)
    assert summary.components == ("application", "moonlight", "sunshine")
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    with tarfile.open(archive) as handle:
        names = handle.getnames()
        assert names.count("sunshine/sunshine.conf") == 1
        assert "application/config.json" in names and "moonlight/Moonlight.conf" in names
        assert not any("logs" in name or "players" in name or "audio-session" in name or "sunshine.log" in name or "ignored-link" in name for name in names)
        assert "application/zerotier/api_token.txt" not in names
        archived_bytes = b"".join(handle.extractfile(member).read() for member in handle.getmembers() if member.isfile())
        assert b"NEVER_EXPORT" not in archived_bytes

    (backup.config_dir / "config.json").write_text("changed")
    (backup.config_dir / "obsolete.json").write_text("remove me")
    (backup.sunshine_dir / "obsolete.conf").write_text("remove me")
    backup.moonlight_file.write_text("changed")
    backup.restore(archive)

    assert json.loads((backup.config_dir / "config.json").read_text()) == {"theme": "gamer"}
    assert not (backup.config_dir / "obsolete.json").exists()
    assert not (backup.sunshine_dir / "obsolete.conf").exists()
    assert (backup.config_dir / "audio-session.json").read_text() == "runtime"
    assert (backup.config_dir / "players" / "players.db").exists()
    assert "uniqueId=KEEP" in backup.moonlight_file.read_text()


@pytest.mark.parametrize("name", ["big-remote-play/../escaped", "/absolute", "big-remote-play\\outside"])
def test_legacy_restore_rejects_path_traversal_and_absolute_paths(tmp_path, name):
    archive = tmp_path / "hostile.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        add_file(handle, name, b"owned")
    with pytest.raises(BackupValidationError):
        manager(tmp_path).restore(archive)
    assert not (tmp_path / "escaped").exists()


def test_restore_rejects_links_duplicates_and_unknown_roots(tmp_path):
    backup = manager(tmp_path)
    for kind in ("link", "duplicate", "unknown"):
        archive = tmp_path / f"{kind}.tar.gz"
        with tarfile.open(archive, "w:gz") as handle:
            if kind == "link":
                info = tarfile.TarInfo("big-remote-play/link")
                info.type = tarfile.SYMTYPE
                info.linkname = "/tmp/outside"
                handle.addfile(info)
            elif kind == "duplicate":
                add_file(handle, "big-remote-play/config.json", b"{}")
                add_file(handle, "big-remote-play/config.json", b"{}")
            else:
                add_file(handle, "some-other-app/config.json", b"{}")
        with pytest.raises(BackupValidationError):
            backup.restore(archive)


def test_integrity_mismatch_is_rejected_before_current_settings_change(tmp_path):
    backup = manager(tmp_path)
    backup.config_dir.mkdir(parents=True)
    config = backup.config_dir / "config.json"
    config.write_text("original")
    valid = tmp_path / "valid.tar.gz"
    backup.create(valid)

    damaged = tmp_path / "damaged.tar.gz"
    with tarfile.open(valid, "r:gz") as source, tarfile.open(damaged, "w:gz") as target:
        for member in source.getmembers():
            data = source.extractfile(member).read() if member.isfile() else b""
            if member.name == "application/config.json":
                data = b"tampered"
            add_file(target, member.name, data)
    config.write_text("current")
    with pytest.raises(BackupValidationError):
        backup.restore(damaged)
    assert config.read_text() == "current"


def test_structurally_valid_archive_still_cannot_restore_a_plaintext_credential(tmp_path):
    data = b"SECRET_TOKEN"
    path = "application/zerotier/api_token.txt"
    manifest = json.dumps(
        {
            "format": "big-remote-play-backup",
            "version": 1,
            "created_at": "2026-01-01T00:00:00+00:00",
            "app_version": "test",
            "components": ["application"],
            "files": [{"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}],
        }
    ).encode()
    archive = tmp_path / "plaintext-secret.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        add_file(handle, "manifest.json", manifest)
        add_file(handle, path, data)
    with pytest.raises(BackupValidationError, match="plaintext credential"):
        manager(tmp_path).restore(archive)
    assert not (manager(tmp_path).config_dir / "zerotier" / "api_token.txt").exists()


def test_restore_rolls_back_every_changed_file_after_a_write_failure(tmp_path, monkeypatch):
    backup = manager(tmp_path)
    backup.config_dir.mkdir(parents=True)
    first, second = backup.config_dir / "a.json", backup.config_dir / "b.json"
    first.write_text("new a")
    second.write_text("new b")
    archive = tmp_path / "settings.tar.gz"
    backup.create(archive)
    first.write_text("old a")
    second.write_text("old b")

    real_write = backup._atomic_write
    calls = 0

    def fail_second(target, data, mode=0o600):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full")
        return real_write(target, data, mode)

    monkeypatch.setattr(backup, "_atomic_write", fail_second)
    with pytest.raises(BackupError, match="previous settings were restored"):
        backup.restore(archive)
    assert first.read_text() == "old a" and second.read_text() == "old b"


def test_interrupted_backup_never_replaces_an_existing_archive(tmp_path, monkeypatch):
    backup = manager(tmp_path)
    backup.config_dir.mkdir(parents=True)
    (backup.config_dir / "config.json").write_text("settings")
    destination = tmp_path / "settings.tar.gz"
    destination.write_bytes(b"known-good")

    monkeypatch.setattr(backup, "inspect", lambda _path: (_ for _ in ()).throw(BackupValidationError("incomplete")))
    with pytest.raises(BackupValidationError):
        backup.create(destination)
    assert destination.read_bytes() == b"known-good"
    assert not list(tmp_path.glob(".brp-backup-*"))


def test_legacy_archive_is_migrated_without_duplicate_sunshine_content(tmp_path):
    backup = manager(tmp_path)
    archive = tmp_path / "legacy.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        add_file(handle, "big-remote-play/config.json", b"{}")
        add_file(handle, "big-remote-play/sunshine/sunshine.conf", b"port = 1")
        add_file(handle, "sunshine/sunshine.conf", b"port = 1")
        add_file(handle, "Moonlight/Moonlight.conf", b"[General]\nfps=60\n")
    # The actual Moonlight parent is named "moonlight" here, so an unrelated
    # legacy root must be rejected instead of guessed.
    with pytest.raises(BackupValidationError):
        backup.restore(archive)

    compatible = tmp_path / "legacy-compatible.tar.gz"
    with tarfile.open(compatible, "w:gz") as handle:
        add_file(handle, "big-remote-play/config.json", b"{}")
        add_file(handle, "big-remote-play/sunshine/sunshine.conf", b"port = 1")
        add_file(handle, "sunshine/sunshine.conf", b"port = 1")
        add_file(handle, "moonlight/Moonlight.conf", b"[General]\nfps=60\n")
    backup.restore(compatible)
    assert (backup.sunshine_dir / "sunshine.conf").read_text() == "port = 1"
    assert backup.moonlight_file.read_text().endswith("fps=60\n")


def test_reset_defaults_removes_unknown_keys(fake_home):
    from big_remote_play.utils.config import Config

    config = Config()
    config.config = {"obsolete": True, "theme": "dark"}
    assert config.save() and config.reset_defaults()
    assert "obsolete" not in json.loads(config.config_file.read_text())


def test_sunshines_certificate_pin_is_neither_saved_nor_restored(tmp_path):
    """The pin trusts the certificate Sunshine has on this computer, which the
    backup does not hold: restored elsewhere, or after a new certificate, it
    made every Sunshine API call fail (pairing, PIN entry)."""
    backup = manager(tmp_path)
    backup.config_dir.mkdir(parents=True)
    backup.sunshine_dir.mkdir()
    (backup.config_dir / "config.json").write_text("{}")
    (backup.sunshine_dir / "sunshine.conf").write_text("port = 47989\n")
    (backup.sunshine_dir / "sunshine_cert.sha256").write_text("aa" * 32)
    archive = tmp_path / "settings.tar.gz"
    backup.create(archive)
    with tarfile.open(archive) as handle:
        assert "sunshine/sunshine_cert.sha256" not in handle.getnames()

    # An archive made before the pin was left out still restores; its pin is
    # not applied, and this computer's own pin (its certificate) stays.
    older = tmp_path / "older.tar.gz"
    pin = b"bb" * 32
    with tarfile.open(archive) as source, tarfile.open(older, "w:gz") as target:
        for member in source.getmembers():
            data = source.extractfile(member).read()
            if member.name == "manifest.json":
                manifest = json.loads(data)
                manifest["files"].append({"path": "sunshine/sunshine_cert.sha256", "size": len(pin), "sha256": hashlib.sha256(pin).hexdigest()})
                data = json.dumps(manifest).encode()
            add_file(target, member.name, data)
        add_file(target, "sunshine/sunshine_cert.sha256", pin)
    backup.restore(older)
    assert (backup.sunshine_dir / "sunshine.conf").read_text() == "port = 47989\n"
    assert (backup.sunshine_dir / "sunshine_cert.sha256").read_text() == "aa" * 32


def plain_text_secrets(backup: BackupManager) -> dict[Path, str]:
    private = backup.config_dir / "private_network"
    return {
        backup.sunshine_dir / "api-password": "NEVER_EXPORT 1",
        private / "secrets.json": "NEVER_EXPORT 2",
        backup.sunshine_dir / "sunshine.conf.previous": "sunshine_password = NEVER_EXPORT",
        private / "secrets.json.corrupt-1700000000": "NEVER_EXPORT 3",
        private / ".tmp-abc": "NEVER_EXPORT 4",
        backup.config_dir / "zerotier" / "api_token.txt": "NEVER_EXPORT 5",
        private / "history.json": "{NEVER_EXPORT",
    }


def settings(backup: BackupManager, files: dict[Path, str]) -> None:
    for path, text in {backup.config_dir / "config.json": "{}", backup.sunshine_dir / "sunshine.conf": "port = 1\n", **files}.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_backup_leaves_plain_text_passwords_out(tmp_path):
    backup = manager(tmp_path)
    settings(backup, plain_text_secrets(backup))
    backup.create(tmp_path / "settings.tar.gz")
    with tarfile.open(tmp_path / "settings.tar.gz") as handle:
        members = {member.name: handle.extractfile(member).read() for member in handle.getmembers()}
    assert set(members) == {"manifest.json", "application/config.json", "sunshine/sunshine.conf"}
    assert b"NEVER_EXPORT" not in b"".join(members.values())


def test_restore_keeps_files_backups_omit(tmp_path):
    """Made on a computer with a keyring, restored on one that has the only copy in files."""
    backup = manager(tmp_path)
    settings(backup, {})
    backup.create(tmp_path / "settings.tar.gz")
    secrets = plain_text_secrets(backup)
    settings(backup, secrets)
    backup.restore(tmp_path / "settings.tar.gz")
    assert {path: path.read_text() for path in secrets} == secrets


def test_restore_writes_through_no_link_inside_the_settings(tmp_path):
    backup = manager(tmp_path)
    settings(backup, {backup.config_dir / "covers" / "small" / "a.png": "saved"})
    backup.create(tmp_path / "settings.tar.gz")
    shutil.rmtree(backup.config_dir / "covers")
    outside = tmp_path / "outside"
    (outside / "small").mkdir(parents=True)
    (backup.config_dir / "covers").symlink_to(outside)
    with pytest.raises(BackupError):
        backup.restore(tmp_path / "settings.tar.gz")
    assert list((outside / "small").iterdir()) == []


def test_linked_settings_are_saved_and_restored_through_their_links(tmp_path):
    """A person who keeps these files with their other dotfiles."""
    backup = manager(tmp_path)
    settings(backup, {backup.moonlight_file: "[General]\nfps=60\n"})
    links = {}
    for path in (backup.config_dir / "config.json", backup.sunshine_dir / "sunshine.conf", backup.moonlight_file):
        copy = tmp_path / "dotfiles" / path.name
        copy.parent.mkdir(exist_ok=True)
        shutil.move(path, copy)
        path.symlink_to(copy)
        links[path] = copy.read_text()
    assert backup.create(tmp_path / "settings.tar.gz").file_count == 3
    for path in links:
        path.write_text("changed")
    backup.restore(tmp_path / "settings.tar.gz")
    assert all(path.is_symlink() for path in links) and {path: path.read_text() for path in links} == links


def test_an_archive_without_a_linked_file_leaves_it(tmp_path):
    """Older versions left linked files out of the archive without a word."""
    backup = manager(tmp_path)
    settings(backup, {})
    copy = shutil.move(backup.config_dir / "config.json", tmp_path / "dotfiles.json")
    archive = write_archive(tmp_path / "old.tar.gz", modern({"application/guest_history.json": b"{}"}))
    (backup.config_dir / "config.json").symlink_to(copy)
    backup.restore(archive)
    assert (backup.config_dir / "config.json").is_symlink() and copy.exists()
    assert (backup.config_dir / "guest_history.json").exists()


@pytest.mark.parametrize("archived", [True, False])
def test_a_link_to_a_file_beside_it_keeps_the_file(tmp_path, archived):
    backup = manager(tmp_path)
    library = backup.sunshine_dir / "apps.json"
    settings(backup, {library: "saved"} if archived else {})
    backup.create(tmp_path / "settings.tar.gz")
    beside = library.with_name("apps.work.json")
    beside.write_text("later")
    library.unlink(missing_ok=True)
    library.symlink_to(beside.name)
    backup.restore(tmp_path / "settings.tar.gz")
    assert library.is_symlink() and beside.read_text() == ("saved" if archived else "later")


def test_a_link_and_the_file_beside_it_come_back_as_the_link_said(tmp_path):
    backup = manager(tmp_path)
    settings(backup, {backup.sunshine_dir / "apps.json": "link", backup.sunshine_dir / "apps.work.json": "other"})
    backup.create(tmp_path / "settings.tar.gz")
    (backup.sunshine_dir / "apps.json").unlink()
    (backup.sunshine_dir / "apps.json").symlink_to("apps.work.json")
    backup.restore(tmp_path / "settings.tar.gz")
    assert (backup.sunshine_dir / "apps.work.json").read_text() == "link"


def test_settings_too_large_to_undo_stay(tmp_path, monkeypatch):
    backup = manager(tmp_path)
    archive = write_archive(tmp_path / "valid.tar.gz", modern(CONFIG))
    settings(backup, {backup.config_dir / "config.json": "x" * 2000})
    monkeypatch.setattr(backup_restore, "MAX_FILE_SIZE", 1000)
    with pytest.raises(BackupError, match="too large to restore"):
        backup.restore(archive)
    assert (backup.config_dir / "config.json").stat().st_size == 2000


def test_ambiguous_old_folder_names_refused(tmp_path):
    backup = BackupManager(tmp_path / "a" / "same", tmp_path / "b" / "same", None)
    with pytest.raises(BackupValidationError, match="ambiguous"):
        backup.restore(write_archive(tmp_path / "old.tar.gz", {"same/config.json": b"{}"}))


@pytest.mark.parametrize("archived", ["apps.json", "sunshine.conf"])
def test_two_links_to_one_file_take_the_archived_one(tmp_path, archived):
    backup = manager(tmp_path)
    backup.sunshine_dir.mkdir(parents=True)
    (backup.sunshine_dir / "shared").write_text("before")
    for name in ("apps.json", "sunshine.conf"):
        (backup.sunshine_dir / name).symlink_to("shared")
    backup.restore(write_archive(tmp_path / "a.tar.gz", modern({f"sunshine/{archived}": b"link", "sunshine/shared": b"other"})))
    assert (backup.sunshine_dir / archived).read_text() == "link"


def test_restore_accepts_settings_kept_behind_a_link(tmp_path):
    """A person who keeps ~/.config on another disk restores as anyone else."""
    (tmp_path / "disk").mkdir()
    (tmp_path / "config").symlink_to(tmp_path / "disk")
    backup = manager(tmp_path)
    settings(backup, {})
    backup.create(tmp_path / "settings.tar.gz")
    backup.restore(tmp_path / "settings.tar.gz")


@pytest.mark.parametrize("linked", ["moonlight", "config"])
def test_moonlight_settings_restore_behind_a_linked_folder(tmp_path, linked):
    """Its folder linked with other dotfiles, or ~/.config on another disk where Moonlight never ran."""
    (tmp_path / "disk").mkdir()
    (tmp_path / linked).symlink_to(tmp_path / "disk")
    config = tmp_path / "config" / "big-remote-play"
    folder = tmp_path / "moonlight" if linked == "moonlight" else tmp_path / "config" / "Moonlight"
    backup = BackupManager(config, config / "sunshine", folder / "Moonlight.conf")
    backup.restore(write_archive(tmp_path / "settings.tar.gz", modern({"moonlight/Moonlight.conf": b"[General]\n"})))
    assert (folder / "Moonlight.conf").read_text() == "[General]\n" and (tmp_path / linked).is_symlink()


def modern(entries: dict[str, bytes], **changes) -> dict[str, bytes]:
    manifest = {
        "format": "big-remote-play-backup",
        "version": 1,
        "components": sorted({name.split("/")[0] for name in entries}),
        "files": [{"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()} for name, data in entries.items()],
        **changes,
    }
    return {"manifest.json": json.dumps(manifest).encode(), **entries}


def write_archive(path: Path, files: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as handle:
        for name, data in files.items():
            add_file(handle, name, data)
    return path


@pytest.mark.parametrize(
    "wrap", [modern, lambda files: {f"big-remote-play/{name.split('/', 1)[1]}" if name.startswith("application") else name: data for name, data in files.items()}], ids=["versioned", "legacy"]
)
def test_older_backup_restores_without_its_passwords(tmp_path, wrap):
    """A value in these files counts as the newest one, so an archived one would win over the keyring."""
    backup = manager(tmp_path)
    old = {
        "application/config.json": b'{"theme": "dark"}',
        "application/private_network/secrets.json": b"OLD",
        "application/private_network/secrets.json.corrupt-1700000000": b"OLD",
        "sunshine/api-password": b"OLD",
        "sunshine/sunshine.conf.previous": b"OLD",
    }
    backup.restore(write_archive(tmp_path / "old.tar.gz", wrap(old)))
    assert [path.name for path in tmp_path.joinpath("config").rglob("*") if path.is_file()] == ["config.json"]


CONFIG = {"application/config.json": b"{}"}
HOSTILE = {
    "archive size": (lambda: modern(CONFIG), {"MAX_ARCHIVE_SIZE": 10}, "too large or is not a regular file"),
    "member size": (lambda: modern({"application/config.json": b"x" * 2000}), {"MAX_FILE_SIZE": 1000}, "a file that is too large"),
    "total size": (lambda: modern({"application/a.json": b"x" * 600, "application/b.json": b"x" * 600}), {"MAX_CONTENT_SIZE": 1000}, "uncompressed backup is too large"),
    "stream size": (lambda: modern(CONFIG), {"MAX_STREAM_SIZE": 1000}, "uncompressed backup is too large"),
    "entry count": (lambda: {f"big-remote-play/{number}": b"" for number in range(70)}, {"MAX_ENTRIES": 1}, "number of entries"),
    "no entry": (dict, {}, "number of entries"),
    "absolute name": (lambda: modern({"/application/config.json": b"{}"}), {}, "invalid path"),
    "backslash name": (lambda: modern({"application\\config.json": b"{}"}), {}, "invalid path"),
    "parent name": (lambda: modern({"application/../config.json": b"{}"}), {}, "invalid path"),
    "format": (lambda: modern(CONFIG, format="other"), {}, "format or version"),
    "version": (lambda: modern(CONFIG, version=2), {}, "format or version"),
    "component list": (lambda: modern(CONFIG, components=[{}]), {}, "component list is malformed"),
    "other components": (lambda: modern(CONFIG, components=["moonlight"]), {}, "component list does not match"),
    "inventory length": (lambda: modern(CONFIG, files=[]), {}, "inventory does not match"),
    "inventory names": (lambda: modern(CONFIG, files=[{"path": "application/other.json", "size": 2, "sha256": ""}]), {}, "inventory does not match"),
    "inventory entry": (lambda: modern(CONFIG, files=["application/config.json"]), {}, "inventory is malformed"),
    "inventory digest": (lambda: modern(CONFIG, files=[{"path": "application/config.json", "size": 2}]), {}, "inventory is malformed"),
    "only another computer's files": (lambda: modern({"sunshine/sunshine.log": b""}), {}, "contains no settings"),
    "conflicting old copies": (lambda: {"big-remote-play/sunshine/sunshine.conf": b"port = 1", "sunshine/sunshine.conf": b"port = 2"}, {}, "conflicting duplicate"),
    "old backup of logs": (lambda: {"big-remote-play/logs/app.log": b""}, {}, "not a Big Remote Play backup"),
    "unknown component": (lambda: modern({"other/config.json": b"{}"}, components=[]), {}, "unknown component"),
    "sunshine inside application": (lambda: modern({"application/sunshine/sunshine.conf": b""}), {}, "overlapping or transient"),
    "logs inside application": (lambda: modern({"application/logs/app.log": b""}), {}, "overlapping or transient"),
    "other moonlight file": (lambda: modern({"moonlight/other.conf": b""}), {}, "unexpected Moonlight file"),
    "deep manifest": (lambda: {"manifest.json": b"[" * 200_000}, {}, "manifest is missing or damaged"),
}


@pytest.mark.parametrize("case", HOSTILE)
def test_hostile_archive_changes_nothing(tmp_path, monkeypatch, case):
    files, limits, message = HOSTILE[case]
    archive = write_archive(tmp_path / "hostile.tar.gz", files())
    backup = manager(tmp_path)
    settings(backup, {})
    before = {path: path.read_bytes() for path in backup.config_dir.rglob("*") if path.is_file()}
    for name, value in limits.items():
        monkeypatch.setattr(backup_restore, name, value)
    with pytest.raises(BackupValidationError, match=message):
        backup.restore(archive)
    assert {path: path.read_bytes() for path in backup.config_dir.rglob("*") if path.is_file()} == before


def test_sparse_member_refused(tmp_path):
    backup = manager(tmp_path)
    archive = tmp_path / "sparse.tar.gz"
    with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as handle:
        member = tarfile.TarInfo("big-remote-play/config.json")
        member.size = 2
        member.pax_headers = {"GNU.sparse.size": "2", "GNU.sparse.map": "0,2"}
        handle.addfile(member, io.BytesIO(b"{}"))
    with pytest.raises(BackupValidationError, match="special files"):
        backup.restore(archive)


@contextmanager
def traced_memory(megabytes: int):
    tracemalloc.start()
    try:
        yield
        assert tracemalloc.get_traced_memory()[1] < megabytes * 1024 * 1024
    finally:
        tracemalloc.stop()


def raw_header(name: bytes, size: int, kind: bytes) -> bytes:
    """One ustar header (POSIX.1-1988) with a size its data need not have."""
    fields = name.ljust(100, b"\0") + b"0000600\0" + b"0000000\0" * 2 + b"%011o\0" % size + b"0" * 11 + b"\0"
    rest = kind + b"\0" * 100 + b"ustar\00000"
    block = (fields + b" " * 8 + rest).ljust(512, b"\0")
    return block[:148] + b"%06o\0 " % sum(block) + block[156:]


@pytest.mark.parametrize("kind", [tarfile.GNUTYPE_LONGNAME, tarfile.XHDTYPE], ids=["long name", "attributes"])
def test_giant_header_refused_unread(tmp_path, kind):
    """300 KB of zeros would unpack to the memory of the claimed length."""
    import gzip

    archive = tmp_path / "bomb.tar.gz"
    with gzip.open(archive, "wb") as output:
        output.write(raw_header(b"long", 64 * 1024 * 1024, kind))
        for _ in range(64):
            output.write(bytes(1024 * 1024))
    with traced_memory(8), pytest.raises(BackupValidationError, match="header that is too large"):
        manager(tmp_path).inspect(archive)


def test_global_attributes_refused(tmp_path):
    archive = tmp_path / "global.tar.gz"
    with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT, pax_headers={f"k{number}": "v" for number in range(4000)}) as handle:
        for number in range(4100):
            handle.addfile(tarfile.TarInfo(f"big-remote-play/{number}"))
    with traced_memory(16), pytest.raises(BackupValidationError, match="global attributes"):
        manager(tmp_path).inspect(archive)


def test_member_attributes_released(tmp_path):
    archive = tmp_path / "members.tar.gz"
    with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as handle:
        for number in range(600):
            member = tarfile.TarInfo(f"big-remote-play/{number}")
            member.pax_headers = {f"k{index}": "v" for index in range(3000)}
            handle.addfile(member)
    with traced_memory(16):
        assert manager(tmp_path).inspect(archive).file_count == 600


@pytest.mark.parametrize("damage", [lambda data: data[: len(data) // 2], lambda _data: b"not an archive", lambda data: data[:40] + b"\xff" * 40 + data[80:]], ids=["cut", "other file", "altered"])
def test_damaged_archive_refused(tmp_path, damage):
    archive = write_archive(tmp_path / "valid.tar.gz", modern({"application/config.json": bytes(range(256)) * 40}))
    archive.write_bytes(damage(archive.read_bytes()))
    with pytest.raises(BackupValidationError):
        manager(tmp_path).inspect(archive)


def test_restore_refuses_special_targets(tmp_path):
    backup = manager(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    archive = write_archive(tmp_path / "valid.tar.gz", modern({"application/config.json": b"new", "application/history/devices.json": b"new"}))

    (backup.config_dir / "config.json").mkdir(parents=True)
    with pytest.raises(BackupError, match="target is not a regular file") as refusal:
        backup.restore(archive)
    assert refusal.type is BackupError  # the archive is good, and its owner is not asked for another

    (backup.config_dir / "config.json").rmdir()
    (backup.config_dir / "history").symlink_to(outside, target_is_directory=True)
    with pytest.raises(BackupError, match="restore parent is unsafe"):
        backup.restore(archive)
    assert not list(outside.iterdir()) and not (backup.config_dir / "config.json").exists()

    history = backup.config_dir / "guest_history.json"
    (outside / "theirs.json").write_text("kept")
    history.symlink_to(outside / "theirs.json")
    with pytest.raises(BackupError, match="target is not a regular file"):
        backup.restore(write_archive(tmp_path / "link.tar.gz", modern({"application/guest_history.json": b"new"})))
    assert (outside / "theirs.json").read_text() == "kept"


def test_backup_refuses_linked_and_oversized_sources(tmp_path, monkeypatch):
    backup = manager(tmp_path)
    settings(backup, {})
    monkeypatch.setattr(backup_restore, "MAX_FILE_SIZE", 5)
    with pytest.raises(BackupError, match="too large to back up"):
        backup.create(tmp_path / "settings.tar.gz")
    monkeypatch.setattr(backup_restore, "MAX_FILE_SIZE", 100)
    monkeypatch.setattr(backup_restore, "MAX_CONTENT_SIZE", 10)
    with pytest.raises(BackupError, match="exceed the supported"):
        backup.create(tmp_path / "settings.tar.gz")
    linked = BackupManager(tmp_path / "link", tmp_path / "none", None)
    linked.config_dir.symlink_to(backup.config_dir, target_is_directory=True)
    with pytest.raises(BackupError, match="not a safe directory"):
        linked.create(tmp_path / "settings.tar.gz")
    assert not list(tmp_path.glob("*.tar.gz")) and not list(tmp_path.glob(".brp-backup-*"))


def test_failed_backup_closes_only_its_file(tmp_path, monkeypatch):
    """Its number is free once the archive is written: another thread may have it by then."""
    backup = manager(tmp_path)
    settings(backup, {})
    opened = []

    def refuse(_path):
        opened.append(open(tmp_path / "of another thread", "wb"))  # noqa: SIM115 - left open on purpose
        raise BackupValidationError("incomplete")

    monkeypatch.setattr(backup, "inspect", refuse)
    with pytest.raises(BackupValidationError):
        backup.create(tmp_path / "settings.tar.gz")
    with opened[0] as other:
        other.write(b"still open")
