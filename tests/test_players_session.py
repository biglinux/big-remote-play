"""Players' devices talking to each other: trust, messages, groups and calls, over real connections."""

import json
import socket
import sqlite3
import ssl
import threading
import time

import pytest

from big_remote_play.players import calls, protocol, session, store
from big_remote_play.utils.secret_store import InMemorySecretBackend, SecretStore
from players_lab import Device, FakeMedia, befriend, invitation, until


@pytest.fixture
def lab(tmp_path):
    devices = []

    def make(name, **options):
        device = Device(tmp_path / f"{name}-{len(devices)}", name, **options).start()
        devices.append(device)
        return device

    yield make
    for device in devices:
        device.stop()


@pytest.fixture
def pair(lab):
    ana, bia = lab("Ana"), lab("Bia")
    befriend(ana, bia)
    return ana, bia


# Trust


def test_an_invitation_makes_two_friends_who_saw_the_same_code(lab):
    ana, bia = lab("Ana"), lab("Bia")
    mine, theirs = befriend(ana, bia)
    assert mine == theirs
    assert ana.players.overview.player(bia.id).player.name == "Bia"
    assert bia.players.overview.player(ana.id).player.device == "Ana's device"


def refusal(guest, uri):
    done = []
    guest.players.accept_invite(uri, lambda *_: None, lambda device, reason: done.append((device, reason)))
    until(lambda: done)
    assert done[0][0] == ""
    assert not guest.players.overview.players
    return done[0][1]


def test_an_invitation_works_once(lab):
    ana, bia, caio = lab("Ana"), lab("Bia"), lab("Caio")
    uri = invitation(ana)
    done = []
    bia.players.accept_invite(uri, lambda *_: None, lambda *result: done.append(result))
    until(lambda: ana.asked)
    assert refusal(caio, uri) == "used"
    ana.players.answer_pair(bia.id, False)
    until(lambda: done)
    assert done == [("", "declined")]
    assert not ana.players.overview.players


def test_an_old_invitation_is_refused(lab, monkeypatch):
    ana, bia = lab("Ana"), lab("Bia")
    monkeypatch.setattr(session, "INVITE_SECONDS", 0)
    assert refusal(bia, invitation(ana)) == "expired"
    assert not ana.asked


def test_an_invitation_carries_the_address_of_the_vpn_joined_meanwhile(lab, monkeypatch):
    events, kernel = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    monkeypatch.setattr(session, "address_events", lambda: events)
    monkeypatch.setattr(session, "SETTLE_SECONDS", 0)
    ana = lab("Ana")
    ana.players._find_addresses = lambda: ("100.64.0.9",)
    with kernel:
        kernel.send(b"address")
        until(lambda: ana.players.overview.addresses == ("100.64.0.9",))
    assert protocol.Invite.from_uri(invitation(ana)).addresses == (f"100.64.0.9:{ana.players.overview.port}",)


def test_a_slow_look_does_not_bring_an_old_address_back(lab):
    ana = lab("Ana")
    slow, answers = threading.Event(), iter(["100.64.0.1", "100.64.0.9"])

    def look():
        address = next(answers)
        if address == "100.64.0.1":
            slow.wait(5)
        return (address,)

    ana.players._find_addresses = look
    ana.players.network_changed()
    ana.players.network_changed()
    time.sleep(0.2)
    slow.set()
    until(lambda: ana.players.overview.addresses == ("100.64.0.9",))
    time.sleep(0.2)
    assert ana.players.overview.addresses == ("100.64.0.9",)


def test_a_failed_look_keeps_the_known_addresses(lab):
    ana = lab("Ana")
    looks = []
    ana.players._find_addresses = lambda: looks.append(1)
    for count in (1, 2):  # the second look starts once the first was applied
        ana.players.network_changed()
        until(lambda count=count: len(looks) == count)
    assert protocol.Invite.from_uri(invitation(ana)).addresses == (f"127.0.0.1:{ana.players.overview.port}",)


