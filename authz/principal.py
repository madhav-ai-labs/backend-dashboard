"""Who is asking, and in which context.

A Principal is resolved on the server from facts in the database — never from
anything the client says about itself. The client may *hint* which context it
wants (the `madhav_context` cookie); the hint is honoured only if the user
holds an active membership there, and otherwise the request falls back to the
user's own Personal context. It never falls back to a different organization.

Kinds:
    user      an authenticated person working in one context
    service   the platform acting for itself (research prefetch, healing)
    external  a verified external recipient of a resource share
    anonymous nobody

The per-request snapshot of everything the engine needs (membership, profile,
teams, assignments, grants, walls, policy) is cached in-process keyed by
(user, context) and validated against `authz_versions` on every request, so a
revocation is effective from the very next request.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from Backend.authz import clock, registry
from Backend.db import fetch_all, fetch_one

log = logging.getLogger("madhav.authz.principal")

CONTEXT_COOKIE = "madhav_context"

# ---------------------------------------------------------------------------
# Authorization versions
# ---------------------------------------------------------------------------


def bump_versions(cur, *scopes: str) -> None:
    """Invalidate every cached decision for these scopes. Call inside the
    transaction that makes the security change.

    The bump is what every cache keys on, so a change is effective on the next
    request everywhere, including other processes. This also schedules a local
    sweep **after the transaction commits** — the versioned keys already make
    the old entries unreachable, so the sweep is hygiene rather than
    correctness, and doing it after the commit means a rolled-back change never
    clears a cache it did not make.
    """
    for scope in scopes:
        cur.execute(
            """
            INSERT INTO authz_versions (scope, version) VALUES (%s, 2)
            ON CONFLICT (scope) DO UPDATE SET version = authz_versions.version + 1, updated_at = NOW()
            """,
            [scope],
        )
    _sweep_after_commit(scopes)


def _sweep_after_commit(scopes: tuple[str, ...]) -> None:
    """Drop this process's cached snapshots and L2 entries once the change lands."""
    from Backend.db import after_commit

    def sweep() -> None:
        clear_cache()
        from Backend.authz import entitlements
        from Backend.orchestration import cache as l2

        entitlements.clear_cache()
        for scope in scopes:
            kind, _, ident = scope.partition(":")
            if kind == "org" and ident:
                for prefix in ("plan", "role", "identity", "external_llm", "permissions"):
                    l2.invalidate(f"{prefix}:t{ident}")

    after_commit(sweep)


def read_versions(org_id: int | None, user_id: int | None) -> tuple[int, int]:
    """The (organization, user) authorization versions.

    Memoized for the duration of one request. Several things now key a cache on
    these — the permission snapshot, and the orchestration control plane's
    plan, role, identity and external-model entries — and they must all agree
    within a request, as well as cost one read rather than five.
    """
    holder = _request_holder.get()
    cache_key = ("versions", org_id, user_id)
    if holder is not None and cache_key in holder:
        return holder[cache_key]
    rows = fetch_all(
        "SELECT scope, version FROM authz_versions WHERE scope = ANY(%s)",
        [[f"org:{org_id}", f"user:{user_id}"]],
    )
    by = {r["scope"]: int(r["version"]) for r in rows}
    versions = (by.get(f"org:{org_id}", 1), by.get(f"user:{user_id}", 1))
    if holder is not None:
        holder[cache_key] = versions
    return versions


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContextInfo:
    id: int
    uid: str
    name: str
    org_type: str           # individual | firm | platform
    plan_type: str
    status: str
    owner_user_id: int | None
    #: The commercial mirror, read in the same query as the rest of the row.
    #: `plan_type` resolves to COALESCE(plan_code, plan_type), so the
    #: orchestration control plane keeps reading one field for quotas, fair
    #: share and SLO while the catalogue becomes the source of it.
    lifecycle_state: str = "active"
    access_mode: str = "full"
    seat_limit: int | None = None
    entitlement_version: int = 0

    @property
    def personal(self) -> bool:
        return self.org_type == "individual"

    @property
    def read_only(self) -> bool:
        return self.access_mode in ("read_only", "frozen")


@dataclass
class Assignment:
    id: int
    uid: str
    matter_id: int
    subject_type: str
    subject_id: int
    role: str
    rules: dict | None          # profile override rules, if any
    scope_features: frozenset[str] | None


