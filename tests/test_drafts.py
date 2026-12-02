from __future__ import annotations

import stat
from typing import TYPE_CHECKING

import anyio

from mailfs.drafts import Drafts

if TYPE_CHECKING:
    from pathlib import Path


async def test_round_trip(tmp_path: Path) -> None:
    store = Drafts(anyio.Path(tmp_path) / "drafts")
    assert await store.load() == {}
    await store.save("reply.eml", b"To: a@x.org\n\nhi\n")
    await store.save(".reply.eml.swp", b"scratch")
    mode = (await (store.directory / "reply.eml").stat()).st_mode
    assert stat.S_IMODE(mode) == 0o600
    await store.rename("reply.eml", "answer.eml", b"To: a@x.org\n\nhello\n")
    assert await store.load() == {"answer.eml": b"To: a@x.org\n\nhello\n"}
    await store.rename("answer.eml", "answer.eml", b"same")
    assert await store.load() == {"answer.eml": b"same"}
    await store.remove("answer.eml")
    await store.remove("never-saved")
    assert await store.load() == {}
