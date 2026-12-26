"""The API client and the server probes against real sockets on this computer."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable

import pytest

from big_remote_play.private_network import http
from big_remote_play.private_network.credentials import CredentialError, CredentialKind, validate_secret
from big_remote_play.private_network.diagnostics import probe_sunshine
from big_remote_play.private_network.headscale_api import HeadscaleApi
from big_remote_play.private_network.http import ApiErrorKind, ApiResult, JsonHttpClient, normalize_base_url, parse_timestamp, path_segment
from big_remote_play.private_network.public_address import https_lookup
from big_remote_play.private_network.tailscale_api import TailscaleApi


class Peer:
    """A TCP server that gives every connection to ``answer`` after reading the request."""

    def __init__(self, answer: Callable[[socket.socket], object]) -> None:
        self.requests: list[bytes] = []
        self._answer = answer
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _address = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._talk, args=(connection,), daemon=True).start()

    def _talk(self, connection: socket.socket) -> None:
        with connection:
            try:
                self.requests.append(connection.recv(65536))
                self._answer(connection)
            except OSError:
                pass  # the client left

    def close(self) -> None:
        self._listener.close()


@pytest.fixture
def peer(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    started = []

    def start(answer: Callable[[socket.socket], object] | bytes) -> Peer:
        started.append(Peer(answer if callable(answer) else lambda connection: connection.sendall(answer)))
        return started[-1]

    yield start
    for server in started:
        server.close()


def response(body: bytes, status: str = "200 OK", *headers: str) -> bytes:
    return "\r\n".join([f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", "Connection: close", *headers, "", ""]).encode() + body


def client(url: str, token: str = "Zq8LmN4tR2", **kwargs) -> JsonHttpClient:
    return JsonHttpClient(url, auth_headers=lambda: {"Authorization": f"Bearer {token}"}, allow_http_loopback=True, **kwargs)


def test_redirect_never_reaches_the_other_host(peer):
    other = peer(response(b"{}"))
    first = peer(response(b"", "302 Found", f"Location: {other.url}/stolen"))
    result = client(first.url).get("/x")
    assert result.error is ApiErrorKind.REDIRECT and result.status == 302
    assert first.requests and other.requests == []


def test_oversized_answer_refused(peer, monkeypatch):
    monkeypatch.setattr(http, "MAX_RESPONSE_BYTES", 1000)
    server = peer(response(b"{}" + b" " * 5000))
    status, payload = http._default_transport("GET", f"{server.url}/x", {}, None, 5)
    assert status == 200 and len(payload) == 1001
    assert client(server.url).get("/x").error is ApiErrorKind.INVALID_RESPONSE


@pytest.mark.parametrize(
    "message",
    ["login failed: password=OTHERSECRET", "a" * 296 + "Zq8LmN4tR2 was refused"],
    ids=["credential the client does not know", "credential across the length limit"],
)
def test_server_message_loses_credentials(peer, message):
    server = peer(response(json.dumps({"message": message}).encode(), "400 Bad Request"))
    detail = client(server.url).get("/x").detail
    assert detail and "OTHERSECRET" not in detail and "Zq8" not in detail


def test_rejected_form_is_not_quoted(peer):
    server = peer(response(json.dumps({"message": "no client Plain9Value"}).encode(), "400 Bad Request"))
    detail = client(server.url).post("/oauth/token", form={"client_secret": "Plain9Value"}, authenticated=False).detail
    assert detail and "Plain9Value" not in detail


def test_failure_text_loses_credentials():
    assert "SECRETVALUE" not in ApiResult.failure(ApiErrorKind.UNAVAILABLE, "Authorization: token SECRETVALUE").detail


def drip(connection: socket.socket, sent: bytes) -> None:
    connection.sendall(sent)
    for _byte in range(60):
        connection.sendall(b"a")
        time.sleep(0.05)


SLOW = [pytest.param(b"HTTP/1.1 200 OK\r\nContent-Length: 60000\r\n\r\n", id="body"), pytest.param(b"HTTP/1.1 200 OK\r\nX-Header: ", id="headers")]


@pytest.mark.parametrize("sent", SLOW)
def test_slow_answer_ends_at_the_timeout(peer, sent):
    server = peer(lambda connection: drip(connection, sent))
    started = time.monotonic()
    assert client(server.url, timeout=0.4).get("/x").error is ApiErrorKind.TIMEOUT
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("sent", SLOW)
def test_slow_computer_does_not_hold_the_probe(peer, sent):
    server = peer(lambda connection: drip(connection, sent))
    started = time.monotonic()
    probe = probe_sunshine("127.0.0.1", server.port, timeout=0.4)
    assert probe.listening and not probe.answered
    assert time.monotonic() - started < 2


def test_local_server_is_asked_without_the_proxy(peer):
    # The proxy variables are read once per process.
    proxy = peer(response(b'{"from":"proxy"}'))
    server = peer(response(b'{"from":"server"}'))
    ask = f"from big_remote_play.private_network.http import JsonHttpClient as C; print(C('{server.url}', allow_http_loopback=True).get('/x').data)"
    env = {**os.environ, "http_proxy": proxy.url, "PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run([sys.executable, "-c", ask], env=env, capture_output=True, encoding="utf-8", timeout=30, check=True)
    assert done.stdout.strip() == "{'from': 'server'}"
    assert proxy.requests == []


@pytest.mark.parametrize(
    "raw",
    [b"not http at all\r\n\r\n", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n64\r\n{}", response(b"[" * 200_000), response(b"<html>")],
    ids=["status line", "cut short", "too deep", "not json"],
)
def test_improper_answer_is_a_result(peer, raw):
    assert client(peer(raw).url).get("/x").error is ApiErrorKind.INVALID_RESPONSE


def test_improper_public_address_answer_is_empty(peer):
    assert https_lookup(peer(b"not http at all\r\n\r\n").url) == ""


@pytest.mark.parametrize("size,address", [(4096, "203.0.113.10"), (4097, "")])
def test_public_address_answer_has_a_size_limit(peer, size, address):
    assert https_lookup(peer(response(b"ip=203.0.113.10\n".ljust(size))).url) == address


def test_null_answer_is_json(peer):
    result = client(peer(response(b"null")).url).post("/x")
    assert result.ok and result.data is None


@pytest.mark.parametrize("token,kind", [("abc\u201ddef", ApiErrorKind.AUTH), ("abc\ndefSECRET", ApiErrorKind.INVALID_RESPONSE)])
def test_credential_no_header_takes(peer, token, kind):
    server = peer(response(b"{}"))
    result = client(server.url, token).get("/x")
    assert result.error is kind and "SECRET" not in result.detail
    assert server.requests == []


def test_typographic_credential_refused():
    from big_remote_play.ui.api_access_dialog import credential_error_message

    with pytest.raises(CredentialError) as error:
        validate_secret(CredentialKind.ZEROTIER_API_TOKEN, "\u201cabcdefghijklmnop\u201d")
    assert error.value.reason == "not_ascii"
    assert credential_error_message(error.value) != credential_error_message(CredentialError("unknown"))


@pytest.mark.parametrize("quoted", ["tskey-auth-SECRETSECRETSECRETSECRETSECRETSECRET", 'password="' + "SECRET " * 9 + '"', "SECRET" * 9], ids=["key", "phrase", "exact"])
def test_long_error_text_is_cut_without_showing_half_a_credential(quoted):
    """A key long enough to bring the cut into the part that is kept, then a credential across it."""
    for padding in range(3900, 3990):
        detail = f"tskey-auth-{'a' * padding} {quoted}{' z' * 3000}"
        result = JsonHttpClient._interpret(500, json.dumps({"message": detail}).encode(), ["SECRET" * 9])
        assert result.detail.startswith("tskey-auth-[REDACTED]") and "SECRET" not in result.detail


def test_long_hostile_error_is_read_quickly():
    started = time.monotonic()
    result = JsonHttpClient._interpret(500, json.dumps({"message": "-" * 1_000_000}).encode(), ["ACREDENTIAL"])
    assert result.error is ApiErrorKind.UNAVAILABLE and time.monotonic() - started < 5


@pytest.mark.parametrize("payload", [{"users": None, "nodes": None}, {"users": 3, "nodes": "x"}, None])
def test_headscale_lists_without_items(payload):
    api = HeadscaleApi("https://vpn.example.test", "k", transport=lambda *_args: (200, json.dumps(payload).encode()))
    assert api.users()[0] == [] and api.nodes()[0] == []


@pytest.mark.parametrize(
    "address,loopback",
    [
        ("http://127.0.0.1:8080", False),
        ("http://localhost", False),
        ("http://192.0.2.10", True),
        ("https://vpn.example.test:0", True),
        ("https://vpn.example.test:70000", True),
        ("https://vpn.example.test:x", True),
    ],
)
def test_server_address_refused(address, loopback):
    with pytest.raises(ValueError):
        normalize_base_url(address, allow_http_loopback=loopback)


@pytest.mark.parametrize("segment", ["", ".", ".."])
def test_path_segment_refused(segment):
    with pytest.raises(ValueError):
        path_segment(segment)
    assert path_segment("../x") == "..%2Fx"


def oauth(answer) -> TailscaleApi:
    def transport(_method, url, _headers, _body, _timeout):
        assert url.endswith("/oauth/token"), "no request may follow a failed exchange"
        if isinstance(answer, Exception):
            raise answer
        return answer

    return TailscaleApi(oauth_client_id="client", oauth_client_secret="tskey-client-x", transport=transport)


@pytest.mark.parametrize(
    "answer,kind",
    [
        (OSError("no route"), ApiErrorKind.UNAVAILABLE),
        (TimeoutError(), ApiErrorKind.TIMEOUT),
        ((503, b""), ApiErrorKind.UNAVAILABLE),
        ((401, b""), ApiErrorKind.AUTH),
        ((400, b'{"error":"invalid_client"}'), ApiErrorKind.AUTH),
        ((200, b"{}"), ApiErrorKind.INVALID_RESPONSE),
    ],
)
def test_oauth_failure_names_its_cause(answer, kind):
    assert oauth(answer).test().error is kind


@pytest.mark.parametrize(
    "text,seconds",
    [("2026-10-06T12:00:00Z", 1791288000.0), ("2026-10-06T12:00:00.123456789Z", 1791288000.123456), ("2026-10-06T09:00:00.5-03:00", 1791288000.5), ("", None), ("yesterday", None), (None, None)],
)
def test_api_time_keeps_its_zone(monkeypatch, text, seconds):
    monkeypatch.setenv("TZ", "America/Sao_Paulo")
    time.tzset()
    try:
        assert parse_timestamp(text) == seconds
    finally:
        monkeypatch.undo()
        time.tzset()
