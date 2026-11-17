"""A self-cleaning enterprise fixture for the authorization suites.

    from authz_fixture import Fixture, Suite
    fx = Fixture()                         # cleanup registered with atexit too
    alice = fx.user("Alice")               # a user with a Personal context
    firm = fx.firm("Firm A", owner=alice)  # through the real create-organization path
    bob = fx.user("Bob"); fx.member(firm, bob, "junior_lawyer")
    m = fx.matter(firm, alice, "Sharma v State")       # alice becomes responsible
    fx.assign(firm, m, bob, "drafter")
    ...
    fx.cleanup()

Everything is created fresh per run — unique emails and names, no fixed ids —
and every row is removed afterwards, including the Personal contexts the
fixture users got, their audit events (through the transaction-scoped
maintenance hatch), outbox messages, external identities and uploaded files.
The real Personal context (the dev org) is never touched.

    python Backend/scratchpad/authz_fixture.py sweep    # remove leftovers of crashed runs
"""
from __future__ import annotations

import atexit
import os
import secrets
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001
        pass

from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, table_exists, to_jsonable  # noqa: E402

#: Every fixture email ends with this domain; `sweep` relies on it.
DOMAIN = "authz-fixture.madhav.test"
PASSWORD = "Fixture-pass-2024"


@dataclass
class U:
    id: int
    uid: str
    email: str
    name: str
    personal_id: int
    personal_uid: str


