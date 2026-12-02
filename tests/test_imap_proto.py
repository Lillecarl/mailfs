from __future__ import annotations

import pytest

from mailfs.imap_proto import (
    Atom,
    format_seqset,
    pairs,
    parse_response,
    parse_seqset,
    quote,
)


def test_tagged_with_code() -> None:
    r = parse_response(b"a3 OK [READ-WRITE] SELECT completed")
    assert (r.tag, r.kind, r.code, r.text) == (
        "a3",
        "OK",
        ["READ-WRITE"],
        "SELECT completed",
    )


def test_untagged_code_with_list() -> None:
    r = parse_response(rb"* OK [PERMANENTFLAGS (\Seen \Answered \*)] Permanent flags")
    assert r.code == ["PERMANENTFLAGS", ["\\Seen", "\\Answered", "\\*"]]
    assert r.text == "Permanent flags"


def test_continuation() -> None:
    r = parse_response(b"+ idling")
    assert (r.tag, r.kind, r.text) == ("+", "+", "idling")


def test_exists() -> None:
    r = parse_response(b"* 12 EXISTS")
    assert (r.kind, r.number) == ("EXISTS", 12)


def test_status_as_migadu_sends_it() -> None:
    r = parse_response(
        b'* STATUS "Archive" (MESSAGES 0 UIDNEXT 2 UIDVALIDITY 1796226409 HIGHESTMODSEQ 902773232)'
    )
    assert r.kind == "STATUS"
    name, items = r.values
    assert name == "Archive"
    assert pairs(items) == {
        "MESSAGES": 0,
        "UIDNEXT": 2,
        "UIDVALIDITY": 1796226409,
        "HIGHESTMODSEQ": 902773232,
    }


def test_status_atom_mailbox() -> None:
    r = parse_response(b"* STATUS INBOX (MESSAGES 0)")
    assert r.values[0] == "INBOX"
    assert isinstance(r.values[0], Atom)


def test_list() -> None:
    r = parse_response(rb'* LIST (\HasNoChildren \Sent \Subscribed) "/" "Sent"')
    assert r.values == [["\\HasNoChildren", "\\Sent", "\\Subscribed"], "/", "Sent"]


def test_list_nil_delimiter_and_escape() -> None:
    r = parse_response(rb'* LIST () NIL "a\"b\\c"')
    assert r.values == [[], None, 'a"b\\c']


def test_fetch_with_literal_body() -> None:
    body = b"Subject: x\r\n\r\nhi (there) {3}\r\n"
    raw = b"* 1 FETCH (UID 7 BODY[] {%d}\r\n" % len(body) + body + b" FLAGS (\\Seen))"
    r = parse_response(raw)
    assert (r.kind, r.number) == ("FETCH", 1)
    items = pairs(r.values[0])
    assert items["UID"] == 7
    assert items["BODY[]"] == body
    assert items["FLAGS"] == ["\\Seen"]


def test_fetch_section_with_spaces_is_one_key() -> None:
    raw = b"* 1 FETCH (BODY[HEADER.FIELDS (SUBJECT FROM)] {2}\r\nab UID 3)"
    items = pairs(parse_response(raw).values[0])
    assert items == {"BODY[HEADER.FIELDS (SUBJECT FROM)]": b"ab", "UID": 3}


def test_envelope_nil_and_nested() -> None:
    raw = (
        b'* 2 FETCH (UID 9 ENVELOPE ("Wed, 2 Dec 2026 16:00:00 +0000" "=?utf-8?q?h=C3=A9?="'
        b' (("Ann" NIL "ann" "example.org")) NIL NIL NIL NIL NIL NIL "<id@x>"))'
    )
    env = pairs(parse_response(raw).values[0])["ENVELOPE"]
    assert isinstance(env, list)
    assert env[1] == "=?utf-8?q?h=C3=A9?="
    assert env[2] == [["Ann", None, "ann", "example.org"]]
    assert env[3] is None


def test_vanished_earlier() -> None:
    r = parse_response(b"* VANISHED (EARLIER) 1:3,9")
    assert r.values == [["EARLIER"], Atom("1:3,9")]


def test_nil_string_is_not_nil() -> None:
    assert parse_response(b'* X "NIL" NIL').values == ["NIL", None]


def test_seqset_roundtrip() -> None:
    assert parse_seqset("1:3,7,9:8") == {1, 2, 3, 7, 8, 9}
    assert format_seqset([9, 1, 2, 3, 7, 8]) == "1:3,7:9"
    assert format_seqset({5}) == "5"


def test_quote() -> None:
    assert quote('a"b\\') == '"a\\"b\\\\"'
    with pytest.raises(ValueError, match="literal"):
        quote("a\r\nb")
