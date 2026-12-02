"""One IMAP/SMTP account: the server state, kept current, and the ops on it.

Two connections. The command connection serves every FUSE request under one
lock, because SELECT is per-connection state. The watch connection never
selects a mailbox: it runs NOTIFY (RFC 5465) on `personal` and IDLEs, and
the server pushes a STATUS line for each mailbox that changes. Measured on
Migadu: with a mailbox selected, NOTIFY and plain IDLE both pushed nothing
for it, while the unselected form pushed STATUS within seconds.
"""

from __future__ import annotations

import contextlib
import email.utils
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from email.header import decode_header, make_header
from typing import TYPE_CHECKING, Final

import anyio

from . import smtp
from .cache import Cache, CacheError, CacheMode
from .imap import (
    CommandFailed,
    Connection,
    ConnectionLost,
    ImapError,
    Literal,
    Result,
    connect,
    mailbox_arg,
)
from .imap_proto import (
    ParseError,
    Response,
    Value,
    as_int,
    as_text,
    format_seqset,
    pairs,
    parse_seqset,
)
from .managesieve import Code, SieveError
from .managesieve import session as sieve_session
from .model import (
    SCRIPT_OPS,
    ActivateScript,
    Append,
    CreateMailbox,
    DeleteMailbox,
    DeleteScript,
    Expunge,
    Mailbox,
    MessageMeta,
    MessageRef,
    Move,
    Op,
    PutScript,
    RenameMailbox,
    RenameScript,
    Send,
    SetFlags,
    View,
    build_view,
    describe,
    rewrite_ref,
)
from .sievetest import plan

if TYPE_CHECKING:
    from .config import AccountConfig
    from .drafts import Drafts
    from .journal import Journal
    from .managesieve import Session as SieveSession
    from .model import Entry
    from .sievetest import Outcome, SieveTester

log = logging.getLogger(__name__)

FETCH_ITEMS: Final = "UID FLAGS RFC822.SIZE INTERNALDATE ENVELOPE"
NOTIFY_SET: Final = "NOTIFY SET STATUS (personal (MessageNew MessageExpunge FlagChange MailboxName SubscriptionChange))"
BODY_CACHE_BYTES: Final = 64 << 20
# Bodies per prefetch FETCH. Small enough that a FUSE read queued behind the
# connection lock waits for one modest batch, not a whole mailbox.
PREFETCH_BATCH: Final = 25
CONNECT_WAIT: Final = 30.0

type ChangeListener = Callable[[str, set[str]], None]
"""Called with the account name and the mailboxes whose contents changed."""

MAILBOX_OPS: Final = (CreateMailbox, DeleteMailbox, RenameMailbox)

# ParseError: a server response this client cannot read is a remote fault too.
REMOTE_ERRORS: Final = (
    ImapError,
    ParseError,
    smtp.SmtpError,
    SieveError,
    OSError,
    TimeoutError,
)
# ManageSieve has no push: after a failed first load, try again this often.
SIEVE_RETRY: Final = 60.0


class StaleRef(ImapError):
    """The message is gone, or the mailbox was recreated under a new UIDVALIDITY."""


def _decode_header(value: Value) -> str:
    text = as_text(value) or ""
    try:
        return str(make_header(decode_header(text)))
    except ValueError, LookupError:
        return text


def _sender(env: list[Value]) -> str:
    addrs = env[2] if len(env) > 2 else None
    if not isinstance(addrs, list) or not addrs or not isinstance(addrs[0], list):
        return ""
    name, _adl, mbox, host = (addrs[0] + [None] * 4)[:4]
    if name:
        return _decode_header(name)
    return f"{as_text(mbox) or ''}@{as_text(host) or ''}"


def _internaldate(value: Value) -> float:
    text = (as_text(value) or "").strip()
    try:
        return datetime.strptime(text, "%d-%b-%Y %H:%M:%S %z").timestamp()
    except ValueError:
        return 0.0


def meta_from_fetch(items: dict[str, Value]) -> MessageMeta:
    env = items.get("ENVELOPE")
    env_list = env if isinstance(env, list) else []
    flags = items.get("FLAGS")
    return MessageMeta(
        uid=as_int(items["UID"]),
        size=as_int(items.get("RFC822.SIZE", 0)),
        internaldate=_internaldate(items.get("INTERNALDATE")),
        flags=frozenset(str(f) for f in flags) if isinstance(flags, list) else frozenset(),
        subject=_decode_header(env_list[1]) if len(env_list) > 1 else "",
        sender=_sender(env_list),
        modseq=_modseq(items.get("MODSEQ")),
    )