@dataclass
class Org:
    id: int
    uid: str
    name: str
    roles: dict[str, int] = field(default_factory=dict)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Fixture:
    def __init__(self) -> None:
        self.run = secrets.token_hex(4)
        self.users: list[U] = []
        self.orgs: list[Org] = []
        self.contracts: list[int] = []
        self._closed = False
        atexit.register(self.cleanup)

    # -- people and contexts ---------------------------------------------------

    def user(self, name: str, *, status: str = "active", password: bool = True,
             email: str | None = None) -> U:
        from Backend.authz.principal import ensure_personal_context

        # A caller may name the address (a suite that needs "the account that
        # did not exist a moment ago"); otherwise it is generated in the
        # fixture's own domain so `purge` can recognise it.
        email = (email or "").strip().lower() or             f"{name.lower().replace(' ', '.')}.{self.run}.{secrets.token_hex(2)}@{DOMAIN}"
        if not email.endswith(f"@{DOMAIN}"):
            raise RuntimeError(f"a fixture user must be in @{DOMAIN}, not {email!r}")
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO app_users (email, full_name, status, metadata) VALUES (%s, %s, %s, %s) "
                        "RETURNING id, user_uid::text AS uid",
                        [email, f"{name} {self.run}", status, as_jsonb({"fixture": "authz"})])
            row = cur.fetchone()
            if password:
                from Backend.auth.credentials import hash_password

                cur.execute("INSERT INTO user_credentials (user_id, password_hash, password_updated_at) "
                            "VALUES (%s, %s, NOW())", [row["id"], hash_password(PASSWORD)])
        personal = ensure_personal_context(int(row["id"]))
        puid = fetch_one("SELECT org_uid::text AS uid FROM organizations WHERE id = %s", [personal])["uid"]
        u = U(int(row["id"]), row["uid"], email, f"{name} {self.run}", personal, puid)
        self.users.append(u)
        return u

    def firm(self, name: str, *, owner: U) -> Org:
        from Backend.authz import contexts

        org = contexts.create_firm(owner.id, f"{name} {self.run}")
        roles = {r["key"]: int(r["id"]) for r in fetch_all(
            "SELECT id, key FROM authz_roles WHERE organization_id = %s", [org["id"]])}
        o = Org(int(org["id"]), org["uid"], org["name"], roles)
        self.orgs.append(o)
        return o

    def member(self, org: Org, user: U, role: str = "junior_lawyer", *, status: str = "active",
               seat: str = "active", ends_at: datetime | None = None, starts_at: datetime | None = None,
               profile_rules: dict | None = None) -> None:
        from Backend.authz.principal import bump_versions

        with db_cursor(commit=True) as cur:
            profile_id = None
            if profile_rules is not None:
                cur.execute("INSERT INTO authz_profiles (organization_id, key, name, rules) VALUES (%s, %s, %s, %s) "
                            "RETURNING id", [org.id, f"fx_{secrets.token_hex(3)}", "Fixture override",
                                             as_jsonb(profile_rules)])
                profile_id = cur.fetchone()["id"]
            cur.execute(
                """
                INSERT INTO organization_members (organization_id, user_id, role, role_id, profile_id, permissions,
                                                  status, seat_status, starts_at, ends_at)
                VALUES (%s, %s, %s, %s, %s, '{}'::jsonb, %s, %s, %s, %s)
                ON CONFLICT (organization_id, user_id) DO UPDATE
                    SET role_id = EXCLUDED.role_id, profile_id = EXCLUDED.profile_id, status = EXCLUDED.status,
                        seat_status = EXCLUDED.seat_status, starts_at = EXCLUDED.starts_at, ends_at = EXCLUDED.ends_at
                """,
                [org.id, user.id, "owner" if role == "owner" else ("admin" if role == "admin" else "member"),
                 org.roles[role], profile_id, status, seat, starts_at, ends_at],
            )
            bump_versions(cur, f"org:{org.id}", f"user:{user.id}")

    # -- the commercial layer -------------------------------------------------

    def plan(self, code: str = "individual_monthly", *, provider_plan_id: str | None = None) -> dict:
        """The seeded catalogue plan, with a provider reference for this mode.

        The catalogue itself is global and shared (seeded idempotently), so the
        fixture never creates or deletes a plan — it only ensures the provider
        mapping a subscription needs exists.
        """
        from Backend.authz import plans as plan_catalogue
        from Backend.billing import provider as provider_mod

        with db_cursor(commit=True) as cur:
            plan_catalogue.seed(cur)
            cur.execute(
                """
                SELECT v.id, v.amount_paise, v.currency, v.per_seat, v.min_seats, c.plan_code
                FROM plan_versions v JOIN plan_catalogue c ON c.id = v.plan_id
                WHERE c.plan_code = %s AND v.status = 'active'
                """,
                [code],
            )
            version = dict(cur.fetchone())
            cur.execute(
                """
                INSERT INTO plan_provider_refs (plan_version_id, provider, mode, provider_plan_id)
                VALUES (%s, 'razorpay', %s, %s)
                ON CONFLICT (plan_version_id, provider, mode) DO UPDATE
                    SET provider_plan_id = EXCLUDED.provider_plan_id
                """,
                [version["id"], provider_mod.mode(), provider_plan_id or f"plan_fx_{code}"],
            )
        return version

    def entitle(self, org: Org, code: str = "free", *, seats: int | None = None,
                billing_status: str | None = "active", document: dict | None = None) -> dict:
        """Put a context on a plan, the same way the product does."""
        from Backend.authz import entitlements

        with db_cursor(commit=True) as cur:
            ent = entitlements.apply(cur, org.id, plan_code=code, source="platform",
                                     reason="fixture", seats=seats, billing_status=billing_status,
                                     document=document)
        return ent.as_dict()

    def subscription(self, org: Org, *, code: str = "individual_monthly", status: str = "active",
                     quantity: int = 1, provider_subscription_id: str | None = None,
                     period_days: int = 30, apply_entitlement: bool = True) -> dict:
        """A subscription row in a chosen state, with its entitlement applied."""
        from Backend.authz import entitlements
        from Backend.billing import provider as provider_mod

        version = self.plan(code)
        sub_id = provider_subscription_id or f"sub_fx_{secrets.token_hex(5)}"
        now = _now()
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO billing_subscriptions (organization_id, plan_version_id, provider, mode,
                                                   provider_subscription_id, status, quantity,
                                                   current_period_start, current_period_end)
                VALUES (%s, %s, 'razorpay', %s, %s, %s, %s, %s, %s)
                RETURNING id, subscription_uid::text AS uid
                """,
                [org.id, version["id"], provider_mod.mode(), sub_id, status, quantity,
                 now, now + timedelta(days=period_days)],
            )
            row = dict(cur.fetchone())
            if apply_entitlement:
                entitlements.apply(cur, org.id, plan_code=version["plan_code"],
                                   plan_version_id=int(version["id"]), source="self_serve",
                                   source_id=int(row["id"]), reason="fixture subscription",
                                   billing_status=status, seats=quantity,
                                   period_end=now + timedelta(days=period_days))
        return {**row, "provider_subscription_id": sub_id, "plan_version_id": int(version["id"]),
                "amount_paise": int(version["amount_paise"]), "quantity": quantity,
                "plan_code": version["plan_code"]}

    def contract(self, org: Org | None, *, name: str = "Contracted firm", status: str = "active",
                 seat_limit: int | None = 20, features: list[str] | None = None,
                 allowances: list[str] | None = None) -> dict:
        """An enterprise contract, optionally not yet attached to an organization."""
        from Backend.authz import registry

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO commercial_contracts (organization_id, organization_name, contract_ref, status,
                                                  seat_limit, enabled_features, enabled_allowances,
                                                  billing_frequency, start_date)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'annual', CURRENT_DATE)
                RETURNING id, contract_uid::text AS uid
                """,
                [org.id if org else None, f"{name} {self.run}", f"FX-{secrets.token_hex(4).upper()}", status,
                 seat_limit, list(features or registry.FEATURES), list(allowances or registry.ALLOWANCES)],
            )
            row = dict(cur.fetchone())
        self.contracts.append(int(row["id"]))
        return row

    def seat_limit(self, org: Org, limit: int | None) -> None:
        from Backend.authz.principal import bump_versions

        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE organizations SET seat_limit = %s WHERE id = %s", [limit, org.id])
            bump_versions(cur, f"org:{org.id}")

    def lifecycle(self, org: Org, state: str) -> None:
        from Backend.authz.principal import bump_versions

        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE organizations SET lifecycle_state = %s, lifecycle_changed_at = NOW() "
                        "WHERE id = %s", [state, org.id])
            bump_versions(cur, f"org:{org.id}")

    def invitation(self, org: Org, email: str, *, role: str = "junior_lawyer", status: str = "pending",
                   expires_in_days: float = 7) -> dict:
        """A pending invitation — which holds a seat, so seat tests need one."""
        import hashlib

        token = secrets.token_urlsafe(24)
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO org_invitations (organization_id, email, token_hash, role_id, team_ids, expires_at,
                                             status, created_by)
                VALUES (%s, %s, %s, %s, '{}', %s, %s, %s)
                RETURNING id, invitation_uid::text AS uid
                """,
                [org.id, email.lower(), hashlib.sha256(token.encode()).hexdigest(), org.roles[role],
                 _now() + timedelta(days=expires_in_days), status, self.owner_of(org).id],
            )
            row = dict(cur.fetchone())
        return {**row, "token": token, "email": email.lower()}

    def set_member(self, org: Org, user: U, **fields: Any) -> None:
        from Backend.authz.principal import bump_versions

        sets = ", ".join(f"{k} = %s" for k in fields)
        with db_cursor(commit=True) as cur:
            cur.execute(f"UPDATE organization_members SET {sets} WHERE organization_id = %s AND user_id = %s",
                        [*fields.values(), org.id, user.id])
            bump_versions(cur, f"org:{org.id}", f"user:{user.id}")

    def team(self, org: Org, name: str, members: list[U] = ()) -> dict:
        from Backend.authz.principal import bump_versions

        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO teams (organization_id, name) VALUES (%s, %s) "
                        "RETURNING id, team_uid::text AS uid", [org.id, f"{name} {self.run}"])
            team = dict(cur.fetchone())
            for u in members:
                cur.execute("INSERT INTO team_members (team_id, user_id, organization_id) VALUES (%s, %s, %s)",
                            [team["id"], u.id, org.id])
            bump_versions(cur, f"org:{org.id}")
        return team

    # -- resources ---------------------------------------------------------------

    def matter(self, org_id: int | Org, creator: U, title: str = "Matter", *,
               classification: str = "internal", status: str = "active", assign_creator: bool = True):
        from Backend.authz import resources as res
        from Backend.authz.admin import assign_creator as make_responsible

        oid = org_id.id if isinstance(org_id, Org) else org_id
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO workspace_matters (organization_id, created_by_user_id, title, status, "
                        "classification, case_number) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                        [oid, creator.id, f"{title} {self.run}", status, classification,
                         f"FX/{secrets.token_hex(3)}"])
            mid = int(cur.fetchone()["id"])
            if assign_creator:
                make_responsible(cur, oid, mid, creator.id)
        return res.matter(id=mid)

    def document(self, org_id: int | Org, creator: U, *, matter=None, feature: str = "documents",
                 classification: str = "internal", text: str = "Fixture document text.",
                 file_bytes: bytes | None = b"%PDF-1.4 fixture", mime: str = "application/pdf",
                 deleted: bool = False):
        from Backend.authz import resources as res
        from Backend.config import get_settings

        oid = org_id.id if isinstance(org_id, Org) else org_id
        path = None
        if file_bytes is not None:
            folder = get_settings().storage_path / "uploads" / str(oid)
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"authz-fixture-{self.run}-{secrets.token_hex(4)}.pdf"
            path.write_bytes(file_bytes)
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO workspace_documents (organization_id, matter_id, uploaded_by_user_id, document_type, title,
                                                 file_name, mime_type, file_size_bytes, storage_path, storage_hash,
                                                 extracted_text, extraction_status, is_deleted, classification, feature)
                VALUES (%s, %s, %s, 'other', %s, %s, %s, %s, %s, 'fixture', %s, 'completed', %s, %s, %s)
                RETURNING id
                """,
                [oid, matter.id if matter else None, creator.id, f"Doc {self.run}", "fixture.pdf", mime,
                 len(file_bytes or b""), str(path) if path else None, text, deleted, classification, feature],
            )
            did = int(cur.fetchone()["id"])
            cur.execute("INSERT INTO workspace_document_chunks (document_id, organization_id, matter_id, chunk_index, "
                        "chunk_text) VALUES (%s, %s, %s, 0, %s)", [did, oid, matter.id if matter else None, text])
        return res.document(id=did, include_deleted=True)

    def artifact(self, org_id: int | Org, creator: U, *, matter=None, classification: str = "internal",
                 content: str = "Fixture draft body.", workflow_state: str = "draft", session=None):
        from Backend.authz import resources as res

        oid = org_id.id if isinstance(org_id, Org) else org_id
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO workspace_artifacts (organization_id, matter_id, session_id, created_by_user_id,
                                                 artifact_type, title, content, status, classification,
                                                 workflow_state, metadata)
                VALUES (%s, %s, %s, %s, 'draft', %s, %s, 'draft', %s, %s, '{}'::jsonb) RETURNING id
                """,
                [oid, matter.id if matter else None, session.id if session else None, creator.id,
                 f"Draft {self.run}", content, classification, workflow_state],
            )
            aid = int(cur.fetchone()["id"])
        return res.artifact(id=aid)

    def session(self, org_id: int | Org, user: U, *, matter=None, classification: str = "internal"):
        from Backend.authz import resources as res

        oid = org_id.id if isinstance(org_id, Org) else org_id
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO workspace_sessions (organization_id, matter_id, user_id, title, session_type, "
                        "status, classification, metadata) VALUES (%s, %s, %s, %s, 'research', 'active', %s, "
                        "'{}'::jsonb) RETURNING id",
                        [oid, matter.id if matter else None, user.id, f"Session {self.run}", classification])
            sid = int(cur.fetchone()["id"])
            cur.execute("INSERT INTO workspace_messages (session_id, organization_id, user_id, role, content) "
                        "VALUES (%s, %s, %s, 'user', %s)", [sid, oid, user.id, f"secret question {self.run}"])
        return res.session(id=sid)

    def event(self, org_id: int | Org, creator: U, *, matter=None, classification: str = "internal"):
        from Backend.authz import resources as res

        oid = org_id.id if isinstance(org_id, Org) else org_id
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO workspace_events (organization_id, matter_id, created_by_user_id, title, "
                        "starts_at, classification) VALUES (%s, %s, %s, %s, NOW() + INTERVAL '1 day', %s) "
                        "RETURNING event_uid::text AS uid",
                        [oid, matter.id if matter else None, creator.id, f"Event {self.run}", classification])
            uid = cur.fetchone()["uid"]
        return res.event(uid)

    # -- access ------------------------------------------------------------------

    def assign(self, org: Org, matter, subject, role: str = "drafter", *, features: list[str] | None = None,
               ends_at: datetime | None = None, starts_at: datetime | None = None, status: str = "active",
               profile_rules: dict | None = None) -> str:
        from Backend.authz.principal import bump_versions

        subject_type, subject_id = ("team", subject["id"]) if isinstance(subject, dict) else ("user", subject.id)
        with db_cursor(commit=True) as cur:
            profile_id = None
            if profile_rules is not None:
                cur.execute("INSERT INTO authz_profiles (organization_id, key, name, rules) VALUES (%s, %s, %s, %s) "
                            "RETURNING id", [org.id, f"fx_{secrets.token_hex(3)}", "Assignment override",
                                             as_jsonb(profile_rules)])
                profile_id = cur.fetchone()["id"]
            cur.execute(
                """
                INSERT INTO matter_assignments (organization_id, matter_id, subject_type, subject_id, assignment_role,
                                                profile_id, scope, status, starts_at, ends_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()), %s)
                RETURNING assignment_uid::text AS uid
                """,
                [org.id, matter.id, subject_type, subject_id, role, profile_id,
                 as_jsonb({"features": features}) if features else None, status, starts_at, ends_at],
            )
            uid = cur.fetchone()["uid"]
            bump_versions(cur, f"org:{org.id}")
        return uid

    def grant(self, org: Org, subject, *, effect: str = "allow", verbs: list[str] = ("view",),
              scope_type: str = "resource", matter=None, feature: str | None = None, resource=None,
              clearance: str | None = None, expires_at: datetime | None = None,
              starts_at: datetime | None = None) -> str:
        from Backend.authz.principal import bump_versions

        if isinstance(subject, dict):
            subject_type, subject_id = subject.get("type", "team"), subject["id"]
        else:
            subject_type, subject_id = "user", subject.id
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO authz_grants (organization_id, subject_type, subject_id, scope_type, matter_id, feature,
                                          resource_type, resource_id, verbs, effect, clearance, starts_at, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()), %s)
                RETURNING grant_uid::text AS uid
                """,
                [org.id, subject_type, subject_id, scope_type,
                 matter.id if matter is not None else None, feature,
                 resource.type if resource is not None else None, resource.id if resource is not None else None,
                 list(verbs), effect, clearance, starts_at, expires_at],
            )
            uid = cur.fetchone()["uid"]
            bump_versions(cur, f"org:{org.id}")
        return uid

    def wall(self, org: Org, *, members: list, matter=None, resource=None) -> str:
        from Backend.authz.principal import bump_versions

        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO ethical_walls (organization_id, scope_type, matter_id, resource_type, resource_id, "
                        "title) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, wall_uid::text AS uid",
                        [org.id, "matter" if matter is not None else "resource",
                         matter.id if matter is not None else None,
                         resource.type if resource is not None else None,
                         resource.id if resource is not None else None, f"Wall {self.run}"])
            wall = dict(cur.fetchone())
            for m in members:
                st, sid = ("team", m["id"]) if isinstance(m, dict) else ("user", m.id)
                cur.execute("INSERT INTO ethical_wall_members (wall_id, organization_id, subject_type, subject_id) "
                            "VALUES (%s, %s, %s, %s)", [wall["id"], org.id, st, sid])
            bump_versions(cur, f"org:{org.id}")
        return wall["uid"]

    def policy(self, org: Org, **changes: Any) -> None:
        from Backend.authz import admin

        admin_user = self.owner_of(org)
        admin.update_policy(self.principal(admin_user, org), changes, reason="fixture")

    def owner_of(self, org: Org) -> U:
        row = fetch_one("SELECT m.user_id FROM organization_members m JOIN authz_roles r ON r.id = m.role_id "
                        "WHERE m.organization_id = %s AND r.key = 'owner' AND m.status = 'active' LIMIT 1", [org.id])
        return next(u for u in self.users if u.id == int(row["user_id"]))

    def platform_staff(self, user: U, role: str = "staff", *, two_factor: bool = True) -> None:
        """Make `user` Madhav.ai staff. Staff need two-factor before a platform
        capability answers, so the fixture gives them one unless a suite is
        testing its absence (`two_factor=False`). Fixture sessions are minted
        directly (`login`), so the secret is never used to sign in."""
        from Backend.authz.principal import bump_versions

        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO platform_staff (user_id, role) VALUES (%s, %s) ON CONFLICT (user_id) "
                        "DO UPDATE SET role = EXCLUDED.role", [user.id, role])
            cur.execute(
                "INSERT INTO user_credentials (user_id, totp_enabled, totp_secret, totp_confirmed_at) "
                "VALUES (%s, %s, %s, CASE WHEN %s THEN NOW() END) ON CONFLICT (user_id) DO UPDATE "
                "SET totp_enabled = EXCLUDED.totp_enabled, totp_secret = EXCLUDED.totp_secret, "
                "totp_confirmed_at = EXCLUDED.totp_confirmed_at",
                [user.id, two_factor, "FIXTUREFIXTUREFI" if two_factor else None, two_factor])
            bump_versions(cur, f"user:{user.id}")

    # -- principals and sessions ----------------------------------------------------

    @staticmethod
    def principal(user: U, org: Org | int | None = None):
        from Backend.authz.principal import user_principal

        oid = user.personal_id if org is None else (org.id if isinstance(org, Org) else org)
        return user_principal(user.id, oid)

    @staticmethod
    def login(user: U, org: Org | int | None = None) -> str:
        """A real session cookie value for HTTP suites."""
        from Backend.auth.sessions import create_session

        oid = user.personal_id if org is None else (org.id if isinstance(org, Org) else org)
        token, _ = create_session(user.id, oid, user_agent="authz-fixture")
        return token

    @staticmethod
    def outbox(recipient: str, kind: str | None = None) -> list[dict]:
        sql = "SELECT kind, subject, body, status FROM outbound_messages WHERE recipient = %s"
        params: list = [recipient]
        if kind:
            sql += " AND kind = %s"
            params.append(kind)
        return fetch_all(sql + " ORDER BY id", params)

    def external_email(self, name: str = "client") -> str:
        return f"{name}.{self.run}.{secrets.token_hex(2)}@{DOMAIN}"

    def adopt(self, email: str) -> U:
        """Take charge of an account a suite created through the API (registration),
        so cleanup removes it like one this fixture made — even after the product
        has erased it and its address no longer says whose it was."""
        if not email.lower().endswith(f"@{DOMAIN}"):
            raise RuntimeError(f"a fixture user must be in @{DOMAIN}, not {email!r}")
        row = fetch_one("SELECT id, user_uid::text AS uid, full_name FROM app_users WHERE lower(email) = %s",
                        [email.lower()])
        if row is None:
            raise RuntimeError(f"no account for {email}")
        known = next((u for u in self.users if u.id == int(row["id"])), None)
        if known is not None:
            return known
        personal = fetch_one("SELECT id, org_uid::text AS uid FROM organizations WHERE org_type = 'individual' "
                             "AND owner_user_id = %s", [row["id"]]) or {}
        u = U(int(row["id"]), row["uid"], email.lower(), row.get("full_name") or "", int(personal.get("id") or 0),
              personal.get("uid") or "")
        self.users.append(u)
        return u

    @staticmethod
    def email_code(email: str) -> str | None:
        """The newest confirmation code mailed to an address (it is only ever in the outbox)."""
        import re

        row = fetch_one("SELECT body FROM outbound_messages WHERE recipient = %s AND kind = 'email_verification' "
                        "ORDER BY id DESC LIMIT 1", [email.lower()])
        m = re.search(r"code is (\d{6})", (row or {}).get("body") or "")
        return m.group(1) if m else None

    # -- cleanup ----------------------------------------------------------------------

    def cleanup(self) -> None:
        if self._closed:
            return
        self._closed = True
        purge(user_ids=[u.id for u in self.users], org_ids=[o.id for o in self.orgs], run=self.run,
              contract_ids=list(self.contracts), erased=[u.id for u in self.users])
        from Backend.authz.entitlements import clear_cache as clear_entitlements
        from Backend.authz.principal import clear_cache

        clear_cache()
        clear_entitlements()


