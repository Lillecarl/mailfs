"""The pyfuse3 operations.

    <mount>/<account>/<mailbox>/.../000042_Subject.eml   one message, read-only
    <mount>/<account>/send/                              drafts; rename one to NAME.final to send
    <mount>/<account>/send/TEMPLATE.eml                  read-only: a message to copy
    <mount>/<account>/.sieve/NAME.sieve                  a Sieve script; saving stores it
    <mount>/<account>/.sieve/active                      the active script's name; write to switch
    <mount>/<account>/.mailfs/status                     JSON: connection, pause, pending ops
    <mount>/<account>/.mailfs/ctl                        write: pause resume commit discard sync
    <mount>/<account>/.mailfs/paused                     exists while paused; touch / rm

Writes into a mailbox directory or `send/` are uploads, held in memory. One
in a mailbox is appended once, when the file is closed after writing or
renamed to its final name. One in `send/` is a draft, saved on close to the
account's state directory, and sent only under a name ending in `.final`:
by a rename, or on close for a file created under that name (`cp`). A name
that starts with a dot is never acted on, so an editor's swap file or
rsync's temporary is just a local scratch file.

An exception out of a handler other than FUSEError ends pyfuse3.main() and
leaves a dead mount, so every handler goes through `_guard`.
"""

from __future__ import annotations

import errno
import functools
import json
import logging
import os
import stat
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Concatenate, Final

import pyfuse3

from .account import REMOTE_ERRORS, StaleRef
from .compose import ComposeError, compose, template
from .managesieve import Code, SieveError
from .model import (
    ActivateScript,
    Append,
    CreateMailbox,
    DeleteMailbox,
    DeleteScript,
    Entry,
    Expunge,
    MessageRef,
    Move,
    RenameMailbox,
    RenameScript,
    Send,
    SetFlags,
)
from .sievetest import plan

if TYPE_CHECKING:
    from .account import Account
    from .model import View

log = logging.getLogger(__name__)

TTL: Final = 1.0
SEND_DIR: Final = "send"
# The path of send/'s uploads in their keys: no mailbox can have it.
SEND_PATH: Final = ("\0send",)
TEMPLATE: Final = "TEMPLATE.eml"
FINAL: Final = ".final"
SIEVE_DIR: Final = ".sieve"
SIEVE_PATH: Final = ("\0sieve",)
SCRIPT_EXT: Final = ".sieve"
ACTIVE: Final = "active"
TRY_DIR: Final = "try"
SIEVE_ERRNO: Final[dict[str, int]] = {
    Code.ACTIVE: errno.EBUSY,
    Code.NONEXISTENT: errno.ENOENT,
    Code.ALREADYEXISTS: errno.EEXIST,
    Code.QUOTA: errno.EDQUOT,
}
META_DIR: Final = ".mailfs"
SEARCH_DIR: Final = ".search"
# How long one query's results answer lookups before the index is asked again.
SEARCH_TTL: Final = 2.0
RECENT_SEARCHES: Final = 20
STATUS: Final = "status"
CTL: Final = "ctl"
PAUSED: Final = "paused"
XATTR_FLAGS: Final = "user.mail.flags"
XATTRS_RO: Final = (
    "user.mail.subject",
    "user.mail.from",
    "user.mail.uid",
    "user.mail.mailbox",
)
UNSETTABLE_FLAGS: Final = frozenset({"\\Recent"})


class K(Enum):
    ROOT = "root"
    ACCOUNT = "account"
    BOX = "box"
    MESSAGE = "message"
    META = "meta"
    META_FILE = "meta-file"
    SEND = "send"
    PENDING_SEND = "pending-send"
    TEMPLATE = "template"
    SIEVE = "sieve"
    SCRIPT = "script"
    """<account>/.sieve/NAME.sieve, name = the script's name."""
    SIEVE_ACTIVE = "sieve-active"
    TRIES = "tries"
    """<account>/.sieve/try/: one directory per script."""
    TRY = "try"
    """<account>/.sieve/try/<script>/, path = (script,)."""
    TRY_BOX = "try-box"
    """A report: the script run on one mailbox, name = the mailbox's path joined by "+"."""
    UPLOAD = "upload"
    SEARCHES = "searches"
    """<account>/.search/: one directory per query looked up."""
    SEARCH = "search"
    """<account>/.search/<query>/, path = (query,)."""
    HIT = "hit"
    """A symlink in a query directory, name = link name."""


# (kind, account, mailbox path or mailbox name, file name). Unused parts are "".
type Key = tuple[K, str, tuple[str, ...], str]
ROOT_KEY: Final[Key] = (K.ROOT, "", (), "")


class InodeTable:
    def __init__(self) -> None:
        self._by_key: dict[Key, int] = {ROOT_KEY: pyfuse3.ROOT_INODE}
        self._by_ino: dict[int, Key] = {pyfuse3.ROOT_INODE: ROOT_KEY}
        self._next = pyfuse3.ROOT_INODE + 1

    def ino(self, key: Key) -> int:
        found = self._by_key.get(key)
        if found is not None:
            return found
        ino, self._next = self._next, self._next + 1
        self._by_key[key] = ino
        self._by_ino[ino] = key
        return ino

    def rekey(self, old: Key, new: Key) -> None:
        """After a rename: the kernel keeps the inode under its new name, so
        the inode must find the new key. Any inode `new` had is the replaced
        file's; it resolves to `new` too, which the kernel no longer asks."""
        ino = self._by_key.pop(old, None)
        if ino is None:
            return
        self._by_key[new] = ino
        self._by_ino[ino] = new

    def key(self, ino: int) -> Key:
        found = self._by_ino.get(ino)
        if found is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        return found


@dataclass(slots=True)
class Upload:
    data: bytearray = field(default_factory=bytearray)
    mtime: float = field(default_factory=time.time)
    dirty: bool = False
    """Changed since it was last acted on."""
    edited: bool = False
    """Ever written to or truncated. A refused save is clean but edited."""
    stored: bool = False
    """Its last content reached the server (or the journal, when paused)."""

    def change(self) -> None:
        self.dirty = self.edited = True
        self.stored = False
        self.mtime = time.time()


