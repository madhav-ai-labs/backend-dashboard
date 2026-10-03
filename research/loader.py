"""The Research Mode Progressive Loader — what opening a judgment sets in motion.

A lawyer opening a judgment should never wait for research they have not asked
for. So:

* **Archived presets show at once.** Nothing here calls a model to show them.
* **Missing presets are generated quietly in the background, in tiers** — the
  ones a lawyer reads first go first:

      T1  Key Points · Judgements                 gate P1, rank 0
      T2  Quick Brief · Legal Test                gate P1, rank 1
      T3  Arguments · Citations                   gate P2, rank 0
      T4  Weakness · Strategy · Fact vs Law       gate P2, rank 1

  Each is its own `research.generate` job, persisted on its own, so one failing
  never holds up the others, and a closed tab or a restarted server loses none.
* **A click jumps the queue.** Asking for a preset (`request_preset`) runs at P0
  — above every tier. If the preset is already queued, the waiting job is
  *promoted*; if it is already generating, the click *attaches* to it; only if
  there is no job does it create one. Never two generations of one
  (case, preset): an advisory lock serialises the decision and a partial unique
  index on active jobs is the final guard.
* **Stale presets are shown, marked, and left alone** until a lawyer clicks one
  or presses Refresh — then they are regenerated at P0, the old analysis staying
  on screen until the new one has passed the guard (the archive's own
  never-overwrite rule).

Background never gets in a lawyer's way: prefetch jobs stream and yield between
tokens (`research/service.py`), and the AI pool keeps one worker free for P0
work (`orchestration/workers.py`). There is still one model and one GPU.

This module is the seam a distributed queue replaces later: routers call these
four functions and never touch jobs themselves.

    open_case(case_uid)                     enqueue what is missing; return status
    request_preset(case_uid, preset, why)   ready | attached | promoted | created
    refresh_stale(case_uid)                 Refresh-all: request each stale preset
    status(case_uid)                        cheap, tenant-neutral preset states

`status` is deliberately tenant-neutral: the corpus and its archive are shared,
so any signed-in reader may see that a preset of a judgment is being prepared —
but never whose job it is, which organisation asked, a job id or a priority.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import psycopg2

from Backend.db import as_jsonb, db_cursor, execute, fetch_all, to_jsonable
from Backend.llm.scheduler import P0, P1, P2
from Backend.orchestration.contracts import OrchestrationError, TenantContext
from Backend.research import archive, source_version
from Backend.research.presets import PRESET_IDS, resolve as resolve_preset

log = logging.getLogger("madhav.research.loader")

OPERATION = "research.generate"

#: (gate priority, rank, presets), in the order a lawyer reads a judgment.
TIERS: tuple[tuple[int, int, tuple[str, ...]], ...] = (
    (P1, 0, ("key-points", "judgements")),
    (P1, 1, ("quick-brief", "legal-test")),
    (P2, 0, ("arguments", "citations")),
    (P2, 1, ("weakness", "strategy", "fact-vs-law")),
)
#: A person asked for this preset. Above every tier.
INTERACTIVE = (P0, 0)
#: Refresh-all: a person asked, for several at once — just behind a single click.
REFRESH_ALL = (P0, 1)

#: A preset that failed, or had no material, for this source version is not
#: prefetched again on every open for this long. A click on Retry always runs.
RETRY_AFTER_S = 24 * 3600

REASONS = ("click", "refresh", "refresh_all", "retry")
_ACTIVE = ("created", "queued", "running", "committing", "retrying")
_WAITING = ("created", "queued", "retrying")
_FAILED = ("failed", "dead_letter", "expired", "validation_failed")

#: Stages a running job reports, as the phase a reader is shown.
_PHASES = {"preparing": "preparing", "researching": "preparing", "retrieving": "retrieving",
           "generating": "generating", "validating": "validating"}

_MESSAGES = {
    "failed": "Couldn't complete this analysis.",
    "rejected": "The analysis couldn't be supported by the judgment's text.",
    "no_evidence": "No supporting material was found for this analysis.",
}


def tier_of(preset: str) -> tuple[int, int, int]:
    """(gate priority, rank, tier number) for a preset's background generation."""
    for number, (priority, rank, presets) in enumerate(TIERS, start=1):
        if preset in presets:
            return priority, rank, number
    return P2, 9, len(TIERS) + 1


def tier_order() -> list[str]:
    return [p for _, _, presets in TIERS for p in presets if p in PRESET_IDS] + \
        [p for p in PRESET_IDS if all(p not in t[2] for t in TIERS)]


# ---------------------------------------------------------------------------
# Status — what the Research screen polls
# ---------------------------------------------------------------------------

def _source_or_404(case_uid: str) -> dict[str, Any]:
    source = source_version.current_source_version(case_uid)
    if source is None:
        raise OrchestrationError("not_found", "Case not found.")
    return source