def purge(*, user_ids: list[int], org_ids: list[int], run: str | None,
          contract_ids: list[int] | None = None, erased: list[int] | None = None) -> dict:
    """Remove fixture users, their Personal contexts, fixture firms and every
    row hanging off them. Refuses to touch anything that is not a fixture.

    `erased` names users the caller made as fixtures and then had deleted
    through the product: account erasure replaces the address, so they no
    longer look like fixtures. Only a row that now carries the erasure
    placeholder is accepted on that say-so.
    """
    if user_ids:
        foreign = fetch_all(
            "SELECT id FROM app_users WHERE id = ANY(%s) AND email NOT LIKE %s "
            "AND NOT (id = ANY(%s) AND email LIKE 'deleted-%%@deleted.invalid')",
            [user_ids, f"%@{DOMAIN}", list(erased or [])])
        if foreign:
            raise RuntimeError(f"refusing to purge non-fixture users {foreign}")
    personal = [int(r["id"]) for r in fetch_all(
        "SELECT id FROM organizations WHERE org_type = 'individual' AND owner_user_id = ANY(%s)", [user_ids])]
    orgs = sorted(set(org_ids) | set(personal))
    if orgs:
        foreign = fetch_all(
            "SELECT o.id FROM organizations o WHERE o.id = ANY(%s) AND NOT ("
            " (o.org_type = 'individual' AND o.owner_user_id = ANY(%s))"
            " OR (o.org_type = 'firm' AND o.metadata->>'created_by_user_id' IS NOT NULL"
            "     AND (o.metadata->>'created_by_user_id')::bigint = ANY(%s)))",
            [orgs, user_ids, user_ids])
        if foreign:
            raise RuntimeError(f"refusing to purge non-fixture organizations {foreign}")
    from Backend.config import get_settings

    with db_cursor(commit=True) as cur:
        cur.execute("SET LOCAL madhav.audit_maintenance = 'on'")
        cur.execute("SELECT id, request_id, workflow_id FROM orch_jobs WHERE organization_id = ANY(%s)", [orgs])
        jobs = [dict(r) for r in cur.fetchall()]
        job_ids = [j["id"] for j in jobs]
        cur.execute("SELECT id FROM orch_requests WHERE organization_id = ANY(%s)", [orgs])
        req_ids = [r["id"] for r in cur.fetchall()]
        # Outbox before jobs: the relay locks an outbox row and then its job, so
        # a cascade from the job is the reverse order and can deadlock with it.
        cur.execute("DELETE FROM orch_outbox WHERE job_id = ANY(%s)", [job_ids])
        cur.execute("DELETE FROM orch_queue_items WHERE job_id = ANY(%s)", [job_ids])
        cur.execute("DELETE FROM ai_provenance WHERE job_id = ANY(%s) OR organization_id = ANY(%s)", [job_ids, orgs])
        cur.execute("UPDATE orch_requests SET workflow_id = NULL WHERE id = ANY(%s)", [req_ids])
        cur.execute("DELETE FROM orch_jobs WHERE id = ANY(%s)", [job_ids])
        cur.execute("DELETE FROM orch_workflows WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM orch_requests WHERE id = ANY(%s)", [req_ids])
        cur.execute("DELETE FROM research_load_events WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM audit_events WHERE organization_id = ANY(%s)", [orgs])
        # Fixture actions recorded in chains the fixture does not own (the
        # platform context): removable only as the chain's tail, or the chain
        # would no longer verify. Anything else stays, as audit should.
        cur.execute("SELECT DISTINCT COALESCE(organization_id, 0) AS o FROM audit_events "
                    "WHERE actor_id = ANY(%s) OR target_user_id = ANY(%s)", [user_ids, user_ids])
        for chain in [r["o"] for r in cur.fetchall()]:
            cur.execute(
                """
                DELETE FROM audit_events e WHERE COALESCE(e.organization_id, 0) = %s
                  AND (e.actor_id = ANY(%s) OR e.target_user_id = ANY(%s))
                  AND NOT EXISTS (SELECT 1 FROM audit_events later
                                  WHERE COALESCE(later.organization_id, 0) = %s AND later.id > e.id
                                    AND NOT (COALESCE(later.actor_id, -1) = ANY(%s)
                                             OR COALESCE(later.target_user_id, -1) = ANY(%s)))
                """,
                [chain, user_ids, user_ids, chain, user_ids, user_ids])
        # External recipients created by this run, and what was sent to them.
        cur.execute("SELECT id FROM external_identities WHERE email_normalized LIKE %s",
                    [f"%.{run}.%@{DOMAIN}" if run else f"%@{DOMAIN}"])
        identities = [r["id"] for r in cur.fetchall()]
        cur.execute("DELETE FROM audit_events WHERE (metadata->>'external_identity_id')::bigint = ANY(%s)",
                    [identities])
        cur.execute("DELETE FROM resource_shares WHERE organization_id = ANY(%s) OR external_identity_id = ANY(%s)",
                    [orgs, identities])
        cur.execute("DELETE FROM external_identities WHERE id = ANY(%s)", [identities])
        cur.execute("DELETE FROM outbound_messages WHERE organization_id = ANY(%s) OR recipient LIKE %s",
                    [orgs, f"%.{run}.%@{DOMAIN}" if run else f"%@{DOMAIN}"])
        # The commercial layer, before the organization cascade. The plan
        # catalogue itself is global and seeded, so it is never purged — only
        # what a fixture run attached to its own organizations.
        cur.execute("SELECT id FROM billing_subscriptions WHERE organization_id = ANY(%s)", [orgs])
        sub_ids = [int(r["id"]) for r in cur.fetchall()]
        cur.execute("DELETE FROM billing_events WHERE subscription_id = ANY(%s) "
                    "OR (%s IS NOT NULL AND provider_event_id LIKE %s)",
                    [sub_ids, run, f"%{run}%"])
        cur.execute("DELETE FROM billing_payments WHERE organization_id = ANY(%s) OR subscription_id = ANY(%s)",
                    [orgs, sub_ids])
        cur.execute("DELETE FROM billing_subscriptions WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM billing_customers WHERE organization_id = ANY(%s)", [orgs])
        # A contract can exist before its organization does (that is what
        # provisioning reads), so it is also matched by the run stamped into
        # its name — otherwise an unattached one outlives the purge and trips
        # every later suite's leftovers check.
        contract_where = "organization_id = ANY(%s) OR id = ANY(%s) OR organization_name LIKE %s"
        contract_params = [orgs, contract_ids or [-1], f"%{run}%" if run else "::none::"]
        cur.execute(f"DELETE FROM contract_events WHERE contract_id IN "
                    f"(SELECT id FROM commercial_contracts WHERE {contract_where})", contract_params)
        cur.execute(f"DELETE FROM commercial_contracts WHERE {contract_where}", contract_params)
        cur.execute("DELETE FROM enterprise_enquiries WHERE organization_id = ANY(%s) OR requested_by = ANY(%s)",
                    [orgs, user_ids])
        cur.execute("SELECT id FROM provisioning_runs WHERE organization_id = ANY(%s) OR requested_by = ANY(%s)",
                    [orgs, user_ids])
        run_ids = [int(r["id"]) for r in cur.fetchall()]
        cur.execute("DELETE FROM provisioning_items WHERE run_id = ANY(%s)", [run_ids])
        cur.execute("DELETE FROM provisioning_steps WHERE run_id = ANY(%s)", [run_ids])
        cur.execute("DELETE FROM provisioning_runs WHERE id = ANY(%s)", [run_ids])
        # Support access, retention and holds, before the organization cascade.
        cur.execute("SELECT id FROM support_grants WHERE organization_id = ANY(%s) OR requested_by = ANY(%s)",
                    [orgs, user_ids])
        support_ids = [int(r["id"]) for r in cur.fetchall()]
        cur.execute("DELETE FROM support_access_events WHERE grant_id = ANY(%s)", [support_ids])
        cur.execute("DELETE FROM support_grants WHERE id = ANY(%s)", [support_ids])
        cur.execute("DELETE FROM legal_hold_items WHERE hold_id IN "
                    "(SELECT id FROM legal_holds WHERE organization_id = ANY(%s))", [orgs])
        cur.execute("UPDATE workspace_matters SET legal_hold_id = NULL, legal_hold_until = NULL "
                    "WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM legal_holds WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM deletion_requests WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM retention_states WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM purge_tombstones WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM org_entitlement_versions WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM org_entitlements WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM notification_reads WHERE user_id = ANY(%s)", [user_ids])
        cur.execute("DELETE FROM platform_staff WHERE user_id = ANY(%s)", [user_ids])
        cur.execute("DELETE FROM authz_versions WHERE scope = ANY(%s)",
                    [[f"org:{o}" for o in orgs] + [f"user:{u}" for u in user_ids]])
        # Assignments and grants reference profiles; clear them before the org cascade.
        cur.execute("DELETE FROM matter_assignments WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM authz_grants WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM org_invitations WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("UPDATE organization_members SET role_id = NULL, profile_id = NULL "
                    "WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM organization_members WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM authz_roles WHERE organization_id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM organizations WHERE id = ANY(%s)", [orgs])
        cur.execute("DELETE FROM app_users WHERE id = ANY(%s)", [user_ids])
    uploads = get_settings().storage_path / "uploads"
    for oid in orgs:
        shutil.rmtree(uploads / str(oid), ignore_errors=True)
    return {"users": len(user_ids), "organizations": len(orgs)}


