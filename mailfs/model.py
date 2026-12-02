"""The account as data: mailbox state, pending operations, and the view. Pure.

`build_view` folds the operations recorded while paused over the server
state, so the mount shows what the account will look like after a commit.
"""

from __future__ import annotations

import base64
import re
import unicodedata
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Final

SPECIAL_USES: Final = (
    "\\Sent",
    "\\Trash",
    "\\Drafts",
    "\\Junk",
    "\\Archive",
    "\\All",
    "\\Flagged",
)
_SLUG_DROP = re.compile(r"[^\w.+-]+")
_UID_PREFIX = re.compile(r"^(\d+)_")
SLUG_MAX: Final = 60


@dataclass(frozen=True, slots=True)
class MessageRef:
    mailbox: str
    uidvalidity: int
    uid: int


@dataclass(frozen=True, slots=True)
class MessageMeta:
    uid: int
    size: int
    internaldate: float
    flags: frozenset[str]
    subject: str
    sender: str
    modseq: int = 0


@dataclass(slots=True)
class Mailbox:
    name: str
    delimiter: str | None
    attributes: frozenset[str]
    uidvalidity: int = 0
    uidnext: int = 0
    highestmodseq: int = 0
    messages: dict[int, MessageMeta] = field(default_factory=dict)
    synced: bool = False

    @property
    def selectable(self) -> bool:
        return not ({"\\NOSELECT", "\\NONEXISTENT"} & {a.upper() for a in self.attributes})

    def has_use(self, use: str) -> bool:
        return use.upper() in {a.upper() for a in self.attributes}


def slug(subject: str) -> str:
    text = unicodedata.normalize("NFC", subject).strip()
    text = _SLUG_DROP.sub("-", text).strip("-.")
    return text[:SLUG_MAX].rstrip("-.") or "no-subject"


def message_filename(meta: MessageMeta) -> str:
    return f"{meta.uid:06d}_{slug(meta.subject)}.eml"


def uid_from_filename(name: str) -> int | None:
    m = _UID_PREFIX.match(name)
    return int(m[1]) if m else None


# Operations ---------------------------------------------------------------


class OpKind(StrEnum):
    MOVE = "move"
    EXPUNGE = "expunge"
    SET_FLAGS = "set-flags"
    APPEND = "append"
    CREATE = "create"
    DELETE = "delete"
    RENAME = "rename"
    SEND = "send"
    PUT_SCRIPT = "put-script"
    DELETE_SCRIPT = "delete-script"
    RENAME_SCRIPT = "rename-script"
    ACTIVATE_SCRIPT = "activate-script"


@dataclass(frozen=True, slots=True)
class Move:
    ref: MessageRef
    dest: str
    kind: OpKind = OpKind.MOVE


@dataclass(frozen=True, slots=True)
class Expunge:
    ref: MessageRef
    kind: OpKind = OpKind.EXPUNGE


@dataclass(frozen=True, slots=True)
class SetFlags:
    ref: MessageRef
    flags: frozenset[str]
    kind: OpKind = OpKind.SET_FLAGS


@dataclass(frozen=True, slots=True)
class Append:
    mailbox: str
    data: bytes
    flags: frozenset[str] = frozenset()
    kind: OpKind = OpKind.APPEND


@dataclass(frozen=True, slots=True)
class CreateMailbox:
    name: str
    kind: OpKind = OpKind.CREATE


@dataclass(frozen=True, slots=True)
class DeleteMailbox:
    name: str
    kind: OpKind = OpKind.DELETE


@dataclass(frozen=True, slots=True)
class RenameMailbox:
    old: str
    new: str
    kind: OpKind = OpKind.RENAME


@dataclass(frozen=True, slots=True)
class Send:
    name: str
    """The file name it was written under in send/."""
    sender: str
    recipients: tuple[str, ...]
    wire: bytes
    stored: bytes
    subject: str
    kind: OpKind = OpKind.SEND


@dataclass(frozen=True, slots=True)
class PutScript:
    """Store a Sieve script, replacing one of the same name. Keeps it active if it was."""

    name: str
    text: bytes
    kind: OpKind = OpKind.PUT_SCRIPT


@dataclass(frozen=True, slots=True)
class DeleteScript:
    name: str
    kind: OpKind = OpKind.DELETE_SCRIPT


@dataclass(frozen=True, slots=True)
class RenameScript:
    old: str
    new: str
    kind: OpKind = OpKind.RENAME_SCRIPT


@dataclass(frozen=True, slots=True)
class ActivateScript:
    name: str
    """The script the server runs on delivery; "" for none."""
    kind: OpKind = OpKind.ACTIVATE_SCRIPT


type ScriptOp = PutScript | DeleteScript | RenameScript | ActivateScript
SCRIPT_OPS: Final = (PutScript, DeleteScript, RenameScript, ActivateScript)

