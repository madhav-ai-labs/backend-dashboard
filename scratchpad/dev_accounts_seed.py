"""Three accounts to sign in with once AUTH_DISABLED=false.

    ../.venv/Scripts/python.exe -I scratchpad/dev_accounts_seed.py            # create / repair
    ../.venv/Scripts/python.exe -I scratchpad/dev_accounts_seed.py --show     # report, change nothing

Written 10 Dec 2026. Flipping `AUTH_DISABLED` to false is what makes sign-out
actually end a session and land on /login — and it also means the dev principal
fallback in `auth/context.py` is gone, so without real accounts there is no way
back in. These are those accounts.

**Idempotent, and safe to re-run.** It repairs rather than duplicates: an
account that exists keeps its id, gets its password reset to the one printed,
and has its address re-confirmed. Nothing is deleted.

## The three

  test        a personal workspace. The ordinary case.
  org         owner of its own firm, so organization-only settings
              (Policies, Integrations, client messaging) are reachable.
  superadmin  platform staff, for the Command Center.

## What it composes rather than reimplements

`authz.principal.ensure_personal_context`, `authz.contexts.create_firm` (which
also seeds that firm's roles — a hand-rolled member row would miss `role_id`),
`authz.contexts.bootstrap_platform_staff`, `auth.credentials.set_password`
(so the passwords satisfy the real policy rather than bypassing it) and
`auth.email_verification.mark_verified`.

⚠️ **`mark_verified` is not optional.** `EMAIL_VERIFICATION_REQUIRED` defaults
true, so an account whose address is unconfirmed is answered **403
email_unverified** on everything but confirming and signing out. A seeded
account that could not sign in would be worse than no account.

⚠️ **superadmin reaches less than its name suggests, and that is correct.**
`platform_staff` is applied, so the account is genuinely staff — but the
Command Center's own capabilities live in `platform_capability_grants`, which
ships in `schema/platform_governance.sql` and is **not applied** on this
database. Until it is, this account sees the six sections the nine baseline
capabilities reach, and the rest stay correctly hidden. Applying that file is
the user's call, not this script's.

Passwords are printed, not stored here: the file that records them is written
by hand at the workspace root, outside both git repositories.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.auth import credentials, email_verification                      # noqa: E402
from Backend.authz import contexts                                            # noqa: E402
from Backend.authz.principal import ensure_personal_context                   # noqa: E402
from Backend.db import as_jsonb, db_cursor, execute, fetch_one                 # noqa: E402

#: Deliberately a reserved example domain (RFC 2606), so no address here can
#: ever be a real mailbox somebody receives mail at.
DOMAIN = "madhav.example"

#: Long enough for any sane policy, memorable enough to type by hand, and
#: distinct per account so a screenshot of one does not hand over the others.
ACCOUNTS: list[Dict[str, Any]] = [
    {
        "key": "test",
        "email": f"test@{DOMAIN}",
        "name": "Test Advocate",
        "password": "MadhavTest!2026",
        "shape": "personal",
        "reaches": "An ordinary personal workspace: matters, research, drafting, study.",
    },
    {
        "key": "org",
        "email": f"org@{DOMAIN}",
        "name": "Org Owner",
        "password": "MadhavOrg!2026",
        "shape": "firm",
        "firm_name": "Madhav Dev Firm",
        "reaches": "Owner of 'Madhav Dev Firm'. Organization-only settings are reachable: "
                   "Policies (client messaging switches), Integrations (webhooks), Members, Roles.",
    },
    {
        "key": "superadmin",
        "email": f"superadmin@{DOMAIN}",
        "name": "Platform Admin",
        "password": "MadhavAdmin!2026",
        "shape": "staff",
        # Two-factor is enrolled for real rather than switched off, because
        # flipping AUTH_DISABLED to false activates the staff-2FA gate:
        # `engine.staff_mfa_missing` is
        #     platform_require_2fa AND NOT auth_disabled AND NOT mfa_enabled
        # so while auth was disabled it was always false and staff "worked".
        # It now denies every `platform.*` capability -- MFA_REQUIRED, before
        # any grant is even considered. `PLATFORM_REQUIRE_2FA=false` would also
        # silence it, but that turns off a control that exists because platform
        # capabilities reach every customer. Enrolling is the honest fix, and
        # pyotp is already a dependency, so it costs nothing.
        "enrol_2fa": True,
        "reaches": "Platform staff (/command-center), with 2FA enrolled so the staff-MFA gate "
                   "is satisfied. Reaches the nine older platform capabilities, which answer to "
                   "the role alone; the ~48 newer ones need a named grant from "
                   "schema/platform_governance.sql, which is NOT applied, so those stay denied.",
    },
]


def _find(email: str) -> Optional[Dict[str, Any]]:
    return fetch_one(
        "SELECT id, user_uid::text AS user_uid, email, full_name, status "
        "FROM app_users WHERE lower(email) = lower(%s)",
        [email],
    )


def _create(email: str, name: str) -> Dict[str, Any]:
    rows = execute(
        """
        INSERT INTO app_users(email, full_name, auth_provider, auth_provider_uid, status, metadata)
        VALUES (%s, %s, 'password', %s, 'active', %s)
        RETURNING id, user_uid::text AS user_uid, email, full_name, status
        """,
        [email, name, email, as_jsonb({"source": "dev_accounts_seed"})],
        returning=True,
    )
    return rows[0]


def _revive(user_id: int) -> None:
    """A previously closed seed account is reopened rather than duplicated."""
    execute("UPDATE app_users SET status = 'active', updated_at = NOW() WHERE id = %s", [user_id])


def _confirm(user_id: int, email: str, organization_id: int) -> None:
    # commit=True matters: db_cursor does NOT commit by default, and an
    # uncommitted confirmation leaves the account unable to sign in.
    with db_cursor(commit=True) as cur:
        email_verification.mark_verified(cur, user_id, email, via="dev-seed",
                                         organization_id=organization_id)


def _firm_for(user_id: int, firm_name: str) -> int:
    """This account's own firm, created once.

    A new firm rather than a seat in the existing 'Krishna & Co': that firm is
    owned by the dev user and used by other fixtures, and a second owner on it
    would make "whose firm is this" ambiguous in exactly the screens this
    account exists to exercise. `create_firm` also seeds the firm's roles, so
    the member row gets a real `role_id` — a hand-written INSERT would not.
    """
    existing = fetch_one(
        """
        SELECT o.id FROM organizations o
          JOIN organization_members m ON m.organization_id = o.id
         WHERE o.org_type = 'firm' AND o.name = %s AND m.user_id = %s AND m.role = 'owner'
         LIMIT 1
        """,
        [firm_name, user_id],
    )
    if existing:
        return int(existing["id"])
    org = contexts.create_firm(user_id, firm_name)
    return int(org["id"])


def _enrol_2fa(user_id: int, email: str) -> Dict[str, Any]:
    """Enrol two-factor for real, the way the account screens would.

    `begin_enrolment` mints the secret, then the first code has to be verified
    before `totp_enabled` flips — an abandoned enrolment deliberately protects
    nothing. pyotp is already a dependency, so the code can be computed here
    instead of waiting for somebody to read a phone.

    **Re-running rotates the secret**, on purpose: the secret this prints is
    then always the live one, so the credentials file cannot quietly go stale.
    The old authenticator entry stops working — delete and re-add it.
    """
    import pyotp

    enrolment = credentials.begin_enrolment(user_id, email)
    secret = enrolment["secret"]
    backup = credentials.confirm_enrolment(user_id, pyotp.TOTP(secret).now())
    return {"secret": secret, "otpauth_uri": enrolment["otpauth_uri"], "backup_codes": backup}


def seed(show_only: bool = False) -> list[Dict[str, Any]]:
    report: list[Dict[str, Any]] = []
    for spec in ACCOUNTS:
        row = _find(spec["email"])
        state = "exists" if row else "missing"

        if show_only:
            report.append({**spec, "state": state,
                           "user_uid": (row or {}).get("user_uid"),
                           "status": (row or {}).get("status")})
            continue

        if not row:
            row = _create(spec["email"], spec["name"])
            state = "created"
        elif row.get("status") != "active":
            _revive(int(row["id"]))
            state = "reactivated"

        user_id = int(row["id"])
        # Every account gets a personal context: it is the fallback the app
        # falls back to, and `create_firm` does not replace it.
        org_id = ensure_personal_context(user_id, display_name=spec["name"])

        if spec["shape"] == "firm":
            org_id = _firm_for(user_id, spec["firm_name"])

        credentials.set_password(user_id, spec["password"])
        _confirm(user_id, spec["email"], org_id)

        if spec["shape"] == "staff":
            contexts.bootstrap_platform_staff([spec["email"]])

        totp: Optional[Dict[str, Any]] = None
        if spec.get("enrol_2fa"):
            totp = _enrol_2fa(user_id, spec["email"])

        staff = fetch_one("SELECT role FROM platform_staff WHERE user_id = %s", [user_id])
        report.append({
            **spec, "state": state, "user_id": user_id,
            "user_uid": row.get("user_uid"), "organization_id": org_id,
            "platform_staff": (staff or {}).get("role"), "totp": totp,
        })
    return report


def main() -> int:
    show = "--show" in sys.argv
    rows = seed(show_only=show)
    print()
    print("  account     email                             password            state")
    print("  " + "-" * 86)
    for r in rows:
        pw = "(unchanged)" if show else r["password"]
        print(f"  {r['key']:<11s} {r['email']:<33s} {pw:<19s} {r['state']}")
    print()
    for r in rows:
        extra = f"  [platform_staff: {r['platform_staff']}]" if r.get("platform_staff") else ""
        print(f"  {r['key']}: {r['reaches']}{extra}")
    print()
    for r in rows:
        if not r.get("totp"):
            continue
        t = r["totp"]
        print(f"  {r['key']} two-factor (enrolled, and required at sign-in):")
        print(f"    TOTP secret : {t['secret']}")
        print(f"    otpauth URI : {t['otpauth_uri']}")
        print(f"    backup codes: {', '.join(t['backup_codes'])}")
        print("    Add the secret to an authenticator app, or compute a code with:")
        print(f"      ../.venv/Scripts/python.exe -c \"import pyotp;print(pyotp.TOTP('{t['secret']}').now())\"")
        print("    Re-running this script rotates the secret; re-add it if you do.")
        print()
    if not show:
        print("  Sign-in needs AUTH_DISABLED=false in Backend/.env, and the backend restarted.")
        print("  Record these in DEV_ACCOUNTS.md at the workspace root (outside both repos).")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