def sweep() -> dict:
    """Remove everything any fixture run left behind (a crashed run)."""
    users = [int(r["id"]) for r in fetch_all("SELECT id FROM app_users WHERE email LIKE %s", [f"%@{DOMAIN}"])]
    firms = [int(r["id"]) for r in fetch_all(
        "SELECT id FROM organizations WHERE org_type = 'firm' AND metadata->>'created_by_user_id' IS NOT NULL "
        "AND (metadata->>'created_by_user_id')::bigint = ANY(%s)", [users])]
    return purge(user_ids=users, org_ids=firms, run=None)


def leftovers() -> dict:
    return {
        "users": fetch_one("SELECT count(*) AS n FROM app_users WHERE email LIKE %s", [f"%@{DOMAIN}"])["n"],
        # The commercial rows a fixture run can leave behind. Each is matched by
        # the fixture's own prefix, so real customer data is never counted here.
        "subscriptions": fetch_one(
            "SELECT count(*) AS n FROM billing_subscriptions WHERE provider_subscription_id LIKE %s",
            ["sub_fx_%"])["n"],
        "contracts": fetch_one(
            "SELECT count(*) AS n FROM commercial_contracts WHERE contract_ref LIKE %s", ["FX-%"])["n"],
        "provisioning": fetch_one(
            "SELECT count(*) AS n FROM provisioning_runs WHERE idempotency_key LIKE %s", ["fx-%"])["n"],
        "support_grants": fetch_one(
            "SELECT count(*) AS n FROM support_grants g JOIN app_users u ON u.id = g.requested_by "
            "WHERE u.email LIKE %s", [f"%@{DOMAIN}"])["n"],
        "legal_holds": fetch_one(
            "SELECT count(*) AS n FROM legal_holds h JOIN app_users u ON u.id = h.placed_by "
            "WHERE u.email LIKE %s", [f"%@{DOMAIN}"])["n"],
        "retention_rows": fetch_one(
            "SELECT count(*) AS n FROM retention_states r JOIN app_users u ON u.id = r.scheduled_by "
            "WHERE u.email LIKE %s", [f"%@{DOMAIN}"])["n"],
        "deletion_requests": fetch_one(
            "SELECT count(*) AS n FROM deletion_requests d JOIN app_users u ON u.id = d.requested_by "
            "WHERE u.email LIKE %s", [f"%@{DOMAIN}"])["n"],
        "billing_events": fetch_one(
            "SELECT count(*) AS n FROM billing_events WHERE provider_event_id LIKE %s",
            ["evt_fx_%"])["n"],
        "identities": fetch_one("SELECT count(*) AS n FROM external_identities WHERE email_normalized LIKE %s",
                                [f"%@{DOMAIN}"])["n"],
        "messages": fetch_one("SELECT count(*) AS n FROM outbound_messages WHERE recipient LIKE %s",
                              [f"%@{DOMAIN}"])["n"],
        "email_verifications": fetch_one(
            "SELECT count(*) AS n FROM email_verifications v JOIN app_users u ON u.id = v.user_id "
            "WHERE u.email LIKE %s OR v.email LIKE %s", [f"%@{DOMAIN}", f"%@{DOMAIN}"])["n"],
        "account_deletions": fetch_one(
            "SELECT count(*) AS n FROM account_deletions d JOIN app_users u ON u.id = d.user_id "
            "WHERE u.email LIKE %s", [f"%@{DOMAIN}"])["n"],
    }


