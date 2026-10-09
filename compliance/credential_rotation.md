# Rotating the database password

When to do this: whenever the password may be known to someone it should not be — it was committed,
pasted into a chat or a ticket, left on a machine that has gone, or a person who knew it has left. It is
also the first step of the "stored credential exposed" case in `incident/playbooks.md`.

Risk register: EX-008, SECRET-005, SECRET-006.

**As of this writing it is due.** The password in `Backend/.env` was committed in `.env.example` and
pushed to GitHub. Removing it from the file does not help: it is in history and in every clone. Only
changing it makes that copy useless. The dry run below lists every place it has been written down.

## Do it

From the folder above `Backend/`:

    Backend\.venv\Scripts\python.exe Backend\scripts\rotate_db_password.py            # dry run
    Backend\.venv\Scripts\python.exe Backend\scripts\rotate_db_password.py --apply    # the rotation

The dry run changes nothing. Read it first: it names the server, the database and the role, the lines of
`Backend/.env` it would rewrite, who else is connected with the role, and where the password has been
committed.

`--apply` generates a new random password, changes the role's password, checks that a new connection
works, and rewrites `Backend/.env`. **The password is never displayed**, by the script or in a log; it
exists in `Backend/.env` and nowhere else. If any step fails, the old password is put back and nothing
has changed.

Stop the backend first, or restart it straight after: a running process keeps the connections it has
open, and its next new connection would use the old password it read at startup.

## Who else needs the new password

Anything that connects as the same role. The dry run lists the connections open at that moment; on this
machine those are usually:

| What | Where its password is kept |
|---|---|
| The backend (`:8000`, and any test server) | `Backend/.env`, rewritten by the script. Restart it. |
| The corpus / ingestion project (schema-v4) | Its own configuration, outside this folder. Update it by hand. |
| A database client (pgAdmin, DBeaver, psql, an IDE's database panel) | That client's saved connection. Update it by hand. |
| A scheduled job or script with its own copy | Wherever that copy is. |

To give one of them the new value, open `Backend/.env` and copy `DB_PASSWORD`. Do not paste it into a
chat, a ticket or a commit.

**An open connection is not cut off.** PostgreSQL checks a password when a connection is made, not
afterwards, so a client that is already connected carries on until it disconnects. It fails the next time
it tries to connect. A rotation therefore looks fine for a while and then breaks something later; update
every consumer at the time, not when it fails. To end the old sessions straight away, an administrator
can run `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = '<role>' AND pid <>
pg_backend_pid();`. The script never does this.

## Check it worked

1. The script ends with `.env connects` and `the old password is refused`.
2. Run the dry run again. Under "The password in use today", the only place listed should be
   `Backend/.env`; the committed value now appears under "An earlier password, no longer the one in use".
3. Start the backend and open `http://localhost:8000/admin/health/full`: `db_ok` is `true`.

## If the backend does not start afterwards

The error is `password authentication failed`. One of these is true:

- **The rotation was interrupted.** `Backend/.env.rotation-pending` exists. Run
  `rotate_db_password.py --recover`: it tries both passwords, then either finishes the rotation or
  removes the pending file. Do not delete that file by hand; if the database was changed, it holds the
  only copy of the new password. Running the script again without `--recover` changes nothing: it
  sees the pending file, says so, and stops before connecting.
- **Something rewrote `Backend/.env`** after the rotation (an editor with the old file still open, a
  sync tool). Restore the file from that tool's history, or have an administrator set the password
  again and put the new value in `DB_PASSWORD`, `POSTGRES_PASSWORD` and `DATABASE_URL`.
- **The environment overrides the file.** A `DB_PASSWORD` or `DATABASE_URL` set in the shell or in a
  service definition wins over `Backend/.env`. The script refuses to run when it sees one; a service
  manager's own copy has to be updated there.
- **It is not this backend that fails**, but another consumer from the table above.

If neither password is accepted by the server, someone else changed it. An administrator (the `postgres`
superuser) sets it: `ALTER ROLE <role> PASSWORD '...'`, typed into `psql`, never into a file.

## What has been proved, and what has not

The script has been run for real, but **not against the real role**. On 2026-10-07 it was run against a
separate, disposable PostgreSQL instance with its own role and its own settings file:

- a dry run changed neither the file nor the password;
- `--apply` changed the password, rewrote every database setting in the file (the URL form included)
  and left every other line as it was; the old password was then refused and the new one accepted;
- a connection opened before the rotation kept working, as described above;
- `--apply` a second time rotated again, with no leftover state: running it twice is safe;
- a run killed after the database had changed and before the file was replaced was finished by
  `--recover`; a run killed before the database changed was withdrawn by `--recover`;
- the backend, restarted on the rewritten settings, connected and served requests;
- nothing the script printed, in any of these, contained an old or a new password.

What that does not cover: the real server's `pg_hba.conf`, the other consumers of the real role (the
table above), and a settings file held open by an editor on this machine. The real rotation is still to
be done, by a person, with the two commands at the top.

## What rotation does not do

- **It does not remove the old password from git history.** The script does not rewrite history and
  never pushes. Once rotated, the committed value is a dead string; rewriting history to remove it is
  optional, disruptive for every clone, and a decision for whoever owns the repository.
- **It does not change who may connect.** The server here listens on all interfaces. Which machines may
  reach it, and whether they need a password at all, is `pg_hba.conf`, outside these repositories.
- **It rotates this one credential.** The Razorpay keys, the SMTP password and an outside model
  provider's key are each rotated at their provider, then updated in `Backend/.env`.

## Keeping it from happening again

- `Backend/.gitignore` ignores `.env` and every `.env.*` except `.env.example`; the frontend's does the
  same.
- `Backend/.env.example` holds placeholders only. `scripts/check_secrets.py` fails if a tracked file
  carries a credential; run it before a commit.
- `scratchpad/rotate_db_password_check.py` exercises the script's failure paths against a stand-in
  server and proves the dry run changes nothing.
