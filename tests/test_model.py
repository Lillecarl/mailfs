from __future__ import annotations

import anyio
import pytest

from mailfs.journal import Journal
from mailfs.model import (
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
    build_view,
    message_filename,
    op_from_json,
    op_to_json,
    rewrite_ref,
    slug,
    uid_from_filename,
)

UV = 100


def _boxes() -> dict[str, Mailbox]:
    meta = MessageMeta(
        uid=7,
        size=10,
        internaldate=1.0,
        flags=frozenset(),
        subject="Hej då!",
        sender="a",
    )
    return {
        "INBOX": Mailbox("INBOX", "/", frozenset(), uidvalidity=UV, messages={7: meta}),
        "Trash": Mailbox("Trash", "/", frozenset({"\\Trash"}), uidvalidity=5),
        "Lists": Mailbox("Lists", "/", frozenset()),
        "Lists/nix": Mailbox("Lists/nix", "/", frozenset()),
    }


REF = MessageRef("INBOX", UV, 7)
NAME = "000007_Hej-då.eml"


def test_names() -> None:
    assert slug("  Re: [nix] a/b?  ") == "Re-nix-a-b"
    assert slug("") == "no-subject"
    meta = _boxes()["INBOX"].messages[7]
    assert message_filename(meta) == NAME
    assert uid_from_filename(NAME) == 7
    assert uid_from_filename("x.eml") is None


def test_live_view_is_the_server() -> None:
    view = build_view(_boxes(), [])
    assert list(view.mailboxes["INBOX"].entries) == [NAME]
    assert view.mailboxes["INBOX"].entries[NAME].source == REF


def test_paused_move_then_flag_then_expunge() -> None:
    view = build_view(_boxes(), [Move(REF, "Trash"), SetFlags(REF, frozenset({"\\Seen"}))])
    assert view.mailboxes["INBOX"].entries == {}
    moved = view.mailboxes["Trash"].entries[NAME]
    assert moved.pending and moved.flags == {"\\Seen"} and moved.source == REF
    view = build_view(_boxes(), [Move(REF, "Trash"), Expunge(REF)])
    assert view.mailboxes["Trash"].entries == {}


def test_paused_mailbox_ops_and_append_and_send() -> None:
    send = Send("hi.eml", "me@x", ("a@x",), b"w", b"stored", "s")
    ops: list[Op] = [
        CreateMailbox("New"),
        Append("New", b"Subject: x\r\n\r\nb"),
        RenameMailbox("Lists", "Groups"),
        DeleteMailbox("Trash"),
        send,
    ]
    view = build_view(_boxes(), ops)
    assert set(view.mailboxes) == {"INBOX", "New", "Groups", "Groups/nix"}
    assert list(view.mailboxes["New"].entries) == ["pending-0001.eml"]
    assert view.sends == {"hi.eml": send}


def test_paused_script_ops() -> None:
    server = {"old": b"keep;\n", "spam": b"discard;\n"}
    ops: list[Op] = [
        PutScript("new", b"stop;\n"),
        RenameScript("spam", "junk"),
        DeleteScript("old"),
    ]
    view = build_view({}, ops, server, "spam")
    assert view.scripts == {"new": b"stop;\n", "junk": b"discard;\n"}
    assert view.active_script == "junk"
    view = build_view({}, [*ops, ActivateScript("")], server, "spam")
    assert view.active_script == ""
    assert server == {"old": b"keep;\n", "spam": b"discard;\n"}


def test_rewrite_ref_after_commit_move() -> None:
    new = MessageRef("Trash", 5, 1)
    assert rewrite_ref(SetFlags(REF, frozenset()), REF, new) == SetFlags(new, frozenset())
    other = Expunge(MessageRef("INBOX", UV, 8))
    assert rewrite_ref(other, REF, new) is other


@pytest.mark.parametrize(
    "op",
    [
        Move(REF, "Trash"),
        Expunge(REF),
        SetFlags(REF, frozenset({"\\Seen", "$x"})),
        Append("INBOX", b"\x00\xff", frozenset({"\\Seen"})),
        CreateMailbox("a"),
        DeleteMailbox("a"),
        RenameMailbox("a", "b"),
        Send("n", "s@x", ("a@x", "b@x"), b"w", b"st", "subj"),
        PutScript("spam", b'require "fileinto";\n'),
        DeleteScript("spam"),
        RenameScript("spam", "junk"),
        ActivateScript(""),
    ],
)
def test_op_json_roundtrip(op: object) -> None:
    assert op_from_json(op_to_json(op)) == op  # type: ignore[arg-type]


async def test_journal_roundtrip(tmp_path: object) -> None:
    path = anyio.Path(str(tmp_path)) / "acct" / "journal.json"
    j = Journal(path)
    j.paused = True
    j.ops = [Move(REF, "Trash"), Append("INBOX", b"x")]
    await j.save()
    assert (await path.stat()).st_mode & 0o777 == 0o600
    k = Journal(path)
    await k.load()
    assert (k.paused, k.ops) == (True, j.ops)