class Suite:
    """Minimal PASS/FAIL reporter matching the other scratchpad suites."""

    def __init__(self, name: str):
        self.name = name
        self.passed = 0
        self.failed = 0
        self.failures: list[str] = []
        print(f"== {name} ==")

    def section(self, title: str) -> None:
        print(f"\n{title}")

    def check(self, name: str, ok: bool, detail: Any = "") -> bool:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail not in ("", None) else ""))
        if ok:
            self.passed += 1
        else:
            self.failed += 1
            self.failures.append(name)
        return bool(ok)

    @staticmethod
    def raises(fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            return exc
        return None

    def finish(self, fx: Fixture | None = None) -> None:
        if fx is not None:
            try:
                fx.cleanup()
                left = leftovers()
                self.check("fixture cleanup left nothing behind", not any(left.values()), left)
            except Exception as exc:  # noqa: BLE001
                self.check("fixture cleanup", False, f"{type(exc).__name__}: {exc}")
        print()
        if self.failed:
            print(f"{self.failed} FAILED, {self.passed} passed")
            for n in self.failures:
                print(f"   - {n}")
            sys.stdout.flush()
            os._exit(1)
        print(f"ALL PASS ({self.passed} passed)")
        sys.stdout.flush()
        os._exit(0)


def in_hours(h: float) -> datetime:
    return _now() + timedelta(hours=h)


def seed_ui() -> dict:
    """A scenario for the browser suites, left in place until `purge <run>`.

    Firm A: alice (owner), gina (admin), bob (junior, assigned to M1), carol
    (intern, assigned to M1), dave (partner, walled out of M1). Firm B: erin.
    Pat is Personal-only. A client-shareable draft in M1 is shared with an
    external address. Sessions are real; tokens are returned for cookies.
    """
    from Backend.sharing import service as sharing

    fx = Fixture()
    fx._closed = True          # the browser suite purges explicitly
    alice, gina, bob, carol, dave, erin, pat = (fx.user(n) for n in
                                                ("Alice", "Gina", "Bob", "Carol", "Dave", "Erin", "Pat"))
    firm_a = fx.firm("Chambers A", owner=alice)
    firm_b = fx.firm("Chambers B", owner=erin)
    fx.member(firm_a, gina, "admin")
    fx.member(firm_a, bob, "junior_lawyer")
    fx.member(firm_a, carol, "intern")
    fx.member(firm_a, dave, "partner")
    m1 = fx.matter(firm_a, alice, "Sharma v State")
    m2 = fx.matter(firm_a, alice, "Unassigned matter")
    mb = fx.matter(firm_b, erin, "Other firm matter")
    for u in (bob, carol, dave):
        fx.assign(firm_a, m1, u, "drafter")
    fx.wall(firm_a, matter=m1, members=[dave])
    doc = fx.document(firm_a, alice, matter=m1)
    art = fx.artifact(firm_a, alice, matter=m1, classification="client_shareable",
                      content="<h2>Grounds</h2><p>The applicant is <strong>innocent</strong>.</p>"
                              "<script>window.__pwned = true</script><p>End.</p>")
    art_internal = fx.artifact(firm_a, alice, matter=m1)
    recipient = fx.external_email("client")
    share = sharing.create_share(fx.principal(alice, firm_a), resource_type="artifact", resource_uid=art.uid,
                                 email=recipient, verbs=["view", "comment", "download"], message="Please review")
    users = {"alice": alice, "gina": gina, "bob": bob, "carol": carol, "dave": dave, "erin": erin, "pat": pat}
    orgs = {"alice": firm_a, "gina": firm_a, "bob": firm_a, "carol": firm_a, "dave": firm_a, "erin": firm_b}
    return {
        "run": fx.run,
        "firm_a": {"uid": firm_a.uid, "name": firm_a.name},
        "firm_b": {"uid": firm_b.uid, "name": firm_b.name},
        "users": {k: {"uid": u.uid, "email": u.email, "name": u.name, "personal_uid": u.personal_uid,
                      "token": Fixture.login(u, orgs.get(k)), "personal_token": Fixture.login(u)}
                  for k, u in users.items()},
        "matters": {"m1": m1.uid, "m2": m2.uid, "mb": mb.uid},
        "document": doc.uid,
        "artifact": art.uid,
        "artifact_internal": art_internal.uid,
        "share": {"uid": share["uid"], "token": share["link"].rsplit("/", 1)[1], "recipient": recipient},
    }


def seed_commercial() -> dict:
    """A commercial scenario for the browser suites, left until `purge <run>`.

    * **Chambers Billing** (alice, owner) — a firm on `firm_trial` with room to
      grow, so the billing and seats screens have something true to show.
    * **Chambers Full** (fiona, owner) — every seat taken, so the ceiling notice
      is real rather than mocked.
    * **Chambers Restricted** (rhea, owner) — read-only because its subscription
      is suspended. This is the case the whole limit policy exists for: the work
      is all there, reading and export still work, new work is blocked.
    * **pat** — Personal-only on `free`, with the provider reference an upgrade
      needs, so a plan can actually be started against the fake provider.
    * **staffone / stafftwo** — two platform admins, because nobody may approve
      their own support request.
    * a **failed provisioning run** against a contract still in `draft`, so the
      console's Resume has something to resume once the contract is signed.
    """
    fx = Fixture()
    fx._closed = True              # the browser suite purges explicitly

    alice, fiona, rhea, pat, staffone, stafftwo = (
        fx.user(n) for n in ("Alice", "Fiona", "Rhea", "Pat", "Staffone", "Stafftwo"))
    fx.platform_staff(staffone, role="admin")
    fx.platform_staff(stafftwo, role="admin")

    billing_firm = fx.firm("Chambers Billing", owner=alice)
    fx.member(billing_firm, fiona, "partner")
    fx.matter(billing_firm, alice, "Sharma v State")
    fx.entitle(billing_firm, "firm_trial")

    full_firm = fx.firm("Chambers Full", owner=fiona)
    fx.member(full_firm, rhea, "junior_lawyer")
    fx.entitle(full_firm, "firm_trial")
    fx.seat_limit(full_firm, 2)    # exactly the two people in it

    restricted = fx.firm("Chambers Restricted", owner=rhea)
    fx.matter(restricted, rhea, "Preserved matter")
    # A suspended subscription is what puts a workspace into read_only: the
    # entitlement is re-derived from the billing status, never set by hand.
    restricted_sub = fx.subscription(restricted, code="firm_monthly", status="suspended")

    # Personal: on `free`, with a provider plan reference so an upgrade has
    # something to charge against (the fake provider, in test mode).
    personal_plan = fx.plan("individual_monthly")

    draft_contract = fx.contract(None, name="Unsigned Chambers", status="draft", seat_limit=5)
    run = None
    try:
        from Backend.provisioning import service as provisioning

        run = provisioning.start(
            fx.principal(staffone, None), kind="enterprise_org",
            idempotency_key=f"fx-{fx.run}-console",
            input_data={"contract_uid": draft_contract["uid"], "primary_admin_email": alice.email,
                        "organization_name": f"Unsigned Chambers {fx.run}"},
        )
    except Exception as exc:                    # noqa: BLE001 - reported to the suite
        run = {"error": str(exc)}

    users = {"alice": alice, "fiona": fiona, "rhea": rhea, "pat": pat,
             "staffone": staffone, "stafftwo": stafftwo}
    orgs = {"alice": billing_firm, "fiona": full_firm, "rhea": restricted}
    return {
        "run": fx.run,
        "billing_firm": {"uid": billing_firm.uid, "name": billing_firm.name},
        "full_firm": {"uid": full_firm.uid, "name": full_firm.name},
        "restricted": {"uid": restricted.uid, "name": restricted.name,
                       "subscription": restricted_sub["uid"]},
        "personal_plan": {"code": personal_plan["plan_code"],
                          "amount_paise": int(personal_plan["amount_paise"])},
        "contract": draft_contract,
        "provisioning_run": run,
        "users": {k: {"uid": u.uid, "email": u.email, "name": u.name, "personal_uid": u.personal_uid,
                      "password": PASSWORD,
                      "token": Fixture.login(u, orgs.get(k)), "personal_token": Fixture.login(u)}
                  for k, u in users.items()},
    }


def pending_subscription(user_uid: str, org_uid: str, plan_code: str = "individual_monthly") -> dict:
    """Start a subscription the way the product does, and leave it unpaid.

    Through `billing.service.start_subscription` against the fake provider, so
    what the forged-callback test tries to activate is a real subscription in a
    real `pending_payment` state — not a row written by the fixture.
    """
    from Backend.authz import contexts
    from Backend.authz.principal import user_principal
    from Backend.billing import service as billing

    user = fetch_one("SELECT id FROM app_users WHERE user_uid::text = %s", [user_uid])
    org = contexts.context_by_uid(org_uid)
    if user is None or org is None:
        raise SystemExit("no such user or organization")
    plan = Fixture.__new__(Fixture)              # only `plan` is needed; no run is created
    Fixture.plan(plan, plan_code)
    p = user_principal(int(user["id"]), int(org["id"]))
    return billing.start_subscription(p, plan_code=plan_code, quantity=1)


def matters_of(org_uid: str) -> dict:
    """The matter uids in one organization, so a suite can open a real one."""
    rows = fetch_all(
        "SELECT m.matter_uid::text AS uid, m.title FROM workspace_matters m "
        "JOIN organizations o ON o.id = m.organization_id WHERE o.org_uid::text = %s ORDER BY m.id",
        [org_uid])
    return {"uids": [r["uid"] for r in rows], "titles": [r["title"] for r in rows]}


def provisioning_runs() -> dict:
    """How many provisioning runs exist. A dry run must not change this."""
    row = fetch_one("SELECT count(*) AS runs, count(*) FILTER (WHERE dry_run) AS dry FROM provisioning_runs")
    return to_jsonable(dict(row))


def provisioning_run(uid: str) -> dict:
    """One run's state, and the two things a resume must not do: create a second
    run for the same key, or a second organization."""
    run = fetch_one(
        "SELECT id, status, kind, idempotency_key, organization_id, error FROM provisioning_runs "
        "WHERE run_uid::text = %s", [uid])
    if run is None:
        return {"status": None}
    run = dict(run)
    run_id = run.pop("id")
    steps = fetch_all("SELECT step, status FROM provisioning_steps WHERE run_id = %s ORDER BY position",
                      [run_id])
    return to_jsonable({
        **run,
        "steps": {r["step"]: r["status"] for r in steps},
        "runs_for_key": fetch_one(
            "SELECT count(*) AS n FROM provisioning_runs WHERE kind = %s AND idempotency_key = %s "
            "AND dry_run = false", [run["kind"], run["idempotency_key"]])["n"],
        "organizations_for_run": 0 if run["organization_id"] is None else fetch_one(
            "SELECT count(*) AS n FROM organizations WHERE id = %s", [run["organization_id"]])["n"],
    })


def support_grants(org_uid: str) -> dict:
    """Every grant against one workspace, plus what the customer was told.

    `all_expire` is the assertion that matters: no grant may be open-ended.
    """
    rows = fetch_all(
        """
        SELECT g.status, g.kind, g.expires_at, g.review_required, g.reviewed_at,
               g.requested_by, g.approved_by
        FROM support_grants g JOIN organizations o ON o.id = g.organization_id
        WHERE o.org_uid::text = %s ORDER BY g.created_at
        """,
        [org_uid],
    )
    notices = fetch_one(
        "SELECT count(*) AS n FROM notifications n JOIN organizations o ON o.id = n.organization_id "
        "WHERE o.org_uid::text = %s AND n.type = 'security'", [org_uid])
    return to_jsonable({
        "statuses": [r["status"] for r in rows],
        "kinds": [r["kind"] for r in rows],
        "all_expire": all(r["expires_at"] is not None for r in rows) if rows else False,
        "self_approved": any(r["approved_by"] is not None and r["approved_by"] == r["requested_by"]
                             for r in rows),
        "awaiting_review": sum(1 for r in rows if r["review_required"] and r["reviewed_at"] is None),
        "customer_notices": int(notices["n"]),
    })


def members_of(org_uid: str) -> dict:
    """Membership counts for one organization, read from the database.

    So a suite can assert "nobody was removed" against the truth rather than
    against the screen that just reported it.
    """
    row = fetch_one(
        """
        SELECT count(*) AS members,
               count(*) FILTER (WHERE m.status = 'active') AS active,
               count(*) FILTER (WHERE m.status = 'suspended') AS suspended,
               count(*) FILTER (WHERE COALESCE(m.seat_status, 'active') = 'active') AS holding_seats
        FROM organization_members m JOIN organizations o ON o.id = m.organization_id
        WHERE o.org_uid::text = %s AND m.status IN ('active', 'suspended')
        """,
        [org_uid],
    )
    return to_jsonable(dict(row)) if row else {"members": 0}


def subscription_status(uid: str) -> dict:
    """What the database holds for one subscription, and the access it bought.

    Read here rather than in the browser on purpose: a suite that has patched
    `window.fetch` cannot be allowed to ask the page what happened.
    """
    row = fetch_one(
        """
        SELECT s.status, s.quantity, s.current_period_end,
               o.org_uid::text AS organization_uid,
               COALESCE(e.access_mode, o.access_mode, 'full') AS access_mode,
               COALESCE(e.plan_code, o.plan_code) AS plan_code,
               (SELECT count(*) FROM billing_payments p WHERE p.subscription_id = s.id
                  AND p.status = 'captured') AS captured
        FROM billing_subscriptions s
        JOIN organizations o ON o.id = s.organization_id
        LEFT JOIN org_entitlements e ON e.organization_id = s.organization_id
        WHERE s.subscription_uid::text = %s
        """,
        [uid],
    )
    return to_jsonable(dict(row)) if row else {"status": None}


def sign_contract(uid: str) -> dict:
    """Move a fixture contract to `contracted`, so a failed run can resume."""
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE commercial_contracts SET status = 'contracted' WHERE contract_uid::text = %s",
                    [uid])
        return {"uid": uid, "status": "contracted", "changed": cur.rowcount}


