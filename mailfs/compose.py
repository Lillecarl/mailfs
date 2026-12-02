"""Turn a file written to `send/` into a message ready to submit. Pure.

The format is an RFC 5322 message, with shortcuts for writing one by hand:

    To: alice@example.org, Bob <bob@example.org>
    Cc: carol@example.org
    Subject: Lunch?

    Plain text body, any charset the file is in as long as it is UTF-8.

From, Date and Message-ID are filled in when absent. A body without a
Content-Type is taken as UTF-8 plain text and encoded properly. Bcc is a
recipient list and is dropped from what goes on the wire; the copy kept in
Sent carries it, as mail clients do.

A header with an empty value is dropped, and so are the `# mailfs:` guidance
lines at the top of the body, so a filled-in copy of `template()` is valid
as it stands.
"""

from __future__ import annotations

import email.policy
import email.utils
import re
from dataclasses import dataclass
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Final, cast

GUIDE: Final = b"# mailfs:"
# Not every "#" line: a body that opens with a Markdown heading is mail.
_GUIDANCE: Final = re.compile(rb"\A(?:(?:" + re.escape(GUIDE) + rb"[^\n]*)?\n)+")
TEMPLATE_HEADERS: Final = (
    "From",
    "To",
    "Cc",
    "Bcc",
    "Reply-To",
    "Subject",
    "In-Reply-To",
    "References",
)


class ComposeError(ValueError):
    pass


def template(address: str) -> bytes:
    """A message to copy and fill in: every header mailfs reads, From set."""
    headers = "".join(f"{h}: {address if h == 'From' else ''}\n" for h in TEMPLATE_HEADERS)
    guide = (
        "Fill in the headers; empty ones are dropped. Addresses are comma-separated.",
        "These lines are removed before sending. Write the body below them.",
        "Copy this file into send/ under any name: it is a draft, kept across restarts.",
        "Rename the draft to NAME.final to send it. Only that rename sends.",
    )
    lines = "".join(f"{GUIDE.decode()} {line}\n" for line in guide)
    return f"{headers}\n{lines}\n".encode()


def strip_guidance(raw: bytes) -> bytes:
    """`raw` without the guidance lines and blank lines at the top of its body."""
    head, sep, body = raw.replace(b"\r\n", b"\n").partition(b"\n\n")
    top = _GUIDANCE.match(body)
    if not sep or top is None or GUIDE not in top.group():
        return raw
    return head + sep + body[top.end() :]


def _drop_empty_headers(msg: EmailMessage) -> None:
    empty = {name for name, value in msg.items() if not str(value).strip()}
    for name in empty:
        kept = [v for v in msg.get_all(name, []) if str(v).strip()]
        del msg[name]
        for value in kept:
            msg[name] = value


@dataclass(frozen=True, slots=True)
class Outgoing:
    sender: str
    """Envelope sender: the bare address of From."""
    recipients: tuple[str, ...]
    wire: bytes
    """What SMTP DATA carries: no Bcc."""
    stored: bytes
    """What goes into Sent: with Bcc."""
    subject: str


def compose(raw: bytes, *, default_from: str, now: float | None = None) -> Outgoing:
    if not raw.strip():
        raise ComposeError("the file is empty")
    msg = cast(
        "EmailMessage",
        BytesParser(policy=email.policy.default).parsebytes(
            strip_guidance(raw.replace(b"\r\n", b"\n"))
        ),
    )
    if msg.defects and not msg.keys():
        raise ComposeError(f"no headers found: {msg.defects}")
    _drop_empty_headers(msg)

    if "Content-Type" not in msg and not msg.is_multipart():
        payload = msg.get_payload(decode=True)
        body = payload if isinstance(payload, bytes) else b""
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ComposeError("a body without Content-Type must be UTF-8") from exc
        msg.set_content(text)

    if "From" not in msg:
        msg["From"] = default_from
    if "Date" not in msg:
        msg["Date"] = email.utils.formatdate(now, localtime=True)
    if "Message-ID" not in msg:
        domain = email.utils.parseaddr(str(msg["From"]))[1].rpartition("@")[2] or None
        msg["Message-ID"] = email.utils.make_msgid(domain=domain)

    senders = email.utils.getaddresses([str(v) for v in msg.get_all("From", [])])
    if len(senders) != 1 or "@" not in senders[0][1]:
        raise ComposeError("From must hold exactly one address")
    sender = senders[0][1]

    fields = [str(v) for h in ("To", "Cc", "Bcc") for v in msg.get_all(h, [])]
    recipients: list[str] = []
    for _, addr in email.utils.getaddresses(fields):
        if "@" not in addr:
            raise ComposeError(f"not an address: {addr!r}")
        if addr not in recipients:
            recipients.append(addr)
    if not recipients:
        raise ComposeError("no recipients in To, Cc or Bcc")

    stored = msg.as_bytes(policy=email.policy.SMTP)
    del msg["Bcc"]
    wire = msg.as_bytes(policy=email.policy.SMTP)
    return Outgoing(
        sender=sender,
        recipients=tuple(recipients),
        wire=wire,
        stored=stored,
        subject=str(msg.get("Subject", "")),
    )
