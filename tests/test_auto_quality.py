"""Rules that turn detected hardware into streaming settings.

No display and no network: every function under test is pure except the link
probe, which reads files the test writes itself.
"""

from __future__ import annotations

import pytest

from big_remote_play.utils import auto_quality


@pytest.mark.parametrize(
    "panel_height, expected",
    # A tie (900 sits exactly between 720 and 1080) resolves downwards: the
    # lower step always fits the link that the higher one might not.
    [(768, 720), (900, 720), (1080, 1080), (1200, 1080), (1440, 1440), (2160, 2160)],
)
def test_odd_panel_heights_snap_to_an_offered_step(panel_height, expected) -> None:
    assert auto_quality.nearest_height(panel_height) == expected


def test_automatic_encoder_skips_experimental_vulkan_for_software() -> None:
    gpus = [{"encoder": "vulkan"}, {"encoder": "software"}]
    assert auto_quality.encoder_index(gpus) == 1


def test_automatic_encoder_prefers_real_hardware() -> None:
    gpus = [{"encoder": "nvenc"}, {"encoder": "vaapi"}, {"encoder": "software"}]
    assert auto_quality.encoder_index(gpus) == 0


def test_high_refresh_needs_hardware_before_it_raises_the_frame_rate() -> None:
    assert auto_quality.frame_rate(144, hardware_encoder=True) == 120
    assert auto_quality.frame_rate(144, hardware_encoder=False) == 60
    assert auto_quality.frame_rate(50, hardware_encoder=True) == 30


def test_wireless_link_lowers_the_bitrate_and_high_frame_rate_raises_it() -> None:
    wired = auto_quality.bitrate_mbps(1080, 60, wireless=False)
    wireless = auto_quality.bitrate_mbps(1080, 60, wireless=True)
    fast = auto_quality.bitrate_mbps(1080, 120, wireless=False)
    assert wired == 20.0
    assert wireless < wired
    assert fast > wired


def test_software_encoder_does_not_advertise_efficient_codecs() -> None:
    defaults = auto_quality.host_defaults(gpus=[{"encoder": "software"}], refresh_hz=60, height=1080, wireless=False)
    assert defaults["efficient_codecs"] is False
    assert defaults["fps"] == 60
    assert defaults["wifi_mode"] is False


def test_guest_defaults_keep_the_panel_aspect_ratio() -> None:
    defaults = auto_quality.guest_defaults(width=3440, height=1440, refresh_hz=60, wireless=False)
    assert defaults["height"] == 1440
    assert defaults["width"] == 3440
    assert defaults["bitrate_mbps"] == 40.0


def test_guest_defaults_scale_an_unusual_panel_to_the_chosen_step() -> None:
    defaults = auto_quality.guest_defaults(width=1366, height=768, refresh_hz=60, wireless=False)
    assert (defaults["width"], defaults["height"]) == (1280, 720)


def test_signature_changes_when_any_detected_resource_changes() -> None:
    before = auto_quality.signature(0, 2, 1920, 1080, 60, False)
    assert before == auto_quality.signature(0, 2, 1920, 1080, 60, False)
    assert before != auto_quality.signature(0, 2, 1920, 1080, 60, True)
    assert before != auto_quality.signature(0, 2, 2560, 1440, 60, False)


def test_wireless_probe_reads_the_interface_of_the_default_route(tmp_path, monkeypatch) -> None:
    route = tmp_path / "route"
    route.write_text("Iface\tDestination\tGateway\nenp3s0\t00FEA8C0\t00000000\nwlan0\t00000000\t0102A8C0\n")
    net = tmp_path / "net"
    (net / "wlan0").mkdir(parents=True)
    (net / "wlan0" / "wireless").write_text("")
    monkeypatch.setattr(auto_quality, "_PROC_ROUTE", route)
    monkeypatch.setattr(auto_quality, "_SYS_CLASS_NET", net)
    assert auto_quality.wireless_link() is True


