"""Big Remote Play and the Android application talking to each other, on a real device or an emulator.

Run by hand, with the test APKs of the Android project installed:

    python3 tests/players_android_lab.py --address 192.168.0.2 [--serial emulator-5554]

``--address`` is where the Android device reaches this computer. The sounds are tones on
the sinks named with ``--microphone`` and ``--speaker``, so a private sound server can be
used (PULSE_SERVER); the Android device's own sinks are named with ``--android-…``.
"""

from __future__ import annotations

import argparse
import math
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst

from big_remote_play.players import media
from players_lab import Device, until

RUNNER = "io.github.bigremoteplay.controller.debug.test/androidx.test.runner.AndroidJUnitRunner"


class Desktop(Device):
    """A session with the real engine, on chosen sound devices."""

    def __init__(self, folder: Path, options: argparse.Namespace) -> None:
        super().__init__(folder, "Lab desktop")
        self.speaking: frozenset[str] = frozenset()
        self.pictures: dict[str, Gst.Element | None] = {}
        self.players._find_addresses = lambda: (options.address,)
        box = self.players._media
        box._make = lambda: media.MediaEngine(
            self.players,
            lambda work, *arguments: self.players._loop.call_soon_threadsafe(work, *arguments),
            self.players._loop.call_later,
            local_addresses=lambda: [options.address],
            picture_sink=lambda: Gst.ElementFactory.make("fakesink"),
        )
        box.microphone, box.speaker = f"{options.microphone}.monitor", options.speaker

        if options.trace:
            self._trace()

    def _trace(self) -> None:
        for name in ("signal", "link"):
            told = getattr(self.players, name)

            def tell(*arguments, told=told, name=name) -> None:
                print(f"{time.monotonic():10.2f}  out {name} {[str(each)[:90] for each in arguments[1:]]}", flush=True)
                told(*arguments)

            setattr(self.players, name, tell)

    def speaking_changed(self, speaking) -> None:
        self.speaking = speaking

    def picture_changed(self, device: str, kind: str, picture) -> None:
        self.pictures[device + kind] = picture


def tone(sink: str, seconds: float) -> subprocess.Popen:
    # Bursts, as in speech: noise suppression takes a steady sound away.
    burst = "wave=ticks freq=300 sine-periods-per-tick=60 tick-interval=300000000 apply-tick-ramp=true"
    pipeline = f"audiotestsrc {burst} volume=0.6 num-buffers={int(seconds * 47)} ! audioconvert ! pulsesink device={sink}"
    return subprocess.Popen(["gst-launch-1.0", "-q", *pipeline.split()])


def loudness(sink: str, seconds: float = 1.0) -> float:
    """Decibels of what ``sink`` plays now."""
    with subprocess.Popen(["parec", "--rate=48000", "--channels=1", "--format=s16le", f"--device={sink}.monitor"], stdout=subprocess.PIPE) as recorder:
        assert recorder.stdout is not None
        data = recorder.stdout.read(int(48000 * seconds) * 2)
        recorder.terminate()
    samples = struct.unpack(f"<{len(data) // 2}h", data)
    return 10 * math.log10(sum(sample * sample for sample in samples) / len(samples) / 32768**2 + 1e-9)


