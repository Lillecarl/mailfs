"""An IMAP connection on anyio streams.

One reader task per connection parses responses into a memory stream, and
commands consume from it. A caller cancelled mid-command therefore never
leaves half a literal in the byte buffer; the next command drops whatever
the cancelled one left behind, up to its tagged completion.
"""

from __future__ import annotations

import base64
import contextlib
import itertools
import logging
import ssl
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Final

import anyio
from anyio.streams.buffered import BufferedByteReceiveStream
from anyio.streams.tls import TLSStream

from .imap_proto import (
    CONTINUATION,
    LITERAL_TAIL,
    ParseError,
    Response,
    parse_response,
    quote,
)

if TYPE_CHECKING:
    from anyio.abc import ByteStream
    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

log = logging.getLogger(__name__)

MAX_LINE: Final = 1 << 20
COMMAND_TIMEOUT: Final = 120.0
# RFC 2177 lets a server drop an IDLE after 30 minutes.
IDLE_REFRESH: Final = 25 * 60.0


class TlsMode(StrEnum):
    TLS = "tls"
    STARTTLS = "starttls"
    PLAIN = "plain"


class ImapError(Exception):
    """The server answered NO or BAD, or the connection broke."""


class CommandFailed(ImapError):
    def __init__(self, command: str, status: Response) -> None:
        code = f"[{' '.join(str(v) for v in status.code)}] " if status.code else ""
        super().__init__(f"{command}: {status.kind} {code}{status.text}")
        self.status = status


class ConnectionLost(ImapError):
    pass


@dataclass(frozen=True, slots=True)
class Endpoint:
    host: str
    port: int
    tls: TlsMode
    ssl_context: ssl.SSLContext | None = None


@dataclass(slots=True)
class Result:
    status: Response
    untagged: list[Response] = field(default_factory=list)

    def of(self, kind: str) -> list[Response]:
        return [r for r in self.untagged if r.kind == kind]


class Literal(bytes):
    """A command argument sent as a literal rather than as text."""

    __slots__ = ()


type Arg = str | Literal


