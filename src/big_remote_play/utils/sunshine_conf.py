"""Sunshine's configuration file, read and edited the way Sunshine reads it.

One owner for ``sunshine.conf``: the start of sharing, the server settings and
the credentials all go through it. An edit changes only the lines of the
options it sets; comments, blank lines and options it does not know stay.

Sunshine's own rules (``config.cpp``): ``#`` starts a comment anywhere in a
line, but the spaces before it stay in the value (``capture = kwin # x`` is
``"kwin "``, no known method). A line with nothing after ``=`` is skipped and
the first of two equal options wins. A value that starts with ``[`` goes on to
its matching ``]``, on as many lines as it needs, and another option may follow
that bracket. Without the bracket the rest of the file is the value.
"""

from __future__ import annotations

import errno
import logging
import re
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from big_remote_play.utils.secure_io import secure_write_text

_log = logging.getLogger("big-remoteplay")

# Options in which older Big Remote Play versions kept Sunshine's password.
LEGACY_SECRET_KEYS = {"sunshine_password", "credentials"}
_NO_SECRETS = dict.fromkeys(LEGACY_SECRET_KEYS)

_COMMENT = re.compile(r"#[^\n]*")
_ON = frozenset({"true", "yes", "enable", "enabled", "on", "1"})

# Held from reading the file until it is written, so that no writer undoes another's change.
lock = threading.RLock()


class _Entry(NamedTuple):
    text: str  # as it is in the file, with the character that ends it
    key: str = ""  # empty: a comment, a blank line or one Sunshine skips
    value: str = ""
    comment: str = ""  # after the value, on its line
    unclosed: bool = False


def _list_end(text: str, start: int) -> int:
    """The position after the bracket that closes the list opened at ``start``, or -1."""
    depth = 0
    for position in range(start, len(text)):
        depth += {"[": 1, "]": -1}.get(text[position], 0)
        if depth == 0:
            return position + 1
    return -1


def _entries(text: str) -> Iterator[_Entry]:
    position = 0
    while position < len(text):
        start = position
        position = text.find("\n", start) + 1 or len(text)
        entry = text[start:position]
        line = entry.removesuffix("\n")
        code = line.partition("#")[0].rstrip(" \t\r")
        name, _equals, value = code.partition("=")
        name, value = name.strip(" \t\r"), value.lstrip(" \t")
        if not name or "=" not in code or (not value and code == line):
            yield _Entry(entry)
            continue
        begin = len(code) - len(value)
        if not value.startswith("["):
            value, hash_sign, comment = line[begin:].partition("#")
            yield _Entry(entry, name, value, hash_sign + comment)
            continue
        end = _list_end(text, start + begin)
        if end < 0:
            yield _Entry(entry, name, unclosed=True)
            continue
        position = min(end + 1, len(text))
        yield _Entry(text[start:position], name, _COMMENT.sub("", text[start + begin : end]))


def read(path: Path, errors: str = "strict") -> str:
    """The file's text, ``""`` when there is none; an ``OSError`` when it cannot be read or is not UTF-8."""
    try:
        return path.read_text(encoding="utf-8", errors=errors)
    except FileNotFoundError:
        return ""
    except UnicodeDecodeError as error:
        raise OSError(errno.EILSEQ, "not UTF-8 text", str(path)) from error


def values(text: str) -> dict[str, str]:
    """Each option as Sunshine reads it; one with an empty value is not set.

    An unclosed list is left out and the options after it are kept, as they
    will be once :func:`edit` has made a comment of its first line.
    """
    found: dict[str, str] = {}
    for entry in _entries(text):
        if entry.key and not entry.unclosed:
            found.setdefault(entry.key, entry.value)
    return {key: value for key, value in found.items() if value}


def renamed(found: Mapping[str, str]) -> dict[str, str | None]:
    """The changes that give options saved under a name Sunshine 2026.914 ignores the one it reads."""
    changes: dict[str, str | None] = {}
    if "ds5_inputtino_randomize_mac" in found:
        changes["virtualhid_randomize_mac"] = found.get("virtualhid_randomize_mac", found["ds5_inputtino_randomize_mac"])
        changes["ds5_inputtino_randomize_mac"] = None
    if found.get("qsv_preset") == "slowest":
        changes["qsv_preset"] = "veryslow"
    return changes


def is_on(value: str) -> bool:
    """Whether Sunshine reads ``value`` as on; its release 2026.914 does so only in lowercase."""
    return "1" in value or value.lower() in _ON


def edit(text: str, changes: Mapping[str, str | None]) -> str:
    """``text`` with the options of ``changes`` set, or removed where the value is ``None``."""
    written: set[str] = set()
    parts: list[str] = []
    for entry in _entries(text):
        if entry.key not in changes:
            # An unclosed list would hide every option after it from Sunshine.
            parts.append(f"# {entry.text}" if entry.unclosed else entry.text)
            continue
        value = changes[entry.key]
        if value is None or entry.key in written:
            continue
        written.add(entry.key)
        if value == entry.value and not entry.unclosed:
            parts.append(entry.text)
            continue
        if entry.comment:
            parts.append(f"{entry.comment}\n")
        parts.append(f"{entry.key} = {value}".rstrip() + "\n")
    if parts and not parts[-1].endswith("\n"):
        parts[-1] += "\n"
    parts += [f"{key} = {value}".rstrip() + "\n" for key, value in changes.items() if value is not None and key not in written]
    return "".join(parts)


def update(path: Path, changes: Mapping[str, str | None]) -> None:
    """Change the options of ``changes`` in the file; the text it had stays in ``<name>.previous``.

    An ``OSError`` means nothing was changed: a file that cannot be read is never written over.
    """
    with lock:
        previous = read(path)
        text = edit(previous, {**renamed(values(previous)), **changes})
        if text != previous and previous:
            secure_write_text(f"{path}.previous", edit(previous, _NO_SECRETS))
        if text != previous or not path.exists():
            secure_write_text(str(path), text, durable=True)
        remove_copied_secrets(path)


def remove_copied_secrets(path: Path) -> None:
    """Take a password of an older version out of the file's ``.previous`` copy."""
    copy = Path(f"{path}.previous")
    try:
        text = read(copy)
        if (clean := edit(text, _NO_SECRETS)) != text:
            secure_write_text(str(copy), clean)
    except OSError as error:
        _log.warning("The copy of Sunshine's older settings was not checked for a password: %s", error)


__all__ = ["LEGACY_SECRET_KEYS", "edit", "is_on", "lock", "read", "remove_copied_secrets", "renamed", "update", "values"]
