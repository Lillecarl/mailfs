from __future__ import annotations

from email.message import EmailMessage
from typing import TYPE_CHECKING

import anyio
import pytest
from sqlcipher3 import dbapi2 as sqlcipher

from mailfs.cache import Cache
from mailfs.model import Mailbox, MessageMeta, MessageRef

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

KEY = "search tests"


def _raw(subject: str, body: str, sender: str = "Ann <ann@example.org>") -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "bob@example.org"
    msg["Subject"] = subject
    msg.set_content(body)
    return msg.as_bytes()


def _box(name: str, uids: tuple[int, ...]) -> Mailbox:
    box = Mailbox(name, "/", frozenset(), 1, max(uids) + 1, 1)
    box.messages = {u: MessageMeta(u, 10, float(u), frozenset(), f"s{u}", "a", u) for u in uids}
    return box


@pytest.fixture
async def cache(tmp_path: Path) -> AsyncIterator[Cache]:
    c = Cache(anyio.Path(tmp_path) / "cache.db", KEY)
    await c.open()
    inbox, archive = _box("INBOX", (1, 2, 3)), _box("Archive", (9,))
    for box in (inbox, archive):
        await c.save_mailbox(box, box.messages.values(), [], reset=False)
    lunch = _raw("Räksmörgås på fredag", "Vi ses vid deployment-fönstret.")
    await c.put_bodies(
        [
            (MessageRef("INBOX", 1, 1), lunch),
            (MessageRef("Archive", 1, 9), lunch),
            (MessageRef("INBOX", 1, 2), _raw("Invoice 4711", "Please pay the invoice.")),
            (
                MessageRef("INBOX", 1, 3),
                _raw("Hello", "nothing here", sender="Invoice Bot <bot@example.org>"),
            ),
        ]
    )
    yield c
    await c.close()


async def test_diacritics_fold_and_one_body_two_mailboxes(cache: Cache) -> None:
    hits = await cache.search("raksmorgas")
    assert set(hits) == {MessageRef("INBOX", 1, 1), MessageRef("Archive", 1, 9)}
    assert (await cache.stats())["blobs"] == 3


async def test_prefix_and_column_filter(cache: Cache) -> None:
    assert set(await cache.search("deploy*")) == {
        MessageRef("INBOX", 1, 1),
        MessageRef("Archive", 1, 9),
    }
    assert await cache.search("subject:invoice") == [MessageRef("INBOX", 1, 2)]
    assert await cache.search("sender:invoice") == [MessageRef("INBOX", 1, 3)]


async def test_subject_outranks_sender(cache: Cache) -> None:
    hits = await cache.search("invoice")
    assert hits[0] == MessageRef("INBOX", 1, 2)
    assert set(hits) == {MessageRef("INBOX", 1, 2), MessageRef("INBOX", 1, 3)}


async def test_bad_syntax_falls_back_to_words(cache: Cache) -> None:
    # "(" is FTS5 syntax with nothing to close; as plain words it is noise.
    assert await cache.search("pay (") == [MessageRef("INBOX", 1, 2)]
    assert await cache.search('"') == []


async def test_garbage_collection_drops_the_index(cache: Cache) -> None:
    box = _box("INBOX", (1, 2, 3))
    del box.messages[2]
    await cache.save_mailbox(box, [], [2], reset=False)
    assert await cache.collect_garbage() == 1
    assert await cache.search("invoice") == [MessageRef("INBOX", 1, 3)]


async def test_migrates_a_v1_cache(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    db = sqlcipher.connect(str(path))
    db.execute(f"PRAGMA key = '{KEY}'")
    db.executescript(
        """
        create table meta (key text primary key, value text not null);
        insert into meta values ('schema', '1');
        create table mailboxes (name text primary key, delimiter text, attributes text not null,
            uidvalidity integer not null, uidnext integer not null, highestmodseq integer not null);
        create table messages (mailbox text not null, uidvalidity integer not null,
            uid integer not null, size integer not null, internaldate real not null,
            flags text not null, subject text not null, sender text not null,
            modseq integer not null, hash text, primary key (mailbox, uidvalidity, uid));
        create table blobs (hash text primary key, size integer not null, data blob not null);
        insert into mailboxes values ('INBOX', '/', '[]', 1, 2, 1);
        insert into messages values ('INBOX', 1, 1, 10, 1.0, '[]', 'old', 'a', 1, 'h1');
        """
    )
    from compression import zstd

    db.execute(
        "insert into blobs values ('h1', 10, ?)",
        (zstd.compress(_raw("Migrated", "from schema one")),),
    )
    db.commit()
    db.close()

    c = Cache(anyio.Path(path), KEY)
    await c.open()
    assert await c.search("migrated") == [MessageRef("INBOX", 1, 1)]
    assert await c.body(MessageRef("INBOX", 1, 1)) == _raw("Migrated", "from schema one")
    await c.close()
