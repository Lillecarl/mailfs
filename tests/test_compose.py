from __future__ import annotations

import email
import email.policy

import pytest

from mailfs.compose import ComposeError, compose


def test_minimal_hand_written() -> None:
    raw = b"To: Ann <ann@example.org>\nBcc: hidden@example.org\nSubject: Hej\n\nR\xc3\xa4ksm\xc3\xb6rg\xc3\xa5s\n"
    out = compose(raw, default_from="me@example.net", now=0)
    assert out.sender == "me@example.net"
    assert out.recipients == ("ann@example.org", "hidden@example.org")
    assert b"Bcc" not in out.wire
    assert b"Bcc: hidden@example.org" in out.stored
    assert b"\r\n" in out.wire and b"\n\n" not in out.wire.replace(b"\r\n", b"")
    parsed = email.message_from_bytes(out.wire, policy=email.policy.default)
    assert parsed.get_content().strip() == "Räksmörgås"  # type: ignore[attr-defined]
    assert parsed["Message-ID"].endswith("@example.net>")
    assert out.subject == "Hej"


def test_keeps_explicit_from_and_dedups() -> None:
    raw = b"From: Other <o@x.org>\nTo: a@x.org, a@x.org\nCc: b@x.org\n\nbody\n"
    out = compose(raw, default_from="me@example.net")
    assert out.sender == "o@x.org"
    assert out.recipients == ("a@x.org", "b@x.org")


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        (b"", "empty"),
        (b"Subject: x\n\nbody\n", "no recipients"),
        (b"To: nobody\n\nbody\n", "not an address"),
        (b"To: a@x.org\n\n\xff\xfe\n", "UTF-8"),
    ],
)
def test_rejects(raw: bytes, match: str) -> None:
    with pytest.raises(ComposeError, match=match):
        compose(raw, default_from="me@example.net")
