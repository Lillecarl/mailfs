"""Dry-run Sieve scripts on stored mail with Pigeonhole's sieve-test.

The engine is Dovecot's, not the server's: it agrees on the standard and
the extensions both implement, and differs where an implementation does.
Stored mail carries no envelope; the envelope sender is taken from From
and the recipient is the account's address.

sieve-test reads a Dovecot config, and Dovecot looks for Pigeonhole's
settings plugin in a directory fixed at build time (on NixOS under
/run/current-system). CONFIG_MODULES names the plugin instead; Pigeonhole's
own test suite does the same.
"""

from __future__ import annotations

import email.utils
import logging
import os
import tempfile
from dataclasses import dataclass, field
from email.parser import BytesHeaderParser
from typing import Final

import anyio

log = logging.getLogger(__name__)

BINARY_ENV: Final = "MAILFS_SIEVE_TEST"
SETTINGS_ENV: Final = "MAILFS_SIEVE_SETTINGS"
STORE: Final = "store message in folder: "
DISCARD: Final = "discard"
CONFIG: Final = (
    "dovecot_config_version = 2.4.0\n"
    "dovecot_storage_version = 2.4.0\n"
    # Without a mail store, Dovecot guesses one from $HOME, and a home that
    # does not exist (a service user's, a build sandbox's) is a fatal error.
    # sieve-test only prints actions: nothing is written here.
    "mail_driver = maildir\n"
    "mail_path = {workdir}/mail\n"
)
# Several messages at once: one process each, and most of the time is exec.
PARALLEL: Final = 8
# sieve-test lowercases the system flags it prints.
SYSTEM_FLAGS: Final = {
    f.lower(): f for f in ("\\Seen", "\\Answered", "\\Flagged", "\\Deleted", "\\Draft")
}


class SieveTestError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Action:
    text: str
    """As sieve-test prints it: "discard", "store message in folder: Junk", ..."""
    details: tuple[str, ...] = ()
    """Its "+" lines: "add IMAP flags: \\seen", "preserve implicit keep"."""

    @property
    def folder(self) -> str | None:
        return self.text.removeprefix(STORE) if self.text.startswith(STORE) else None

    @property
    def flags(self) -> frozenset[str]:
        out: set[str] = set()
        for line in self.details:
            if line.startswith("add IMAP flags: "):
                for flag in line.removeprefix("add IMAP flags: ").split():
                    out.add(SYSTEM_FLAGS.get(flag.lower(), flag))
        return frozenset(out)


@dataclass(frozen=True, slots=True)
class Outcome:
    actions: tuple[Action, ...] = ()
    """What the script did, implicit keep included."""
    error: str | None = None

    def describe(self) -> str:
        if self.error is not None:
            return f"error: {self.error}"
        parts = []
        for action in self.actions:
            extra = "".join(f" ({d})" for d in action.details)
            parts.append(action.text + extra)
        return "; ".join(parts) or "(nothing)"


def parse(output: str) -> Outcome:
    """sieve-test's report. Both sections count: an implicit keep is a
    store into the default mailbox, like an explicit one."""
    actions: list[Action] = []
    section = ""
    quoted = False
    for raw in output.splitlines():
        line = raw.strip()
        # A vacation or notify action prints the message it would send.
        if line in ("START MESSAGE", "END MESSAGE"):
            quoted = line == "START MESSAGE"
        elif quoted:
            continue
        elif line in ("Performed actions:", "Implicit keep:"):
            section = line
        elif not section or not line or line == "(none)":
            continue
        elif line.startswith("* "):
            actions.append(Action(line[2:].rstrip(":")))
        elif line.startswith("+ ") and actions:
            last = actions.pop()
            actions.append(Action(last.text, (*last.details, line[2:])))
    if not section:
        return Outcome(error=output.strip().splitlines()[-1] if output.strip() else "no report")
    return Outcome(tuple(actions))


