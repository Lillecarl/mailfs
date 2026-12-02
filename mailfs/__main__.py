"""Mount IMAP accounts as a filesystem.

    mailfs ~/mail                      # accounts from ~/.config/mailfs/config.toml
    mailfs --paused ~/mail             # record every change; commit by hand

Runs in the foreground. Unmount with `fusermount3 -u ~/mail` or Ctrl-C.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Final

import anyio
import pyfuse3
import trio

from . import config
from .account import Account
from .fs import MailFs
from .journal import Journal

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
        "--allow-other", action="store_true", help="needs user_allow_other in fuse.conf"
    )
    ap.add_argument(
        "--debug",
        action="store_true",
        help="log protocol traffic, credentials redacted",
    )
    return ap.parse_args(argv)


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
        journal = Journal(anyio.Path(args.state_dir) / cfg.name / "journal.json")
        await journal.load()
        if args.paused and not journal.paused:
            journal.paused = True
            await journal.save()
        if journal.paused:
            log.warning("%s: paused, %d op(s) pending", cfg.name, len(journal.ops))
        accounts[cfg.name] = Account(cfg, journal, _on_change)

    fs = MailFs(accounts)
    options = set(pyfuse3.default_options)
    options.add("fsname=mailfs")
    options.discard("default_permissions")
    if args.allow_other:
        options.add("allow_other")

    async with anyio.create_task_group() as tg:
        for acct in accounts.values():
            tg.start_soon(acct.run)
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
        pyfuse3.init(fs, str(args.mountpoint), options)
        try:
            await pyfuse3.main()
        finally:
            pyfuse3.close(unmount=True)
            tg.cancel_scope.cancel()
    return 0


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
    except KeyboardInterrupt:
        log.info("unmounted")
        return 0


if __name__ == "__main__":
    sys.exit(main())
