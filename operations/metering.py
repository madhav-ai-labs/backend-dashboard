"""What the product was actually used for, across every tenant.

    metering.totals(days=30)         jobs, tokens and cost by operation and model
    metering.by_organization()       each workspace's usage against its own plan
    metering.organization(uid)       one workspace in detail

## There is no usage table, and that is the design

The plan for this stage named `usage_events`, `usage_rollups` and
`usage_quotas`. Inspection says all three already exist under other names, and
adding them would have created a second source of truth for how much a customer
used — the exact drift this repository keeps getting caught by.

* **The event stream is `orch_jobs`.** Every expensive thing goes through
  `request_manager.submit`, so every one of them is a job row carrying its
  organization, operation, model, `tokens_input`, `tokens_output`,
  `cost_estimate`, `cost_actual` and its timings.
* **It is already durable.** `retention/deletion.py::scrub_job_records` empties
  a finished job's `payload`, `result` and `error_detail` and **keeps the row**,
  in its own words, "for counting and for provenance". So the metering fields
  survive the retention sweep by design. A rollup table would be an
  optimisation, and over the number of jobs this deployment has, a premature
  one — a materialised view is the answer if it ever matters, not a second
  write path.
* **The quotas are `quota_limits` and the plan's own limits.** Two layers that
  already exist: operational capacity the platform tunes, and the number the
  customer's plan states.

## Counted exactly as the enforcement counts

This is the rule that matters most here. If this surface counted AI runs over a
rolling 24 hours while `orchestration/quotas.py::_plan_ai_runs` counts them
since midnight UTC, the Command Center would show a figure that disagreed with
the refusal the customer just received — and somebody would be asked to explain
it. So the definitions below are copied from the enforcing code, named, and
pinned by `scratchpad/metering_check` reading both.

    ai_runs_per_day     jobs with queue_class 'ai' since midnight UTC
    exports_per_month   export_jobs in the last 30 days, excluding failed ones

## No customer content

Aggregates and organization names. Never a payload, a result, a matter or a
person — the same column discipline as `operations/jobs.py`, for the same
reason.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from Backend.db import fetch_all, fetch_one, table_exists

#: How the enforcing code defines each plan limit. Copied deliberately and
#: named so the two can be compared, rather than re-derived and left to drift.
DEFINITIONS: dict[str, str] = {
    "ai_runs_per_day": "Jobs on the AI queue created since midnight UTC "
                       "(orchestration/quotas.py::_plan_ai_runs).",
    "exports_per_month": "Export jobs created in the last 30 days, not counting failed ones "
                         "(exports/service.py::create).",
    "client_messages_per_month": "Client deliveries created in the last 30 days on an external "
                                 "channel, not counting suppressed or cancelled ones. In-app "
                                 "notices to the firm's own people are not counted "
                                 "(client_comms/policy.py::messages_used).",
}


def _midnight_utc() -> datetime:
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def totals(*, days: int = 30) -> dict[str, Any]:
    """Platform-wide usage over a window, grouped the three ways it gets asked.

    By operation (what the product is used for), by model (what it costs us)
    and by day (whether that is changing).
    """
    days = max(1, min(int(days), 365))
    overall = fetch_one(
        """
        SELECT count(*) AS jobs,
               count(*) FILTER (WHERE status = 'succeeded') AS succeeded,
               COALESCE(sum(tokens_input), 0) AS tokens_input,
               COALESCE(sum(tokens_output), 0) AS tokens_output,
               COALESCE(sum(cost_actual), 0) AS cost_actual,
               COALESCE(sum(cost_estimate), 0) AS cost_estimate,
               count(DISTINCT organization_id) AS organizations
          FROM orch_jobs WHERE created_at > NOW() - make_interval(days => %s)
        """,
        [days]) or {}
    by_operation = fetch_all(
        """
        SELECT operation, count(*) AS jobs,
               count(*) FILTER (WHERE status = 'succeeded') AS succeeded,
               COALESCE(sum(tokens_input + tokens_output), 0) AS tokens,
               COALESCE(sum(cost_actual), 0) AS cost_actual,
               percentile_cont(0.95) WITHIN GROUP (
                   ORDER BY EXTRACT(EPOCH FROM (finished_at - started_at)))
                   FILTER (WHERE finished_at IS NOT NULL AND started_at IS NOT NULL)
                   AS latency_p95_s
          FROM orch_jobs WHERE created_at > NOW() - make_interval(days => %s)
         GROUP BY operation ORDER BY jobs DESC LIMIT 60
        """,
        [days])
    by_model = fetch_all(
        """
        SELECT COALESCE(model_name, 'none') AS model, count(*) AS jobs,
               COALESCE(sum(tokens_input), 0) AS tokens_input,
               COALESCE(sum(tokens_output), 0) AS tokens_output,
               COALESCE(sum(cost_actual), 0) AS cost_actual,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY llm_latency_ms)
                   FILTER (WHERE llm_latency_ms > 0) AS llm_latency_p50_ms
          FROM orch_jobs WHERE created_at > NOW() - make_interval(days => %s)
         GROUP BY model_name ORDER BY jobs DESC LIMIT 40
        """,
        [days])
    by_day = fetch_all(
        """
        SELECT date_trunc('day', created_at)::date AS day, count(*) AS jobs,
               COALESCE(sum(tokens_input + tokens_output), 0) AS tokens,
               COALESCE(sum(cost_actual), 0) AS cost_actual
          FROM orch_jobs WHERE created_at > NOW() - make_interval(days => %s)
         GROUP BY 1 ORDER BY 1
        """,
        [days])
    return {
        "window_days": days,
        "totals": {k: _number(v) for k, v in overall.items()},
        "by_operation": [{**dict(r), "jobs": int(r["jobs"])} for r in by_operation],
        "by_model": [dict(r) for r in by_model],
        "by_day": [dict(r) for r in by_day],
        # Said rather than implied: a cost figure here is what the model
        # accounting recorded, and local models cost nothing to call, so a
        # deployment running only local models reports zero and means it.
        "cost_note": "Costs are what the model accounting recorded. A local model costs nothing "
                     "to call, so zero is a real answer and not a missing one.",
    }


def _number(value: Any) -> Any:
    if isinstance(value, int) or value is None:
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return value


def by_organization(*, days: int = 30, limit: int = 50) -> list[dict[str, Any]]:
    """Each workspace's usage over the window, heaviest first."""
    days = max(1, min(int(days), 365))
    return fetch_all(
        """
        SELECT o.name AS organization, o.org_uid::text AS organization_uid, o.plan_code,
               count(*) AS jobs,
               count(*) FILTER (WHERE j.status = 'succeeded') AS succeeded,
               count(*) FILTER (WHERE j.status IN ('failed', 'dead_letter', 'timed_out'))
                   AS unsuccessful,
               COALESCE(sum(j.tokens_input + j.tokens_output), 0) AS tokens,
               COALESCE(sum(j.cost_actual), 0) AS cost_actual,
               max(j.created_at) AS last_used_at
          FROM orch_jobs j JOIN organizations o ON o.id = j.organization_id
         WHERE j.created_at > NOW() - make_interval(days => %s)
         GROUP BY o.name, o.org_uid, o.plan_code
         ORDER BY jobs DESC
         LIMIT %s
        """,
        [days, max(1, min(int(limit), 200))])


