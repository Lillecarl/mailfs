# mailfs

IMAP accounts as a FUSE filesystem. Read mail with `cat` and `grep`, file
it with `mv`, and send it by writing a file.

```console
$ mailfs ~/mail &
$ ls ~/mail/work/INBOX
000412_Lunch-tomorrow.eml  000413_Re-deploy-window.eml
$ mv ~/mail/work/INBOX/000412_Lunch-tomorrow.eml ~/mail/work/Archive/
$ cp reply.eml ~/mail/work/send/reply.final   # .final: sent when the file is closed
```

## Layout

One mount serves every account in the config.

| Path | What it is |
| --- | --- |
| `<account>/<mailbox>/…/NNNNNN_Subject.eml` | One message, read-only. `NNNNNN` is the IMAP UID. |
| `<account>/send/` | Drafts. Rename one to `NAME.final` to send it. |
| `<account>/send/TEMPLATE.eml` | Read-only: a message with every header, to copy. |
| `<account>/.mailfs/status` | JSON: connection, push, pause state, pending operations, errors. |
| `<account>/.sieve/NAME.sieve` | A Sieve filter script, with `sieve = true`. Saving stores it. |
| `<account>/.sieve/active` | The name of the script the server runs. Write it to switch. |
| `<account>/.sieve/try/NAME/MAILBOX` | Read-only: what NAME would do to each message in MAILBOX. |
| `<account>/.mailfs/ctl` | Write `pause`, `resume`, `commit`, `discard`, `sync` or `apply SCRIPT MAILBOX`. |
| `<account>/.mailfs/paused` | Present while paused. `touch` pauses; `rm` commits and resumes. |

Operations:

| Do this | IMAP does this |
| --- | --- |
| `mv INBOX/x Archive/` | `UID MOVE` |
| `rm INBOX/x` | Move to Trash (`\Trash` special use) |
| `rm Trash/x` | `\Deleted` and `UID EXPUNGE` of that one message |
| `cp msg.eml Archive/` | `APPEND`, flagged `\Seen` |
| `mkdir`, `mv dir`, `rmdir` | `CREATE`, `RENAME`, `DELETE` |
| `setfattr -n user.mail.flags -v '\Seen \Flagged' x` | `UID STORE … FLAGS` |

`getfattr -d` on a message also shows `user.mail.subject`, `user.mail.from`,
`user.mail.uid` and `user.mail.mailbox`. Reading a message does not mark it
`\Seen` (`BODY.PEEK`).

A file name is derived from the UID and subject, so a rename inside one
mailbox is refused.

## Sending

A file in `send/` is an RFC 5322 message. Write it by hand:

```
To: Alice <alice@example.org>, bob@example.org
Cc: carol@example.org
Bcc: archive@example.org
Subject: Lunch?

Plain text, UTF-8.
```

Or start from `send/TEMPLATE.eml`. It lists every header mailfs reads, with
`From` set to the account's address, and `# mailfs:` guidance lines at the
top of the body. mailfs removes those lines and every empty header before
sending, so a copy needs only `To` and a body.

`From`, `Date` and `Message-ID` are filled in when absent. A body without a
`Content-Type` is encoded as UTF-8 text. `Bcc` is removed from the copy sent
and kept in the copy filed in Sent.

A file in `send/` is a draft. Closing it saves it, in
`<state>/<account>/drafts/` (mode 0600), so it survives a restart. Only a
name that ends in `.final` sends:

```console
$ cp send/TEMPLATE.eml send/lunch.eml && $EDITOR send/lunch.eml
$ mv send/lunch.eml send/lunch.final        # sends; the draft is gone
$ cp ready.eml send/ready.final             # one step: sent on close
```

If the message cannot be sent, the rename fails (`Bad message` for a
malformed message, `Input/output error` for a server error), the draft keeps its
old name, and `.mailfs/status` names the reason in `send_error`.

A name that starts with a dot is never acted on, in `send/` or in a mailbox,
and is not saved. Editor swap files and rsync temporaries are therefore safe.

## Paused mode ("dry run")

While an account is paused, nothing that changes the server is sent. Each
operation is recorded in a journal, and the mount shows the result as if it
had run: moved messages appear in their new mailbox, uploads appear as
`pending-NNNN.eml`, and queued mail appears in `send/` under its name
without `.final`.

