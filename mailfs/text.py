"""What a message says, as plain text for the search index. Pure.

Header fields are decoded; the body is the text/plain part, or the text of
the HTML part when that is all there is. #4 will present parts as files; this
only extracts enough to search.
"""

from __future__ import annotations

import email.policy
from dataclasses import dataclass
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser
from typing import Final, cast

BODY_LIMIT: Final = 1 << 20
"""Characters of body indexed per message; a giant body still finds its head."""

_SKIP_TAGS: Final = frozenset({"script", "style", "head", "title"})
_BLOCK_TAGS: Final = frozenset({"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "td"})


@dataclass(frozen=True, slots=True)
class IndexedText:
    subject: str
    sender: str
    recipients: str
    body: str


class _HtmlText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skipping += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skipping:
            self._skipping -= 1

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _HtmlText()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


def _part_text(part: EmailMessage) -> str:
    try:
        content = part.get_content()
    except LookupError, ValueError, AssertionError:
        # An unknown charset or a broken transfer encoding: index what decodes.
        payload = part.get_payload(decode=True)
        content = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else ""
    return content if isinstance(content, str) else ""


def _header(msg: EmailMessage, *names: str) -> str:
    values: list[str] = []
    for name in names:
        try:
            values += [str(v) for v in msg.get_all(name, [])]
        except ValueError, IndexError:
            # A malformed address header; the raw form still says something.
            raw = msg.get(name)
            if raw is not None:
                values.append(str(raw))
    return ", ".join(values)


def extract(raw: bytes) -> IndexedText:
    msg = cast("EmailMessage", BytesParser(policy=email.policy.default).parsebytes(raw))
    body_part = msg.get_body(preferencelist=("plain", "html"))
    body = ""
    if body_part is not None:
        body = _part_text(cast("EmailMessage", body_part))
        if body_part.get_content_type() == "text/html":
            body = html_to_text(body)
    attachments = [p.get_filename() for p in msg.iter_attachments() if p.get_filename()]
    if attachments:
        body += "\n" + "\n".join(str(name) for name in attachments)
    return IndexedText(
        subject=_header(msg, "Subject"),
        sender=_header(msg, "From", "Sender", "Reply-To"),
        recipients=_header(msg, "To", "Cc", "Bcc"),
        body=body[:BODY_LIMIT],
    )
