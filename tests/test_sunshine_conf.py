"""sunshine.conf is read as Sunshine reads it and edited without losing a line.

The expected values are what Sunshine's own parser (``parse_config`` in
config.cpp, compiled) gives for the same text.
"""

from __future__ import annotations

import json
import threading

import pytest

from big_remote_play import paths
from big_remote_play.host.sunshine_manager import SunshineHost
from big_remote_play.ui.sunshine_preferences import SunshineConfigManager
from big_remote_play.utils import sunshine_conf

PREP = """global_prep_cmd = [
  {"do": "notify-send start", "undo": "notify-send stop"}, # mine
  {"do": "true", "undo": ""}
]
"""
OWN = f"# my notes\n\nport = 48100 # forwarded in the router\n{PREP}my_expert_key = 7\n"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("port = 48100 # note\n", {"port": "48100 "}),
        ("capture = kwin\t# note\nencoder =  vaapi  \n", {"capture": "kwin\t", "encoder": "vaapi  "}),
        ("  port=48100", {"port": "48100"}),
        ("port =\nport = 48000\n", {"port": "48000"}),
        ("port =# note\nport = 48000\n", {}),  # the first one wins, and is empty
        ("# port = 1\nport = 2\nport = 3\n", {"port": "2"}),
        ("sunshine_name = My #1 PC\n", {"sunshine_name": "My "}),
        ("a = [1,\n[2] # ]x\n,3]\nb = 1\n", {"a": "[1,\n[2] ", "b": "1"}),
        ("a = [1] b = 2\n", {"a": "[1]", "b": "2"}),
        ("a = [1] # mine\nb = 2\n", {"a": "[1]", "b": "2"}),
        ("external_ip =\n= x\nnothing\n", {}),
        ("", {}),
    ],
)
def test_options_read_as_sunshine_does(text, expected):
    assert sunshine_conf.values(text) == expected


def test_an_edit_changes_only_its_own_options():
    edited = sunshine_conf.edit(OWN, {"port": "48200", "upnp": "disabled", "absent": None})
    assert edited == OWN.replace("port = 48100 # forwarded in the router", "# forwarded in the router\nport = 48200") + "upnp = disabled\n"
    assert sunshine_conf.edit(OWN, {"global_prep_cmd": None}) == OWN.replace(PREP, "")
    assert sunshine_conf.edit(OWN, sunshine_conf.values(OWN)) == OWN


def test_a_comment_never_spoils_the_value_that_is_set():
    """Sunshine keeps the space before ``#``: "kwin " names no capture method."""
    assert sunshine_conf.edit("capture = kwin # mine\n", {"capture": "kwin"}) == "# mine\ncapture = kwin\n"


def test_what_follows_a_list_on_its_line_stays():
    text = "a = [1] # my note\nc = [2] b = 2\n"
    assert sunshine_conf.edit(text, {"a": None}) == "# my note\nc = [2] b = 2\n"
    assert sunshine_conf.values(sunshine_conf.edit(text, {"c": "[3]"})) == {"a": "[1]", "c": "[3]", "b": "2"}


def test_a_line_sunshine_skips_does_not_hide_the_option_after_it():
    paths.SUNSHINE_CONFIG_DIR.mkdir(parents=True)
    paths.SUNSHINE_CONF.write_text("port =\nport = 48000\n")
    assert SunshineConfigManager().set("upnp", "disabled")
    assert paths.SUNSHINE_CONF.read_text() == "port =\nport = 48000\nupnp = disabled\n"
    assert sunshine_conf.values(sunshine_conf.edit("port =\nport = 48000\n", {"port": "48100"})) == {"port": "48100"}


def test_two_writers_never_undo_each_other(tmp_path, monkeypatch):
    """The settings page saves on the main thread while a start configures Sunshine on a worker."""
    monkeypatch.setattr(paths, "SUNSHINE_CONFIG_DIR", tmp_path)
    (tmp_path / "sunshine.conf").write_text("port = 48100\n")
    manager, host = SunshineConfigManager(), SunshineHost(tmp_path)
    edit, other = sunshine_conf.edit, threading.Thread(target=host.configure, args=({"encoder": "vaapi"},))

    def edit_while_another_writes(text, changes):
        if not other.ident:
            other.start()
            other.join(0.3)
        return edit(text, changes)

    monkeypatch.setattr(sunshine_conf, "edit", edit_while_another_writes)
    assert manager.set("upnp", "disabled")
    other.join()
    written = sunshine_conf.values((tmp_path / "sunshine.conf").read_text())
    assert (written["port"], written["upnp"], written["encoder"]) == ("48100", "disabled", "vaapi")


