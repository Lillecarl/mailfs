"""Full-text search through the mount: <account>/.search/<query>/.

A message with diacritics in its subject is delivered, the prefetcher caches
and indexes it, and alice finds it with a query that has none, then reads it
through the result's symlink.
"""

from __future__ import annotations

import shlex
from typing import Final

from vivarium_runner import Machines

ACCOUNT: Final = "/run/mailfs/local"
MESSAGE: Final = (
    "From: Åsa Ölund <asa@example.invalid>\nTo: mailuser@localhost\n"
    "Subject: Räksmörgås på fredag\n\nVi ses vid deployment-fönstret.\n"
)


def as_alice(command: str) -> str:
    return f"su -s /bin/sh alice -c {shlex.quote(command)}"


async def test(vms: Machines) -> None:
    vm = vms.machine
    await vm.wait_for_unit("mailfs.service")
    await vm.succeed(f"printf %s {shlex.quote(MESSAGE)} | doveadm save -u mailuser -m INBOX")

    # Push, sync, prefetch, index: then the query finds it. An empty result
    # directory lists fine, so wait for a line, not for `ls` to succeed.
    found = await vm.wait_until_succeeds(
        as_alice(f"ls '{ACCOUNT}/.search/raksmorgas fredag' | grep ."), timeout=90
    )
    links = found.stdout.split()
    if not links[0].startswith("001_INBOX+") or not all("_INBOX+" in name for name in links):
        raise AssertionError(f"expected INBOX hits, ranked from 001, got {links}")
    link = f"{ACCOUNT}/.search/raksmorgas fredag/{links[0]}"
    target = (await vm.succeed(as_alice(f"readlink '{link}'"))).stdout.strip()
    if not target.startswith("../../INBOX/"):
        raise AssertionError(f"link points at {target!r}")
    body = await vm.succeed(as_alice(f"cat '{link}'"))
    if "deployment-fönstret" not in body.stdout:
        raise AssertionError(f"read through the link: {body.stdout!r}")

    # Prefix and column syntax, and a query that matches nothing.
    await vm.succeed(as_alice(f"ls '{ACCOUNT}/.search/deploy*' | grep -q INBOX"))
    await vm.succeed(as_alice(f"ls '{ACCOUNT}/.search/sender:asa' | grep -q INBOX"))
    empty = await vm.succeed(as_alice(f"ls -A '{ACCOUNT}/.search/no such words anywhere'"))
    if empty.stdout.strip():
        raise AssertionError(f"a miss listed {empty.stdout!r}")
    recent = await vm.succeed(as_alice(f"ls '{ACCOUNT}/.search'"))
    if "raksmorgas fredag" not in recent.stdout:
        raise AssertionError(f".search does not list recent queries: {recent.stdout!r}")
