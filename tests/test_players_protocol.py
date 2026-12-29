"""The contract shared with the Android application, from the vectors both programs run."""

import json
from pathlib import Path

import pytest

from big_remote_play.players import protocol

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "players-protocol.json").read_text(encoding="utf-8"))


def test_every_message_survives_the_wire():
    seen = set()
    for message in VECTORS["valid"]:
        frame = protocol.encode(message)
        assert protocol.frame_length(frame[:4]) == len(frame) - 4
        assert protocol.decode(frame[4:]) == message
        seen.add(message["t"])
    assert seen == set(protocol.MESSAGES), "each message type has a case"


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda case: case["why"])
def test_a_malformed_message_is_refused(case):
    with pytest.raises(protocol.ProtocolError):
        protocol.decode(json.dumps(case["message"]).encode())


def test_what_only_a_newer_version_knows_is_skipped():
    for message in VECTORS["unknown_types"]:
        assert protocol.decode(json.dumps(message).encode()) is None


def test_damaged_frames_are_refused():
    for body in [*(text.encode() for text in VECTORS["bad_json"]), b"\xff\xfe", b"[" * 100_000, b'{"t":"group.invite","id":"' + b"0" * 32 + b'","name":"\\ud800"}']:
        with pytest.raises(protocol.ProtocolError):
            protocol.decode(body)
    for header in (b"\x00\x00\x00\x00", b"\x00\x02\x00\x01", b"\xff\xff\xff\xff"):
        with pytest.raises(protocol.ProtocolError):
            protocol.frame_length(header)


def test_a_device_is_its_certificate():
    certificate = protocol.certificate_bytes(VECTORS["certificate"]["base64"])
    assert protocol.device_id(certificate) == VECTORS["certificate"]["device"]
    for text in ("", "not base64!", "AAAA"):
        with pytest.raises(protocol.ProtocolError):
            protocol.certificate_bytes(text)


def test_both_sides_compute_the_same_answers():
    for case in VECTORS["safety_codes"]:
        assert protocol.safety_code(case["one"], case["other"]) == case["code"]
    for case in VECTORS["versions"]:
        assert protocol.common_version(case["theirs"], case["oldest"]) == case["common"]
    for case in VECTORS["offers"]:
        assert protocol.offers(case["my_rank"], case["my_id"], case["their_rank"], case["their_id"]) is case["offers"]
    for case in VECTORS["names"]:
        assert protocol.clean_name(case["from"]) == case["clean"]
    for case in VECTORS["texts"]:
        assert protocol.clean_text(case["from"]) == case["clean"]


def test_invitations_round_trip_and_damaged_ones_are_refused():
    known = VECTORS["invites"]
    invite = protocol.Invite.from_uri(known["uri"])
    assert (invite.id, invite.secret, invite.device, invite.name, list(invite.addresses), invite.expires) == tuple(known[key] for key in ("id", "secret", "device", "name", "addresses", "expires"))
    assert invite.to_uri() == known["uri"]
    # Pasted from a message that broke the line.
    assert protocol.Invite.from_uri(known["uri"][:40] + "\n " + known["uri"][40:]) == invite
    for text in (*known["refused"], known["uri"][:-9], "x" * 5000):
        with pytest.raises(protocol.ProtocolError):
            protocol.Invite.from_uri(text)


def test_only_private_addresses_are_dialed():
    for address in VECTORS["addresses"]["accepted"]:
        host, port = protocol.split_address(address)
        assert protocol.join_address(host, port) == address
    for address in VECTORS["addresses"]["refused"]:
        assert protocol.split_address(address) is None, address