def against_limits(organization_id: int) -> list[dict[str, Any]]:
    """What this workspace has used against each limit its plan states.

    The counts are the enforcing code's own, not a second interpretation. See
    `DEFINITIONS`.
    """
    from Backend.authz import entitlements

    try:
        plan = entitlements.load(organization_id)
    except Exception:  # noqa: BLE001 - a usage page must not fail on a missing plan row
        return []
    out: list[dict[str, Any]] = []

    allowed = plan.limit("ai_runs_per_day")
    used = int(fetch_one(
        "SELECT count(*) AS n FROM orch_jobs WHERE organization_id = %s "
        "AND queue_class = 'ai' AND created_at >= %s",
        [organization_id, _midnight_utc()])["n"])
    out.append({"limit": "ai_runs_per_day", "allowed": allowed, "used": used,
                "unlimited": allowed is None, "definition": DEFINITIONS["ai_runs_per_day"],
                "resets_at": _midnight_utc() + timedelta(days=1)})

    if table_exists("export_jobs"):
        allowed = plan.limit("exports_per_month")
        used = int(fetch_one(
            "SELECT count(*) AS n FROM export_jobs WHERE organization_id = %s "
            "AND created_at > NOW() - INTERVAL '30 days' AND status <> 'failed'",
            [organization_id])["n"])
        out.append({"limit": "exports_per_month", "allowed": allowed, "used": used,
                    "unlimited": allowed is None,
                    "definition": DEFINITIONS["exports_per_month"], "resets_at": None})

    if table_exists("notification_deliveries"):
        # Deliberately `policy.messages_used` and not a second `count(*)` of
        # this table: the gate refuses a send on that function's answer, so a
        # usage page that counted differently would tell a firm it had quota
        # left while the gate refused, or the reverse. `recipient_kind` and the
        # two excluded states are the whole difference, and they are easy to
        # get wrong twice — an in-app row to the firm's own lawyers is not a
        # client message, and a send the gate suppressed never left.
        from Backend.client_comms import policy as client_policy

        allowed = plan.limit(client_policy.LIMIT_KEY)
        out.append({"limit": client_policy.LIMIT_KEY, "allowed": allowed,
                    "used": client_policy.messages_used(organization_id),
                    "unlimited": allowed is None,
                    "definition": DEFINITIONS[client_policy.LIMIT_KEY], "resets_at": None})

    for key in ("seats", "casespaces", "external_shares", "storage_gb"):
        allowed = plan.limit(key)
        out.append({"limit": key, "allowed": allowed, "used": None, "unlimited": allowed is None,
                    # `storage_gb` is the one limit this repository stores and
                    # does not enforce, and the usage page says so rather than
                    # showing a bar that means nothing.
                    "definition": "Counted where it is enforced; not counted here."
                                  if key != "storage_gb"
                                  else "Stored and reported; nothing refuses an upload for it.",
                    "resets_at": None})
    return out


