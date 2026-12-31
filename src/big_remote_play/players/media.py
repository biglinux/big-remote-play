"""The sound and pictures of a call, with GStreamer's WebRTC.

One pipeline holds a connection to each person and the mixed voices; the
microphone, the camera and the screen are pipelines of their own, so that
turning one off really closes the device. Each source is encoded once and its
packets go to everyone who receives it.

Every connection carries three streams from the start (voice, camera, screen).
Turning one on or off is only sending or not sending, never a renegotiation.

Loaded on the first call: nothing else in the program needs GStreamer, and a
missing plugin must not keep anyone from playing.
"""

from __future__ import annotations

import ctypes
import itertools
import logging
import os
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstSdp", "1.0")
gi.require_version("GstVideo", "1.0")
gi.require_version("GstWebRTC", "1.0")
from gi.repository import Gst, GstSdp, GstVideo, GstWebRTC

from big_remote_play.players.protocol import private_host

_log = logging.getLogger("big-remoteplay")

VOICE, CAMERA, SCREEN = "voice", "camera", "screen"
KINDS = (VOICE, CAMERA, SCREEN)
_PAYLOADS = {VOICE: 111, CAMERA: 96, SCREEN: 98}
_MTU = 1200
JITTER_MS = 60
SPEAKING_DB = -45.0
SPEAKING_HOLD = 4  # level messages of silence before someone is no longer speaking
QUIET_SECONDS = 0.6
STATS_SECONDS = 2
REPORTS_SECONDS = 1
REPORTS_BYTES = 25_000.0  # per second, a limit for requests and reports that connections without loss never come near
# The property that keeps this call out of what Sunshine records (utils/audio.py).
CALL_PROPERTY = "big-remote-play.players"

# Screen quality, best first: width, height, frames per second, bits per second.
SCREEN_STEPS = ((1920, 1080, 15, 2_500_000), (1280, 720, 15, 1_400_000), (1280, 720, 8, 700_000), (960, 540, 5, 350_000))
CAMERA_STEPS = ((640, 480, 20, 600_000), (480, 360, 15, 350_000), (320, 240, 10, 160_000))
LOSS_DOWN, LOSS_UP = 0.08, 0.02
STEADY_REPORTS = 6  # good reports before trying the next better step
LOSS_COUNTS = 4  # the last counts of packets sent and lost that are compared: a report can be lost too
LOSS_PACKETS = 30  # one packet lost out of a few says nothing


def _caps(kind: str, ssrc: int) -> Gst.Caps | None:
    payload = _PAYLOADS[kind]
    if kind == VOICE:
        text = f"application/x-rtp,media=audio,encoding-name=OPUS,clock-rate=48000,encoding-params=(string)2,payload={payload},minptime=(string)10,useinbandfec=(string)1"
    else:
        text = f"application/x-rtp,media=video,encoding-name=VP8,clock-rate=90000,payload={payload},rtcp-fb-nack=(boolean)true,rtcp-fb-nack-pli=(boolean)true,rtcp-fb-ccm-fir=(boolean)true"
    return Gst.Caps.from_string(f"{text},ssrc=(uint){ssrc}")


def candidate_host(candidate: str) -> str:
    """The address of a UDP candidate, ``""`` for anything else."""
    parts = candidate.removeprefix("candidate:").split()
    return parts[4] if len(parts) >= 8 and parts[2].lower() == "udp" and parts[6] == "typ" else ""


def lost_share(counts: Sequence[tuple[int, int]]) -> float:
    """How much was lost between the first and the last count, each the packets sent and lost until then."""
    (sent_before, lost_before), (sent, lost) = counts[0], counts[-1]
    return min(max(lost - lost_before, 0) / max(sent - sent_before, LOSS_PACKETS), 1.0)


def make_element(factory: str, **properties: Any) -> Gst.Element:
    element = Gst.ElementFactory.make(factory)
    if element is None:
        raise RuntimeError(f"GStreamer has no {factory}")
    for name, value in properties.items():
        element.set_property(name.replace("_", "-"), value)
    return element


def _never_ask_the_router(webrtc: Gst.Element) -> None:
    """libnice asks the router to open its ports (UPnP) unless told not to.

    Through GObject itself: ``ice-agent`` is a floating object, and PyGObject
    would take over the only reference ``webrtcbin`` has to it.
    """
    library = ctypes.CDLL("libgobject-2.0.so.0")
    end, ice, agent = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    library.g_object_get(ctypes.c_void_p(hash(webrtc)), b"ice-agent", ctypes.byref(ice), end)
    library.g_object_get(ice, b"agent", ctypes.byref(agent), end)
    library.g_object_set(agent, b"upnp", ctypes.c_int(0), end)
    for each in (agent, ice):
        library.g_object_unref(each)


def _stream_properties(name: str) -> Gst.Structure | None:
    return Gst.Structure.new_from_string(f'props,media.role=(string)phone,media.name=(string)"{name}",{CALL_PROPERTY}=(string)call')


