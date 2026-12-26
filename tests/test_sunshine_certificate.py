"""Sunshine's password reaches only the Sunshine of this person.

A local TLS server with certificates made here stands in for Sunshine; it
records what it receives.
"""

from __future__ import annotations

import http.server
import ssl
import subprocess
import threading
from pathlib import Path

import pytest

from big_remote_play.host import health_checks, sunshine_manager
from big_remote_play.host.sunshine_manager import SunshineHost
from test_pairing_requests import check, wait_for
from test_pairing_requests import host as _host_fixture
from test_pairing_requests import ui as _ui_fixture

ui, sharing = _ui_fixture, _host_fixture
REAL_REQUEST, REAL_CONNECT = SunshineHost._api_request, SunshineHost._connect  # conftest replaces both
LOGIN = ("admin", "secret")


@pytest.fixture(scope="module")
def certificates(tmp_path_factory) -> dict[str, Path]:
    """Two certificates with their keys, in one PEM file each."""
    folder = tmp_path_factory.mktemp("certificates")
    files = {}
    for name in ("own", "other"):
        files[name] = folder / f"{name}.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-subj",
                "/CN=test",
                "-days",
                "2",
                "-keyout",
                files[name],
                "-out",
                folder / f"{name}.crt",
            ],
            check=True,
            capture_output=True,
        )
        files[name].write_text(files[name].read_text() + (folder / f"{name}.crt").read_text())
    return files


@pytest.fixture
def sunshine(tmp_path, monkeypatch, certificates):
    """``sunshine(name)`` answers with that certificate; returns the client and the logins it received."""
    monkeypatch.setattr(SunshineHost, "_api_request", REAL_REQUEST)
    monkeypatch.setattr(SunshineHost, "_connect", REAL_CONNECT)
    client = SunshineHost(tmp_path / "config")
    servers = []

    def serve(name: str):
        received: list[str | None] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"[]")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificates[name])
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.handle_error = lambda *args: None  # a client that hangs up is what is tested
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        (client.config_dir / "sunshine.conf").write_text(f"port = {server.server_address[1] - 1}\n")
        return received

    yield client, serve
    for server in servers:
        server.shutdown()
        server.server_close()


def _keep_own_certificate(certificates) -> None:
    file = SunshineHost.sunshine_data_dir() / "credentials" / "cacert.pem"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(certificates["own"].read_text())


def test_a_changed_certificate_receives_no_password(sunshine):
    client, serve = sunshine
    first = serve("own")
    assert client.pending_pairings(LOGIN) == ([], 200) and first[0]
    second = serve("other")
    assert client.pending_pairings(LOGIN) == (None, 0)
    assert second == [] and client.certificate_refused()
    assert client.trust_certificate(client.refused_certificate)
    assert client.pending_pairings(LOGIN) == ([], 200) and second[0]
    assert not client.certificate_refused()


def test_a_program_that_is_gone_is_not_offered_for_trust(sunshine, certificates):
    client, serve = sunshine
    _keep_own_certificate(certificates)
    serve("other")
    assert client.certificate_refused() and client.refused_is_foreign
    (client.config_dir / "sunshine.conf").write_text("port = 1100\n")  # nobody answers there
    assert not client.certificate_refused() and client.refused_certificate == ""


def test_a_reinstalled_sunshine_is_trusted_by_its_own_file(sunshine, certificates):
    client, serve = sunshine
    client.trust_certificate("a" * 64)
    _keep_own_certificate(certificates)
    received = serve("own")
    assert client.pending_pairings(LOGIN) == ([], 200) and received[0]
    assert client.cert_fp_file.read_text() != "a" * 64


def test_the_persons_own_certificate_is_never_called_foreign(sunshine, certificates, monkeypatch):
    client, serve = sunshine
    _keep_own_certificate(certificates)
    serve("own")
    monkeypatch.setattr(client, "trust_certificate", lambda _fingerprint: False)  # a full disk
    assert client.certificate_refused() and not client.refused_is_foreign


def test_another_programs_certificate_is_not_trusted_on_first_contact(sunshine, certificates):
    client, serve = sunshine
    _keep_own_certificate(certificates)
    received = serve("other")
    assert client.pending_pairings(LOGIN) == (None, 0)
    assert received == [] and not client.cert_fp_file.exists()


