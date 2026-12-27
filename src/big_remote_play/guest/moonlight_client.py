from __future__ import annotations

import logging
import os
import re
import secrets
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO, cast

from big_remote_play.guest.moonlight_audio import MoonlightAudioReport
from big_remote_play.host.game_windows import process_parents
from big_remote_play.utils.flatpak_host import host_which, inside_flatpak
from big_remote_play.utils.moonlight_config import paired_host_certificate

_log = logging.getLogger("big-remoteplay")


# Logged by moonlight-common-c (never translated) once the video stream is
# set up after the RTSP handshake; an error window never prints them.
STREAM_STARTED_MARKERS = ("Starting video stream", "IDR frame request sent")
# Also from moonlight-common-c: a stream that ended by itself ("Connection
# terminated: -1" after the network stopped answering), and the control
# channel's measured round trip while data piles up on the way.
STREAM_TERMINATED_MARKER = "Connection terminated:"
_NET_LATENCY = re.compile(r"net latency: (\d+) ms")


FLATPAK_ID = "com.moonlight_stream.Moonlight"


def moonlight_command(which: Callable[[str], str | None] = host_which, home: Path | None = None) -> str | list[str] | None:
    """How to run Moonlight: its program, or the Flatpak when only that is installed.

    Its settings are read from the Flatpak's folder too (see moonlight_config),
    so a Flatpak-only computer must also be able to start it.
    """
    native = next((name for name in ("moonlight-qt", "moonlight") if which(name)), None)
    if native:
        return native
    flatpak = which("flatpak")
    home = home or Path.home()
    if flatpak and any((root / FLATPAK_ID).is_dir() for root in (Path("/var/lib/flatpak/app"), home / ".local/share/flatpak/app")):
        return [flatpak, "run", FLATPAK_ID]
    return None


def _argv(command: str | list[str] | None) -> list[str]:
    if command is None:
        return []
    return [command] if isinstance(command, str) else list(command)


def _started_by(pid: int) -> list[int]:
    """Every process below ``pid``."""
    below = {pid}
    parents = process_parents()
    while found := {child for child, parent in parents.items() if parent in below} - below:
        below |= found
    return sorted(below - {pid})