class Connection:
    def __init__(self, stream: ByteStream) -> None:
        self._stream = stream
        send: MemoryObjectSendStream[Response]
        recv: MemoryObjectReceiveStream[Response]
        send, recv = anyio.create_memory_object_stream[Response](256)
        self._send = send
        self._recv = recv
        self._tags = (f"m{n}" for n in itertools.count(1))
        self._lock = anyio.Lock()
        self._pending_tag: str | None = None
        self.capabilities: frozenset[str] = frozenset()
        self.enabled: frozenset[str] = frozenset()
        self.selected: str | None = None
        self.on_unsolicited: Callable[[Response], None] | None = None
        self.scope: anyio.CancelScope | None = None

    def abort(self) -> None:
        """End the `connect()` block that owns this connection."""
        if self.scope is not None:
            self.scope.cancel()

    # Reading -----------------------------------------------------------

    async def _reader(self, buffered: BufferedByteReceiveStream) -> None:
        try:
            async with self._send:
                while True:
                    line = await buffered.receive_until(b"\r\n", MAX_LINE)
                    raw = bytearray(line)
                    while m := LITERAL_TAIL.search(line):
                        raw += b"\r\n" + await buffered.receive_exactly(int(m[1]))
                        line = await buffered.receive_until(b"\r\n", MAX_LINE)
                        raw += line
                    response = parse_response(bytes(raw))
                    log.debug("S: %s", _preview(bytes(raw)))
                    await self._send.send(response)
        except (
            anyio.EndOfStream,
            anyio.IncompleteRead,
            anyio.BrokenResourceError,
            OSError,
        ) as exc:
            log.debug("reader stopped: %r", exc)
        except (ParseError, anyio.DelimiterNotFound) as exc:
            # Unparseable means the stream position is unknown; nothing after it
            # can be trusted. Consumers see ConnectionLost and the owner reconnects.
            log.warning("IMAP protocol error, dropping the connection: %s", exc)
        finally:
            self.abort()

    async def _next(self) -> Response:
        try:
            return await self._recv.receive()
        except anyio.EndOfStream:
            raise ConnectionLost("server closed the connection") from None

    async def _write(self, data: bytes) -> None:
        log.debug("C: %s", _preview(data))
        try:
            await self._stream.send(data)
        except (anyio.BrokenResourceError, anyio.ClosedResourceError, OSError) as exc:
            raise ConnectionLost(str(exc)) from exc

    # Commands -----------------------------------------------------------

    @property
    def broken(self) -> bool:
        """A command was interrupted mid-flight; the protocol state is unknown.

        Not recoverable in place: the server may be waiting for literal bytes
        or for the DONE of an IDLE. The owner reconnects instead.
        """
        return self._pending_tag is not None

    def _unsolicited(self, r: Response) -> None:
        if self.on_unsolicited is not None and r.tag is None:
            self.on_unsolicited(r)

    async def command(self, *parts: Arg, check: bool = True) -> Result:
        async with self._lock:
            with anyio.fail_after(COMMAND_TIMEOUT):
                return await self._command(parts, check=check)

    async def _command(self, parts: tuple[Arg, ...], *, check: bool) -> Result:
        if self.broken:
            raise ConnectionLost("an earlier command was interrupted")
        tag = next(self._tags)
        self._pending_tag = tag
        non_sync = "LITERAL+" in self.capabilities
        # Error messages reach logs and .mailfs/status; arguments of a login never do.
        first = parts[0] if parts and isinstance(parts[0], str) else ""
        if first.upper() in ("LOGIN", "AUTHENTICATE"):
            name = first
        else:
            name = " ".join(p for p in parts if not isinstance(p, Literal))
        chunk = bytearray(tag.encode())
        result = Result(status=Response(tag=tag, kind="BAD"))
        for part in parts:
            if isinstance(part, Literal):
                chunk += b" {%d%s}\r\n" % (len(part), b"+" if non_sync else b"")
                if not non_sync:
                    await self._write(bytes(chunk))
                    chunk.clear()
                    await self._await_continuation(tag, result)
                chunk += part
            else:
                chunk += b" " + part.encode()
        chunk += b"\r\n"
        await self._write(bytes(chunk))
        while True:
            r = await self._next()
            if r.tag == tag:
                self._pending_tag = None
                result.status = r
                if check and not r.ok:
                    raise CommandFailed(name, r)
                return result
            result.untagged.append(r)
            if r.tag is None and r.kind not in (
                "FETCH",
                "LIST",
                "STATUS",
                "ESEARCH",
                "SEARCH",
            ):
                self._unsolicited(r)

    async def _await_continuation(self, tag: str, result: Result) -> None:
        while True:
            r = await self._next()
            if r.tag == CONTINUATION:
                return
            if r.tag == tag:
                self._pending_tag = None
                raise CommandFailed("literal", r)
            result.untagged.append(r)

    async def idle(self, on_response: Callable[[Response], None]) -> None:
        """IDLE until IDLE_REFRESH passes, feeding `on_response`.

        No task group in here: trio would wrap a ConnectionLost raised in its
        body into an ExceptionGroup, and callers catch the plain exception.
        """
        async with self._lock:
            if self.broken:
                raise ConnectionLost("an earlier command was interrupted")
            with anyio.fail_after(COMMAND_TIMEOUT):
                tag = next(self._tags)
                self._pending_tag = tag
                await self._write(tag.encode() + b" IDLE\r\n")
                while (r := await self._next()).tag != CONTINUATION:
                    if r.tag == tag:
                        self._pending_tag = None
                        raise CommandFailed("IDLE", r)
                    on_response(r)
            with anyio.move_on_after(IDLE_REFRESH):
                while True:
                    r = await self._next()
                    if r.tag == tag:
                        self._pending_tag = None
                        raise CommandFailed("IDLE", r)
                    on_response(r)
            with anyio.fail_after(COMMAND_TIMEOUT):
                await self._write(b"DONE\r\n")
                while (r := await self._next()).tag != tag:
                    on_response(r)
                self._pending_tag = None

    # Session setup ------------------------------------------------------

    async def _refresh_capabilities(self, result: Result) -> None:
        caps: list[str] = []
        for r in result.of("CAPABILITY"):
            caps.extend(str(v).upper() for v in r.values)
        code = result.status.code
        if not caps and code and str(code[0]).upper() == "CAPABILITY":
            caps = [str(v).upper() for v in code[1:]]
        if not caps:
            result = await self._command(("CAPABILITY",), check=True)
            for r in result.of("CAPABILITY"):
                caps.extend(str(v).upper() for v in r.values)
        self.capabilities = frozenset(caps)

    async def login(self, user: str, password: str) -> None:
        async with self._lock:
            with anyio.fail_after(COMMAND_TIMEOUT):
                await self._refresh_capabilities(await self._command(("CAPABILITY",), check=True))
                if "AUTH=PLAIN" in self.capabilities and "SASL-IR" in self.capabilities:
                    token = base64.b64encode(f"\0{user}\0{password}".encode()).decode()
                    result = await self._command(("AUTHENTICATE", "PLAIN", token), check=True)
                else:
                    result = await self._command(
                        ("LOGIN", _astring(user), _astring(password)), check=True
                    )
                await self._refresh_capabilities(result)

    async def enable(self, *wanted: str) -> frozenset[str]:
        offer = [w for w in wanted if w.upper() in self.capabilities]
        if not offer or "ENABLE" not in self.capabilities:
            return self.enabled
        result = await self.command("ENABLE", *offer)
        got = {str(v).upper() for r in result.of("ENABLED") for v in r.values}
        self.enabled = self.enabled | got
        return self.enabled

    async def logout(self) -> None:
        with contextlib.suppress(ImapError, TimeoutError):
            with anyio.move_on_after(5):
                await self.command("LOGOUT", check=False)