def test_a_revoked_or_altered_invitation_is_refused(lab):
    ana, bia = lab("Ana"), lab("Bia")
    invite = protocol.Invite.from_uri(invitation(ana))
    forged = protocol.Invite(invite.id, "guess", invite.device, invite.name, invite.addresses, invite.expires)
    assert refusal(bia, forged.to_uri()) == "unknown"
    ana.players.revoke(invite.id)
    assert refusal(bia, invite.to_uri()) == "unknown"
    assert not ana.asked


def test_another_device_at_the_address_gets_no_secret(lab):
    ana, bia, caio = lab("Ana"), lab("Bia"), lab("Caio")
    invite = protocol.Invite.from_uri(invitation(ana))
    elsewhere = protocol.Invite.from_uri(invitation(caio))
    swapped = protocol.Invite(invite.id, invite.secret, invite.device, invite.name, elsewhere.addresses, invite.expires)
    assert refusal(bia, swapped.to_uri()) == "interrupted"
    assert not caio.asked


def test_another_device_at_a_friends_address_is_not_taken_for_the_friend(pair, tmp_path):
    ana, bia = pair
    bia.stop()
    impostor = Device(tmp_path / "impostor", "Bia")
    impostor.players._wanted_port = bia.players._wanted_port
    impostor.start()
    try:
        assert impostor.players.overview.port == bia.players._wanted_port
        ana.players.write(bia.id, "only for Bia")
        ana.players.network_changed()
        until(lambda: ana.players.overview.player(bia.id).problem == "no-route")
        assert not impostor.arrived
        assert not ana.online(bia)
    finally:
        impostor.stop()


def test_a_removed_player_cannot_come_back_without_an_invitation(pair):
    ana, bia = pair
    ana.players.remove_player(bia.id)
    until(lambda: not ana.players.overview.players and bia.players.overview.player(ana.id).problem == "removed")
    bia.players.write(ana.id, "still there?")
    until(lambda: bia.texts(ana.id))
    bia.players.network_changed()
    time.sleep(0.3)
    assert not ana.arrived
    assert bia.messages(ana.id)[0].state == "waiting"


def test_a_blocked_player_is_shut_out_until_unblocked(pair):
    ana, bia = pair
    ana.players.block(bia.id, True)
    until(lambda: not bia.online(ana))
    ana.players.write(bia.id, "not sent")
    assert ana.texts(bia.id) == []
    ana.players.block(bia.id, False)
    until(lambda: ana.online(bia))


# Messages


def test_a_message_arrives_once_and_is_confirmed(pair):
    ana, bia = pair
    text = "Olá 👋🏽 שלום\n<b>not bold</b>"
    ana.players.write(bia.id, text)
    until(lambda: bia.arrived and ana.messages(bia.id)[0].state == "delivered")
    assert [message.text for message in bia.arrived] == [text]
    assert bia.players.overview.unread == {ana.id: 1}
    bia.players.write(ana.id, "Oi", reply_to=bia.arrived[0].id)
    until(lambda: ana.arrived)
    assert ana.arrived[0].reply_to == bia.arrived[0].id
    bia.players.mark_seen(ana.id)
    until(lambda: not bia.players.overview.unread)


def test_messages_wait_for_a_device_that_is_away(pair):
    ana, bia = pair
    bia.stop()
    until(lambda: not ana.online(bia))
    for number in range(3):
        ana.players.write(bia.id, f"message {number}")
    until(lambda: len(ana.messages(bia.id)) == 3)
    assert {message.state for message in ana.messages(bia.id)} == {"waiting"}
    ana.stop()
    ana.start()
    bia.start()
    until(lambda: len(bia.texts(ana.id)) == 3 and all(message.state == "delivered" for message in ana.messages(bia.id)), 15)
    assert bia.texts(ana.id) == ["message 0", "message 1", "message 2"]


def test_a_long_absence_loses_and_reorders_nothing(pair):
    ana, bia = pair
    bia.stop()
    until(lambda: not ana.online(bia))
    said = [f"message {number}" for number in range(store.MAX_QUEUED - 1)]
    for text in said:
        ana.players.write(bia.id, text)
    until(lambda: ana.messages(bia.id)[-1].text == said[-1], 30)
    bia.start()
    until(lambda: ana.online(bia), 15)
    ana.players.write(bia.id, "and one more")
    until(lambda: len(bia.arrived) > len(said), 30)
    assert [message.text for message in bia.arrived] == [*said, "and one more"]
    until(lambda: {message.state for message in ana.messages(bia.id)} == {"delivered"})