@dataclass(frozen=True, slots=True)
class Plan:
    """An outcome as changes to a stored message."""

    dest: str | None = None
    """Move it there; None to leave it where it is."""
    trash: bool = False
    """Discarded: move it to Trash, where it can still be recovered."""
    flags: frozenset[str] = frozenset()
    """Flags to add."""
    skipped: tuple[str, ...] = field(default=())
    """Actions that make no sense for stored mail, or that would copy it."""

    def describe(self) -> str:
        """One line for a report: what `apply` would do."""
        parts = [f"move {self.dest}"] if self.dest else ["trash"] if self.trash else []
        if self.flags:
            parts.append("flag " + " ".join(sorted(self.flags)))
        parts.extend(f"not applied: {s}" for s in self.skipped)
        return "; ".join(parts) or "keep"


def plan(outcome: Outcome, mailbox: str) -> Plan:
    """What applying `outcome` does to a message stored in `mailbox`. Pure."""
    stores = [a for a in outcome.actions if a.folder is not None]
    others = [a for a in outcome.actions if a.folder is None]
    flags = frozenset().union(*(a.flags for a in stores))
    skipped = tuple(a.text for a in others if a.text != DISCARD)
    elsewhere = [a.folder for a in stores if a.folder != mailbox]
    if not stores:
        discarded = any(a.text == DISCARD for a in others)
        return Plan(trash=discarded, skipped=skipped)
    if len(stores) == 1 and elsewhere:
        return Plan(dest=elsewhere[0], flags=flags, skipped=skipped)
    # Kept here and filed elsewhere too, or filed in several places: that is
    # a copy, and applying it would duplicate stored mail. Flags still apply.
    copies = tuple(f"copy to {f}" for f in elsewhere)
    return Plan(flags=flags, skipped=skipped + copies)


@dataclass(frozen=True, slots=True)
class SieveTester:
    binary: str
    settings: str

    @classmethod
    def from_env(cls) -> SieveTester | None:
        binary, settings = os.environ.get(BINARY_ENV), os.environ.get(SETTINGS_ENV)
        return cls(binary, settings) if binary and settings else None

    async def run(
        self, script: bytes, messages: list[tuple[bytes, str]], *, recipient: str
    ) -> list[Outcome]:
        """One outcome per (message, mailbox it is stored in), in order."""
        workdir = anyio.Path(await anyio.to_thread.run_sync(tempfile.mkdtemp))
        try:
            await (workdir / "dovecot.conf").write_text(CONFIG.format(workdir=workdir))
            await (workdir / "script.sieve").write_bytes(script)
            outcomes: list[Outcome] = [Outcome(error="not run")] * len(messages)
            limiter = anyio.CapacityLimiter(PARALLEL)

            async def one(index: int, raw: bytes, mailbox: str) -> None:
                async with limiter:
                    path = workdir / f"{index}.eml"
                    await path.write_bytes(raw)
                    outcomes[index] = await self._one(workdir, path, raw, mailbox, recipient)
                    await path.unlink()

            async with anyio.create_task_group() as tg:
                for index, (raw, mailbox) in enumerate(messages):
                    tg.start_soon(one, index, raw, mailbox)
            return outcomes
        finally:
            async for path in workdir.iterdir():
                await path.unlink()
            await workdir.rmdir()

    async def _one(
        self, workdir: anyio.Path, path: anyio.Path, raw: bytes, mailbox: str, recipient: str
    ) -> Outcome:
        headers = BytesHeaderParser().parsebytes(raw)
        sender = email.utils.parseaddr(str(headers.get("From", "")))[1] or "MAILER-DAEMON"
        command = [
            self.binary,
            "-c", str(workdir / "dovecot.conf"),
            # The default mailbox: a keep is then "stays where it is".
            "-m", mailbox,
            "-f", sender,
            "-a", recipient,
            "-r", recipient,
            str(workdir / "script.sieve"),
            str(path),
        ]  # fmt: skip
        env = {**os.environ, "CONFIG_MODULES": self.settings}
        try:
            result = await anyio.run_process(command, env=env, check=False)
        except OSError as exc:
            raise SieveTestError(f"cannot run {self.binary}: {exc}") from exc
        text = result.stdout.decode("utf-8", "replace")
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", "replace").strip()
            return Outcome(error=err.splitlines()[0] if err else f"exit {result.returncode}")
        return parse(text)
