"""§6 — the control plane: small, consistent, read on every admission decision.

Plans, roles, quota limits, model configuration and external-LLM authorization.
Everything here is read far more often than it changes, so it is cached — with
the short TTLs §19 requires for anything touching authorization.

Operation executors (the data plane) never read these tables directly; the
migration check scans for it. If an executor needs a control-plane fact, it gets
it from its JobContext, which got it from here.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from Backend.config import get_settings
from Backend.db import fetch_all, fetch_one
from Backend.orchestration import cache
from Backend.orchestration.contracts import OrchestrationError, TenantContext


def _authz_version(organization_id: int | None, user_id: int | None = None) -> str:
    """The organization's (and optionally the member's) authorization version.

    Every cache key below carries it, so a permission, plan or policy change
    makes the old entries unreachable immediately instead of lingering for a
    TTL. Reading it is one indexed row that the request has already paid for.
    """
    from Backend.authz.principal import read_versions

    if organization_id is None:
        return "0"
    try:
        org_version, user_version = read_versions(int(organization_id), user_id)
    except Exception:
        # Fail closed: no version means no cache entry is reused.
        import secrets as _secrets

        return f"unknown-{_secrets.token_hex(4)}"
    return f"{org_version}.{user_version}" if user_id is not None else str(org_version)


def plan_for(organization_id: int) -> str:
    def load() -> str:
        row = fetch_one("SELECT COALESCE(plan_code, plan_type) AS plan FROM organizations WHERE id = %s",
                        [organization_id])
        return (row or {}).get("plan") or "default"

    return cache.cached(cache.key("plan", tenant=organization_id, version=_authz_version(organization_id)),
                        60.0, load)


def role_for(organization_id: int, user_id: int | None) -> str | None:
    """The member's role key, for display and telemetry only. Every decision
    goes through `authz` (see `principal_for` / `require_admin`)."""
    if user_id is None:
        return None

    def load() -> str | None:
        row = fetch_one(
            """
            SELECT COALESCE(r.key, m.role) AS role FROM organization_members m
            LEFT JOIN authz_roles r ON r.id = m.role_id
            WHERE m.organization_id = %s AND m.user_id = %s AND m.status = 'active'
            """,
            [organization_id, user_id],
        )
        return (row or {}).get("role")

    return cache.cached(cache.key("role", tenant=organization_id, user=user_id,
                                  version=_authz_version(organization_id, user_id)),
                        cache.PERMISSION_TTL_S, load)


def tenant_from_request(*, matter_id: int | None = None, case_uid: str | None = None) -> TenantContext:
    """The TenantContext for whoever is making the current request."""
    from Backend.auth.context import get_current_context

    ctx = get_current_context()
    org = int(ctx["organization_id"])
    user = int(ctx["user_id"]) if ctx.get("user_id") is not None else None
    return TenantContext(
        organization_id=org,
        user_id=user,
        plan_type=plan_for(org),
        role=role_for(org, user),
        matter_id=matter_id,
        case_uid=case_uid,
    )


def system_tenant(*, case_uid: str | None = None) -> TenantContext:
    """The platform acting for itself — healing, research prefetch, drills.

    Recorded against the Madhav.ai platform context, which has no members, so
    platform work never lands in anyone's workspace or job list."""
    from Backend.authz.contexts import platform_context_id

    org = platform_context_id()
    return TenantContext(organization_id=org, user_id=None, plan_type=plan_for(org), role="system",
                         case_uid=case_uid, system=True)


def identity_for(tenant: TenantContext) -> dict[str, Any]:
    """The `auth.context` identity a job acts as on its own thread.

    Services read the caller from a ContextVar, and a job thread starts with an
    empty context — so execution re-establishes exactly the identity that was
    admitted, never whatever the process default happens to be.
    """
    def load() -> dict[str, Any]:
        org = fetch_one("SELECT id, org_uid::text AS org_uid FROM organizations WHERE id = %s",
                        [tenant.organization_id]) or {}
        identity: dict[str, Any] = {"organization_id": tenant.organization_id,
                                    "organization_uid": org.get("org_uid"), "user_id": tenant.user_id,
                                    "user_uid": None, "user_email": None}
        if tenant.user_id is not None:
            user = fetch_one("SELECT user_uid::text AS user_uid, email FROM app_users WHERE id = %s",
                             [tenant.user_id]) or {}
            identity.update(user_uid=user.get("user_uid"), user_email=user.get("email"))
        return identity

    return dict(cache.cached(cache.key("identity", tenant=tenant.organization_id, user=tenant.user_id,
                                       system=tenant.system,
                                       version=_authz_version(tenant.organization_id, tenant.user_id)),
                             cache.PERMISSION_TTL_S, load))


def principal_for(tenant: TenantContext):
    """The authorization principal a tenant context acts as.

    A user's context is re-validated here — a job recorded for an organization
    the user has since left gets an anonymous principal, which nothing allows."""
    from Backend.authz.principal import ANONYMOUS, context_is_usable, service_principal, user_principal

    if tenant.system or tenant.user_id is None:
        return service_principal("orchestration", tenant.organization_id)
    row = fetch_one("SELECT id, org_type, status, owner_user_id FROM organizations WHERE id = %s",
                    [tenant.organization_id])
    if not context_is_usable(row, tenant.user_id):
        return ANONYMOUS
    return user_principal(tenant.user_id, tenant.organization_id)