@dataclass
class Grant:
    id: int
    uid: str
    subject_type: str
    subject_id: int
    scope_type: str
    matter_id: int | None
    feature: str | None
    resource_type: str | None
    resource_id: int | None
    verbs: frozenset[str]
    effect: str
    clearance: str | None
    expires_at: datetime | None

    def covers_verb(self, verb: str) -> bool:
        return "*" in self.verbs or verb in self.verbs


@dataclass
class Snapshot:
    """Everything the engine reads about a user inside one firm context."""

    membership: dict | None
    role_key: str | None
    rules: dict                         # effective membership profile rules
    team_ids: frozenset[int]
    assignments: list[Assignment]
    grants: list[Grant]
    walled_matters: frozenset[int]
    walled_resources: frozenset[tuple[str, int]]
    policy: dict
    policy_version: int | None
    versions: tuple[int, int]
    #: The next moment (database time) a loaded time window opens or closes.
    #: The cached snapshot is rebuilt once it passes.
    next_change: datetime | None = None
    loaded_at: float = field(default_factory=time.monotonic)


@dataclass
class Principal:
    kind: str                               # user | service | external | support | anonymous
    user_id: int | None = None
    user_uid: str | None = None
    email: str | None = None
    account_status: str | None = None
    session_uid: str | None = None
    context: ContextInfo | None = None
    platform_role: str | None = None
    #: Whether this person signs in with a second factor. Only loaded for
    #: platform staff, the one place the engine asks (`MFA_REQUIRED`).
    mfa_enabled: bool = False
    # service principals
    service: str | None = None
    acting_for: int | None = None
    # external principals
    identity_id: int | None = None
    external_session_uid: str | None = None
    # support principals: the approved grant this request acts under. Present
    # only for kind == "support", and the engine refuses every resource action
    # for such a principal regardless of what the grant says.
    support_grant: dict | None = None
    snapshot: Snapshot | None = None
    correlation_id: str | None = None
    #: Command Center capabilities this person has been granted, loaded on
    #: first use by `holds_platform`. None means "not looked up yet", which is
    #: different from an empty set meaning "looked up, holds none".
    _grants: frozenset[tuple[str, int | None]] | None = None

    @property
    def is_user(self) -> bool:
        return self.kind == "user"

    @property
    def platform_staff(self) -> bool:
        return self.platform_role is not None

    def holds_platform(self, capability: str, organization_id: int | None = None) -> bool:
        """Has this member of staff been *given* this Command Center capability?

        A platform-wide grant answers for any organization; a grant bound to one
        customer answers only for that customer. Read lazily and once per
        principal, so a customer request never pays for it — only staff have
        grants to load at all.
        """
        if self.platform_role is None:
            return False
        if self._grants is None:
            object.__setattr__(self, "_grants", platform_grants(self.user_id or 0))
        held = self._grants or frozenset()
        if (capability, None) in held:
            return True
        return organization_id is not None and (capability, organization_id) in held

    @property
    def personal_owner(self) -> bool:
        return (self.kind == "user" and self.context is not None and self.context.personal
                and self.context.owner_user_id == self.user_id)

    @property
    def actor_type(self) -> str:
        return {"user": "human", "service": "service", "external": "external",
                "support": "support"}.get(self.kind, "anonymous")

    @property
    def support_capabilities(self) -> frozenset[str]:
        grant = self.support_grant or {}
        return frozenset(grant.get("granted_capabilities") or ())

    @property
    def org_id(self) -> int | None:
        return self.context.id if self.context else None


ANONYMOUS = Principal(kind="anonymous")

# ---------------------------------------------------------------------------
# Context resolution
# ---------------------------------------------------------------------------

_CONTEXT_COLS = ("id, org_uid::text AS uid, name, org_type, COALESCE(plan_code, plan_type) AS plan_type, "
                 "status, owner_user_id, lifecycle_state, access_mode, seat_limit, entitlement_version")


def _context_row(org_id: int | None = None, *, uid: str | None = None) -> dict | None:
    if uid is not None:
        try:
            return fetch_one(f"SELECT {_CONTEXT_COLS} FROM organizations WHERE org_uid::text = %s", [uid])
        except Exception:
            return None
    if org_id is None:
        return None
    return fetch_one(f"SELECT {_CONTEXT_COLS} FROM organizations WHERE id = %s", [org_id])


