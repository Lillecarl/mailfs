"""The TOML config: one table per account.

    [accounts.work]
    user = "me@example.org"
    password_credential = "work"
    imap_host = "imap.example.org"
    smtp_host = "smtp.example.org"

Exactly one password backend per account; `secrets.py` lists them.

Optional per account: `from` (default `user`), `imap_port` (993),
`imap_tls` (tls), `smtp_port` (587), `smtp_tls` (starttls), `cache`
(full | metadata | off, default full) and one `cache_key_*` backend, the
same kinds as `password_*`. Without one, a random key file is generated
beside the cache.

`sieve = true` shows the account's Sieve scripts under `.sieve/`, managed
over ManageSieve: `sieve_host` (default `imap_host`), `sieve_port` (4190),
`sieve_tls` (starttls).
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from .cache import CacheMode
from .imap import Endpoint, TlsMode
from .managesieve import SieveEndpoint
from .secrets import Secret, SecretError, SecretUse, parse_secret, read_secret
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
    secret: Secret
    cache: CacheMode = CacheMode.FULL
    cache_key: Secret | None = None
    sieve: SieveEndpoint | None = None
    """None: no `.sieve/` directory."""

    async def password(self) -> str:
        try:
            return await read_secret(self.secret)
        except SecretError as exc:
            raise ConfigError(f"{self.name}: {exc}") from exc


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
    where = f"accounts.{name}"
    try:
        secret = parse_secret(where, table, SecretUse.PASSWORD)
        cache_key = parse_secret(where, table, SecretUse.CACHE_KEY)
    except SecretError as exc:
        raise ConfigError(str(exc)) from exc
    if secret is None:
        raise ConfigError(f"{where}: set exactly one password_* backend")
    try:
        cache = CacheMode(text("cache", CacheMode.FULL.value))
    except ValueError as exc:
        raise ConfigError(f"{where}.cache: one of {[m.value for m in CacheMode]}") from exc
    user = text("user")
    enabled = table.get("sieve", False)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{where}.sieve: must be true or false")
    sieve = (
        SieveEndpoint(
            text("sieve_host", text("imap_host")),
            number("sieve_port", 4190),
            tls("sieve_tls", TlsMode.STARTTLS),
        )
        if enabled
        else None
    )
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
        secret=secret,
        cache=cache,
        cache_key=cache_key,
        sieve=sieve,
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
