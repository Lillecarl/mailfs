"""Paused mode: operations recorded on disk instead of sent to the server."""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

from .model import op_from_json, op_to_json

if TYPE_CHECKING:
    import anyio

    from .model import Op


class Journal:
    """The pause flag and the ops waiting for a commit, kept in one file.

    The file holds message bodies, so it is created 0600.
    """

    def __init__(self, path: anyio.Path) -> None:
        self.path = path
        self.paused = False
        self.ops: list[Op] = []
        self.last_error: str | None = None

    async def load(self) -> None:
        if not await self.path.exists():
            return
        doc = json.loads(await self.path.read_text())
        self.paused = bool(doc.get("paused", False))
        self.ops = [op_from_json(d) for d in doc.get("ops", [])]
        self.last_error = doc.get("last_error")

    async def save(self) -> None:
        await self.path.parent.mkdir(parents=True, exist_ok=True)
        doc = {
            "version": 1,
            "paused": self.paused,
            "last_error": self.last_error,
            "ops": [op_to_json(op) for op in self.ops],
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        await tmp.write_text(json.dumps(doc, indent=1, default=str))
        await tmp.rename(self.path)