def _to_context(row: dict) -> ContextInfo:
    return ContextInfo(int(row["id"]), str(row["uid"]), row.get("name") or "", row.get("org_type") or "firm",
                       row.get("plan_type") or "default", row.get("status") or "active", row.get("owner_user_id"),
                       row.get("lifecycle_state") or "active", row.get("access_mode") or "full",
                       row.get("seat_limit"), int(row.get("entitlement_version") or 0))


#: Organization lifecycle states whose context can be entered at all.
#:
#: Only the provisioning states are excluded: a half-built organization is not
#: a workspace. Suspended, archived and terminated organizations DO resolve —
#: what they allow once inside is the engine's business
#: (`registry.LIFECYCLE_ACCESS`), because an owner who cannot reach their
#: suspended workspace cannot export from it or lift the suspension either.
USABLE_LIFECYCLE: frozenset[str] = frozenset({"ready", "active", "suspended", "archived", "terminated"})


def _membership_valid(row: dict | None, now: datetime) -> bool:
    if not row or row.get("status") != "active" or (row.get("seat_status") or "active") != "active":
        return False
    if row.get("starts_at") and row["starts_at"] > now:
        return False
    if row.get("ends_at") and row["ends_at"] <= now:
        return False
    return True


def _membership(org_id: int, user_id: int) -> dict | None:
    return fetch_one(
        """
        SELECT m.id, m.membership_uid::text AS membership_uid, m.status, m.seat_status, m.starts_at,
               m.ends_at, m.role_id, m.profile_id, m.title, m.role AS legacy_role,
               r.key AS role_key, r.name AS role_name, r.profile_id AS role_profile_id
        FROM organization_members m
        LEFT JOIN authz_roles r ON r.id = m.role_id
        WHERE m.organization_id = %s AND m.user_id = %s
        """,
        [org_id, user_id],
    )


def context_is_usable(ctx_row: dict | None, user_id: int) -> bool:
    """Can this user work in this context right now?"""
    if not ctx_row:
        return False
    org_type = ctx_row.get("org_type")
    if org_type == "platform":
        return False
    if (ctx_row.get("lifecycle_state") or "active") not in USABLE_LIFECYCLE:
        # Provisioning, provisioning_failed, suspended, archived, terminated:
        # not a context anyone works in, however their membership looks.
        return False
    if org_type == "individual":
        return ctx_row.get("owner_user_id") == user_id and ctx_row.get("status") in ("active", None)
    if ctx_row.get("status") not in ("active", None):
        return False
    return _membership_valid(_membership(int(ctx_row["id"]), user_id), clock.now())


def personal_context_id(user_id: int) -> int | None:
    row = fetch_one(
        "SELECT id FROM organizations WHERE org_type = 'individual' AND owner_user_id = %s", [user_id]
    )
    return int(row["id"]) if row else None


def ensure_personal_context(user_id: int, *, display_name: str | None = None) -> int:
    """Every user has exactly one Personal context. Create it if it is missing."""
    existing = personal_context_id(user_id)
    if existing is not None:
        return existing
    from Backend.authz import contexts

    return contexts.create_personal_context(user_id, display_name=display_name)


def resolve_context(user_id: int, *, hint_uid: str | None, session_org_id: int | None) -> int:
    """The context this request runs in.

    1. the hinted context, if the user may work there;
    2. otherwise the session's context, if still valid;
    3. otherwise the user's Personal context (created if missing).

    Never another organization the user did not ask for.
    """
    if hint_uid:
        row = _context_row(uid=hint_uid)
        if row and context_is_usable(row, user_id):
            return int(row["id"])
    if session_org_id is not None:
        row = _context_row(session_org_id)
        if row and context_is_usable(row, user_id):
            return int(row["id"])
    return ensure_personal_context(user_id)


# ---------------------------------------------------------------------------
# Snapshot loading
# ---------------------------------------------------------------------------

_snapshots: dict[tuple[int, int], Snapshot] = {}
_snap_lock = threading.Lock()
SNAPSHOT_MAX_AGE_S = 60.0


