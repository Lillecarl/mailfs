from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from mailfs.config import ConfigError, parse
from mailfs.imap import TlsMode
from mailfs.secrets import (
    CredentialSecret,
    FileSecret,
    SecretServiceSecret,
)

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
    assert cfg.sieve is None


def test_sieve() -> None:
    (cfg,) = parse(_one(password_env="P", sieve=True))
    assert cfg.sieve is not None
    assert (cfg.sieve.host, cfg.sieve.port, cfg.sieve.tls) == (
        "imap.x.org",
        4190,
        TlsMode.STARTTLS,
    )
    (cfg,) = parse(_one(password_env="P", sieve=True, sieve_host="s.x.org", sieve_tls="tls"))
    assert cfg.sieve is not None
    assert (cfg.sieve.host, cfg.sieve.tls) == ("s.x.org", TlsMode.TLS)
    with pytest.raises(ConfigError, match="true or false"):
        parse(_one(password_env="P", sieve="yes"))


async def test_password_file_first_line(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("hunter2\r\nignored\n")
    (cfg,) = parse(_one(password_file=str(secret)))
    assert cfg.secret == FileSecret(str(secret))
    assert await cfg.password() == "hunter2"


async def test_password_command() -> None:
    (cfg,) = parse(_one(password_command="printf 's3cret\\nmore'"))
    assert await cfg.password() == "s3cret"


async def test_failing_command_is_a_config_error() -> None:
    (cfg,) = parse(_one(password_command="exit 3"))
    with pytest.raises(ConfigError, match="exited 3"):
        await cfg.password()


async def test_systemd_credential(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "work").write_text("from-systemd\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    (cfg,) = parse(_one(password_credential="work"))
    assert cfg.secret == CredentialSecret("work")
    assert await cfg.password() == "from-systemd"


async def test_credential_outside_systemd(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    (cfg,) = parse(_one(password_credential="work"))
    with pytest.raises(ConfigError, match="LoadCredential"):
        await cfg.password()


def test_credential_name_is_not_a_path() -> None:
    with pytest.raises(ConfigError, match="not a path"):
        parse(_one(password_credential="../etc/shadow"))


def test_secret_service_attributes() -> None:
    (cfg,) = parse(_one(password_secret_service={"service": "mailfs", "account": "work"}))
    assert cfg.secret == SecretServiceSecret((("account", "work"), ("service", "mailfs")))


def test_secret_service_needs_string_attributes() -> None:
    with pytest.raises(ConfigError, match="table of string attributes"):
        parse(_one(password_secret_service="mailfs"))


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