# Groups


@pytest.fixture
def group(lab):
    ana, bia, caio = lab("Ana"), lab("Bia"), lab("Caio")
    befriend(ana, bia)
    befriend(ana, caio)
    ana.players.create_group("Friday", [bia.id, caio.id])
    for guest in (bia, caio):
        until(lambda guest=guest: guest.players.overview.groups)
        guest.players.answer_group(guest.players.overview.groups[0].id, True)
    until(lambda: ana.players.overview.groups and len(ana.players.overview.groups[0].members) == 3)
    until(lambda: all(len(each.players.overview.groups[0].members) == 3 for each in (bia, caio)))
    return ana, bia, caio, ana.players.overview.groups[0].id


def test_a_group_passes_messages_on_between_people_who_are_not_friends(group):
    _ana, bia, caio, party = group
    bia.players.write(party, "hi all")
    until(lambda: caio.arrived)
    assert (caio.arrived[0].author, caio.arrived[0].author_name, caio.arrived[0].conversation) == (bia.id, "Bia", party)
    until(lambda: bia.messages(party)[0].state == "delivered")


def test_a_removed_member_neither_reads_nor_writes(group):
    ana, bia, caio, party = group
    ana.players.remove_from_group(party, caio.id)
    until(lambda: caio.players.overview.group(party).state == "ended")
    bia.players.write(party, "without Caio")
    until(lambda: ana.arrived)
    caio.players.write(party, "let me in")
    time.sleep(0.2)
    assert not caio.arrived
    assert [message.text for message in ana.arrived] == ["without Caio"]


def test_a_removed_member_can_be_invited_again(group):
    ana, bia, caio, party = group
    bia.players.write(party, "before")
    until(lambda: caio.arrived)
    ana.players.remove_from_group(party, caio.id)
    until(lambda: caio.players.overview.group(party).state == "ended")
    ana.players.invite_to_group(party, [caio.id])
    until(lambda: caio.players.overview.group(party).state == "invited")
    caio.players.answer_group(party, False)
    until(lambda: caio.players.overview.group(party).state == "ended")
    ana.players.invite_to_group(party, [caio.id])
    until(lambda: caio.players.overview.group(party).state == "invited")
    caio.players.answer_group(party, True)
    until(lambda: caio.players.overview.group(party).state == "joined")
    assert caio.texts(party) == ["before"], "what was said while in the group stays"


def test_a_member_removed_while_away_is_invited_again(group):
    ana, _bia, caio, party = group
    caio.stop()
    until(lambda: not ana.online(caio))
    ana.players.remove_from_group(party, caio.id)
    ana.players.invite_to_group(party, [caio.id])
    caio.start()
    until(lambda: caio.players.overview.group(party).state == "invited", 15)
    caio.players.answer_group(party, True)
    until(lambda: caio.players.overview.group(party).state == "joined")
    ana.players.write(party, "welcome back")
    until(lambda: caio.arrived)


def test_blocking_withdraws_an_invitation_to_a_group(pair):
    ana, bia = pair
    ana.players.create_group("Friday", [bia.id])
    until(lambda: bia.players.overview.groups)
    party = bia.players.overview.groups[0].id
    ana.players.block(bia.id, True)
    bia.players.answer_group(party, True)
    ana.players.block(bia.id, False)
    until(lambda: bia.players.overview.group(party) is None, 20)
    assert [member["id"] for member in ana.players.overview.group(party).members] == [ana.id]


def invited(keeper, guest):
    """A new group of ``keeper`` that asks ``guest`` to join."""
    keeper.players.create_group("Friday", [guest.id])
    until(lambda: guest.players.overview.groups)
    return guest.players.overview.groups[0].id


def apart(first, second):
    """``first`` goes away and ``second`` notices."""
    first.stop()
    until(lambda: not second.online(first))


def reach(sender, receiver):
    """What was announced at the connection came before this message."""
    sender.players.write(receiver.id, "still here?")
    until(lambda: receiver.arrived, 15)
    receiver.arrived.clear()


