"""ManageSieve (RFC 5804) on anyio streams: list, read, check, store Sieve scripts.

One short session per operation: scripts change rarely, and a connection
held open would need the keepalive and reconnect logic IMAP has.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import ssl
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

import anyio
from anyio.streams.buffered import BufferedByteReceiveStream
from anyio.streams.tls import TLSStream

from .imap import TlsMode

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from anyio.abc import ByteStream

log = logging.getLogger(__name__)

TIMEOUT: Final = 60.0
MAX_LINE: Final = 65536
MAX_LITERAL: Final = 1 << 24


class Code(StrEnum):
    """Response codes a caller acts on (RFC 5804 1.3)."""

    ACTIVE = "ACTIVE"
    NONEXISTENT = "NONEXISTENT"
    ALREADYEXISTS = "ALREADYEXISTS"
    QUOTA = "QUOTA"
    WARNINGS = "WARNINGS"


class SieveError(Exception):
    """The server answered NO or BYE, or spoke something else than ManageSieve."""

    def __init__(self, command: str, text: str, code: str = "") -> None:
        super().__init__(f"{command}: {f'({code}) ' if code else ''}{text}")
        self.command = command
        self.code = code.split("/")[0].upper()
        self.text = text


@dataclass(frozen=True, slots=True)
class SieveEndpoint:
    host: str
    port: int
    tls: TlsMode
    ssl_context: ssl.SSLContext | None = None


@dataclass(frozen=True, slots=True)
class Script:
    name: str
    active: bool


@dataclass(frozen=True, slots=True)
class Reply:
    """A command's outcome: the untagged lines before it, as token lists."""

    lines: list[list[str | bytes]]
    status: str
    code: str
    text: str


def quote(text: str) -> str:
    """A quoted string, for names; scripts go as literals."""
    if any(c in text for c in "\r\n\0"):
        raise ValueError(f"not allowed in a ManageSieve string: {text!r}")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def literal(data: bytes) -> bytes:
    """A non-synchronizing literal: every ManageSieve server takes `{n+}`."""
    return b"{%d+}\r\n" % len(data) + data


def tokens(line: bytes) -> tuple[list[str | bytes], int | None]:
    """One line's tokens: atoms and quoted strings as str, a parenthesised
    response code as "(...)" text. A trailing `{n}` means a literal of n bytes
    follows; its size is returned instead of being a token."""
    out: list[str | bytes] = []
    i = 0
    while i < len(line):
        c = line[i : i + 1]
        if c == b" ":
            i += 1
        elif c == b'"':
            buf = bytearray()
            i += 1
            while i < len(line) and line[i : i + 1] != b'"':
                if line[i : i + 1] == b"\\":
                    i += 1
                buf += line[i : i + 1]
                i += 1
            if i >= len(line):
                raise SieveError("parse", f"unterminated string in {line!r}")
            out.append(buf.decode("utf-8", "replace"))
            i += 1
        elif c == b"(":
            end = line.find(b")", i)
            if end < 0:
                raise SieveError("parse", f"unterminated code in {line!r}")
            out.append(line[i : end + 1].decode("utf-8", "replace"))
            i = end + 1
        elif c == b"{":
            end = line.find(b"}", i)
            if end < 0 or line[end + 1 :].strip():
                raise SieveError("parse", f"bad literal in {line!r}")
            return out, int(line[i + 1 : end].rstrip(b"+"))
        else:
            end = line.find(b" ", i)
            end = len(line) if end < 0 else end
            out.append(line[i:end].decode("utf-8", "replace"))
            i = end
    return out, None