```console
$ touch ~/mail/work/.mailfs/paused        # or: echo pause > .mailfs/ctl
$ mv ~/mail/work/INBOX/* ~/mail/work/Archive/
$ cat ~/mail/work/.mailfs/status          # "pending": [...]
$ rm ~/mail/work/.mailfs/paused           # commit, then resume
$ echo discard > ~/mail/work/.mailfs/ctl  # or throw the journal away
```

`rm send/<name>` while paused cancels that one queued send. A commit replays
operations in order and stops at the first failure; `status` shows it in
`last_error`, and the rest stay queued. A send whose SMTP step succeeded is
never queued again, even when filing it in Sent fails.

The journal lives in `$XDG_STATE_HOME/mailfs/<account>/journal.json` (mode
0600: it holds message bodies), so a pause survives a restart. `--paused`
starts every account paused.

## Sieve filters

With `sieve = true` for an account, its Sieve scripts (RFC 5228) appear in
`.sieve/`, managed over ManageSieve (RFC 5804, port 4190). Migadu and
Dovecot both offer it.

```console
$ cd ~/mail/work/.sieve
$ $EDITOR spam.sieve                  # saving stores it; the server checks it
$ cat try/spam/INBOX                  # what it would do to each stored message
INBOX/000412_Lunch.eml	keep
INBOX/000413_You-won.eml	move Junk; flag \Seen
$ echo spam > active                  # the server now runs it on new mail
$ echo 'apply spam INBOX' > ../.mailfs/ctl   # and on the mail already stored
```

- **Saving** stores the script with `PUTSCRIPT`. A script the server refuses
  fails the write with `Bad message`. The file keeps your text so you can fix
  it, and `.mailfs/status` gives the server's reason under `sieve.error`. `rm`
  of a refused edit returns to the stored copy. An empty script is refused,
  because it would keep every message: delete a script with `rm`.
- **Editors** work both ways: writing in place, and writing a temporary file
  that is renamed over the script (`sed -i`, most atomic savers).
- **`active`** holds the active script's name. Write a name to switch, `rm`
  it to run none. The server refuses `rm` of the active script (`Device or
  resource busy`). `mv a.sieve b.sieve` renames, and the active flag follows.
  A rename to a name without `.sieve` is refused, as it would move the active
  flag to what is likely a backup.
- **`try/SCRIPT/MAILBOX`** runs the script on every message the mailbox
  holds, with Dovecot's Sieve engine (Pigeonhole's `sieve-test`), and prints
  one line per message: the file, then what `apply` would do. A mailbox in a
  subfolder is named by its path joined with `+`, as in `.search/`.
- **`apply SCRIPT MAILBOX`** does it: `fileinto` moves the message,
  `discard` moves it to Trash, and flag actions add flags. Redirect, reject,
  vacation and copies to several folders are reported, never carried out on
  stored mail. Paused, `apply` shows the result before you commit it.

The local engine is not the server's: Migadu runs its own. They agree on
the standard and on the common extensions. Stored mail has no envelope, so a
dry run takes the envelope sender from `From` and the recipient from the
account's address.

Paused mode covers scripts too: saves, renames, deletes and activation are
journaled and reach the server on commit. While paused, each save is still
checked at once with `CHECKSCRIPT`, which changes nothing on the server.

A writable active script can redirect or discard every future message.
Any process that can write to the mount can change it.

## Push

Each account holds two IMAP connections. One serves filesystem requests. The
other runs `NOTIFY` (RFC 5465) for all personal mailboxes and IDLEs with no
mailbox selected. The server pushes a `STATUS` line when a mailbox changes,
and mailfs resyncs it with `QRESYNC`. Measured on Migadu: a message appended
by another client was visible in the mount 0.9 s later.

That watch connection deliberately selects nothing. On Migadu, IDLE and NOTIFY
on a *selected* mailbox pushed nothing for it within 14 s. A server without
NOTIFY falls back to IDLE on INBOX, and push then covers INBOX only.

## Cache

Each account keeps a local copy in `<state>/<account>/cache.db`, an
SQLCipher-encrypted SQLite database:

- **Sync state:** each mailbox's UIDVALIDITY and HIGHESTMODSEQ, and every
  message's metadata. A restart lists everything at once, offline too. It then
  catches up with one `QRESYNC` SELECT per mailbox, so the server sends only
  what vanished or changed since the stored modseq.
- **Bodies:** stored by sha256 and zstd-compressed, so one message in two
  mailboxes is stored once. With `cache = "full"` (the default) they are
  prefetched in the background, 25 per FETCH, after every change. With
  `cache = "metadata"` they are fetched when first opened. A message moved
  through mailfs keeps its stored body: COPYUID names its new UID.