def organization(org_uid: str, *, days: int = 30) -> dict[str, Any] | None:
    """One workspace: what it used, and what its plan allows."""
    org = fetch_one("SELECT id, org_uid::text AS uid, name, plan_code FROM organizations "
                    "WHERE org_uid::text = %s", [org_uid])
    if org is None:
        return None
    days = max(1, min(int(days), 365))
    org_id = int(org["id"])
    operations = fetch_all(
        """
        SELECT operation, count(*) AS jobs,
               count(*) FILTER (WHERE status = 'succeeded') AS succeeded,
               COALESCE(sum(tokens_input + tokens_output), 0) AS tokens,
               COALESCE(sum(cost_actual), 0) AS cost_actual
          FROM orch_jobs WHERE organization_id = %s AND created_at > NOW() - make_interval(days => %s)
         GROUP BY operation ORDER BY jobs DESC LIMIT 60
        """,
        [org_id, days])
    daily = fetch_all(
        """
        SELECT date_trunc('day', created_at)::date AS day, count(*) AS jobs,
               count(*) FILTER (WHERE queue_class = 'ai') AS ai_jobs,
               COALESCE(sum(tokens_input + tokens_output), 0) AS tokens
          FROM orch_jobs WHERE organization_id = %s AND created_at > NOW() - make_interval(days => %s)
         GROUP BY 1 ORDER BY 1
        """,
        [org_id, days])
    return {
        "organization_uid": org["uid"], "organization": org["name"],
        "plan_code": org["plan_code"], "window_days": days,
        "by_operation": [dict(r) for r in operations],
        "by_day": [dict(r) for r in daily],
        "limits": against_limits(org_id),
    }


def capacity() -> dict[str, Any]:
    """The operational quota table, platform-wide.

    `quota_limits` is capacity the platform tunes per plan type, which is a
    different axis from what a customer's plan states — one is how much the
    machine will take at once and the other is what was sold. Both are shown,
    because confusing them is how a capacity problem gets explained to a
    customer as a billing one.
    """
    if not table_exists("quota_limits"):
        return {"configured": False, "limits": []}
    rows = fetch_all(
        "SELECT plan_type, scope, metric, queue_class, limit_value, updated_at "
        "FROM quota_limits ORDER BY plan_type, scope, metric, queue_class")
    return {"configured": True,
            "limits": [{**dict(r), "limit_value": float(r["limit_value"])} for r in rows],
            "note": "Operational capacity the platform tunes, not what a plan was sold with."}