@dataclass
class Speech:
    """Turns sound levels into speaking or silent, without flicker."""

    speaking: bool = False
    silence: int = 0
    heard: float = 0.0  # when the last level came

    def update(self, decibels: float) -> bool:
        """Whether the state changed."""
        if decibels >= SPEAKING_DB:
            self.silence = 0
            changed = not self.speaking
            self.speaking = True
            return changed
        self.silence += 1
        if self.speaking and self.silence >= SPEAKING_HOLD:
            self.speaking = False
            return True
        return False


@dataclass
class Quality:
    """Which step of a picture's quality the slowest viewer can take."""

    steps: tuple[tuple[int, int, int, int], ...]
    step: int = 1
    best: int = 0  # the best step allowed now
    good: int = 0
    patience: int = STEADY_REPORTS
    climbed: bool = False  # the present step is one that was tried, not yet proved

    def report(self, loss: float) -> bool:
        """The worst loss of the last seconds; whether the step changed."""
        if loss > LOSS_DOWN:
            # A better step that failed is tried again later each time.
            if self.climbed:
                self.patience = min(self.patience * 2, 60)
            self.good, self.climbed = 0, False
            if self.step < len(self.steps) - 1:
                self.step += 1
                return True
            return False
        self.good = self.good + 1 if loss < LOSS_UP else 0
        if self.good < self.patience:
            return False
        self.climbed = False
        if self.step > self.best:
            self.step -= 1
            self.good, self.climbed = 0, True
            return True
        return False


@dataclass
class _Source:
    """One encoded source: its pipeline, and the sequence its packets go on with."""

    kind: str
    ssrc: int
    pipeline: Gst.Pipeline | None = None
    quality: Quality | None = None
    next_sequence: int = 0
    receivers: frozenset[str] = frozenset()


@dataclass
class _Peer:
    id: str
    gen: int
    bin: Gst.Bin
    webrtc: Gst.Element
    inputs: dict[str, Gst.Element]
    handlers: list[int] = field(default_factory=list)
    speech: Speech = field(default_factory=Speech)
    mixer_pad: Gst.Pad | None = None
    ready: bool = False  # the formats of its three streams are known: before that an offer names none
    offers: bool = False
    early_offer: dict[str, Any] | None = None
    remote_set: bool = False
    early_candidates: list[tuple[int, str]] = field(default_factory=list)
    connected: bool = False
    gone: bool = False
    counts: defaultdict[str, deque[tuple[int, int]]] = field(default_factory=lambda: defaultdict(lambda: deque(maxlen=LOSS_COUNTS)))  # by kind, see lost_share


class Reports:
    """What the engine tells its owner; every method is called on the owner's thread."""

    def signal(self, peer: str, kind: str, gen: int, body: dict[str, Any]) -> None: ...

    def link(self, peer: str, gen: int, state: str) -> None: ...

    def speaking(self, peer: str, speaking: bool) -> None: ...  # "" is this device

    def picture(self, peer: str, kind: str, sink: Any) -> None: ...  # None when it ended

    def source_ended(self, kind: str, reason: str) -> None: ...


