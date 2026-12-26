"""Who plays with this computer now: a card per device and a chart of its latency.

Share shows the devices Sunshine streams to, Connect the computer this one
plays on. A worker thread reads Sunshine's log and pings; GTK only shows it.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango, PangoCairo

from big_remote_play.utils.connection_health import (
    SAMPLE_INTERVAL_SECONDS,
    ConnectionInfo,
    Health,
    LatencyWindow,
    Quality,
    Transport,
    ping_once,
    route_to,
    transport_for,
)
from big_remote_play.utils.i18n import _
from big_remote_play.utils.sunshine_credentials import SunshineCredentials

CHART_MAX_HISTORY = 60
_log = logging.getLogger("big-remoteplay")

# Reverse-DNS lookups run here with a per-call timeout so a slow resolver never
# blocks the monitor worker, and never via socket.setdefaulttimeout (which would
# mutate the timeout for every socket in the process, including the Sunshine API).
_dns_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="brp-revdns")
# How often the worker looks at Sunshine's log and the handshakes (cheap: a
# stat, a small read and one `ss`). Pings run on their own, slower interval.
POLL_SECONDS = 3.0
ROUTE_CACHE_SECONDS = 60.0


from big_remote_play.utils.icons import create_icon_widget, set_icon

from .connection_cards import DeviceConnectionCard, SessionKey, update_device_cards
from .network_common import focus_default_answer

# Told apart on light and dark cards alike (at least 3:1 on both).
_LINE_COLORS = ("#e66100", "#3584e4", "#26a269", "#c061cb", "#ed333b", "#b5835a")


class LatencyChart(Gtk.DrawingArea):
    """The measured round trip of each device, one line per device."""

    def __init__(self) -> None:
        super().__init__()
        self._history: deque[dict[str, float]] = deque(maxlen=CHART_MAX_HISTORY)  # address → ms
        self._names: dict[str, str] = {}
        self._colors: dict[str, str] = {}
        self._hover_x: float | None = None
        self._message = ""
        self._draw_failed = False
        self.set_size_request(220, 160)
        self.set_focusable(True)
        self.update_property([Gtk.AccessibleProperty.LABEL], [_("Latency in the last 3 minutes")])
        self.set_vexpand(False)
        self.set_hexpand(True)
        self.set_draw_func(self._on_draw)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _controller, x, _y: self._hover(x))
        motion.connect("leave", lambda _controller: self._hover(None))
        self.add_controller(motion)

    def set_message(self, text: str) -> None:
        """Why there is no line yet, instead of an endless “Waiting for data…”."""
        if text != self._message:
            self._message = text
            self.queue_draw()

    def add(self, latencies: dict[str, float], names: dict[str, str]) -> None:
        """One measurement: the round trip of each address (none: a gap), and how it is called."""
        self._history.append(dict(latencies))
        if not any(self._history):
            self._history.clear()  # the message says why there is no line
        self._names.update(names)
        for address in latencies:
            self._colors.setdefault(address, _LINE_COLORS[len(self._colors) % len(_LINE_COLORS)])
        # Drawn text is invisible to assistive technologies.
        self.update_property([Gtk.AccessibleProperty.DESCRIPTION], [", ".join(self._words(address, ms) for address, ms in latencies.items())])
        self.queue_draw()

    def _words(self, address: str, ms: float) -> str:
        return f"{self._names.get(address, address)}: " + _("{ms} ms").format(ms=f"{ms:.0f}")

    def _hover(self, x: float | None) -> None:
        self._hover_x = x
        self.queue_draw()

    def _text(self, cr, markup: str, x: float, y: float, width: float, *, center: bool = False, measure: bool = False):
        """Draw ``markup`` with the font, size and scripts of the interface."""
        layout = self.create_pango_layout("")
        layout.set_markup(markup, -1)
        layout.set_width(int(max(1, width) * Pango.SCALE))
        layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        if center:
            layout.set_alignment(Pango.Alignment.CENTER)
        size = layout.get_pixel_size()
        if not measure:
            cr.move_to(x, y)
            PangoCairo.show_layout(cr, layout)
        return size

    def _key(self, latencies: dict[str, float]) -> str:
        return "\n".join(f'<span foreground="{self._colors[address]}">●</span> {GLib.markup_escape_text(self._words(address, ms))}' for address, ms in latencies.items())

    def _on_draw(self, _area, cr, width: int, height: int) -> None:
        try:
            self._draw_chart(cr, width, height)
            self._draw_failed = False
        except Exception:  # noqa: BLE001 - logged with its traceback
            # Logged once per failure streak; the values stay readable as labels.
            if not self._draw_failed:
                _log.exception("Could not draw the latency chart")
            self._draw_failed = True

    def _draw_chart(self, cr, width: int, height: int) -> None:
        ink = self.get_color()

        def use_ink(alpha: float) -> None:
            cr.set_source_rgba(ink.red, ink.green, ink.blue, alpha)

        highest = max([100.0, *(ms * 1.2 for sample in self._history for ms in sample.values())])
        top_label = GLib.markup_escape_text(_("{ms} ms").format(ms=f"{highest:.0f}"))
        label_width, label_height = self._text(cr, f"<small>{top_label}</small>", 0, 0, width, measure=True)
        left, top = label_width + 8, label_height / 2 + 2
        chart_width, chart_height = width - left - 10, height - 2 * top
        if chart_width <= 0 or chart_height <= 0:
            return
        use_ink(0.2)
        cr.set_line_width(1)
        for line in range(4):
            y = top + chart_height * line / 3
            cr.move_to(left, y)
            cr.line_to(left + chart_width, y)
            cr.stroke()
        if not self._history:
            text = GLib.markup_escape_text(self._message or _("Waiting for data…"))
            _width, text_height = self._text(cr, text, 0, 0, chart_width, measure=True)
            use_ink(0.7)
            self._text(cr, text, left, top + (chart_height - text_height) / 2, chart_width, center=True)
            return
        use_ink(0.7)
        self._text(cr, f"<small>{top_label}</small>", 0, 0, left)
        self._text(cr, "<small>0</small>", 0, height - label_height, left)

        step = chart_width / (CHART_MAX_HISTORY - 1)
        start = left + chart_width - (len(self._history) - 1) * step
        cr.set_line_width(2)
        cr.set_line_cap(1)  # cairo.LINE_CAP_ROUND: a lone measurement shows as a dot
        for address, color in self._colors.items():
            line_color = Gdk.RGBA()
            line_color.parse(color)
            Gdk.cairo_set_source_rgba(cr, line_color)
            drawing = False
            for index, sample in enumerate(self._history):
                if address not in sample:
                    drawing = False  # not measured then: a gap, never 0 ms
                    continue
                x, y = start + index * step, top + chart_height * (1 - sample[address] / highest)
                if not drawing:
                    cr.move_to(x, y)
                cr.line_to(x, y)
                drawing = True
            cr.stroke()

        if self._hover_x is not None and left <= self._hover_x <= width - 10:
            index = max(0, min(len(self._history) - 1, round((self._hover_x - start) / step)))
            use_ink(0.4)
            cr.move_to(start + index * step, top)
            cr.line_to(start + index * step, top + chart_height)
            cr.stroke()
            self._draw_key(cr, self._history[index], left, top, chart_width)
        elif len(self._history[-1]) > 1:
            self._draw_key(cr, self._history[-1], left, top, chart_width)

    def _draw_key(self, cr, latencies: dict[str, float], left: float, top: float, width: float) -> None:
        """Which line is whose, on the oldest side of the chart."""
        if not latencies:
            return
        text = self._key(latencies)
        text_width, text_height = self._text(cr, text, 0, 0, width - 24, measure=True)
        cr.set_source_rgba(0.12, 0.12, 0.13, 0.9)
        cr.rectangle(left + 4, top + 4, text_width + 16, text_height + 8)
        cr.fill()
        cr.set_source_rgba(1, 1, 1, 1)
        self._text(cr, text, left + 12, top + 8, width - 24)


class PerformanceMonitor(Gtk.Box):
    """Who plays now and how good each link is, with a chart of the round trip."""

    def __init__(
        self,
        sunshine=None,
        credentials: SunshineCredentials | None = None,
        *,
        notify: Callable[[str], None] = lambda _text: None,
        on_unpaired: Callable[[], None] = lambda: None,
    ):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.sunshine = sunshine
        self.credentials = credentials
        self._notify = notify
        self._on_unpaired = on_unpaired
        self._ending = False
        self.hostname_cache = {}
        self.add_css_class("card")
        self.add_css_class("brp-monitor")
        self.set_margin_top(12)
        self.set_margin_bottom(12)
        self._add_header()
        self._add_metrics()
        self._details_frame = Gtk.Frame()
        self._details_frame.set_margin_top(8)
        self._details_frame.set_margin_bottom(8)
        self._details_frame.set_visible(False)
        self._details_list = Gtk.ListBox()
        self._details_list.add_css_class("boxed-list")
        self._details_frame.set_child(self._details_list)
        self.append(self._details_frame)
        self.chart = LatencyChart()
        history = Adw.ExpanderRow(title=_("Latency in the last 3 minutes"), subtitle=_("Measured with a ping every 5 seconds while a device plays."), use_markup=False)
        history.add_row(self.chart)
        history_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        history_list.add_css_class("boxed-list")
        history_list.append(history)
        self.append(history_list)

        self._target_fps = 0.0
        self._target_bw = 0.0

        # Who is measured: Sunshine's live sessions (Share) or the one computer
        # this one streams from (Connect). Never a device that merely answers.
        self._tracker = None
        self._peer: tuple[str, str, float] | None = None
        self._windows: dict[str, LatencyWindow] = {}
        self._routes: dict[str, tuple[Transport, float]] = {}
        self._names: dict[str, str] = {}
        self._tailnet: tuple[Transport, float] | None = None
        self._last_sample = 0.0
        self._listeners: list = []
        self.connections: list[ConnectionInfo] = []
        self._cards: dict[SessionKey, DeviceConnectionCard] = {}

        self._stop: threading.Event | None = None  # of the running worker
        self._measuring = threading.Lock()  # a stopped worker may still be in a ping

    def _add_header(self) -> None:
        self._header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._header.set_margin_start(12)
        self._header.set_margin_end(12)
        self._header.set_margin_top(8)
        self._header.set_margin_bottom(4)
        self._title_label = Gtk.Label(label=_("Real-time Monitoring"))
        self._title_label.add_css_class("heading")
        self._title_label.set_halign(Gtk.Align.START)
        self._title_label.set_wrap(True)
        self._title_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._title_label.set_hexpand(True)
        self._header.append(self._title_label)
        self._status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._status_icon = create_icon_widget("brp-network-idle-symbolic", size=16)
        self._status_label = Gtk.Label(label=_("Disconnected"), wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, xalign=0)
        self._status_label.add_css_class("dim-label")
        self._status_box.append(self._status_icon)
        self._status_box.append(self._status_label)
        self._header.append(self._status_box)
        self.append(self._header)

    def _add_metrics(self) -> None:
        metrics = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, column_spacing=8, row_spacing=8)
        metrics.set_min_children_per_line(1)
        metrics.set_max_children_per_line(3)
        self.metric_values = {}
        for key, title in (("latency", _("Latency")), ("fps", _("FPS (target)")), ("bandwidth", _("BW (target)"))):
            tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            tile.add_css_class("brp-metric")
            label = Gtk.Label(label=title, wrap=True, xalign=0)
            label.add_css_class("caption")
            label.add_css_class("dim-label")
            value = Gtk.Label(label="—", xalign=0)
            value.add_css_class("title-3")
            tile.append(label)
            tile.append(value)
            metrics.append(tile)
            self.metric_values[key] = value
        self.append(metrics)
        explanation = Gtk.Label(label=_("FPS and bandwidth are configured targets, not measurements."), wrap=True, xalign=0)
        explanation.add_css_class("caption")
        explanation.add_css_class("dim-label")
        explanation.set_margin_start(12)
        explanation.set_margin_end(12)
        self.append(explanation)

    def set_target_fps(self, fps: float) -> None:
        self._target_fps = float(fps)

    def set_target_bandwidth(self, mbps: float) -> None:
        self._target_bw = float(mbps)

    def start_monitoring(self) -> None:
        if self._stop is not None:
            return
        self._stop = threading.Event()
        threading.Thread(target=self._watch, args=(self._stop,), name="PerformanceMonitor-Worker", daemon=True).start()
        self.update_connections([])

    def stop_monitoring(self) -> None:
        if self._stop is None:
            return
        self._stop.set()
        self._stop = None
        self.connections = []

    def _watch(self, stop: threading.Event) -> None:
        """Worker thread: measure until ``stop``, and hand each result to GTK."""
        with self._measuring:
            self._tracker = None  # the port of the share may have changed
            delay = 1.0
            failed = False
            while not stop.wait(delay):
                delay = POLL_SECONDS
                peer = self._peer
                try:
                    infos = self._measure()
                    failed = False
                except Exception:  # noqa: BLE001 - logged with its traceback
                    if not failed:
                        _log.exception("Could not measure the connections")
                    failed = True
                    continue
                GLib.idle_add(self._deliver, stop, peer, infos)

    def _deliver(self, stop: threading.Event, peer: tuple[str, str, float] | None, infos: list[ConnectionInfo]) -> bool:
        if stop is self._stop and peer is self._peer:  # else from a stopped worker, or about another computer
            self.update_connections(infos)
        return GLib.SOURCE_REMOVE

    def _resolve_hostname(self, ip):
        """Resolves hostname with caching to avoid lag"""
        if not ip or ip in ["0.0.0.0"]:  # nosec B104 (rejects the wildcard address, does not bind)
            return None
        if ip in ["127.0.0.1", "::1", "localhost"]:
            return "Localhost"
        if ip in self.hostname_cache:
            return self.hostname_cache[ip]

        try:
            # Bounded reverse lookup in a helper thread; never mutate the global
            # default socket timeout (that would affect the Sunshine API too).
            future = _dns_pool.submit(socket.gethostbyaddr, ip)
            hostname = future.result(timeout=0.5)[0]
            # Remove domain part if it looks like a local domain
            if ".local" in hostname:
                hostname = hostname.split(".")[0]
            if hostname.startswith("_"):
                # systemd-resolved's synthetic names ("_gateway", "_outbound")
                # describe a route, not a device a person would recognize.
                raise OSError("synthetic resolver name")
            self.hostname_cache[ip] = hostname
            return hostname
        except (FutureTimeoutError, OSError, socket.herror, socket.gaierror):
            # Home routers rarely answer reverse DNS; Linux computers announce
            # their name over mDNS. A failure is cached too, to avoid retrying.
            from big_remote_play.utils.network import mdns_name

            self.hostname_cache[ip] = mdns_name(ip) or None
            return self.hostname_cache[ip]

    def _sunshine_auth(self) -> tuple[str, str] | None:
        """Worker thread only: the credentials the Share window uses, or None."""
        return self.credentials.get() if self.credentials is not None else None

    def _prompt_disconnect(self, name: str) -> None:
        """End the game, and optionally remove a pairing so that device cannot return.

        Sunshine ends the game for everyone and never says which paired device
        a session belongs to, so the person chooses the pairing.
        """
        dialog = Adw.AlertDialog(
            heading=_("Disconnect {device}?").format(device=name),
            body=_("The game ends for every device playing now. A paired device can connect again: to prevent it, choose its pairing to remove."),
        )
        names = Gtk.StringList.new([_("No device")])
        choice = Adw.ComboRow(title=_("Remove the pairing of"), model=names, use_markup=False)
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        rows.add_css_class("boxed-list")
        rows.append(choice)
        dialog.set_extra_child(rows)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("end", _("End Game"))
        dialog.set_response_appearance("end", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        focus_default_answer(dialog)
        paired: list[str] = []  # the identifier of each device after "No device"

        def show_paired(clients: list[dict[str, object]] | None) -> bool:
            if clients is None:
                choice.set_subtitle(_("The paired devices could not be read"))
                choice.set_sensitive(False)
            for client in clients or []:
                if client.get("uuid"):
                    paired.append(str(client["uuid"]))
                    names.append(str(client.get("name") or _("Unknown device")))
            return GLib.SOURCE_REMOVE

        def on_response(_dialog, response: str) -> None:
            if response == "end":
                selected = choice.get_selected()
                self._end_game(paired[selected - 1] if 0 < selected <= len(paired) else "")

        threading.Thread(target=lambda: GLib.idle_add(show_paired, self.sunshine.list_clients(auth=self._sunshine_auth())), daemon=True).start()
        dialog.connect("response", on_response)
        dialog.present(self)

    def _end_game(self, unpair: str = "") -> None:
        """Through Sunshine's API: remove one pairing, then close the running app."""
        if self._ending:
            return
        self._ending = True

        def work() -> None:
            closed, unpaired = False, not unpair
            try:
                auth = self._sunshine_auth()  # may wait for the keyring
                unpaired = unpaired or self.sunshine.unpair_client(unpair, auth=auth)
                closed = self.sunshine.close_app(auth=auth)
            except Exception:  # noqa: BLE001 - logged with its traceback
                _log.exception("Could not end the game")
            GLib.idle_add(self._game_ended, closed, unpaired, bool(unpair))

        threading.Thread(target=work, daemon=True).start()

    def _game_ended(self, closed: bool, unpaired: bool, asked_to_unpair: bool) -> bool:
        self._ending = False
        if not closed and not unpaired:
            self._notify(_("Sunshine did not end the game, and the pairing was not removed. Try again, or stop sharing and start it again."))
        elif not closed:
            self._notify(_("Sunshine did not end the game. Try again, or stop sharing and start it again."))
        elif not unpaired:
            self._notify(_("The game ended, but the pairing was not removed. Remove it in Paired devices."))
        if asked_to_unpair and unpaired:
            self._on_unpaired()
        return GLib.SOURCE_REMOVE

    # ── who is connected ───────────────────────────────────────────────────
    def add_listener(self, callback) -> None:
        """``callback(list[ConnectionInfo])`` on the GTK thread after each update."""
        self._listeners.append(callback)

    def set_peer(self, address: str | None, name: str = "") -> None:
        """Connect: measure the computer this one is streaming from (or stop)."""
        if not address:
            self._peer = None
        elif self._peer is None or self._peer[0] != address:
            self._peer = (address, name or address, time.time())
            self._windows.pop(address, None)
            self._last_sample = 0.0

    def _session_tracker(self):
        if self._tracker is None and self.sunshine is not None:
            from big_remote_play.host.sunshine_sessions import SessionTracker

            sunshine = self.sunshine
            self._tracker = SessionTracker(sunshine.config_dir / "sunshine.log", base_port=sunshine.base_port, running=sunshine.is_running)
        return self._tracker

    def _targets(self) -> list[tuple[str, str, float | None, object]]:
        if self._peer is not None:
            return [(*self._peer, "")]
        tracker = self._session_tracker()
        if tracker is None:
            return []
        sessions = tracker.poll()
        return [(session.address, self._display_name(session.address), session.started_at, session) for session in sessions]

    @staticmethod
    def _session_details(session, newest: bool) -> tuple[str, tuple[tuple[str, str], ...]]:
        """Technical words and fixable problems for one live Sunshine session.

        The client's request is known only for the newest session (Sunshine
        runs the prep command once per session start).
        """
        from big_remote_play.host.stream_display import read_client_report

        parts = [session.video.summary()] if session.video is not None and session.video.encoder else []
        warnings: list[tuple[str, str]] = []
        report = read_client_report() if newest else None
        if report is not None and report.started_at >= session.started_at - 60:
            parts.append(report.summary())
            if report.scaled:
                warnings.append(("scaled", f"{report.width}x{report.height}|{report.screen_width}x{report.screen_height}"))
            if report.hdr_sent_as_sdr:
                warnings.append(("hdr_as_sdr", report.screen))
        return " · ".join(part for part in parts if part), tuple(warnings)

    def _known_name(self, address: str) -> str:
        """A saved, private-network or reverse-DNS name for ``address``; "" when none."""
        if not address:
            return ""
        if address not in self._names:
            from big_remote_play.private_network.devices import DevicePreferences

            self._names[address] = DevicePreferences().display_name(address, "") or self._peer_name(address) or self._resolve_hostname(address) or ""
        return self._names[address]

    def _display_name(self, address: str) -> str:
        if not address:
            return _("Connected device")
        return self._known_name(address) or _("Device at {address}").format(address=address)

    @staticmethod
    def _peer_name(address: str) -> str:
        """The name a private network gives this address, if any."""
        try:
            from big_remote_play.private_network.service import default_service

            for status in default_service().overview():
                for peer in status.peers:
                    if address in peer.addresses and peer.name:
                        return peer.name
        except Exception:  # noqa: BLE001 - a name is a nicety; never break the monitor for it
            return ""
        return ""

    def _transport(self, address: str, now: float) -> Transport:
        cached = self._routes.get(address)
        if cached is not None and now - cached[1] < ROUTE_CACHE_SECONDS:
            return cached[0]
        route = route_to(address)
        tailnet = Transport.TAILSCALE
        if route is not None and route.device.startswith("tailscale"):
            tailnet = self._tailnet_kind(now)
        transport = transport_for(address, route, tailnet=tailnet)
        self._routes[address] = (transport, now)
        return transport

    def _tailnet_kind(self, now: float) -> Transport:
        """Tailscale or a Headscale server: the same interface, told apart once."""
        if self._tailnet is not None and now - self._tailnet[1] < 300:
            return self._tailnet[0]
        kind = Transport.TAILSCALE
        try:
            from big_remote_play.private_network.models import ProviderId
            from big_remote_play.private_network.service import default_service

            if default_service().status(ProviderId.HEADSCALE).connected:
                kind = Transport.HEADSCALE
        except Exception:  # noqa: BLE001, S110 - a connection that cannot be named keeps its general name
            pass
        self._tailnet = (kind, now)
        return kind

    def _measure(self) -> list[ConnectionInfo]:
        """The connections now (worker thread; no GTK here)."""
        now = time.time()
        targets = self._targets()
        sample = now - self._last_sample >= SAMPLE_INTERVAL_SECONDS - 0.5
        if sample:
            self._last_sample = now
        infos: list[ConnectionInfo] = []
        newest = max((target[2] or 0 for target in targets), default=0)
        for address, name, started, session in targets:
            video, warnings = ("", ()) if isinstance(session, str) else self._session_details(session, (started or 0) >= newest)
            health = Health(Quality.MEASURING)
            transport = Transport.UNKNOWN
            if address:
                window = self._windows.setdefault(address, LatencyWindow())
                health = window.add(ping_once(address)) if sample else window.health
                transport = self._transport(address, now)
            # A tracked Sunshine session is named only by what _known_name found.
            name_known = isinstance(session, str) or bool(self._known_name(address))
            infos.append(ConnectionInfo(name, address, transport, health, True, started, video, warnings, bool(getattr(session, "preexisting", False)), name_known))
        current = {target[0] for target in targets}
        for address in list(self._windows):
            if address not in current:
                self._windows.pop(address, None)
        return infos

    def update_connections(self, infos: list[ConnectionInfo]) -> None:
        """Show the measured connections (GTK thread)."""
        self.connections = list(infos)
        latencies = {info.address: info.health.latency_ms for info in infos if info.health.latency_ms is not None}
        average = sum(latencies.values()) / len(latencies) if latencies else 0.0
        self.metric_values["latency"].set_label(f"{average:.0f} ms" if latencies else "—")
        self.metric_values["fps"].set_label(f"{self._target_fps:.0f} FPS" if self._target_fps > 0 else "—")
        self.metric_values["bandwidth"].set_label(f"{self._target_bw:g} Mbps" if self._target_bw > 0 else _("Unlimited"))
        # Only chart real measurements, never a flat line of targets.
        self.chart.add(latencies, {info.address: info.device_name for info in infos})
        if latencies:
            self.chart.set_message("")
        elif infos and all(info.health.quality is Quality.NO_RESPONSE for info in infos):
            # Common with Windows and phones: their firewall drops ping. The stream works.
            self.chart.set_message(_("No latency to show: the other device does not answer pings. This does not affect the game."))
        elif infos:
            self.chart.set_message(_("Measuring…"))
        else:
            self.chart.set_message(_("Nobody is playing now. The line starts when a device plays."))
        if self._peer is None:
            if len(infos) == 1:
                self.set_connection_status(infos[0].device_name, _("Active Connection"), True)
            elif infos:
                self.set_connection_status("", _("Connected devices: {count}").format(count=len(infos)), True)
            else:
                self.set_connection_status("", _("Active - No devices"), True)
        self._details_frame.set_visible(bool(infos))
        update_device_cards(self._details_list, self._cards, infos, self._device_card)
        for listener in list(self._listeners):
            listener(list(infos))

    def _device_card(self) -> DeviceConnectionCard:
        return DeviceConnectionCard(margin=10, on_disconnect=self._prompt_disconnect if self.sunshine is not None else None)

    def set_connection_status(self, name: str, status: str, conn: bool = True) -> None:
        """``name``: the other device, or "" while this computer shares and none or several play."""
        if conn:
            self._title_label.set_label(_("Connected to {name}").format(name=name) if name else _("Sharing is on"))
        else:
            self._title_label.set_label(_("Real-time Monitoring"))
        self._status_label.set_label(status)
        if conn:
            set_icon(self._status_icon, "brp-network-transmit-receive-symbolic")
            self._status_icon.add_css_class("success")
            self._status_icon.remove_css_class("warning")
        else:
            set_icon(self._status_icon, "brp-network-idle-symbolic")
            self._status_icon.remove_css_class("success")