class Story:
    def __init__(self, options: argparse.Namespace, folder: Path) -> None:
        self.options = options
        self.desktop = Desktop(folder, options)
        self.phone = ""
        self.failed = 0
        self.begun = time.monotonic()

    def check(self, what: str, holds: bool, measured: object = "") -> None:
        self.failed += not holds
        print(f"{time.monotonic() - self.begun:5.1f} s  {'pass' if holds else 'FAIL'}  {what}  {measured}", flush=True)

    def tell(self, order: str) -> None:
        self.desktop.players.write(self.phone, order)

    def ask(self, order: str) -> str:
        before = len(self.desktop.arrived)
        self.tell(order)
        until(lambda: len(self.desktop.arrived) > before, 30)
        return self.desktop.arrived[-1].text

    def connected(self) -> bool:
        members = self.desktop.call.members
        return bool(members) and members[0].link == "connected"

    def run(self) -> None:
        desktop, options = self.desktop, self.options
        desktop.start()
        made: list = []
        desktop.players.invite(made.append)
        until(lambda: made)
        adb = ["adb", *(["-s", options.serial] if options.serial else [])]
        command = ["shell", "am", "instrument", "-w", "-e", "class", "com.limelight.brp.players.LabPhone", "-e", "invite", made[0].to_uri(), RUNNER]
        phone = subprocess.Popen([*adb, *command], stdout=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            self.story()
        finally:
            if self.phone:
                self.tell("stop")
            desktop_report = phone.communicate(timeout=30)[0]
            desktop.stop()
            if "OK (1 test)" not in desktop_report:
                self.failed += 1
                print(desktop_report)

    def story(self) -> None:
        desktop = self.desktop
        until(lambda: desktop.asked, 30)
        request, code = desktop.asked[0]
        self.check("the phone asks with a safety code", len(code) == 7, request.name)
        desktop.players.answer_pair(request.id, True)
        self.phone = request.id
        until(lambda: desktop.players.overview.player(request.id) and desktop.players.overview.player(request.id).online, 15)
        text = "Olá 👋🏽 שלום 日本語"
        self.check("messages go both ways", self.ask(text) == f"heard: {text}")
        self.check("the message is confirmed", desktop.messages(self.phone)[0].state == "delivered")
        self.check("the answer quotes it", desktop.messages(self.phone)[1].reply_to == desktop.messages(self.phone)[0].id)

        begun = time.monotonic()
        desktop.players.call(self.phone)
        self.tell("answer")
        until(self.connected, 20)
        self.check("Linux calls Android", True, f"{time.monotonic() - begun:.2f} s")
        self.voices()
        self.screen()
        desktop.players.leave_call()
        until(lambda: desktop.call.state == "idle")

        self.tell("call")
        until(lambda: desktop.call.state == "ringing", 15)
        desktop.players.accept_call()
        until(self.connected, 20)
        self.check("Android calls Linux", True)
        self.tell("hang up")
        until(lambda: desktop.call.state == "idle", 10)
        self.check("Android ends the call", desktop.call.ended == "ended", desktop.call.ended)
        desktop.players.call(self.phone)
        until(lambda: desktop.call.state == "calling")
        self.tell("decline")
        until(lambda: desktop.call.state == "idle", 15)
        self.check("Android declines", desktop.call.ended == "declined", desktop.call.ended)

    def voices(self) -> None:
        desktop, options = self.desktop, self.options
        sound = tone(options.microphone, 5)
        time.sleep(1.5)
        self.check("Linux hears its own microphone", "" in desktop.speaking)
        heard = self.ask("who speaks")
        self.check("Android hears Linux", heard == "you", f"{heard}, {loudness(options.android_speaker):.0f} dB" if options.android_speaker else heard)
        if options.trace:
            print(self.ask("statistics"))
        sound.wait()
        if not options.android_microphone:
            return
        sound = tone(options.android_microphone, 5)
        time.sleep(1.5)
        self.check("Linux hears Android", self.phone in desktop.speaking, f"{loudness(options.speaker):.0f} dB")
        self.tell("mute")
        until(lambda: desktop.call.members[0].muted, 10)
        time.sleep(1)
        level = loudness(options.speaker)
        self.check("a muted Android is silent", level < -70 and self.phone not in desktop.speaking, f"{level:.0f} dB")
        sound.wait()
        self.tell("unmute")
        until(lambda: not desktop.call.members[0].muted, 10)

    def screen(self) -> None:
        desktop = self.desktop
        caps = Gst.Caps.from_string("video/x-raw,width=1920,height=1080,framerate=30/1")
        desktop.players.open_screen(lambda: [media.make_element("videotestsrc", is_live=True, pattern=18), media.make_element("capsfilter", caps=caps)])
        desktop.players.present(None)
        until(lambda: desktop.call.presenter == desktop.id, 10)
        self.tell("watch")
        until(lambda: desktop.call.viewers == (self.phone,), 15)
        time.sleep(1)
        count = self.ask("count screen")
        self.check("Android sees the screen of Linux", int(count.split()[0]) >= 30, f"{count} in 3 s")
        desktop.players.stop_presenting()
        until(lambda: desktop.call.presenter == "", 10)
        self.tell("camera on")
        until(lambda: desktop.pictures.get(self.phone + "camera") is not None, 20)
        sink = desktop.pictures[self.phone + "camera"]
        until(lambda: sink.get_property("stats").get_value("rendered") > 0, 20)
        before = sink.get_property("stats").get_value("rendered")
        time.sleep(3)
        shown = sink.get_property("stats").get_value("rendered") - before
        size = sink.get_static_pad("sink").get_current_caps().get_structure(0)
        self.check("Linux sees the camera of Android", shown >= 20, f"{shown} in 3 s, {size.get_value('width')}x{size.get_value('height')}")
        self.tell("camera off")
        until(lambda: not desktop.call.members[0].camera, 10)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--address", required=True)
    parser.add_argument("--serial", default="")
    parser.add_argument("--microphone", required=True)
    parser.add_argument("--speaker", required=True)
    parser.add_argument("--android-microphone", default="")
    parser.add_argument("--android-speaker", default="")
    parser.add_argument("--trace", action="store_true", help="print each step of the direct connection")
    Gst.init(None)
    with tempfile.TemporaryDirectory() as folder:
        story = Story(parser.parse_args(), Path(folder))
        story.run()
    return 1 if story.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
