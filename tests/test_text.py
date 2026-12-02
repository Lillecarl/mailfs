from __future__ import annotations

from email.message import EmailMessage

from mailfs.text import extract, html_to_text


def _message(**parts: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Ann Åberg <ann@example.org>"
    msg["To"] = "bob@example.org"
    msg["Cc"] = "Carol <carol@example.org>"
    msg["Subject"] = "Räksmörgås på fredag"
    if "plain" in parts:
        msg.set_content(parts["plain"])
    if "html" in parts:
        if "plain" in parts:
            msg.add_alternative(parts["html"], subtype="html")
        else:
            msg.set_content(parts["html"], subtype="html")
    return msg.as_bytes()


def test_plain_wins_over_html() -> None:
    out = extract(_message(plain="the plain words", html="<p>the html words</p>"))
    assert out.subject == "Räksmörgås på fredag"
    assert "Ann Åberg" in out.sender
    assert "bob@example.org" in out.recipients
    assert "Carol" in out.recipients
    assert "the plain words" in out.body
    assert "html words" not in out.body


def test_html_only_becomes_text() -> None:
    out = extract(
        _message(
            html="<html><head><style>p{}</style></head><body><p>Hello&nbsp;<b>world</b></p></body></html>"
        )
    )
    # &nbsp; becomes an ordinary space: whitespace is normalised for search.
    assert out.body.strip() == "Hello world"


def test_html_to_text_skips_scripts_and_breaks_blocks() -> None:
    text = html_to_text("<div>one</div><script>var x = 1</script><p>two  three</p>")
    assert text.split("\n") == ["one", "two three"]


def test_attachment_names_are_searchable() -> None:
    msg = EmailMessage()
    msg["Subject"] = "report"
    msg.set_content("see attached")
    msg.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="q3-budget.pdf")
    assert "q3-budget.pdf" in extract(msg.as_bytes()).body


def test_broken_charset_still_indexes() -> None:
    raw = b"Subject: x\r\nContent-Type: text/plain; charset=nonsense-9\r\n\r\nplain ascii body\r\n"
    assert "plain ascii body" in extract(raw).body
