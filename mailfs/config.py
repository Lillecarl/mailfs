"""The TOML config: one table per account.

    [accounts.work]
    user = "me@example.org"
    password_command = "pass show mail/work"
    imap_host = "imap.example.org"
    smtp_host = "smtp.example.org"

Optional per account: `from` (default `user`), `imap_port` (993),
`imap_tls` (tls), `smtp_port` (587), `smtp_tls` (starttls),
`password_env` instead of `password_command`.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import anyio

from .imap import Endpoint, TlsMode
from .smtp import SmtpEndpoint

if TYPE_CHECKING:
    from pathlib import Path

ACCOUNT_NAME: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]*$")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class AccountConfig:
    name: str
    user: str
    address: str
    imap: Endpoint
    smtp: SmtpEndpoint
    password_command: str | None
    password_env: str | None

    async def password(self) -> str:
        if self.password_env:
            value = os.environ.get(self.password_env)
            if not value:
                raise ConfigError(f"{self.name}: ${self.password_env} is empty or unset")
            return value
        if self.password_command:
            result = await anyio.run_process(["sh", "-c", self.password_command])
            value = result.stdout.decode().split("\n", 1)[0]
            if not value:
                raise ConfigError(f"{self.name}: password_command printed nothing")
            return value
        raise ConfigError(f"{self.name}: set password_command or password_env")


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
    user = text("user")
    command = table.get("password_command")
    env = table.get("password_env")
    if not isinstance(command, str | None) or not isinstance(env, str | None):
        raise ConfigError(f"accounts.{name}: password_command and password_env are strings")
    if not command and not env:
        raise ConfigError(f"accounts.{name}: set password_command or password_env")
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
        password_command=command,
        password_env=env,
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
