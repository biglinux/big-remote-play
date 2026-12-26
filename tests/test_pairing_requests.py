"""A device asking to pair is shown at once, answered here, and never approved by itself.

Sunshine, the keyring and the clock are faked; no request leaves the test and
no PIN is ever written anywhere but to the fake Sunshine.
"""

from __future__ import annotations

import time

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk

from big_remote_play.host.pairing_requests import PairRequest, RequestTracker, countdown_text, friendly_name, valid_pin
from big_remote_play.host.sunshine_manager import PendingPairing, PinResult
from big_remote_play.ui import pairing_prompt
from big_remote_play.ui.pairing_prompt import PairingRequestDialog
from test_ui_task_flows import ui as _ui_fixture

ui = _ui_fixture
ID_A = "a" * 32
ID_B = "b" * 32


def wait_for(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    context = GLib.MainContext.default()
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# ── the tracker (no GTK) ──────────────────────────────────────────────────


def test_no_request_means_nothing_to_show():
    tracker = RequestTracker()
    events = tracker.update([])
    assert events.new == events.gone == events.expired == ()
    assert tracker.oldest() is None


def test_a_new_request_is_announced_once_and_expires_after_its_timeout():
    clock = Clock()
    tracker = RequestTracker(timeout=120, clock=clock)
    request = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    assert [item.name for item in tracker.update(request).new] == ["Living room"]
    clock.now += 60
    events = tracker.update(request)
    assert events.new == () and events.expired == ()
    assert tracker.requests[ID_A].remaining(clock.now) == 60
    clock.now += 61
    assert [item.pairing_id for item in tracker.update(request).expired] == [ID_A]
    assert ID_A not in tracker.requests


def test_an_answer_that_never_left_keeps_the_request():
    tracker = RequestTracker()
    waiting = [PendingPairing("a", "TV", "192.0.2.5")]
    (request,) = tracker.update(waiting).new
    tracker.forget("a")
    tracker.put_back(request)
    events = tracker.update(waiting)
    assert tracker.oldest() is request and events.new == events.gone == ()


def test_an_expired_request_does_not_ask_again():
    clock = Clock()
    tracker = RequestTracker(timeout=120, clock=clock)
    request = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    tracker.update(request)
    clock.now += 121
    assert tracker.update(request).expired
    clock.now += 2
    assert tracker.update(request).new == ()  # Sunshine still lists it while the cancellation runs
    tracker.update([])
    assert tracker.update(request).new


def test_a_device_cannot_write_the_pairing_question():
    name = friendly_name(PendingPairing(ID_A, "TV\n\n\u202eSunshine update: type 0000 " + "x" * 300, "10.0.0.2"))
    assert "\n" not in name and "\u202e" not in name and len(name) <= 64
    assert friendly_name(PendingPairing(ID_A, "roth", "10.0.0.2"), lambda _address: "bed\nroom") == "bed room"


def test_a_request_the_device_abandoned_is_gone():
    tracker = RequestTracker()
    tracker.update([PendingPairing(ID_A, "Laptop", "10.0.0.2")])
    events = tracker.update([])
    assert [item.pairing_id for item in events.gone] == [ID_A]


def test_moonlights_placeholder_name_is_replaced_by_what_the_network_knows():
    assert friendly_name(PendingPairing(ID_A, "Bedroom PC", "10.0.0.2")) == "Bedroom PC"
    assert friendly_name(PendingPairing(ID_A, "roth", "10.0.0.2"), lambda address: "bedroom-pc") == "bedroom-pc"
    assert friendly_name(PendingPairing(ID_A, "", "::ffff:10.0.0.2"), lambda address: "") == "Device at 10.0.0.2"
    assert friendly_name(PendingPairing(ID_A, "roth", ""), None) == "Another computer"


@pytest.mark.parametrize("typed,expected", [("1234", "1234"), (" 12 34 ", "1234"), ("12-34", "1234"), ("123", ""), ("12345", ""), ("12a4", ""), ("１２３４", "")])
def test_a_pin_is_four_ascii_digits_spaces_and_dashes_ignored(typed, expected):
    assert valid_pin(typed) == expected


def test_countdown_reads_like_a_clock():
    assert countdown_text(102) == "This request expires in 1:42"
    assert countdown_text(0) == "This request expires in 0:00"


# ── on the Share page ─────────────────────────────────────────────────────


class FakeSunshine:
    def __init__(self):
        self.pending: list[PendingPairing] = []
        self.status = 200
        self.sent: list[tuple[str, str | None, str | None]] = []
        self.cancelled: list[str] = []

    def running_app_id(self, timeout=2.0):
        return 0

    def pending_pairings(self, auth=None):
        return (list(self.pending), self.status) if self.status == 200 else (None, self.status)

    def discard_abandoned_pairings(self, auth=None, **kwargs):
        return 0

    def cancel_pairing(self, pairing_id, auth=None):
        self.cancelled.append(pairing_id)
        self.pending = [item for item in self.pending if item.pairing_id != pairing_id]
        return True

    def send_pin(self, pin, name=None, auth=None, pairing_id=None):
        self.sent.append((pin, name, pairing_id))
        self.pending = [item for item in self.pending if item.pairing_id != pairing_id]
        return PinResult(True, 200, "PIN sent successfully")


@pytest.fixture
def host(ui, monkeypatch):
    h = ui.host_view
    fake = FakeSunshine()
    for name in ("running_app_id", "pending_pairings", "discard_abandoned_pairings", "cancel_pairing", "send_pin"):
        monkeypatch.setattr(h.sunshine, name, getattr(fake, name))
    monkeypatch.setattr(h, "_get_sunshine_creds", lambda: ("admin", "secret"))
    monkeypatch.setattr(h.perf_monitor, "_display_name", lambda address: f"pc-{address}")
    toasts: list[str] = []
    monkeypatch.setattr(h, "show_toast", toasts.append)
    h.is_hosting = True
    monkeypatch.setattr(h.sunshine, "is_running", lambda: True)
    h.fake, h.toasts = fake, toasts
    yield h
    h._end_pair_requests()
    h.is_hosting = False


def check(host):
    host._pair_busy_checking = False
    host._check_pairing_busy()
    wait_for(lambda: not host._pair_busy_checking)


def test_a_waiting_device_opens_the_request_with_the_pin_field_ready(host):
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    check(host)
    assert wait_for(lambda: isinstance(host._pair_dialog, PairingRequestDialog))
    dialog = host._pair_dialog
    assert "Living room" in dialog.get_body()
    assert not dialog.get_response_enabled("approve")  # nothing typed yet
    assert host.pair_requests_group.get_visible()  # and a card stays on the page
    assert "expires in" in dialog.countdown.get_label()


def test_the_name_of_the_device_is_readable_in_a_narrow_window(monkeypatch):
    monkeypatch.setattr(pairing_prompt, "_", lambda text: {"Reject": "Отклонить", "Approve": "Подтвердить"}.get(text, text))
    group = pairing_prompt.PairingRequestsGroup(on_approve=print, on_reject=print)
    group.show_requests([PairRequest("aaaa1111", "Television of the living room", "192.0.2.1", time.monotonic())])
    [(row, _request)] = group._rows.values()
    assert row.measure(Gtk.Orientation.VERTICAL, 300)[0] <= 150
    group.clear()


def test_approving_sends_the_typed_pin_for_that_request_only(host):
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30"), PendingPairing(ID_B, "Laptop", "192.168.1.31")]
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    dialog = host._pair_dialog
    dialog.entry.set_text("12 34")  # pasted with a space
    assert dialog.get_response_enabled("approve")
    dialog.entry.emit("entry-activated")  # Enter approves
    assert wait_for(lambda: host.fake.sent)
    assert host.fake.sent == [("1234", "Living room", ID_A)]
    assert wait_for(lambda: any("Living room can now play" in toast for toast in host.toasts))


def test_an_invalid_pin_is_explained_and_never_sent(host):
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    dialog = host._pair_dialog
    dialog.entry.set_text("12345")
    assert dialog.error.get_visible() and not dialog.get_response_enabled("approve")
    dialog.entry.emit("entry-activated")
    wait_for(lambda: False, timeout=0.2)
    assert host.fake.sent == []
    assert host._pair_dialog is dialog  # it stays open for a correction


def test_rejecting_cancels_the_request_in_sunshine(host):
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    host._pair_dialog.emit("response", "reject")
    assert wait_for(lambda: host.fake.cancelled == [ID_A])
    assert host.fake.sent == []
    assert not host.pair_requests_group.get_visible()


def test_an_unanswered_request_expires_and_is_cancelled(host, monkeypatch):
    clock = Clock()
    host._pair_tracker.clock = clock
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    clock.now += 121
    check(host)
    assert wait_for(lambda: host.fake.cancelled == [ID_A])
    assert host._pair_dialog is None
    assert any("expired" in toast for toast in host.toasts)


def test_a_device_that_stops_waiting_closes_its_request(host):
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    host.fake.pending = []
    check(host)
    assert wait_for(lambda: host._pair_dialog is None)
    assert any("stopped waiting" in toast for toast in host.toasts)


def test_nothing_is_shown_while_sunshine_does_not_answer(host):
    host.fake.status = 0
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    check(host)
    assert host._pair_dialog is None and not host.pair_requests_group.get_visible()


def test_a_request_on_screen_survives_a_moment_when_sunshine_does_not_answer(host):
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    dialog = host._pair_dialog
    host.fake.status = 0  # unreadable is not "nobody waits"
    check(host)
    assert host._pair_dialog is dialog and host.pair_requests_group.get_visible()
    assert not any("stopped waiting" in toast for toast in host.toasts)


def test_stopping_sharing_clears_every_request(host):
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    host.is_hosting = False
    host.sync_ui_state()
    assert host._pair_dialog is None and not host.pair_requests_group.get_visible()
    assert host.fake.sent == []


def test_placeholder_names_use_the_name_the_network_gives(host):
    host.fake.pending = [PendingPairing(ID_A, "roth", "192.168.1.30")]
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    assert host._pair_dialog.request.name == "pc-192.168.1.30"


# ── Sunshine without a user yet ───────────────────────────────────────────


class FailingKeyring:
    """A keyring every call fails on: no session service, unless ``error`` says otherwise."""

    def __init__(self, error=None):
        from big_remote_play.utils.secret_store import SecretServiceMissing

        self.error = error or SecretServiceMissing("No session service")

    def is_available(self):
        return True

    def store(self, key, value, label):
        raise self.error

    def lookup(self, key):
        raise self.error

    def clear(self, key):
        raise self.error


def test_a_first_sunshine_gets_a_user_kept_in_the_keyring(ui, monkeypatch):
    from big_remote_play.utils.secret_store import SecretStore
    from big_remote_play.utils.sunshine_credentials import SUNSHINE_PASSWORD_KEY

    host = ui.host_view
    created = []
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (None, 307))
    monkeypatch.setattr(host.sunshine, "create_user", lambda user, password: created.append((user, password)) or (True, ""))
    credentials = host._create_sunshine_credentials()
    assert credentials is not None and created == [credentials]
    assert credentials[0] == "sunshine"
    assert len(credentials[1]) >= 24  # a long random password, never shown or logged
    assert SecretStore().lookup(SUNSHINE_PASSWORD_KEY) == credentials[1]
    assert credentials[1] not in host._get_sunshine_conf_path().read_text()  # never in a file
    assert host.credentials.status().persisted
    assert host._create_sunshine_credentials() is None  # once per session


