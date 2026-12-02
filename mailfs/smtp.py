"""SMTP submission on anyio streams: EHLO, STARTTLS, AUTH PLAIN, one message."""

from __future__ import annotations

import base64
import contextlib
import logging
import re
import socket
import ssl
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import anyio
from anyio.streams.buffered import BufferedByteReceiveStream
from anyio.streams.tls import TLSStream

from .imap import TlsMode

if TYPE_CHECKING:
    from anyio.abc import ByteStream

log = logging.getLogger(__name__)

TIMEOUT: Final = 120.0
TEARDOWN_TIMEOUT: Final = 5.0
MAX_LINE: Final = 65536


class SmtpError(Exception):
    def __init__(self, stage: str, code: int, text: str) -> None:
        super().__init__(f"{stage}: {code} {text}")
        self.code = code


@dataclass(frozen=True, slots=True)
class SmtpEndpoint:
    host: str
    port: int
    tls: TlsMode
    ssl_context: ssl.SSLContext | None = None


def dot_stuff(message: bytes) -> bytes:
    """The DATA payload: CRLF line ends, leading dots doubled, terminator added."""
    body = re.sub(rb"\r?\n", b"\r\n", message)
    if not body.endswith(b"\r\n"):
        body += b"\r\n"
    body = re.sub(rb"(?m)^\.", b"..", body)
    return body + b".\r\n"


class _Session:
    def __init__(self, stream: ByteStream) -> None:
        self.stream = stream
        self.reader = BufferedByteReceiveStream(stream)

    def rebind(self, stream: ByteStream) -> None:
        self.stream = stream
        self.reader = BufferedByteReceiveStream(stream)

    async def reply(self, stage: str, *expect: int) -> list[str]:
        lines: list[str] = []
        while True:
            raw = await self.reader.receive_until(b"\r\n", MAX_LINE)
            text = raw.decode("utf-8", "replace")
            log.debug("S: %s", text)
            lines.append(text[4:])
            if len(text) < 4 or text[3] != "-":
                break
        code = int(text[:3])
        if code not in expect:
            raise SmtpError(stage, code, " / ".join(lines))
        return lines

    async def send(self, line: str, *, secret: bool = False) -> None:
        log.debug("C: %s", "<credentials>" if secret else line)
        await self.stream.send(line.encode() + b"\r\n")

    async def ehlo(self) -> set[str]:
        # gethostname, not getfqdn: getfqdn resolves DNS and blocks the loop.
        await self.send(f"EHLO {socket.gethostname() or 'localhost'}")
        return {line.split(" ")[0].upper() for line in await self.reply("EHLO", 250)}


async def _deliver(
    s: _Session,
    endpoint: SmtpEndpoint,
    context: ssl.SSLContext,
    credentials: tuple[str, str],
    sender: str,
    recipients: list[str],
    message: bytes,
) -> None:
    """Everything up to and including the server accepting the message."""
    await s.reply("greeting", 220)
    features = await s.ehlo()
    if endpoint.tls is TlsMode.STARTTLS:
        if "STARTTLS" not in features:
            raise SmtpError("STARTTLS", 0, "server does not offer STARTTLS")
        await s.send("STARTTLS")
        await s.reply("STARTTLS", 220)
        s.rebind(
            await TLSStream.wrap(
                s.stream, hostname=endpoint.host, ssl_context=context, standard_compatible=False
            )
        )
        features = await s.ehlo()
    user, password = credentials
    token = base64.b64encode(f"\0{user}\0{password}".encode()).decode()
    await s.send(f"AUTH PLAIN {token}", secret=True)
    await s.reply("AUTH", 235)
    utf8 = " SMTPUTF8" if "SMTPUTF8" in features and not message.isascii() else ""
    await s.send(f"MAIL FROM:<{sender}>{utf8}")
    await s.reply("MAIL FROM", 250)
    for rcpt in recipients:
        await s.send(f"RCPT TO:<{rcpt}>")
        await s.reply(f"RCPT TO {rcpt}", 250, 251)
    await s.send("DATA")
    await s.reply("DATA", 354)
    await s.stream.send(dot_stuff(message))
    await s.reply("message", 250)


async def send_message(
    endpoint: SmtpEndpoint,
    user: str,
    password: str,
    sender: str,
    recipients: list[str],
    message: bytes,
) -> None:
    """Submit one message. Raises on any failure up to the server accepting it.

    After the 250 for the message, nothing raises: QUIT and the close can
    still fail, and a caller that saw that as a failure would send again.
    """
    if not recipients:
        raise ValueError("no recipients")
    context = endpoint.ssl_context or ssl.create_default_context()
    with anyio.fail_after(TIMEOUT):
        stream: ByteStream = await anyio.connect_tcp(
            endpoint.host,
            endpoint.port,
            tls=endpoint.tls is TlsMode.TLS,
            ssl_context=context if endpoint.tls is TlsMode.TLS else None,
            tls_standard_compatible=False,
        )
    s = _Session(stream)
    try:
        with anyio.fail_after(TIMEOUT):
            await _deliver(s, endpoint, context, (user, password), sender, recipients, message)
        # Accepted. The outcome is settled; teardown faults are only logged.
        try:
            with anyio.fail_after(TEARDOWN_TIMEOUT):
                await s.send("QUIT")
                await s.reply("QUIT", 221)
        except (
            OSError,
            TimeoutError,
            SmtpError,
            ValueError,
            # A server that hangs up after 250 fails QUIT's send or its reply,
            # depending on timing: both ends of the race are listed.
            anyio.EndOfStream,
            anyio.IncompleteRead,
            anyio.DelimiterNotFound,
            anyio.BrokenResourceError,
            anyio.ClosedResourceError,
        ) as exc:
            log.debug("SMTP QUIT after acceptance failed: %r", exc)
    finally:
        with (
            anyio.CancelScope(shield=True),
            contextlib.suppress(OSError, anyio.BrokenResourceError),
        ):
            await s.stream.aclose()
