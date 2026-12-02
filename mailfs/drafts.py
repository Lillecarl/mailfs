"""Drafts in `send/`: one 0600 file each in the account's state directory.

A draft is mail not yet sent, so it outlives a restart. A name that starts
with a dot is an editor's scratch file and stays in memory.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import anyio


def kept(name: str) -> bool:
    return not name.startswith(".")


class Drafts:
    def __init__(self, directory: anyio.Path) -> None:
        self.directory = directory

    async def load(self) -> dict[str, bytes]:
        if not await self.directory.is_dir():
            return {}
        return {
            path.name: await path.read_bytes()
            async for path in self.directory.iterdir()
            if kept(path.name) and await path.is_file()
        }

    async def save(self, name: str, data: bytes) -> None:
        if not kept(name):
            return
        await self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A dot name is never a draft, so the temporary cannot clash with one.
        tmp = self.directory / f".{name}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        await tmp.write_bytes(data)
        await tmp.rename(self.directory / name)

    async def remove(self, name: str) -> None:
        if kept(name):
            await (self.directory / name).unlink(missing_ok=True)

    async def rename(self, old: str, new: str, data: bytes) -> None:
        await self.save(new, data)
        if old != new:
            await self.remove(old)
