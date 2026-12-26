"""Which Moonlight settings file is read and written: the one the started Moonlight reads."""

from __future__ import annotations

from pathlib import Path

import pytest

from big_remote_play.guest import moonlight_client
from big_remote_play.utils.moonlight_config import MoonlightConfigManager

FOLDER = "Moonlight Game Streaming Project/Moonlight.conf"
FLATPAK = ["/usr/bin/flatpak", "run", moonlight_client.FLATPAK_ID]


@pytest.fixture
def files(tmp_path, monkeypatch) -> dict[str, Path]:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setattr(MoonlightConfigManager, "_shared_state", {})
    return {"native": tmp_path / ".config" / FOLDER, "flatpak": tmp_path / ".var/app" / moonlight_client.FLATPAK_ID / "config" / FOLDER}


@pytest.mark.parametrize("command, used", [("moonlight-qt", "native"), (FLATPAK, "flatpak")])
@pytest.mark.parametrize("present", [(), ("native",), ("flatpak",), ("native", "flatpak")], ids=lambda names: "+".join(names) or "none")
def test_settings_go_where_the_started_moonlight_reads(files, monkeypatch, command, used, present) -> None:
    for name in present:
        files[name].parent.mkdir(parents=True)
        files[name].write_text("[General]\nfps=30\n")
    monkeypatch.setattr(moonlight_client, "moonlight_command", lambda: command)

    assert MoonlightConfigManager().set("vsync", "false")

    assert "vsync=false" in files[used].read_text()
    other = files["flatpak" if used == "native" else "native"]
    assert not other.exists() or "vsync" not in other.read_text()


@pytest.mark.parametrize("present, used", [((), "native"), (("flatpak",), "flatpak"), (("native", "flatpak"), "native")])
def test_without_moonlight_the_file_it_left_is_used(files, monkeypatch, present, used) -> None:
    for name in present:
        files[name].parent.mkdir(parents=True)
        files[name].write_text("[General]\n")
    monkeypatch.setattr(moonlight_client, "moonlight_command", lambda: None)
    assert MoonlightConfigManager().config_file == files[used]


def test_a_moonlight_installed_later_gets_the_settings(files, monkeypatch) -> None:
    monkeypatch.setattr(moonlight_client, "moonlight_command", lambda: None)
    manager = MoonlightConfigManager()
    monkeypatch.setattr(moonlight_client, "moonlight_command", lambda: FLATPAK)
    assert manager.set("vsync", "false")
    assert files["flatpak"].exists() and not files["native"].exists()