def test_a_refused_group_does_not_ask_again(pair):
    ana, bia = pair
    party = invited(ana, bia)
    apart(ana, bia)
    bia.players.answer_group(party, False)
    until(lambda: not bia.players.overview.groups)
    bia.stop()
    bia.start()
    ana.start()
    reach(ana, bia)
    assert not bia.players.overview.groups
    ana.players.invite_to_group(party, [bia.id])
    until(lambda: bia.players.overview.group(party))


def test_a_refusal_lost_on_the_way_is_told_again(pair):
    ana, bia = pair
    party = invited(ana, bia)
    connection = bia.players._link._connections[ana.id]
    connection.send = lambda _message: True  # the other computer sleeps and nobody noticed yet
    bia.players.answer_group(party, False)
    until(lambda: not bia.players.overview.groups)
    bia.players._loop.call_soon_threadsafe(bia.players._link._drop, connection, "lost")
    reach(ana, bia)
    assert not bia.players.overview.groups
    ana.players.invite_to_group(party, [bia.id])
    until(lambda: bia.players.overview.group(party))


def test_a_withdrawn_invitation_leaves_no_refusal(pair):
    ana, bia = pair
    party = invited(ana, bia)
    apart(bia, ana)
    ana.stop()
    bia.start()
    bia.players.answer_group(party, False)
    until(lambda: not bia.players.overview.groups)
    bia.stop()
    ana.start()
    ana.players.block(bia.id, True)
    ana.players.block(bia.id, False)
    bia.start()
    reach(ana, bia)
    ana.players.invite_to_group(party, [bia.id])
    until(lambda: bia.players.overview.group(party))


def test_a_member_who_left_hears_of_a_new_invitation(group):
    ana, bia, _caio, party = group
    apart(ana, bia)
    bia.players.leave_group(party)
    until(lambda: not bia.players.overview.groups)
    bia.stop()
    ana.start()
    ana.players.remove_from_group(party, bia.id)
    ana.players.invite_to_group(party, [bia.id])
    bia.start()
    until(lambda: (known := bia.players.overview.group(party)) and known.state == "invited", 15)


def test_a_group_left_while_its_keeper_is_away_loses_the_member(group):
    ana, bia, _caio, party = group
    apart(ana, bia)
    bia.players.leave_group(party)
    ana.start()
    until(lambda: len(ana.players.overview.group(party).members) == 2, 15)
    assert not bia.players.overview.groups


def test_a_group_entered_with_an_older_version_is_kept(group):
    ana, bia, _caio, party = group
    apart(bia, ana)
    kept = store.Store(bia.players._folder / "players.db")
    kept.refuse(party, ana.id)
    kept.close()
    bia.start()
    reach(ana, bia)
    assert bia.players.overview.group(party).state == "joined"
    assert len(ana.players.overview.group(party).members) == 3


def test_conversations_of_the_first_version_open(tmp_path):
    path = tmp_path / "players.db"
    first = store.Store(path)
    first.save_group(store.Group("party", "Friday", "keeper", 1, "joined", ()))
    first.close()
    with sqlite3.connect(path) as file:
        file.execute("DROP TABLE refusals")
    file.close()
    kept = store.Store(path)
    kept.refuse("other", "keeper")
    assert kept.group("party").name == "Friday"
    assert kept.refused("keeper") == ["other"]
    kept.close()


def test_a_message_without_room_says_so_each_time(pair, monkeypatch):
    ana, bia = pair
    bia.stop()
    until(lambda: not ana.online(bia))
    monkeypatch.setattr("big_remote_play.players.store.MAX_QUEUED", 1)
    ana.players.write(bia.id, "waits")
    ana.players.write(bia.id, "does not fit")
    until(lambda: ana.full == [bia.id])
    ana.players.write_again(ana.messages(bia.id)[1].seq)
    until(lambda: ana.full == [bia.id, bia.id])
    assert [message.state for message in ana.messages(bia.id)] == ["waiting", "failed"]


