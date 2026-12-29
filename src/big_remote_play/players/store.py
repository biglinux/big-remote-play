"""Players, groups, messages and what still has to be delivered, on this computer only.

One SQLite file per account of the computer, readable by its owner alone. It
belongs to the thread that opened it. A conversation is named by the device or
group it is with, never by an address, so changing networks mixes nothing.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

SCHEMA = 1
MAX_QUEUED = 500  # messages waiting for one device
WAITING, SENT, DELIVERED, FAILED = "waiting", "sent", "delivered", "failed"
PARTLY = "partly"  # some people of the group have it, others still wait
MISSED = "missed"  # sent, but somebody of the group had no room left in the queue
UNREAD, SEEN = "unread", "seen"

_TABLES = """
CREATE TABLE players(id TEXT PRIMARY KEY, name TEXT NOT NULL, device TEXT NOT NULL, platform TEXT NOT NULL,
  person TEXT NOT NULL, certificate BLOB NOT NULL, addresses TEXT NOT NULL, blocked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE groups(id TEXT PRIMARY KEY, name TEXT NOT NULL, owner TEXT NOT NULL, rev INTEGER NOT NULL,
  state TEXT NOT NULL, members TEXT NOT NULL);
CREATE TABLE invitations(group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE, device TEXT NOT NULL,
  PRIMARY KEY(group_id, device));
CREATE TABLE messages(seq INTEGER PRIMARY KEY AUTOINCREMENT, conversation TEXT NOT NULL, id TEXT NOT NULL,
  author TEXT NOT NULL, author_name TEXT NOT NULL, text TEXT NOT NULL, at INTEGER NOT NULL, stored INTEGER NOT NULL,
  reply_to TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(conversation, author, id));
CREATE INDEX messages_by_conversation ON messages(conversation, seq);
CREATE TABLE outbox(device TEXT NOT NULL, seq INTEGER NOT NULL REFERENCES messages(seq) ON DELETE CASCADE,
  PRIMARY KEY(device, seq));
CREATE TABLE quiet(conversation TEXT PRIMARY KEY);
"""
# Files of schema 1 may lack it, and a program that does not know it can still use the file.
_REFUSALS = "CREATE TABLE IF NOT EXISTS refusals(group_id TEXT NOT NULL, keeper TEXT NOT NULL, PRIMARY KEY(group_id, keeper))"


@dataclass(frozen=True)
class Player:
    id: str
    name: str
    device: str
    platform: str
    person: str  # devices with the same value ring together
    certificate: bytes
    addresses: tuple[str, ...] = ()
    blocked: bool = False


@dataclass(frozen=True)
class Group:
    id: str
    name: str
    owner: str  # the device that keeps the member list and passes messages on
    rev: int
    state: str  # "invited", "joining", "joined" or "ended"
    members: tuple[dict, ...]


@dataclass(frozen=True)
class ChatMessage:
    seq: int
    conversation: str
    id: str
    author: str  # "" for this device
    author_name: str
    text: str
    at: int  # milliseconds, the sender's clock; never later than when it arrived
    stored: int
    reply_to: str
    state: str


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600))
        self._db = sqlite3.connect(path, isolation_level=None, timeout=5)
        # Signaling shares this thread: a disk busy loading a game must not stall a call at every message.
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA secure_delete=ON")
        self._db.execute("PRAGMA journal_mode=WAL")
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA:
            self._db.close()
            raise sqlite3.DatabaseError("the players' file comes from a newer version")
        if version == 0:
            self._db.executescript(f"BEGIN;{_TABLES}PRAGMA user_version={SCHEMA};COMMIT;")
        self._db.execute(_REFUSALS)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _together(self) -> Generator[None]:
        """All of it or nothing."""
        self._db.execute("BEGIN")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    # Players

    def players(self) -> list[Player]:
        rows = self._db.execute("SELECT id,name,device,platform,person,certificate,addresses,blocked FROM players ORDER BY name COLLATE NOCASE, device, id")
        return [Player(*row[:6], tuple(json.loads(row[6])), bool(row[7])) for row in rows]

    def player(self, device: str) -> Player | None:
        return next((player for player in self.players() if player.id == device), None)

    def save_player(self, player: Player) -> None:
        self._db.execute(
            "INSERT INTO players VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, device=excluded.device,"
            " platform=excluded.platform, person=excluded.person, addresses=excluded.addresses, blocked=excluded.blocked",
            (player.id, player.name, player.device, player.platform, player.person, player.certificate, json.dumps(player.addresses), player.blocked),
        )

    def remove_player(self, device: str) -> None:
        """Forget the device, its conversation and the groups it kept."""
        with self._together():
            self._db.execute("DELETE FROM players WHERE id=?", (device,))
            for group in self.groups():
                if group.owner == device:
                    self._forget_group(group.id)
            self._forget_conversation(device)
            self._db.execute("DELETE FROM outbox WHERE device=?", (device,))
            self._db.execute("DELETE FROM invitations WHERE device=?", (device,))
            self._db.execute("DELETE FROM refusals WHERE keeper=?", (device,))
        self._empty_log()

    # Groups

    def groups(self) -> list[Group]:
        rows = self._db.execute("SELECT id,name,owner,rev,state,members FROM groups ORDER BY name COLLATE NOCASE, id").fetchall()
        return [Group(*row[:5], tuple(json.loads(row[5]))) for row in rows]

    def group(self, group: str) -> Group | None:
        return next((each for each in self.groups() if each.id == group), None)

    def save_group(self, group: Group) -> None:
        self._db.execute(
            "INSERT INTO groups VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, rev=excluded.rev, state=excluded.state, members=excluded.members",
            (group.id, group.name, group.owner, group.rev, group.state, json.dumps(group.members)),
        )

    def invite(self, group: str, device: str) -> None:
        """Remember that ``device`` may join ``group``, until it answers."""
        self._db.execute("INSERT OR IGNORE INTO invitations VALUES(?,?)", (group, device))

    def invited(self, group: str, device: str) -> bool:
        return self._db.execute("SELECT 1 FROM invitations WHERE group_id=? AND device=?", (group, device)).fetchone() is not None

    def end_invitation(self, group: str, device: str) -> None:
        self._db.execute("DELETE FROM invitations WHERE group_id=? AND device=?", (group, device))

    def refuse(self, group: str, keeper: str) -> None:
        """Remember that ``keeper`` still has to hear that this device is not in ``group``."""
        self._db.execute("INSERT OR IGNORE INTO refusals VALUES(?,?)", (group, keeper))

    def refused(self, keeper: str) -> list[str]:
        return [row[0] for row in self._db.execute("SELECT group_id FROM refusals WHERE keeper=?", (keeper,))]

    def end_refusal(self, group: str, keeper: str) -> None:
        self._db.execute("DELETE FROM refusals WHERE group_id=? AND keeper=?", (group, keeper))

    def remove_group(self, group: str) -> None:
        with self._together():
            self._forget_group(group)
        self._empty_log()

    def _forget_group(self, group: str) -> None:
        self._db.execute("DELETE FROM groups WHERE id=?", (group,))
        self._forget_conversation(group)

    def _forget_conversation(self, conversation: str) -> None:
        self._db.execute("DELETE FROM messages WHERE conversation=?", (conversation,))
        self._db.execute("DELETE FROM quiet WHERE conversation=?", (conversation,))

    # Messages

    def add_message(self, message: ChatMessage, recipients: Iterable[str] = ()) -> ChatMessage | None:
        """Store it and queue it for ``recipients``; ``None`` when it is here already."""
        values = (message.conversation, message.id, message.author, message.author_name, message.text, message.at, message.stored, message.reply_to, message.state)
        with self._together():
            cursor = self._db.execute("INSERT OR IGNORE INTO messages(conversation,id,author,author_name,text,at,stored,reply_to,state) VALUES(?,?,?,?,?,?,?,?,?)", values)
            if cursor.rowcount == 0:
                return None
            seq = cursor.lastrowid or 0
            self._db.executemany("INSERT INTO outbox VALUES(?,?)", [(device, seq) for device in recipients])
        return replace(message, seq=seq)

    def messages(self, conversation: str, *, before: int = 0, limit: int = 60) -> list[ChatMessage]:
        """A page of the conversation, oldest first: the newest ones, or those before ``before``."""
        rows = self._db.execute(
            "SELECT * FROM (SELECT * FROM messages WHERE conversation=? AND (?=0 OR seq<?) ORDER BY seq DESC LIMIT ?) ORDER BY seq",
            (conversation, before, before, limit),
        )
        return [ChatMessage(*row) for row in rows]

    def message(self, seq: int) -> ChatMessage | None:
        row = self._db.execute("SELECT * FROM messages WHERE seq=?", (seq,)).fetchone()
        return ChatMessage(*row) if row else None

    def last_messages(self) -> dict[str, ChatMessage]:
        rows = self._db.execute("SELECT * FROM messages WHERE seq IN (SELECT MAX(seq) FROM messages GROUP BY conversation)")
        return {message.conversation: message for message in (ChatMessage(*row) for row in rows)}

    def unread(self) -> dict[str, int]:
        return dict(self._db.execute("SELECT conversation, COUNT(*) FROM messages WHERE state=? GROUP BY conversation", (UNREAD,)))

    def mark_seen(self, conversation: str) -> bool:
        return self._db.execute("UPDATE messages SET state=? WHERE conversation=? AND state=?", (SEEN, conversation, UNREAD)).rowcount > 0

    def set_state(self, seq: int, state: str) -> None:
        self._db.execute("UPDATE messages SET state=? WHERE seq=?", (state, seq))

    # Delivery

    def queued(self, device: str, after: int, limit: int) -> list[ChatMessage]:
        rows = self._db.execute("SELECT m.* FROM messages m JOIN outbox o ON o.seq=m.seq WHERE o.device=? AND o.seq>? ORDER BY o.seq LIMIT ?", (device, after, limit))
        return [ChatMessage(*row) for row in rows]

    def queue_full(self, device: str) -> bool:
        return self._db.execute("SELECT COUNT(*) FROM outbox WHERE device=?", (device,)).fetchone()[0] >= MAX_QUEUED

    def delivered(self, device: str, message: str) -> list[int]:
        """``device`` stored ``message``: the sequence numbers taken off its queue."""
        rows = self._db.execute("SELECT o.seq FROM outbox o JOIN messages m ON m.seq=o.seq WHERE o.device=? AND m.id=?", (device, message)).fetchall()
        self._db.executemany("DELETE FROM outbox WHERE device=? AND seq=?", [(device, seq) for (seq,) in rows])
        return [seq for (seq,) in rows]

    def still_queued(self, seq: int, device: str | None = None) -> bool:
        """Whether ``device``, or anybody, still has to get the message."""
        return self._db.execute("SELECT 1 FROM outbox WHERE seq=? AND (? IS NULL OR device=?) LIMIT 1", (seq, device, device)).fetchone() is not None

    def retry(self, message: ChatMessage, recipients: Iterable[str]) -> None:
        self._db.executemany("INSERT OR IGNORE INTO outbox VALUES(?,?)", [(device, message.seq) for device in recipients])
        self.set_state(message.seq, message.state)

    def stop_delivery(self, device: str, conversation: str | None = None) -> list[int]:
        """No longer authorized: nothing more leaves for ``device`` (in ``conversation``). The messages it will not get."""
        rows = self._db.execute(
            "DELETE FROM outbox WHERE device=? AND (? IS NULL OR seq IN (SELECT seq FROM messages WHERE conversation=?)) RETURNING seq", (device, conversation, conversation)
        ).fetchall()
        return [seq for (seq,) in rows]

    # Housekeeping

    def clear(self, conversation: str) -> None:
        self._db.execute("DELETE FROM messages WHERE conversation=?", (conversation,))
        self._empty_log()

    def _empty_log(self) -> None:
        """What was deleted would stay readable in the write-ahead log until SQLite reuses it."""
        self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def expire(self, before: int) -> int:
        """Delete messages stored before ``before`` (milliseconds)."""
        gone = self._db.execute("DELETE FROM messages WHERE stored<?", (before,)).rowcount
        if gone:
            self._empty_log()
        return gone

    def quiet(self) -> set[str]:
        return {row[0] for row in self._db.execute("SELECT conversation FROM quiet")}

    def set_quiet(self, conversation: str, quiet: bool) -> None:
        if quiet:
            self._db.execute("INSERT OR IGNORE INTO quiet VALUES(?)", (conversation,))
        else:
            self._db.execute("DELETE FROM quiet WHERE conversation=?", (conversation,))
