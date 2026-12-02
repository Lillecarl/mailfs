""".sieve/: the account's Sieve scripts over ManageSieve, edited as files.

Dovecot keeps them in ~mailuser/sieve, and ~mailuser/.dovecot.sieve links
to the active one, so the server's state is checked on disk.
"""

from __future__ import annotations

import json
import shlex
from typing import Final

from vivarium_runner import Machines

ACCOUNT: Final = "/run/mailfs/local"
S: Final = "/run/mailfs/local/.sieve"
PRIZE: Final = "From: win@spam.example\nTo: mailuser@localhost\nSubject: You won a prize\n\nclaim\n"
META: Final = "/run/mailfs/local/.mailfs"
HOME: Final = "/home/mailuser"
SPAM: Final = (
    'require ["fileinto"];\nif header :contains "subject" "lottery" { fileinto "Junk"; stop; }\n'
)


def as_alice(command: str) -> str:
    return f"su -s /bin/sh alice -c {shlex.quote(command)}"


async def sieve_status(vms: Machines) -> dict[str, object]:
    out = await vms.machine.succeed(as_alice(f"cat {META}/status"))
    doc: dict[str, object] = json.loads(out.stdout)
    sieve = doc["sieve"]
    if not isinstance(sieve, dict):
        raise AssertionError(f"status: {doc}")
    return sieve


async def on_server(vms: Machines, name: str) -> str:
    return (await vms.machine.succeed(f"cat {HOME}/sieve/{name}.sieve")).stdout


async def active_on_server(vms: Machines) -> str:
    out = await vms.machine.execute(f"readlink {HOME}/.dovecot.sieve")
    return out.stdout.strip().rsplit("/", 1)[-1].removesuffix(".sieve")


