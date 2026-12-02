"""A mailfs killed outright leaves no dead mount behind, and comes back.

SIGKILL skips mailfs's own unmount, so the kernel keeps a mount whose daemon
is gone ("Transport endpoint is not connected"). The unit's ExecStopPost must
clear it, and Restart= must bring the mount back.
"""

from __future__ import annotations

import shlex
from typing import Final

from vivarium_runner import Machines

ROOT: Final = "/run/mailfs"
# /proc/mounts, not `mountpoint`: mailfs refuses root's stat of the mount, as
# root is not an allowed user, so `mountpoint` fails for a live mount too.
MOUNTED: Final = f"grep -q ' {ROOT} fuse ' /proc/mounts"


async def test(vms: Machines) -> None:
    vm = vms.machine
    await vm.wait_for_unit("mailfs.service")
    await vm.wait_until_succeeds(MOUNTED, timeout=60)
    first = (await vm.succeed("systemctl show -P MainPID mailfs.service")).stdout.strip()

    await vm.succeed("systemctl kill --signal=SIGKILL mailfs.service")
    # Between the death and the restart (RestartSec=10) the cleanup has run.
    await vm.wait_until_succeeds(
        "systemctl show -P ActiveState mailfs.service | grep -qx activating", timeout=30
    )
    await vm.fail(MOUNTED)

    await vm.wait_until_succeeds(MOUNTED, timeout=60)
    second = (await vm.succeed("systemctl show -P MainPID mailfs.service")).stdout.strip()
    if second == first:
        raise AssertionError("mailfs was not restarted")
    listing = f"ls {ROOT}/local/INBOX | grep -q vm-isolation-probe"
    await vm.wait_until_succeeds(f"su -s /bin/sh alice -c {shlex.quote(listing)}", timeout=60)