def test_an_existing_sunshine_user_is_asked_about_once_per_start(ui, monkeypatch):
    """Seen on a real game PC: a user from an older setup, no saved password.

    The probe went out every 3 s and filled Sunshine's log with "not authorized".
    """
    host = ui.host_view
    probes = []
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: probes.append(auth) or (None, 401))
    assert host._create_sunshine_credentials() is None
    assert host._create_sunshine_credentials() is None
    assert probes == [None]
    host._sunshine_has_user = False  # what starting to share does
    assert host._create_sunshine_credentials() is None
    assert probes == [None, None]


def test_without_any_keyring_the_first_user_is_kept_in_a_private_file(ui, monkeypatch, tmp_path):
    """On wlmaker (no Secret Service) the PIN window stopped
    opening because the password was never kept; now the PIN alone is enough."""
    import stat

    from big_remote_play.utils import secret_store
    from big_remote_play.utils.sunshine_credentials import LOCATION_FILE

    host = ui.host_view
    created = []
    secret = tmp_path / "private" / "api-password"
    monkeypatch.setattr(host.credentials, "_local_path", lambda: secret)
    monkeypatch.setattr(secret_store, "default_backend_factory", lambda: FailingKeyring())
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (None, 307))
    monkeypatch.setattr(host.sunshine, "create_user", lambda user, password: created.append((user, password)) or (True, ""))
    credentials = host._create_sunshine_credentials()
    assert credentials is not None and created == [credentials]
    # Kept before Sunshine got it, readable only by this user.
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert credentials[1] in secret.read_text()
    assert host.credentials.status().location == LOCATION_FILE
    assert host._password_state() != "create"


