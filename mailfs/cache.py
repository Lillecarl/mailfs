"""The account on disk: an encrypted SQLite database (SQLCipher).

Mailbox sync state and message metadata are kept as they are in memory, so a
restart lists everything at once, offline too, and resumes with one QRESYNC
SELECT per mailbox instead of fetching every envelope again. Bodies are
content-addressed by sha256 and zstd-compressed, so one message in two
mailboxes is stored once.

One connection, used from worker threads one call at a time: SQLite must not
block the trio loop, and a CapacityLimiter of 1 keeps the connection serial.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import secrets
from compression import zstd
from enum import StrEnum
from typing import TYPE_CHECKING, Final

import anyio
from sqlcipher3 import dbapi2 as sqlcipher

from .model import Mailbox, MessageMeta, MessageRef
from .text import extract

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

SCHEMA_VERSION: Final = 2
ZSTD_LEVEL: Final = 9
SEARCH_LIMIT: Final = 500
# bm25 column weights: subject, sender, recipients, body.
RANK: Final = "bm25(fts, 5.0, 3.0, 2.0, 1.0)"

SCHEMA: Final = """
create table if not exists meta (key text primary key, value text not null);
create table if not exists mailboxes (
    name text primary key,
    delimiter text,
    attributes text not null,
    uidvalidity integer not null,
    uidnext integer not null,
    highestmodseq integer not null
);
create table if not exists messages (
    mailbox text not null,
    uidvalidity integer not null,
    uid integer not null,
    size integer not null,
    internaldate real not null,
    flags text not null,
    subject text not null,
    sender text not null,
    modseq integer not null,
    hash text,
    primary key (mailbox, uidvalidity, uid)
);
create index if not exists messages_hash on messages (hash);
"""

# An explicit integer key: the FTS rows point at it, and an implicit rowid
# may be renumbered by VACUUM, which would silently mismatch the index.
BLOBS: Final = """
create table if not exists blobs (
    id integer primary key,
    hash text not null unique,
    size integer not null,
    data blob not null
);
"""

# Contentless: the text is already stored, compressed, in `blobs`.
# contentless_delete lets garbage collection remove a row by its id.
FTS: Final = """
create virtual table if not exists fts using fts5(
    subject, sender, recipients, body,
    content = '', contentless_delete = 1,
    tokenize = 'unicode61 remove_diacritics 2'
);
"""


class CacheMode(StrEnum):
    FULL = "full"
    """Metadata and every body, prefetched in the background."""
    METADATA = "metadata"
    """Listings survive restarts and work offline; bodies are fetched on open."""
    OFF = "off"


class CacheError(Exception):
    pass


def _sql_string(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


async def generated_key(path: anyio.Path) -> str:
    """A random key kept in `path` (0600), made on first use.

    Protects the cache at rest from anyone without the key file. It is
    readable by mailfs's own uid, which is the same boundary as the password.
    """
    if await path.exists():
        return (await path.read_text()).strip()
    await path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")
    return key


class Cache:
    def __init__(self, path: anyio.Path, key: str) -> None:
        self.path = path
        self._key = key
        self._db: sqlcipher.Connection | None = None
        self._limiter = anyio.CapacityLimiter(1)

    async def _run[R](self, fn: Callable[..., R], *args: object) -> R:
        return await anyio.to_thread.run_sync(functools.partial(fn, *args), limiter=self._limiter)

    def _conn(self) -> sqlcipher.Connection:
        if self._db is None:
            raise CacheError("the cache is not open")
        return self._db

    # Lifecycle ------------------------------------------------------------

    async def open(self) -> None:
        await self.path.parent.mkdir(parents=True, exist_ok=True)
        await self._run(self._open_sync)

    def _open_sync(self) -> None:
        fresh = not os.path.exists(self.path)
        if fresh:
            # 0600 before SQLCipher writes a byte into it.
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        db = sqlcipher.connect(str(self.path), check_same_thread=False, isolation_level=None)
        try:
            db.execute(f"PRAGMA key = {_sql_string(self._key)}")
            # The first read is where a wrong key shows: "file is not a database".
            db.execute("select count(*) from sqlite_master").fetchone()
        except sqlcipher.DatabaseError as exc:
            db.close()
            raise CacheError(f"{self.path}: cannot open, wrong key? ({exc})") from exc
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(SCHEMA)
        row = db.execute("select value from meta where key = 'schema'").fetchone()
        version = int(row[0]) if row else None
        if version == 1:
            _migrate_v1(db)
        elif version is None:
            with _transaction(db):
                _ddl(db, BLOBS + FTS)
                db.execute("insert into meta values ('schema', ?)", (str(SCHEMA_VERSION),))
        elif version != SCHEMA_VERSION:
            db.close()
            raise CacheError(f"{self.path}: schema {version}, this mailfs knows {SCHEMA_VERSION}")
        self._db = db

    async def close(self) -> None:
        if self._db is not None:
            await self._run(self._db.close)
            self._db = None

    # Metadata -------------------------------------------------------------

    async def load(self) -> dict[str, Mailbox]:
        return await self._run(self._load_sync)

    def _load_sync(self) -> dict[str, Mailbox]:
        db = self._conn()
        boxes: dict[str, Mailbox] = {}
        for name, delimiter, attributes, uidvalidity, uidnext, modseq in db.execute(
            "select name, delimiter, attributes, uidvalidity, uidnext, highestmodseq from mailboxes"
        ):
            boxes[name] = Mailbox(
                name=name,
                delimiter=delimiter,
                attributes=frozenset(json.loads(attributes)),
                uidvalidity=uidvalidity,
                uidnext=uidnext,
                highestmodseq=modseq,
                synced=uidvalidity != 0,
            )
        for row in db.execute(
            "select mailbox, uidvalidity, uid, size, internaldate, flags, subject, sender, modseq"
            " from messages"
        ):
            mailbox, uidvalidity, uid, size, internaldate, flags, subject, sender, modseq = row
            box = boxes.get(mailbox)
            if box is None or box.uidvalidity != uidvalidity:
                continue
            box.messages[uid] = MessageMeta(
                uid=uid,
                size=size,
                internaldate=internaldate,
                flags=frozenset(json.loads(flags)),
                subject=subject,
                sender=sender,
                modseq=modseq,
            )
        return boxes

    async def save_mailbox(
        self, box: Mailbox, changed: Iterable[MessageMeta], removed: Iterable[int], *, reset: bool
    ) -> None:
        """Store one mailbox's state after a sync, in one transaction.

        `reset`: the UIDVALIDITY changed, so every stored message of it is stale.
        """
        await self._run(self._save_mailbox_sync, box, list(changed), list(removed), reset)

    def _save_mailbox_sync(
        self, box: Mailbox, changed: list[MessageMeta], removed: list[int], reset: bool
    ) -> None:
        db = self._conn()
        with _transaction(db):
            db.execute(
                "insert into mailboxes values (?, ?, ?, ?, ?, ?) on conflict (name) do update set"
                " delimiter = excluded.delimiter, attributes = excluded.attributes,"
                " uidvalidity = excluded.uidvalidity, uidnext = excluded.uidnext,"
                " highestmodseq = excluded.highestmodseq",
                (
                    box.name,
                    box.delimiter,
                    json.dumps(sorted(box.attributes)),
                    box.uidvalidity,
                    box.uidnext,
                    box.highestmodseq,
                ),
            )
            if reset:
                db.execute(
                    "delete from messages where mailbox = ? and uidvalidity != ?",
                    (box.name, box.uidvalidity),
                )
            db.executemany(
                "delete from messages where mailbox = ? and uidvalidity = ? and uid = ?",
                [(box.name, box.uidvalidity, uid) for uid in removed],
            )
            # An upsert keeps the hash: a flag change must not forget the body.
            db.executemany(
                "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, null)"
                " on conflict (mailbox, uidvalidity, uid) do update set"
                " size = excluded.size, internaldate = excluded.internaldate,"
                " flags = excluded.flags, subject = excluded.subject,"
                " sender = excluded.sender, modseq = excluded.modseq",
                [
                    (
                        box.name,
                        box.uidvalidity,
                        m.uid,
                        m.size,
                        m.internaldate,
                        json.dumps(sorted(m.flags)),
                        m.subject,
                        m.sender,
                        m.modseq,
                    )
                    for m in changed
                ],
            )

    async def drop_mailboxes(self, names: Iterable[str]) -> None:
        await self._run(self._drop_mailboxes_sync, list(names))

    def _drop_mailboxes_sync(self, names: list[str]) -> None:
        db = self._conn()
        with _transaction(db):
            db.executemany("delete from messages where mailbox = ?", [(n,) for n in names])
            db.executemany("delete from mailboxes where name = ?", [(n,) for n in names])

    # Bodies ---------------------------------------------------------------

    async def body(self, ref: MessageRef) -> bytes | None:
        return await self._run(self._body_sync, ref)

    def _body_sync(self, ref: MessageRef) -> bytes | None:
        row = (
            self._conn()
            .execute(
                "select b.data from messages m join blobs b on b.hash = m.hash"
                " where m.mailbox = ? and m.uidvalidity = ? and m.uid = ?",
                (ref.mailbox, ref.uidvalidity, ref.uid),
            )
            .fetchone()
        )
        return zstd.decompress(row[0]) if row else None

    async def put_bodies(self, bodies: Iterable[tuple[MessageRef, bytes]]) -> None:
        """Store bodies, compressed in the worker thread, in one transaction."""
        await self._run(self._put_bodies_sync, list(bodies))

    def _put_bodies_sync(self, bodies: list[tuple[MessageRef, bytes]]) -> None:
        db = self._conn()
        rows = [(ref, hashlib.sha256(data).hexdigest(), data) for ref, data in bodies]
        with _transaction(db):
            for ref, digest, data in rows:
                cur = db.execute(
                    "insert into blobs (hash, size, data) values (?, ?, ?)"
                    " on conflict (hash) do nothing",
                    (digest, len(data), zstd.compress(data, level=ZSTD_LEVEL)),
                )
                if cur.rowcount == 1:
                    # A new body: indexed in the transaction that stores it,
                    # so search never lags the cache.
                    _index(db, cur.lastrowid, data)
                db.execute(
                    "update messages set hash = ? where mailbox = ? and uidvalidity = ? and uid = ?",
                    (digest, ref.mailbox, ref.uidvalidity, ref.uid),
                )

    async def hash_of(self, ref: MessageRef) -> str | None:
        return await self._run(self._hash_of_sync, ref)

    def _hash_of_sync(self, ref: MessageRef) -> str | None:
        row = (
            self._conn()
            .execute(
                "select hash from messages where mailbox = ? and uidvalidity = ? and uid = ?",
                (ref.mailbox, ref.uidvalidity, ref.uid),
            )
            .fetchone()
        )
        return row[0] if row else None

    async def set_hash(self, ref: MessageRef, digest: str) -> bool:
        """Point a message at a body already stored. False when either is unknown."""
        return await self._run(self._set_hash_sync, ref, digest)

    def _set_hash_sync(self, ref: MessageRef, digest: str) -> bool:
        db = self._conn()
        with _transaction(db):
            cur = db.execute(
                "update messages set hash = ? where mailbox = ? and uidvalidity = ? and uid = ?"
                " and exists (select 1 from blobs where hash = ?)",
                (digest, ref.mailbox, ref.uidvalidity, ref.uid, digest),
            )
            return cur.rowcount == 1

    async def missing_bodies(self, limit: int) -> list[MessageRef]:
        return await self._run(self._missing_sync, limit)

    def _missing_sync(self, limit: int) -> list[MessageRef]:
        rows = (
            self._conn()
            .execute(
                "select m.mailbox, m.uidvalidity, m.uid from messages m"
                " join mailboxes b on b.name = m.mailbox and b.uidvalidity = m.uidvalidity"
                " where m.hash is null order by m.mailbox, m.uid desc limit ?",
                (limit,),
            )
            .fetchall()
        )
        return [MessageRef(*row) for row in rows]

    async def collect_garbage(self) -> int:
        """Drop bodies no message refers to. Returns how many."""
        return await self._run(self._gc_sync)

    def _gc_sync(self) -> int:
        db = self._conn()
        orphan = "not exists (select 1 from messages where messages.hash = blobs.hash)"
        with _transaction(db):
            db.execute(f"delete from fts where rowid in (select id from blobs where {orphan})")
            return db.execute(f"delete from blobs where {orphan}").rowcount

    async def search(self, query: str, limit: int = SEARCH_LIMIT) -> list[MessageRef]:
        """Messages whose cached body matches `query`, best first.

        `query` is FTS5 syntax (`deploy*`, `subject:invoice`, `"exact words"`).
        One FTS5 rejects as syntax is searched again as plain words.
        """
        return await self._run(self._search_sync, query, limit)

    def _search_sync(self, query: str, limit: int) -> list[MessageRef]:
        db = self._conn()
        sql = (
            "select m.mailbox, m.uidvalidity, m.uid from fts"
            " join blobs b on b.id = fts.rowid"
            " join messages m on m.hash = b.hash"
            " join mailboxes x on x.name = m.mailbox and x.uidvalidity = m.uidvalidity"
            f" where fts match ? order by {RANK}, m.internaldate desc limit ?"
        )
        try:
            rows = db.execute(sql, (query, limit)).fetchall()
        except sqlcipher.OperationalError:
            words = " ".join('"' + w.replace('"', '""') + '"' for w in query.split())
            if not words:
                return []
            rows = db.execute(sql, (words, limit)).fetchall()
        return [MessageRef(*row) for row in rows]

    async def stats(self) -> dict[str, int]:
        """Counts for .mailfs/status: shape is this program's own."""
        return await self._run(self._stats_sync)

    def _stats_sync(self) -> dict[str, int]:
        db = self._conn()
        messages, cached = db.execute("select count(*), count(hash) from messages").fetchone()
        blobs, raw, stored = db.execute(
            "select count(*), coalesce(sum(size), 0), coalesce(sum(length(data)), 0) from blobs"
        ).fetchone()
        return {
            "messages": messages,
            "bodies_cached": cached,
            "blobs": blobs,
            "bytes_raw": raw,
            "bytes_stored": stored,
        }