class MediaEngine:
    """Implements :class:`big_remote_play.players.calls.Media`.

    Public methods run on the owner's thread. GStreamer calls back on its own
    threads; those callbacks only pass data on, through ``post``.
    """

    def __init__(
        self,
        reports: Reports,
        post: Callable[..., None],
        schedule: Callable[[float, Callable[[], None]], Any],
        *,
        local_addresses: Callable[[], list[str]],
        picture_sink: Callable[[], Gst.Element] | None = None,
        voice_source: Callable[[], Gst.Element] | None = None,
        voice_sink: Callable[[], Gst.Element] | None = None,
    ) -> None:
        if not Gst.is_initialized():
            Gst.init(None)
        self._reports = reports
        self._post = post
        self._schedule = schedule
        self._local_addresses = local_addresses
        self._picture_sink = picture_sink or (lambda: make_element("gtk4paintablesink"))
        self._voice_source = voice_source or self._microphone
        self._voice_sink = voice_sink or self._speaker
        self._clock = Gst.SystemClock.obtain()
        self._addresses: frozenset[str] = frozenset()
        self._base_time = 0
        self._call: Gst.Pipeline | None = None
        self._mixer: Gst.Element | None = None
        self._volume: Gst.Element | None = None
        self._peers: dict[str, _Peer] = {}
        self._speech = Speech()
        self._lock = threading.Lock()  # guards the receivers and inputs read by the packet callbacks
        ssrc = int.from_bytes(os.urandom(3), "big") << 4
        self._sources = {kind: _Source(kind, ssrc + index + 1, quality={CAMERA: Quality(CAMERA_STEPS), SCREEN: Quality(SCREEN_STEPS)}.get(kind)) for index, kind in enumerate(KINDS)}
        self._probe = f"brp-voices-{os.getpid()}-{ssrc}"
        self.microphone_device = ""
        self.speaker_device = ""
        self.voice_volume = 1.0
        self._camera: Callable[[], Gst.Element] | None = None
        self._watching_quality = False
        self._best_step = 0

    # The call

    def begin(self) -> None:
        if self._call is not None:
            return
        self._base_time = self._clock.get_time()
        call = Gst.Pipeline.new("call")
        # Silence keeps the mix running while nobody speaks, and is what
        # Sunshine finds first, before any voice.
        silence = make_element("audiotestsrc", is_live=True, wave=4)
        self._mixer = make_element("audiomixer", latency=20 * Gst.MSECOND)
        mix = make_element("capsfilter", caps=Gst.Caps.from_string("audio/x-raw,format=S16LE,rate=48000,channels=2,layout=interleaved"))
        self._volume = make_element("volume", volume=self.voice_volume)
        elements = [self._mixer, make_element("audioconvert"), make_element("audioresample"), mix, self._volume]
        if Gst.ElementFactory.find("webrtcechoprobe"):
            probe = make_element("webrtcechoprobe")
            probe.set_name(self._probe)
            elements.append(probe)
        elements += [make_element("queue", max_size_time=200 * Gst.MSECOND), self._voice_sink()]
        for element in (silence, *elements):
            call.add(element)
        silence.link_filtered(self._mixer, Gst.Caps.from_string("audio/x-raw,rate=48000,channels=2"))
        for one, following in itertools.pairwise(elements):
            one.link(following)
        self._call = call
        self._start(call)

    def _start(self, pipeline: Gst.Pipeline, state: Gst.State = Gst.State.PLAYING) -> None:
        """All pipelines share clock and base time: packets keep their times across them, and the echo is found."""
        pipeline.use_clock(self._clock)
        pipeline.set_start_time(Gst.CLOCK_TIME_NONE)
        pipeline.set_base_time(self._base_time)
        pipeline.get_bus().set_sync_handler(self._on_message, pipeline.get_name())
        pipeline.set_state(state)

    def end(self) -> None:
        for kind in KINDS:
            self._stop_source(kind)
        for peer in list(self._peers):
            self.remove_peer(peer)
        if self._call is not None:
            self._stop_pipeline(self._call)
            self._call = self._mixer = self._volume = None
            # The C library keeps the pictures' memory for itself, up to 200 MB of it, unless asked.
            self._schedule(2.0, lambda: ctypes.CDLL(None).malloc_trim(0))
        self._speech = Speech()

    @staticmethod
    def _stop_pipeline(pipeline: Gst.Pipeline) -> None:
        pipeline.set_state(Gst.State.NULL)
        bus = pipeline.get_bus()
        bus.set_sync_handler(None, None)
        bus.set_flushing(True)

    def set_voice_volume(self, volume: float) -> None:
        self.voice_volume = max(0.0, min(volume, 2.0))
        if self._volume is not None:
            self._volume.set_property("volume", self.voice_volume)

    def use_devices(self, microphone: str, speaker: str) -> None:
        """Change devices during a call; only what changed is interrupted."""
        if speaker != self.speaker_device:
            self.speaker_device = speaker
            sink = self._call.get_by_name("voices") if self._call is not None else None
            if sink is not None:
                sink.set_property("device", speaker or None)
        if microphone != self.microphone_device:
            self.microphone_device = microphone
            if self._sources[VOICE].pipeline is not None:
                self._stop_source(VOICE)
                self.set_microphone(True)

    # People

    def add_peer(self, peer: str, *, offer: bool, gen: int) -> None:
        if self._call is None:
            return
        if peer in self._peers:
            self.remove_peer(peer)
        self._addresses = frozenset(self._local_addresses())  # the network may have changed since the last connection
        webrtc = make_element("webrtcbin", bundle_policy=GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE, latency=JITTER_MS)
        _never_ask_the_router(webrtc)
        holder = Gst.Bin.new(None)
        holder.set_property("message-forward", True)
        holder.add(webrtc)
        inputs = {}
        for kind in KINDS:
            source = make_element("appsrc", caps=_caps(kind, self._sources[kind].ssrc), is_live=True, format=Gst.Format.TIME, max_bytes=2_000_000, leaky_type=2)
            holder.add(source)
            pad = webrtc.request_pad_simple("sink_%u")
            source.get_static_pad("src").link(pad)
            if kind != VOICE:
                pad.get_property("transceiver").set_property("do-nack", True)
                source.get_static_pad("src").add_probe(Gst.PadProbeType.EVENT_UPSTREAM, self._on_upstream, kind)
            inputs[kind] = source
        known = _Peer(peer, gen, holder, webrtc, inputs, offers=offer)
        webrtc.get_by_name("rtpbin").connect("new-jitterbuffer", self._on_jitterbuffer)
        known.handlers = [
            webrtc.connect("on-negotiation-needed", self._on_ready, known),
            webrtc.connect("on-ice-candidate", self._on_candidate, known),
            webrtc.connect("notify::connection-state", self._on_connection, known),
            webrtc.connect("pad-added", self._on_pad, known),
        ]
        with self._lock:
            self._peers[peer] = known
        self._call.add(holder)
        holder.sync_state_with_parent()

    def remove_peer(self, peer: str) -> None:
        with self._lock:
            known = self._peers.pop(peer, None)
            if known is not None:
                known.gone = True
        if known is None or self._call is None:
            return
        known.bin.set_state(Gst.State.NULL)
        # The handlers hold ``known``, which holds the connection: its sockets would stay open.
        for handler in known.handlers:
            known.webrtc.disconnect(handler)
        if known.mixer_pad is not None and self._mixer is not None:
            self._mixer.release_request_pad(known.mixer_pad)
        self._call.remove(known.bin)
        for kind in (CAMERA, SCREEN):
            self._reports.picture(peer, kind, None)
        if known.speech.speaking:
            self._reports.speaking(peer, False)

    @staticmethod
    def _on_jitterbuffer(rtpbin: Gst.Element, jitterbuffer: Gst.Element, number: int, _ssrc: int) -> None:
        # With the default share of the network a lost packet is asked for again after
        # JITTER_MS, too late, and each request puts off the report of what was lost.
        session = rtpbin.emit("get-internal-session", number)
        session.set_property("rtcp-fraction", REPORTS_BYTES)
        session.set_property("rtcp-min-interval", REPORTS_SECONDS * Gst.SECOND)
        # A still screen sends few frames: the next one being late is no loss.
        jitterbuffer.set_property("rtx-next-seqnum", False)

    def _later(self, known: _Peer, function: Callable[..., None], *arguments: Any) -> None:
        self._post(lambda: None if known.gone else function(*arguments))

    def _on_ready(self, _webrtc: Gst.Element, known: _Peer) -> None:
        self._later(known, self._negotiate, known)

    def _negotiate(self, known: _Peer) -> None:
        if known.ready:
            return
        known.ready = True
        if known.offers:
            known.webrtc.emit("create-offer", None, Gst.Promise.new_with_change_func(self._described, known, "offer"))
        elif known.early_offer is not None:
            self.signal(known.id, "offer", known.gen, known.early_offer)

    def _described(self, promise: Gst.Promise, known: _Peer, kind: str) -> None:
        # The description belongs to the reply: it has to outlive its use.
        reply = promise.get_reply()
        description = reply.get_value(kind) if reply is not None and reply.has_field(kind) else None
        if description is None or known.gone:
            return
        known.webrtc.emit("set-local-description", description, None)
        self._later(known, self._reports.signal, known.id, kind, known.gen, {"sdp": description.sdp.as_text()})

    def signal(self, peer: str, kind: str, gen: int, body: dict[str, Any]) -> None:
        known = self._peers.get(peer)
        if known is None:
            return
        if kind == "offer" and gen > known.gen:
            self.add_peer(peer, offer=False, gen=gen)
            known = self._peers[peer]
        if gen != known.gen:
            return
        if kind == "ice":
            line, candidate = body.get("line"), body.get("candidate")
            # Only private addresses are ever contacted, whatever the other side names.
            if isinstance(line, int) and isinstance(candidate, str) and 0 <= line < len(KINDS) and private_host(candidate_host(candidate)):
                if known.remote_set:
                    known.webrtc.emit("add-ice-candidate", line, candidate)
                elif len(known.early_candidates) < 200:
                    known.early_candidates.append((line, candidate))
        elif kind == "offer" and not known.ready:
            known.early_offer = body
        elif kind in ("offer", "answer") and isinstance(body.get("sdp"), str) and not known.remote_set:
            result, message = GstSdp.SDPMessage.new_from_text(body["sdp"])
            if result != GstSdp.SDPResult.OK or message.medias_len() != len(KINDS):
                self._reports.link(peer, gen, "failed")
                return
            sdp_type = GstWebRTC.WebRTCSDPType.OFFER if kind == "offer" else GstWebRTC.WebRTCSDPType.ANSWER
            description = GstWebRTC.WebRTCSessionDescription.new(sdp_type, message)
            known.webrtc.emit("set-remote-description", description, Gst.Promise.new_with_change_func(self._remote_ready, known, kind == "offer"))

    def _remote_ready(self, _promise: Gst.Promise, known: _Peer, answer: bool) -> None:
        if known.gone:
            return
        if answer:
            known.webrtc.emit("create-answer", None, Gst.Promise.new_with_change_func(self._described, known, "answer"))
        self._later(known, self._add_early_candidates, known)

    @staticmethod
    def _add_early_candidates(known: _Peer) -> None:
        known.remote_set = True
        for line, candidate in known.early_candidates:
            known.webrtc.emit("add-ice-candidate", line, candidate)
        known.early_candidates.clear()

    def _on_candidate(self, _webrtc: Gst.Element, line: int, candidate: str, known: _Peer) -> None:
        # Containers and virtual machines give this computer addresses nobody else can reach.
        if candidate_host(candidate) in self._addresses:
            self._later(known, self._reports.signal, known.id, "ice", known.gen, {"line": line, "candidate": candidate})

    def _on_connection(self, webrtc: Gst.Element, _property: object, known: _Peer) -> None:
        state = webrtc.get_property("connection-state").value_nick
        known.connected = known.connected or state == "connected"
        if state in ("connected", "failed"):
            self._later(known, self._reports.link, known.id, known.gen, state)
        elif state == "disconnected":
            self._later(known, self._reports.link, known.id, known.gen, "connecting")

    # What arrives

    def _on_pad(self, _webrtc: Gst.Element, pad: Gst.Pad, known: _Peer) -> None:
        if pad.get_direction() != Gst.PadDirection.SRC or known.gone:
            return
        caps = pad.get_current_caps() or pad.query_caps(None)
        payload = caps.get_structure(0).get_value("payload") if caps.get_size() else None
        kind = next((name for name, number in _PAYLOADS.items() if number == payload), None)
        if kind == VOICE and known.mixer_pad is None and self._mixer is not None:
            meter = make_element("level", interval=100 * Gst.MSECOND, post_messages=True)
            meter.set_name(f"level-{known.id}")
            chain = [
                make_element("rtpopusdepay"),
                make_element("opusdec", plc=True, use_inband_fec=True),
                meter,
                make_element("audioconvert"),
                make_element("audioresample"),
                make_element("queue", max_size_time=200 * Gst.MSECOND),
            ]
            self._link_chain(known, pad, chain)
            out = Gst.GhostPad.new(None, chain[-1].get_static_pad("src"))
            out.set_active(True)
            known.bin.add_pad(out)
            known.mixer_pad = self._mixer.request_pad_simple("sink_%u")
            out.link(known.mixer_pad)
        elif kind in (CAMERA, SCREEN):
            sink = self._picture_sink()
            sink.set_property("sync", False)
            chain = [
                make_element("rtpvp8depay", request_keyframe=True, wait_for_keyframe=True),
                make_element("queue", max_size_buffers=8, leaky=2),
                make_element("vp8dec", threads=2),
                make_element("videoconvert"),
                sink,
            ]
            self._link_chain(known, pad, chain)
            self._later(known, self._reports.picture, known.id, kind, sink)
        else:
            self._link_chain(known, pad, [make_element("fakesink", sync=False)])

    @staticmethod
    def _link_chain(known: _Peer, pad: Gst.Pad, chain: list[Gst.Element]) -> None:
        for element in chain:
            known.bin.add(element)
        for one, following in itertools.pairwise(chain):
            one.link(following)
        for element in reversed(chain):
            element.sync_state_with_parent()
        pad.link(chain[0].get_static_pad("sink"))

    # What is sent

    def _microphone(self) -> Gst.Element:
        source = make_element("pulsesrc", client_name="Big Remote Play", buffer_time=40_000, latency_time=10_000, stream_properties=_stream_properties("Players microphone"))
        if self.microphone_device:
            source.set_property("device", self.microphone_device)
        return source

    def _speaker(self) -> Gst.Element:
        sink = make_element("pulsesink", client_name="Big Remote Play", buffer_time=60_000, latency_time=10_000, stream_properties=_stream_properties("Players voices"))
        sink.set_name("voices")
        if self.speaker_device:
            sink.set_property("device", self.speaker_device)
        return sink

    def set_microphone(self, on: bool) -> None:
        source = self._sources[VOICE]
        if not on:
            self._stop_source(VOICE)
            return
        if source.pipeline is not None or self._call is None:
            return
        meter = make_element("level", interval=100 * Gst.MSECOND, post_messages=True)
        meter.set_name("level-")
        chain = [
            self._voice_source(),
            make_element("audioconvert"),
            make_element("audioresample"),
            make_element("capsfilter", caps=Gst.Caps.from_string("audio/x-raw,format=S16LE,rate=48000,channels=1")),
        ]
        chain += [
            *self._cleaning(),
            meter,
            make_element("opusenc", bitrate=32_000, frame_size=20, audio_type=2048, dtx=True, inband_fec=True, packet_loss_percentage=5),
            make_element("rtpopuspay", pt=_PAYLOADS[VOICE], ssrc=source.ssrc, seqnum_offset=source.next_sequence, timestamp_offset=0),
        ]
        self._run_source(source, chain)
        self._send_voice_to_everyone()

    def _cleaning(self) -> list[Gst.Element]:
        """Takes the others' voices and the noise of the room out of the microphone."""
        if Gst.ElementFactory.find("webrtcdsp") is None or Gst.ElementFactory.find("webrtcechoprobe") is None:
            return []
        return [make_element("webrtcdsp", probe=self._probe, noise_suppression_level=2, gain_control=True, voice_detection=False)]

    def _send_voice_to_everyone(self) -> None:
        self._sources[VOICE].receivers = frozenset({"*"})

    def set_camera(self, on: bool) -> None:
        source = self._sources[CAMERA]
        if not on:
            self._stop_source(CAMERA)
        elif source.pipeline is None and self._call is not None:
            if self._camera is None:
                self._reports.source_ended(CAMERA, "missing")
                return
            preview = self._picture_sink()
            self._run_source(source, self._picture_chain(source, self._camera()), preview=preview)
            source.receivers = frozenset({"*"})
            self._reports.picture("", CAMERA, preview)
            self._watch_quality()

    def use_camera(self, make: Callable[[], Gst.Element] | None) -> None:
        """Which camera :meth:`set_camera` opens; a running one is changed at once."""
        self._camera = make
        if self._sources[CAMERA].pipeline is not None:
            self._stop_source(CAMERA)
            self.set_camera(True)

    def open_screen(self, make: Callable[[], list[Gst.Element]]) -> None:
        """Start capturing for this person's own preview. Nobody receives it before :meth:`set_viewers`."""
        self._stop_source(SCREEN)
        if self._call is None:
            return
        source = self._sources[SCREEN]
        source.quality = Quality(SCREEN_STEPS, best=self._best_step)
        preview = self._picture_sink()
        self._run_source(source, self._picture_chain(source, *make()), preview=preview)
        self._reports.picture("", SCREEN, preview)
        self._watch_quality()

    def set_viewers(self, viewers: frozenset[str]) -> None:
        source = self._sources[SCREEN]
        new = viewers - source.receivers
        for viewer in new & self._peers.keys():
            self._peers[viewer].counts[SCREEN].clear()
        with self._lock:
            source.receivers = viewers
        self._encode(source, bool(viewers))
        if new:
            self._ask_keyframe(SCREEN)

    def stop_screen(self) -> None:
        self._stop_source(SCREEN)

    @staticmethod
    def _encode(source: _Source, on: bool) -> None:
        if source.pipeline is not None:
            source.pipeline.get_by_name("gate").set_property("drop", not on)

    def _picture_chain(self, source: _Source, *capture: Gst.Element) -> list[Gst.Element]:
        tee = make_element("tee", allow_not_linked=True)
        tee.set_name("tee")
        gate = make_element("valve", drop=source.kind == SCREEN, drop_mode=1)
        gate.set_name("gate")
        # A still screen sends nothing new; a camera that is slow in the dark repeats itself.
        limit = make_element("videorate", drop_only=source.kind == SCREEN, skip_to_first=True)
        pace = make_element("capsfilter")
        pace.set_name("pace")
        size = make_element("capsfilter")
        size.set_name("size")
        encoder = make_element(
            "vp8enc",
            deadline=1,
            cpu_used=10,
            threads=2,
            end_usage=1,
            buffer_size=600,
            buffer_initial_size=300,
            buffer_optimal_size=400,
            undershoot=95,
            keyframe_max_dist=300,
            error_resilient=1,
            min_quantizer=4,
            max_quantizer=56,
            static_threshold=100,
            lag_in_frames=0,
        )
        encoder.set_name("encoder")
        assert source.quality is not None
        self._apply_step(source.quality, pace, size, encoder)
        return [
            *capture,
            tee,
            make_element("queue", max_size_buffers=2, max_size_bytes=0, max_size_time=0, leaky=2),
            limit,
            pace,
            gate,
            make_element("videoconvertscale", add_borders=True, n_threads=2),
            size,
            encoder,
            make_element("rtpvp8pay", pt=_PAYLOADS[source.kind], ssrc=source.ssrc, mtu=_MTU, picture_id_mode=2, seqnum_offset=source.next_sequence, timestamp_offset=0),
        ]

    @staticmethod
    def _apply_step(quality: Quality, pace: Gst.Element, size: Gst.Element, encoder: Gst.Element) -> None:
        width, height, rate, bits = quality.steps[quality.step]
        pace.set_property("caps", Gst.Caps.from_string(f"video/x-raw,framerate={rate}/1"))
        size.set_property("caps", Gst.Caps.from_string(f"video/x-raw,format=I420,width={width},height={height},pixel-aspect-ratio=1/1"))
        encoder.set_property("target-bitrate", bits)

    def _run_source(self, source: _Source, chain: list[Gst.Element], preview: Gst.Element | None = None) -> None:
        pipeline = Gst.Pipeline.new(f"source-{source.kind}")
        out = make_element("appsink", emit_signals=True, sync=False, **{"async": False}, buffer_list=True, max_buffers=50, drop=True)
        out.connect("new-sample", self._on_packets, source)
        for element in (*chain, out):
            pipeline.add(element)
        for one, following in zip(chain, [*chain[1:], out], strict=True):
            if not one.link(following):
                raise RuntimeError(f"{one.get_factory().get_name()} does not link to {following.get_factory().get_name()}")
        if preview is not None:
            preview.set_property("sync", False)
            side = [
                make_element("queue", max_size_buffers=1, max_size_bytes=0, max_size_time=0, leaky=2),
                make_element("videorate", drop_only=True, skip_to_first=True),
                make_element("capsfilter", caps=Gst.Caps.from_string("video/x-raw,framerate=10/1")),
                make_element("videoconvert"),
                preview,
            ]
            for element in side:
                pipeline.add(element)
            pipeline.get_by_name("tee").link(side[0])
            for one, following in itertools.pairwise(side):
                one.link(following)
        source.pipeline = pipeline
        self._start(pipeline)

    def _stop_source(self, kind: str) -> None:
        source = self._sources[kind]
        pipeline, source.pipeline = source.pipeline, None
        with self._lock:
            source.receivers = frozenset()
        if pipeline is None:
            return
        self._stop_pipeline(pipeline)
        if kind == VOICE:
            if self._speech.speaking:
                self._reports.speaking("", False)
            self._speech = Speech()
        else:
            self._reports.picture("", kind, None)

    def _on_packets(self, sink: Gst.Element, source: _Source) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.EOS
        packets = sample.get_buffer_list()
        last = packets.get(packets.length() - 1) if packets is not None and packets.length() else sample.get_buffer()
        if last is not None:
            header = last.extract_dup(2, 2)
            source.next_sequence = (int.from_bytes(header, "big") + 1) % 65536
        with self._lock:
            everyone = "*" in source.receivers
            # What is given before the connection stands waits there, and everything after it stays that late.
            inputs = [peer.inputs[source.kind] for peer in self._peers.values() if peer.connected and (everyone or peer.id in source.receivers)]
        for each in inputs:
            if packets is not None:
                each.emit("push-buffer-list", packets)
            else:
                each.emit("push-buffer", last)
        return Gst.FlowReturn.OK

    def _on_upstream(self, _pad: Gst.Pad, info: Gst.PadProbeInfo, kind: str) -> Gst.PadProbeReturn:
        event = info.get_event()
        if event is not None and GstVideo.video_event_is_force_key_unit(event):
            self._post(self._ask_keyframe, kind)
            return Gst.PadProbeReturn.DROP
        return Gst.PadProbeReturn.OK

    def _ask_keyframe(self, kind: str) -> None:
        pipeline = self._sources[kind].pipeline
        encoder = pipeline.get_by_name("encoder") if pipeline is not None else None
        if encoder is not None:
            encoder.get_static_pad("src").send_event(GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0))

    # Quality follows the connection

    def _watch_quality(self) -> None:
        if not self._watching_quality:
            self._watching_quality = True
            self._schedule(STATS_SECONDS, self._ask_stats)

    def _ask_stats(self) -> None:
        sending = [source for source in self._sources.values() if source.quality is not None and source.pipeline is not None]
        if not sending:
            self._watching_quality = False
            return
        self._schedule(STATS_SECONDS, self._ask_stats)
        for source in sending:
            peers = [peer for peer in self._peers.values() if "*" in source.receivers or peer.id in source.receivers]
            counts: list[tuple[_Peer, int, int]] = []
            for peer in peers:
                peer.webrtc.emit("get-stats", None, Gst.Promise.new_with_change_func(self._on_stats, source, peer, counts, len(peers)))

    def _on_stats(self, promise: Gst.Promise, source: _Source, peer: _Peer, counts: list[tuple[_Peer, int, int]], expected: int) -> None:
        reply = promise.get_reply()
        sent = lost = 0
        for index in range(reply.n_fields() if reply is not None else 0):
            entry = reply.get_value(reply.nth_field_name(index))
            if isinstance(entry, Gst.Structure) and entry.has_field("ssrc") and entry.get_value("ssrc") == source.ssrc:
                if entry.has_field("packets-sent"):
                    sent = entry.get_value("packets-sent")
                if entry.has_field("packets-lost"):
                    lost = entry.get_value("packets-lost")
        counts.append((peer, sent, lost))
        if len(counts) == expected:
            self._post(self._judge, source, counts)

    def _show_step(self, source: _Source) -> None:
        if source.pipeline is not None and source.quality is not None:
            self._apply_step(source.quality, *(source.pipeline.get_by_name(name) for name in ("pace", "size", "encoder")))

    def _judge(self, source: _Source, counts: list[tuple[_Peer, int, int]]) -> None:
        if source.pipeline is None or source.quality is None:
            return
        for peer, sent, lost in counts:
            peer.counts[source.kind].append((sent, lost))
        loss = max(lost_share(peer.counts[source.kind]) for peer, _sent, _lost in counts)
        if source.quality.report(loss):
            # What was lost at the step before says nothing about this one.
            for peer in self._peers.values():
                peer.counts[source.kind].clear()
            self._show_step(source)
            _log.info("[PLAYERS] %s quality step %d (loss %.0f%%)", source.kind, source.quality.step, loss * 100)

    # Messages of the pipelines, on whatever thread posts them

    def _on_message(self, bus: Gst.Bus, message: Gst.Message, pipeline: str) -> Gst.BusSyncReply:
        # Answering DROP makes the handler the message's owner, which Python cannot
        # be: it would keep the whole call alive. It is queued and taken out next time.
        while bus.pop() is not None:
            pass
        if message.type == Gst.MessageType.ELEMENT:
            details = message.get_structure()
            name = message.src.get_name() if message.src is not None else ""
            if details is not None and details.get_name() == "level" and name.startswith("level-"):
                values = details.get_value("rms")
                self._post(self._heard, name.removeprefix("level-"), max(values) if values else -700.0)
        elif message.type == Gst.MessageType.ERROR:
            error, detail = message.parse_error()
            _log.warning("[PLAYERS] %s: %s (%s)", pipeline, error.message, (detail or "").splitlines()[-1:] or "")
            if pipeline.startswith("source-"):
                self._post(self._source_failed, pipeline.removeprefix("source-"), "failed")
            elif message.src is not None and message.src.get_name() == "voices":
                self._post(self._reports.source_ended, "speaker", "failed")
        elif message.type == Gst.MessageType.LATENCY and pipeline == "call":
            self._post(self._settle_latency)
        elif message.type == Gst.MessageType.EOS and pipeline.startswith("source-"):
            self._post(self._source_failed, pipeline.removeprefix("source-"), "closed")
        return Gst.BusSyncReply.PASS

    def _settle_latency(self) -> None:
        """A connection that is not told the delay of the call sends no reports, and the other side adapts to them."""
        if self._call is not None:
            self._call.recalculate_latency()

    def _heard(self, peer: str, decibels: float) -> None:
        known = self._peers.get(peer)
        speech = self._speech if peer == "" else known.speech if known is not None else None
        if speech is None:
            return
        speech.heard = time.monotonic()
        if speech.update(decibels):
            self._reports.speaking(peer, speech.speaking)
            if speech.speaking:
                self._schedule(QUIET_SECONDS, lambda: self._still_heard(peer, speech))

    def _still_heard(self, peer: str, speech: Speech) -> None:
        """A microphone that was closed, or a lost connection, sends no silence: it sends nothing."""
        if not speech.speaking:
            return
        if time.monotonic() - speech.heard < QUIET_SECONDS:
            self._schedule(QUIET_SECONDS, lambda: self._still_heard(peer, speech))
            return
        speech.speaking = False
        self._reports.speaking(peer, False)

    def _source_failed(self, kind: str, reason: str) -> None:
        if self._sources[kind].pipeline is not None:
            self._stop_source(kind)
            self._reports.source_ended(kind, reason)

    def sending(self) -> dict[str, bool]:
        """Which devices of this computer are open now."""
        return {kind: source.pipeline is not None for kind, source in self._sources.items()}

    def set_playing(self, playing: bool) -> None:
        """While a game is streamed the pictures never take their best step: the game comes first."""
        self._best_step = 1 if playing else 0
        for source in self._sources.values():
            if source.quality is not None:
                source.quality.best = self._best_step
                if source.quality.step < self._best_step:
                    source.quality.step = self._best_step
                    self._show_step(source)

    def picture_step(self, kind: str) -> tuple[int, int, int, int]:
        quality = self._sources[kind].quality
        if quality is None:
            raise KeyError(kind)
        return quality.steps[quality.step]


