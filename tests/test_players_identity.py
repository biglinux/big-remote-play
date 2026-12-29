"""Who gets through TLS: every device known here, and nobody in its name."""

import socket
import ssl
import subprocess
import threading

import pytest

from big_remote_play.players.identity import PEER_NAME, Identity, KeyMissing, _new_pem, peer_id
from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretServiceMissing, SecretStore


def shown_to(server: ssl.SSLContext, client: ssl.SSLContext) -> str:
    """The device the server sees, ``""`` for a stranger, or ``"refused"``."""
    here, there = socket.socketpair()
    seen = []

    def answer() -> None:
        try:
            with server.wrap_socket(here, server_side=True) as connection:
                seen.append(peer_id(connection))
        except ssl.SSLError:
            seen.append("refused")

    thread = threading.Thread(target=answer)
    thread.start()
    try:
        with client.wrap_socket(there, server_hostname=PEER_NAME) as connection:
            connection.recv(1)
    except (ssl.SSLError, OSError):
        pass
    thread.join(5)
    return seen[0]


@pytest.fixture(scope="module")
def people():
    return [Identity(_new_pem()) for _ in range(5)]


def test_each_known_device_is_recognized(people):
    me, *known, stranger = people
    server = me.server_context(each.certificate for each in known)
    assert [shown_to(server, each.client_context(me.certificate)) for each in known] == [each.id for each in known]
    assert shown_to(server, stranger.client_context(me.certificate)) == "refused"
    assert shown_to(server, stranger.client_context(me.certificate, anonymous=True)) == ""


def test_a_known_device_cannot_vouch_for_another(people, tmp_path):
    me, known, *_ = people
    issuer = tmp_path / "issuer.pem"
    issuer.write_text(known._pem)
    argv = ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-noenc", "-subj", f"/CN={PEER_NAME}"]
    made = subprocess.run([*argv, "-CA", str(issuer), "-CAkey", str(issuer), "-keyout", "-", "-out", "-"], capture_output=True, text=True, check=True)
    issued = Identity(made.stdout)
    assert shown_to(me.server_context([known.certificate]), issued.client_context(me.certificate)) in ("refused", issued.id)
    assert issued.id != known.id


def test_only_the_expected_device_is_dialed(people):
    me, other, *_ = people
    here, there = socket.socketpair()
    with here, there, pytest.raises(ssl.SSLCertVerificationError):
        there.settimeout(5)
        threading.Thread(target=lambda: shown_quietly(other, here)).start()
        me.client_context(me.certificate).wrap_socket(there, server_hostname=PEER_NAME)


def shown_quietly(server: Identity, connection: socket.socket) -> None:
    try:
        server.server_context([]).wrap_socket(connection, server_side=True)
    except (ssl.SSLError, OSError):
        pass


class NoKeyring(InMemorySecretBackend):
    def store(self, key, value, label) -> None:
        raise SecretServiceMissing("no Secret Service")

    def lookup(self, key) -> str:
        raise SecretServiceMissing("no Secret Service")


@pytest.mark.parametrize("other", [NoKeyring, InMemorySecretBackend])
def test_a_session_with_another_keyring_never_replaces_the_key(tmp_path, other):
    keyring = SecretStore(InMemorySecretBackend())
    first = Identity.load(tmp_path, keyring).id
    with pytest.raises(KeyMissing):
        Identity.load(tmp_path, SecretStore(other()))
    assert Identity.load(tmp_path, keyring).id == first


def test_starting_over_makes_a_new_key(tmp_path):
    first = Identity.load(tmp_path, SecretStore(InMemorySecretBackend())).id
    keyring = SecretStore(InMemorySecretBackend())
    Identity.start_over(tmp_path)
    second = Identity.load(tmp_path, keyring).id
    assert second != first
    assert Identity.load(tmp_path, keyring).id == second


def test_a_key_kept_in_a_file_moves_to_a_keyring(tmp_path):
    first = Identity.load(tmp_path, SecretStore(NoKeyring())).id
    keyring = SecretStore(InMemorySecretBackend())
    assert Identity.load(tmp_path, keyring).id == first
    assert not (tmp_path / "secrets.json").exists()
