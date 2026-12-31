"""The real GStreamer engine: two of them in one process, with test signals for devices."""

import itertools
import os
import queue
import threading
import time
from pathlib import Path

import pytest

from big_remote_play.players import requirements, session

if requirements.missing_packages(requirements.NEEDED):
    pytest.skip("this computer has no GStreamer WebRTC", allow_module_level=True)

from big_remote_play.players import media
from big_remote_play.players.media import CAMERA, SCREEN, VOICE, Gst, MediaEngine, Quality, Speech, candidate_host

ADDRESSES = session.local_addresses()
Gst.init(None)


def test_quality_goes_down_at_once_and_up_only_after_a_while():
    quality = Quality(media.SCREEN_STEPS)
    assert quality.report(0.3)
    assert quality.step == 2
    assert [quality.report(0.0) for _ in range(media.STEADY_REPORTS)] == [False] * (media.STEADY_REPORTS - 1) + [True]
    quality.report(0.3)
    assert quality.patience > media.STEADY_REPORTS, "a step that failed is tried again later"
    for _ in range(10):
        quality.report(0.3)
    assert quality.step == len(media.SCREEN_STEPS) - 1


def test_pictures_leave_the_best_quality_to_the_game():
    quality = Quality(media.SCREEN_STEPS, best=1)
    assert not any(quality.report(0.0) for _ in range(100))
    assert quality.step == 1


@pytest.mark.parametrize(
    ("counts", "share"),
    [
        ([(500, -1)], 0.0),
        ([(100, 0), (200, 0), (300, 20)], 0.1),
        ([(100, 5), (200, 5)], 0.0),
        ([(100, 0), (102, 1)], 1 / media.LOSS_PACKETS),
        ([(100, 1), (200, 0)], 0.0),
        ([(100, 0), (150, 400)], 1.0),
    ],
)
def test_the_loss_is_what_the_last_counts_add_up_to(counts, share):
    assert media.lost_share(counts) == pytest.approx(share)


def test_short_pauses_do_not_end_speech():
    speech = Speech()
    assert speech.update(-20.0)
    assert not any(speech.update(-60.0) for _ in range(media.SPEAKING_HOLD - 1))
    assert speech.update(-60.0)
    assert not speech.speaking


def test_only_udp_candidates_have_an_address():
    assert candidate_host("candidate:1 1 UDP 2015363327 192.168.0.2 5000 typ host") == "192.168.0.2"
    assert candidate_host("candidate:1 1 TCP 1015021823 192.168.0.2 9 typ host tcptype active") == ""
    assert candidate_host("candidate:1 1 UDP 2015363327 abc.local") == ""


class _PipeWireDevice(Gst.Device):
    pass


class _LibcameraDevice(Gst.Device):
    pass


class _V4l2Device(Gst.Device):
    def do_create_element(self, name):
        return Gst.ElementFactory.make("v4l2src", name)


def device(kind, name, **about):
    properties = Gst.Structure.new_empty("properties")
    for key, value in about.items():
        properties.set_value(key.replace("_", "."), value)
    return kind(display_name=name, device_class="Video/Source", properties=properties)


class _Monitor:
    """Like GStreamer's where PipeWire runs: unless everything is asked for, it hides the other lists."""

    def __init__(self, *devices):
        self.devices, self.everything = devices, False

    def add_filter(self, classes, _caps):
        assert classes == "Video/Source"

    def set_show_all_devices(self, everything):
        self.everything = everything

    def get_devices(self):
        return [each for each in self.devices if self.everything or isinstance(each, _PipeWireDevice)]


