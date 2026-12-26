"""probe_sunshine() reports which codecs the host can encode.

A local HTTP server plays Sunshine's unauthenticated ``/serverinfo``.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from big_remote_play.private_network.diagnostics import probe_sunshine

XML = '<?xml version="1.0" encoding="utf-8"?><root status_code="200"><hostname>console</hostname><uniqueid>FBB240EB-54E3-EB08-738E-091013792B95</uniqueid>{codecs}</root>'


def serve(body: str):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_the_computer_is_named_as_it_calls_itself():
    server = serve(XML.format(codecs="").replace("console", "Tom &amp; J\n\x1b[2J\u202e" + "x" * 100))
    try:
        name = probe_sunshine("127.0.0.1", server.server_address[1]).hostname
    finally:
        server.shutdown()
    assert name.startswith("Tom & J[2Jx") and len(name) == 64


@pytest.mark.parametrize(
    "codecs, expected",
    [
        ("<ServerCodecModeSupport>1</ServerCodecModeSupport>", 1),
        ("<ServerCodecModeSupport>66305</ServerCodecModeSupport>", 66305),
        ("", -1),
    ],
)
def test_probe_reads_codec_modes(codecs, expected) -> None:
    server = serve(XML.format(codecs=codecs))
    try:
        probe = probe_sunshine("127.0.0.1", server.server_address[1])
    finally:
        server.shutdown()
    assert probe.answered and probe.hostname == "console"
    assert probe.codec_modes == expected