def test_nobody_left_in_the_group_is_no_full_queue(group, monkeypatch):
    ana, bia, caio, party = group
    monkeypatch.setattr("big_remote_play.players.store.MAX_QUEUED", 0)
    ana.players.write(party, "too soon")
    until(lambda: ana.full == [party])
    for guest in (bia, caio):
        ana.players.remove_from_group(party, guest.id)
    until(lambda: len(ana.players.overview.group(party).members) == 1)
    ana.players.write_again(ana.messages(party)[0].seq)
    until(lambda: ana.messages(party)[0].state == "delivered")
    assert ana.full == [party]


def test_starting_over_ends_the_groups_of_the_old_key(group):
    ana, _bia, _caio, party = group
    ana.players.write(party, "before")
    ana.stop()
    keyring = SecretStore(InMemorySecretBackend())
    ana.players._make_keyring = lambda **_: keyring
    ana.players.start()
    until(lambda: ana.players.overview.error == session.KEY_MISSING)
    until(lambda: not ana.players.running)
    ana.players.start_over()
    until(lambda: ana.players.overview.state == "on", 30)
    assert ana.players.overview.group(party).state == "ended"
    assert ana.texts(party) == ["before"]
    kept = []
    ana.players.write(party, "anyone?", kept=kept.append)
    until(lambda: kept)
    assert kept == [False]


def test_nothing_is_written_to_a_group_whose_keeper_is_blocked(group):
    ana, bia, _caio, party = group
    bia.players.block(ana.id, True)
    until(lambda: bia.players.overview.player(ana.id).player.blocked)
    kept = []
    bia.players.write(party, "anyone?", kept=kept.append)
    until(lambda: kept)
    assert kept == [False]


def test_a_stored_message_is_never_said_to_be_lost(pair, monkeypatch):
    ana, bia = pair
    kept = []
    monkeypatch.setattr(ana.players._store, "set_state", lambda *_: (_ for _ in ()).throw(sqlite3.OperationalError("disk full")))
    ana.players.write(bia.id, "once", kept=kept.append)
    until(lambda: kept)
    assert kept == [True]


def test_an_invitation_to_a_group_outlives_a_restart(pair):
    ana, bia = pair
    ana.players.create_group("Friday", [bia.id])
    until(lambda: bia.players.overview.groups)
    party = bia.players.overview.groups[0].id
    ana.stop()
    bia.players.answer_group(party, True)
    ana.start()
    until(lambda: bia.players.overview.group(party).state == "joined", 15)


def test_a_member_away_for_too_long_does_not_silence_the_group(group, monkeypatch):
    ana, bia, caio, party = group
    caio.stop()
    until(lambda: not ana.online(caio))
    monkeypatch.setattr("big_remote_play.players.store.MAX_QUEUED", 2)
    for number in range(3):
        ana.players.write(party, f"ana {number}")
        bia.players.write(party, f"bia {number}")
        until(lambda number=number: len(bia.arrived) == len(ana.arrived) == number + 1)
    until(lambda: len([message for message in ana.messages(party) if message.state == "missed"]) == 2)
    caio.start()
    until(lambda: len(caio.arrived) == 2, 15)


def test_what_a_removed_member_did_not_get_is_settled(group):
    ana, bia, caio, party = group
    caio.stop()
    until(lambda: not ana.online(caio))
    ana.players.write(party, "to both")
    until(lambda: bia.arrived)
    until(lambda: ana.messages(party)[0].state == "partly")
    ana.players.remove_from_group(party, caio.id)
    until(lambda: ana.messages(party)[0].state == "delivered")


def test_what_waited_for_a_blocked_player_was_not_sent(pair):
    ana, bia = pair
    bia.stop()
    until(lambda: not ana.online(bia))
    ana.players.write(bia.id, "are you there?")
    ana.players.block(bia.id, True)
    until(lambda: ana.messages(bia.id)[0].state == "failed")
    ana.players.block(bia.id, False)
    ana.players.write_again(ana.messages(bia.id)[0].seq)
    bia.start()
    until(lambda: bia.arrived, 15)


