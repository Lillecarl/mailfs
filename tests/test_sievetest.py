from __future__ import annotations

import pytest

from mailfs.sievetest import Action, Outcome, Plan, SieveTester, parse, plan

FILED = """
Performed actions:

 * store message in folder: Junk
        + add IMAP flags: \\seen

Implicit keep:

  (none)

sieve-test: Info: final result: success
"""
IMPLICIT_WITH_FLAG = """
Performed actions:

  (none)

Implicit keep:

 * store message in folder: INBOX
        + add IMAP flags: $Junk
"""
VACATION = """
Performed actions:

 * send vacation message:
    => seconds : 604800

START MESSAGE
* not an action
END MESSAGE

Implicit keep:

 * store message in folder: INBOX
"""


def test_parse() -> None:
    assert parse(FILED) == Outcome(
        (Action("store message in folder: Junk", ("add IMAP flags: \\seen",)),)
    )
    outcome = parse(IMPLICIT_WITH_FLAG)
    assert outcome.actions[0].folder == "INBOX"
    assert outcome.actions[0].flags == {"$Junk"}
    assert [a.text for a in parse(VACATION).actions] == [
        "send vacation message",
        "store message in folder: INBOX",
    ]
    assert parse("sieve-test: Fatal: failed to open sieve script\n").error


def test_flags_are_canonical() -> None:
    assert parse(FILED).actions[0].flags == {"\\Seen"}


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        (FILED, Plan(dest="Junk", flags=frozenset({"\\Seen"}))),
        (IMPLICIT_WITH_FLAG, Plan(flags=frozenset({"$Junk"}))),
        (VACATION, Plan(skipped=("send vacation message",))),
        ("Performed actions:\n * discard\nImplicit keep:\n  (none)\n", Plan(trash=True)),
        (
            "Performed actions:\n * redirect message to: <a@b>\nImplicit keep:\n  (none)\n",
            Plan(skipped=("redirect message to: <a@b>",)),
        ),
        (
            "Performed actions:\n * store message in folder: A\n"
            " + preserve implicit keep\n * store message in folder: B\n"
            "Implicit keep:\n  (none)\n",
            Plan(skipped=("copy to A", "copy to B")),
        ),
    ],
)
def test_plan_in_inbox(report: str, expected: Plan) -> None:
    assert plan(parse(report), "INBOX") == expected


def test_plan_elsewhere() -> None:
    kept_in_lists = parse(
        "Performed actions:\n  (none)\nImplicit keep:\n * store message in folder: Lists\n"
    )
    assert plan(kept_in_lists, "Lists") == Plan()
    to_inbox = parse(
        "Performed actions:\n * store message in folder: INBOX\nImplicit keep:\n  (none)\n"
    )
    assert plan(to_inbox, "Lists") == Plan(dest="INBOX")


SCRIPT = b"""require ["fileinto", "imap4flags", "regex", "envelope"];
if header :regex "subject" "(?i)v[i1]agra" { addflag "\\\\Seen"; fileinto "Junk"; stop; }
if envelope :is "from" "boss@x.org" { addflag "\\\\Flagged"; }
"""


async def test_real_sieve_test() -> None:
    tester = SieveTester.from_env()
    if tester is None:
        pytest.skip("MAILFS_SIEVE_TEST and MAILFS_SIEVE_SETTINGS are not set")
    spam = b"From: s@spam.example\nSubject: Cheap V1AGRA\n\nbuy\n"
    boss = b"From: Boss <boss@x.org>\nSubject: hi\n\nhello\n"
    other = b"From: a@x.org\nSubject: lunch\n\nhello\n"
    outcomes = await tester.run(
        SCRIPT, [(spam, "INBOX"), (boss, "INBOX"), (other, "Lists")], recipient="me@x.org"
    )
    assert [o.error for o in outcomes] == [None, None, None]
    plans = [plan(o, box) for o, box in zip(outcomes, ("INBOX", "INBOX", "Lists"), strict=True)]
    assert plans == [
        Plan(dest="Junk", flags=frozenset({"\\Seen"})),
        Plan(flags=frozenset({"\\Flagged"})),
        Plan(),
    ]
    broken = await tester.run(b"if header {\n", [(other, "INBOX")], recipient="me@x.org")
    assert broken[0].error
