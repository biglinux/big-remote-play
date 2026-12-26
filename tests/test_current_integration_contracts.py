"""Behavioral guards for the contracts checked against upstream in this review.

External processes are substituted; no actual pairing, firewall or VPN changes.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from big_remote_play.guest.moonlight_client import MoonlightClient
from big_remote_play.host.sunshine_manager import SunshineHost
from big_remote_play.integration_contracts import sunshine_stream_ports, sunshine_web_ui_port
from big_remote_play.utils.config import Config
from big_remote_play.utils.moonlight_config import MoonlightConfigManager


@pytest.fixture
def mooncfg(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "custom-config"))
    monkeypatch.setattr(MoonlightConfigManager, "_shared_state", {})
    return MoonlightConfigManager()


def test_moonlight_ini_preserves_case_percent_values_and_paired_hosts(mooncfg):
    file = mooncfg.config_file
    file.parent.mkdir(parents=True)
    file.write_text("[General]\nquitAppAfter=false\nCertificate=@ByteArray(%AB\\x00)\n[hosts]\n1\\hostname=Game PC\n1\\uniqueId=ABC\n", encoding="utf-8")
    assert mooncfg.set_many({"width": 3440, "height": 1440, "videocfg": 4})
    saved = file.read_text()
    assert "Certificate=@ByteArray(%AB\\x00)" in saved
    assert "1\\uniqueId=ABC" in saved
    assert "quitAppAfter=false" in saved
    assert "videocfg=4" in saved
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert "custom-config" in str(file)


@pytest.mark.parametrize(
    "old,value,key,expected",
    [
        ("videocodec", "3", "videocfg", "4"),
        ("windowmode", "3", "windowmode", "1"),
        ("windowMode", "1", "windowmode", "0"),
        ("captureSystemKeys", "true", "capturesyskeys", "2"),
        ("touchscreentrackpad", "true", "abstouchmode", "false"),
        ("muteHostSpeakers", "true", "hostaudio", "false"),
        ("videoDecoder", "2", "videodec", "2"),
        ("audioConfig", "1", "audiocfg", "1"),
        ("gamepadSwapButtons", "true", "swapfacebuttons", "true"),
    ],
)
def test_migration_maps_property_names_to_serialized_keys(mooncfg, old, value, key, expected):
    mooncfg.config_file.parent.mkdir(parents=True)
    mooncfg.config_file.write_text(f"[General]\n{old}={value}\n")
    mooncfg.reload()
    assert mooncfg.get(key) == expected
    assert mooncfg.set("fps", 60)
    if old != key:
        assert f"{old}=" not in mooncfg.config_file.read_text()


def test_native_settings_take_precedence_over_legacy_aliases(mooncfg):
    mooncfg.config_file.parent.mkdir(parents=True)
    mooncfg.config_file.write_text("[General]\nvideocfg=2\nvideoCodec=3\nwindowmode=1\nwindowMode=1\n")
    mooncfg.reload()
    assert mooncfg.get("videocfg") == "2"
    assert mooncfg.get("windowmode") == "1"


def test_unreadable_ini_is_not_replaced_with_empty_settings(mooncfg):
    mooncfg.config_file.parent.mkdir(parents=True)
    original = b"this is not an INI file\nCertificate=keep me"
    mooncfg.config_file.write_bytes(original)
    assert not mooncfg.set("fps", 60)
    assert mooncfg.config_file.read_bytes() == original


def test_a_new_write_keeps_external_native_settings(mooncfg):
    assert mooncfg.set("fps", 60)
    with mooncfg.config_file.open("a") as stream:
        stream.write("videocfg=4\n")
    assert mooncfg.set_many({"width": 2560, "height": 1440})
    assert mooncfg.get("videocfg") == "4"


def test_independent_application_configs_do_not_erase_other_pages(fake_home):
    first, second = Config(), Config()
    first.set("home_role", "host")
    second.set("guest", {"auto_quality": False})
    fresh = Config()
    assert fresh.get("home_role") == "host"
    assert fresh.get("guest")["auto_quality"] is False


@pytest.mark.parametrize("value", [[], None, "not an object", 42])
def test_nonobject_json_config_is_rejected(fake_home, value):
    cfg = Config()
    cfg.config_file.write_text(json.dumps(value))
    assert Config().get("network")["upnp"] is False


def test_sunshine_keeps_custom_port_and_library_path(tmp_path, monkeypatch):
    # Sunshine resolves a relative file_apps in its own data directory
    # ($XDG_CONFIG_HOME/sunshine), not beside the configuration file.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    data = tmp_path / "xdg" / "sunshine"
    data.mkdir(parents=True)
    host = SunshineHost(cdir=tmp_path)
    (tmp_path / "sunshine.conf").write_text("port = 50000\nfile_apps = custom.json\nqp = 24\nplatform = wayland\nfps = 60\n")
    original = {"env": {"CUSTOM": "present"}, "apps": [{"name": "My game", "cmd": "game"}]}
    (data / "custom.json").write_text(json.dumps(original))
    (tmp_path / "custom.json").write_text("not the library Sunshine serves")
    assert host.ensure_desktop_app()
    assert host.configure({"max_bitrate": 20000, "capture": ""})
    assert host.api_port == 50001 and host.web_ui_url.endswith(":50001")
    config = (tmp_path / "sunshine.conf").read_text()
    assert "qp = 24" in config and "file_apps = custom.json" in config
    assert "fps =" not in config and "platform =" not in config
    library = json.loads((data / "custom.json").read_text())
    assert library["env"] == original["env"] and library["apps"][0] == original["apps"][0]
    assert library["apps"][-1] == {"name": "Desktop", "cmd": ""}
    assert host.ensure_desktop_app()
    assert len(json.loads((data / "custom.json").read_text())["apps"]) == 2
    assert (tmp_path / "custom.json").read_text() == "not the library Sunshine serves"


def test_an_absolute_library_path_is_used_as_written(tmp_path):
    library = tmp_path / "elsewhere" / "apps.json"
    library.parent.mkdir()
    library.write_text(json.dumps({"apps": []}))
    (tmp_path / "sunshine.conf").write_text(f"file_apps = {library}\n")
    host = SunshineHost(cdir=tmp_path)
    assert host.apps_file() == library and host.ensure_desktop_app()
    assert json.loads(library.read_text())["apps"] == [{"name": "Desktop", "cmd": ""}]


def add_game(host):
    return host.edit_apps_file(lambda apps: apps.append({"name": "Game"}) or True)


@pytest.mark.parametrize("change,name", [(add_game, "Game"), (SunshineHost.ensure_desktop_app, "Desktop")])
def test_two_changes_of_the_library_at_once_are_both_kept(tmp_path, change, name):
    reading, go_on = threading.Event(), threading.Event()

    def slow(apps):
        reading.set()
        go_on.wait(60)
        apps.append({"name": "Cover"})
        return True

    first = threading.Thread(target=SunshineHost(cdir=tmp_path).edit_apps_file, args=(slow,))
    second = threading.Thread(target=change, args=(SunshineHost(cdir=tmp_path),))
    first.start()
    assert reading.wait(60)
    second.start()
    second.join(0.2)
    go_on.set()
    first.join(60)
    second.join(60)
    assert [app["name"] for app in json.loads(SunshineHost(cdir=tmp_path).apps_file().read_text())["apps"]] == ["Cover", name]


@pytest.mark.parametrize("body", ["broken", "[]", '{"apps":null}', '{"apps":{}}'])
def test_invalid_game_library_is_left_untouched(tmp_path, body, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "sunshine").mkdir()
    host = SunshineHost(cdir=tmp_path)
    file = tmp_path / "sunshine" / "apps.json"
    file.write_text(body)
    assert not host.ensure_desktop_app()
    assert not host.edit_apps_file(lambda _apps: True)
    assert file.read_text() == body


@pytest.mark.parametrize(
    "address,port,expected",
    [
        ("192.0.2.1", 47989, "192.0.2.1"),
        ("game.local", 50000, "game.local:50000"),
        ("2001:db8::1", 50000, "[2001:db8::1]:50000"),
        ("[2001:db8::1]", 47989, "2001:db8::1"),
    ],
)
def test_moonlight_target_address_preserves_custom_port(address, port, expected):
    assert MoonlightClient().target_address(address, port) == expected


@pytest.mark.parametrize("address,port", [("--help", 47989), ("a b", 47989), ("a", 0), ("a", 65536)])
def test_moonlight_rejects_option_injection_and_invalid_port(address, port):
    with pytest.raises(ValueError):
        MoonlightClient().target_address(address, port)


@pytest.mark.parametrize("code", [0, 1])
def test_pairing_uses_explicit_four_digit_pin_and_process_result(monkeypatch, code):
    import big_remote_play.guest.moonlight_client as mc

    process = Mock()
    process.wait.return_value = code
    process.poll.return_value = code
    popen = Mock(return_value=process)
    monkeypatch.setattr(mc.subprocess, "Popen", popen)
    monkeypatch.setattr(mc.secrets, "randbelow", lambda maximum: 7)
    monkeypatch.setattr(mc, "moonlight_command", lambda: "moonlight-qt")
    client = MoonlightClient()
    pins = []
    assert client.pair("192.0.2.10", pins.append, port=50000) is (code == 0)
    assert popen.call_args.args[0] == ["moonlight-qt", "pair", "192.0.2.10:50000", "--pin", "0007"]
    assert pins == ["0007"]
    assert client.process is None and not client.is_connected()
    assert client._pair_process is None


def test_cancelled_pair_never_spawns_a_process(monkeypatch):
    import big_remote_play.guest.moonlight_client as mc

    popen = Mock()
    monkeypatch.setattr(mc.subprocess, "Popen", popen)
    monkeypatch.setattr(mc, "moonlight_command", lambda: "moonlight-qt")
    client = MoonlightClient()
    event = threading.Event()
    event.set()
    assert not client.pair("192.0.2.10", cancel_event=event)
    popen.assert_not_called()


def test_stream_does_not_force_remote_app_quit_or_host_audio(monkeypatch):
    import big_remote_play.guest.moonlight_client as mc

    process = Mock()
    process.poll.return_value = None
    process.wait.side_effect = subprocess.TimeoutExpired("moonlight", 1)
    popen = Mock(return_value=process)
    monkeypatch.setattr(mc.subprocess, "Popen", popen)
    monkeypatch.setattr(mc, "moonlight_command", lambda: "moonlight-qt")
    client = MoonlightClient()
    assert client.connect("192.0.2.10", port=50000, play_audio_on_host=False)
    argv = popen.call_args.args[0]
    assert "--quit-after" not in argv and "--audio-on-host" not in argv
    assert "--no-audio-on-host" in argv and "192.0.2.10:50000" in argv
    assert argv[argv.index("--video-decoder") + 1] == "auto"


@pytest.mark.parametrize("base", [6, 47989, 50000, 65514])
def test_firewall_dry_run_uses_only_expected_ports(base):
    script = Path(__file__).parents[1] / "usr/share/big-remote-play/scripts/configure_firewall.sh"
    result = subprocess.run(["bash", str(script), "--dry-run", str(base)], capture_output=True, text=True, check=True)
    ports = {int(s) for s in result.stdout.replace(",", " ").split() if s.isdigit()}
    assert base + 1 not in ports  # HTTPS administration must not be exposed.
    assert base + 9 in ports and base + 21 in ports


def test_secret_backup_permissions_are_not_controlled_by_umask(tmp_path):
    from big_remote_play.utils.backup_restore import BackupManager

    source = tmp_path / "config"
    source.mkdir()
    (source / "key.pem").write_text("private")
    destination = source / "backup.tar.gz"
    old = os.umask(0)
    try:
        BackupManager(source, source / "sunshine", None).create(destination)
    finally:
        os.umask(old)
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    import tarfile

    with tarfile.open(destination) as archive:
        assert not any("backup" in name or ".brp-backup" in name for name in archive.getnames())
        assert "application/key.pem" in archive.getnames()


def test_reset_streaming_preferences_keeps_pairing_identity(mooncfg):
    mooncfg.config_file.parent.mkdir(parents=True)
    mooncfg.config_file.write_text("[General]\nwidth=3440\nvideocfg=4\nCertificate=PRIVATE\n[hosts]\n1\\uniqueId=KEEP\n")
    assert mooncfg.reset_streaming_settings()
    body = mooncfg.config_file.read_text()
    assert "width=" not in body and "videocfg=" not in body
    assert "Certificate=PRIVATE" in body and "1\\uniqueId=KEEP" in body


def test_restore_uses_actual_flatpak_destination(tmp_path, monkeypatch, mooncfg):
    import io
    import tarfile

    from big_remote_play.utils.backup_restore import BackupManager

    config = tmp_path / "brp"
    sunshine = tmp_path / "sunshine"
    mooncfg.config_file = tmp_path / ".var/app/moonlight/config/Moonlight Game Streaming Project/Moonlight.conf"
    archive_path = tmp_path / "backup.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        data = b"[General]\nfps=120\n"
        info = tarfile.TarInfo("Moonlight Game Streaming Project/Moonlight.conf")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    BackupManager(config, sunshine, mooncfg.config_file).restore(archive_path)
    assert mooncfg.config_file.read_bytes() == data
    assert stat.S_IMODE(mooncfg.config_file.stat().st_mode) == 0o600


def test_restore_refuses_existing_symlink_parent(tmp_path, monkeypatch, mooncfg):
    import io
    import tarfile

    from big_remote_play.utils.backup_restore import BackupError, BackupManager

    target = tmp_path / "outside"
    target.mkdir()
    config = tmp_path / "brp"
    config.symlink_to(target, target_is_directory=True)
    archive_path = tmp_path / "malicious.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        info = tarfile.TarInfo("brp/config.json")
        info.size = 2
        archive.addfile(info, io.BytesIO(b"{}"))
    with pytest.raises(BackupError, match="symbolic link"):
        BackupManager(config, tmp_path / "sunshine", mooncfg.config_file).restore(archive_path)
    assert not (target / "config.json").exists()


def test_unreadable_sunshine_credentials_config_is_not_rewritten(tmp_path, monkeypatch):
    from big_remote_play.utils.sunshine_credentials import save_sunshine_credentials

    conf = tmp_path / "sunshine.conf"
    conf.write_text("port = 50000\n")
    reader = Path.read_text

    def fail(path, *args, **kwargs):
        if path == conf:
            raise PermissionError("not readable")
        return reader(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail)
    with pytest.raises(PermissionError):
        save_sunshine_credentials("user", "secret", conf_path=conf, secret_store=SimpleNamespace(store=lambda *_args, **_kwargs: None))
    assert conf.read_bytes() == b"port = 50000\n"


def test_pairing_is_confirmed_by_the_certificate_moonlight_stores(tmp_path, monkeypatch):
    """Moonlight can finish pairing yet keep the ``pair`` process running.

    With Sunshine v2026.914 and Moonlight, the PIN was
    accepted, but ``moonlight pair`` never exited. The stored server certificate
    is what proves the pairing.
    """
    import big_remote_play.guest.moonlight_client as mc
    from big_remote_play.utils.moonlight_config import paired_host_certificate

    conf = tmp_path / "Moonlight.conf"
    conf.write_text("[hosts]\n1\\hostname=Game-PC\n1\\manualaddress=100.64.0.1\n1\\srvcert=\n")
    assert paired_host_certificate("100.64.0.1", [conf]) == ""
    monkeypatch.setattr(mc, "paired_host_certificate", lambda address: paired_host_certificate(address, [conf]))

    class NeverExits:
        args = ("moonlight",)

        def __init__(self, *args, **kwargs):
            self.terminated = False

        def wait(self, timeout=None):
            if self.terminated:
                return -15
            raise subprocess.TimeoutExpired("moonlight", timeout)

        def poll(self):
            return -15 if self.terminated else None

        def terminate(self):
            self.terminated = True

        kill = terminate

    monkeypatch.setattr(mc.subprocess, "Popen", NeverExits)
    monkeypatch.setattr(mc, "moonlight_command", lambda: "moonlight")
    client = MoonlightClient()

    def accept_pin(_pin):
        conf.write_text("[hosts]\n1\\hostname=Game-PC\n1\\manualaddress=100.64.0.1\n1\\srvcert=@ByteArray(CERT)\n")

    assert client.pair("100.64.0.1", on_pin_callback=accept_pin) is True
    # A different, unpaired address is never confirmed by that certificate.
    assert paired_host_certificate("100.64.0.9", [conf]) == ""


@pytest.mark.parametrize(
    "lines,started",
    [
        (["00:00:02 - SDL Info (0): Starting video stream...\n", "00:00:02 - SDL Info (0): done\n"], True),
        (["00:00:02 - SDL Info (0): IDR frame request sent\n"], True),
        (["00:00:00 - SDL Info (0): Detected Wayland\n", "Computer X has not been paired\n"], False),
    ],
)
def test_stream_start_is_read_from_moonlight_protocol_log(monkeypatch, lines, started):
    """Output captured from a real session and from an unpaired attempt."""
    import io

    import big_remote_play.guest.moonlight_client as mc

    class Running:
        def __init__(self, *args, **kwargs):
            self.stdout = io.StringIO("".join(lines))

        def poll(self):
            return None

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("moonlight", timeout)

        def terminate(self):
            pass

    monkeypatch.setattr(mc.subprocess, "Popen", Running)
    monkeypatch.setattr(mc, "moonlight_command", lambda: "moonlight")
    client = MoonlightClient()
    assert client.connect("192.0.2.10")
    assert client.stream_confirmed.wait(1.0) is started


@pytest.mark.parametrize("base", [0, 5, 65_515, 70_000])
def test_a_base_port_without_room_for_the_others_is_refused(base):
    with pytest.raises(ValueError):
        sunshine_stream_ports(base)


@pytest.mark.parametrize("base", [-1, 65_535])
def test_a_web_port_outside_the_tcp_range_is_refused(base):
    with pytest.raises(ValueError):
        sunshine_web_ui_port(base)