def _latest_jobs(case_uid: str) -> dict[str, dict[str, Any]]:
    """The newest research.generate job per preset of this case. One query."""
    rows = fetch_all(
        """
        SELECT DISTINCT ON (payload->>'preset')
               id, payload->>'preset' AS preset, status, error_code, result->>'outcome' AS outcome,
               payload->>'source_hash' AS source_hash, COALESCE((payload->>'refresh')::boolean, FALSE) AS refresh,
               gate_priority, gate_rank, attempts, created_at, started_at, finished_at
        FROM orch_jobs
        WHERE case_uid = %s AND operation = %s
        ORDER BY payload->>'preset', id DESC
        """,
        [case_uid, OPERATION],
    )
    jobs = {r["preset"]: r for r in rows}
    running = [r["id"] for r in rows if r["status"] in ("running", "committing")]
    if running:
        for stage in fetch_all(
            """
            SELECT DISTINCT ON (job_id) job_id, data->>'stage' AS stage
            FROM orch_job_events WHERE job_id = ANY(%s) AND event = 'stage'
            ORDER BY job_id, seq DESC
            """,
            [running],
        ):
            for r in rows:
                if r["id"] == stage["job_id"]:
                    r["stage"] = stage["stage"]
    return jobs


def _recent(job: dict[str, Any] | None, source: dict[str, Any]) -> bool:
    """A finished attempt that still speaks for this source version."""
    if not job or not job.get("finished_at"):
        return False
    if job.get("source_hash") and job["source_hash"] != source.get("source_content_hash"):
        return False
    return (datetime.now(timezone.utc) - job["finished_at"]).total_seconds() < RETRY_AFTER_S


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _preset_state(entry: dict[str, Any], job: dict[str, Any] | None, source: dict[str, Any]) -> dict[str, Any]:
    pid = entry["preset"]
    active = bool(job and job["status"] in _ACTIVE)
    phase = None
    if active:
        if job["status"] in _WAITING:
            phase = "queued"
        elif job["status"] == "committing":
            phase = "validating"
        else:
            phase = _PHASES.get(job.get("stage") or "", "preparing")
    elif entry.get("state") == "generating" or entry.get("refreshing"):
        # A claim held by a blocking request (POST /research), not a loader job.
        phase = "generating"

    prov = entry.get("provenance") or {}
    has_analysis = entry.get("state") in ("current", "stale", "critical")
    generated_at = _parse_ts(prov.get("generated_at"))
    outcome = None
    if not active and _recent(job, source):
        if job["status"] in _FAILED:
            outcome = "rejected" if job.get("outcome") == "rejected" else "failed"
        elif job.get("outcome") == "no_evidence":
            outcome = "no_evidence"
        # Only an attempt made after the analysis on screen says anything about it.
        if outcome and has_analysis and generated_at and job["finished_at"] <= generated_at:
            outcome = None

    if has_analysis:
        state = {"current": "ready", "stale": "stale", "critical": "critical"}[entry["state"]]
    elif phase == "queued":
        state = "queued"
    elif phase:
        state = "running"
    elif outcome == "no_evidence":
        state = "no_evidence"
    elif outcome:
        state = "failed"
    else:
        state = "not_started"

    out: dict[str, Any] = {
        "preset": pid,
        "state": state,
        "phase": phase,
        "refreshing": bool(has_analysis and phase),
        "analysis_version": prov.get("analysis_version"),
        "generated_at": prov.get("generated_at"),
    }
    if outcome and outcome != "no_evidence":
        out["error"] = {"message": _MESSAGES[outcome], "retryable": True}
        if has_analysis:
            out["refresh_failed"] = True
    elif outcome == "no_evidence":
        out["message"] = _MESSAGES["no_evidence"]
    if has_analysis and state in ("stale", "critical"):
        out["stale_reason"] = (prov.get("staleness") or {}).get("reason")
    return out


def status(case_uid: str, source: dict[str, Any] | None = None) -> dict[str, Any]:
    """Every preset's loading state for one judgment, in tab order.

    Cheap: the archive summary (analyses, corrections, version labels) and one
    query for the case's jobs. Carries no job ids, priorities, users or
    organisations — see the module docstring.
    """
    source = source or _source_or_404(case_uid)
    summary = archive.summary(case_uid, source, include_content=False)
    jobs = _latest_jobs(case_uid)
    presets = [_preset_state(entry, jobs.get(entry["preset"]), source) for entry in summary["presets"]]
    ready = sum(1 for p in presets if p["state"] in ("ready", "stale", "critical"))
    pending = sum(1 for p in presets if p["phase"])
    return {
        "case_uid": case_uid,
        "source_version": summary.get("source_version"),
        "presets": presets,
        "ready": ready,
        "total": len(presets),
        "pending": pending,
    }


