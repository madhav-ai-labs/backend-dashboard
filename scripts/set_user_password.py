"""Set an account's password from the command line.

Needed because of a chicken-and-egg problem: the dev user is created
automatically with no password, and `POST /account/password` requires an
existing session. So once AUTH_DISABLED is false there is no way in to the
account that owns all the locally created data.

    python Backend/scripts/set_user_password.py
    python Backend/scripts/set_user_password.py --email someone@example.com

The password is read from an interactive prompt, or from MADHAV_NEW_PASSWORD
when there is no TTY. It is deliberately NOT an argument: arguments land in
shell history and in the process list. It is hashed by the same
`credentials.set_password()` the API uses, so there is no second hashing path
to keep in step, and it is never logged or echoed.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.auth import credentials  # noqa: E402
from Backend.auth.credentials import CredentialError  # noqa: E402
from Backend.config import get_settings  # noqa: E402
from Backend.db import fetch_one, init_pool  # noqa: E402


def read_password() -> str:
    """Prompt twice, or take the env var when running unattended."""
    from_env = os.environ.get("MADHAV_NEW_PASSWORD")
    if from_env:
        print("Using MADHAV_NEW_PASSWORD from the environment.")
        return from_env
    if not sys.stdin.isatty():
        raise SystemExit(
            "No TTY to prompt on. Set MADHAV_NEW_PASSWORD in the environment instead."
        )
    first = getpass.getpass("New password: ")
    second = getpass.getpass("Confirm password: ")
    if first != second:
        raise SystemExit("Those did not match. Nothing was changed.")
    return first


def main() -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--email",
        default=settings.dev_user_email,
        help=f"Account to set the password on (default: {settings.dev_user_email})",
    )
    args = parser.parse_args()

    init_pool()
    user = fetch_one(
        "SELECT id, email, full_name, status FROM app_users WHERE lower(email) = lower(%s)",
        [args.email],
    )
    if not user:
        raise SystemExit(f"No account with email {args.email!r}.")
    if user.get("status") == "deleted":
        raise SystemExit(f"{args.email} is closed. Reopen it before setting a password.")

    print(f"Account: {user['email']}  ({user.get('full_name') or 'no name'})")
    had_one = credentials.get_credentials(int(user["id"]))
    print("Currently:", "has a password" if (had_one or {}).get("password_hash") else "no password set")

    try:
        credentials.set_password(int(user["id"]), read_password())
    except CredentialError as exc:
        # The same rules the API enforces, so a password set here cannot be one
        # the API would later reject.
        raise SystemExit(str(exc))

    print(f"{NL}Password set for {user['email']}.")
    print("Sign-in is enforced only when AUTH_DISABLED=false; restart the backend after changing it.")
    return 0


NL = chr(10)

if __name__ == "__main__":
    raise SystemExit(main())