def _active_window(row: dict, now: datetime, start_key: str = "starts_at", end_key: str = "expires_at") -> bool:
    start, end = row.get(start_key), row.get(end_key)
    return (start is None or start <= now) and (end is None or end > now)


def _profile_rules(profile_id: int | None) -> dict | None:
    if profile_id is None:
        return None
    row = fetch_one("SELECT rules FROM authz_profiles WHERE id = %s AND archived_at IS NULL", [profile_id])
    return registry.validate_rules(row["rules"]) if row else None


def _active_policy(org_id: int) -> tuple[dict, int | None]:
    row = fetch_one(
        "SELECT version, settings FROM org_policies WHERE organization_id = %s AND status = 'active'", [org_id]
    )
    policy = dict(registry.DEFAULT_POLICY)
    if row:
        policy.update(row["settings"] or {})
        return policy, int(row["version"])
    return policy, None


EMPTY_RULES = {"matter_scope": "none", "clearance": "client_shareable", "features": {}, "capabilities": []}


def _next_change(now: datetime, rows: list[dict], *pairs: tuple[str, str]) -> datetime | None:
    moments = [r[k] for r in rows for pair in pairs for k in pair if r.get(k) is not None and r[k] > now]
    return min(moments) if moments else None


def load_snapshot(org_id: int, user_id: int, versions: tuple[int, int]) -> Snapshot:
    # The database's own time, read now: every row loaded below was committed
    # before this instant, so a grant written a moment ago is never mistaken
    # for one that has not started (an estimated clock can be behind by ms).
    now = fetch_one("SELECT clock_timestamp() AS now")["now"]
    membership = _membership(org_id, user_id)
    rules = EMPTY_RULES
    role_key = None
    if _membership_valid(membership, now):
        role_key = membership.get("role_key")
        profile_id = membership.get("profile_id") or membership.get("role_profile_id")
        rules = _profile_rules(profile_id) or EMPTY_RULES
    else:
        membership = membership if membership else None

    team_ids = frozenset(int(r["team_id"]) for r in fetch_all(
        """
        SELECT tm.team_id FROM team_members tm JOIN teams t ON t.id = tm.team_id
        WHERE tm.organization_id = %s AND tm.user_id = %s AND t.archived_at IS NULL
        """,
        [org_id, user_id],
    ))

    assignments: list[Assignment] = []
    assignment_rows = fetch_all(
        """
        SELECT a.id, a.assignment_uid::text AS uid, a.matter_id, a.subject_type, a.subject_id,
               a.assignment_role, a.scope, a.starts_at, a.ends_at, p.rules AS profile_rules
        FROM matter_assignments a
        LEFT JOIN authz_profiles p ON p.id = a.profile_id AND p.archived_at IS NULL
        WHERE a.organization_id = %s AND a.status = 'active'
          AND ((a.subject_type = 'user' AND a.subject_id = %s)
               OR (a.subject_type = 'team' AND a.subject_id = ANY(%s)))
        """,
        [org_id, user_id, list(team_ids)],
    )
    for r in assignment_rows:
        if not _active_window(r, now, "starts_at", "ends_at"):
            continue
        scope = r.get("scope") or {}
        features = scope.get("features") if isinstance(scope, dict) else None
        assignments.append(Assignment(
            int(r["id"]), r["uid"], int(r["matter_id"]), r["subject_type"], int(r["subject_id"]),
            r["assignment_role"],
            registry.validate_rules(r["profile_rules"]) if r.get("profile_rules") else None,
            frozenset(features) if features else None,
        ))

    role_id = membership.get("role_id") if membership else None
    grants: list[Grant] = []
    grant_rows = fetch_all(
        """
        SELECT id, grant_uid::text AS uid, subject_type, subject_id, scope_type, matter_id, feature,
               resource_type, resource_id, verbs, effect, clearance, starts_at, expires_at
        FROM authz_grants
        WHERE organization_id = %s AND revoked_at IS NULL
          AND ((subject_type = 'user' AND subject_id = %s)
               OR (subject_type = 'team' AND subject_id = ANY(%s))
               OR (subject_type = 'role' AND subject_id = %s))
        """,
        [org_id, user_id, list(team_ids), role_id if role_id is not None else -1],
    )
    for r in grant_rows:
        if not _active_window(r, now):
            continue
        grants.append(Grant(
            int(r["id"]), r["uid"], r["subject_type"], int(r["subject_id"]), r["scope_type"],
            r.get("matter_id"), r.get("feature"), r.get("resource_type"), r.get("resource_id"),
            frozenset(r.get("verbs") or []), r["effect"], r.get("clearance"), r.get("expires_at"),
        ))

    walled_matters: set[int] = set()
    walled_resources: set[tuple[str, int]] = set()
    for r in fetch_all(
        """
        SELECT w.scope_type, w.matter_id, w.resource_type, w.resource_id
        FROM ethical_walls w JOIN ethical_wall_members m ON m.wall_id = w.id
        WHERE w.organization_id = %s AND w.status = 'active'
          AND ((m.subject_type = 'user' AND m.subject_id = %s)
               OR (m.subject_type = 'team' AND m.subject_id = ANY(%s)))
        """,
        [org_id, user_id, list(team_ids)],
    ):
        if r["scope_type"] == "matter":
            walled_matters.add(int(r["matter_id"]))
        else:
            walled_resources.add((r["resource_type"], int(r["resource_id"])))

    policy, policy_version = _active_policy(org_id)
    changes = [c for c in (
        _next_change(now, assignment_rows, ("starts_at", "ends_at")),
        _next_change(now, grant_rows, ("starts_at", "expires_at")),
        _next_change(now, [membership] if membership else [], ("starts_at", "ends_at")),
    ) if c is not None]
    return Snapshot(membership, role_key, rules, team_ids, assignments, grants,
                    frozenset(walled_matters), frozenset(walled_resources), policy, policy_version, versions,
                    min(changes) if changes else None)