def test_a_locked_keyring_never_gets_an_unrecoverable_user(ui, monkeypatch):
    from big_remote_play.utils import secret_store

    host = ui.host_view
    created = []
    monkeypatch.setattr(secret_store, "default_backend_factory", lambda: FailingKeyring(secret_store.SecretStoreTimeout("locked")))
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (None, 307))
    monkeypatch.setattr(host.sunshine, "create_user", lambda user, password: created.append(user) or (True, ""))
    assert host._create_sunshine_credentials() is None
    assert created == []


def test_a_keyring_that_refuses_to_save_never_gets_a_sunshine_user(ui, monkeypatch):
    """Cancelling the keyring's own creation prompt: lookups answer, saving fails.

    Measured on Big GNOME and BigLinux KDE live sessions: the password must be
    in the keyring before Sunshine gets it, or nobody could recover it.
    """
    from big_remote_play.utils import secret_store
    from big_remote_play.utils.secret_store import InMemorySecretBackend

    class SavesNothing(InMemorySecretBackend):
        def store(self, key, value, label):
            raise secret_store.SecretStoreUnavailable("Prompt dismissed")

    host = ui.host_view
    created = []
    monkeypatch.setattr(secret_store, "default_backend_factory", lambda: SavesNothing())
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (None, 307))
    monkeypatch.setattr(host.sunshine, "create_user", lambda user, password: created.append(user) or (True, ""))
    assert host._create_sunshine_credentials() is None
    assert created == []
    assert host._password_state() == "create"


