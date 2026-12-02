from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import pytest

from mailfs.cache import Cache, CacheError, generated_key
from mailfs.model import Mailbox, MessageMeta, MessageRef

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

KEY = "correct horse battery staple"
SUBJECT = "Quarterly räksmörgås report"


def _meta(uid: int, flags: frozenset[str] = frozenset()) -> MessageMeta:
    return MessageMeta(
        uid=uid,
        size=100,
        internaldate=1_700_000_000.0 + uid,
        flags=flags,
        subject=SUBJECT,
        sender="Ann",
        modseq=uid,
    )


def _box(uidvalidity: int = 7, uids: tuple[int, ...] = (1, 2)) -> Mailbox:
    box = Mailbox("INBOX", "/", frozenset({"\\HasNoChildren"}), uidvalidity, max(uids) + 1, 42)
    box.messages = {u: _meta(u) for u in uids}
    return box


@pytest.fixture
async def cache(tmp_path: Path) -> AsyncIterator[Cache]:
    c = Cache(anyio.Path(tmp_path) / "acct" / "cache.db", KEY)
    await c.open()
    yield c
    await c.close()


async def _reopen(c: Cache) -> Cache:
    await c.close()
    fresh = Cache(c.path, KEY)
    await fresh.open()
    return fresh


async def test_metadata_survives_reopen(cache: Cache) -> None:
    box = _box()
    await cache.save_mailbox(box, box.messages.values(), [], reset=False)
    cache = await _reopen(cache)
    loaded = (await cache.load())["INBOX"]
    assert (loaded.uidvalidity, loaded.uidnext, loaded.highestmodseq) == (7, 3, 42)
    assert loaded.synced
    assert loaded.messages == box.messages
    await cache.close()


async def test_removed_and_reset(cache: Cache) -> None:
    box = _box(uids=(1, 2, 3))
    await cache.save_mailbox(box, box.messages.values(), [], reset=False)
    del box.messages[2]
    await cache.save_mailbox(box, [], [2], reset=False)
    assert set((await cache.load())["INBOX"].messages) == {1, 3}
    fresh = _box(uidvalidity=8, uids=(5,))
    await cache.save_mailbox(fresh, fresh.messages.values(), [], reset=True)
    loaded = (await cache.load())["INBOX"]
    assert (loaded.uidvalidity, set(loaded.messages)) == (8, {5})


async def test_bodies_dedupe_compress_and_survive_flag_changes(cache: Cache) -> None:
    box = _box()
    await cache.save_mailbox(box, box.messages.values(), [], reset=False)
    one, two = MessageRef("INBOX", 7, 1), MessageRef("INBOX", 7, 2)
    raw = (f"Subject: {SUBJECT}\r\n\r\n" + "the same line again\r\n" * 500).encode()
    await cache.put_bodies([(one, raw), (two, raw)])

    flagged = _meta(1, frozenset({"\\Seen"}))
    box.messages[1] = flagged
    await cache.save_mailbox(box, [flagged], [], reset=False)

    assert await cache.body(one) == raw
    assert await cache.body(two) == raw
    stats = await cache.stats()
    assert stats["blobs"] == 1
    assert stats["bodies_cached"] == 2
    assert stats["bytes_stored"] < stats["bytes_raw"] // 10


async def test_missing_bodies_and_garbage(cache: Cache) -> None:
    box = _box()
    await cache.save_mailbox(box, box.messages.values(), [], reset=False)
    assert set(await cache.missing_bodies(10)) == {
        MessageRef("INBOX", 7, 1),
        MessageRef("INBOX", 7, 2),
    }
    await cache.put_bodies([(MessageRef("INBOX", 7, 1), b"x")])
    assert await cache.missing_bodies(10) == [MessageRef("INBOX", 7, 2)]
    del box.messages[1]
    await cache.save_mailbox(box, [], [1], reset=False)
    assert await cache.collect_garbage() == 1


async def test_set_hash_moves_a_body(cache: Cache) -> None:
    box = _box()
    await cache.save_mailbox(box, box.messages.values(), [], reset=False)
    src, dst = MessageRef("INBOX", 7, 1), MessageRef("INBOX", 7, 2)
    await cache.put_bodies([(src, b"moved bytes")])
    digest = await cache.hash_of(src)
    assert digest is not None
    assert await cache.set_hash(dst, digest)
    assert await cache.body(dst) == b"moved bytes"
    assert not await cache.set_hash(MessageRef("INBOX", 7, 99), digest)


async def test_encrypted_on_disk(cache: Cache) -> None:
    box = _box()
    await cache.save_mailbox(box, box.messages.values(), [], reset=False)
    await cache.put_bodies([(MessageRef("INBOX", 7, 1), f"Subject: {SUBJECT}".encode())])
    await cache.close()
    data = b""
    for p in (cache.path, cache.path.with_name(cache.path.name + "-wal")):
        if await p.exists():
            data += await p.read_bytes()
    assert not data.startswith(b"SQLite format 3")
    assert SUBJECT.encode() not in data
    assert "räksmörgås".encode() not in data
    assert (await cache.path.stat()).st_mode & 0o777 == 0o600

    wrong = Cache(cache.path, "not the key")
    with pytest.raises(CacheError, match="wrong key"):
        await wrong.open()


async def test_generated_key_is_private_and_stable(tmp_path: Path) -> None:
    path = anyio.Path(tmp_path) / "acct" / "cache.key"
    first = await generated_key(path)
    assert len(first) == 64
    assert await generated_key(path) == first
    assert (await path.stat()).st_mode & 0o777 == 0o600