SCREEN_SHARED = device(_PipeWireDevice, "unknown")
VIRTUAL = device(_V4l2Device, "Virtual", device_path="/dev/video21", v4l2_device_driver="v4l2 loopback")
VIRTUAL_IN_PIPEWIRE = device(_PipeWireDevice, "Unknown device", media_role="Camera", api_v4l2_path="/dev/video21")
WEBCAM = device(_V4l2Device, "Webcam: Webcam", device_path="/dev/video0")
WEBCAM_IN_PIPEWIRE = device(_PipeWireDevice, "Webcam", media_role="Camera", api_v4l2_path="/dev/video0")
WEBCAM_IN_LIBCAMERA = device(_LibcameraDevice, "Webcam (libcamera)")
SENSOR = device(_V4l2Device, "raw sensor", device_path="/dev/video1")


@pytest.mark.parametrize(
    ("devices", "names"),
    [
        pytest.param([], [], id="none"),
        pytest.param([SCREEN_SHARED], [], id="shared screen"),
        pytest.param([SCREEN_SHARED, VIRTUAL], ["Virtual"], id="shared screen and virtual camera"),
        pytest.param([VIRTUAL_IN_PIPEWIRE, VIRTUAL], ["Virtual"], id="virtual camera listed twice"),
        pytest.param([WEBCAM, WEBCAM_IN_PIPEWIRE], ["Webcam"], id="webcam listed twice"),
        pytest.param([WEBCAM], ["Webcam: Webcam"], id="webcam without PipeWire"),
        pytest.param([WEBCAM, WEBCAM_IN_LIBCAMERA, SENSOR], ["Webcam (libcamera)"], id="webcam through libcamera"),
        pytest.param([VIRTUAL_IN_PIPEWIRE, VIRTUAL, WEBCAM], ["Webcam: Webcam", "Virtual"], id="webcam PipeWire leaves out"),
        pytest.param([device(_PipeWireDevice, "Front", media_role="Camera"), SENSOR, VIRTUAL], ["Front", "Virtual"], id="raw sensor"),
    ],
)
def test_only_cameras_are_offered_as_cameras(monkeypatch, devices, names):
    monkeypatch.setattr(Gst.DeviceMonitor, "new", lambda: _Monitor(*devices))
    assert [name for name, _make in media.list_cameras()] == names


def test_virtual_camera_is_read_unmapped(monkeypatch):
    monkeypatch.setattr(Gst.DeviceMonitor, "new", lambda: _Monitor(VIRTUAL))
    ((_name, make),) = media.list_cameras()
    assert make().get_property("io-mode").value_nick == "rw"


class Room(media.Reports):
    """Two engines whose signals reach each other, worked off by the test itself."""

    def __init__(self):
        self.work = queue.Queue()
        self.answer_waits = 0.0
        self.sides = {name: _Side(self, name) for name in ("a", "b")}

    def run(self, true, seconds=10.0):
        deadline = time.monotonic() + seconds
        while not true():
            assert time.monotonic() < deadline, "it did not happen in time"
            try:
                function, arguments = self.work.get(timeout=0.02)
            except queue.Empty:
                continue
            function(*arguments)


class _Side(media.Reports):
    def __init__(self, room, name):
        self.room, self.name = room, name
        self.links, self.speakers, self.pictures, self.ended = [], set(), {}, []
        self.engine = MediaEngine(
            self,
            lambda function, *arguments: room.work.put((function, arguments)),
            lambda seconds, function: threading.Timer(seconds, room.work.put, ((function, ()),)).start(),
            local_addresses=lambda: list(ADDRESSES),
            picture_sink=lambda: Gst.ElementFactory.make("fakesink"),
            voice_source=lambda: media.make_element("audiotestsrc", is_live=True, wave=5, volume=0.8),
            voice_sink=lambda: media.make_element("fakesink", name="voices", sync=True),
        )
        self.engine._cleaning = list  # noise is what the test speaks

    @property
    def other(self):
        return self.room.sides["b" if self.name == "a" else "a"]

    def signal(self, peer, kind, gen, body):
        work = (self.other.engine.signal, (self.name, kind, gen, body))
        threading.Timer(self.room.answer_waits if kind == "answer" else 0.0, self.room.work.put, (work,)).start()

    def link(self, peer, gen, state):
        self.links.append(state)

    def speaking(self, peer, speaking):
        (self.speakers.add if speaking else self.speakers.discard)(peer)

    def picture(self, peer, kind, sink):
        self.pictures[peer, kind] = sink

    def source_ended(self, kind, reason):
        self.ended.append((kind, reason))