def snapshot_for(org_id: int, user_id: int) -> Snapshot:
    """The cached snapshot, rebuilt whenever either version moved.

    Fails closed: if versions cannot be read, the exception propagates and the
    request is refused rather than served from a possibly stale cache.
    """
    versions = read_versions(org_id, user_id)
    key = (org_id, user_id)
    with _snap_lock:
        cached = _snapshots.get(key)
    if (cached is not None and cached.versions == versions
            and time.monotonic() - cached.loaded_at < SNAPSHOT_MAX_AGE_S):
        # Time-bound grants and assignments can lapse without any write; a
        # short maximum age bounds how long an expired one could be cached.
        if not _has_lapsed(cached):
            return cached
    snap = load_snapshot(org_id, user_id, versions)
    with _snap_lock:
        _snapshots[key] = snap
    return snap


def _has_lapsed(snap: Snapshot) -> bool:
    """Has a time window loaded into this snapshot opened or closed since?"""
    return snap.next_change is not None and snap.next_change <= clock.now()


def clear_cache() -> None:
    with _snap_lock:
        _snapshots.clear()


# ---------------------------------------------------------------------------
# Building principals
# ---------------------------------------------------------------------------


def _platform_role(user_id: int) -> str | None:
    row = fetch_one("SELECT role FROM platform_staff WHERE user_id = %s", [user_id])
    return row["role"] if row else None


def platform_grants(user_id: int) -> frozenset[tuple[str, int | None]]:
    """Which Command Center capabilities this member of staff has been given.

    `(capability, organization_id)`, where a None organization means the grant
    is platform-wide. The expiry is in the WHERE clause rather than left to a
    sweeper, for the reason `support/service.py::live_grant` gives: a sweeper
    that never runs must not be able to extend someone's access.

    Returns nothing when `platform_governance.sql` has not been applied, which
    refuses every capability that requires a grant. That is the safe direction:
    a deployment without the table has no Command Center to authorize for.
    """
    from Backend.db import table_exists

    if not table_exists("platform_capability_grants"):
        return frozenset()
    rows = fetch_all(
        """
        SELECT capability, organization_id
        FROM platform_capability_grants
        WHERE user_id = %s
          AND revoked_at IS NULL
          AND (expires_at IS NULL OR expires_at > NOW())
        """,
        [user_id],
    )
    return frozenset(
        (r["capability"], r["organization_id"] if r["organization_id"] is None else int(r["organization_id"]))
        for r in rows
    )


def _mfa_enabled(user_id: int) -> bool:
    row = fetch_one("SELECT totp_enabled FROM user_credentials WHERE user_id = %s", [user_id])
    return bool(row and row.get("totp_enabled"))


