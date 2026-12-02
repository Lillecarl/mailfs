"""IMAP wire format: response parsing and argument quoting. Pure, no IO.

A raw response is the bytes of one response with its trailing CRLF removed
and every literal kept inline as `{n}\\r\\n<n bytes>`, exactly as it came off
the wire. The reader in `imap.py` assembles that shape.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

STATUS_KINDS: Final = frozenset({"OK", "NO", "BAD", "BYE", "PREAUTH"})
CONTINUATION: Final = "+"

# A response line continues past a literal when it ends with `{n}`; servers
# send `~{n}` for BINARY. `+` only appears client to server, but it is cheap
# to accept.
LITERAL_TAIL: Final = re.compile(rb"~?\{(\d+)\+?\}$")


class Atom(str):
    """An unquoted IMAP atom. `Atom("NIL")` and the string "NIL" differ."""

    __slots__ = ()


type Value = Atom | str | bytes | int | list[Value] | None


@dataclass(frozen=True, slots=True)
class Response:
    tag: str | None
    """None for untagged, `+` for a continuation request."""
    kind: str
    """Upper-cased: OK, NO, FETCH, STATUS, EXISTS, ... or `+`."""
    number: int | None = None
    """The leading number of `* 3 EXISTS` and `* 3 FETCH`."""
    code: list[Value] | None = None
    """The `[...]` response code of a status response, as values."""
    text: str = ""
    values: list[Value] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.kind == "OK"


class ParseError(ValueError):
    pass


class _Cursor:
    __slots__ = ("data", "pos")

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def at_end(self) -> bool:
        return self.pos >= len(self.data)

    def peek(self) -> int | None:
        return self.data[self.pos] if self.pos < len(self.data) else None

    def skip_spaces(self) -> None:
        while self.peek() == 0x20:
            self.pos += 1

    def rest(self) -> bytes:
        out = self.data[self.pos :]
        self.pos = len(self.data)
        return out


_SPECIAL_END = frozenset(b" ()")
_CODE_END = frozenset(b" ()]")


def _parse_atom(c: _Cursor, ends: frozenset[int]) -> Value:
    start = c.pos
    while (ch := c.peek()) is not None and ch not in ends:
        if ch == 0x5B:  # '[' as in BODY[HEADER.FIELDS (A B)]<0>
            close = c.data.find(b"]", c.pos)
            if close < 0:
                raise ParseError(f"unterminated [ at {c.pos}")
            c.pos = close + 1
            continue
        c.pos += 1
    if c.pos == start:
        raise ParseError(f"expected a value at {start}: {c.data[start : start + 20]!r}")
    word = c.data[start : c.pos].decode("utf-8", "surrogateescape")
    if word.upper() == "NIL":
        return None
    if word.isascii() and word.isdigit():
        return int(word)
    return Atom(word)


def _parse_quoted(c: _Cursor) -> str:
    c.pos += 1
    out = bytearray()
    while True:
        ch = c.peek()
        if ch is None:
            raise ParseError("unterminated quoted string")
        c.pos += 1
        if ch == 0x22:
            return out.decode("utf-8", "surrogateescape")
        if ch == 0x5C:
            nxt = c.peek()
            if nxt is None:
                raise ParseError("dangling backslash")
            out.append(nxt)
            c.pos += 1
        else:
            out.append(ch)


def _parse_literal(c: _Cursor) -> bytes:
    if c.peek() == 0x7E:
        c.pos += 1
    end = c.data.find(b"}", c.pos)
    if end < 0:
        raise ParseError("unterminated literal header")
    count = int(c.data[c.pos + 1 : end].rstrip(b"+"))
    if c.data[end + 1 : end + 3] != b"\r\n":
        raise ParseError("literal header not followed by CRLF")
    start = end + 3
    if start + count > len(c.data):
        raise ParseError("literal runs past the response")
    c.pos = start + count
    return c.data[start : c.pos]


def _parse_value(c: _Cursor, ends: frozenset[int] = _SPECIAL_END) -> Value:
    c.skip_spaces()
    ch = c.peek()
    if ch == 0x28:
        c.pos += 1
        items: list[Value] = []
        while True:
            c.skip_spaces()
            if c.peek() == 0x29:
                c.pos += 1
                return items
            if c.at_end():
                raise ParseError("unterminated list")
            items.append(_parse_value(c))
    if ch == 0x22:
        return _parse_quoted(c)
    if ch == 0x7B or (ch == 0x7E and c.data[c.pos + 1 : c.pos + 2] == b"{"):
        return _parse_literal(c)
    return _parse_atom(c, ends)


def parse_values(data: bytes) -> list[Value]:
    c = _Cursor(data)
    out: list[Value] = []
    while True:
        c.skip_spaces()
        if c.at_end():
            return out
        out.append(_parse_value(c))


def _parse_status_tail(c: _Cursor) -> tuple[list[Value] | None, str]:
    c.skip_spaces()
    code: list[Value] | None = None
    if c.peek() == 0x5B:
        c.pos += 1
        code = []
        while True:
            c.skip_spaces()
            if c.peek() == 0x5D:
                c.pos += 1
                break
            if c.at_end():
                raise ParseError("unterminated response code")
            code.append(_parse_value(c, _CODE_END))
    c.skip_spaces()
    return code, c.rest().decode("utf-8", "replace")


def _word(c: _Cursor) -> str:
    c.skip_spaces()
    start = c.pos
    while (ch := c.peek()) is not None and ch != 0x20:
        c.pos += 1
    return c.data[start : c.pos].decode("ascii", "replace")


def parse_response(raw: bytes) -> Response:
    c = _Cursor(raw)
    tag = _word(c)
    if tag == CONTINUATION:
        c.skip_spaces()
        return Response(
            tag=CONTINUATION,
            kind=CONTINUATION,
            text=c.rest().decode("utf-8", "replace"),
        )
    first = _word(c)
    if tag != "*":
        kind = first.upper()
        code, text = _parse_status_tail(c)
        return Response(tag=tag, kind=kind, code=code, text=text)
    number: int | None = None
    if first.isdigit():
        number = int(first)
        first = _word(c)
    kind = first.upper()
    if kind in STATUS_KINDS:
        code, text = _parse_status_tail(c)
        return Response(tag=None, kind=kind, number=number, code=code, text=text)
    return Response(tag=None, kind=kind, number=number, values=parse_values(c.rest()))


def pairs(items: Value) -> dict[str, Value]:
    """`(KEY value KEY value)` as a dict with upper-cased keys."""
    if not isinstance(items, list) or len(items) % 2:
        raise ParseError(f"not a key/value list: {items!r}")
    return {str(items[i]).upper(): items[i + 1] for i in range(0, len(items), 2)}


def as_text(value: Value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, list):
        raise ParseError(f"expected a string, got a list: {value!r}")
    return str(value)


def as_int(value: Value) -> int:
    if isinstance(value, int):
        return value
    raise ParseError(f"expected a number, got {value!r}")


def parse_seqset(text: str) -> set[int]:
    """`1:3,7` as {1, 2, 3, 7}. `*` has no meaning without a mailbox."""
    out: set[int] = set()
    for part in text.split(","):
        lo, _, hi = part.partition(":")
        a = int(lo)
        b = int(hi) if hi else a
        out.update(range(min(a, b), max(a, b) + 1))
    return out


def format_seqset(numbers: set[int] | list[int]) -> str:
    """The shortest range form of a set of numbers."""
    ordered = sorted(set(numbers))
    if not ordered:
        raise ValueError("an empty sequence set has no IMAP form")
    parts: list[str] = []
    start = prev = ordered[0]
    for n in ordered[1:]:
        if n == prev + 1:
            prev = n
            continue
        parts.append(f"{start}:{prev}" if prev != start else str(start))
        start = prev = n
    parts.append(f"{start}:{prev}" if prev != start else str(start))
    return ",".join(parts)


def quote(text: str) -> str:
    """A quoted string. Callers send text with CR or LF as a literal instead."""
    if "\r" in text or "\n" in text:
        raise ValueError("CR and LF cannot be quoted; send a literal")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