# ---------------------------------------------------------------------------
# Opening a case — tiered prefetch of what is missing
# ---------------------------------------------------------------------------

def _record(kind: str, case_uid: str, tenant: TenantContext | None, outcome: str, *, preset: str | None = None,
            reason: str | None = None, ready: int | None = None, stale: int | None = None,
            enqueued: int | None = None, detail: dict[str, Any] | None = None) -> None:
    try:
        execute(
            """
            INSERT INTO research_load_events (kind, case_uid, preset, organization_id, user_id, outcome, reason,
                                              ready_count, stale_count, enqueued_count, detail)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [kind, case_uid, preset, tenant.organization_id if tenant else None,
             tenant.user_id if tenant else None, outcome, reason, ready, stale, enqueued,
             as_jsonb(to_jsonable(detail or {}))],
        )
    except Exception as exc:  # observability never breaks a request
        log.warning("Could not record research load event: %s", exc)


def _requester() -> TenantContext | None:
    try:
        from Backend.orchestration import control_plane

        return control_plane.tenant_from_request()
    except Exception:
        return None


def _payload(case_uid: str, preset: str, source: dict[str, Any], *, refresh: bool, origin: str,
             tenant: TenantContext | None) -> dict[str, Any]:
    return {
        "case_uid": case_uid, "preset": preset, "refresh": refresh, "origin": origin,
        "requested_by": tenant.user_id if tenant else None,
        "requested_org": tenant.organization_id if tenant else None,
        "source_hash": source.get("source_content_hash"),
    }


def open_case(case_uid: str, tenant: TenantContext | None = None) -> dict[str, Any]:
    """A lawyer opened this judgment: queue every MISSING preset, tier by tier.

    Idempotent — opening it again, in another tab or as another user, finds the
    jobs already there. Never queues a preset that has an analysis (fresh or
    stale), one already generating, or one that failed or found no material for
    this source version within RETRY_AFTER_S.

    Prefetch runs as the platform, not as the lawyer: shared background work is
    not charged to whoever happened to open the case first. Who opened it is
    kept in the payload and in `research_load_events`.

    The lawyer is still authorized and rate-limited before any of it is queued.
    Platform accounting is right for the analysis — it is cached for everyone —
    but without a check here, an account with no seat, no membership or no plan
    could spend the platform's model capacity nine jobs at a time.
    """
    from Backend.authz import guard
    from Backend.db import db_cursor
    from Backend.orchestration import control_plane, quotas, request_manager

    tenant = tenant or _requester()
    if tenant is not None and not tenant.system:
        guard.require_active_principal(control_plane.principal_for(tenant))
        with db_cursor(commit=True) as cur:
            quotas.take_rate(cur, tenant, "prefetch_opens_per_minute", default_per_minute=20.0,
                             message="You are opening judgments faster than research can be prepared. "
                                     "Please try again in a moment.")
    source = _source_or_404(case_uid)
    before = status(case_uid, source)
    by_preset = {p["preset"]: p for p in before["presets"]}
    missing = [pid for pid in tier_order() if by_preset.get(pid, {}).get("state") == "not_started"]

    enqueued: list[str] = []
    refused: str | None = None
    platform = control_plane.system_tenant(case_uid=case_uid)
    for pid in missing:
        priority, rank, tier = tier_of(pid)
        try:
            request_manager.submit(OPERATION, {**_payload(case_uid, pid, source, refresh=False, origin="prefetch",
                                                          tenant=tenant), "tier": tier},
                                   platform, gate=(priority, rank))
            enqueued.append(pid)
        except psycopg2.errors.UniqueViolation:
            continue  # another open queued it a moment earlier
        except OrchestrationError as err:
            # At capacity: what is queued stays queued, the rest waits for the
            # next open. The page still shows every archived preset.
            refused = err.code
            log.info("Research prefetch for %s stopped at %s: %s", case_uid, pid, err.code)
            break

    counts = {s: sum(1 for p in before["presets"] if p["state"] == s) for s in ("ready", "stale", "critical")}
    available = counts["ready"] + counts["stale"] + counts["critical"]
    outcome = "full_hit" if available == before["total"] else ("partial" if available else "miss")
    _record("open", case_uid, tenant, outcome, ready=counts["ready"], stale=counts["stale"] + counts["critical"],
            enqueued=len(enqueued), detail={"enqueued": enqueued, **({"refused": refused} if refused else {})})
    log.info("research.open case=%s outcome=%s ready=%d stale=%d enqueued=%s",
             case_uid, outcome, counts["ready"], counts["stale"] + counts["critical"], enqueued)
    return status(case_uid, source) if enqueued else before


# ---------------------------------------------------------------------------
# Asking for one preset — promote, attach or create
# ---------------------------------------------------------------------------

def request_preset(case_uid: str, preset_id: str, reason: str = "click",
                   tenant: TenantContext | None = None, *, force: bool = False) -> dict[str, Any]:
    """A person asked for this preset. Never starts a second generation of it.

    reason  click        the lawyer opened the tab. A missing preset is generated;
                         a stale one is regenerated (the old one stays on screen).
                         A preset whose last attempt failed is NOT retried by a
                         click — the tab offers Retry.
            refresh      the Refresh button: regenerate even a fresh preset.
            refresh_all  Refresh-all: generate anything not fresh (stale, missing,
                         failed) at P0 rank 1 — a fresh preset only when `force`
                         (the client named it).
            retry        Retry after a failure or "no material found".

    Returns {"action": ready | attached | promoted | created, "preset": <state>}.
    """
    from Backend.orchestration import request_manager, runtime, store
    from Backend.orchestration.operations.research import generate_dedupe_key

    if reason not in REASONS:
        raise OrchestrationError("invalid_input", f"Unknown reason '{reason}'. Expected one of: {', '.join(REASONS)}")
    preset = resolve_preset(preset_id)
    if not preset:
        raise OrchestrationError("invalid_input",
                                 f"Unknown preset '{preset_id}'. Expected one of: {', '.join(PRESET_IDS)}")
    tenant = tenant or _requester()
    source = _source_or_404(case_uid)
    key = generate_dedupe_key(case_uid, preset.id)
    target = REFRESH_ALL if reason == "refresh_all" else INTERACTIVE

    action = "ready"
    with db_cursor(commit=True) as lock:
        # Serialises every decision about this (case, preset) across requests and
        # processes; released when this block commits.
        lock.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [key])
        lock.execute(
            "SELECT id, status, gate_priority, gate_rank FROM orch_jobs WHERE dedupe_key = %s "
            "AND status IN ('created', 'queued', 'running', 'committing', 'retrying') ORDER BY id DESC LIMIT 1",
            [key],
        )
        job = lock.fetchone()
        if job:
            if (job["gate_priority"], job["gate_rank"]) > target:
                store.promote(job["id"], *target)
                runtime.promote_in_process(job["id"], *target)
                action = "promoted"
            else:
                action = "attached"
        else:
            entry = next(p for p in status(case_uid, source)["presets"] if p["preset"] == preset.id)
            state = entry["state"]
            if entry["phase"]:
                action = "attached"  # a blocking request holds the archive claim
            elif reason == "refresh":
                action = "create"
            elif reason == "refresh_all":
                action = "create" if (state != "ready" or force) else "ready"
            elif reason == "retry":
                action = "create" if state != "ready" else "ready"
            else:  # click
                if state in ("not_started",) or (state in ("stale", "critical") and not entry.get("refresh_failed")):
                    action = "create"
            if action == "create":
                has_analysis = state in ("ready", "stale", "critical")
                try:
                    request_manager.submit(
                        OPERATION,
                        _payload(case_uid, preset.id, source, refresh=has_analysis, origin=reason, tenant=tenant),
                        tenant, gate=target,
                    )
                    action = "created"
                except psycopg2.errors.UniqueViolation:
                    action = "attached"
                except OrchestrationError as err:
                    _record("request", case_uid, tenant, "refused", preset=preset.id, reason=reason,
                            detail={"code": err.code})
                    raise
    _record("request", case_uid, tenant, action, preset=preset.id, reason=reason)
    log.info("research.request case=%s preset=%s reason=%s action=%s", case_uid, preset.id, reason, action)
    current = next(p for p in status(case_uid, source)["presets"] if p["preset"] == preset.id)
    return {"action": action, "preset": current}


def refresh_stale(case_uid: str, presets: list[str] | None = None,
                  tenant: TenantContext | None = None) -> dict[str, Any]:
    """Refresh-all: every stale (or the named) preset, at user priority."""
    tenant = tenant or _requester()
    source = _source_or_404(case_uid)
    current = status(case_uid, source)
    if presets:
        unknown = [p for p in presets if not resolve_preset(p)]
        if unknown:
            raise OrchestrationError("invalid_input", f"Unknown presets: {', '.join(unknown)}")
        wanted = [resolve_preset(p).id for p in presets]
        targets = [p["preset"] for p in current["presets"] if p["preset"] in wanted]
    else:
        targets = [p["preset"] for p in current["presets"] if p["state"] in ("stale", "critical")]
    if not targets:
        raise OrchestrationError("invalid_input", "Nothing to refresh: every archived analysis is current.")
    # Always at Refresh-all's place in the queue (P0, rank 1): just behind any
    # single click, ahead of all background prefetch.
    actions = {pid: request_preset(case_uid, pid, "refresh_all", tenant, force=bool(presets))["action"]
               for pid in targets}
    return {"requested": actions, "status": status(case_uid, source)}