def test_a_trusted_certificate_that_cannot_be_read_or_saved_stops_the_request(sunshine):
    client, serve = sunshine
    received = serve("own")
    client.cert_fp_file.mkdir()  # neither readable nor replaceable as a file
    assert client.pending_pairings(LOGIN) == (None, 0)
    client.cert_fp_file.rmdir()
    client.cert_fp_file.symlink_to(client.config_dir / "missing" / "folder")
    client.config_dir.joinpath("missing").write_text("")
    assert client.pending_pairings(LOGIN) == (None, 0)
    assert received == []


def test_a_damaged_trusted_certificate_stops_the_request(sunshine):
    client, serve = sunshine
    received = serve("own")
    client.cert_fp_file.write_bytes(b"\xff\xfe")
    assert client.pending_pairings(LOGIN) == (None, 0) and received == []


def test_a_certificate_that_cannot_be_remembered_stops_the_request(sunshine, monkeypatch):
    client, serve = sunshine
    received = serve("own")

    def full_disk(*_args):
        raise OSError("No space left on device")

    monkeypatch.setattr(sunshine_manager, "secure_write_text", full_disk)
    assert client.pending_pairings(LOGIN) == (None, 0) and received == []


def test_requests_go_only_to_this_computers_own_address(tmp_path, monkeypatch):
    """A name such as localhost is decided by /etc/hosts or a name server."""
    monkeypatch.setattr(SunshineHost, "_api_request", REAL_REQUEST)
    monkeypatch.setattr(SunshineHost, "_connect", REAL_CONNECT)
    asked = []

    def connection(host, port, **_kwargs):
        asked.append(host)
        raise ConnectionRefusedError

    monkeypatch.setattr(sunshine_manager.http.client.HTTPSConnection, "connect", lambda self: connection(self.host, self.port))
    assert SunshineHost(tmp_path).pending_pairings(LOGIN) == (None, 0)
    assert asked == ["127.0.0.1"]


def test_share_and_support_offer_to_trust_the_new_certificate(sharing, monkeypatch):
    sharing.sunshine.refused_certificate = "b" * 64
    monkeypatch.setattr(sharing.sunshine, "pending_pairings", lambda auth=None: (None, 0))
    check(sharing)
    title, _detail, action = health_checks.certificate_changed_texts(False)
    assert sharing.sunshine_password_row.get_visible() and sharing.sunshine_password_row.get_title() == title
    assert sharing.sunshine_password_button.get_title() == action

    asked = []
    from big_remote_play.ui import network_common

    monkeypatch.setattr(network_common, "confirm", lambda _parent, _heading, _body, label, on_confirm, **_kw: asked.append((label, on_confirm)))
    sharing.sunshine_password_button.emit("activated")
    assert asked[0][0] == action
    assert not sharing.sunshine.cert_fp_file.exists()  # nothing changes before the answer
    shown = ["c" * 64, "b" * 64]  # a third one appeared while the question was open

    def ask_again():
        sharing.sunshine.refused_certificate = shown.pop(0)
        return True

    said = []
    monkeypatch.setattr(sharing, "show_toast", said.append)
    monkeypatch.setattr(sharing.sunshine, "certificate_refused", ask_again)
    asked[0][1]()
    assert wait_for(lambda: said == [title])
    assert not sharing.sunshine.cert_fp_file.exists()

    monkeypatch.setattr(sharing.sunshine, "pending_pairings", lambda auth=None: ([], 200))
    asked[0][1]()
    assert wait_for(lambda: not sharing.sunshine_password_row.get_visible())
    assert sharing.sunshine.cert_fp_file.read_text() == "b" * 64

    row = {item.key: item for item in health_checks.checks(health_checks.Facts(sunshine_running=True, certificate_refused=True))}["certificate"]
    assert row.needs_attention and row.action in sharing.support_center._actions


def test_another_certificate_than_the_persons_own_is_no_sign_of_a_reinstall():
    def told(foreign: bool) -> set[str]:
        facts = health_checks.Facts(sunshine_running=True, certificate_refused=True, certificate_foreign=foreign)
        row = {item.key: item for item in health_checks.checks(facts)}["certificate"]
        assert row.action == health_checks.ACTION_TRUST_CERTIFICATE
        return {row.detail, *row.steps}

    assert len(told(True) - told(False)) == 2  # what happened, and when to trust it
