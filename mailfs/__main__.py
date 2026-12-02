"""Mount IMAP accounts as a filesystem.

    mailfs ~/mail                      # accounts from ~/.config/mailfs/config.toml
    mailfs --paused ~/mail             # record every change; commit by hand

Runs in the foreground. Unmount with `fusermount3 -u ~/mail` or Ctrl-C.
"""

from __future__ import annotations

import argparse
import logging
import os
import pwd
import signal
import socket
import sys
from pathlib import Path
from typing import Final

import anyio
import pyfuse3
import trio

from . import config
from .account import Account
from .cache import Cache, CacheMode, generated_key
from .drafts import Drafts
from .fs import MailFs
from .journal import Journal
from .secrets import SecretError, read_secret
from .sievetest import SieveTester

log = logging.getLogger("mailfs")

FIRST_SYNC_WAIT: Final = 60.0


def _xdg(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / default)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="mailfs",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("mountpoint", type=Path, help="an existing empty directory")
    ap.add_argument(
        "--config",
        type=Path,
        default=_xdg("XDG_CONFIG_HOME", ".config") / "mailfs" / "config.toml",
        help="account config (default: %(default)s)",
    )
    ap.add_argument(
        "--state-dir",
        type=Path,
        default=_xdg("XDG_STATE_HOME", ".local/state") / "mailfs",
        help="where paused-mode journals live (default: %(default)s)",
    )
    ap.add_argument(
        "--paused",
        action="store_true",
        help="start every account paused: changes are recorded, not sent",
    )
    ap.add_argument(
        "--allow-user",
        action="append",
        default=[],
        metavar="USER",
        help="let USER use the mount, refusing everyone else; repeatable. For mailfs "
        "running as its own user. Mounts with allow_other (user_allow_other in "
        "fuse.conf), and files show the first USER as owner",
    )
    ap.add_argument(
        "--debug",
        action="store_true",
        help="log protocol traffic, credentials redacted",
    )
    return ap.parse_args(argv)


async def _cache_for(cfg: config.AccountConfig, state: anyio.Path) -> Cache | None:
    if cfg.cache is CacheMode.OFF:
        return None
    if cfg.cache_key is not None:
        key = await read_secret(cfg.cache_key)
    else:
        key = await generated_key(state / "cache.key")
    return Cache(state / "cache.db", key)


def _on_change(account: str, mailboxes: set[str]) -> None:
    if mailboxes:
        log.info("%s: changed: %s", account, ", ".join(sorted(mailboxes)))


async def run(args: argparse.Namespace) -> int:
    try:
        configs = config.load(args.config)
    except (OSError, config.ConfigError, ValueError) as exc:
        log.error("%s: %s", args.config, exc)
        return 1

    accounts: dict[str, Account] = {}
    for cfg in configs:
        state = anyio.Path(args.state_dir) / cfg.name
        journal = Journal(state / "journal.json")
        await journal.load()
        if args.paused and not journal.paused:
            journal.paused = True
            await journal.save()
        if journal.paused:
            log.warning("%s: paused, %d op(s) pending", cfg.name, len(journal.ops))
        try:
            cache = await _cache_for(cfg, state)
        except (OSError, SecretError) as exc:
            log.error("%s: no cache key, running without the cache: %s", cfg.name, exc)
            cache = None
        accounts[cfg.name] = Account(
            cfg, journal, _on_change, cache, Drafts(state / "drafts"), SieveTester.from_env()
        )

    try:
        allowed = [pwd.getpwnam(name) for name in args.allow_user]
    except KeyError as exc:
        log.error("--allow-user: no such user %s", exc)
        return 1
    options = set(pyfuse3.default_options)
    options.add("fsname=mailfs")
    options.discard("default_permissions")
    if allowed:
        options.add("allow_other")
        fs = MailFs(
            accounts,
            allowed_uids=frozenset(p.pw_uid for p in allowed),
            owner=(allowed[0].pw_uid, allowed[0].pw_gid),
        )
    else:
        fs = MailFs(accounts)
    await fs.load_drafts()

    async def supervise(acct: Account) -> None:
        # Account.run supervises its own loops; this is the last line, so an
        # account bug can never reach pyfuse3.main() through this task group.
        try:
            await acct.run()
        except Exception:
            log.exception("%s: stopped", acct.name)
            acct.error = "stopped after an internal error; see the log"
            acct.first_sync.set()

    async with anyio.create_task_group() as tg:
        for acct in accounts.values():
            tg.start_soon(supervise, acct)
        with anyio.move_on_after(FIRST_SYNC_WAIT):
            for acct in accounts.values():
                await acct.first_sync.wait()
        for acct in accounts.values():
            count = sum(len(b.messages) for b in acct.mailboxes.values())
            log.info(
                "%s: %d mailboxes, %d messages%s",
                acct.name,
                len(acct.mailboxes),
                count,
                f" ({acct.error})" if acct.error else "",
            )
        try:
            pyfuse3.init(fs, str(args.mountpoint), options)
        except RuntimeError as exc:
            log.error(
                "cannot mount %s (%s). An unprivileged mount needs a setuid "
                "fusermount3; on NixOS enable the mailfs NixOS module or programs.fuse",
                args.mountpoint,
                exc,
            )
            tg.cancel_scope.cancel()
            return 1
        tg.start_soon(_terminate_on_sigterm)
        # Mounted: a Type=notify unit's start returns only now, so whatever
        # waits on it finds the accounts' directories in place.
        _notify_systemd(b"READY=1")
        try:
            await pyfuse3.main()
        finally:
            _notify_systemd(b"STOPPING=1")
            pyfuse3.close(unmount=True)
            tg.cancel_scope.cancel()
    return 0


def _notify_systemd(message: bytes) -> None:
    """sd_notify(3) by hand: one datagram to $NOTIFY_SOCKET, if systemd set one."""
    target = os.environ.get("NOTIFY_SOCKET")
    if not target:
        return
    # An address starting with "@" is in the abstract namespace.
    address = "\0" + target[1:] if target.startswith("@") else target
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as sock:
            sock.sendto(message, address)
    except OSError as exc:
        log.warning("could not notify systemd (%s): %s", message.decode(), exc)


async def _terminate_on_sigterm() -> None:
    # systemd stops a service with SIGTERM. Python's default action kills the
    # process with the mount still attached; this lets main() return instead.
    with anyio.open_signal_receiver(signal.SIGTERM) as signals:
        async for _ in signals:
            log.info("SIGTERM: unmounting")
            pyfuse3.terminate()
            return


def _only_interrupts(exc: BaseException) -> bool:
    """True for Ctrl-C, bare or wrapped by a task group."""
    if isinstance(exc, KeyboardInterrupt):
        return True
    if isinstance(exc, BaseExceptionGroup):
        _, rest = exc.split(KeyboardInterrupt)
        return rest is None
    return False


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if not args.mountpoint.is_dir():
        log.error("%s is not a directory", args.mountpoint)
        return 1
    try:
        return trio.run(run, args)
    except BaseException as exc:
        if not _only_interrupts(exc):
            raise
        log.info("unmounted")
        return 0


if __name__ == "__main__":
    sys.exit(main())
