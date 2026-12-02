from __future__ import annotations

import base64
import ssl
from typing import TYPE_CHECKING

import anyio
import anyio.abc
import pytest
import trustme
from anyio.streams.buffered import BufferedByteReceiveStream
from anyio.streams.tls import TLSStream

from mailfs.imap import TlsMode
from mailfs.managesieve import (
    Code,
    Script,
    SieveEndpoint,
    SieveError,
    literal,
    quote,
    session,
    tokens,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from anyio.abc import ByteStream, SocketStream

    from mailfs.managesieve import Session


def test_tokens() -> None:
    assert tokens(b'"SIEVE" "fileinto \\"x\\" regex"') == (["SIEVE", 'fileinto "x" regex'], None)
    assert tokens(b'NO (QUOTA/MAXSIZE) "too big"') == (["NO", "(QUOTA/MAXSIZE)", "too big"], None)
    assert tokens(b'"spam" ACTIVE') == (["spam", "ACTIVE"], None)
    assert tokens(b"{12}") == ([], 12)
    assert tokens(b"NO {5+}") == (["NO"], 5)
    with pytest.raises(SieveError):
        tokens(b'"open')


def test_quote_and_literal() -> None:
    assert quote('a "b" \\c') == '"a \\"b\\" \\\\c"'
    assert literal(b"abc") == b"{3+}\r\nabc"
    with pytest.raises(ValueError, match="not allowed"):
        quote("a\nb")


class FakeSieve:
    def __init__(self, server_ctx: ssl.SSLContext | None) -> None:
        self.server_ctx = server_ctx
        self.scripts: dict[str, bytes] = {"old": b"keep;\n"}
        self.active = "old"
        self.commands: list[str] = []

    async def handle(self, client: SocketStream) -> None:
        stream: ByteStream = client
        reader = BufferedByteReceiveStream(stream)

        async def say(text: str | bytes) -> None:
            await stream.send((text.encode() if isinstance(text, str) else text) + b"\r\n")

        async def capabilities(tls: bool) -> None:
            await say('"IMPLEMENTATION" "fake"')
            await say('"SIEVE" "fileinto regex"')
            if self.server_ctx and not tls:
                await say('"STARTTLS"')
            await say('"SASL" "PLAIN"' if tls or not self.server_ctx else '"SASL" ""')
            await say("OK")

        async def args() -> list[str | bytes]:
            line = await reader.receive_until(b"\r\n", 65536)
            parts, size = tokens(line)
            if size is not None:
                parts.append(await reader.receive_exactly(size))
                await reader.receive_until(b"\r\n", 16)
            return parts

        await capabilities(tls=False)
        while True:
            parts = await args()
            verb = str(parts[0]).upper()
            self.commands.append(verb)
            match verb:
                case "STARTTLS":
                    await say("OK")
                    assert self.server_ctx is not None
                    stream = await TLSStream.wrap(
                        stream,
                        server_side=True,
                        ssl_context=self.server_ctx,
                        standard_compatible=False,
                    )
                    reader = BufferedByteReceiveStream(stream)
                    await capabilities(tls=True)
                case "AUTHENTICATE":
                    ok = base64.b64decode(str(parts[2])) == b"\0u\0p"
                    await say("OK" if ok else 'NO "auth"')
                case "LISTSCRIPTS":
                    for name in self.scripts:
                        await say(f'"{name}"' + (" ACTIVE" if name == self.active else ""))
                    await say("OK")
                case "GETSCRIPT":
                    data = self.scripts.get(str(parts[1]))
                    if data is None:
                        await say('NO (NONEXISTENT) "no script"')
                    else:
                        await say(b"{%d}\r\n" % len(data) + data)
                        await say("OK")
                case "CHECKSCRIPT" | "PUTSCRIPT":
                    data = parts[-1]
                    assert isinstance(data, bytes)
                    if b"bad" in data:
                        await say('NO "line 1: error: unknown command"')
                    else:
                        if verb == "PUTSCRIPT":
                            self.scripts[str(parts[1])] = data
                        warn = b"vacation" in data
                        await say('OK (WARNINGS) "line 2: odd"' if warn else "OK")
                case "DELETESCRIPT":
                    name = str(parts[1])
                    if name == self.active:
                        await say('NO (ACTIVE) "active"')
                    else:
                        self.scripts.pop(name, None)
                        await say("OK")
                case "RENAMESCRIPT":
                    old, new = str(parts[1]), str(parts[2])
                    self.scripts[new] = self.scripts.pop(old)
                    self.active = new if self.active == old else self.active
                    await say("OK")
                case "SETACTIVE":
                    self.active = str(parts[1])
                    await say("OK")
                case "LOGOUT":
                    await say('OK "bye"')
                    await stream.aclose()
                    return
                case _:
                    await say('NO "unknown"')


async def _run(
    fake: FakeSieve,
    tls: TlsMode,
    client_ctx: ssl.SSLContext | None,
    work: Callable[[Session], Awaitable[None]],
) -> None:
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    port = listener.extra(anyio.abc.SocketAttribute.local_port)
    failure: Exception | None = None
    async with listener, anyio.create_task_group() as tg:
        tg.start_soon(listener.serve, fake.handle)
        try:
            async with session(SieveEndpoint("127.0.0.1", port, tls, client_ctx), "u", "p") as s:
                await work(s)
        except Exception as exc:  # re-raised outside the group, unwrapped
            failure = exc
        tg.cancel_scope.cancel()
    if failure is not None:
        raise failure


def _tls() -> tuple[ssl.SSLContext, ssl.SSLContext]:
    ca = trustme.CA()
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    return server_ctx, client_ctx


async def test_starttls_and_every_operation() -> None:
    server_ctx, client_ctx = _tls()
    fake = FakeSieve(server_ctx)

    async def work(s: Session) -> None:
        assert s.capabilities["SASL"] == "PLAIN"
        assert await s.list_scripts() == [Script("old", active=True)]
        assert await s.get_script("old") == b"keep;\n"
        assert await s.check_script(b"keep;\n") == ""
        warnings = await s.put_script("new", b'require "vacation";\nvacation "x";\n')
        assert warnings == "line 2: odd"
        await s.set_active("new")
        await s.delete_script("old")
        await s.rename_script("new", "spam")
        assert await s.list_scripts() == [Script("spam", active=True)]

    await _run(fake, TlsMode.STARTTLS, client_ctx, work)
    assert fake.commands[:2] == ["STARTTLS", "AUTHENTICATE"]
    assert fake.commands[-1] == "LOGOUT"


async def test_refusals_carry_their_code() -> None:
    fake = FakeSieve(None)

    async def work(s: Session) -> None:
        with pytest.raises(SieveError, match="unknown command") as bad:
            await s.check_script(b"bad;\n")
        assert bad.value.code == ""
        with pytest.raises(SieveError) as active:
            await s.delete_script("old")
        assert active.value.code == Code.ACTIVE
        with pytest.raises(SieveError) as missing:
            await s.get_script("nope")
        assert missing.value.code == Code.NONEXISTENT

    await _run(fake, TlsMode.PLAIN, None, work)


async def test_wrong_password_raises() -> None:
    fake = FakeSieve(None)
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    port = listener.extra(anyio.abc.SocketAttribute.local_port)
    failure: Exception | None = None
    async with listener, anyio.create_task_group() as tg:
        tg.start_soon(listener.serve, fake.handle)
        try:
            async with session(SieveEndpoint("127.0.0.1", port, TlsMode.PLAIN), "u", "x"):
                pass
        except Exception as exc:  # re-raised outside the group, unwrapped
            failure = exc
        tg.cancel_scope.cancel()
    assert isinstance(failure, SieveError)
    token = base64.b64encode(b"\0u\0x").decode()
    assert token not in str(failure)