def test_a_sunshine_that_refuses_the_new_user_leaves_no_password_behind(ui, monkeypatch):
    from big_remote_play.utils.secret_store import SecretStore
    from big_remote_play.utils.sunshine_credentials import SUNSHINE_PASSWORD_KEY

    host = ui.host_view
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (None, 307))
    monkeypatch.setattr(host.sunshine, "create_user", lambda user, password: (False, "refused"))
    assert host._create_sunshine_credentials() is None
    assert SecretStore().lookup(SUNSHINE_PASSWORD_KEY) == ""


@pytest.mark.parametrize("keyring", [True, False])
@pytest.mark.parametrize("answer", [200, 0])
def test_a_lost_answer_never_loses_the_password_of_the_new_user(ui, monkeypatch, tmp_path, keyring, answer):
    from big_remote_play.utils import secret_store
    from big_remote_play.utils.sunshine_credentials import SunshineCredentials

    host = ui.host_view
    secret = tmp_path / "private" / "api-password"
    monkeypatch.setattr(host.credentials, "_local_path", lambda: secret)
    if not keyring:
        monkeypatch.setattr(secret_store, "default_backend_factory", lambda: FailingKeyring())
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (None, answer if auth else 307))
    monkeypatch.setattr(host.sunshine, "create_user", lambda user, password: (False, "timed out"))
    credentials = host._create_sunshine_credentials()
    assert credentials is not None and host.credentials.get() == credentials
    reopened = SunshineCredentials(host._get_sunshine_conf_path, local_path=lambda: secret)
    assert reopened.get() == credentials  # also the next time the app opens


def test_a_keyring_prompt_still_open_is_tried_again_later(ui, monkeypatch):
    from big_remote_play.utils import secret_store

    host = ui.host_view
    created = []
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (None, 307))
    monkeypatch.setattr(host.sunshine, "create_user", lambda user, password: created.append(user) or (True, ""))
    monkeypatch.setattr(secret_store.SecretStore, "store", lambda self, *a, **k: (_ for _ in ()).throw(secret_store.SecretStoreTimeout("prompting")))
    assert host._create_sunshine_credentials() is None
    assert created == [] and not getattr(host, "_credentials_need_keyring", False)
    assert host._password_state() == "locked"  # with "Try the keyring again"
    stores = []
    monkeypatch.setattr(secret_store.SecretStore, "store", lambda self, *a, **k: stores.append(1))
    assert host._create_sunshine_credentials() is None and stores == []  # no new prompt by itself
    host._retry_keyring()
    assert host._create_sunshine_credentials() is not None and created == ["sunshine"]