class HandleKind(Enum):
    READ = "read"
    UPLOAD = "upload"
    CTL = "ctl"


@dataclass(slots=True)
class Handle:
    key: Key
    kind: HandleKind
    data: bytes | bytearray = b""
    upload: Upload | None = None


def _guard[**P, R](
    fn: Callable[Concatenate[MailFs, P], Awaitable[R]],
) -> Callable[Concatenate[MailFs, P], Awaitable[R]]:
    @functools.wraps(fn)
    async def wrapper(self: MailFs, *args: P.args, **kwargs: P.kwargs) -> R:
        # Every request that names its caller passes here. read, write and
        # readdir name none, but they need a handle that open/opendir, which
        # do, handed out.
        if self.allowed_uids is not None:
            ctx = next((a for a in args if isinstance(a, pyfuse3.RequestContext)), None)
            if ctx is not None and ctx.uid not in self.allowed_uids:
                raise pyfuse3.FUSEError(errno.EACCES)
        try:
            return await fn(self, *args, **kwargs)
        except pyfuse3.FUSEError:
            raise
        except StaleRef as exc:
            log.info("%s: %s", fn.__name__, exc)
            raise pyfuse3.FUSEError(errno.ENOENT) from exc
        except SieveError as exc:
            log.warning("%s: %s", fn.__name__, exc)
            known = SIEVE_ERRNO.get(exc.code)
            refused = exc.command in ("PUTSCRIPT", "CHECKSCRIPT", "save")
            raise pyfuse3.FUSEError(known or (errno.EBADMSG if refused else errno.EIO)) from exc
        except ComposeError as exc:
            log.warning("%s: %s", fn.__name__, exc)
            # Not EINVAL: mv reports that from rename(2) as "cannot move to
            # a subdirectory of itself".
            raise pyfuse3.FUSEError(errno.EBADMSG) from exc
        except REMOTE_ERRORS as exc:
            log.warning("%s: %s", fn.__name__, exc)
            raise pyfuse3.FUSEError(errno.EIO) from exc
        except Exception as exc:
            # Anything else would end pyfuse3.main() and strand the mount.
            log.exception("%s failed", fn.__name__)
            raise pyfuse3.FUSEError(errno.EIO) from exc

    return wrapper


def _tree(view: View) -> dict[tuple[str, ...], str | None]:
    """Directory path -> IMAP mailbox name, or None for a path only implied."""
    tree: dict[tuple[str, ...], str | None] = {}
    for name, box in view.mailboxes.items():
        parts = name.split(box.delimiter) if box.delimiter else [name]
        # A mailbox whose delimiter is not "/" may still have "/" in a name.
        path = tuple(p.replace("/", "\N{DIVISION SLASH}") or "_" for p in parts)
        for i in range(1, len(path)):
            tree.setdefault(path[:i], None)
        tree[path] = name
    return tree


def _scratch(name: str) -> bool:
    return name.startswith(".")


def _final(name: str) -> bool:
    return name.endswith(FINAL) and not _scratch(name)


def _script_name(name: str) -> str | None:
    """The script a file name in .sieve/ stands for, if it stands for one."""
    if _scratch(name) or not name.endswith(SCRIPT_EXT) or name == SCRIPT_EXT:
        return None
    return name.removesuffix(SCRIPT_EXT)


def _sieve_key(account: str, name: str) -> Key:
    """The key of what a file name in .sieve/ stands for: a script, or `active`."""
    script = _script_name(name)
    if script is not None:
        return (K.SCRIPT, account, (), script)
    return (K.SIEVE_ACTIVE, account, (), ACTIVE)


def _active_text(name: str) -> bytes:
    return f"{name}\n".encode() if name else b""