async def test(vms: Machines) -> None:
    vm = vms.machine
    await vm.wait_for_unit("mailfs.service")
    await vm.wait_until_succeeds(as_alice(f"grep -q '\"loaded\": true' {META}/status"), timeout=60)
    listing = (await vm.succeed(as_alice(f"ls -A {S}"))).stdout.split()
    if listing != ["active", "try"]:
        raise AssertionError(f".sieve/ at start: {listing}")

    # Writing a file stores the script.
    await vm.succeed(as_alice(f"printf %s {shlex.quote(SPAM)} > {S}/spam.sieve"))
    if await on_server(vms, "spam") != SPAM.rstrip():
        raise AssertionError("spam.sieve did not reach the server")

    # A script the server rejects: the write fails, the text stays to fix,
    # status says why, and rm drops the edit. cp, not a shell `>`: the shell
    # ignores the error close() returns.
    await vm.succeed(as_alice("printf 'if header {\\n' > /tmp/bad.sieve"))
    refused = await vm.fail(as_alice(f"cp /tmp/bad.sieve {S}/bad.sieve"))
    if "Bad message" not in refused.stderr:
        raise AssertionError(f"bad script: {refused.stderr!r}")
    if not (await sieve_status(vms))["error"]:
        raise AssertionError("status does not name the refused script")
    await vm.succeed(as_alice(f"grep -q 'if header' {S}/bad.sieve"))
    await vm.succeed(as_alice(f"rm {S}/bad.sieve"))
    await vm.fail(as_alice(f"test -e {S}/bad.sieve"))
    await vm.fail(f"test -e {HOME}/sieve/bad.sieve")

    # An empty script would keep every message: refused. Empty content waits
    # for the last close (a shell's `>` passes through empty), after close()
    # has returned, so only status says so.
    await vm.succeed(as_alice(f"cp /dev/null {S}/spam.sieve"))
    await vm.wait_until_succeeds(as_alice(f"grep -q 'empty script' {META}/status"), timeout=10)
    await vm.succeed(as_alice(f"rm {S}/spam.sieve"))  # drops the empty edit
    if await on_server(vms, "spam") != SPAM.rstrip():
        raise AssertionError("an empty write changed the stored script")

    # Activation is its own step.
    await vm.succeed(as_alice(f"echo spam > {S}/active"))
    if await active_on_server(vms) != "spam":
        raise AssertionError("echo spam > active did not activate it")
    busy = await vm.fail(as_alice(f"rm {S}/spam.sieve"))
    if "busy" not in busy.stderr:
        raise AssertionError(f"rm of the active script: {busy.stderr!r}")

    # Editors: sed -i writes a temporary and renames it over; vim writes in place
    # or renames a backup away, depending on its settings. Each keeps it active.
    await vm.succeed(as_alice(f"printf '# v2\\n%s' {shlex.quote(SPAM)} > /tmp/v2.sieve"))
    await vm.succeed(as_alice(f"cp /tmp/v2.sieve {S}/spam.sieve"))
    if not (await on_server(vms, "spam")).startswith("# v2\n"):
        raise AssertionError("overwriting spam.sieve in place did not store it")
    edited = await vm.succeed(as_alice(f"sed -i s/Junk/Spam/ {S}/spam.sieve"))
    if edited.stderr:
        raise AssertionError(f"sed -i: {edited.stderr!r}")
    # The renamed temporary is the script now, under the same inode.
    await vm.succeed(as_alice(f"grep -q Spam {S}/spam.sieve"))
    # stdin from /dev/null: if its write fails, vim -E reads commands from stdin.
    await vm.succeed(as_alice(f"vim -Es -c '%s/lottery/prize/' -c wq {S}/spam.sieve < /dev/null"))
    stored = await on_server(vms, "spam")
    if '"prize"' not in stored or '"Spam"' not in stored:
        raise AssertionError(f"after sed and vim: {stored!r}")
    if await active_on_server(vms) != "spam":
        raise AssertionError("an edit deactivated the script")

    # Renames: to another script name follows the server; the active flag goes
    # along. To any other name is refused.
    await vm.succeed(as_alice(f"mv {S}/spam.sieve {S}/junk.sieve"))
    if (await vm.succeed(as_alice(f"cat {S}/active"))).stdout.strip() != "junk":
        raise AssertionError("the active name did not follow the rename")
    await vm.fail(as_alice(f"mv {S}/junk.sieve {S}/junk.bak"))

    # Paused: a new script is shown, and reaches the server on commit.
    await vm.succeed(as_alice(f"touch {META}/paused"))
    await vm.succeed(as_alice(f"printf 'keep;\\n' > {S}/later.sieve"))
    await vm.succeed(as_alice(f"test -f {S}/later.sieve"))
    await vm.fail(f"test -e {HOME}/sieve/later.sieve")
    await vm.succeed(as_alice(f"rm {META}/paused"))
    await vm.succeed(f"test -f {HOME}/sieve/later.sieve")

    # Dry run on stored mail, then apply: junk.sieve files "prize" mail in Spam.
    await vm.succeed(as_alice(f"mkdir {ACCOUNT}/Spam"))
    await vm.succeed(f"printf %s {shlex.quote(PRIZE)} | doveadm save -u mailuser -m INBOX")
    await vm.wait_until_succeeds(as_alice(f"ls {ACCOUNT}/INBOX | grep -q You-won"), timeout=60)
    report = (await vm.succeed(as_alice(f"cat {S}/try/junk/INBOX"))).stdout
    verdicts = dict(line.split("\t") for line in report.splitlines())
    prize = next(name for name in verdicts if "You-won" in name)
    if verdicts.pop(prize) != "move Spam" or set(verdicts.values()) != {"keep"}:
        raise AssertionError(f"dry run of junk.sieve on INBOX: {report!r}")
    await vm.succeed(as_alice(f"touch {META}/paused"))
    await vm.succeed(as_alice(f"echo 'apply junk.sieve INBOX' > {META}/ctl"))
    moved = prize.removeprefix("INBOX/")
    await vm.succeed(as_alice(f"test -f {ACCOUNT}/Spam/{moved}"))
    await vm.fail(as_alice(f"test -e {ACCOUNT}/INBOX/{moved}"))
    await vm.succeed(as_alice(f"rm {META}/paused"))
    await vm.wait_until_succeeds(
        "doveadm search -u mailuser mailbox Spam subject prize | grep -q .", timeout=30
    )

    await vm.succeed(as_alice(f"rm {S}/active && rm {S}/junk.sieve {S}/later.sieve"))
    if await active_on_server(vms):
        raise AssertionError("rm active left a script active")
    listing = (await vm.succeed(as_alice(f"ls -A {S}"))).stdout.split()
    if listing != ["active", "try"]:
        raise AssertionError(f".sieve/ at the end: {listing}")
