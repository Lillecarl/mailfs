"""Where an account's password comes from. One backend per account.

    password_file           first line of a file (sops-nix, agenix)
    password_command        first line of a command's output (pass, rbw)
    password_env            an environment variable
    password_credential     a systemd credential: $CREDENTIALS_DIRECTORY/<name>
    password_secret_service a Secret Service item (KeePassXC, GNOME Keyring),
                            found by its attributes

Isolation is not the backend's job. A secret mailfs can read, every process
with mailfs's uid can read too. The NixOS module runs mailfs under its own uid
and hands it a credential, which is what keeps the password from the user's
other processes.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from enum import StrEnum

import anyio
import secretstorage
import secretstorage.exceptions


class SecretError(ValueError):
    pass


class SecretKind(StrEnum):
    """The backend half of a config key: `password_file`, `cache_key_file`, ..."""

    FILE = "file"
    COMMAND = "command"
    ENV = "env"
    CREDENTIAL = "credential"
    SECRET_SERVICE = "secret_service"


class SecretUse(StrEnum):
    """The secret half of a config key."""

    PASSWORD = "password"
    CACHE_KEY = "cache_key"


@dataclass(frozen=True, slots=True)
class FileSecret:
    path: str


@dataclass(frozen=True, slots=True)
class CommandSecret:
    command: str


@dataclass(frozen=True, slots=True)
class EnvSecret:
    variable: str


@dataclass(frozen=True, slots=True)
class CredentialSecret:
    name: str


@dataclass(frozen=True, slots=True)
class SecretServiceSecret:
    attributes: tuple[tuple[str, str], ...]


type Secret = FileSecret | CommandSecret | EnvSecret | CredentialSecret | SecretServiceSecret


def _first_line(text: str) -> str:
    return text.split("\n", 1)[0].rstrip("\r")


def parse_secret(
    where: str, table: dict[str, object], use: SecretUse = SecretUse.PASSWORD
) -> Secret | None:
    """The backend a config table names for `use`; None when it names none.

    More than one is an error. Whether none is an error is the caller's call.
    """
    keys = {f"{use}_{k}": k for k in SecretKind}
    present = [key for key in keys if key in table]
    if len(present) > 1:
        raise SecretError(f"{where}: set exactly one of {', '.join(keys)}")
    if not present:
        return None
    key = present[0]
    value = table[key]
    match keys[key], value:
        case SecretKind.SECRET_SERVICE, dict() if value and all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()
        ):
            return SecretServiceSecret(tuple(sorted(value.items())))
        case SecretKind.SECRET_SERVICE, _:
            raise SecretError(f"{where}.{key}: a table of string attributes is required")
        case _, str() if not value:
            raise SecretError(f"{where}.{key}: a non-empty string is required")
        case SecretKind.FILE, str():
            return FileSecret(value)
        case SecretKind.COMMAND, str():
            return CommandSecret(value)
        case SecretKind.ENV, str():
            return EnvSecret(value)
        case SecretKind.CREDENTIAL, str() if "/" in value or value in (".", ".."):
            raise SecretError(f"{where}.{key}: a credential name, not a path")
        case SecretKind.CREDENTIAL, str():
            return CredentialSecret(value)
        case _:
            raise SecretError(f"{where}.{key}: a non-empty string is required")


def _secret_service_lookup(attributes: dict[str, str]) -> str:
    connection = secretstorage.dbus_init()
    try:
        for item in secretstorage.search_items(connection, attributes):
            if item.is_locked():
                # Asks the user through the keyring's own prompt.
                item.unlock()
            return _first_line(item.get_secret().decode())
    finally:
        connection.close()
    raise SecretError(f"no Secret Service item has the attributes {attributes}")


async def read_secret(secret: Secret) -> str:
    try:
        match secret:
            case FileSecret(path=path):
                value = _first_line(await anyio.Path(path).read_text())
            case CommandSecret(command=command):
                result = await anyio.run_process(["sh", "-c", command])
                value = _first_line(result.stdout.decode())
            case EnvSecret(variable=variable):
                value = os.environ.get(variable, "")
            case CredentialSecret(name=name):
                directory = os.environ.get("CREDENTIALS_DIRECTORY")
                if not directory:
                    raise SecretError(
                        f"credential {name!r}: $CREDENTIALS_DIRECTORY is unset; "
                        "systemd sets it for a unit with LoadCredential="
                    )
                value = _first_line(await (anyio.Path(directory) / name).read_text())
            case SecretServiceSecret(attributes=attributes):
                value = await anyio.to_thread.run_sync(_secret_service_lookup, dict(attributes))
    except subprocess.CalledProcessError as exc:
        raise SecretError(f"password command exited {exc.returncode}") from exc
    except OSError as exc:
        raise SecretError(str(exc)) from exc
    except secretstorage.exceptions.SecretStorageException as exc:
        raise SecretError(f"Secret Service: {exc}") from exc
    if not value:
        raise SecretError("the password is empty")
    return value