def rendered(sink):
    return sink.get_property("stats").get_value("rendered") if sink is not None else 0


def pattern():
    return [media.make_element("videotestsrc", is_live=True, pattern=18), media.make_element("capsfilter", caps=Gst.Caps.from_string("video/x-raw,width=640,height=360,framerate=30/1"))]


@pytest.fixture
def room():
    if not ADDRESSES:
        pytest.skip("no private network address here")
    room = Room()
    yield room
    for side in room.sides.values():
        side.engine.end()


def connect(room, gen=1):
    a, b = room.sides["a"], room.sides["b"]
    for side in (a, b):
        side.links.clear()
        side.engine.begin()
    b.engine.add_peer("a", offer=False, gen=gen)
    a.engine.add_peer("b", offer=True, gen=gen)
    room.run(lambda: "connected" in a.links and "connected" in b.links, seconds=20.0)
    return a, b


def test_voices_are_heard_and_a_closed_microphone_is_silent(room):
    a, b = connect(room)
    a.engine.set_microphone(True)
    room.run(lambda: "a" in b.speakers and "" in a.speakers)
    a.engine.set_microphone(False)
    room.run(lambda: "a" not in b.speakers)
    assert not any(a.engine.sending().values()), "muting closes the device"


def test_every_offer_names_the_three_streams(room, monkeypatch):
    """Also when the connections are made faster than their formats are known."""
    a = room.sides["a"]
    offers = {}
    monkeypatch.setattr(a, "signal", lambda peer, kind, _gen, body: offers.update({peer: body["sdp"]}) if kind == "offer" else None)
    a.engine.begin()
    peers = [f"peer {number}" for number in range(30)]
    for peer in peers:
        a.engine.add_peer(peer, offer=True, gen=1)
    room.run(lambda: len(offers) == len(peers), seconds=20.0)
    assert {offer.count("\nm=") for offer in offers.values()} == {3}


def reports(side, peer):
    """Which reports of the other side's connection came in: what it sent, and how what it was sent arrived."""
    promise = Gst.Promise.new()
    side.engine._peers[peer].webrtc.emit("get-stats", None, promise)
    promise.wait()
    stats = promise.get_reply()
    entries = [stats.get_value(stats.nth_field_name(index)) for index in range(stats.n_fields())]
    entries = [entry for entry in entries if isinstance(entry, Gst.Structure)]
    sent = any(entry.get_value("packets-sent") for entry in entries if entry.has_field("remote-timestamp"))
    return sent, any(entry.has_field("fraction-lost") for entry in entries)


def test_both_sides_report_what_was_lost(room):
    """Without these the quality never follows the connection."""
    a, b = connect(room)
    for side in (a, b):
        side.engine.set_microphone(True)
    room.run(lambda: reports(a, "b") == reports(b, "a") == (True, True), seconds=20.0)


def lose(side, peer, one_in):
    """Packets that reach ``side`` from now on get lost, one in so many."""
    count = itertools.count(1)

    def tap(element):
        if element.get_name().startswith("nicesrc"):
            element.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, lambda *_: Gst.PadProbeReturn.OK if next(count) % one_in else Gst.PadProbeReturn.DROP)

    side.engine._peers[peer].webrtc.iterate_recurse().foreach(tap)


def test_the_screen_gets_lighter_while_packets_are_lost(room):
    a, b = connect(room)
    a.engine.open_screen(pattern)
    a.engine.set_viewers({"b"})
    quality = a.engine._sources[SCREEN].quality
    before = quality.step
    room.run(lambda: rendered(b.pictures.get(("a", SCREEN))) > 5)
    lose(b, "a", 5)
    room.run(lambda: quality.step > before, seconds=15.0)