- **Freshness:** NOTIFY and QRESYNC keep it current, exactly as without the
  cache. The cache changes where answers come from, not when they change.

The key comes from a `cache_key_*` backend, the same kinds as `password_*`.
Without one, mailfs generates a random key in `<state>/<account>/cache.key`
(mode 0600). That protects a copied or backed-up database. It does not protect
the cache from processes running as mailfs's own user; the NixOS service's
separate user does that, as for the password.

`cache = "off"` keeps only an in-memory cache of recently opened bodies.
`.mailfs/status` reports the cache's message, body and byte counts.

## Search

Every body the cache stores is indexed with SQLite FTS5, in the same
transaction that stores it. The index lives in the encrypted database. Look a
query up under `.search/` and it runs:

```console
$ ls ~/mail/work/.search/'raksmorgas fredag'
001_INBOX+000412_Räksmörgås-på-fredag.eml
$ cat ~/mail/work/.search/'subject:invoice 2026*'/001_*
```

- **Results** are symlinks to the messages, ranked best first by bm25,
  weighted subject > sender > recipients > body. The `NNN_` prefix keeps that
  order in `ls`. A link points at the message's current place, so `realpath`
  answers "where is it".
- **Syntax** is FTS5's: words (all must match), `"exact phrase"`, `prefix*`,
  `OR`, `NOT`, and the columns `subject:`, `sender:`, `recipients:`, `body:`.
  A query FTS5 rejects as syntax is searched again as plain words.
- **Diacritics fold:** `raksmorgas` finds "räksmörgås". HTML-only mail is
  indexed as its text, and attachment file names are indexed too.
- **`ls .search`** lists the 20 most recent queries. `rmdir` forgets one.

With `cache = "metadata"`, only bodies opened at least once are indexed.
Without a cache there is no `.search`.

## Config

`~/.config/mailfs/config.toml`:

```toml
[accounts.work]
user = "me@example.org"
password_file = "/run/secrets/mail-work"
imap_host = "imap.example.org"
smtp_host = "smtp.example.org"
# from = "Me <me@example.org>"   default: user
# imap_port = 993, imap_tls = "tls"        tls | starttls | plain
# smtp_port = 587, smtp_tls = "starttls"
# cache = "full"                           full | metadata | off
# cache_key_credential = "work-cache-key"  any password_* kind, as cache_key_*
# sieve = false                            true: scripts in .sieve/
# sieve_host = imap_host, sieve_port = 4190, sieve_tls = "starttls"
```

The account name becomes the directory name. Passwords never go in the file.
Set exactly one password backend per account:

| Key | Reads |
| --- | --- |
| `password_file` | the first line of a file (sops-nix, agenix) |
| `password_command` | the first line of a shell command's output (`pass`, `rbw`) |
| `password_env` | an environment variable |
| `password_credential` | a systemd credential, `$CREDENTIALS_DIRECTORY/<name>` |
| `password_secret_service` | a Secret Service item (KeePassXC, GNOME Keyring), by attributes: `{ service = "mailfs", account = "work" }` |

## Keeping the password from your other processes

A secret that mailfs can read, every process running as mailfs's user can
read too. When mailfs runs as you, so can every program you run: it can read
the password file, or start its own mailfs with your config. No choice of
backend changes that. Only a separate user does.

The NixOS service (`services.mailfs`) runs mailfs as its own system user
`mailfs`:

- systemd reads the password as root (`passwordCredentialFile`, or an
  encrypted `passwordCredentialEncryptedFile` from `systemd-creds encrypt`),
  so the file can stay readable by root alone;
- the credential and the paused-mode journal belong to `mailfs`, mode 0700;
- the mount uses `allow_other`, and mailfs refuses every caller not in
  `allowedUsers`.

