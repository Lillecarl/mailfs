from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from mailfs.config import ConfigError, PasswordSource, parse
from mailfs.imap import TlsMode

if TYPE_CHECKING:
    from pathlib import Path

BASE = {"user": "me@x.org", "imap_host": "imap.x.org", "smtp_host": "smtp.x.org"}


def _one(**extra: object) -> dict[str, object]:
    return {"accounts": {"work": {**BASE, **extra}}}


def test_defaults() -> None:
    (cfg,) = parse(_one(password_env="P"))
    assert cfg.address == "me@x.org"
    assert (cfg.imap.port, cfg.imap.tls) == (993, TlsMode.TLS)
    assert (cfg.smtp.port, cfg.smtp.tls) == (587, TlsMode.STARTTLS)


async def test_password_file_first_line(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("hunter2\r\nignored\n")
    (cfg,) = parse(_one(password_file=str(secret)))
    assert cfg.password_source is PasswordSource.FILE
    assert await cfg.password() == "hunter2"


async def test_password_command() -> None:
    (cfg,) = parse(_one(password_command="printf 's3cret\\nmore'"))
    assert await cfg.password() == "s3cret"


async def test_empty_password_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAILFS_TEST_EMPTY", raising=False)
    (cfg,) = parse(_one(password_env="MAILFS_TEST_EMPTY"))
    with pytest.raises(ConfigError, match="empty"):
        await cfg.password()


@pytest.mark.parametrize(
    "extra",
    [{}, {"password_env": "P", "password_file": "/x"}],
    ids=["none", "two"],
)
def test_exactly_one_password_source(extra: dict[str, object]) -> None:
    with pytest.raises(ConfigError, match="exactly one"):
        parse(_one(**extra))


def test_bad_account_name() -> None:
    with pytest.raises(ConfigError, match="directory name"):
        parse({"accounts": {"../x": {**BASE, "password_env": "P"}}})