class MailFs(pyfuse3.Operations):
    supports_dot_lookup = False
    enable_writeback_cache = False

    def __init__(
        self,
        accounts: dict[str, Account],
        *,
        allowed_uids: frozenset[int] | None = None,
        owner: tuple[int, int] | None = None,
    ) -> None:
        """`allowed_uids`: who may use a mount made with allow_other; None for
        a plain mount, which the kernel already keeps to its owner.
        `owner`: the uid and gid files show, so `ls -l` names the user and
        not the service account mailfs runs as."""
        super().__init__()
        self.accounts = accounts
        self.allowed_uids = allowed_uids
        self.inodes = InodeTable()
        self._handles: dict[int, Handle] = {}
        self._dirs: dict[int, list[tuple[str, Key]]] = {}
        self._fh = 0
        self._uploads: dict[Key, Upload] = {}
        self._sizes: dict[MessageRef, int] = {}
        self._uid, self._gid = owner or (os.getuid(), os.getgid())
        self._started = time.time()
        # Per account, the queries looked up, newest first.
        self._recent: dict[str, list[str]] = {}
        # (account, query) -> (when, link name -> target).
        self._hits: dict[tuple[str, str], tuple[float, dict[str, str]]] = {}

    async def load_drafts(self) -> None:
        """Put each account's saved drafts back in send/. Call before mounting."""
        for name, acct in self.accounts.items():
            if acct.drafts is None:
                continue
            for draft, data in (await acct.drafts.load()).items():
                self._uploads[(K.UPLOAD, name, SEND_PATH, draft)] = Upload(bytearray(data))

    async def _search(self, account: str, query: str, *, fresh: bool = False) -> dict[str, str]:
        """A query's results as symlinks: rank-prefixed name -> relative target."""
        cached = self._hits.get((account, query))
        if cached and not fresh and time.monotonic() - cached[0] < SEARCH_TTL:
            return cached[1]
        acct = self._account(account)
        if acct.cache is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        refs = await acct.cache.search(query)
        view = acct.view
        # Where each message shows now: in paused mode, a moved message's
        # link points at its place in the overlay.
        where = {
            entry.source: (box.name, name)
            for box in view.mailboxes.values()
            for name, entry in box.entries.items()
            if isinstance(entry.source, MessageRef)
        }
        paths = {mailbox: path for path, mailbox in _tree(view).items() if mailbox}
        links: dict[str, str] = {}
        for rank, ref in enumerate(refs, 1):
            located = where.get(ref)
            path = paths.get(located[0]) if located else None
            if located is None or path is None:
                continue
            name = located[1]
            links[f"{rank:03d}_{'+'.join(path)}+{name}"] = "../../" + "/".join((*path, name))
        self._hits[(account, query)] = (time.monotonic(), links)
        recent = self._recent.setdefault(account, [])
        if query in recent:
            recent.remove(query)
        recent.insert(0, query)
        for old in recent[RECENT_SEARCHES:]:
            self._hits.pop((account, old), None)
        del recent[RECENT_SEARCHES:]
        return links

    # Resolution -----------------------------------------------------------

    def _account(self, name: str) -> Account:
        acct = self.accounts.get(name)
        if acct is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        return acct

    def _mailbox_of(self, acct: Account, path: tuple[str, ...]) -> str | None:
        tree = _tree(acct.view)
        if path not in tree:
            raise pyfuse3.FUSEError(errno.ENOENT)
        return tree[path]

    def _message(self, key: Key) -> tuple[Account, Entry]:
        acct = self._account(key[1])
        mailbox = self._mailbox_of(acct, key[2])
        box = acct.view.mailboxes.get(mailbox) if mailbox else None
        entry = box.entries.get(key[3]) if box else None
        if entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        return acct, entry

    def _children(self, key: Key) -> dict[str, Key]:
        kind, account, path, _ = key
        out: dict[str, Key] = {}
        match kind:
            case K.ROOT:
                for name in self.accounts:
                    out[name] = (K.ACCOUNT, name, (), "")
            case K.ACCOUNT | K.BOX:
                acct = self._account(account)
                tree = _tree(acct.view)
                depth = len(path)
                for p in tree:
                    if len(p) == depth + 1 and p[:depth] == path:
                        out[p[-1]] = (K.BOX, account, p, "")
                if kind is K.ACCOUNT:
                    for special in (SEND_DIR, META_DIR, SEARCH_DIR, SIEVE_DIR):
                        if special in out:
                            log.warning(
                                "%s: mailbox %r is hidden by %s/",
                                account,
                                special,
                                special,
                            )
                    out[SEND_DIR] = (K.SEND, account, (), "")
                    out[META_DIR] = (K.META, account, (), "")
                    if acct.cache is not None:
                        out[SEARCH_DIR] = (K.SEARCHES, account, (), "")
                    if acct.cfg.sieve is not None:
                        out[SIEVE_DIR] = (K.SIEVE, account, (), "")
                else:
                    mailbox = tree.get(path)
                    box = acct.view.mailboxes.get(mailbox) if mailbox else None
                    if box is not None:
                        for name in box.entries:
                            out[name] = (K.MESSAGE, account, path, name)
            case K.SEND:
                acct = self._account(account)
                for name in acct.view.sends:
                    out[name] = (K.PENDING_SEND, account, (), name)
                out[TEMPLATE] = (K.TEMPLATE, account, (), TEMPLATE)
            case K.SIEVE:
                acct = self._account(account)
                for name in acct.view.scripts:
                    out[name + SCRIPT_EXT] = (K.SCRIPT, account, (), name)
                out[ACTIVE] = (K.SIEVE_ACTIVE, account, (), ACTIVE)
                if acct.sieve_tester is not None:
                    out[TRY_DIR] = (K.TRIES, account, (), "")
            case K.TRIES:
                for name in self._account(account).view.scripts:
                    out[name] = (K.TRY, account, (name,), "")
            case K.TRY:
                for name in self._try_boxes(self._account(account)):
                    out[name] = (K.TRY_BOX, account, path, name)
            case K.SEARCHES:
                for query in self._recent.get(account, []):
                    out[query] = (K.SEARCH, account, (query,), "")
            case K.SEARCH:
                hits = self._hits.get((account, path[0]))
                for name in hits[1] if hits else {}:
                    out[name] = (K.HIT, account, path, name)
            case K.META:
                acct = self._account(account)
                out[STATUS] = (K.META_FILE, account, (), STATUS)
                out[CTL] = (K.META_FILE, account, (), CTL)
                if acct.journal.paused:
                    out[PAUSED] = (K.META_FILE, account, (), PAUSED)
            case _:
                raise pyfuse3.FUSEError(errno.ENOTDIR)
        if kind in (K.BOX, K.SEND, K.SIEVE):
            # An upload over a script's name is an edit not yet stored: it
            # shows in the script's place.
            for up_key in self._uploads:
                parent = self._upload_parent(up_key)
                if parent == key:
                    out[up_key[3]] = up_key
        return out

    @staticmethod
    def _try_boxes(acct: Account) -> dict[str, tuple[str, tuple[str, ...]]]:
        """Report file name -> (mailbox, its directory path), selectable ones only."""
        view = acct.view
        return {
            "+".join(path): (mailbox, path)
            for path, mailbox in _tree(view).items()
            if mailbox is not None and view.mailboxes[mailbox].selectable
        }

    def _mailbox_named(self, acct: Account, name: str) -> str:
        """A mailbox as `ctl` names it: its IMAP name, or its report file name."""
        if name in acct.view.mailboxes:
            return name
        found = self._try_boxes(acct).get(name)
        if found is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        return found[0]

    async def _report(self, acct: Account, script: str, name: str) -> bytes:
        mailbox, path = self._try_boxes(acct).get(name) or (None, ())
        if mailbox is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        lines = []
        for entry, outcome in await acct.dry_run(script, mailbox):
            verdict = (
                f"error: {outcome.error}"
                if outcome.error is not None
                else plan(outcome, mailbox).describe()
            )
            lines.append(f"{'/'.join((*path, entry.name))}\t{verdict}\n")
        return "".join(lines).encode()

    def _stand_in(self, key: Key, *, create: bool = True) -> tuple[Key, Upload]:
        """The edit of a script or of `active`: a copy that stands in for the
        file until a close stores it. Without `create`, the stored text when
        no edit is open."""
        view = self._account(key[1]).view
        if key[0] is K.SCRIPT:
            current = view.scripts.get(key[3])
            if current is None:
                raise pyfuse3.FUSEError(errno.ENOENT)
            name = key[3] + SCRIPT_EXT
        else:
            current, name = _active_text(view.active_script), ACTIVE
        up_key: Key = (K.UPLOAD, key[1], SIEVE_PATH, name)
        upload = self._uploads.get(up_key)
        if upload is None:
            upload = Upload(bytearray(current))
            if create:
                self._uploads[up_key] = upload
        return up_key, upload

    @staticmethod
    def _upload_key(parent: Key, name: str) -> Key:
        path = {K.SEND: SEND_PATH, K.SIEVE: SIEVE_PATH}.get(parent[0], parent[2])
        return (K.UPLOAD, parent[1], path, name)

    @staticmethod
    def _upload_parent(key: Key) -> Key:
        if key[2] == SEND_PATH:
            return (K.SEND, key[1], (), "")
        if key[2] == SIEVE_PATH:
            return (K.SIEVE, key[1], (), "")
        return (K.BOX, key[1], key[2], "")

    # Attributes -----------------------------------------------------------

    def _attrs(self, key: Key) -> pyfuse3.EntryAttributes:
        kind = key[0]
        mode: int
        size = 0
        mtime = self._started
        match kind:
            case K.ROOT | K.ACCOUNT | K.BOX | K.META:
                if kind is K.BOX:
                    self._mailbox_of(self._account(key[1]), key[2])
                mode = stat.S_IFDIR | 0o755
            case K.SEND | K.SIEVE:
                mode = stat.S_IFDIR | 0o755
            case K.SCRIPT | K.SIEVE_ACTIVE:
                mode = stat.S_IFREG | 0o644
                size = len(self._stand_in(key, create=False)[1].data)
            case K.TRIES | K.TRY | K.TRY_BOX:
                acct = self._account(key[1])
                if kind is not K.TRIES and key[2][0] not in acct.view.scripts:
                    raise pyfuse3.FUSEError(errno.ENOENT)
                if kind is K.TRY_BOX and key[3] not in self._try_boxes(acct):
                    raise pyfuse3.FUSEError(errno.ENOENT)
                # A report's size is known only once it has run: read() says.
                mode = stat.S_IFREG | 0o444 if kind is K.TRY_BOX else stat.S_IFDIR | 0o555
            case K.SEARCHES | K.SEARCH:
                mode = stat.S_IFDIR | 0o555
            case K.HIT:
                hits = self._hits.get((key[1], key[2][0]))
                target = hits[1].get(key[3]) if hits else None
                if target is None:
                    raise pyfuse3.FUSEError(errno.ENOENT)
                mode = stat.S_IFLNK | 0o777
                size = len(os.fsencode(target))
            case K.MESSAGE:
                _, entry = self._message(key)
                mode = stat.S_IFREG | 0o444
                size = (
                    self._sizes.get(entry.source, entry.size)
                    if isinstance(entry.source, MessageRef)
                    else entry.size
                )
                mtime = entry.mtime or self._started
            case K.PENDING_SEND:
                op = self._account(key[1]).view.sends.get(key[3])
                if op is None:
                    raise pyfuse3.FUSEError(errno.ENOENT)
                mode = stat.S_IFREG | 0o444
                size = len(op.stored)
            case K.TEMPLATE:
                mode = stat.S_IFREG | 0o444
                size = len(template(self._account(key[1]).cfg.address))
            case K.UPLOAD:
                upload = self._uploads.get(key)
                if upload is None:
                    raise pyfuse3.FUSEError(errno.ENOENT)
                mode = stat.S_IFREG | 0o644
                size = len(upload.data)
                mtime = upload.mtime
            case K.META_FILE:
                acct = self._account(key[1])
                if key[3] == PAUSED and not acct.journal.paused:
                    raise pyfuse3.FUSEError(errno.ENOENT)
                mode = stat.S_IFREG | (
                    0o600 if key[3] == CTL else 0o444 if key[3] == STATUS else 0o644
                )
        attrs = pyfuse3.EntryAttributes()
        attrs.st_ino = self.inodes.ino(key)
        attrs.st_mode = mode
        attrs.st_nlink = 2 if stat.S_ISDIR(mode) else 1
        attrs.st_size = size
        attrs.st_uid = self._uid
        attrs.st_gid = self._gid
        ns = int(mtime * 1e9)
        attrs.st_atime_ns = attrs.st_mtime_ns = attrs.st_ctime_ns = ns
        attrs.st_blksize = 4096
        attrs.st_blocks = (size + 511) // 512
        attrs.entry_timeout = TTL
        attrs.attr_timeout = TTL
        return attrs

    @_guard
    async def lookup(
        self, parent_inode: int, name: bytes, ctx: pyfuse3.RequestContext
    ) -> pyfuse3.EntryAttributes:
        parent = self.inodes.key(parent_inode)
        text = os.fsdecode(name)
        if parent[0] is K.SEARCHES:
            # Any name is a query; looking it up runs it. A dot name is a
            # tool probing (.git, .hidden), not a search.
            if text.startswith("."):
                raise pyfuse3.FUSEError(errno.ENOENT)
            await self._search(parent[1], text)
            return self._attrs((K.SEARCH, parent[1], (text,), ""))
        if parent[0] is K.SEARCH:
            await self._search(parent[1], parent[2][0])
        children = self._children(parent)
        child = children.get(text)
        if child is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        return self._attrs(child)

    @_guard
    async def getattr(self, inode: int, ctx: pyfuse3.RequestContext) -> pyfuse3.EntryAttributes:
        return self._attrs(self.inodes.key(inode))

    @_guard
    async def setattr(
        self,
        inode: int,
        attr: pyfuse3.EntryAttributes,
        fields: pyfuse3.SetattrFields,
        fh: int | None,
        ctx: pyfuse3.RequestContext,
    ) -> pyfuse3.EntryAttributes:
        key = self.inodes.key(inode)
        if fields.update_size:
            # The kernel truncates an existing file with a setattr before the
            # open (no atomic O_TRUNC), so a script's stand-in starts here too.
            stand_in = key[0] in (K.SCRIPT, K.SIEVE_ACTIVE)
            upload = self._stand_in(key)[1] if stand_in else self._uploads.get(key)
            if upload is None:
                if key[0] is K.META_FILE and key[3] == CTL:
                    return self._attrs(key)
                raise pyfuse3.FUSEError(errno.EACCES)
            del upload.data[attr.st_size :]
            upload.data.extend(b"\0" * (attr.st_size - len(upload.data)))
            upload.change()
        # A file being written takes a mode or owner and drops it, as it does
        # times: sed -i and editors copy the original's onto their temporary.
        writable = key[0] in (K.UPLOAD, K.SCRIPT, K.SIEVE_ACTIVE)
        if (fields.update_mode or fields.update_uid or fields.update_gid) and not writable:
            raise pyfuse3.FUSEError(errno.EPERM)
        # Times are accepted and dropped: `cp -p` and `touch` should not fail.
        return self._attrs(key)

    @_guard
    async def statfs(self, ctx: pyfuse3.RequestContext) -> pyfuse3.StatvfsData:
        data = pyfuse3.StatvfsData()
        data.f_bsize = data.f_frsize = 4096
        data.f_blocks = data.f_bfree = data.f_bavail = 1 << 20
        data.f_files = data.f_ffree = data.f_favail = 1 << 20
        data.f_namemax = 255
        return data

    # Directories ----------------------------------------------------------

    def _new_fh(self) -> int:
        self._fh += 1
        return self._fh

    @_guard
    async def opendir(self, inode: int, ctx: pyfuse3.RequestContext) -> int:
        key = self.inodes.key(inode)
        if key[0] is K.SEARCH:
            await self._search(key[1], key[2][0], fresh=True)
        listing = sorted(self._children(key).items())
        fh = self._new_fh()
        self._dirs[fh] = listing
        return fh

    @_guard
    async def readdir(self, fh: int, start_id: int, token: pyfuse3.ReaddirToken) -> None:
        listing = self._dirs.get(fh, [])
        for index in range(start_id, len(listing)):
            name, key = listing[index]
            try:
                attrs = self._attrs(key)
            except pyfuse3.FUSEError:
                continue
            if not pyfuse3.readdir_reply(token, os.fsencode(name), attrs, index + 1):
                return

    @_guard
    async def releasedir(self, fh: int) -> None:
        self._dirs.pop(fh, None)

    def _new_mailbox_name(self, parent: Key, name: str) -> tuple[Account, str]:
        if parent[0] not in (K.ACCOUNT, K.BOX):
            raise pyfuse3.FUSEError(errno.EPERM)
        acct = self._account(parent[1])
        if parent[0] is K.ACCOUNT and name in (SEND_DIR, META_DIR, SEARCH_DIR, SIEVE_DIR):
            raise pyfuse3.FUSEError(errno.EEXIST)
        delim = next((b.delimiter for b in acct.view.mailboxes.values() if b.delimiter), "/")
        if delim in name:
            raise pyfuse3.FUSEError(errno.EINVAL)
        if parent[0] is K.ACCOUNT:
            return acct, name
        base = self._mailbox_of(acct, parent[2]) or delim.join(parent[2])
        return acct, f"{base}{delim}{name}"

    @_guard
    async def mkdir(
        self, parent_inode: int, name: bytes, mode: int, ctx: pyfuse3.RequestContext
    ) -> pyfuse3.EntryAttributes:
        parent = self.inodes.key(parent_inode)
        text = os.fsdecode(name)
        if text in self._children(parent):
            raise pyfuse3.FUSEError(errno.EEXIST)
        acct, mailbox = self._new_mailbox_name(parent, text)
        await acct.submit(CreateMailbox(mailbox))
        child = self._children(parent).get(text)
        if child is None:
            raise pyfuse3.FUSEError(errno.EIO)
        return self._attrs(child)

    @_guard
    async def rmdir(self, parent_inode: int, name: bytes, ctx: pyfuse3.RequestContext) -> None:
        parent = self.inodes.key(parent_inode)
        if parent[0] is K.SEARCHES:
            # Forgetting a query: it leaves the listing; nothing else changes.
            query = os.fsdecode(name)
            recent = self._recent.get(parent[1], [])
            if query not in recent:
                raise pyfuse3.FUSEError(errno.ENOENT)
            recent.remove(query)
            self._hits.pop((parent[1], query), None)
            return
        child = self._children(parent).get(os.fsdecode(name))
        if child is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        if child[0] is not K.BOX:
            raise pyfuse3.FUSEError(errno.EPERM)
        if self._children(child):
            raise pyfuse3.FUSEError(errno.ENOTEMPTY)
        acct = self._account(child[1])
        mailbox = self._mailbox_of(acct, child[2])
        if mailbox is None:
            raise pyfuse3.FUSEError(errno.EPERM)
        await acct.submit(DeleteMailbox(mailbox))

    # Files ----------------------------------------------------------------

    @_guard
    async def open(self, inode: int, flags: int, ctx: pyfuse3.RequestContext) -> pyfuse3.FileInfo:
        key = self.inodes.key(inode)
        writing = flags & (os.O_WRONLY | os.O_RDWR)
        fh = self._new_fh()
        match key[0]:
            case K.MESSAGE:
                if writing:
                    raise pyfuse3.FUSEError(errno.EACCES)
                acct, entry = self._message(key)
                if isinstance(entry.source, MessageRef):
                    data = await acct.body(entry.source)
                    if len(data) != entry.size:
                        self._sizes[entry.source] = len(data)
                else:
                    data = entry.source
                self._handles[fh] = Handle(key, HandleKind.READ, data)
                # A server message never changes under its name; a pending-NNNN
                # name is reused for other bytes in a later pause, so no cache.
                stable = isinstance(entry.source, MessageRef)
                # The size can change at open; direct_io makes read() the truth.
                return pyfuse3.FileInfo(
                    fh=fh, keep_cache=stable, direct_io=not stable or len(data) != entry.size
                )
            case K.PENDING_SEND:
                if writing:
                    raise pyfuse3.FUSEError(errno.EACCES)
                op = self._account(key[1]).view.sends.get(key[3])
                if op is None:
                    raise pyfuse3.FUSEError(errno.ENOENT)
                self._handles[fh] = Handle(key, HandleKind.READ, op.stored)
                return pyfuse3.FileInfo(fh=fh)
            case K.TEMPLATE:
                if writing:
                    raise pyfuse3.FUSEError(errno.EACCES)
                data = template(self._account(key[1]).cfg.address)
                self._handles[fh] = Handle(key, HandleKind.READ, data)
                return pyfuse3.FileInfo(fh=fh)
            case K.TRY_BOX:
                if writing:
                    raise pyfuse3.FUSEError(errno.EACCES)
                report = await self._report(self._account(key[1]), key[2][0], key[3])
                self._handles[fh] = Handle(key, HandleKind.READ, report)
                return pyfuse3.FileInfo(fh=fh, direct_io=True)
            case K.SCRIPT | K.SIEVE_ACTIVE:
                if not writing:
                    shown = self._stand_in(key, create=False)[1].data
                    self._handles[fh] = Handle(key, HandleKind.READ, bytes(shown))
                    return pyfuse3.FileInfo(fh=fh, direct_io=True)
                up_key, upload = self._stand_in(key)
                if flags & os.O_TRUNC:
                    upload.data.clear()
                    upload.change()
                self._handles[fh] = Handle(up_key, HandleKind.UPLOAD, upload.data, upload)
                return pyfuse3.FileInfo(fh=fh, direct_io=True)
            case K.UPLOAD:
                upload = self._uploads.get(key)
                if upload is None:
                    raise pyfuse3.FUSEError(errno.ENOENT)
                if flags & os.O_TRUNC:
                    upload.data.clear()
                    upload.change()
                self._handles[fh] = Handle(key, HandleKind.UPLOAD, upload.data, upload)
                return pyfuse3.FileInfo(fh=fh, direct_io=True)
            case K.META_FILE:
                acct = self._account(key[1])
                if key[3] == STATUS:
                    doc = json.dumps(acct.status(), indent=2) + "\n"
                    self._handles[fh] = Handle(key, HandleKind.READ, doc.encode())
                elif key[3] == CTL:
                    self._handles[fh] = Handle(key, HandleKind.CTL)
                else:
                    self._handles[fh] = Handle(key, HandleKind.READ, b"")
                return pyfuse3.FileInfo(fh=fh, direct_io=True)
            case _:
                raise pyfuse3.FUSEError(errno.EISDIR)

    @_guard
    async def create(
        self,
        parent_inode: int,
        name: bytes,
        mode: int,
        flags: int,
        ctx: pyfuse3.RequestContext,
    ) -> tuple[pyfuse3.FileInfo, pyfuse3.EntryAttributes]:
        parent = self.inodes.key(parent_inode)
        text = os.fsdecode(name)
        fh = self._new_fh()
        if parent[0] is K.META and text == PAUSED:
            acct = self._account(parent[1])
            await acct.set_paused(True)
            key: Key = (K.META_FILE, parent[1], (), PAUSED)
            self._handles[fh] = Handle(key, HandleKind.READ, b"")
            return pyfuse3.FileInfo(fh=fh, direct_io=True), self._attrs(key)
        if parent[0] is K.BOX:
            acct = self._account(parent[1])
            mailbox = self._mailbox_of(acct, parent[2])
            if mailbox is None or not acct.view.mailboxes[mailbox].selectable:
                raise pyfuse3.FUSEError(errno.EPERM)
        elif parent[0] not in (K.SEND, K.SIEVE):
            raise pyfuse3.FUSEError(errno.EPERM)
        key = self._upload_key(parent, text)
        if text in self._children(parent) and key not in self._uploads:
            raise pyfuse3.FUSEError(errno.EEXIST)
        upload = self._uploads.setdefault(key, Upload())
        self._handles[fh] = Handle(key, HandleKind.UPLOAD, upload.data, upload)
        return pyfuse3.FileInfo(fh=fh, direct_io=True), self._attrs(key)

    @_guard
    async def read(self, fh: int, off: int, size: int) -> bytes:
        handle = self._handles.get(fh)
        if handle is None:
            raise pyfuse3.FUSEError(errno.EBADF)
        return bytes(handle.data[off : off + size])

    @_guard
    async def write(self, fh: int, off: int, buf: bytes) -> int:
        handle = self._handles.get(fh)
        if handle is None:
            raise pyfuse3.FUSEError(errno.EBADF)
        if handle.kind is HandleKind.CTL:
            await self._control(handle.key[1], buf.decode("utf-8", "replace"))
            return len(buf)
        upload = handle.upload
        if upload is None:
            raise pyfuse3.FUSEError(errno.EBADF)
        end = off + len(buf)
        if len(upload.data) < off:
            upload.data.extend(b"\0" * (off - len(upload.data)))
        upload.data[off:end] = buf
        upload.change()
        return len(buf)

    @_guard
    async def flush(self, fh: int) -> None:
        handle = self._handles.get(fh)
        if handle is None or handle.upload is None:
            return
        key = handle.key
        if key[2] == SIEVE_PATH:
            await self._store_sieve_file(key)
        elif key[2] == SEND_PATH and not _final(key[3]):
            await self._save_draft(key)
        else:
            await self._deliver(key)

    @_guard
    async def release(self, fh: int) -> None:
        handle = self._handles.pop(fh, None)
        if handle is None or handle.upload is None or handle.key[2] != SIEVE_PATH:
            return
        upload, key = handle.upload, handle.key
        name = key[3]
        if _script_name(name) is None and name != ACTIVE:
            return
        if any(h.upload is upload for h in self._handles.values()):
            return
        if self._uploads.get(key) is not upload:
            return
        # The last close. Empty content waited for it (see _store_sieve_file);
        # an error here reaches only the status file, as release() has no caller.
        if upload.dirty:
            upload.dirty = False
            try:
                await self._apply_sieve_file(key[1], name, bytes(upload.data))
            except (SieveError, pyfuse3.FUSEError, *REMOTE_ERRORS) as exc:
                log.warning("release: %s: %s", name, exc)
                return
            upload.stored = True
        # Stored, or opened and never written: the file shows the server's copy
        # again. A refused edit stays, for the user to fix or rm.
        if upload.stored or not upload.edited:
            del self._uploads[key]
            # The kernel keeps this inode under the name: it is the script now.
            self.inodes.rekey(key, _sieve_key(key[1], name))

    async def _store_sieve_file(self, key: Key) -> None:
        """A closed file in .sieve/: a script is stored, `active` switches the
        active script, any other name is a local scratch file.

        Not while it is empty: a flush comes on every close of a duplicate
        too, and a shell's `>` truncates, duplicates and closes the original
        before it writes a byte. Storing then would deactivate every script
        on `echo name > active`. Empty content waits for the last close."""
        upload = self._uploads.get(key)
        name = key[3]
        script = _script_name(name)
        if upload is None or (script is None and name != ACTIVE) or not upload.dirty:
            return
        if not upload.data:
            return
        upload.dirty = False
        await self._apply_sieve_file(key[1], name, bytes(upload.data))
        upload.stored = True

    async def _apply_sieve_file(self, account: str, name: str, data: bytes) -> None:
        acct = self._account(account)
        script = _script_name(name)
        if script is not None:
            await acct.save_script(script, data)
            return
        target = data.decode("utf-8", "replace").strip().removesuffix(SCRIPT_EXT)
        if target and target not in acct.view.scripts:
            acct.sieve_error = f"{ACTIVE}: no script named {target!r}"
            raise pyfuse3.FUSEError(errno.ENOENT)
        await acct.submit(ActivateScript(target))

    async def _save_draft(self, key: Key) -> None:
        upload = self._uploads.get(key)
        drafts = self._account(key[1]).drafts
        if upload is None or not upload.dirty or drafts is None:
            return
        await drafts.save(key[3], bytes(upload.data))
        upload.dirty = False

    async def _send(self, acct: Account, name: str, data: bytes) -> None:
        """Send `data`, or queue it when paused. The reason for a failure goes
        to `.mailfs/status`, since errno alone cannot carry it."""
        try:
            out = compose(data, default_from=acct.cfg.address)
            await acct.submit(
                Send(
                    name=name.removesuffix(FINAL),
                    sender=out.sender,
                    recipients=out.recipients,
                    wire=out.wire,
                    stored=out.stored,
                    subject=out.subject,
                )
            )
        except (ComposeError, *REMOTE_ERRORS) as exc:
            acct.send_error = f"{name}: {exc}"
            raise
        acct.send_error = None

    async def _deliver(self, key: Key) -> None:
        """Act on an upload once: append it, or send a `.final` one. Errors
        reach close()."""
        upload = self._uploads.get(key)
        if upload is None or not upload.dirty or not upload.data or _scratch(key[3]):
            return
        upload.dirty = False
        acct = self._account(key[1])
        data = bytes(upload.data)
        if key[2] == SEND_PATH:
            await self._send(acct, key[3], data)
        else:
            mailbox = self._mailbox_of(acct, key[2])
            if mailbox is None:
                raise pyfuse3.FUSEError(errno.EPERM)
            await acct.submit(
                Append(
                    mailbox,
                    data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"),
                    frozenset({"\\Seen"}),
                )
            )
        del self._uploads[key]

    # Removal and renames --------------------------------------------------

    @_guard
    async def unlink(self, parent_inode: int, name: bytes, ctx: pyfuse3.RequestContext) -> None:
        parent = self.inodes.key(parent_inode)
        child = self._children(parent).get(os.fsdecode(name))
        if child is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        match child[0]:
            case K.UPLOAD:
                del self._uploads[child]
                drafts = self._account(child[1]).drafts
                if child[2] == SEND_PATH and drafts is not None:
                    await drafts.remove(child[3])
            case K.MESSAGE:
                acct, entry = self._message(child)
                if not isinstance(entry.source, MessageRef):
                    raise pyfuse3.FUSEError(errno.EPERM)
                mailbox = self._mailbox_of(acct, child[2])
                trash = acct.special("\\Trash", "Trash")
                if trash is None or mailbox == trash:
                    await acct.submit(Expunge(entry.source))
                else:
                    await acct.submit(Move(entry.source, trash))
            case K.PENDING_SEND:
                await self._account(child[1]).cancel_send(child[3])
            case K.SCRIPT:
                # The server refuses the active script (EBUSY): deactivate first.
                await self._account(child[1]).submit(DeleteScript(child[3]))
            case K.SIEVE_ACTIVE:
                await self._account(child[1]).submit(ActivateScript(""))
            case K.META_FILE if child[3] == PAUSED:
                await self._account(child[1]).set_paused(False)
            case _:
                raise pyfuse3.FUSEError(errno.EPERM)

    @_guard
    async def rename(
        self,
        parent_inode_old: int,
        name_old: bytes,
        parent_inode_new: int,
        name_new: bytes,
        flags: int,
        ctx: pyfuse3.RequestContext,
    ) -> None:
        old_parent = self.inodes.key(parent_inode_old)
        new_parent = self.inodes.key(parent_inode_new)
        old_name, new_name = os.fsdecode(name_old), os.fsdecode(name_new)
        child = self._children(old_parent).get(old_name)
        if child is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        if child[1] != new_parent[1]:
            raise pyfuse3.FUSEError(errno.EXDEV)
        match child[0]:
            case K.UPLOAD if child[2] == SIEVE_PATH:
                if new_parent[0] is not K.SIEVE:
                    raise pyfuse3.FUSEError(errno.EPERM)
                upload = self._uploads[child]
                new_key = self._upload_key(new_parent, new_name)
                script = _script_name(new_name)
                if script is None and new_name != ACTIVE:
                    del self._uploads[child]
                    self._uploads[new_key] = upload
                    self.inodes.rekey(child, new_key)
                    return
                # An editor's write-then-rename save: store what it wrote. It
                # replaces any edit of the target still open.
                await self._apply_sieve_file(child[1], new_name, bytes(upload.data))
                del self._uploads[child]
                self._uploads.pop(new_key, None)
                self.inodes.rekey(child, _sieve_key(child[1], new_name))
            case K.UPLOAD:
                await self._rename_upload(child, new_parent, new_name)
            case K.SCRIPT:
                new = _script_name(new_name)
                if new_parent[0] is not K.SIEVE or new is None:
                    # A rename to another kind of name would move the active
                    # flag along with the script to what is likely a backup.
                    raise pyfuse3.FUSEError(errno.EPERM)
                acct = self._account(child[1])
                if new in acct.view.scripts:
                    raise pyfuse3.FUSEError(errno.EEXIST)
                await acct.submit(RenameScript(child[3], new))
                self.inodes.rekey(child, (K.SCRIPT, child[1], (), new))
            case K.MESSAGE:
                if new_parent[0] is not K.BOX or new_parent[2] == child[2]:
                    # The name is derived from UID and subject; it cannot be chosen.
                    raise pyfuse3.FUSEError(errno.EPERM)
                acct, entry = self._message(child)
                dest = self._mailbox_of(acct, new_parent[2])
                if dest is None or not isinstance(entry.source, MessageRef):
                    raise pyfuse3.FUSEError(errno.EPERM)
                await acct.submit(Move(entry.source, dest))
            case K.BOX:
                acct = self._account(child[1])
                old = self._mailbox_of(acct, child[2])
                if old is None:
                    raise pyfuse3.FUSEError(errno.EPERM)
                _, new = self._new_mailbox_name(new_parent, new_name)
                await acct.submit(RenameMailbox(old, new))
            case _:
                raise pyfuse3.FUSEError(errno.EPERM)

    async def _rename_upload(self, child: Key, new_parent: Key, new_name: str) -> None:
        if new_parent[0] not in (K.BOX, K.SEND):
            raise pyfuse3.FUSEError(errno.EPERM)
        acct = self._account(child[1])
        upload = self._uploads[child]
        to_send = new_parent[0] is K.SEND
        if to_send and _final(new_name):
            # On failure the draft stays where it was, under its old name.
            await self._send(acct, new_name, bytes(upload.data))
            del self._uploads[child]
        else:
            new_key = self._upload_key(new_parent, new_name)
            del self._uploads[child]
            self._uploads[new_key] = upload
            self.inodes.rekey(child, new_key)
            upload.dirty = True
            if to_send:
                await self._save_draft(new_key)
            else:
                await self._deliver(new_key)
        same = to_send and new_name == child[3]
        if child[2] == SEND_PATH and acct.drafts is not None and not same:
            await acct.drafts.remove(child[3])

    @_guard
    async def readlink(self, inode: int, ctx: pyfuse3.RequestContext) -> bytes:
        key = self.inodes.key(inode)
        hits = self._hits.get((key[1], key[2][0])) if key[0] is K.HIT else None
        target = hits[1].get(key[3]) if hits else None
        if target is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        return os.fsencode(target)

    # Extended attributes --------------------------------------------------

    @_guard
    async def listxattr(self, inode: int, ctx: pyfuse3.RequestContext) -> list[bytes]:
        if self.inodes.key(inode)[0] is not K.MESSAGE:
            return []
        return [n.encode() for n in (XATTR_FLAGS, *XATTRS_RO)]

    @_guard
    async def getxattr(self, inode: int, name: bytes, ctx: pyfuse3.RequestContext) -> bytes:
        key = self.inodes.key(inode)
        if key[0] is not K.MESSAGE:
            raise pyfuse3.FUSEError(pyfuse3.ENOATTR)
        _, entry = self._message(key)
        values = {
            XATTR_FLAGS: " ".join(sorted(entry.flags)),
            "user.mail.subject": entry.subject,
            "user.mail.from": entry.sender,
            "user.mail.uid": str(entry.source.uid) if isinstance(entry.source, MessageRef) else "",
            "user.mail.mailbox": entry.source.mailbox
            if isinstance(entry.source, MessageRef)
            else "",
        }
        value = values.get(name.decode("utf-8", "replace"))
        if value is None:
            raise pyfuse3.FUSEError(pyfuse3.ENOATTR)
        return value.encode()

    @_guard
    async def setxattr(
        self, inode: int, name: bytes, value: bytes, ctx: pyfuse3.RequestContext
    ) -> None:
        key = self.inodes.key(inode)
        if key[0] is not K.MESSAGE or name.decode() != XATTR_FLAGS:
            raise pyfuse3.FUSEError(errno.EPERM)
        acct, entry = self._message(key)
        if not isinstance(entry.source, MessageRef):
            raise pyfuse3.FUSEError(errno.EPERM)
        flags = frozenset(value.decode().split()) - UNSETTABLE_FLAGS
        await acct.submit(SetFlags(entry.source, flags))

    @_guard
    async def removexattr(self, inode: int, name: bytes, ctx: pyfuse3.RequestContext) -> None:
        raise pyfuse3.FUSEError(errno.EPERM)

    # Control --------------------------------------------------------------

    async def _control(self, account: str, text: str) -> None:
        acct = self._account(account)
        for line in text.splitlines():
            if line.split()[:1] == ["apply"]:
                # apply SCRIPT MAILBOX: the mailbox name may hold spaces.
                parts = line.split(maxsplit=2)
                if len(parts) != 3:
                    raise pyfuse3.FUSEError(errno.EINVAL)
                script = parts[1].removesuffix(SCRIPT_EXT)
                await acct.apply_script(script, self._mailbox_named(acct, parts[2].strip()))
            else:
                await self._control_words(acct, line)

    async def _control_words(self, acct: Account, line: str) -> None:
        for word in line.split():
            match word:
                case "pause":
                    await acct.set_paused(True)
                case "resume":
                    await acct.set_paused(False)
                case "commit":
                    await acct.commit()
                case "discard":
                    await acct.discard()
                case "sync":
                    await acct.resync(set(acct.mailboxes), relist=True)
                    if acct.cfg.sieve is not None:
                        await acct.refresh_scripts()
                case _:
                    raise pyfuse3.FUSEError(errno.EINVAL)