type Op = (
    Move
    | Expunge
    | SetFlags
    | Append
    | CreateMailbox
    | DeleteMailbox
    | RenameMailbox
    | Send
    | ScriptOp
)


def describe(op: Op) -> str:
    match op:
        case Move(ref=r, dest=d):
            return f"move {r.mailbox}#{r.uid} -> {d}"
        case Expunge(ref=r):
            return f"expunge {r.mailbox}#{r.uid}"
        case SetFlags(ref=r, flags=f):
            return f"flags {r.mailbox}#{r.uid} = {' '.join(sorted(f)) or '(none)'}"
        case Append(mailbox=m, data=d):
            return f"append {len(d)} bytes to {m}"
        case CreateMailbox(name=n):
            return f"create mailbox {n}"
        case DeleteMailbox(name=n):
            return f"delete mailbox {n}"
        case RenameMailbox(old=o, new=n):
            return f"rename mailbox {o} -> {n}"
        case Send(name=n, recipients=r, subject=s):
            return f"send {n!r} ({s!r}) to {', '.join(r)}"
        case PutScript(name=n, text=t):
            return f"store sieve script {n} ({len(t)} bytes)"
        case DeleteScript(name=n):
            return f"delete sieve script {n}"
        case RenameScript(old=o, new=n):
            return f"rename sieve script {o} -> {n}"
        case ActivateScript(name=n):
            return f"activate sieve script {n}" if n else "deactivate sieve scripts"


def rewrite_ref(op: Op, old: MessageRef, new: MessageRef) -> Op:
    """`op` with a message that moved during a commit pointed at its new home."""
    match op:
        case Move(ref=r) | Expunge(ref=r) | SetFlags(ref=r) if r == old:
            return replace(op, ref=new)
    return op


def _ref_json(r: MessageRef) -> dict[str, str | int]:
    return {"mailbox": r.mailbox, "uidvalidity": r.uidvalidity, "uid": r.uid}


def _ref_from(d: dict[str, str | int]) -> MessageRef:
    return MessageRef(str(d["mailbox"]), int(d["uidvalidity"]), int(d["uid"]))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


# The journal is a JSON document this program writes and reads; its shape is
# exactly what op_to_json produces.
type JsonOp = dict[str, object]


def op_to_json(op: Op) -> JsonOp:
    match op:
        case Move(ref=r, dest=d):
            return {"kind": op.kind, "ref": _ref_json(r), "dest": d}
        case Expunge(ref=r):
            return {"kind": op.kind, "ref": _ref_json(r)}
        case SetFlags(ref=r, flags=f):
            return {"kind": op.kind, "ref": _ref_json(r), "flags": sorted(f)}
        case Append(mailbox=m, data=d, flags=f):
            return {"kind": op.kind, "mailbox": m, "data": _b64(d), "flags": sorted(f)}
        case CreateMailbox(name=n) | DeleteMailbox(name=n):
            return {"kind": op.kind, "name": n}
        case RenameMailbox(old=o, new=n):
            return {"kind": op.kind, "old": o, "new": n}
        case Send():
            return {
                "kind": op.kind,
                "name": op.name,
                "sender": op.sender,
                "recipients": list(op.recipients),
                "wire": _b64(op.wire),
                "stored": _b64(op.stored),
                "subject": op.subject,
            }
        case PutScript(name=n, text=t):
            return {"kind": op.kind, "name": n, "text": _b64(t)}
        case DeleteScript(name=n) | ActivateScript(name=n):
            return {"kind": op.kind, "name": n}
        case RenameScript(old=o, new=n):
            return {"kind": op.kind, "old": o, "new": n}


def op_from_json(d: JsonOp) -> Op:
    kind = OpKind(str(d["kind"]))
    ref = d.get("ref")
    match kind:
        case OpKind.MOVE:
            return Move(_ref_from(ref), str(d["dest"]))  # type: ignore[arg-type]
        case OpKind.EXPUNGE:
            return Expunge(_ref_from(ref))  # type: ignore[arg-type]
        case OpKind.SET_FLAGS:
            return SetFlags(_ref_from(ref), frozenset(d["flags"]))  # type: ignore[arg-type]
        case OpKind.APPEND:
            return Append(
                str(d["mailbox"]),
                base64.b64decode(str(d["data"])),
                frozenset(d["flags"]),  # type: ignore[arg-type]
            )
        case OpKind.CREATE:
            return CreateMailbox(str(d["name"]))
        case OpKind.DELETE:
            return DeleteMailbox(str(d["name"]))
        case OpKind.RENAME:
            return RenameMailbox(str(d["old"]), str(d["new"]))
        case OpKind.SEND:
            return Send(
                name=str(d["name"]),
                sender=str(d["sender"]),
                recipients=tuple(d["recipients"]),  # type: ignore[arg-type]
                wire=base64.b64decode(str(d["wire"])),
                stored=base64.b64decode(str(d["stored"])),
                subject=str(d["subject"]),
            )
        case OpKind.PUT_SCRIPT:
            return PutScript(str(d["name"]), base64.b64decode(str(d["text"])))
        case OpKind.DELETE_SCRIPT:
            return DeleteScript(str(d["name"]))
        case OpKind.RENAME_SCRIPT:
            return RenameScript(str(d["old"]), str(d["new"]))
        case OpKind.ACTIVATE_SCRIPT:
            return ActivateScript(str(d["name"]))