def test_a_voice_does_not_wait_for_a_slow_connection(room):
    """What waited would be heard late, and everything after it as late."""
    room.answer_waits = 1.5
    a = room.sides["a"]
    a.engine.begin()
    a.engine.set_microphone(True)
    room.run(lambda: "" in a.speakers)
    b = room.sides["b"]
    b.engine.begin()
    a.engine.add_peer("b", offer=True, gen=1)
    b.engine.add_peer("a", offer=False, gen=1)
    ended = time.monotonic() + 1.0
    room.run(lambda: time.monotonic() > ended)
    assert not a.links
    assert a.engine._peers["b"].inputs[VOICE].get_property("current-level-buffers") == 0
    room.run(lambda: "a" in b.speakers)


def test_a_screen_leaves_only_for_its_viewers(room):
    a, b = connect(room)
    a.engine.open_screen(pattern)
    room.run(lambda: rendered(a.pictures.get(("", SCREEN))) > 3)
    assert ("a", SCREEN) not in b.pictures
    a.engine.set_viewers(frozenset({"b"}))
    room.run(lambda: rendered(b.pictures.get(("a", SCREEN))) > 5)
    a.engine.set_viewers(frozenset())
    before = rendered(b.pictures["a", SCREEN])
    ended = time.monotonic() + 0.8
    room.run(lambda: time.monotonic() > ended)
    assert rendered(b.pictures["a", SCREEN]) <= before + 3
    a.engine.stop_screen()
    assert a.pictures["", SCREEN] is None


def test_a_capture_that_closes_is_reported(room):
    a, _b = connect(room)
    a.engine.open_screen(lambda: [media.make_element("videotestsrc", is_live=True, num_buffers=3)])
    room.run(lambda: a.ended)
    assert a.ended == [(SCREEN, "closed")]
    assert not a.engine.sending()[SCREEN]


def test_a_speaker_that_fails_is_reported(room):
    a, _b = connect(room)
    voices = a.engine._call.get_by_name("voices")
    voices.message_full(Gst.MessageType.ERROR, Gst.ResourceError.quark(), Gst.ResourceError.NOT_FOUND, "gone", None, "", "", 0)
    room.run(lambda: a.ended)
    assert a.ended == [("speaker", "failed")]


def test_each_connection_uses_the_addresses_of_now(room, monkeypatch):
    a, _b = connect(room)
    monkeypatch.setattr(a.engine, "_local_addresses", lambda: ["192.0.2.7"])
    a.engine.add_peer("c", offer=False, gen=1)
    assert a.engine._addresses == {"192.0.2.7"}


def test_a_connection_can_be_made_again_and_again(room):
    for gen in range(1, 6):
        a, b = connect(room, gen)
        a.engine.use_camera(lambda: pattern()[0])
        a.engine.set_camera(True)
        room.run(lambda b=b: rendered(b.pictures.get(("a", CAMERA))) > 2)
        a.engine.remove_peer("b")
        b.engine.remove_peer("a")
        assert b.pictures["a", CAMERA] is None
    a.engine.end()
    assert not any(a.engine.sending().values())


def threads():
    return sorted(Path("/proc/self/task", thread, "comm").read_text().strip() for thread in os.listdir("/proc/self/task"))


def test_the_router_is_never_asked_to_open_a_port(room):
    connect(room)
    assert not [name for name in threads() if name.startswith("gupnp")]


def test_a_call_that_ended_leaves_nothing_open(room):
    left = []
    for gen in range(1, 5):
        a, b = connect(room, gen)
        a.engine.set_microphone(True)
        a.engine.open_screen(pattern)
        a.engine.set_viewers(frozenset({"b"}))
        room.run(lambda b=b: rendered(b.pictures.get(("a", SCREEN))) > 2)
        for side in (a, b):
            side.engine.end()
            side.pictures.clear()
        room.run(room.work.empty)
        left.append(len(os.listdir("/proc/self/fd")))
    assert left[-1] == left[1], left