def test_a_start_keeps_what_a_page_just_saved(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "SUNSHINE_CONFIG_DIR", tmp_path)
    (tmp_path / "sunshine.conf").write_text("file_apps = apps.json\n")
    manager, update = SunshineConfigManager(), sunshine_conf.update
    page = threading.Thread(target=manager.set, args=("file_apps", "mine.json"))

    def update_while_the_page_saves(path, changes):
        if not page.ident:
            page.start()
            page.join(0.3)
        update(path, changes)

    monkeypatch.setattr(sunshine_conf, "update", update_while_the_page_saves)
    assert SunshineHost(tmp_path).configure({"encoder": "vaapi"})
    page.join()
    assert sunshine_conf.values((tmp_path / "sunshine.conf").read_text()) == {"file_apps": "mine.json", "encoder": "vaapi"}


@pytest.mark.parametrize(
    "written, port",
    [
        ("48100", 48100),
        ('"48100"', 48100),
        ("0xBBE4", 48100),
        ('"0xbbe4"', 48100),
        ("0XBBE4", 47989),  # only a lowercase x marks hexadecimal
        ("1018", 47989),
        ("65515", 47989),
        ("0xFFFF", 47989),
        ("", 47989),
    ],
)
def test_the_port_is_the_one_sunshine_listens_on(tmp_path, written, port):
    """Expected values: ``parse_config_integer`` and the range of ``port`` in Sunshine's config.cpp."""
    (tmp_path / "sunshine.conf").write_text(f"port = {written}\n")
    assert SunshineHost(tmp_path).base_port == port


def test_an_option_after_an_unclosed_list_reaches_sunshine():
    """Older versions cut a list to ``[``, which gave Sunshine the rest of the file as its value."""
    assert sunshine_conf.values("global_prep_cmd = [\nport = 48100\n") == {"port": "48100"}
    edited = sunshine_conf.edit("global_prep_cmd = [\nport = 48100\n", {"upnp": "disabled"})
    assert edited == "# global_prep_cmd = [\nport = 48100\nupnp = disabled\n"


def test_starting_to_share_keeps_the_list_and_the_comments(tmp_path):
    conf = tmp_path / "sunshine.conf"
    conf.write_text(OWN)
    host = SunshineHost(tmp_path)
    assert host.api_port == 47990  # Sunshine's default: the space before the comment spoils its number
    assert host.configure({"brp_stream_display": {"do": "stream_display.py prepare", "undo": ""}, "encoder": "vaapi"})
    text = conf.read_text()
    assert "# my notes\n" in text and "port = 48100 # forwarded in the router\n" in text
    commands = json.loads(sunshine_conf.values(text)["global_prep_cmd"])
    assert [item["do"] for item in commands] == ["notify-send start", "true", "stream_display.py prepare"]


def test_a_setting_changed_on_a_page_keeps_the_rest():
    paths.SUNSHINE_CONFIG_DIR.mkdir(parents=True)
    paths.SUNSHINE_CONF.write_text(OWN)
    manager = SunshineConfigManager()
    assert manager.get("my_expert_key") == "7"
    assert manager.set("system_tray", "false")
    assert paths.SUNSHINE_CONF.read_text() == OWN + "system_tray = false\n"


def test_a_file_that_is_not_utf8_is_read_but_never_rewritten(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    content = "sunshine_name = João\nport = 48100\nfile_apps = games.json\n".encode("latin-1")
    conf = tmp_path / "sunshine.conf"
    conf.write_bytes(content)
    host = SunshineHost(tmp_path)
    assert host.api_port == 48101
    assert host.ensure_desktop_app() and host.read_apps_file() == [{"name": "Desktop", "cmd": ""}]
    assert (tmp_path / "xdg" / "sunshine" / "games.json").exists()
    with pytest.raises(OSError):
        host.configure({"upnp": "disabled"})
    assert conf.read_bytes() == content and not (tmp_path / "sunshine.conf.previous").exists()


def test_the_copy_of_older_settings_never_holds_a_password(tmp_path):
    conf, copy = tmp_path / "sunshine.conf", tmp_path / "sunshine.conf.previous"
    secret = "port = 48100\nsunshine_password = old#secret\ncredentials = me:old#secret\n"
    conf.write_text(secret)
    host = SunshineHost(tmp_path)
    assert host.configure({"upnp": "disabled"})
    assert copy.read_text() == "port = 48100\n"
    assert "old#secret" in conf.read_text()  # not in the keyring yet: never lost here
    conf.write_text("port = 48100\nfile_apps = apps.json\n")
    copy.write_text(secret)
    assert host.configure({})  # nothing to change, but an older version left this copy
    assert copy.read_text() == "port = 48100\n"


def test_a_settings_page_leaves_an_unsaved_password_alone():
    paths.SUNSHINE_CONFIG_DIR.mkdir(parents=True)
    paths.SUNSHINE_CONF.write_text("sunshine_user = me\nsunshine_password = secret\n")
    assert SunshineConfigManager().set("upnp", "disabled")
    assert "sunshine_password = secret\n" in paths.SUNSHINE_CONF.read_text()
    assert "secret" not in paths.SUNSHINE_CONF.with_name("sunshine.conf.previous").read_text()
