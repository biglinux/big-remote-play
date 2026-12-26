"""secure_write_text: secrets land 0o600 in a 0o700 directory, atomically."""

import os
import stat
from pathlib import Path

import pytest

from big_remote_play import paths
from big_remote_play.host.sunshine_manager import SunshineHost
from big_remote_play.utils import sunshine_conf
from big_remote_play.utils.config import Config
from big_remote_play.utils.secure_io import read_json_object, secure_write_text


def test_writes_content(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "token.txt"
    secure_write_text(str(target), "s3cret")
    assert target.read_text() == "s3cret"


def test_file_is_owner_only(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "token.txt"
    secure_write_text(str(target), "x")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_dir_is_owner_only(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "token.txt"
    secure_write_text(str(target), "x")
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700


def test_overwrite_no_temp_leftover(tmp_path: Path) -> None:
    target = tmp_path / "token.txt"
    secure_write_text(str(target), "one")
    secure_write_text(str(target), "two")
    assert target.read_text() == "two"
    assert not list(tmp_path.glob(".tmp-*"))


def test_foreign_folder_keeps_its_mode(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    secure_write_text(str(shared / "apps.json"), "{}")
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    assert stat.S_IMODE((shared / "apps.json").stat().st_mode) == 0o600


def test_own_folders_tightened(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    for folder in (paths.CONFIG_DIR / "private_network", tmp_path / "run" / "big-remote-play"):
        folder.mkdir(parents=True, mode=0o755)
        secure_write_text(str(folder / "secret"), "x")
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_linked_file_written_through_link(tmp_path: Path) -> None:
    (tmp_path / "dotfiles").mkdir()
    target = tmp_path / "dotfiles" / "sunshine.conf"
    target.write_text("old")
    link = tmp_path / "sunshine.conf"
    link.symlink_to(target)
    secure_write_text(str(link), "new")
    assert link.is_symlink() and target.read_text() == "new"


def test_deeply_nested_json_set_aside(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("[" * 200_000)
    assert read_json_object(path) is None
    assert [item.name.startswith("config.json.corrupt-") for item in tmp_path.iterdir()] == [True]


def test_failed_write_leaves_nothing_behind(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "secret"
    target.write_text("old", encoding="utf-8")

    def full(*_args) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("big_remote_play.utils.secure_io.os.replace", full)
    with pytest.raises(OSError, match="disk full"):
        secure_write_text(str(target), "new")
    assert [item.name for item in tmp_path.iterdir()] == ["secret"] and target.read_text(encoding="utf-8") == "old"


def test_damaged_file_that_cannot_be_kept_aside_is_an_error(tmp_path: Path, monkeypatch) -> None:
    """Counting it as missing would save the defaults over it."""
    path = tmp_path / "config.json"
    path.write_text("{ damaged")
    monkeypatch.setattr("big_remote_play.utils.secure_io.os.replace", lambda *_args: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(OSError, match="could not be kept aside"):
        read_json_object(path)
    assert path.read_text() == "{ damaged"


@pytest.mark.parametrize(
    "save,syncs",
    [
        (lambda folder: Config().set("theme", "dark"), 0),
        (lambda folder: sunshine_conf.update(folder / "sunshine.conf", {"fps": "60"}), 2),
        (lambda folder: SunshineHost(cdir=folder).ensure_desktop_app(), 2),
    ],
    ids=["settings", "Sunshine's settings", "game library"],
)
def test_only_what_cannot_be_made_again_waits_for_the_disk(tmp_path, monkeypatch, save, syncs) -> None:
    """For the content and then for its new name in the folder."""
    synced, fsync = [], os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(fd) or fsync(fd))
    save(tmp_path)
    assert len(synced) == syncs