def can_operate(tenant: TenantContext, capability: str = "ops.view") -> bool:
    """Operational visibility: platform work, or `ops.view` in this context."""
    if tenant.system:
        return True
    from Backend.authz import engine

    return engine.authorize_capability(principal_for(tenant), capability).allowed


def require_admin(tenant: TenantContext, capability: str = "ops.view") -> None:
    if not can_operate(tenant, capability):
        raise OrchestrationError("permission_denied", "You do not have permission to do that.")


def quota_limits(plan_type: str) -> list[dict[str, Any]]:
    def load() -> list[dict[str, Any]]:
        rows = fetch_all(
            "SELECT plan_type, scope, metric, queue_class, limit_value FROM quota_limits WHERE plan_type IN (%s, 'default')",
            [plan_type],
        )
        # A plan's own row overrides the default for the same (scope, metric, class).
        chosen: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in sorted(rows, key=lambda r: r["plan_type"] != "default"):
            chosen[(r["scope"], r["metric"], r["queue_class"])] = {**r, "limit_value": float(r["limit_value"])}
        return list(chosen.values())

    # Keyed by the plan rather than an organization: the rows are the plan's.
    # A plan's limits changing is a catalogue edit, which the 60s TTL covers.
    return cache.cached(cache.key("quota_limits", tenant=plan_type, version="plan"), 60.0, load)


def plan_weight(plan_type: str) -> float:
    """Fair-share weight per plan tier (§10)."""
    weights = _json_setting("orchestration_plan_weights", {"default": 1.0})
    return float(weights.get(plan_type, weights.get("default", 1.0)))


def reserved_capacity() -> dict[int, dict[str, int]]:
    """§34 — minimum reserved workers per organisation, per pool."""
    raw = _json_setting("orchestration_reserved_capacity", {})
    return {int(org): {str(k): int(v) for k, v in pools.items()} for org, pools in raw.items()}


def urgent_plans() -> frozenset[str]:
    """Plans whose contract carries an SLO — every request is URGENT."""
    return frozenset(_json_setting("orchestration_urgent_plans", []))


def upcoming_deadline(organization_id: int, matter_id: int | None, *, within_hours: float = 48.0) -> dict[str, Any] | None:
    """A hearing or deadline on this matter's calendar within the window, if any.

    A verifiable signal (§14): URGENT comes from the calendar, never from the client.
    """
    if matter_id is None:
        return None
    now = datetime.now(timezone.utc)
    rows = fetch_all(
        """
        SELECT event_uid::text AS event_uid, title, event_type, starts_at
        FROM workspace_events
        WHERE organization_id = %s AND matter_id = %s
          AND event_type IN ('hearing', 'deadline', 'filing')
          AND starts_at BETWEEN %s AND %s
        ORDER BY starts_at LIMIT 1
        """,
        [organization_id, matter_id, now - timedelta(hours=1), now + timedelta(hours=within_hours)],
    )
    return rows[0] if rows else None


def external_llm_authorization(organization_id: int) -> dict[str, Any]:
    """An organisation's explicit decision about sending case data to an external model.

    Stored on `organizations.metadata.external_llm`. Absent means NOT authorized —
    whatever providers happen to be configured on the server.
    """
    def load() -> dict[str, Any]:
        row = fetch_one("SELECT metadata FROM organizations WHERE id = %s", [organization_id])
        meta = (row or {}).get("metadata") or {}
        return dict(meta.get("external_llm") or {})

    return cache.cached(cache.key("external_llm", tenant=organization_id,
                                  version=_authz_version(organization_id)),
                        cache.PERMISSION_TTL_S, load)


def local_models() -> list[str]:
    """The ordered local model list: primary first, optional second after it."""
    settings = get_settings()
    configured = [m.strip() for m in (getattr(settings, "llm_local_models", "") or "").split(",") if m.strip()]
    primary = settings.ollama_model.strip()
    ordered = configured or [primary]
    if primary and primary not in ordered:
        ordered.insert(0, primary)
    return ordered


def model_vram_gb(model: str) -> float:
    table = _json_setting("local_model_vram_gb", {})
    if model in table:
        return float(table[model])
    # A conservative guess from the name, so an unknown model is not assumed free.
    lowered = model.lower()
    for size, gb in (("70b", 42.0), ("32b", 20.0), ("14b", 9.5), ("13b", 9.0), ("8b", 5.5), ("7b", 5.0), ("4b", 3.0), ("3b", 2.5)):
        if size in lowered:
            return gb
    return 6.0


def model_cost_per_1k(model: str) -> tuple[float, float]:
    """(input, output) cost per 1k tokens. Local models cost nothing to call."""
    table = _json_setting("model_cost_per_1k", {})
    rates = table.get(model)
    if rates:
        return float(rates[0]), float(rates[1])
    return 0.0, 0.0


def _json_setting(name: str, default: Any) -> Any:
    raw = getattr(get_settings(), name, None)
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default
