from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream

from mailfs.imap import CommandFailed, Endpoint, TlsMode, connect

if TYPE_CHECKING:
    from collections.abc import Callable

    from anyio.abc import SocketStream

CAPS = b"IMAP4rev1 IDLE LITERAL+ ENABLE QRESYNC"


class FakeImap:
    """Answers just enough to log in; `during_idle` decides what IDLE gets."""

    def __init__(self, during_idle: bytes | None, *, refuse_login: bool = False) -> None:
        self.during_idle = during_idle
        self.refuse_login = refuse_login
        self.lines: list[str] = []

    async def handle(self, client: SocketStream) -> None:
        reader = BufferedByteReceiveStream(client)
        await client.send(b"* OK fake ready\r\n")
        while True:
            line = (await reader.receive_until(b"\r\n", 65536)).decode()
            self.lines.append(line)
            tag, verb = line.split(" ")[:2]
            verb = verb.upper()
            if verb == "CAPABILITY":
                await client.send(
                    b"* CAPABILITY " + CAPS + b"\r\n" + tag.encode() + b" OK done\r\n"
                )
            elif verb == "LOGIN":
                status = b"NO [AUTHENTICATIONFAILED] nope" if self.refuse_login else b"OK in"
                await client.send(tag.encode() + b" " + status + b"\r\n")
            elif verb == "IDLE":
                await client.send(b"+ idling\r\n")
                if self.during_idle is None:
                    await client.aclose()
                    return
                await client.send(self.during_idle)
                await anyio.sleep_forever()
            else:
                await client.send(tag.encode() + b" OK done\r\n")


async def _with_server(fake: FakeImap, body: Callable[[Endpoint], object]) -> None:
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    port = listener.extra(anyio.abc.SocketAttribute.local_port)
    failure: BaseException | None = None
    async with listener, anyio.create_task_group() as tg:
        tg.start_soon(listener.serve, fake.handle)
        try:
            with anyio.fail_after(5):
                await body(Endpoint("127.0.0.1", port, TlsMode.PLAIN))  # type: ignore[misc]
        except Exception as exc:  # re-raised outside the group, unwrapped
            failure = exc
        tg.cancel_scope.cancel()
    if failure is not None:
        raise failure


@pytest.mark.parametrize(
    "during_idle",
    [None, b"* 1 FETCH (UID\r\n"],
    ids=["hang-up", "garbage"],
)
async def test_idle_failure_ends_the_connect_block_cleanly(during_idle: bytes | None) -> None:
    # The connection's own scope is cancelled: the block ends with no
    # exception at all, and in particular no ExceptionGroup.
    after_idle = False

    async def body(ep: Endpoint) -> None:
        nonlocal after_idle
        async with connect(ep, "u", "p") as conn:
            await conn.idle(lambda r: None)
            after_idle = True

    await _with_server(FakeImap(during_idle), body)
    assert not after_idle


async def test_refused_login_raises_plain_command_failed() -> None:
    async def body(ep: Endpoint) -> None:
        async with connect(ep, "u", "p"):
            pass

    with pytest.raises(CommandFailed, match="AUTHENTICATIONFAILED") as info:
        await _with_server(FakeImap(None, refuse_login=True), body)
    assert '"p"' not in str(info.value)