Your processes can still read mail through the mount, but they can no longer
take the password. Gating which of your processes may read mail is
[#3](https://github.com/Lillecarl/mailfs/issues/3).

The service runs without systemd sandboxing, and that is deliberate. The mount
must land in the host's mount namespace, and the setuid `fusermount3` rules
out `NoNewPrivileges` and every option that implies it. The separate uid is
the isolation.

## NixOS and home-manager

There are two ways to deploy. They are independent, and one machine can use
both, even for the same account.

- **Single-user (home-manager):** a systemd user unit that runs as you. It
  needs no root. Every password backend works, the Secret Service included.
  It does not protect the password from your other processes.
- **Admin (NixOS `services.mailfs`):** a system unit running as `mailfs`,
  with the isolation above. It is set up by whoever manages the system.

The single-user mode needs only a setuid `fusermount3`. On NixOS,
`programs.mailfs.enable` (or `programs.fuse.enable`) provides it. Other
distributions ship one in `/usr/bin`; set the home-manager option
`services.mailfs.fusermount` to it.

The admin setup:

```nix
services.mailfs = {
  enable = true;
  allowedUsers = [ "alice" ];
  # mountPoint = "/run/mailfs";             # link it from ~ if you like
  accounts.work = {
    user = "me@example.org";
    imap.host = "imap.example.org";
    smtp.host = "smtp.example.org";
    passwordCredentialFile = config.sops.secrets."mail/work".path;  # root-only
  };
};
```

The home-manager setup:

```nix
# NixOS
imports = [ mailfs.nixosModules.default ];   # or (import mailfs { }).nixosModule
programs.mailfs.enable = true;

# home-manager
imports = [ mailfs.homeModules.default ];    # or (import mailfs { }).homeModule
sops.secrets."mail/work" = { };
services.mailfs = {
  enable = true;
  # mountPoint = "${config.home.homeDirectory}/mail";
  # paused = true;                          # start every account paused
  accounts.work = {
    user = "me@example.org";
    imap.host = "imap.example.org";
    smtp.host = "smtp.example.org";         # smtp.port = 587; smtp.tls = "starttls";
    passwordFile = config.sops.secrets."mail/work".path;
  };
};
```

Every password option is a string on purpose. A Nix path would copy the
secret into the world-readable store. Both modules take `passwordFile`,
`passwordCommand`, `passwordCredentialFile` and
`passwordCredentialEncryptedFile`, and assert that exactly one is set.
`passwordSecretService` (an attribute set) is home-manager only, because a
system service has no session bus.

The service clears a stale mount before it starts and after it stops.
`systemctl --user stop mailfs` unmounts cleanly, because mailfs handles
SIGTERM.

## Building and running

```console
$ nix build --file . mailfs
$ ./result/bin/mailfs ~/mail
$ fusermount3 -u ~/mail
```

`nix build --file . checks` runs:

- the unit suite: the IMAP parser and connection against a loopback fake
  server, the SMTP client with STARTTLS, the send format, the config, the
  paused-mode view and the journal;
- ruff and nixfmt;
- evaluation checks of both modules.

`nix build --file . vmTests.isolation` boots a
[vivarium](https://github.com/nixidae/nixidae/tree/main/vivarium) guest. It
runs Dovecot and the NixOS service. Its phases prove:

- **isolation:** an allowed user reads mail delivered after mount, another
  user is refused, and the allowed user cannot read the credential, its
  root-only source, the journal or mailfs's environment;
- **offline:** with Dovecot stopped and mailfs restarted, that mail is still
  listed and readable from the cache, and neither subject nor body appears
  in the clear on disk;
- **search:** a message delivered with "Räksmörgås" in its subject is found
  by `.search/raksmorgas fredag/` and read through the link, and prefix and
  column queries work;
- **drafts:** a draft in `send/` survives a restart in a 0600 file, closing
  it sends nothing, a bad `.final` rename fails and keeps the draft, and a
  good one queues the send while paused;
- **sieve:** scripts are stored, refused with the reason in status, edited
  in place, by `sed -i` and by vim, renamed with the active flag, activated
  and deactivated, journaled while paused; `try/` predicts a move into Spam,
  and `apply` while paused shows it before the commit moves the message;
- **crash:** after a SIGKILL, the unit clears the dead mount and the restart
  serves again.

`nix run --file . vmTests.isolation.driverDebug -- --out DIR` runs it by
hand, pausing at the first failure.

An unprivileged mount needs a setuid `fusermount3`. The NixOS module provides
it. Without it, mailfs exits with a one-line error naming it. A user and mount
namespace also works without setuid:
`unshare --user --map-root-user --mount mailfs ~/mail`. The mount is then
visible only inside that namespace.

## Design notes

- pyfuse3 runs on trio. The IMAP and SMTP clients are native anyio, because
  aioimaplib and aiosmtplib are asyncio-only.
- Every FUSE handler maps errors to an errno. An exception that escaped
  would end `pyfuse3.main()` and leave a dead mount.
- An IMAP command that is interrupted mid-flight marks its connection
  broken. The keeper task then reconnects, instead of trying to resynchronise.
- A mailbox called `send` or `.mailfs` is hidden by the directory of the same
  name, with a warning in the log.

## License

EUPL-1.2. See [LICENSE](LICENSE).