def _index(db: sqlcipher.Connection, blob_id: int | None, raw: bytes) -> None:
    if blob_id is None:
        raise CacheError("a stored body has no id")
    text = extract(raw)
    db.execute(
        "insert into fts (rowid, subject, sender, recipients, body) values (?, ?, ?, ?, ?)",
        (blob_id, text.subject, text.sender, text.recipients, text.body),
    )


def _ddl(db: sqlcipher.Connection, script: str) -> None:
    """Statement by statement: executescript() would COMMIT an open transaction."""
    for statement in script.split(";"):
        if statement.strip():
            db.execute(statement)


def _migrate_v1(db: sqlcipher.Connection) -> None:
    """v1 -> v2: blobs get an explicit id, and every stored body is indexed."""
    with _transaction(db):
        db.execute("alter table blobs rename to blobs_v1")
        _ddl(db, BLOBS + FTS)
        db.execute("insert into blobs (hash, size, data) select hash, size, data from blobs_v1")
        db.execute("drop table blobs_v1")
        for blob_id, data in db.execute("select id, data from blobs").fetchall():
            _index(db, blob_id, zstd.decompress(data))
        db.execute("update meta set value = ? where key = 'schema'", (str(SCHEMA_VERSION),))


class _transaction:
    """BEGIN/COMMIT on a connection in autocommit mode; ROLLBACK on error."""

    def __init__(self, db: sqlcipher.Connection) -> None:
        self._db = db

    def __enter__(self) -> None:
        self._db.execute("begin")

    def __exit__(self, kind: type[BaseException] | None, *_: object) -> None:
        self._db.execute("commit" if kind is None else "rollback")
