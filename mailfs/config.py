"""The TOML config: one table per account.

    [accounts.work]
    user = "me@example.org"
    password_file = "/run/secrets/mail-work"
    imap_host = "imap.example.org"
    smtp_host = "smtp.example.org"

Exactly one password source per account: `password_file` (first line of a
file, as sops-nix and agenix write them), `password_command` (first line of
its output) or `password_env` (an environment variable).

Optional per account: `from` (default `user`), `imap_port` (993),
`imap_tls` (tls), `smtp_port` (587), `smtp_tls` (starttls).
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

import anyio

from .imap import Endpoint, TlsMode
from .smtp import SmtpEndpoint

if TYPE_CHECKING:
    from pathlib import Path

ACCOUNT_NAME: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]*$")


class ConfigError(ValueError):
    pass


class PasswordSource(StrEnum):
    FILE = "password_file"
    COMMAND = "password_command"
    ENV = "password_env"


def _first_line(text: str) -> str:
    return text.split("\n", 1)[0].rstrip("\r")


@dataclass(frozen=True, slots=True)
class AccountConfig:
    name: str
    user: str
    address: str
    imap: Endpoint
    smtp: SmtpEndpoint
    password_source: PasswordSource
    password_ref: str
    """The path, command or variable name, depending on `password_source`."""

    async def password(self) -> str:
        match self.password_source:
            case PasswordSource.FILE:
                value = _first_line(await anyio.Path(self.password_ref).read_text())
            case PasswordSource.COMMAND:
                result = await anyio.run_process(["sh", "-c", self.password_ref])
                value = _first_line(result.stdout.decode())
            case PasswordSource.ENV:
                value = os.environ.get(self.password_ref, "")
        if not value:
            raise ConfigError(f"{self.name}: {self.password_source} gave an empty password")
        return value


def _account(name: str, table: dict[str, object]) -> AccountConfig:
    def text(key: str, default: str | None = None) -> str:
        value = table.get(key, default)
        if not isinstance(value, str) or not value:
            raise ConfigError(f"accounts.{name}.{key}: a non-empty string is required")
        return value

    def number(key: str, default: int) -> int:
        value = table.get(key, default)
        if not isinstance(value, int):
            raise ConfigError(f"accounts.{name}.{key}: must be an integer")
        return value

    def tls(key: str, default: TlsMode) -> TlsMode:
        try:
            return TlsMode(text(key, default.value))
        except ValueError as exc:
            raise ConfigError(
                f"accounts.{name}.{key}: one of {[m.value for m in TlsMode]}"
            ) from exc

    if not ACCOUNT_NAME.match(name):
        raise ConfigError(f"account name {name!r} is not usable as a directory name")
    sources = [s for s in PasswordSource if s.value in table]
    if len(sources) != 1:
        raise ConfigError(
            f"accounts.{name}: set exactly one of {', '.join(s.value for s in PasswordSource)}"
        )
    source = sources[0]
    user = text("user")
    return AccountConfig(
        name=name,
        user=user,
        address=text("from", user),
        imap=Endpoint(text("imap_host"), number("imap_port", 993), tls("imap_tls", TlsMode.TLS)),
        smtp=SmtpEndpoint(
            text("smtp_host"),
            number("smtp_port", 587),
            tls("smtp_tls", TlsMode.STARTTLS),
        ),
        password_source=source,
        password_ref=text(source.value),
    )


def parse(doc: dict[str, object]) -> list[AccountConfig]:
    accounts = doc.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        raise ConfigError("no [accounts.<name>] tables")
    out: list[AccountConfig] = []
    for name, table in accounts.items():
        if not isinstance(table, dict):
            raise ConfigError(f"accounts.{name} must be a table")
        out.append(_account(str(name), table))
    return out


def load(path: Path) -> list[AccountConfig]:
    with path.open("rb") as f:
        return parse(tomllib.load(f))
