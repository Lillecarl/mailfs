from __future__ import annotations

import base64
import ssl
from typing import TYPE_CHECKING

import anyio
import pytest
import trustme
from anyio.streams.buffered import BufferedByteReceiveStream
from anyio.streams.tls import TLSStream

from mailfs.imap import TlsMode
from mailfs.smtp import SmtpEndpoint, SmtpError, dot_stuff, send_message

if TYPE_CHECKING:
    from anyio.abc import ByteStream, SocketStream


def test_dot_stuff() -> None:
    assert dot_stuff(b"a\n.b\r\n..c") == b"a\r\n..b\r\n...c\r\n.\r\n"


class FakeSmtp:
    def __init__(
        self,
        server_ctx: ssl.SSLContext | None,
        *,
        refuse_rcpt: bool = False,
        hang_up_after_accept: bool = False,
        hang_up_on_quit: bool = False,
    ) -> None:
        self.server_ctx = server_ctx
        self.refuse_rcpt = refuse_rcpt
        self.hang_up_after_accept = hang_up_after_accept
        self.hang_up_on_quit = hang_up_on_quit
        self.commands: list[str] = []
        self.data = b""

    async def handle(self, client: SocketStream) -> None:
        stream: ByteStream = client
        reader = BufferedByteReceiveStream(stream)

        async def say(line: str) -> None:
            await stream.send(line.encode() + b"\r\n")

        await say("220 fake")
        tls_done = False
        while True:
            line = (await reader.receive_until(b"\r\n", 65536)).decode()
            self.commands.append(line)
            verb = line.split(" ")[0].upper()
            if verb == "EHLO":
                tls = "250-STARTTLS\r\n" if self.server_ctx and not tls_done else ""
                await stream.send(f"250-fake\r\n{tls}250 AUTH PLAIN\r\n".encode())
            elif verb == "STARTTLS":
                await say("220 go")
                assert self.server_ctx is not None
                stream = await TLSStream.wrap(
                    stream,
                    server_side=True,
                    ssl_context=self.server_ctx,
                    standard_compatible=False,
                )
                reader = BufferedByteReceiveStream(stream)
                tls_done = True
            elif verb == "AUTH":
                ok = base64.b64decode(line.split(" ")[2]) == b"\0u\0p"
                await say("235 ok" if ok else "535 no")
            elif verb == "RCPT" and self.refuse_rcpt:
                await say("550 no such user")
            elif verb == "DATA":
                await say("354 go")
                self.data = await reader.receive_until(b"\r\n.\r\n", 1 << 20)
                await say("250 queued")
                if self.hang_up_after_accept:
                    await stream.aclose()
                    return
            elif verb == "QUIT":
                if not self.hang_up_on_quit:
                    await say("221 bye")
                await stream.aclose()
                return
            else:
                await say("250 ok")


async def _run(fake: FakeSmtp, endpoint_tls: TlsMode, client_ctx: ssl.SSLContext | None) -> None:
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    port = listener.extra(anyio.abc.SocketAttribute.local_port)
    failure: Exception | None = None
    async with listener, anyio.create_task_group() as tg:
        tg.start_soon(listener.serve, fake.handle)
        try:
            await send_message(
                SmtpEndpoint("127.0.0.1", port, endpoint_tls, client_ctx),
                "u",
                "p",
                "me@x.org",
                ["a@x.org", "b@x.org"],
                b"Subject: s\r\n\r\n.dot\r\nline\r\n",
            )
        except Exception as exc:  # re-raised outside the group, unwrapped
            failure = exc
        tg.cancel_scope.cancel()
    if failure is not None:
        raise failure


async def test_starttls_submission() -> None:
    ca = trustme.CA()
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    fake = FakeSmtp(server_ctx)
    await _run(fake, TlsMode.STARTTLS, client_ctx)
    verbs = [c.split(" ")[0] for c in fake.commands]
    assert verbs == [
        "EHLO",
        "STARTTLS",
        "EHLO",
        "AUTH",
        "MAIL",
        "RCPT",
        "RCPT",
        "DATA",
        "QUIT",
    ]
    # receive_until drops the CRLF.CRLF terminator itself.
    assert fake.data == b"Subject: s\r\n\r\n..dot\r\nline"


async def test_refused_recipient_raises() -> None:
    fake = FakeSmtp(None, refuse_rcpt=True)
    with pytest.raises(SmtpError, match="550"):
        await _run(fake, TlsMode.PLAIN, None)


@pytest.mark.parametrize("on_quit", [False, True], ids=["after-250", "on-quit"])
async def test_hang_up_after_accept_is_success(on_quit: bool) -> None:
    # The mail is out; reporting failure here would make the caller resend it.
    # after-250 races QUIT's send against its reply; on-quit always fails the
    # reply read (IncompleteRead).
    ca = trustme.CA()
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    fake = FakeSmtp(server_ctx, hang_up_after_accept=not on_quit, hang_up_on_quit=on_quit)
    await _run(fake, TlsMode.STARTTLS, client_ctx)
    assert fake.data
