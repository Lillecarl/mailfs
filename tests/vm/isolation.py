"""services.mailfs keeps its password from the users it serves.

alice may use the mount; bob may not. Neither may read the credential, its
source file, the journal or mailfs's environment. mailfs reaches a real IMAP
server, Dovecot on the same guest, with a password only root can read.
"""

from __future__ import annotations

import shlex
from typing import Final

from vivarium_runner import Machines

MOUNT: Final = "/run/mailfs/local"
SECRET: Final = "/var/lib/secrets/mail"
MESSAGE: Final = "From: probe@example.invalid\nTo: mailuser@localhost\nSubject: vm isolation probe\n\nhello from dovecot\n"


def as_user(user: str, command: str) -> str:
    return f"su -s /bin/sh {user} -c {shlex.quote(command)}"


async def test(vms: Machines) -> None:
    vm = vms.machine
    await vm.wait_for_unit("dovecot.service")
    await vm.wait_for_unit("mailfs.service")
    await vm.wait_until_succeeds(as_user("alice", f"test -d {MOUNT}/INBOX"), timeout=60)

    # Delivered after the mount is up: it reaches alice only through push.
    # shlex.quote keeps real newlines; a Python repr would hand printf "\n".
    await vm.succeed(f"printf %s {shlex.quote(MESSAGE)} | doveadm save -u mailuser -m INBOX")
    found = await vm.wait_until_succeeds(
        as_user("alice", f"ls {MOUNT}/INBOX | grep vm-isolation-probe"), timeout=60
    )
    name = found.stdout.strip()
    body = await vm.succeed(as_user("alice", f"cat {MOUNT}/INBOX/{name}"))
    if "hello from dovecot" not in body.stdout:
        raise AssertionError(f"alice read the wrong bytes: {body.stdout!r}")
    owner = await vm.succeed(f"stat -c %U {MOUNT}/INBOX/{name}")
    if owner.stdout.strip() != "alice":
        raise AssertionError(f"files show owner {owner.stdout.strip()!r}, not alice")

    # bob is refused by mailfs itself: allow_other lets him reach it.
    denied = await vm.fail(as_user("bob", f"ls {MOUNT}"))
    if "Permission denied" not in denied.stderr:
        raise AssertionError(f"bob was refused for the wrong reason: {denied.stderr!r}")

    pid = (await vm.succeed("systemctl show -P MainPID mailfs.service")).stdout.strip()
    runs_as = (await vm.succeed(f"stat -c %U /proc/{pid}")).stdout.strip()
    if runs_as != "mailfs":
        raise AssertionError(f"mailfs runs as {runs_as!r}")

    # Each exists, as root sees, and alice is refused it: "missing" would
    # prove nothing. The INBOX listing above already shows the credential
    # reached mailfs, since it logged in with it.
    for check in (
        f"cat {SECRET}",
        "cat /run/credentials/mailfs.service/local",
        "ls /var/lib/mailfs",
        f"cat /proc/{pid}/environ",
    ):
        path = check.split(" ", 1)[1]
        await vm.succeed(f"test -e {path}")
        refused = await vm.fail(as_user("alice", check))
        if "Permission denied" not in refused.stderr:
            raise AssertionError(f"alice: {check}: {refused.stderr!r}")

    await vm.succeed("systemctl stop mailfs.service")
    # Not `mountpoint`: mailfs refuses root's stat, so it fails for a live mount.
    await vm.fail(f"grep -q ' {MOUNT.rsplit('/', 1)[0]} fuse ' /proc/mounts")