def test_a_shorter_time_to_keep_messages_counts_at_once(pair, monkeypatch):
    ana, bia = pair
    ana.players.write(bia.id, "old")
    until(lambda: bia.arrived)
    monkeypatch.setattr("big_remote_play.players.session.now_ms", lambda: time.time_ns() // 1_000_000 + 31 * 86_400_000)
    bia.players._profile_now = lambda: session.Profile("Bia", "device", keep_days=30, discoverable=False)
    bia.players.keep_days_changed()
    until(lambda: not bia.messages(ana.id))


# Calls


def test_a_call_rings_is_answered_and_ends(pair):
    ana, bia = pair
    ana.players.call(bia.id)
    until(lambda: bia.call.state == "ringing")
    assert bia.call.with_name == "Ana"
    assert bia.media is None, "nothing is captured before the call is answered"
    bia.players.accept_call()
    for one in (ana, bia):
        until(lambda one=one: one.call.members and one.call.members[0].link == "connected")
        assert one.media.microphone
    bia.players.set_muted(True)
    until(lambda: ana.call.members[0].muted)
    assert not bia.media.microphone
    ana.players.leave_call()
    until(lambda: bia.call.state == "idle" and ana.call.state == "idle")
    assert bia.call.ended == "ended"
    assert not ana.media.began
    assert not bia.media.began
    assert ana.online(bia), "the conversation goes on"


@pytest.mark.parametrize(("answer", "reason"), [("decline_call", "declined"), ("stop", "unreachable")])
def test_a_call_that_is_not_answered_says_why(pair, answer, reason):
    ana, bia = pair
    ana.players.call(bia.id)
    until(lambda: bia.call.state == "ringing")
    getattr(bia.players, answer)()
    until(lambda: ana.call.state == "idle")
    assert ana.call.ended in (reason, "declined")


def test_a_person_in_a_call_is_busy_for_others(lab):
    ana, bia, caio = lab("Ana"), lab("Bia"), lab("Caio")
    befriend(ana, bia)
    befriend(ana, caio)
    bia.players.call(ana.id)
    until(lambda: ana.call.state == "ringing")
    ana.players.accept_call()
    until(lambda: bia.call.state == "active")
    caio.players.call(ana.id)
    until(lambda: caio.call.ended)
    assert caio.call.ended == "busy"
    assert ana.call.with_name == "Bia"


def test_two_people_who_call_each_other_get_one_call(pair):
    ana, bia = pair
    ana.players.call(bia.id)
    bia.players.call(ana.id)
    until(lambda: ana.call.state == bia.call.state == "active" and ana.call.members and bia.call.members)
    assert ana.call.call == bia.call.call
    until(lambda: ana.call.members[0].link == bia.call.members[0].link == "connected")


def test_the_first_device_to_answer_takes_the_call(lab):
    ana, phone, computer = lab("Ana"), lab("Bia"), lab("Bia")
    befriend(ana, phone)
    befriend(ana, computer)
    ana.players.same_person(computer.id, phone.id)
    ana.players.call(phone.id)
    until(lambda: phone.call.state == computer.call.state == "ringing")
    computer.players.accept_call()
    until(lambda: phone.call.state == "idle" and ana.call.state == "active")
    assert phone.call.ended == "elsewhere"
    assert [member.id for member in ana.call.members] == [computer.id]


def test_a_device_without_the_plugins_still_chats(lab):
    ana, bia = lab("Ana"), lab("Bia", missing=("gst-plugins-bad",))
    befriend(ana, bia)
    assert ana.players.overview.player(bia.id).abilities == {"chat"}
    ana.players.write(bia.id, "hello")
    until(lambda: bia.arrived)
    ana.players.call(bia.id)
    until(lambda: ana.call.ended)
    assert ana.call.ended == "unreachable"


def test_group_members_enter_and_leave_the_same_call(group):
    ana, bia, caio, party = group
    bia.players.call_group(party)
    until(lambda: ana.call.state == caio.call.state == "ringing")
    assert (caio.call.with_name, caio.call.with_device) == ("Friday", "Bia")
    ana.players.accept_call()
    caio.players.accept_call()
    until(lambda: all(sum(member.link == "connected" for member in one.call.members) == 2 for one in (ana, bia, caio)))
    ana.players.leave_call()
    until(lambda: ana.call.state == "idle" and len(caio.call.members) == 1)
    assert caio.call.state == "active", "the group's owner hosts the call without taking part"
    ana.players.call_group(party)
    until(lambda: ana.call.state == "active" and ana.call.call == caio.call.call)
    ana.players.remove_from_group(party, caio.id)
    until(lambda: caio.call.state == "idle")
    assert caio.call.ended == "removed"
    assert not caio.media.began


def test_a_member_whose_program_restarted_enters_the_call_again(group):
    ana, bia, caio, party = group
    ana.players.call_group(party)
    for each in (bia, caio):
        until(lambda each=each: each.call.state == "ringing")
        each.players.accept_call()
    until(lambda: len(ana.call.members) == 2 and all(member.joined for member in ana.call.members))
    going_on = ana.call.call
    bia.players._loop.call_soon_threadsafe(bia.players._client._finish, "lost")
    until(lambda: bia.call.state == "idle")
    bia.players.call_group(party)
    until(lambda: bia.call.state == "active" and bia.call.call == going_on)


def test_a_lost_starter_starts_the_group_call_anew(group):
    ana, bia, caio, party = group
    bia.players.call_group(party)
    until(lambda: ana.call.state == caio.call.state == "ringing")
    first = ana.call.call
    bia.players._loop.call_soon_threadsafe(bia.players._client._finish, "lost")
    until(lambda: bia.call.state == "idle")
    bia.players.call_group(party)
    until(lambda: ana.call.state == caio.call.state == "ringing" and ana.call.call == caio.call.call != first)
    ana.players.accept_call()
    until(lambda: ana.call.state == bia.call.state == "active")


def test_a_silent_connection_is_reported_and_tried_again(pair, monkeypatch):
    ana, bia = pair
    monkeypatch.setattr(calls, "CONNECT_SECONDS", 0.5)
    monkeypatch.setattr(calls, "RETRY_SECONDS", 0.1)
    with monkeypatch.context() as silence:
        silence.setattr(FakeMedia, "signal", lambda *_message: None)
        ana.players.call(bia.id)
        until(lambda: bia.call.state == "ringing")
        bia.players.accept_call()
        for one in pair:
            until(lambda one=one: one.call.members and one.call.members[0].link == "unreachable")
    until(lambda: all(one.call.members[0].link == "connected" for one in pair))


# Presenting


@pytest.fixture
def in_call(pair):
    ana, bia = pair
    ana.players.call(bia.id)
    until(lambda: bia.call.state == "ringing")
    bia.players.accept_call()
    until(lambda: all(one.call.members and one.call.members[0].link == "connected" for one in pair))
    return pair


def test_a_screen_reaches_only_who_asks_to_see_it(in_call):
    ana, bia = in_call
    ana.players.open_screen(list)
    until(lambda: ana.media.screen)
    assert bia.call.presenter == "", "a preview is private"
    ana.players.present(None)
    until(lambda: bia.call.presenter == ana.id)
    assert ana.media.viewers == frozenset()
    bia.players.watch(True)
    until(lambda: ana.call.viewers == (bia.id,))
    assert ana.media.viewers == {bia.id}
    ana.players.stop_presenting()
    until(lambda: bia.call.presenter == "" and not bia.call.watching)
    assert not ana.media.screen
    assert ana.call.state == bia.call.state == "active", "the call goes on"


def test_who_was_left_out_cannot_watch(in_call):
    ana, bia = in_call
    ana.players.open_screen(list)
    ana.players.present([])
    until(lambda: bia.call.presenter == ana.id)
    bia.players.watch(True)
    time.sleep(0.2)
    assert ana.media.viewers == frozenset()


def test_someone_is_left_out_while_the_host_cannot_be_reached(in_call):
    ana, bia = in_call
    bia.players.open_screen(list)
    bia.players.present(None)
    until(lambda: ana.call.presenter == bia.id)
    ana.players.watch(True)
    until(lambda: bia.media.viewers == {ana.id})
    bia.players._link.send = lambda _device, _message: False
    bia.players.present([])
    until(lambda: bia.media.viewers == frozenset())


def test_one_person_presents_at_a_time(in_call):
    ana, bia = in_call
    ana.players.open_screen(list)
    ana.players.present(None)
    until(lambda: bia.call.presenter == ana.id)
    bia.players.open_screen(list)
    bia.players.present(None)
    until(lambda: ana.call.presenter == bia.id and bia.call.presenting)
    assert not ana.media.screen and not ana.call.presenting
    ana.players.stop_presenting()  # late: it ends only what this person shows
    ana.players.watch(True)
    until(lambda: bia.call.viewers == (ana.id,))
    assert bia.call.presenting and bia.media.screen


def test_a_screen_shown_again_is_chosen_again(in_call):
    ana, bia = in_call
    ana.players.open_screen(list)
    ana.players.present(None)
    until(lambda: bia.call.presenter == ana.id)
    bia.players.watch(True)
    until(lambda: ana.media.viewers == {bia.id})
    bia.players.open_screen(list)
    bia.players.present(None)
    until(lambda: bia.call.presenting and ana.call.presenter == bia.id)
    ana.players.open_screen(list)
    ana.players.present(None)
    until(lambda: ana.call.presenting and bia.call.presenter == ana.id)
    assert not bia.call.watching
    assert ana.call.viewers == () and ana.media.viewers == frozenset()


def test_a_capture_that_ends_by_itself_stops_presenting(in_call):
    ana, bia = in_call
    ana.players.open_screen(list)
    ana.players.present(None)
    until(lambda: bia.call.presenter == ana.id)
    ana.players._do(ana.players.source_ended, "screen", "closed")
    until(lambda: bia.call.presenter == "")
    assert ("screen", "closed") in ana.ended


# Hostile and odd connections


def stranger(device, first, certificate=None):
    """Connect without being known, say ``first`` and return what comes back."""
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    port = device.players.overview.port
    with socket.create_connection(("127.0.0.1", port), 5) as plain, context.wrap_socket(plain) as tls:
        tls.sendall(first)
        tls.settimeout(5)
        try:
            return tls.recv(65536)
        except (ConnectionError, ssl.SSLError):
            return b""


def test_a_stranger_is_told_nothing(lab):
    ana = lab("Ana")
    hello = {"t": "hello", "v": 1, "min": 1, "name": "Mallory", "device": "", "platform": "linux", "port": 1, "caps": [], "rank": 20}
    message = {"t": "msg", "id": "0" * 32, "conv": "direct", "text": "hi", "at": 1}
    for first in (protocol.encode(hello), protocol.encode(message), b"\xff\xff\xff\xff", b"GET / HTTP/1.1\r\n\r\n", protocol.encode({"t": "pair"})):
        assert stranger(ana, first) == b""
    assert not ana.asked
    assert not ana.arrived


def test_a_newer_program_is_told_the_versions_differ(lab):
    ana = lab("Ana")
    invite = protocol.Invite.from_uri(invitation(ana))
    request = {"t": "pair", "v": 9, "min": 9, "invite": invite.id, "secret": invite.secret, "cert": "AA==", "name": "Future", "device": "", "platform": "linux", "port": 1}
    answer = stranger(ana, protocol.encode(request))
    assert json.loads(answer[4:]) == {"t": "pair.no", "reason": "version"}


def test_deleted_messages_leave_the_disk(tmp_path):
    kept = store.Store(tmp_path / "players.db")
    try:
        for erase in (lambda: kept.clear("bia"), lambda: kept.expire(2)):
            kept.add_message(store.ChatMessage(0, "bia", "0" * 32, "", "", "meet at the old bridge", 1, 1, "", store.WAITING), [])
            assert any(b"old bridge" in file.read_bytes() for file in tmp_path.iterdir())
            erase()
            assert not any(b"old bridge" in file.read_bytes() for file in tmp_path.iterdir())
    finally:
        kept.close()


def test_addresses_of_containers_and_public_networks_are_left_out():
    def interface(name, *addresses, flags=("UP",)):
        return {"ifname": name, "flags": list(flags), "addr_info": [{"local": address, "scope": "global"} for address in addresses]}

    payload = json.dumps(
        [
            interface("enp1s0", "192.168.0.2", "8.8.8.8", "2001:4860:4860::8888"),
            interface("tailscale0", "100.100.1.2", "fd7a:115c:a1e0::1"),
            interface("docker0", "172.17.0.1"),
            interface("wlan0", "10.0.0.5", flags=()),
        ]
    )
    assert session.parse_addresses(payload) == ("192.168.0.2", "100.100.1.2", "fd7a:115c:a1e0::1")
