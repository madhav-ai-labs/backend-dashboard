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

from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one  # noqa: E402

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
        self._closed = False
        atexit.register(self.cleanup)

    # -- people and contexts ---------------------------------------------------

    def user(self, name: str, *, status: str = "active", password: bool = True) -> U:
        from Backend.authz.principal import ensure_personal_context

        email = f"{name.lower().replace(' ', '.')}.{self.run}.{secrets.token_hex(2)}@{DOMAIN}"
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

    def platform_staff(self, user: U, role: str = "staff") -> None:
        from Backend.authz.principal import bump_versions

        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO platform_staff (user_id, role) VALUES (%s, %s) ON CONFLICT (user_id) "
                        "DO UPDATE SET role = EXCLUDED.role", [user.id, role])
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

    # -- cleanup ----------------------------------------------------------------------

    def cleanup(self) -> None:
        if self._closed:
            return
        self._closed = True
        purge(user_ids=[u.id for u in self.users], org_ids=[o.id for o in self.orgs], run=self.run)
        from Backend.authz.principal import clear_cache

        clear_cache()


def purge(*, user_ids: list[int], org_ids: list[int], run: str | None) -> dict:
    """Remove fixture users, their Personal contexts, fixture firms and every
    row hanging off them. Refuses to touch anything that is not a fixture."""
    if user_ids:
        foreign = fetch_all("SELECT id FROM app_users WHERE id = ANY(%s) AND email NOT LIKE %s",
                            [user_ids, f"%@{DOMAIN}"])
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
        "identities": fetch_one("SELECT count(*) AS n FROM external_identities WHERE email_normalized LIKE %s",
                                [f"%@{DOMAIN}"])["n"],
        "messages": fetch_one("SELECT count(*) AS n FROM outbound_messages WHERE recipient LIKE %s",
                              [f"%@{DOMAIN}"])["n"],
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


def purge_run(run: str) -> dict:
    users = [int(r["id"]) for r in fetch_all("SELECT id FROM app_users WHERE email LIKE %s",
                                             [f"%.{run}.%@{DOMAIN}"])]
    firms = [int(r["id"]) for r in fetch_all(
        "SELECT id FROM organizations WHERE org_type = 'firm' AND metadata->>'created_by_user_id' IS NOT NULL "
        "AND (metadata->>'created_by_user_id')::bigint = ANY(%s)", [users])]
    return purge(user_ids=users, org_ids=firms, run=run)


def latest_code(email: str) -> str | None:
    import re

    row = fetch_one("SELECT body FROM outbound_messages WHERE recipient = %s AND kind = 'external_verification' "
                    "ORDER BY id DESC LIMIT 1", [email])
    m = re.search(r"code is (\d{6})", (row or {}).get("body") or "")
    return m.group(1) if m else None


if __name__ == "__main__":
    import json

    command = sys.argv[1] if len(sys.argv) > 1 else "sweep"
    if command == "sweep":
        print(json.dumps(sweep()))
    elif command == "leftovers":
        print(json.dumps(leftovers()))
    elif command == "seed-ui":
        print(json.dumps(seed_ui()))
    elif command == "seed-external":
        print(json.dumps(seed_external()))
    elif command == "revoke-share":
        print(json.dumps(revoke_share(sys.argv[2])))
    elif command == "end-trial":
        print(json.dumps(end_trial(sys.argv[2])))
    elif command == "purge":
        print(json.dumps(purge_run(sys.argv[2])))
    elif command == "code":
        print(json.dumps({"code": latest_code(sys.argv[2])}))
    elif command == "invite-token":
        # The newest invitation link queued to an address (for the accept flow).
        row = fetch_one("SELECT body FROM outbound_messages WHERE recipient = %s AND kind = 'org_invitation' "
                        "ORDER BY id DESC LIMIT 1", [sys.argv[2]])
        import re

        m = re.search(r"/invite/([\w-]+)", (row or {}).get("body") or "")
        print(json.dumps({"token": m.group(1) if m else None}))
    else:
        raise SystemExit(f"unknown command {command}")
