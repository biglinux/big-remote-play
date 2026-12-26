"""VPN history deduplication (FABLE item 29).

Re-saving the same provider + domain/network updates the existing entry instead
of appending a duplicate (e.g. repeated Tailscale browser sign-ins).
"""

import json
from pathlib import Path

import pytest

from big_remote_play.ui import private_network_view
from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretStore


@pytest.fixture
def pnv(tmp_path, monkeypatch):
    monkeypatch.setattr(private_network_view, "_SECRET_STORE", SecretStore(InMemorySecretBackend()))
    monkeypatch.setattr(private_network_view, "HISTORY_FILE", str(tmp_path / "history.json"))
    return private_network_view


def _history(pnv):
    return json.loads(Path(pnv.HISTORY_FILE).read_text())["history"]


def test_repeated_tailscale_login_updates_single_entry(pnv):
    first_id = pnv._save_history({"vpn": "tailscale", "domain": "Default Login"})
    second_id = pnv._save_history({"vpn": "tailscale", "domain": "Default Login"})

    history = _history(pnv)
    assert len(history) == 1  # not appended twice
    assert first_id == second_id  # same entry id reused


def test_distinct_networks_get_separate_entries(pnv):
    pnv._save_history({"vpn": "zerotier", "network_id": "aaaa1111"})
    pnv._save_history({"vpn": "zerotier", "network_id": "bbbb2222"})

    assert len(_history(pnv)) == 2
