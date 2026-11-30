"""Streaming quality derived from this machine's own hardware and network link.

Detection happens when the user first runs the app and whenever the detected
hardware changes (``signature`` differs); it never reacts to a live session, so
a value the user sees today is the value they get tomorrow. Every rule here is
a pure function so it can be tested without a display or a network.
"""

from __future__ import annotations

from pathlib import Path

# Stream heights the UI offers, and the bitrate each one needs on a wired link
# at 60 FPS. Higher frame rates and lossy links scale these below.
_BITRATE_MBPS_BY_HEIGHT = {720: 10.0, 1080: 20.0, 1440: 40.0, 2160: 60.0}

_PROC_ROUTE = Path("/proc/net/route")
_SYS_CLASS_NET = Path("/sys/class/net")

# Encoders that can carry HEVC/AV1 without melting the CPU.
_HARDWARE_ENCODERS = ("nvenc", "vaapi")


def nearest_height(height: int) -> int:
    """Snap a panel height to the closest height the stream can offer."""
    return min(_BITRATE_MBPS_BY_HEIGHT, key=lambda step: abs(step - height))


def encoder_index(gpus: list[dict]) -> int:
    """Index of the best real encoder in ``HostView.detect_gpus()`` order.

    The detected list ends with Vulkan (experimental) and Software, so "first
    entry" is not automatically a good automatic choice on a machine without a
    supported GPU; software encoding is.
    """
    for index, gpu in enumerate(gpus):
        if gpu.get("encoder") in _HARDWARE_ENCODERS:
            return index
    for index, gpu in enumerate(gpus):
        if gpu.get("encoder") == "software":
            return index
    return 0


def frame_rate(refresh_hz: int, hardware_encoder: bool) -> int:
    """60 FPS unless the panel is faster and the GPU can keep up."""
    if refresh_hz >= 120 and hardware_encoder:
        return 120
    if refresh_hz and refresh_hz < 60:
        return 30
    return 60


def bitrate_mbps(height: int, fps: int, wireless: bool) -> float:
    """Bitrate for a height/frame-rate pair, reduced on a wireless link."""
    value = _BITRATE_MBPS_BY_HEIGHT[nearest_height(height)]
    if fps >= 120:
        value *= 1.5
    if wireless:
        value *= 0.6
    return round(value, 1)


def wireless_link() -> bool:
    """True when the interface carrying the default route is Wi-Fi.

    Only the route in use counts: with cable and Wi-Fi both connected, the
    kernel sends through the default route with the lowest metric, and the
    other one is a spare (seen on a wired PC whose Wi-Fi stayed connected at
    metric 600: "Unstable network mode" was switched on for nothing).
    """
    interface = _default_route_interface()
    return bool(interface) and (_SYS_CLASS_NET / interface / "wireless").exists()


def _default_route_interface() -> str:
    try:
        lines = _PROC_ROUTE.read_text().splitlines()[1:]
    except OSError:
        return ""
    best: tuple[int, str] | None = None
    for line in lines:
        fields = line.split()
        # Destination 00000000 is the default route; field 6 is its metric.
        if len(fields) > 1 and fields[1] == "00000000":
            try:
                metric = int(fields[6]) if len(fields) > 6 else 0
            except ValueError:
                continue
            if best is None or metric < best[0]:
                best = (metric, fields[0])
    return best[1] if best else ""


def host_defaults(*, gpus: list[dict], refresh_hz: int, height: int, wireless: bool) -> dict:
    """Sharing settings for this PC's GPU, display and network link."""
    index = encoder_index(gpus)
    hardware = bool(gpus) and gpus[index].get("encoder") in _HARDWARE_ENCODERS
    fps = frame_rate(refresh_hz, hardware)
    return {
        "gpu_index": index,
        "fps": fps,
        "bitrate_mbps": bitrate_mbps(height, fps, wireless),
        "efficient_codecs": hardware,
        "wifi_mode": wireless,
    }


def guest_defaults(*, width: int, height: int, refresh_hz: int, wireless: bool) -> dict:
    """Playing settings for this PC's screen and network link.

    The client decodes rather than encodes, so hardware decoding is assumed
    available and the picture follows the screen it will be shown on.
    """
    stream_height = nearest_height(height)
    # Keep the source aspect ratio the panel actually has.
    stream_width = round(width * stream_height / height / 2) * 2 if height else 1920
    fps = frame_rate(refresh_hz, True)
    return {
        "width": stream_width,
        "height": stream_height,
        "fps": fps,
        "bitrate_mbps": bitrate_mbps(stream_height, fps, wireless),
    }


# ServerCodecModeSupport bits (moonlight-common-c Limelight.h) for every
# HEVC/AV1 profile. A host that offers none of them encodes H.264 only: most
# often a host without a hardware encoder (a single-board computer such as a
# Big ForlinxOS console encodes on its CPU: 1280x720 at 60 FPS is ~30-60 FPS
# there, 3440x1440 under 10 FPS), sometimes an older hardware encoder; both
# keep up at 720p60.
_EFFICIENT_CODEC_MODES = 0x00000100 | 0x00000200 | 0x00010000 | 0x00020000 | 0x00080000 | 0x00100000 | 0x00200000 | 0x00400000
SOFTWARE_HOST_LIMIT = {"width": 1280, "height": 720, "fps": 60, "bitrate_kbps": 8000}


def software_encoder_host(codec_modes: int) -> bool:
    """True when the host reports H.264 only (no HEVC/AV1 profile at all)."""
    return codec_modes > 0 and not codec_modes & _EFFICIENT_CODEC_MODES


def limit_for_host(width: int, height: int, fps: int, bitrate_kbps: int, codec_modes: int) -> tuple[int, int, int, int, bool]:
    """Stream settings a host can actually encode, and whether they changed.

    Only lowers values, never raises them, and only for a software-encoding
    host; any other host (or one that does not report its codecs) is untouched.
    """
    if not software_encoder_host(codec_modes):
        return width, height, fps, bitrate_kbps, False
    limit = SOFTWARE_HOST_LIMIT
    new_w, new_h = width, height
    scale = min(limit["width"] / width, limit["height"] / height) if width > 0 and height > 0 else 1.0
    if scale < 1.0:
        # Shrink as a whole: never raises a dimension, keeps the screen's
        # shape (3440x1440 -> 1280x534), even sizes for the H.264 encoder.
        new_w, new_h = int(width * scale) & ~1, int(height * scale) & ~1
    new_fps = min(fps, limit["fps"])
    new_rate = min(bitrate_kbps, limit["bitrate_kbps"])
    changed = (new_w, new_h, new_fps, new_rate) != (width, height, fps, bitrate_kbps)
    return new_w, new_h, new_fps, new_rate, changed


def signature(*parts: object) -> str:
    """Stable identity of the detected resources, to spot a hardware change."""
    return "|".join(str(part) for part in parts)