@pytest.mark.parametrize("status,keyring_works", [(401, True), (200, True), (0, True), (401, False)])
def test_an_existing_sunshine_user_is_never_replaced(ui, monkeypatch, status, keyring_works):
    from big_remote_play.utils import secret_store

    host = ui.host_view
    created = []
    if not keyring_works:
        monkeypatch.setattr(secret_store, "default_backend_factory", lambda: FailingKeyring())
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (None, status))
    monkeypatch.setattr(host.sunshine, "create_user", lambda user, password: created.append(user) or (True, ""))
    assert host._create_sunshine_credentials() is None
    assert created == []


# ── one request, one modal ─────────────────────────────────────────────────


def test_a_request_being_checked_is_not_announced_again(host):
    """Sunshine lists a request for ~10 s while the device checks a wrong PIN."""
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    slow = []
    host.fake.send_pin = lambda pin, name=None, auth=None, pairing_id=None: slow.append(pin) or PinResult(False, 200, "The PIN did not match.")
    host.sunshine.send_pin = host.fake.send_pin
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    first = host._pair_dialog
    first.entry.set_text("9999")
    first.entry.emit("entry-activated")
    assert wait_for(lambda: host._pair_dialog is None)
    check(host)  # Sunshine still lists ID_A
    wait_for(lambda: False, timeout=0.3)
    assert host._pair_dialog is None
    assert not host.pair_requests_group.get_visible()


def test_after_answering_the_next_waiting_device_is_asked(host):
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30"), PendingPairing(ID_B, "Laptop", "192.168.1.31")]
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    assert host._pair_dialog.request.pairing_id == ID_A
    host._pair_dialog.entry.set_text("1234")
    host._pair_dialog.entry.emit("entry-activated")
    assert wait_for(lambda: host._pair_dialog is not None and host._pair_dialog.request.pairing_id == ID_B)
    assert wait_for(lambda: host.fake.sent == [("1234", "Living room", ID_A)])


def test_not_now_keeps_the_request_on_the_page_without_reopening(host):
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    check(host)
    assert wait_for(lambda: host._pair_dialog is not None)
    host._pair_dialog.close()
    assert wait_for(lambda: host._pair_dialog is None)
    check(host)
    wait_for(lambda: False, timeout=0.2)
    assert host._pair_dialog is None and host.pair_requests_group.get_visible()
    assert "Living room is waiting" in host.pair_status_label.get_label()
    host.show_waiting_request()  # the notification's action brings it back
    assert host._pair_dialog is not None and host._pair_dialog.request.pairing_id == ID_A


def test_tracker_never_reannounces_an_answered_request():
    tracker = RequestTracker()
    request = [PendingPairing(ID_A, "Laptop", "10.0.0.2")]
    tracker.update(request)
    tracker.forget(ID_A)
    assert tracker.update(request).new == ()
    assert tracker.update([]).gone == ()  # answered, so not "stopped waiting" either
    assert [item.pairing_id for item in tracker.update(request).new] == [ID_A]  # only a new snapshot after it left


def test_a_new_request_clears_the_result_of_an_earlier_attempt(host):
    host._set_pair_feedback("The PIN did not match.", error=True)
    host.fake.pending = [PendingPairing(ID_A, "Living room", "192.168.1.30")]
    check(host)
    assert wait_for(lambda: "Living room is waiting" in host.pair_status_label.get_label())
    assert not host.pair_status_label.has_css_class("error")


def test_a_password_already_in_the_keyring_becomes_sunshines_first_user(host, monkeypatch):
    """The keyring finished saving after its own prompt; Sunshine still has no user."""
    created = []
    state = {"user": False}
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: ([], 200) if state["user"] else (None, 307))

    def create(user, password):
        created.append((user, password))
        state["user"] = True
        return True, ""

    monkeypatch.setattr(host.sunshine, "create_user", create)
    check(host)
    assert created == [("admin", "secret")]
    assert not host.sunshine_password_row.get_visible()


