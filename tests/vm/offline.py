"""The cache serves the account with the IMAP server gone, and keeps it encrypted.

Runs after `isolation`, which left a message in INBOX that mailfs cached,
and stopped mailfs.
"""

from __future__ import annotations

import shlex
from typing import Final

from vivarium_runner import Machines

MOUNT: Final = "/run/mailfs/local"
STATE: Final = "/var/lib/mailfs/local"


def as_user(user: str, command: str) -> str:
    return f"su -s /bin/sh {user} -c {shlex.quote(command)}"


async def test(vms: Machines) -> None:
    vm = vms.machine
    await vm.succeed("systemctl stop dovecot.service")
    await vm.succeed("systemctl start mailfs.service")
    # Type=notify: start returns only once mailfs has mounted, so the mount
    # is there at once, with no wait. Type=simple races this.
    await vm.succeed("grep -q ' /run/mailfs fuse ' /proc/mounts")

    found = await vm.wait_until_succeeds(
        as_user("alice", f"ls {MOUNT}/INBOX | grep vm-isolation-probe"), timeout=60
    )
    name = found.stdout.splitlines()[0].strip()
    body = await vm.succeed(as_user("alice", f"cat {MOUNT}/INBOX/{name}"))
    if "hello from dovecot" not in body.stdout:
        raise AssertionError(f"offline read returned {body.stdout!r}")
    status = await vm.succeed(as_user("alice", f"cat {MOUNT}/.mailfs/status"))
    if '"connected": false' not in status.stdout:
        raise AssertionError(f"mailfs claims a connection to a stopped server: {status.stdout}")

    # Encrypted: neither the subject nor the body is on disk in the clear.
    await vm.succeed(f"test -s {STATE}/cache.db")
    await vm.fail(f"grep -rqa -e 'vm isolation probe' -e 'hello from dovecot' {STATE}")
    for path in (f"{STATE}/cache.db", f"{STATE}/cache.key"):
        refused = await vm.fail(as_user("alice", f"cat {path}"))
        if "Permission denied" not in refused.stderr:
            raise AssertionError(f"alice: {path}: {refused.stderr!r}")

    # Back online, it catches up and says so.
    await vm.succeed("systemctl start dovecot.service")
    await vm.wait_until_succeeds(
        as_user("alice", f"grep -q '\"connected\": true' {MOUNT}/.mailfs/status"), timeout=120
    )