def grant_platform(user_uid: str, granter_uid: str, *capabilities: str) -> dict:
    """Give one staff account the named `platform.*` capabilities.

    The Command Center's navigation is drawn from the granted set, so a browser
    suite that wants to reach a section has to hold the grant — a platform role
    alone carries none of the Command Center's capabilities, which is the point
    of `PLATFORM_GRANTED_CAPABILITIES`.

    `granter_uid` is a **different** account on purpose: `grant_no_self_grant`
    is a same-row CHECK, so the database refuses a self-grant and no fixture
    can pretend otherwise. Passing the same uid twice is a test that fails for
    the right reason.
    """
    if not table_exists("platform_capability_grants"):
        return {"granted": 0, "why": "platform_governance.sql is not applied"}
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM app_users WHERE user_uid::text = %s", [user_uid])
        user = cur.fetchone()
        cur.execute("SELECT id FROM app_users WHERE user_uid::text = %s", [granter_uid])
        granter = cur.fetchone()
        if user is None or granter is None:
            return {"granted": 0, "why": "no such account"}
        granted = 0
        for capability in capabilities:
            cur.execute(
                """
                INSERT INTO platform_capability_grants
                    (user_id, capability, source, reason, granted_by)
                VALUES (%s, %s, 'direct', 'Granted by a browser suite fixture.', %s)
                ON CONFLICT DO NOTHING
                """,
                [user["id"], capability, granter["id"]])
            granted += cur.rowcount
        # Every request reads the grant set through the authorization version,
        # so it has to move or the next request serves the cached answer.
        from Backend.authz.principal import bump_versions

        bump_versions(cur, f"user:{int(user['id'])}")
    return {"granted": granted, "capabilities": list(capabilities)}