def _stop_outside(process: subprocess.Popen[str], *, kill: bool) -> None:
    """End a Moonlight started from inside our own Flatpak, where only the bridge to it is our child."""
    command = cast(list[str], process.args)
    in_flatpak = FLATPAK_ID in command
    if kill or in_flatpak:
        # The bridge passes TERM on, but not KILL, and Moonlight's own sandbox keeps
        # TERM from it. The arguments tell this Moonlight from another one of the user.
        # TERM goes to the program alone: its sandbox, and so the bridge, then ends after it.
        arguments = re.escape(" ".join(command[command.index(FLATPAK_ID) + 1 if in_flatpak else 1 :]))
        pattern = arguments if kill else f"^([^ ]*/)?moonlight(-qt)? {arguments}$"
        try:
            subprocess.run(["pkill", "-KILL" if kill else "-TERM", "-u", str(os.getuid()), "-f", "--", pattern], capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            _log.warning("Moonlight was not asked to close: %s", error)
    if kill:
        process.kill()
    elif not in_flatpak:
        process.terminate()


@dataclass(frozen=True)
class StreamEnd:
    """How a running stream ended: Moonlight's error code and the worst delay."""

    code: int
    peak_latency_ms: int


class MoonlightClient:
    def __init__(self, logger: Any | None = None) -> None:
        self.process: subprocess.Popen[str] | None = None
        self.connected_host: str | None = None
        self._pair_process: subprocess.Popen[str] | None = None
        self._pair_cancel = threading.Event()
        self._pair_lock = threading.Lock()
        self.logger = logger
        self.stream_confirmed = threading.Event()
        # Moonlight's sound messages for the current connection.
        self.audio = MoonlightAudioReport()
        self._end_lock = threading.Lock()
        self._stream_end: StreamEnd | None = None
        self._peak_latency_ms = 0

    def _stop(self, process: subprocess.Popen[str], *, kill: bool = False) -> None:
        """End Moonlight, also inside the Flatpak's sandbox.

        The sandbox's outer process ends alone and leaves the program running.
        ``flatpak run --die-with-parent`` is no way out: it follows the thread
        that started it, so the stream would end with the connecting worker.
        """
        if inside_flatpak():
            _stop_outside(process, kill=kill)
            return
        inside = _started_by(process.pid) if FLATPAK_ID in cast(list[str], process.args) else []
        for pid in inside:
            try:
                os.kill(pid, signal.SIGKILL if kill else signal.SIGTERM)
            except OSError:
                pass  # it ended meanwhile
        if kill:
            process.kill()
        elif not inside:
            process.terminate()

    def note_line(self, line: str) -> None:
        """Remember a stream that ended by itself, from one line of output."""
        latency = _NET_LATENCY.search(line)
        if latency:
            with self._end_lock:
                self._peak_latency_ms = max(self._peak_latency_ms, int(latency.group(1)))
            return
        if STREAM_TERMINATED_MARKER not in line:
            return
        try:
            code = int(line.rsplit(":", 1)[1].strip())
        except (IndexError, ValueError):
            code = -1
        with self._end_lock:
            self._stream_end = StreamEnd(code, self._peak_latency_ms)
            peak = self._peak_latency_ms
        _log.warning("Moonlight: the stream ended by itself (code %d, worst network delay %d ms)", code, peak)

    def take_stream_end(self) -> StreamEnd | None:
        """The stream's end, once: Moonlight then still shows its own message."""
        with self._end_lock:
            end, self._stream_end = self._stream_end, None
            return end

    def _prepare_ip(self, ip):
        """Prepares IP for Moonlight CLI."""
        if not ip:
            return ""
        clean_ip = ip.strip()

        # Remove brackets if present to facilitate processing
        was_bracketed = clean_ip.startswith("[") and clean_ip.endswith("]")
        if was_bracketed:
            clean_ip = clean_ip[1:-1]

        if ":" in clean_ip and "%" not in clean_ip and clean_ip.startswith("fe80"):
            try:
                # Get interface with default route
                route = subprocess.check_output(["ip", "-6", "route", "show", "default"], text=True, timeout=5).split()
                if "dev" in route:
                    dev_idx = route.index("dev") + 1
                    if dev_idx < len(route):
                        iface = route[dev_idx]
                        clean_ip = f"{clean_ip}%{iface}"
                else:
                    # Dumb fallback: get first UP interface that is not lo
                    try:
                        import json

                        out = subprocess.check_output(["ip", "-j", "addr"], text=True, timeout=5)
                        for i in json.loads(out):
                            if i["ifname"] != "lo" and "UP" in i["flags"]:
                                clean_ip = f"{clean_ip}%{i['ifname']}"
                                break
                    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                        pass
            except (OSError, subprocess.SubprocessError):
                pass

        return clean_ip

    def target_address(self, address: str, port: int = 47989) -> str:
        """Moonlight host argument; bracket IPv6 when appending a custom port."""
        clean = self._prepare_ip(address)
        if not clean or clean.startswith("-") or any(c.isspace() for c in clean):
            raise ValueError("Invalid host address")
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError("Invalid host port")
        if port == 47989:
            return clean
        return f"[{clean}]:{port}" if ":" in clean else f"{clean}:{port}"

    def connect(self, ip: str, **kw: Any) -> bool:
        if self.is_connected():
            return False
        moonlight_cmd = _argv(moonlight_command())
        if not moonlight_cmd:
            return False

        try:
            target_ip = self.target_address(ip, kw.get("port", 47989))

            cmd = [*moonlight_cmd]
            # Qt's own option places Moonlight's window; the stream then opens
            # on that screen (guest/local_screens.py). Only "WxH+X+Y" is accepted.
            geometry = str(kw.get("window_geometry") or "")
            if re.fullmatch(r"\d{1,5}x\d{1,5}[+-]\d{1,6}[+-]\d{1,6}", geometry):
                cmd += ["-qwindowgeometry", geometry]
            cmd += ["stream", target_ip, "Desktop"]
            if kw.get("width") and kw.get("height") and kw.get("width") != "custom":
                cmd.extend(["--resolution", f"{kw['width']}x{kw['height']}"])
            if kw.get("fps") and kw.get("fps") != "custom":
                cmd.extend(["--fps", str(kw["fps"])])
            if kw.get("bitrate"):
                cmd.extend(["--bitrate", str(kw["bitrate"])])
            cmd.extend(["--display-mode", kw.get("display_mode", "borderless")])
            # Explicitly override the host-audio request, including False.
            cmd.append("--audio-on-host" if kw.get("play_audio_on_host", False) else "--no-audio-on-host")
            # Do not force --quit-after: that closes the remote application.
            # Respect Moonlight's saved advanced preference instead.
            if kw.get("hw_decode", True):
                cmd.extend(["--video-decoder", "auto"])
            else:
                cmd.extend(["--video-decoder", "software"])

            if self.logger:
                self.logger.info(f"Connecting to {ip} (target: {target_ip}) with options: {kw}")
                self.logger.info(f"Command: {' '.join(cmd)}")

            cancel_event = kw.get("cancel_event")
            if cancel_event is not None and cancel_event.is_set():
                return False
            # Output is always read: it is how a real stream is told apart from
            # a Moonlight window that only shows an error.
            self.stream_confirmed = threading.Event()
            self.audio = MoonlightAudioReport()
            with self._end_lock:
                self._stream_end, self._peak_latency_ms = None, 0
            self.process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            if cancel_event is not None and cancel_event.is_set():
                self.disconnect()
                return False
            self.connected_host = ip

            logger = self.logger
            confirmed = self.stream_confirmed
            audio = self.audio
            note_line = self.note_line

            def read_output(pipe: TextIO) -> None:
                for line in iter(pipe.readline, ""):
                    # A real text pipe yields only strings. Stop cleanly if a
                    # substituted process boundary violates that contract;
                    # otherwise a background exception can outlive the task.
                    if not isinstance(line, str):
                        break
                    if not confirmed.is_set() and any(marker in line for marker in STREAM_STARTED_MARKERS):
                        confirmed.set()
                    note_line(line)
                    kind, keep = audio.note(line)
                    if logger and line.strip() and keep:
                        logger.info(f"[Moonlight]{' [AUDIO]' if kind else ''} {line.strip()}")
                pipe.close()

            if self.process.stdout:
                threading.Thread(target=read_output, args=(self.process.stdout,), daemon=True).start()

            try:
                exit_code = self.process.wait(timeout=1.0)
                msg = f"Moonlight ended prematurely (Code {exit_code})"
                if self.logger:
                    self.logger.error(msg)
                return False
            except subprocess.TimeoutExpired:
                pass

            return True
        except Exception as e:  # noqa: BLE001 - the caller tells the person it did not connect
            if self.logger:
                self.logger.error(f"Error connecting: {e}")
            return False

    def wait_for_stream(self, timeout: float = 30.0) -> bool:
        """Block until Moonlight reports that video is flowing.

        Returns False on timeout, or as soon as Moonlight exits without having
        started a stream (for example after an error dialog is closed).
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.stream_confirmed.wait(0.5):
                return self.is_connected()
            if not self.is_connected():
                return False
        return False

    def is_connected(self) -> bool:
        return bool(self.process and self.process.poll() is None)

    def disconnect(self):
        self._pair_cancel.set()
        pairing = self._pair_process
        if pairing is not None and pairing.poll() is None:
            try:
                self._stop(pairing)
            except OSError:
                pass
        process = self.process  # another thread may clear it when the stream ends
        if process is None or process.poll() is not None:
            return pairing is not None
        try:
            self._stop(process)
            process.wait(timeout=5)
            stopped = True
        except (OSError, subprocess.SubprocessError):
            self._stop(process, kill=True)
            stopped = False
        self.process = None
        self.connected_host = None
        return stopped

    def pair(self, host_ip: str, on_pin_callback: Callable[[str], None] | None = None, *, port: int = 47989, cancel_event: threading.Event | None = None) -> bool:
        """Use the upstream --pin option, without parsing localized output.

        Pairing owns a separate process: it must never be reported as streaming
        or overwrite a running stream. Timeout/cancellation cannot become success.
        """
        moonlight_cmd = _argv(moonlight_command())
        if not moonlight_cmd or not self._pair_lock.acquire(blocking=False):
            return False
        process = None
        try:
            self._pair_cancel.clear()
            if cancel_event is not None and cancel_event.is_set():
                return False
            pin = f"{secrets.randbelow(10000):04d}"
            command = [*moonlight_cmd, "pair", self.target_address(host_ip, port), "--pin", pin]
            # Current Moonlight can finish pairing yet leave the process
            # running. The certificate it stores for the host appears (or
            # changes) only after the PIN was accepted, so that is the signal.
            certificate_before = paired_host_certificate(host_ip)
            process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
            self._pair_process = process
            if cancel_event is not None and cancel_event.is_set():
                self._stop(process)
                return False
            if on_pin_callback:
                on_pin_callback(pin)
            deadline = time.monotonic() + 90
            next_check = time.monotonic() + 1.0
            while not self._pair_cancel.is_set() and not (cancel_event is not None and cancel_event.is_set()):
                if time.monotonic() >= deadline:
                    return False
                try:
                    return process.wait(timeout=0.25) == 0 and not self._pair_cancel.is_set() and not (cancel_event is not None and cancel_event.is_set())
                except subprocess.TimeoutExpired:
                    pass
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + 1.0
                    certificate = paired_host_certificate(host_ip)
                    if certificate and certificate != certificate_before:
                        return not self._pair_cancel.is_set() and not (cancel_event is not None and cancel_event.is_set())
            return False
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if self.logger:
                self.logger.error(f"Pairing failed: {exc}")
            return False
        finally:
            try:
                if process is not None and process.poll() is None:
                    # A graceful stop lets Moonlight release its profile before
                    # the next command (list/stream) uses it.
                    self._stop(process)
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self._stop(process, kill=True)
                        process.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
            finally:
                self._pair_process = None
                self._pair_lock.release()