class Session:
    def __init__(self, stream: ByteStream) -> None:
        self.stream = stream
        self.reader = BufferedByteReceiveStream(stream)
        self.capabilities: dict[str, str] = {}

    def rebind(self, stream: ByteStream) -> None:
        self.stream = stream
        self.reader = BufferedByteReceiveStream(stream)

    async def _line(self) -> list[str | bytes]:
        """One response line, with any literals it carries read in."""
        out: list[str | bytes] = []
        while True:
            raw = await self.reader.receive_until(b"\r\n", MAX_LINE)
            log.debug("S: %s", raw[:200].decode("utf-8", "replace"))
            parts, size = tokens(raw)
            out.extend(parts)
            if size is None:
                return out
            if size > MAX_LITERAL:
                raise SieveError("parse", f"literal of {size} bytes")
            out.append(await self.reader.receive_exactly(size))

    async def reply(self, command: str) -> Reply:
        lines: list[list[str | bytes]] = []
        while True:
            line = await self._line()
            head = line[0] if line and isinstance(line[0], str) else ""
            if head.upper() in ("OK", "NO", "BYE"):
                rest = line[1:]
                code = ""
                if rest and isinstance(rest[0], str) and rest[0].startswith("("):
                    code = rest.pop(0)[1:-1]
                text = " ".join(t if isinstance(t, str) else t.decode() for t in rest)
                if head.upper() != "OK":
                    raise SieveError(command, text, code)
                return Reply(lines, "OK", code.split("/")[0].upper(), text)
            lines.append(line)

    async def send(self, data: bytes, *, secret: bool = False) -> None:
        shown = b"<credentials>" if secret else data.split(b"\r\n", 1)[0]
        log.debug("C: %s", shown.decode("utf-8", "replace"))
        await self.stream.send(data + b"\r\n")

    async def command(self, verb: str, *args: str, payload: bytes | None = None) -> Reply:
        line = " ".join((verb, *args)).encode()
        if payload is not None:
            line += b" " + literal(payload)
        await self.send(line)
        return await self.reply(verb)

    async def read_capabilities(self) -> None:
        reply = await self.reply("greeting")
        self.capabilities = {
            str(line[0]).upper(): str(line[1]) if len(line) > 1 else ""
            for line in reply.lines
            if line
        }

    # Operations ------------------------------------------------------------

    async def list_scripts(self) -> list[Script]:
        reply = await self.command("LISTSCRIPTS")
        return [
            Script(str(line[0]), len(line) > 1 and str(line[1]).upper() == "ACTIVE")
            for line in reply.lines
            if line
        ]

    async def get_script(self, name: str) -> bytes:
        reply = await self.command("GETSCRIPT", quote(name))
        for line in reply.lines:
            for token in line:
                if isinstance(token, bytes):
                    return token
            if line and isinstance(line[0], str):
                return line[0].encode()
        return b""

    async def check_script(self, text: bytes) -> str:
        """Raises SieveError if the server rejects the script; returns warnings."""
        reply = await self.command("CHECKSCRIPT", payload=text)
        return reply.text if reply.code == Code.WARNINGS else ""

    async def put_script(self, name: str, text: bytes) -> str:
        reply = await self.command("PUTSCRIPT", quote(name), payload=text)
        return reply.text if reply.code == Code.WARNINGS else ""

    async def delete_script(self, name: str) -> None:
        await self.command("DELETESCRIPT", quote(name))

    async def rename_script(self, old: str, new: str) -> None:
        await self.command("RENAMESCRIPT", quote(old), quote(new))

    async def set_active(self, name: str) -> None:
        """Make `name` the active script; "" deactivates every script."""
        await self.command("SETACTIVE", quote(name))


async def _connect(endpoint: SieveEndpoint, context: ssl.SSLContext) -> Session:
    stream: ByteStream = await anyio.connect_tcp(
        endpoint.host,
        endpoint.port,
        tls=endpoint.tls is TlsMode.TLS,
        ssl_context=context if endpoint.tls is TlsMode.TLS else None,
        tls_standard_compatible=False,
    )
    s = Session(stream)
    await s.read_capabilities()
    if endpoint.tls is TlsMode.STARTTLS:
        if "STARTTLS" not in s.capabilities:
            raise SieveError("STARTTLS", "server does not offer STARTTLS")
        await s.command("STARTTLS")
        s.rebind(
            await TLSStream.wrap(
                s.stream, hostname=endpoint.host, ssl_context=context, standard_compatible=False
            )
        )
        # RFC 5804 2.2: the server sends its capabilities again, unasked.
        await s.read_capabilities()
    return s


@contextlib.asynccontextmanager
async def session(endpoint: SieveEndpoint, user: str, password: str) -> AsyncIterator[Session]:
    """A logged-in session; every step inside it shares one deadline."""
    context = endpoint.ssl_context or ssl.create_default_context()
    with anyio.fail_after(TIMEOUT):
        s = await _connect(endpoint, context)
        try:
            token = base64.b64encode(f"\0{user}\0{password}".encode()).decode()
            await s.send(f'AUTHENTICATE "PLAIN" "{token}"'.encode(), secret=True)
            await s.reply("AUTHENTICATE")
            yield s
            with contextlib.suppress(
                SieveError, OSError, anyio.EndOfStream, anyio.BrokenResourceError
            ):
                await s.send(b"LOGOUT")
                await s.reply("LOGOUT")
        finally:
            with (
                anyio.CancelScope(shield=True),
                contextlib.suppress(OSError, anyio.BrokenResourceError),
            ):
                await s.stream.aclose()