def _astring(text: str) -> Arg:
    if "\r" in text or "\n" in text or not text.isascii():
        return Literal(text.encode())
    return quote(text)


def mailbox_arg(name: str) -> Arg:
    return _astring(name)


def _preview(data: bytes) -> str:
    text = data[:200].decode("utf-8", "replace").rstrip("\r\n")
    if text.split(" ", 2)[1:2] in (["LOGIN"], ["AUTHENTICATE"]):
        return text.split(" ", 2)[0] + " <credentials>"
    return text + ("..." if len(data) > 200 else "")


async def _open_stream(endpoint: Endpoint) -> ByteStream:
    context = endpoint.ssl_context or ssl.create_default_context()
    if endpoint.tls is TlsMode.TLS:
        return await anyio.connect_tcp(
            endpoint.host,
            endpoint.port,
            tls=True,
            ssl_context=context,
            tls_standard_compatible=False,
        )
    stream = await anyio.connect_tcp(endpoint.host, endpoint.port)
    if endpoint.tls is TlsMode.STARTTLS:
        buffered = BufferedByteReceiveStream(stream)
        await buffered.receive_until(b"\r\n", MAX_LINE)
        await stream.send(b"s1 STARTTLS\r\n")
        while not (line := await buffered.receive_until(b"\r\n", MAX_LINE)).startswith(b"s1 "):
            pass
        if not line.startswith(b"s1 OK"):
            raise ImapError(f"STARTTLS refused: {line!r}")
        return await TLSStream.wrap(
            stream,
            hostname=endpoint.host,
            ssl_context=context,
            standard_compatible=False,
        )
    return stream


@contextlib.asynccontextmanager
async def connect(endpoint: Endpoint, user: str, password: str) -> AsyncIterator[Connection]:
    """A logged-in connection, closed on exit."""
    with anyio.fail_after(COMMAND_TIMEOUT):
        stream = await _open_stream(endpoint)
    # Raised after the task group closes, so callers see the exception itself
    # and not trio's ExceptionGroup around it.
    failure: Exception | None = None
    yielded = False
    async with stream, anyio.create_task_group() as tg:
        conn = Connection(stream)
        conn.scope = tg.cancel_scope
        buffered = BufferedByteReceiveStream(stream)
        tg.start_soon(conn._reader, buffered)
        try:
            if endpoint.tls is not TlsMode.STARTTLS:
                greeting = await conn._next()
                if greeting.kind == "BYE":
                    raise ConnectionLost(f"server refused: {greeting.text}")
            await conn.login(user, password)
            yielded = True
            yield conn
            await conn.logout()
        except Exception as exc:
            failure = exc
        finally:
            tg.cancel_scope.cancel()
    if failure is not None:
        raise failure
    if not yielded:
        raise ConnectionLost("connection closed before login finished")
