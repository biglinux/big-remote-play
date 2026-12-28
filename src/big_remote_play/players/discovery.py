"""Finding known players again when their address changed, over mDNS.

Only a name made from the device id is announced, never the person's. What is
found is no proof of anything: it only says where to try the authenticated
connection. Avahi's own tools do the work and wait without using the processor.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from big_remote_play.players.protocol import join_address, private_host
from big_remote_play.utils.network import is_virtual_interface

_log = logging.getLogger("big-remoteplay")

SERVICE = "_brp-players._tcp"
NAME_LENGTH = 16  # hexadecimal digits of the device id


def found_player(line: str) -> tuple[str, str] | None:
    """``(start of the device id, address)`` from one ``avahi-browse -p -r`` line."""
    parts = line.split(";")
    if len(parts) < 9 or parts[0] != "=" or is_virtual_interface(parts[1]):
        return None
    name, host, port = parts[3], parts[7], parts[8]
    if len(name) != NAME_LENGTH or not port.isascii() or not port.isdigit() or not private_host(host) or host.startswith("fe80"):
        return None
    return name, join_address(host, int(port))


class Discovery:
    """Announces this device and reports others, while both sides want to be found."""

    def __init__(self, device: str, port: int, found: Callable[[str, str], None]) -> None:
        self._name = device[:NAME_LENGTH]
        self._port = port
        self._found = found
        self._tasks: list[asyncio.Task] = []

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._run("avahi-publish-service", self._name, SERVICE, str(self._port))),
            loop.create_task(self._run("avahi-browse", "-p", "-r", SERVICE)),
        ]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    async def _run(self, *argv: str) -> None:
        try:
            process = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        except OSError:
            _log.info("[PLAYERS] %s is not here: players are looked for at their last addresses only", argv[0])
            return
        assert process.stdout is not None
        try:
            async for line in process.stdout:
                found = found_player(line.decode("utf-8", "replace").strip())
                if found is not None and found[0] != self._name:
                    self._found(*found)
        finally:
            if process.returncode is None:
                process.terminate()
            await process.wait()