def _modseq(value: Value) -> int:
    if isinstance(value, list) and value and isinstance(value[0], int):
        return value[0]
    return 0


def _code(r: Response, name: str) -> list[Value] | None:
    if r.code and str(r.code[0]).upper() == name:
        return r.code
    return None


def _copyuid(result: Result) -> tuple[int, int] | None:
    """(uidvalidity, new uid) from COPYUID, for a single-message copy or move."""
    for r in [*result.untagged, result.status]:
        code = _code(r, "COPYUID")
        if code and len(code) >= 4:
            dest = parse_seqset(str(code[3]))
            if len(dest) == 1:
                return as_int(code[1]), dest.pop()
    return None


class Account:
    def __init__(
        self,
        cfg: AccountConfig,
        journal: Journal,
        on_change: ChangeListener,
        cache: Cache | None = None,
        drafts: Drafts | None = None,
        sieve_tester: SieveTester | None = None,
    ) -> None:
        self.cfg = cfg
        self.name = cfg.name
        self.journal = journal
        self.cache = cache
        self.drafts = drafts
        self.sieve_tester = sieve_tester
        # Why the last `.final` rename in send/ failed; None once one succeeds.
        self.send_error: str | None = None
        # The server's Sieve scripts, by name, and the active one ("" for none).
        self.scripts: dict[str, bytes] = {}
        self.active_script = ""
        self.sieve_loaded = False
        # The last refusal or warning from the Sieve server, for status.
        self.sieve_error: str | None = None
        self.sieve_warnings: str | None = None
        self._prefetch_wake = anyio.Event()
        # Bodies of messages moved through mailfs, by their new ref: carried
        # over to the new UID's row once a resync has created it.
        self._moved_hashes: dict[MessageRef, str] = {}
        self.cache_stats: dict[str, int] = {}
        self._on_change = on_change
        self._password = ""
        self._conn: Connection | None = None
        self._ready = anyio.Event()
        self._lock = anyio.Lock()
        self.mailboxes: dict[str, Mailbox] = {}
        self._dirty: set[str] = set()
        self._relist = False
        self._wake = anyio.Event()
        self._bodies: dict[MessageRef, bytes] = {}
        self._view: View | None = None
        self.connected = False
        self.watching = False
        self.error: str | None = None
        self.first_sync = anyio.Event()
        # Serialises everything that reads or rewrites the journal, so two
        # commits cannot both run ops[0].
        self._journal_lock = anyio.Lock()

    # Lifecycle ------------------------------------------------------------

    async def run(self) -> None:
        """Keep the account current until cancelled. Never raises for a remote fault.

        `first_sync` is set after the first sync attempt, whether it worked or
        not, so a mount of several accounts waits for none that is down.
        The caller loads the journal first.

        With a cache, its state is served before anything touches the network:
        `first_sync` is set as soon as it is loaded, and QRESYNC catches up.
        """
        try:
            await self._open_cache()
            self._password = await self.cfg.password()
        except (OSError, ValueError) as exc:
            self.error = f"no password: {exc}"
            log.error("%s: %s", self.name, self.error)
            self.first_sync.set()
            return
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(self._supervised, self._keeper)
                tg.start_soon(self._supervised, self._syncer)
                tg.start_soon(self._supervised, self._watcher)
                if self.cache is not None and self.cfg.cache is CacheMode.FULL:
                    tg.start_soon(self._supervised, self._prefetcher)
                if self.cfg.sieve is not None:
                    tg.start_soon(self._supervised, self._load_scripts)
        finally:
            if self.cache is not None:
                with anyio.CancelScope(shield=True):
                    await self.cache.close()

    async def _open_cache(self) -> None:
        if self.cache is None:
            return
        try:
            await self.cache.open()
            self.mailboxes = await self.cache.load()
        except CacheError as exc:
            # Serving without the cache beats not serving at all; status says why.
            self.error = f"cache disabled: {exc}"
            log.error("%s: %s", self.name, self.error)
            self.cache = None
            return
        self._invalidate_view()
        if self.mailboxes:
            log.info(
                "%s: %d mailboxes, %d messages from the cache",
                self.name,
                len(self.mailboxes),
                sum(len(b.messages) for b in self.mailboxes.values()),
            )
            self.first_sync.set()

    async def _supervised(self, loop: Callable[[], Awaitable[None]]) -> None:
        """Restart `loop` on any fault. One account's bug must not unmount the others."""
        backoff = 1.0
        while True:
            try:
                await loop()
            except Exception:
                log.exception("%s: %s crashed; restarting", self.name, loop.__name__)
            await anyio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    async def _keeper(self) -> None:
        backoff = 1.0
        while True:
            try:
                async with connect(self.cfg.imap, self.cfg.user, self._password) as conn:
                    await conn.enable("QRESYNC", "UTF8=ACCEPT")
                    self._conn = conn
                    self.connected = True
                    self.error = None
                    self._ready.set()
                    # First connect, or pushes missed while disconnected.
                    self._relist = True
                    self._dirty.update(self.mailboxes)
                    self._wake.set()
                    backoff = 1.0
                    await anyio.sleep_forever()
            except REMOTE_ERRORS as exc:
                self.error = f"command connection: {exc}"
                log.warning("%s: %s", self.name, self.error)
                self.first_sync.set()
            self.connected = False
            self._conn = None
            self._ready = anyio.Event()
            await anyio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    @contextlib.asynccontextmanager
    async def _locked(self) -> AsyncIterator[Connection]:
        async with self._lock:
            with anyio.fail_after(CONNECT_WAIT):
                await self._ready.wait()
            conn = self._conn
            if conn is None:
                raise ConnectionLost("not connected")
            try:
                yield conn
            except ConnectionLost, TimeoutError:
                conn.abort()
                raise
            except BaseException:
                if conn.broken:
                    conn.abort()
                raise

    # Sync -----------------------------------------------------------------

    async def _relist_mailboxes(self, conn: Connection) -> None:
        result = await conn.command("LIST", '""', '"*"')
        seen: dict[str, Mailbox] = {}
        for r in result.of("LIST"):
            attrs, delim, raw_name = r.values[:3]
            name = as_text(raw_name) or ""
            attributes = (
                frozenset(str(a) for a in attrs) if isinstance(attrs, list) else frozenset()
            )
            box = self.mailboxes.get(name)
            if box is None:
                box = Mailbox(name, as_text(delim), attributes)
            else:
                box.attributes = attributes
                box.delimiter = as_text(delim)
            seen[name] = box
        gone = set(self.mailboxes) - set(seen)
        self.mailboxes = seen
        for name in gone:
            self._dirty.discard(name)
        if gone and self.cache is not None:
            await self.cache.drop_mailboxes(gone)

    async def _select(self, conn: Connection, name: str, *extra: str) -> Result:
        conn.selected = None
        result = await conn.command("SELECT", mailbox_arg(name), *extra)
        conn.selected = name
        return result

    async def _sync(self, conn: Connection, name: str) -> bool:
        """Bring one mailbox up to date. True when its contents changed."""
        box = self.mailboxes.get(name)
        if box is None or not box.selectable:
            return False
        qresync = "QRESYNC" in conn.enabled
        incremental = qresync and box.synced and box.uidvalidity and box.highestmodseq
        if incremental:
            result = await self._select(
                conn, name, f"(QRESYNC ({box.uidvalidity} {box.highestmodseq}))"
            )
        elif "CONDSTORE" in conn.capabilities:
            result = await self._select(conn, name, "(CONDSTORE)")
        else:
            result = await self._select(conn, name)

        uidvalidity = uidnext = modseq = 0
        exists = 0
        vanished: set[int] = set()
        # RFC 7162: with QRESYNC, what precedes [CLOSED] is about the mailbox
        # that was selected before, and its VANISHED must not land here.
        untagged = result.untagged
        closed = [i for i, r in enumerate(untagged) if _code(r, "CLOSED") is not None]
        if closed:
            untagged = untagged[closed[-1] + 1 :]
        for r in untagged:
            if r.kind == "EXISTS" and r.number is not None:
                exists = r.number
            elif r.kind == "VANISHED":
                vanished |= parse_seqset(str(r.values[-1]))
            elif code := _code(r, "UIDVALIDITY"):
                uidvalidity = as_int(code[1])
            elif code := _code(r, "UIDNEXT"):
                uidnext = as_int(code[1])
            elif code := _code(r, "HIGHESTMODSEQ"):
                modseq = as_int(code[1])

        before = (box.uidvalidity, dict(box.messages))
        if uidvalidity != box.uidvalidity:
            box.messages = {}
            incremental = False
        for uid in vanished:
            box.messages.pop(uid, None)

        if exists:
            items = FETCH_ITEMS + (" MODSEQ" if "CONDSTORE" in conn.capabilities else "")
            args = ["UID", "FETCH", "1:*", f"({items})"]
            if incremental:
                args.append(f"(CHANGEDSINCE {box.highestmodseq})")
            fetched = await conn.command(*args)
            fresh: dict[int, MessageMeta] = {}
            for r in fetched.of("FETCH"):
                fields = pairs(r.values[0])
                if "UID" in fields and "ENVELOPE" in fields:
                    meta = meta_from_fetch(fields)
                    fresh[meta.uid] = meta
                elif "UID" in fields and "FLAGS" in fields:
                    # A flag-only update the server volunteered.
                    uid = as_int(fields["UID"])
                    old = box.messages.get(uid)
                    if old is not None:
                        flags = fields["FLAGS"]
                        if isinstance(flags, list):
                            fresh[uid] = MessageMeta(
                                old.uid,
                                old.size,
                                old.internaldate,
                                frozenset(str(f) for f in flags),
                                old.subject,
                                old.sender,
                                _modseq(fields.get("MODSEQ")),
                            )
            if incremental:
                box.messages.update(fresh)
            else:
                box.messages = fresh
        else:
            box.messages = {}

        box.uidvalidity = uidvalidity
        box.uidnext = uidnext
        box.highestmodseq = modseq
        box.synced = True
        old_uidvalidity, old_messages = before
        if self.cache is not None:
            reset = old_uidvalidity != uidvalidity
            await self.cache.save_mailbox(
                box,
                changed=[
                    m for uid, m in box.messages.items() if reset or old_messages.get(uid) != m
                ],
                removed=[] if reset else [uid for uid in old_messages if uid not in box.messages],
                reset=reset,
            )
        changed = before != (box.uidvalidity, box.messages)
        if changed:
            self._prefetch_wake.set()
        return changed

    async def resync(self, names: set[str], *, relist: bool = False) -> None:
        """Sync now, and tell the listener what changed."""
        changed: set[str] = set()
        async with self._locked() as conn:
            if relist:
                before = set(self.mailboxes)
                await self._relist_mailboxes(conn)
                changed |= before ^ set(self.mailboxes)
                names = names | (set(self.mailboxes) - before)
            for name in names:
                if await self._sync(conn, name):
                    changed.add(name)
        self._invalidate_view()
        if changed or relist:
            self._on_change(self.name, changed)

    async def _syncer(self) -> None:
        while True:
            await self._wake.wait()
            self._wake = anyio.Event()
            names, self._dirty = self._dirty, set()
            relist, self._relist = self._relist, False
            try:
                await self.resync(names, relist=relist)
            except REMOTE_ERRORS as exc:
                log.warning("%s: sync failed, will retry on the next push: %s", self.name, exc)
                self._dirty |= names
                self._relist |= relist
            self.first_sync.set()

    def _on_push(self, r: Response) -> None:
        if r.kind == "STATUS" and len(r.values) >= 2:
            name = as_text(r.values[0]) or ""
            items = pairs(r.values[1])
            box = self.mailboxes.get(name)
            if box is None:
                self._relist = True
            elif (
                items.get("UIDVALIDITY", box.uidvalidity) != box.uidvalidity
                or items.get("UIDNEXT", box.uidnext) != box.uidnext
                or items.get("HIGHESTMODSEQ", box.highestmodseq) != box.highestmodseq
                or items.get("MESSAGES", len(box.messages)) != len(box.messages)
            ):
                self._dirty.add(name)
            else:
                return
        elif r.kind == "LIST":
            self._relist = True
        elif r.kind in ("EXISTS", "EXPUNGE", "FETCH", "VANISHED"):
            self._dirty.add("INBOX")
        else:
            return
        log.debug("%s: push %s", self.name, r.kind)
        self._wake.set()

    async def _watcher(self) -> None:
        backoff = 1.0
        while True:
            try:
                async with connect(self.cfg.imap, self.cfg.user, self._password) as conn:
                    if "NOTIFY" in conn.capabilities:
                        result = await conn.command(NOTIFY_SET)
                    else:
                        log.info("%s: no NOTIFY; push covers INBOX only", self.name)
                        result = await conn.command("SELECT", "INBOX")
                    for r in result.untagged:
                        self._on_push(r)
                    self.watching = True
                    backoff = 1.0
                    while True:
                        await conn.idle(self._on_push)
            except REMOTE_ERRORS as exc:
                log.warning("%s: watch connection: %s", self.name, exc)
            self.watching = False
            await anyio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    # The view -------------------------------------------------------------

    def _invalidate_view(self) -> None:
        self._view = None

    @property
    def view(self) -> View:
        if self._view is None:
            ops = self.journal.ops if self.journal.paused else []
            self._view = build_view(self.mailboxes, ops, self.scripts, self.active_script)
        return self._view

    # Sieve -----------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _sieve(self) -> AsyncIterator[SieveSession]:
        if self.cfg.sieve is None:
            raise SieveError("sieve", "not enabled for this account")
        async with sieve_session(self.cfg.sieve, self.cfg.user, self._password) as s:
            yield s

    async def _load_scripts(self) -> None:
        # A retry, not a poll: nothing tells a client that the server is back.
        while True:
            if await self.refresh_scripts():
                await anyio.sleep_forever()
            await anyio.sleep(SIEVE_RETRY)

    async def refresh_scripts(self) -> bool:
        """Read every script from the server. Never raises for a remote fault."""
        try:
            async with self._sieve() as s:
                listed = await s.list_scripts()
                scripts = {script.name: await s.get_script(script.name) for script in listed}
        except REMOTE_ERRORS as exc:
            self.sieve_error = f"loading scripts: {exc}"
            log.warning("%s: sieve: %s", self.name, self.sieve_error)
            return False
        self.scripts = scripts
        self.active_script = next((s.name for s in listed if s.active), "")
        self.sieve_loaded = True
        self._invalidate_view()
        return True

    async def save_script(self, name: str, text: bytes) -> None:
        """Store a script, or record it when paused. The server checks it either
        way: PUTSCRIPT does, and while paused CHECKSCRIPT does it now, so a
        commit cannot fail on a script known to be wrong."""
        try:
            if not text.strip():
                raise SieveError("save", "an empty script keeps every message; rm it instead")
            if self.journal.paused:
                async with self._sieve() as s:
                    self.sieve_warnings = await s.check_script(text) or None
            await self.submit(PutScript(name, text))
        except SieveError as exc:
            self.sieve_error = f"{name}: {exc.text}"
            raise
        self.sieve_error = None

    async def dry_run(self, script: str, mailbox: str) -> list[tuple[Entry, Outcome]]:
        """`script` as the view holds it, run on each message `mailbox` shows."""
        view = self.view
        text = view.scripts.get(script)
        box = view.mailboxes.get(mailbox)
        if text is None or box is None:
            missing = f"script {script!r}" if text is None else f"mailbox {mailbox!r}"
            raise SieveError("dry-run", f"no {missing}", Code.NONEXISTENT)
        if self.sieve_tester is None:
            raise SieveError("dry-run", "sieve-test is not installed")
        entries = sorted(box.entries.values(), key=lambda e: e.name)
        messages: list[tuple[Entry, bytes]] = []
        for entry in entries:
            try:
                raw = (
                    await self.body(entry.source)
                    if isinstance(entry.source, MessageRef)
                    else entry.source
                )
            except StaleRef:
                continue
            messages.append((entry, raw))
        recipient = email.utils.parseaddr(self.cfg.address)[1] or self.cfg.user
        outcomes = await self.sieve_tester.run(
            text, [(raw, mailbox) for _, raw in messages], recipient=recipient
        )
        return [(entry, outcome) for (entry, _), outcome in zip(messages, outcomes, strict=True)]

    async def apply_script(self, script: str, mailbox: str) -> int:
        """Do to stored mail what `script` would do on delivery: moves, Trash
        for a discard, added flags. Each change is an ordinary op, so paused
        mode shows them before a commit. Returns how many ops were made."""
        trash = self.special("\\Trash", "Trash")
        count = 0
        for entry, outcome in await self.dry_run(script, mailbox):
            if not isinstance(entry.source, MessageRef) or outcome.error is not None:
                continue
            p = plan(outcome, mailbox)
            if not p.flags <= entry.flags:
                await self.submit(SetFlags(entry.source, entry.flags | p.flags))
                count += 1
            dest = trash if p.trash else p.dest
            if dest is not None and dest != mailbox and dest in self.view.mailboxes:
                await self.submit(Move(entry.source, dest))
                count += 1
        return count

    def special(self, use: str, fallback: str) -> str | None:
        for box in self.mailboxes.values():
            if box.has_use(use):
                return box.name
        return fallback if fallback in self.mailboxes else None

    # Reading --------------------------------------------------------------

    async def body(self, ref: MessageRef) -> bytes:
        """Memory, then the disk cache, then the server (stored on the way back)."""
        cached = self._bodies.get(ref)
        if cached is not None:
            self._bodies[ref] = self._bodies.pop(ref)
            return cached
        if self.cache is not None and (data := await self.cache.body(ref)) is not None:
            self._remember(ref, data)
            return data
        async with self._locked() as conn:
            fetched = await self._fetch_bodies(conn, ref.mailbox, ref.uidvalidity, [ref.uid])
        data = fetched.get(ref.uid)
        if data is None:
            raise StaleRef(f"{ref.mailbox}#{ref.uid} is gone")
        if self.cache is not None:
            await self.cache.put_bodies([(ref, data)])
        self._remember(ref, data)
        return data

    async def _fetch_bodies(
        self, conn: Connection, mailbox: str, uidvalidity: int, uids: list[int]
    ) -> dict[int, bytes]:
        """`BODY.PEEK[]` of some UIDs, by UID. Missing ones are gone from the server."""
        box = self.mailboxes.get(mailbox)
        if conn.selected != mailbox or box is None or box.uidvalidity != uidvalidity:
            result = await self._select(conn, mailbox)
            for r in result.untagged:
                if (code := _code(r, "UIDVALIDITY")) and as_int(code[1]) != uidvalidity:
                    raise StaleRef(f"{mailbox} has a new UIDVALIDITY")
        fetched = await conn.command("UID", "FETCH", format_seqset(uids), "(UID BODY.PEEK[])")
        out: dict[int, bytes] = {}
        for r in fetched.of("FETCH"):
            fields = pairs(r.values[0])
            data = fields.get("BODY[]")
            uid = fields.get("UID")
            if isinstance(uid, int) and isinstance(data, bytes):
                out[uid] = data
        return out

    async def _prefetcher(self) -> None:
        """Download every body the cache lacks, in batches, after each change.

        The connection lock is released between batches, so a FUSE read waits
        for at most one batch.
        """
        cache = self.cache
        if cache is None:
            return
        while True:
            fetched = 0
            while missing := await cache.missing_bodies(PREFETCH_BATCH):
                by_box: dict[tuple[str, int], list[int]] = {}
                for ref in missing:
                    by_box.setdefault((ref.mailbox, ref.uidvalidity), []).append(ref.uid)
                stored: list[tuple[MessageRef, bytes]] = []
                for (mailbox, uidvalidity), uids in by_box.items():
                    try:
                        async with self._locked() as conn:
                            bodies = await self._fetch_bodies(conn, mailbox, uidvalidity, uids)
                    except StaleRef:
                        continue
                    stored += [(MessageRef(mailbox, uidvalidity, u), b) for u, b in bodies.items()]
                if not stored:
                    # Rows the server no longer has; the next sync drops them.
                    break
                await cache.put_bodies(stored)
                fetched += len(stored)
            if fetched:
                dropped = await cache.collect_garbage()
                log.info("%s: cached %d bodies, dropped %d", self.name, fetched, dropped)
            self.cache_stats = await cache.stats()
            await self._prefetch_wake.wait()
            self._prefetch_wake = anyio.Event()

    def _remember(self, ref: MessageRef, data: bytes) -> None:
        self._bodies[ref] = data
        total = sum(len(v) for v in self._bodies.values())
        while total > BODY_CACHE_BYTES and len(self._bodies) > 1:
            oldest = next(iter(self._bodies))
            total -= len(self._bodies.pop(oldest))

    # Writing --------------------------------------------------------------

    async def _settle(self, touched: set[str], *, relist: bool) -> None:
        """Resync after a change that already happened. Never raises.

        The change is done; failing the syscall now would make the user
        repeat it. A sync that fails is left to the syncer.
        """
        try:
            await self.resync(touched, relist=relist)
        except REMOTE_ERRORS as exc:
            log.warning("%s: resync after change failed, deferring: %s", self.name, exc)
            self._dirty |= touched
            self._relist |= relist
            self._wake.set()
        if self.cache is not None and self._moved_hashes:
            # Rows the resync did not create yet stay pending for the next one.
            try:
                for ref, digest in list(self._moved_hashes.items()):
                    if await self.cache.set_hash(ref, digest):
                        del self._moved_hashes[ref]
            except CacheError as exc:
                log.warning("%s: cache: %s", self.name, exc)

    async def submit(self, op: Op) -> None:
        """Run `op` now, or record it when paused."""
        async with self._journal_lock:
            if self.journal.paused:
                self.journal.ops.append(op)
                await self.journal.save()
                self._invalidate_view()
                self._on_change(self.name, set(self.mailboxes))
                return
        touched, _ = await self._execute(op)
        await self._settle(touched, relist=isinstance(op, MAILBOX_OPS))
        if isinstance(op, SCRIPT_OPS):
            await self.refresh_scripts()

    async def commit(self) -> int:
        async with self._journal_lock:
            return await self._commit()

    async def _commit(self) -> int:
        """Replay the journal in order. Returns how many ops ran.

        Stops at the first failure and keeps it and everything after it.
        A Send leaves the journal the moment SMTP accepts it, before it is
        filed in Sent: a crash in between must not send it again.
        """
        done = 0
        touched: set[str] = set()
        relist = False
        scripts = False

        async def drop_head() -> None:
            self.journal.ops.pop(0)
            await self.journal.save()

        try:
            while self.journal.ops:
                op = self.journal.ops[0]
                try:
                    boxes, moved = await self._execute(op, on_sent=drop_head)
                except REMOTE_ERRORS as exc:
                    self.journal.last_error = f"{describe(op)}: {exc}"
                    raise
                if not isinstance(op, Send):
                    self.journal.ops.pop(0)
                if moved is not None:
                    self.journal.ops = [
                        rewrite_ref(o, moved[0], moved[1]) for o in self.journal.ops
                    ]
                touched |= boxes
                relist |= isinstance(op, MAILBOX_OPS)
                scripts |= isinstance(op, SCRIPT_OPS)
                done += 1
                await self.journal.save()
            self.journal.last_error = None
        finally:
            await self.journal.save()
            self._invalidate_view()
            await self._settle(touched, relist=relist)
            if scripts:
                await self.refresh_scripts()
        return done

    async def discard(self) -> int:
        async with self._journal_lock:
            count = len(self.journal.ops)
            self.journal.ops = []
            self.journal.last_error = None
            await self.journal.save()
        self._invalidate_view()
        self._on_change(self.name, set(self.mailboxes))
        return count

    async def cancel_send(self, name: str) -> None:
        async with self._journal_lock:
            self.journal.ops = [
                op for op in self.journal.ops if not (isinstance(op, Send) and op.name == name)
            ]
            await self.journal.save()
        self._invalidate_view()

    async def set_paused(self, paused: bool) -> None:
        async with self._journal_lock:
            if not paused and self.journal.ops:
                await self._commit()
            self.journal.paused = paused
            await self.journal.save()
        self._invalidate_view()
        self._on_change(self.name, set(self.mailboxes))

    async def _execute(
        self, op: Op, *, on_sent: Callable[[], Awaitable[None]] | None = None
    ) -> tuple[set[str], tuple[MessageRef, MessageRef] | None]:
        """Run one op on the server: (mailboxes to resync, (old, new) ref if it moved).

        `on_sent` runs after SMTP accepts a Send and before it is filed in Sent.
        """
        log.info("%s: %s", self.name, describe(op))
        match op:
            case Move(ref=ref, dest=dest):
                digest = await self.cache.hash_of(ref) if self.cache is not None else None
                async with self._locked() as conn:
                    await self._check_ref(conn, ref)
                    if "MOVE" in conn.capabilities:
                        result = await conn.command("UID", "MOVE", str(ref.uid), mailbox_arg(dest))
                    else:
                        result = await conn.command("UID", "COPY", str(ref.uid), mailbox_arg(dest))
                        await self._expunge_uid(conn, ref.uid)
                copied = _copyuid(result)
                moved = (ref, MessageRef(dest, *copied)) if copied else None
                if moved is not None and digest is not None:
                    self._moved_hashes[moved[1]] = digest
                return {ref.mailbox, dest}, moved
            case Expunge(ref=ref):
                async with self._locked() as conn:
                    await self._check_ref(conn, ref)
                    await self._expunge_uid(conn, ref.uid)
                return {ref.mailbox}, None
            case SetFlags(ref=ref, flags=flags):
                async with self._locked() as conn:
                    await self._check_ref(conn, ref)
                    await conn.command(
                        "UID",
                        "STORE",
                        str(ref.uid),
                        "FLAGS.SILENT",
                        f"({' '.join(sorted(flags))})",
                    )
                return {ref.mailbox}, None
            case Append(mailbox=mailbox, data=data, flags=flags):
                async with self._locked() as conn:
                    await conn.command(
                        "APPEND",
                        mailbox_arg(mailbox),
                        f"({' '.join(sorted(flags))})",
                        Literal(data),
                    )
                return {mailbox}, None
            case CreateMailbox(name=name):
                async with self._locked() as conn:
                    await conn.command("CREATE", mailbox_arg(name))
                return {name}, None
            case DeleteMailbox(name=name):
                async with self._locked() as conn:
                    if conn.selected == name:
                        await conn.command(
                            "UNSELECT" if "UNSELECT" in conn.capabilities else "CLOSE"
                        )
                        conn.selected = None
                    await conn.command("DELETE", mailbox_arg(name))
                return set(), None
            case RenameMailbox(old=old, new=new):
                async with self._locked() as conn:
                    if conn.selected == old:
                        await conn.command(
                            "UNSELECT" if "UNSELECT" in conn.capabilities else "CLOSE"
                        )
                        conn.selected = None
                    await conn.command("RENAME", mailbox_arg(old), mailbox_arg(new))
                return {new}, None
            case Send():
                await smtp.send_message(
                    self.cfg.smtp,
                    self.cfg.user,
                    self._password,
                    op.sender,
                    list(op.recipients),
                    op.wire,
                )
                if on_sent is not None:
                    await on_sent()
                sent = self.special("\\Sent", "Sent")
                if sent is None:
                    return set(), None
                try:
                    async with self._locked() as conn:
                        await conn.command(
                            "APPEND", mailbox_arg(sent), "(\\Seen)", Literal(op.stored)
                        )
                except REMOTE_ERRORS as exc:
                    # The mail is out. Failing here would leave it queued to send again.
                    log.error(
                        "%s: sent %r but could not file it in %s: %s",
                        self.name,
                        op.name,
                        sent,
                        exc,
                    )
                return {sent}, None
            case PutScript(name=n, text=t):
                async with self._sieve() as s:
                    self.sieve_warnings = await s.put_script(n, t) or None
                return set(), None
            case DeleteScript(name=n):
                async with self._sieve() as s:
                    await s.delete_script(n)
                return set(), None
            case RenameScript(old=o, new=n):
                async with self._sieve() as s:
                    await s.rename_script(o, n)
                return set(), None
            case ActivateScript(name=n):
                async with self._sieve() as s:
                    await s.set_active(n)
                return set(), None

    async def _check_ref(self, conn: Connection, ref: MessageRef) -> None:
        result = await self._select(conn, ref.mailbox)
        for r in result.untagged:
            if (code := _code(r, "UIDVALIDITY")) and as_int(code[1]) != ref.uidvalidity:
                raise StaleRef(f"{ref.mailbox} has a new UIDVALIDITY")

    async def _expunge_uid(self, conn: Connection, uid: int) -> None:
        if "UIDPLUS" not in conn.capabilities:
            # Plain EXPUNGE also removes every other \Deleted message.
            raise CommandFailed(
                "UID EXPUNGE",
                Response(tag=None, kind="NO", text="server lacks UIDPLUS"),
            )
        await conn.command("UID", "STORE", str(uid), "+FLAGS.SILENT", "(\\Deleted)")
        await conn.command("UID", "EXPUNGE", str(uid))

    # Status ---------------------------------------------------------------

    def status(self) -> dict[str, object]:
        """The `.mailfs/status` document. Shape is this program's own."""
        return {
            "account": self.name,
            "paused": self.journal.paused,
            "connected": self.connected,
            "push": self.watching,
            "pending": [describe(op) for op in self.journal.ops],
            "last_error": self.journal.last_error,
            "send_error": self.send_error,
            **(
                {
                    "sieve": {
                        "loaded": self.sieve_loaded,
                        "scripts": sorted(self.scripts),
                        "active": self.active_script or None,
                        "error": self.sieve_error,
                        "warnings": self.sieve_warnings,
                    }
                }
                if self.cfg.sieve is not None
                else {}
            ),
            "error": self.error,
            "mailboxes": {n: len(b.messages) for n, b in sorted(self.mailboxes.items())},
            "cache": {
                "mode": self.cfg.cache.value if self.cache is not None else CacheMode.OFF.value,
                **self.cache_stats,
            },
            "time": time.time(),
        }