def seed_external() -> dict:
    """Three recipients for the external-viewer browser suite: a view-only
    document share, a view+comment draft share (revoked mid-suite), and a draft
    share whose recipient's trial is ended mid-suite."""
    from Backend.sharing import service as sharing

    fx = Fixture()
    fx._closed = True
    owner = fx.user("Olive")
    firm = fx.firm("Chambers X", owner=owner)
    matter = fx.matter(firm, owner, "Confidential internal matter")
    doc = fx.document(firm, owner, matter=matter, classification="client_shareable",
                      text="Payment schedule: three instalments.")
    art = fx.artifact(firm, owner, matter=matter, classification="client_shareable",
                      content="<h2>Settlement terms</h2><p>Draft for review.</p>")
    p = fx.principal(owner, firm)
    out = {"run": fx.run, "firm": firm.name}
    for key, rtype, uid, verbs in (("view_only", "document", doc.uid, ["view"]),
                                   ("revoked", "artifact", art.uid, ["view", "comment"]),
                                   ("ended", "artifact", art.uid, ["view"])):
        email = fx.external_email(key.replace("_", ""))
        share = sharing.create_share(p, resource_type=rtype, resource_uid=uid, email=email, verbs=verbs)
        out[key] = {"uid": share["uid"], "token": share["link"].rsplit("/", 1)[1], "recipient": email}
    return out


def revoke_share(share_uid: str) -> dict:
    """Revoke through the owner-side service, as the sharer would."""
    from Backend.authz.principal import user_principal
    from Backend.sharing import service as sharing

    row = fetch_one("SELECT created_by, organization_id FROM resource_shares WHERE share_uid::text = %s", [share_uid])
    owner = fetch_one("SELECT email FROM app_users WHERE id = %s", [row["created_by"]])
    if not owner["email"].endswith(f"@{DOMAIN}"):
        raise SystemExit("refusing: not a fixture share")
    sharing.revoke(user_principal(int(row["created_by"]), int(row["organization_id"])), share_uid,
                   reason="browser suite")
    return {"revoked": share_uid}


def end_trial(email: str) -> dict:
    """Simulate the trial window having run out (time passing, not an admin action)."""
    if not email.endswith(f"@{DOMAIN}"):
        raise SystemExit("refusing: not a fixture identity")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE external_identities SET trial_started_at = NOW() - INTERVAL '8 days', "
                    "trial_ends_at = NOW() - INTERVAL '1 second' WHERE email_normalized = %s", [email.lower()])
        n = cur.rowcount
    return {"ended": n}


def purge_run(run: str, erased_uids: list[str] | None = None) -> dict:
    """Everything a browser suite's run made. `erased_uids` names accounts the suite then had removed
    through the product: erasure replaces the address, so the run id can no longer find them."""
    users = [int(r["id"]) for r in fetch_all("SELECT id FROM app_users WHERE email LIKE %s",
                                             [f"%.{run}.%@{DOMAIN}"])]
    erased = []
    for uid in erased_uids or []:
        row = fetch_one("SELECT id, email FROM app_users WHERE user_uid::text = %s", [uid])
        if row is None or int(row["id"]) in users:
            continue
        if not _just_erased(int(row["id"]), uid, row["email"]):
            raise SystemExit("refusing: not an account a suite just erased")
        erased.append(int(row["id"]))
    if erased:
        firms = [int(r["id"]) for r in fetch_all(
            "SELECT id FROM organizations WHERE org_type = 'firm' AND metadata->>'created_by_user_id' IS NOT NULL "
            "AND (metadata->>'created_by_user_id')::bigint = ANY(%s)", [users + erased])]
        return purge(user_ids=users + erased, org_ids=firms, run=run, erased=erased)
    firms = [int(r["id"]) for r in fetch_all(
        "SELECT id FROM organizations WHERE org_type = 'firm' AND metadata->>'created_by_user_id' IS NOT NULL "
        "AND (metadata->>'created_by_user_id')::bigint = ANY(%s)", [users])]
    return purge(user_ids=users, org_ids=firms, run=run)


def remove_matter(matter_uid: str) -> dict:
    """Remove, today, a matter a browser suite made and has just deleted.

    Deleting a matter schedules it: hidden at once, purged when its grace
    period ends. A suite that makes a matter to test with would otherwise leave
    it scheduled for a month. This runs the real purge for it now, then drops
    the rows a purge deliberately keeps (the emptied rows, their tombstones,
    the request itself), so the database is as the suite found it.

    It refuses anything a suite did not just make and delete: the matter must
    be under two hours old and already scheduled for deletion. A legal hold
    stops it like any other purge, and it then leaves everything where it is.
    """
    from Backend.retention import deletion, service as retention

    matter = fetch_one("SELECT id, organization_id FROM workspace_matters WHERE matter_uid::text = %s "
                       "AND created_at > NOW() - INTERVAL '2 hours'", [matter_uid])
    if matter is None:
        return {"removed": 0, "reason": "no matter that recent"}
    mid, org = int(matter["id"]), int(matter["organization_id"])
    req = fetch_one("SELECT id FROM deletion_requests WHERE resource_type = 'matter' AND resource_id = %s "
                    "ORDER BY id DESC LIMIT 1", [mid])
    if req is None or retention.current_state("matter", mid) not in ("marked_for_deletion", "deleted"):
        raise SystemExit("refusing: this matter has not been deleted")
    outcome = deletion.execute(int(req["id"]), reason="test cleanup", force_after=True)
    if outcome["state"] != "completed":
        return {"removed": 0, "state": outcome["state"]}
    items = [("matter", mid)] + [(r["resource_type"], int(r["resource_id"])) for r in fetch_all(
        "SELECT resource_type, resource_id FROM deletion_requests WHERE parent_id = %s", [req["id"]])]
    with db_cursor(commit=True) as cur:
        for rtype, rid in items:
            cur.execute("DELETE FROM deletion_requests WHERE resource_type = %s AND resource_id = %s", [rtype, rid])
            cur.execute("DELETE FROM retention_states WHERE resource_type = %s AND resource_id = %s", [rtype, rid])
            cur.execute("DELETE FROM purge_tombstones WHERE resource_type = %s AND resource_id = %s", [rtype, rid])
        for rtype, rid in reversed(items):        # the matter last: its contents point at it
            cur.execute(f"DELETE FROM {retention.TABLES[rtype][0]} WHERE id = %s AND organization_id = %s",
                        [rid, org])
    return {"removed": len(items)}


SESSION_MARK = "history-check "


def remove_session(session_uid: str) -> dict:
    """Remove a History entry a browser suite made to test with.

    `/history` is rendered on the server, so its rows cannot be canned in the
    browser: a suite that wants a row of a given mode there has to make a real
    one. This takes it out again, with what hangs off it.

    It refuses anything a suite did not just make: the session must be under
    two hours old and titled with the suite's own mark.
    """
    row = fetch_one("SELECT id FROM workspace_sessions WHERE session_uid::text = %s AND title LIKE %s "
                    "AND created_at > NOW() - INTERVAL '2 hours'", [session_uid, f"{SESSION_MARK}%"])
    if row is None:
        return {"removed": 0, "reason": "no test session that recent"}
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM workspace_messages WHERE session_id = %s", [row["id"]])
        cur.execute("DELETE FROM workspace_sessions WHERE id = %s", [row["id"]])
    return {"removed": 1}


def latest_code(email: str) -> str | None:
    import re

    row = fetch_one("SELECT body FROM outbound_messages WHERE recipient = %s AND kind = 'external_verification' "
                    "ORDER BY id DESC LIMIT 1", [email])
    m = re.search(r"code is (\d{6})", (row or {}).get("body") or "")
    return m.group(1) if m else None


def seed_lifecycle() -> dict:
    """Accounts in each state the account-delete screen has to explain, left until `purge <run>`.

    * **owner** — the only owner of a firm that has other people in it.
    * **payer** — a Personal workspace with a subscription still running.
    * **holder** — a Personal workspace with a matter under a legal hold.
    * **staff** — a platform account.
    * **leaver** — an ordinary member of the owner's firm, responsible for one
      of its matters, with a matter of their own in Personal. The one account
      here that *can* be deleted, so the suite can watch what goes and what stays.

    None of them has a confirmation outstanding: they stand for accounts that
    existed before addresses were confirmed, and must work as they always did.
    """
    from Backend.retention import holds

    fx = Fixture()
    fx._closed = True              # the browser suite purges explicitly

    owner, payer, holder, staff, leaver = (fx.user(n) for n in ("Owner", "Payer", "Holder", "Staff", "Leaver"))
    firm = fx.firm("Chambers Lifecycle", owner=owner)
    fx.member(firm, leaver, "junior_lawyer")
    firm_matter = fx.matter(firm, owner, "Firm matter the leaver runs")
    fx.assign(firm, firm_matter, leaver, "responsible")
    own_matter = fx.matter(leaver.personal_id, leaver, "The leaver's own matter")

    fx.subscription(Org(payer.personal_id, payer.personal_uid, "Personal"))
    held = fx.matter(holder.personal_id, holder, "Preserved matter")
    holds.place(Fixture.principal(holder), title="Preservation notice", matter_uid=held.uid,
                reason="A notice was received; this matter must be kept.")
    fx.platform_staff(staff)

    users = {"owner": owner, "payer": payer, "holder": holder, "staff": staff, "leaver": leaver}
    return {
        "run": fx.run,
        "firm": {"uid": firm.uid, "name": firm.name, "matter_uid": firm_matter.uid,
                 "owner_token": Fixture.login(owner, firm)},
        "leaver_matter_uid": own_matter.uid,
        "users": {k: {"uid": u.uid, "email": u.email, "name": u.name, "password": PASSWORD,
                      "token": Fixture.login(u)} for k, u in users.items()},
    }