def _virtual_camera(device: Gst.Device) -> Gst.Element:
    source = device.create_element(None)
    assert source is not None
    # v4l2loopback can hand out a mapped buffer the reader still holds, and v4l2src stops on it.
    Gst.util_set_object_arg(source, "io-mode", "rw")
    return source


def list_cameras() -> list[tuple[str, Callable[[], Gst.Element]]]:
    """The cameras of this computer, each once: (name, what makes its source)."""
    if not Gst.is_initialized():
        Gst.init(None)
    monitor = Gst.DeviceMonitor.new()
    monitor.add_filter("Video/Source", None)
    # PipeWire and libcamera hide the V4L2 list, where a virtual camera may be alone.
    monitor.set_show_all_devices(True)
    virtual, pipewire, libcamera, v4l2 = {}, {}, {}, {}
    for device in monitor.get_devices() or ():
        name = device.get_display_name()
        about = device.get_properties() or Gst.Structure.new_empty("unknown")
        path = about.get_value("api.v4l2.path") or about.get_value("device.path") or about.get_value("node.name") or name
        provider = type(device).__name__.lower()
        if about.get_value("v4l2.device.driver") == "v4l2 loopback":
            virtual[path] = (name, partial(_virtual_camera, device))
        elif "pipewire" in provider:
            # A screen that a program shares is a video source too, without this role.
            if about.get_value("media.role") == "Camera":
                pipewire[path] = (name, partial(device.create_element, None))
        else:
            (libcamera if "libcamera" in provider else v4l2)[path] = (name, partial(device.create_element, None))
    # PipeWire's source cannot open a virtual camera.
    shared = {path: camera for path, camera in pipewire.items() if path not in virtual}
    # One list only, since they name the same camera differently. PipeWire shares it with
    # other programs, and V4L2 alone also lists sensors that give no usable picture.
    return [*(shared or libcamera or v4l2).values(), *virtual.values()]
