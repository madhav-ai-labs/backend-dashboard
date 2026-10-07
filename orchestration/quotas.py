"""§10 / §20 — hierarchical quotas: GLOBAL → ORGANIZATION → USER → CASE.

Every limit is configuration (`quota_limits`, per plan tier) — nothing here
hard-codes a business number. Three kinds of limit:

  concurrent_jobs        active jobs in scope (optionally per queue class)
  requests_per_minute    a token bucket per scope
  tokens_per_day         model tokens already used today, plus this request's estimate
  model_tokens_per_minute  a token bucket per (organisation, model) — §20

Checked inside the submit transaction, under a per-organisation advisory lock,
so two simultaneous requests cannot both squeeze under a concurrency limit. A
refusal rolls the whole transaction back — including any bucket it had already
debited — and is raised as `quota_exceeded` (429) with a Retry-After.

The same code path runs in development with a single lawyer; the defaults are
simply generous enough that it never refuses them.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from Backend.orchestration import control_plane
from Backend.orchestration.contracts import OrchestrationError, QueueClass, ResourceProfile, TenantContext

ACTIVE = ("created", "queued", "running", "committing", "retrying")


@dataclass(frozen=True)
class QuotaCheck:
    scope: str
    metric: str
    queue_class: str
    limit: float
    used: float

    def as_dict(self) -> dict[str, Any]:
        return {"scope": self.scope, "metric": self.metric, "queue_class": self.queue_class,
                "limit": self.limit, "used": self.used}


def _scope_filter(scope: str, tenant: TenantContext) -> tuple[str, list[Any]] | None:
    if scope == "global":
        return "TRUE", []
    if scope == "organization":
        return "organization_id = %s", [tenant.organization_id]
    if scope == "user":
        if tenant.user_id is None:
            return None
        return "organization_id = %s AND user_id = %s", [tenant.organization_id, tenant.user_id]
    if scope == "case":
        if not tenant.case_uid:
            return None
        return "case_uid = %s", [tenant.case_uid]
    return None


def _scope_key(scope: str, tenant: TenantContext) -> str | None:
    return {
        "global": "global",
        "organization": f"org:{tenant.organization_id}",
        "user": f"user:{tenant.user_id}" if tenant.user_id is not None else None,
        "case": f"case:{tenant.case_uid}" if tenant.case_uid else None,
    }.get(scope)


def _bucket_take(cur, bucket_key: str, *, capacity: float, per_second: float, cost: float) -> float | None:
    """Debit a token bucket. Returns None if allowed, else seconds until it would be."""
    cur.execute(
        """
        INSERT INTO rate_buckets (bucket_key, tokens, capacity, refill_per_s) VALUES (%s, %s, %s, %s)
        ON CONFLICT (bucket_key) DO NOTHING
        """,
        [bucket_key, capacity, capacity, per_second],
    )
    cur.execute(
        """
        SELECT tokens, EXTRACT(EPOCH FROM (NOW() - updated_at)) AS elapsed
        FROM rate_buckets WHERE bucket_key = %s FOR UPDATE
        """,
        [bucket_key],
    )
    row = cur.fetchone()
    tokens = min(capacity, float(row["tokens"]) + float(row["elapsed"]) * per_second)
    if tokens < cost:
        return (cost - tokens) / per_second if per_second > 0 else 3600.0
    cur.execute(
        "UPDATE rate_buckets SET tokens = %s, capacity = %s, refill_per_s = %s, updated_at = NOW() WHERE bucket_key = %s",
        [tokens - cost, capacity, per_second, bucket_key],
    )
    return None


def check(cur, tenant: TenantContext, *, queue_class: QueueClass, profile: ResourceProfile,
          model: str | None = None) -> list[QuotaCheck]:
    """Enforce every applicable limit. Returns what was checked; raises quota_exceeded."""
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"quota:org:{tenant.organization_id}"])
    checked: list[QuotaCheck] = []
    for limit in control_plane.quota_limits(tenant.plan_type):
        scope, metric, klass = limit["scope"], limit["metric"], limit["queue_class"]
        value = float(limit["limit_value"])
        if klass not in ("*", queue_class.value):
            continue

        if metric == "concurrent_jobs":
            flt = _scope_filter(scope, tenant)
            if flt is None:
                continue
            where, params = flt
            if klass != "*":
                where += " AND queue_class = %s"
                params = [*params, klass]
            cur.execute(f"SELECT count(*) AS n FROM orch_jobs WHERE status = ANY(%s) AND {where}",
                        [list(ACTIVE), *params])
            used = float(cur.fetchone()["n"])
            checked.append(QuotaCheck(scope, metric, klass, value, used))
            if used >= value:
                raise OrchestrationError(
                    "quota_exceeded",
                    f"You already have {int(used)} requests running here — the limit is {int(value)}. "
                    "Please wait for one to finish.",
                    retry_after_s=15.0, data={"quota": checked[-1].as_dict()},
                )

        elif metric == "requests_per_minute":
            key = _scope_key(scope, tenant)
            if key is None:
                continue
            wait = _bucket_take(cur, f"rpm:{key}", capacity=value, per_second=value / 60.0, cost=1.0)
            checked.append(QuotaCheck(scope, metric, klass, value, 0))
            if wait is not None:
                raise OrchestrationError(
                    "quota_exceeded", "Too many requests in a short time. Please try again in a moment.",
                    retry_after_s=max(1.0, wait), data={"quota": checked[-1].as_dict()},
                )

        elif metric == "tokens_per_day" and profile.llm_tokens_est:
            flt = _scope_filter(scope, tenant)
            if flt is None:
                continue
            where, params = flt
            midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            cur.execute(
                f"SELECT COALESCE(SUM(tokens_input + tokens_output), 0) AS used FROM orch_jobs "
                f"WHERE created_at >= %s AND {where}",
                [midnight, *params],
            )
            used = float(cur.fetchone()["used"])
            checked.append(QuotaCheck(scope, metric, klass, value, used))
            if used + profile.llm_tokens_est > value:
                seconds = (midnight + timedelta(days=1) - datetime.now(timezone.utc)).total_seconds()
                raise OrchestrationError(
                    "quota_exceeded", "The daily AI usage limit has been reached.",
                    retry_after_s=seconds, data={"quota": checked[-1].as_dict()},
                )

        elif metric == "model_tokens_per_minute" and profile.llm_tokens_est:
            key = _scope_key(scope, tenant)
            if key is None:
                continue
            wait = _bucket_take(cur, f"tpm:{key}:{model or 'any'}", capacity=value, per_second=value / 60.0,
                                cost=float(profile.llm_tokens_est))
            checked.append(QuotaCheck(scope, metric, klass, value, 0))
            if wait is not None:
                raise OrchestrationError(
                    "quota_exceeded", "The model is being used heavily by this account. Please try again shortly.",
                    retry_after_s=max(1.0, wait), data={"quota": checked[-1].as_dict()},
                )
    _plan_ai_runs(cur, tenant, queue_class, checked)
    return checked


def _plan_ai_runs(cur, tenant: TenantContext, queue_class: QueueClass, checked: list[QuotaCheck]) -> None:
    """The plan's own daily count of AI runs (`ai_runs_per_day`).

    Separate from `quota_limits`, which is operational capacity the platform
    tunes: this is the number the customer's plan states, read from their
    entitlement. It was stored on every plan and enforced nowhere. Platform
    work (prefetch, healing) is the system tenant and has no plan to count.
    """
    if queue_class is not QueueClass.AI or tenant.system or tenant.organization_id is None:
        return
    from Backend.authz import entitlements

    allowed = entitlements.load(int(tenant.organization_id)).limit("ai_runs_per_day")
    if allowed is None:
        return
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    cur.execute("SELECT count(*) AS n FROM orch_jobs WHERE organization_id = %s AND queue_class = 'ai' "
                "AND created_at >= %s", [tenant.organization_id, midnight])
    used = float(cur.fetchone()["n"])
    checked.append(QuotaCheck("plan", "ai_runs_per_day", QueueClass.AI.value, float(allowed), used))
    if used >= float(allowed):
        seconds = (midnight + timedelta(days=1) - datetime.now(timezone.utc)).total_seconds()
        raise OrchestrationError(
            "quota_exceeded",
            f"Today's AI limit for this plan ({int(allowed)} runs) has been reached. It resets at midnight UTC.",
            retry_after_s=seconds, data={"quota": checked[-1].as_dict()},
        )


def take_rate(cur, tenant: TenantContext, metric: str, *, scope: str = "user",
              default_per_minute: float, cost: float = 1.0, message: str | None = None) -> None:
    """Debit one named per-minute allowance outside a job submission.

    For a path where a single human action fans out into several jobs — opening
    a judgment queues up to nine prefetch generations — the limit belongs to
    the action, not to each job it becomes. The limit comes from
    `quota_limits` when the plan declares one, so it is configurable like every
    other, and falls back to `default_per_minute`.
    """
    key = _scope_key(scope, tenant)
    if key is None:
        return
    value = default_per_minute
    for limit in control_plane.quota_limits(tenant.plan_type):
        if limit["scope"] == scope and limit["metric"] == metric:
            value = float(limit["limit_value"])
            break
    wait = _bucket_take(cur, f"{metric}:{key}", capacity=value, per_second=value / 60.0, cost=cost)
    if wait is not None:
        raise OrchestrationError(
            "quota_exceeded", message or "Too many requests in a short time. Please try again in a moment.",
            retry_after_s=max(1.0, wait),
            data={"quota": QuotaCheck(scope, metric, "*", value, value).as_dict()},
        )


def usage(tenant: TenantContext) -> list[dict[str, Any]]:
    """Current usage against every limit, for the operations screen. Read-only."""
    from Backend.db import fetch_one

    out = []
    for limit in control_plane.quota_limits(tenant.plan_type):
        scope, metric, klass = limit["scope"], limit["metric"], limit["queue_class"]
        flt = _scope_filter(scope, tenant)
        if flt is None:
            continue
        where, params = flt
        used: float | None = None
        if metric == "concurrent_jobs":
            if klass != "*":
                where += " AND queue_class = %s"
                params = [*params, klass]
            used = float(fetch_one(f"SELECT count(*) AS n FROM orch_jobs WHERE status = ANY(%s) AND {where}",
                                   [list(ACTIVE), *params])["n"])
        elif metric == "tokens_per_day":
            midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            used = float(fetch_one(
                f"SELECT COALESCE(SUM(tokens_input + tokens_output), 0) AS n FROM orch_jobs WHERE created_at >= %s AND {where}",
                [midnight, *params])["n"])
        out.append({"scope": scope, "metric": metric, "queue_class": klass,
                    "limit": float(limit["limit_value"]), "used": used})
    return out
