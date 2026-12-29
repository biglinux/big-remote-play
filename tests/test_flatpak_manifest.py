"""The Flatpak bundle must stay consistent with the code and the desktop files.

No YAML parser is used on purpose: the manifest is checked as the declarative
text it is, so the suite keeps running without an extra dependency.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "build-aux/flatpak/br.com.biglinux.remoteplay.yaml"
HOST_TOOL = ROOT / "build-aux/flatpak/host-tool"
APP_ID = "br.com.biglinux.remoteplay"


def _manifest() -> str:
    return MANIFEST.read_text(encoding="utf-8")


def _wrapped_tools() -> set[str]:
    block = re.search(r"for tool in (.+?); do", _manifest(), re.DOTALL)
    assert block, "the host-tool loop is missing from the manifest"
    return set(block.group(1).replace("\\\n", " ").split())


def test_manifest_targets_the_same_application_as_the_native_package() -> None:
    manifest = _manifest()

    assert f"id: {APP_ID}" in manifest
    assert "runtime: org.gnome.Platform" in manifest
    assert re.search(r"runtime-version: '\d+'", manifest), "the runtime must be pinned"
    assert "sdk: org.gnome.Sdk" in manifest
    assert "command: big-remote-play" in manifest
    assert (ROOT / f"usr/share/applications/{APP_ID}.desktop").is_file()
    assert f"<id>{APP_ID}</id>" in (ROOT / f"usr/share/metainfo/{APP_ID}.metainfo.xml").read_text(encoding="utf-8")


def test_relocation_and_the_host_bridge_are_declared() -> None:
    """Under /app the code finds nothing at /usr/share, and the host programs
    it drives live outside the sandbox."""
    manifest = _manifest()

    assert "--env=BIG_REMOTE_PLAY_DATADIR=/app/share/big-remote-play" in manifest
    assert "--env=BIG_REMOTE_PLAY_LOCALEDIR=/app/share/locale" in manifest
    assert "--env=PATH=/app/libexec/host-tools:" in manifest
    assert "--talk-name=org.freedesktop.Flatpak" in manifest
    assert "--talk-name=org.freedesktop.secrets" in manifest
    assert "flatpak-spawn --host" in HOST_TOOL.read_text(encoding="utf-8")


# In the GNOME runtime itself, or used where the sandbox refuses the feature first.
IN_THE_SANDBOX = {"curl", "gst-inspect-1.0", "ip", "setsid", "xdg-open", "kwin_wayland", "dbus-run-session", "flatpak-spawn", "pactl", "paplay", "parecord"}
# A wrapper makes a program look installed. The code has another way when these are missing.
OPTIONAL = {"pamac", "big-keyboard"}
RUNS_A_PROGRAM = re.compile(r"(run|Popen|check_call|check_output|call|runner|_run|_ss)$")


def _programs_run() -> set[str]:
    """Names looked up on PATH, and the first word of each argument list a call starts."""
    names: set[str] = set()
    for path in (ROOT / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            function = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            first = node.args[0]
            if RUNS_A_PROGRAM.search(function) and isinstance(first, ast.List) and first.elts:
                first = first.elts[0]
            elif function not in {"which", "_which", "host_which"}:
                continue
            if isinstance(first, ast.Constant) and isinstance(first.value, str) and not first.value.startswith("-"):
                names.add(first.value)
    return names


def test_every_host_program_has_a_wrapper() -> None:
    """A program the runtime lacks is reported as missing, and pgrep of the
    sandbox never sees the Sunshine that runs on the host."""
    programs = _programs_run()

    assert {"pgrep", "pw-dump", "tailscale"} <= programs, "the search for started programs finds nothing"
    missing = programs - _wrapped_tools() - IN_THE_SANDBOX - OPTIONAL
    assert not missing, f"missing host-tool wrappers: {sorted(missing)}"


@pytest.mark.parametrize("version,date", [("26.09.19", "2026-09-19"), ("2026.09.19", "2026-09-19")])
def test_the_bundle_names_its_version_and_date(tmp_path: Path, version: str, date: str) -> None:
    step = next(block for block in re.findall(r"      - \|\n((?:        .*\n)+)", _manifest()) if "1970-01-01" in block)
    script = re.sub(r"^        ", "", step, flags=re.MULTILINE).replace("/app/", f"{tmp_path}/")

    subprocess.run(["sh", "-c", script], cwd=ROOT, env={**os.environ, "BRP_BUILD_VERSION": version}, check=True)

    installed = (tmp_path / f"share/metainfo/{APP_ID}.metainfo.xml").read_text(encoding="utf-8")
    assert f'version="{version}" date="{date}"' in installed and "1970-01-01" not in installed


def test_audio_uses_runtime_clients_and_host_pipewire_graph() -> None:
    assert {"--socket=pulseaudio", "--device=all"} <= set(re.findall(r"^  - (--\S+)$", _manifest(), re.MULTILINE))
    assert not ({"pactl", "paplay", "parecord"} & _wrapped_tools())
    assert {"pw-link", "pw-dump"} <= _wrapped_tools()


def test_sunshine_library_is_reachable() -> None:
    assert "--filesystem=xdg-config/sunshine:create" in _manifest()


@pytest.mark.parametrize("variables,passed", [({}, []), ({"LC_ALL": "C", "ENABLE_VKBASALT": "0"}, ["--env=LC_ALL=C", "--env=ENABLE_VKBASALT=0"])])
def test_bridge_keeps_arguments_and_what_a_call_sets(tmp_path, variables: dict[str, str], passed: list[str]) -> None:
    """``flatpak-spawn`` gives the program the host's environment, not the one of the call."""
    for name, script in (("sed", "echo /host/files"), ("flatpak-spawn", 'printf "%s\\n" "$@"')):
        (tmp_path / name).write_text(f"#!/bin/sh\n{script}\n")
        (tmp_path / name).chmod(0o755)
    (tmp_path / "pw-link").symlink_to(HOST_TOOL)

    result = subprocess.run([tmp_path / "pw-link", "-l", "a b", "/app/share/x"], env={"PATH": f"{tmp_path}:/usr/bin", **variables}, capture_output=True, text=True, check=True, timeout=5)

    assert result.stdout.splitlines() == ["--host", *passed, "pw-link", "-l", "a b", "/host/files/share/x"]