def _fixture_account(user_uid: str) -> dict:
    """A fixture's account row by uid — the one handle that survives erasure, which replaces the address."""
    row = fetch_one("SELECT id, email, status, full_name FROM app_users WHERE user_uid::text = %s", [user_uid])
    if row is None:
        raise SystemExit("no such account")
    if not (row["email"].endswith(f"@{DOMAIN}") or _just_erased(int(row["id"]), user_uid, row["email"])):
        raise SystemExit("refusing: not a fixture identity")
    return row


def _just_erased(user_id: int, user_uid: str, email: str) -> bool:
    """An erased account no longer carries a fixture address. It is accepted as a suite's own only
    while it is plainly what a suite just did: the erasure placeholder, on a deletion under two hours old."""
    from Backend.account.deletion import tombstone_email

    return email == tombstone_email(user_uid) and fetch_one(
        "SELECT 1 AS x FROM account_deletions WHERE user_id = %s AND created_at > NOW() - INTERVAL '2 hours'",
        [user_id]) is not None


def account_state(user_uid: str) -> dict:
    """What is left of a fixture account: the facts a browser suite asserts on after a deletion."""
    row = _fixture_account(user_uid)
    uid = int(row["id"])
    deletion = fetch_one("SELECT state, waiting_on FROM account_deletions WHERE user_id = %s ORDER BY id DESC LIMIT 1",
                         [uid]) or {}
    return {
        "status": row["status"],
        "email": row["email"],
        "name": row["full_name"],
        "deletion": deletion.get("state"),
        "memberships": fetch_one(
            "SELECT count(*) AS n FROM organization_members m JOIN organizations o ON o.id = m.organization_id "
            "WHERE m.user_id = %s AND o.org_type = 'firm' AND m.status = 'active'", [uid])["n"],
        # A purged matter leaves an emptied row marked `deleted`; what counts is one that is not.
        "personal_matters": fetch_one(
            "SELECT count(*) AS n FROM workspace_matters m JOIN organizations o ON o.id = m.organization_id "
            "WHERE o.org_type = 'individual' AND o.owner_user_id = %s "
            "AND m.retention_state IS DISTINCT FROM 'deleted'", [uid])["n"],
        "personal_titles_left": fetch_one(
            "SELECT count(*) AS n FROM workspace_matters m JOIN organizations o ON o.id = m.organization_id "
            "WHERE o.org_type = 'individual' AND o.owner_user_id = %s AND m.title IS DISTINCT FROM 'Deleted matter'",
            [uid])["n"],
        "sessions": fetch_one("SELECT count(*) AS n FROM auth_sessions WHERE user_id = %s AND revoked_at IS NULL",
                              [uid])["n"],
        "has_password": fetch_one("SELECT count(*) AS n FROM user_credentials WHERE user_id = %s", [uid])["n"] > 0,
    }


def account_due(user_uid: str) -> dict:
    """Let a fixture account's waiting period end now, and run the removal the housekeeping pass would run."""
    from Backend.account import deletion

    uid = int(_fixture_account(user_uid)["id"])
    row = fetch_one("SELECT id FROM account_deletions WHERE user_id = %s AND state IN ('scheduled', 'failed') "
                    "ORDER BY id DESC LIMIT 1", [uid])
    if row is None:
        raise SystemExit("refusing: this account is not waiting to be removed")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE account_deletions SET purge_after = NOW() - INTERVAL '1 minute' WHERE id = %s", [row["id"]])
    outcome = deletion.execute(int(row["id"]))
    return {"state": outcome.get("state"), **account_state(user_uid)}


def age_registration(email: str, days: float) -> dict:
    """Make a fixture address's unconfirmed registration `days` old, then run the housekeeping step
    that removes registrations nobody confirmed. Reports whether the account was due and what became of it."""
    from Backend.auth import email_verification as ev
    from Backend.config import get_settings
    from Backend.orchestration import maintenance

    email = email.strip().lower()
    if not email.endswith(f"@{DOMAIN}"):
        raise SystemExit("refusing: not a fixture identity")
    # The pass removes nothing unless sign-in and confirmation are both enforced, which
    # is the server's setting, not this command's: stand where the server under test stands.
    get_settings().auth_disabled = False
    row = fetch_one("SELECT id, user_uid::text AS uid FROM app_users WHERE email = %s", [email])
    if row is None:
        return {"found": False}
    uid = int(row["id"])
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE app_users SET created_at = NOW() - make_interval(secs => %s) WHERE id = %s",
                    [days * 86400, uid])
    due = uid in ev.stale_unverified(ev.DEFAULT_UNVERIFIED_DAYS)
    swept = maintenance._unconfirmed_accounts()
    after = fetch_one("SELECT email, status FROM app_users WHERE id = %s", [uid]) or {}
    return {"found": True, "due": due, "window_days": swept.get("window_days"),
            "still_registered": after.get("email") == email, "status": after.get("status"), "user_uid": row["uid"]}


if __name__ == "__main__":
    import json

    command = sys.argv[1] if len(sys.argv) > 1 else "sweep"
    if command == "sweep":
        print(json.dumps(sweep()))
    elif command == "leftovers":
        print(json.dumps(leftovers()))
    elif command == "seed-ui":
        print(json.dumps(seed_ui()))
    elif command == "seed-commercial":
        print(json.dumps(seed_commercial()))
    elif command == "pending-subscription":
        print(json.dumps(pending_subscription(sys.argv[2], sys.argv[3])))
    elif command == "matters":
        print(json.dumps(matters_of(sys.argv[2])))
    elif command == "provisioning-runs":
        print(json.dumps(provisioning_runs()))
    elif command == "provisioning-run":
        print(json.dumps(provisioning_run(sys.argv[2])))
    elif command == "support-grants":
        print(json.dumps(support_grants(sys.argv[2])))
    elif command == "members":
        print(json.dumps(members_of(sys.argv[2])))
    elif command == "subscription-status":
        print(json.dumps(subscription_status(sys.argv[2])))
    elif command == "sign-contract":
        print(json.dumps(sign_contract(sys.argv[2])))
    elif command == "grant-platform":
        # grant-platform <user_uid> <granter_uid> <capability>...
        print(json.dumps(grant_platform(sys.argv[2], sys.argv[3], *sys.argv[4:])))
    elif command == "seed-external":
        print(json.dumps(seed_external()))
    elif command == "revoke-share":
        print(json.dumps(revoke_share(sys.argv[2])))
    elif command == "end-trial":
        print(json.dumps(end_trial(sys.argv[2])))
    elif command == "purge":
        print(json.dumps(purge_run(sys.argv[2], [u for u in (sys.argv[3] if len(sys.argv) > 3 else "").split(",") if u])))
    elif command == "remove-matter":
        print(json.dumps(remove_matter(sys.argv[2])))
    elif command == "remove-session":
        print(json.dumps(remove_session(sys.argv[2])))
    elif command == "email-code":
        # The newest confirmation code mailed to a fixture address.
        if not sys.argv[2].lower().endswith(f"@{DOMAIN}"):
            raise SystemExit("refusing: not a fixture identity")
        print(json.dumps({"code": Fixture.email_code(sys.argv[2])}))
    elif command == "code":
        print(json.dumps({"code": latest_code(sys.argv[2])}))
    elif command == "invite-token":
        # The newest invitation link queued to an address (for the accept flow).
        row = fetch_one("SELECT body FROM outbound_messages WHERE recipient = %s AND kind = 'org_invitation' "
                        "ORDER BY id DESC LIMIT 1", [sys.argv[2]])
        import re

        m = re.search(r"/invite/([\w-]+)", (row or {}).get("body") or "")
        print(json.dumps({"token": m.group(1) if m else None}))
    elif command == "seed-lifecycle":
        print(json.dumps(seed_lifecycle()))
    elif command == "account-state":
        print(json.dumps(account_state(sys.argv[2])))
    elif command == "account-due":
        print(json.dumps(account_due(sys.argv[2])))
    elif command == "age-registration":
        print(json.dumps(age_registration(sys.argv[2], float(sys.argv[3]))))
    else:
        raise SystemExit(f"unknown command {command}")
