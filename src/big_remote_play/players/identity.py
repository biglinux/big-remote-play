"""This device's own key, and the TLS contexts made from it.

A device is recognized by its self-signed certificate alone: no name, address
or private network proves who someone is. The certificate has no useful dates,
so a wrong clock never locks two friends out.
"""

from __future__ import annotations

import os
import re
import ssl
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import ClassVar

from big_remote_play.players.protocol import device_id
from big_remote_play.private_network.credentials import KeyringOrFile
from big_remote_play.utils.secret_store import SecretKey, SecretStore, SecretStoreUnavailable
from big_remote_play.utils.secure_io import secure_write_text

# The name in every player's certificate: TLS checks a name, and only the key tells devices apart.
PEER_NAME = "player.big-remote-play.invalid"
_KEY = SecretKey("players", "device-key", "this-device")
_PEM = re.compile(r"-----BEGIN (?:EC )?PRIVATE KEY-----.+?-----END (?:EC )?PRIVATE KEY-----\s+-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL)


def _new_pem() -> str:
    """A P-256 key and its certificate. Only ever printed to this process."""
    argv = [
        *("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-noenc", "-sha256"),
        *("-subj", f"/CN={PEER_NAME}", "-not_before", "20200101000000Z", "-not_after", "21200101000000Z"),
        *("-keyout", "/dev/stdout", "-out", "/dev/stdout"),
    ]
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="ascii", timeout=20, check=True)
    found = _PEM.search(result.stdout)
    if found is None:
        raise RuntimeError("openssl made no key and certificate")
    return found[0] + "\n"


class KeyMissing(SecretStoreUnavailable):
    """This keyring does not have the key that the friends of this device know, as in another desktop session."""


class Identity:
    """The key pair in memory; :meth:`load` may wait for the keyring, so never on the GTK thread."""

    # Made while the keyring still waited for its password: a save that finishes late must save the key in use.
    _unsaved: ClassVar[dict[Path, str]] = {}

    def __init__(self, pem: str) -> None:
        self._pem = pem
        self.certificate = ssl.PEM_cert_to_DER_cert(pem[pem.index("-----BEGIN CERTIFICATE-----") :])
        self.id = device_id(self.certificate)

    @classmethod
    def load(cls, folder: Path, keyring: SecretStore | None = None) -> Identity:
        """The key of this device, made the first time. Another one never takes its place by itself: every friend would be lost."""
        secrets = KeyringOrFile(keyring or SecretStore(), folder / "secrets.json")
        known = folder / "device-id"
        try:
            expected = known.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            expected = ""
        pem = secrets.lookup(_KEY)
        if not pem and expected:
            raise KeyMissing("the key of this device is not in this keyring")
        if not pem:
            pem = cls._unsaved.setdefault(folder, _new_pem())
            secrets.store(_KEY, pem, "Big Remote Play: this device among players")
        cls._unsaved.pop(folder, None)
        identity = cls(pem)
        if expected and identity.id != expected:
            raise KeyMissing("this keyring has the key of another device")
        if not expected:
            secure_write_text(str(known), identity.id, durable=True)
        return identity

    @staticmethod
    def start_over(folder: Path) -> None:
        """Let :meth:`load` take the key of this keyring, or make a new one."""
        (folder / "device-id").unlink(missing_ok=True)

    def _present(self, context: ssl.SSLContext) -> None:
        # OpenSSL reads a key only from a path; this one never reaches a disk.
        fd = os.memfd_create("brp-player-key", os.MFD_CLOEXEC)
        try:
            os.write(fd, self._pem.encode("ascii"))
            context.load_cert_chain(f"/proc/self/fd/{fd}")
        finally:
            os.close(fd)

    def server_context(self, trusted: Iterable[bytes]) -> ssl.SSLContext:
        """Answer known devices, and strangers without a certificate, who may only redeem an invitation."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._present(context)
        context.verify_mode = ssl.CERT_OPTIONAL
        # Every device has the same subject, and without this OpenSSL compares a certificate only to the first of them.
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        anchors = "".join(ssl.DER_cert_to_PEM_cert(certificate) for certificate in trusted)
        if anchors:
            context.load_verify_locations(cadata=anchors)
        return context

    def client_context(self, expected: bytes, *, anonymous: bool = False) -> ssl.SSLContext:
        """Connect only to the device whose certificate is ``expected``, with ``server_hostname`` :data:`PEER_NAME`."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_verify_locations(cadata=expected)
        if not anonymous:
            self._present(context)
        return context


def peer_id(connection: ssl.SSLObject | ssl.SSLSocket | None) -> str:
    """The device on the other end, or ``""`` when it showed no certificate."""
    certificate = connection.getpeercert(binary_form=True) if connection is not None else None
    return device_id(certificate) if certificate else ""