def user_principal(user_id: int, org_id: int, *, session_uid: str | None = None,
                   correlation_id: str | None = None) -> Principal:
    """A user working in `org_id`. The context is taken as given here — callers
    resolve it first (`resolve_context`) or pass a context they must then have
    checked (a job's recorded tenant is re-validated by `context_is_usable`)."""
    user = fetch_one(
        "SELECT id, user_uid::text AS user_uid, email, status FROM app_users WHERE id = %s", [user_id]
    )
    if not user:
        return ANONYMOUS
    ctx_row = _context_row(org_id)
    context = _to_context(ctx_row) if ctx_row else None
    role = _platform_role(int(user["id"]))
    principal = Principal(
        kind="user", user_id=int(user["id"]), user_uid=user["user_uid"], email=user["email"],
        account_status=user.get("status") or "active", session_uid=session_uid, context=context,
        platform_role=role, mfa_enabled=_mfa_enabled(int(user["id"])) if role else False,
        correlation_id=correlation_id,
    )
    if context is not None and not context.personal:
        principal.snapshot = snapshot_for(context.id, principal.user_id)
    return principal


def service_principal(service: str, org_id: int | None = None, *, acting_for: int | None = None) -> Principal:
    ctx_row = _context_row(org_id) if org_id is not None else None
    return Principal(kind="service", service=service, context=_to_context(ctx_row) if ctx_row else None,
                     acting_for=acting_for)


def external_principal(identity_id: int, session_uid: str | None) -> Principal:
    return Principal(kind="external", identity_id=identity_id, external_session_uid=session_uid)


def support_principal(user_id: int, org_row: dict, grant: dict) -> Principal:
    """A Madhav.ai staff member acting under an approved support grant.

    Not a context switch and not a membership: it exists for one request
    against one named organization, carries only the capabilities that grant
    was approved for, and the engine refuses every resource action for it.
    """
    row = fetch_one("SELECT user_uid::text AS uid, email, status FROM app_users WHERE id = %s", [user_id])
    return Principal(kind="support", user_id=int(user_id),
                     user_uid=(row or {}).get("uid"), email=(row or {}).get("email"),
                     account_status=(row or {}).get("status"),
                     context=_to_context(org_row), support_grant=dict(grant),
                     platform_role=_platform_role(int(user_id)), mfa_enabled=_mfa_enabled(int(user_id)))


# Request-scoped cache. The auth middleware opens a holder per request; the
# principal is built on first use and reused for the rest of that request.
# A dict (not the principal itself) so a sync route running in a threadpool
# copy of the context still fills the same holder.
_request_holder: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "madhav_principal_holder", default=None)


def open_request_scope() -> contextvars.Token:
    return _request_holder.set({})


def close_request_scope(token: contextvars.Token) -> None:
    _request_holder.reset(token)


@contextmanager
def acting_as(principal: Principal):
    """Run a block (a job, a script) as an explicit principal."""
    token = _request_holder.set({"principal": principal})
    try:
        yield principal
    finally:
        _request_holder.reset(token)


def replace_current(principal: Principal) -> None:
    """Swap the principal of the current scope (a job re-authorizing mid-run)."""
    holder = _request_holder.get()
    if holder is not None:
        holder["principal"] = principal


def current_principal() -> Principal:
    """The principal of the current request (or job).

    Built from the identity the auth middleware resolved. Outside a request it
    is built from `get_current_context()` — the dev identity while
    AUTH_DISABLED, otherwise NotAuthenticated propagates.
    """
    holder = _request_holder.get()
    if holder is not None and holder.get("principal") is not None:
        return holder["principal"]
    from Backend.auth.context import get_current_context

    ctx = get_current_context()
    if ctx.get("external_identity_id"):
        principal = external_principal(int(ctx["external_identity_id"]), ctx.get("external_session_uid"))
    else:
        from Backend.security.request_context import get_request_id

        # The request id rides on the principal, so every audit row this
        # request writes can be joined to its log lines and to any error shown.
        principal = user_principal(int(ctx["user_id"]), int(ctx["organization_id"]),
                                   session_uid=ctx.get("session_uid"), correlation_id=get_request_id())
    if holder is not None:
        holder["principal"] = principal
    return principal