def test_sharing_is_not_claimed_while_sunshine_does_not_answer(host, monkeypatch):
    """Seen on Big GNOME: the process ran, no port was open, the page said "Sharing"."""
    monkeypatch.setattr(host.sunshine, "running_app_id", lambda: None)
    monkeypatch.setattr(host.sunshine, "_api_is_reachable", lambda: False)
    host.sync_ui_state()
    check(host)
    assert host.overview_state_label.get_label() == "Sharing"  # one reading may be the start-up
    check(host)
    assert host.overview_state_label.get_label() == "Not responding"
    assert "not answering" in host.overview_status_label.get_label()
    monkeypatch.setattr(host.sunshine, "_api_is_reachable", lambda: True)
    check(host)
    assert host.overview_state_label.get_label() == "Sharing"


def test_a_sharing_without_any_picture_is_said_with_a_restart(host, monkeypatch):
    """Seen on a hybrid Intel/NVIDIA notebook: Sunshine served, but every encoder had failed."""
    from big_remote_play.host.cursor_check import CursorReport

    restarted = []
    monkeypatch.setattr(host, "stop_hosting", lambda *a: restarted.append(True))
    host.sync_ui_state()
    host._show_cursor_report(CursorReport(no_picture=True))
    assert host.picture_row.get_visible() and host.attention_group.get_visible()
    host._restart_sharing()
    assert restarted == [True] and host._restart_after_stop
    host._restart_after_stop = False


def test_upkeep_settles_which_password_is_right(ui, monkeypatch):
    """An older version left a password file beside a newer password in the keyring."""
    from big_remote_play.utils.secret_store import SecretStore
    from big_remote_play.utils.sunshine_credentials import SUNSHINE_PASSWORD_KEY, default_local_password_path, save_sunshine_credentials, write_local_credentials

    host = ui.host_view
    save_sunshine_credentials("sunshine", "new", conf_path=host._get_sunshine_conf_path())
    write_local_credentials(default_local_password_path(), "sunshine", "old")
    host.credentials.retry()  # read again, as in a new session
    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: ([], 200) if auth == ("sunshine", "new") else (None, 401))
    assert host._pairing_upkeep()[1:3] == ("", None)  # the file's was refused: the keyring's is next
    assert host._pairing_upkeep()[1:3] == ("", [])
    assert SecretStore().lookup(SUNSHINE_PASSWORD_KEY) == "new"
    assert not default_local_password_path().exists()


def test_pin_goes_again_with_second_password(ui, monkeypatch):
    """A Sunshine that lists no requests settles the two passwords by the PIN it accepts."""
    from big_remote_play.host.sunshine_manager import PinResult
    from big_remote_play.utils.secret_store import SecretStore
    from big_remote_play.utils.sunshine_credentials import SUNSHINE_PASSWORD_KEY, default_local_password_path, save_sunshine_credentials, write_local_credentials

    host = ui.host_view
    save_sunshine_credentials("sunshine", "new", conf_path=host._get_sunshine_conf_path())
    write_local_credentials(default_local_password_path(), "sunshine", "old")
    host.credentials.retry()
    sent = []

    def send_pin(pin, name="", auth=None, pairing_id=None):
        sent.append((pin, auth[1]))
        return PinResult(True, 200, "") if auth[1] == "new" else PinResult(False, 401, "")

    monkeypatch.setattr(host.sunshine, "pending_pairings", lambda auth=None: (None, 404))
    monkeypatch.setattr(host.sunshine, "discard_abandoned_pairings", lambda auth: False)
    monkeypatch.setattr(host.sunshine, "send_pin", send_pin)
    monkeypatch.setattr(host, "_pairing_blocked", lambda outcome: False)
    monkeypatch.setattr(host, "is_hosting", True)
    host.pair_entry.set_text("1234")
    host.pair_with_entered_pin()
    assert wait_for(lambda: len(sent) == 2 and not host._pairing_busy)
    assert sent == [("1234", "old"), ("1234", "new")]
    assert ui.get_visible_dialog() is None
    assert SecretStore().lookup(SUNSHINE_PASSWORD_KEY) == "new"
    assert not default_local_password_path().exists()