# The view -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Entry:
    name: str
    size: int
    mtime: float
    flags: frozenset[str]
    subject: str
    sender: str
    source: MessageRef | bytes
    """Where the bytes come from: a server message, or data not yet appended."""
    pending: bool = False


@dataclass(slots=True)
class MailboxView:
    name: str
    delimiter: str | None
    selectable: bool
    entries: dict[str, Entry] = field(default_factory=dict)
    pending: bool = False


@dataclass(slots=True)
class View:
    mailboxes: dict[str, MailboxView]
    sends: dict[str, Send]
    scripts: dict[str, bytes] = field(default_factory=dict)
    active_script: str = ""

    def locate(self, ref: MessageRef) -> tuple[str, str] | None:
        for box in self.mailboxes.values():
            for name, entry in box.entries.items():
                if entry.source == ref:
                    return box.name, name
        return None


def _entry(ref: MessageRef, meta: MessageMeta) -> Entry:
    return Entry(
        name=message_filename(meta),
        size=meta.size,
        mtime=meta.internaldate,
        flags=meta.flags,
        subject=meta.subject,
        sender=meta.sender,
        source=ref,
    )


def _renamed(name: str, old: str, new: str, delim: str | None) -> str | None:
    if name == old:
        return new
    if delim and name.startswith(old + delim):
        return new + name[len(old) :]
    return None


def build_view(
    mailboxes: dict[str, Mailbox],
    ops: list[Op],
    scripts: dict[str, bytes] | None = None,
    active_script: str = "",
) -> View:
    view = View(mailboxes={}, sends={}, scripts=dict(scripts or {}), active_script=active_script)
    for box in mailboxes.values():
        mv = MailboxView(box.name, box.delimiter, box.selectable)
        for uid, meta in box.messages.items():
            entry = _entry(MessageRef(box.name, box.uidvalidity, uid), meta)
            mv.entries[entry.name] = entry
        view.mailboxes[box.name] = mv
    default_delim = next((b.delimiter for b in mailboxes.values() if b.delimiter), "/")

    appended = 0
    for op in ops:
        match op:
            case Move(ref=ref, dest=dest):
                where = view.locate(ref)
                target = view.mailboxes.get(dest)
                if where is None or target is None:
                    continue
                entry = view.mailboxes[where[0]].entries.pop(where[1])
                target.entries[entry.name] = replace(entry, pending=True)
            case Expunge(ref=ref):
                where = view.locate(ref)
                if where is not None:
                    del view.mailboxes[where[0]].entries[where[1]]
            case SetFlags(ref=ref, flags=flags):
                where = view.locate(ref)
                if where is not None:
                    box_entries = view.mailboxes[where[0]].entries
                    box_entries[where[1]] = replace(
                        box_entries[where[1]], flags=flags, pending=True
                    )
            case Append(mailbox=m, data=data, flags=flags):
                target = view.mailboxes.get(m)
                if target is None:
                    continue
                appended += 1
                name = f"pending-{appended:04d}.eml"
                target.entries[name] = Entry(
                    name=name,
                    size=len(data),
                    mtime=0.0,
                    flags=flags,
                    subject="",
                    sender="",
                    source=data,
                    pending=True,
                )
            case CreateMailbox(name=n):
                view.mailboxes.setdefault(n, MailboxView(n, default_delim, True, pending=True))
            case DeleteMailbox(name=n):
                view.mailboxes.pop(n, None)
            case RenameMailbox(old=old, new=new):
                renamed: dict[str, MailboxView] = {}
                for name, box in view.mailboxes.items():
                    target_name = _renamed(name, old, new, box.delimiter)
                    if target_name is None:
                        renamed[name] = box
                    else:
                        box.name = target_name
                        box.pending = True
                        renamed[target_name] = box
                view.mailboxes = renamed
            case Send():
                view.sends[op.name] = op
            case PutScript(name=n, text=t):
                view.scripts[n] = t
            case DeleteScript(name=n):
                view.scripts.pop(n, None)
            case RenameScript(old=old, new=new):
                if old in view.scripts:
                    view.scripts[new] = view.scripts.pop(old)
                    if view.active_script == old:
                        view.active_script = new
            case ActivateScript(name=n):
                view.active_script = n
    return view