def test_wireless_probe_is_false_without_a_readable_route_table(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(auto_quality, "_PROC_ROUTE", tmp_path / "missing")
    assert auto_quality.wireless_link() is False


def test_a_spare_wifi_route_does_not_make_a_wired_pc_wireless(tmp_path, monkeypatch) -> None:
    """Real table of a wired PC whose Wi-Fi stayed connected as a spare (metric 600)."""
    header = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    route = tmp_path / "route"
    route.write_text(
        header
        + "enp6s0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
        + "wlp0s20u2\t00000000\t0101A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0\n"
        + "ztk4joxvgt\t00001CAC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
    )
    net = tmp_path / "net"
    (net / "enp6s0").mkdir(parents=True)
    (net / "wlp0s20u2").mkdir(parents=True)
    (net / "wlp0s20u2" / "wireless").write_text("")
    monkeypatch.setattr(auto_quality, "_PROC_ROUTE", route)
    monkeypatch.setattr(auto_quality, "_SYS_CLASS_NET", net)
    assert auto_quality.wireless_link() is False
    # The other way round, Wi-Fi in use and the cable as the spare: wireless.
    route.write_text(route.read_text().replace("\t100\t", "\t900\t"))
    assert auto_quality.wireless_link() is True


# ServerCodecModeSupport as Sunshine reports it: H.264 only (a CPU encoder,
# e.g. a Big ForlinxOS console) and H.264 + HEVC + AV1 (a GPU host).
H264_ONLY = 0x00000001
GPU_HOST = 0x00000001 | 0x00000100 | 0x00000200 | 0x00010000


def test_software_encoder_host_is_capped_to_720p60() -> None:
    # shrunk as a whole: the client's shape is kept, even sizes for H.264
    assert auto_quality.limit_for_host(3440, 1440, 60, 20000, H264_ONLY) == (1280, 534, 60, 8000, True)
    assert auto_quality.limit_for_host(1920, 1080, 120, 30000, H264_ONLY) == (1280, 720, 60, 8000, True)


def test_software_encoder_host_never_raises_settings() -> None:
    assert auto_quality.limit_for_host(1280, 720, 30, 5000, H264_ONLY) == (1280, 720, 30, 5000, False)
    assert auto_quality.limit_for_host(854, 480, 60, 3000, H264_ONLY) == (854, 480, 60, 3000, False)
    # one side over the limit never raises the other (1000x800 is not 1280x720)
    assert auto_quality.limit_for_host(1000, 800, 60, 6000, H264_ONLY) == (900, 720, 60, 6000, True)
    assert auto_quality.limit_for_host(1920, 480, 60, 6000, H264_ONLY) == (1280, 320, 60, 6000, True)


def test_hardware_or_unknown_hosts_are_untouched() -> None:
    assert auto_quality.limit_for_host(3440, 1440, 60, 20000, GPU_HOST) == (3440, 1440, 60, 20000, False)
    assert auto_quality.limit_for_host(3440, 1440, 60, 20000, -1) == (3440, 1440, 60, 20000, False)
    assert auto_quality.limit_for_host(3440, 1440, 60, 20000, 0) == (3440, 1440, 60, 20000, False)


def test_guest_view_lowers_the_stream_for_a_software_host(monkeypatch) -> None:
    """The connect worker passes the capped settings to Moonlight and tells the user."""
    pytest.importorskip("gi")
    from big_remote_play.ui import guest_view

    calls = []
    monkeypatch.setattr(guest_view.GLib, "idle_add", lambda fn, *args: calls.append((fn, args)))

    class Fake:
        def __init__(self, valid=True):
            self.valid, self.toasts, self.targets = valid, [], []
            self.perf_monitor = self
            self._stream_bitrate_kbps = 20000

        def _attempt_valid(self, attempt):
            return self.valid

        def show_toast(self, message):
            self.toasts.append(message)

        def set_target_fps(self, fps):
            self.targets.append(fps)

        def set_target_bandwidth(self, mbps):
            self.targets.append(mbps)

    opts = {"width": "3440", "height": "1440", "fps": "60", "bitrate": 20000}
    requested = {"resolution": "3440x1440", "fps": "60", "bitrate": 20000}
    fake = Fake()
    guest_view.GuestView._limit_for_software_host(fake, opts, requested, H264_ONLY, 7)
    assert (opts["width"], opts["height"], opts["fps"], opts["bitrate"]) == ("1280", "534", "60", 8000)
    assert requested == {"resolution": "1280x534", "fps": "60", "bitrate": 8000}
    [(apply, _args)] = calls
    apply()
    assert fake.toasts and fake.targets == [60.0, 8.0] and fake._stream_bitrate_kbps == 8000

    calls.clear()
    opts = {"width": "3440", "height": "1440", "fps": "60", "bitrate": 20000}
    guest_view.GuestView._limit_for_software_host(Fake(), opts, dict(requested), GPU_HOST, 7)
    assert opts["width"] == "3440" and calls == []

    # cancelled (or replaced) before the main loop ran: nothing is touched
    calls.clear()
    stale = Fake(valid=False)
    opts = {"width": "3440", "height": "1440", "fps": "60", "bitrate": 20000}
    guest_view.GuestView._limit_for_software_host(stale, opts, dict(requested), H264_ONLY, 6)
    [(apply, _args)] = calls
    apply()
    assert stale.toasts == [] and stale.targets == [] and stale._stream_bitrate_kbps == 20000
