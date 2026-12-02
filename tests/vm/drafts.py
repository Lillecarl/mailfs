"""send/: drafts survive a restart, and only a rename to NAME.final sends.

Paused, so a send is queued and no SMTP server is needed.
"""

from __future__ import annotations

import json
import shlex
from typing import Final

from vivarium_runner import Machines

SEND: Final = "/run/mailfs/local/send"
META: Final = "/run/mailfs/local/.mailfs"
DRAFTS: Final = "/var/lib/mailfs/local/drafts"
NOTE: Final = "To: bob@example.invalid\nSubject: draft probe\n\nnot yet\n"


def as_alice(command: str) -> str:
    return f"su -s /bin/sh alice -c {shlex.quote(command)}"


async def status(vms: Machines) -> dict[str, object]:
    out = await vms.machine.succeed(as_alice(f"cat {META}/status"))
    doc: dict[str, object] = json.loads(out.stdout)
    return doc


async def test(vms: Machines) -> None:
    vm = vms.machine
    await vm.wait_for_unit("mailfs.service")

    tmpl = (await vm.succeed(as_alice(f"cat {SEND}/TEMPLATE.eml"))).stdout
    if "\nTo: \n" not in tmpl or "# mailfs:" not in tmpl:
        raise AssertionError(f"TEMPLATE.eml: {tmpl!r}")
    await vm.fail(as_alice(f"echo x >> {SEND}/TEMPLATE.eml"))
    await vm.fail(as_alice(f"rm {SEND}/TEMPLATE.eml"))

    await vm.succeed(as_alice(f"touch {META}/paused"))
    await vm.succeed(as_alice(f"printf %s {shlex.quote(NOTE)} > {SEND}/note.eml"))
    if (await status(vms))["pending"]:
        raise AssertionError("closing a draft queued a send")

    # A draft outlives mailfs, in a file only the service user can read.
    await vm.succeed("systemctl restart mailfs.service")
    # The runner strips trailing whitespace from stdout, so count the bytes too.
    kept = await vm.succeed(as_alice(f"cat {SEND}/note.eml"))
    size = await vm.succeed(as_alice(f"wc -c < {SEND}/note.eml"))
    if kept.stdout != NOTE.rstrip() or int(size.stdout) != len(NOTE.encode()):
        raise AssertionError(f"draft after restart: {kept.stdout!r}, {size.stdout} bytes")
    mode = await vm.succeed(f"stat -c '%a %U' {DRAFTS}/note.eml")
    if mode.stdout.strip() != "600 mailfs":
        raise AssertionError(f"draft file: {mode.stdout!r}")

    # A draft that cannot be sent: the rename fails, the draft stays, and
    # status says why.
    await vm.succeed(as_alice(f"printf 'Subject: x\\n\\nbody\\n' > {SEND}/bad.eml"))
    refused = await vm.fail(as_alice(f"mv {SEND}/bad.eml {SEND}/bad.final"))
    if "Bad message" not in refused.stderr:
        raise AssertionError(f"mv to .final: {refused.stderr!r}")
    await vm.succeed(as_alice(f"test -f {SEND}/bad.eml"))
    if not str((await status(vms))["send_error"]).startswith("bad.final: "):
        raise AssertionError("status does not name the failed send")

    await vm.succeed(as_alice(f"mv {SEND}/note.eml {SEND}/note.final"))
    listing = (await vm.succeed(as_alice(f"ls {SEND}"))).stdout.split()
    if sorted(listing) != ["TEMPLATE.eml", "bad.eml", "note"]:
        raise AssertionError(f"send/ after the rename: {listing}")
    await vm.fail(f"test -e {DRAFTS}/note.eml")
    doc = await status(vms)
    pending = doc["pending"]
    if not isinstance(pending, list) or len(pending) != 1 or doc["send_error"] is not None:
        raise AssertionError(f"status after the rename: {doc}")

    await vm.succeed(as_alice(f"echo discard > {META}/ctl && rm {META}/paused {SEND}/bad.eml"))
    await vm.fail(f"test -e {DRAFTS}/bad.eml")
