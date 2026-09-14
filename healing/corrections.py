"""Correction proposals, their review, and the immutable audit trail.

How a correction takes effect, and why nothing here writes `legal_cases`:

    metadata_correction_candidates.status   what the proposal is now
    v_latest_approved_metadata_corrections  the effective one per case+field
    v_resolved_cases                        raw legal_cases, overlaid with it

Approving a candidate is what makes the resolved view show it. Reverting takes
it out of the approved set and the view falls back. The original extraction in
`legal_cases` is untouched throughout, so it is always recoverable — which is the
phase-2 brief's §18 by construction rather than by care.

Every state change appends a row to `metadata_application_log`, which a database
trigger makes append-only. Each row carries the old and new effective value, the
evidence, confidence, model, policy and source version it was decided under.

One effective correction per field. The view picks the highest-confidence
approved candidate, which would let an old high-confidence auto-application
silently outrank a newer human approval. So approving supersedes whatever was
effective for that field, and reverting restores what it superseded.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from Backend.config import get_settings
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.healing import fields as F
from Backend.healing import policy
from Backend.healing.detector import Proposal

log = logging.getLogger("madhav.healing.corrections")

#: Statuses the resolved view treats as in effect.
EFFECTIVE = ("approved", "auto_approved", "auto_applied")
#: Statuses a reviewer can still act on.
OPEN = ("pending", "needs_review", "needs_investigation")

SOURCE = "self_healing"


class CorrectionError(ValueError):
    """An action that is not valid for this correction in its current state."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _resolved_value(cur, case_uid: str, field: str) -> str | None:
    """What readers see for this field right now, inside the caller's transaction."""
    if field not in F.HEALABLE_FIELDS:
        raise CorrectionError(f"{field} is not a healable field")
    cur.execute(f"SELECT resolved_{field} AS v FROM v_resolved_cases WHERE case_uid = %s", [case_uid])
    row = cur.fetchone()
    value = row["v"] if row else None
    return None if value is None else str(value)


def _log(
    cur,
    candidate: dict[str, Any],
    *,
    mode: str,
    old_value: str | None,
    new_value: str | None,
    actor: str,
    reason: str | None,
) -> None:
    """Append one audit row. The trigger forbids ever changing it afterwards."""
    raw = candidate.get("raw_data") or {}
    cur.execute(
        """
        INSERT INTO metadata_application_log
            (correction_id, case_id, case_uid, field_name, old_value, new_value,
             application_mode, applied_by, reason, evidence)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            candidate["id"], candidate["case_id"], candidate["case_uid"], candidate["field_name"],
            old_value, new_value, mode, actor, reason,
            as_jsonb(to_jsonable({
                "correction_uid": str(candidate["correction_uid"]),
                "confidence": candidate.get("confidence"),
                "evidence": candidate.get("evidence"),
                "model_version": raw.get("model_version"),
                "policy_version": raw.get("policy_version"),
                "source_version_id": raw.get("source_version_id"),
                "source_version_no": raw.get("source_version_no"),
                "source_content_hash": raw.get("source_content_hash"),
                "correction_class": raw.get("correction_class"),
                "fixture": raw.get("fixture"),
            })),
        ],
    )


def _lock(cur, correction_uid: str) -> dict[str, Any]:
    cur.execute(
        "SELECT * FROM metadata_correction_candidates WHERE correction_uid = %s FOR UPDATE",
        [correction_uid],
    )
    row = cur.fetchone()
    if not row:
        raise LookupError("Correction not found.")
    return dict(row)


def _set(cur, candidate_id: int, **columns: Any) -> None:
    raw_patch = columns.pop("raw_patch", None)
    sets, params = [], []
    for key, value in columns.items():
        sets.append(f"{key} = %s")
        params.append(value)
    if raw_patch:
        sets.append("raw_data = COALESCE(raw_data, '{}'::jsonb) || %s")
        params.append(as_jsonb(to_jsonable(raw_patch)))
    sets.append("updated_at = NOW()")
    cur.execute(f"UPDATE metadata_correction_candidates SET {', '.join(sets)} WHERE id = %s", [*params, candidate_id])


def _history(candidate: dict[str, Any], entry: dict[str, Any]) -> list[dict[str, Any]]:
    history = list((candidate.get("raw_data") or {}).get("review_history") or [])
    history.append({**entry, "at": _now().isoformat()})
    return history


def _supersede_effective(cur, candidate: dict[str, Any], actor: str) -> int | None:
    """Take whatever is currently effective for this field out of effect."""
    cur.execute(
        """
        SELECT * FROM metadata_correction_candidates
        WHERE case_uid = %s AND field_name = %s AND status = ANY(%s) AND id <> %s
        FOR UPDATE
        """,
        [candidate["case_uid"], candidate["field_name"], list(EFFECTIVE), candidate["id"]],
    )
    previous = [dict(r) for r in cur.fetchall()]
    for prev in previous:
        _set(cur, prev["id"], status="superseded", raw_patch={
            "status_before_supersede": prev["status"],
            "superseded_by": str(candidate["correction_uid"]),
            "effective_at": _now(),
        })
        _log(cur, prev, mode="supersede", old_value=prev["suggested_value"], new_value=candidate["suggested_value"],
             actor=actor, reason=f"Superseded by correction {candidate['correction_uid']}")
    return previous[0]["id"] if previous else None


# ---------------------------------------------------------------------------
# Proposal
# ---------------------------------------------------------------------------

def propose(
    proposal: Proposal,
    *,
    case_id: int,
    case_uid: str,
    source: dict[str, Any],
    model_version: str,
    job_uid: str | None = None,
    settings: Any = None,
    eligible_fields: Any = None,
) -> dict[str, Any] | None:
    """Record a validated proposal and let the policy decide what it becomes.

    Returns None when the same value is already proposed or in effect for this
    field — the same finding twice is one proposal, not two review items.
    """
    settings = settings or get_settings()
    suggested_norm = F.normalize(proposal.suggested_value)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT id, correction_uid, suggested_value, status FROM metadata_correction_candidates
            WHERE case_uid = %s AND field_name = %s
              AND status = ANY(%s)
            FOR UPDATE
            """,
            [case_uid, proposal.field, [*OPEN, *EFFECTIVE]],
        )
        others = [dict(r) for r in cur.fetchall()]
        if any(F.normalize(o["suggested_value"]) == suggested_norm for o in others):
            return None
        conflict = bool(others)

        decision = policy.decide(
            policy.PolicyInput(
                field=proposal.field,
                correction_class=proposal.correction_class,
                confidence=proposal.confidence,
                evidence_match=proposal.evidence_match,
                conflict=conflict,
            ),
            settings=settings,
            eligible_fields=eligible_fields,
        )
        now = _now()
        raw_data = {
            "correction_class": proposal.correction_class,
            "policy_version": decision.policy_version,
            "policy": decision.as_dict(),
            "model_version": model_version,
            "source_version_id": source.get("id"),
            "source_version_no": source.get("version_no"),
            "source_content_hash": source.get("source_content_hash"),
            "metadata_hash": source.get("metadata_hash"),
            "detection_job_uid": job_uid,
            "review_history": [],
        }
        if decision.auto_apply:
            raw_data["effective_at"] = now

        cur.execute(
            """
            INSERT INTO metadata_correction_candidates (
                correction_uid, case_id, case_uid, field_name, current_value, suggested_value,
                normalized_current_value, normalized_suggested_value, confidence, source, reason,
                evidence, evidence_paragraph_ids, evidence_chunk_ids, conflict_status,
                auto_apply_eligible, status, applied_at, applied_by, raw_data
            ) VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            [
                case_id, case_uid, proposal.field, proposal.current_value, proposal.suggested_value,
                F.normalize(proposal.current_value), suggested_norm, proposal.confidence, SOURCE, proposal.reason,
                as_jsonb(to_jsonable(proposal.evidence_payload())),
                [proposal.passage.paragraph_id] if proposal.passage.paragraph_id else [],
                [proposal.passage.chunk_id] if proposal.passage.chunk_id else [],
                "conflicting" if conflict else "none",
                decision.would_auto_apply,
                decision.status,
                now if decision.auto_apply else None,
                SOURCE if decision.auto_apply else None,
                as_jsonb(to_jsonable(raw_data)),
            ],
        )
        created = dict(cur.fetchone())

        if conflict:
            cur.execute(
                "UPDATE metadata_correction_candidates SET conflict_status = 'conflicting', updated_at = NOW() "
                "WHERE id = ANY(%s) AND conflict_status IS DISTINCT FROM 'conflicting'",
                [[o["id"] for o in others]],
            )

        if decision.auto_apply:
            old_value = _resolved_value(cur, case_uid, proposal.field)
            superseded = _supersede_effective(cur, created, SOURCE)
            if superseded:
                _set(cur, created["id"], raw_patch={"supersedes": superseded})
            _log(cur, created, mode="auto_apply", old_value=old_value, new_value=proposal.suggested_value,
                 actor=SOURCE, reason="; ".join(decision.reasons))
    return created


# ---------------------------------------------------------------------------
# Review actions
# ---------------------------------------------------------------------------

def approve(correction_uid: str, *, reviewer_id: int | None, note: str | None = None) -> dict[str, Any]:
    """Put a reviewed correction into effect.

    Refused when the candidate carries no evidence passage: the screen keeps
    Approve disabled until the evidence has rendered, and this is the same rule
    enforced where it cannot be bypassed.
    """
    actor = f"user:{reviewer_id}" if reviewer_id else "user:unknown"
    with db_cursor(commit=True) as cur:
        c = _lock(cur, correction_uid)
        if c["status"] not in OPEN:
            raise CorrectionError(f"A correction that is {c['status']} cannot be approved.")
        passage = ((c.get("evidence") or {}).get("passage") or {})
        if not str(passage.get("text") or "").strip():
            raise CorrectionError("This correction has no supporting evidence to review, so it cannot be approved.")
        old_value = _resolved_value(cur, c["case_uid"], c["field_name"])
        superseded = _supersede_effective(cur, c, actor)
        now = _now()
        _set(cur, c["id"], status="approved", reviewed_at=now, reviewed_by_user_id=reviewer_id,
             applied_at=now, applied_by=actor,
             raw_patch={"effective_at": now, "supersedes": superseded,
                        "review_history": _history(c, {"action": "approve", "by": actor, "note": note})})
        _log(cur, c, mode="approve", old_value=old_value, new_value=c["suggested_value"], actor=actor, reason=note)
    return get(correction_uid)


def reject(correction_uid: str, *, reviewer_id: int | None, reason: str | None = None) -> dict[str, Any]:
    """Keep the current value. Recorded, with the reason if one was given."""
    actor = f"user:{reviewer_id}" if reviewer_id else "user:unknown"
    with db_cursor(commit=True) as cur:
        c = _lock(cur, correction_uid)
        if c["status"] not in OPEN:
            raise CorrectionError(f"A correction that is {c['status']} cannot be rejected.")
        value = _resolved_value(cur, c["case_uid"], c["field_name"])
        _set(cur, c["id"], status="rejected", reviewed_at=_now(), reviewed_by_user_id=reviewer_id,
             raw_patch={"rejection_reason": reason,
                        "review_history": _history(c, {"action": "reject", "by": actor, "note": reason})})
        _log(cur, c, mode="reject", old_value=value, new_value=value, actor=actor, reason=reason)
    return get(correction_uid)


def investigate(correction_uid: str, *, reviewer_id: int | None, note: str | None = None) -> dict[str, Any]:
    """Neither right nor wrong yet — someone needs to look at the source."""
    actor = f"user:{reviewer_id}" if reviewer_id else "user:unknown"
    with db_cursor(commit=True) as cur:
        c = _lock(cur, correction_uid)
        if c["status"] not in ("pending", "needs_review"):
            raise CorrectionError(f"A correction that is {c['status']} cannot be marked for investigation.")
        value = _resolved_value(cur, c["case_uid"], c["field_name"])
        _set(cur, c["id"], status="needs_investigation", reviewed_at=_now(), reviewed_by_user_id=reviewer_id,
             raw_patch={"review_history": _history(c, {"action": "investigate", "by": actor, "note": note})})
        _log(cur, c, mode="investigate", old_value=value, new_value=value, actor=actor, reason=note)
    return get(correction_uid)


def revert(correction_uid: str, *, reviewer_id: int | None, reason: str | None = None) -> dict[str, Any]:
    """Take an applied correction — human-approved or automatic — out of effect.

    Restores what the field showed before: if this correction superseded an
    earlier one, that one comes back into effect; otherwise the view falls back
    to the original extracted value.
    """
    actor = f"user:{reviewer_id}" if reviewer_id else "user:unknown"
    with db_cursor(commit=True) as cur:
        c = _lock(cur, correction_uid)
        if c["status"] not in EFFECTIVE:
            raise CorrectionError(f"Only an applied correction can be reverted; this one is {c['status']}.")
        now = _now()
        _set(cur, c["id"], status="reverted", reviewed_at=now, reviewed_by_user_id=reviewer_id,
             raw_patch={"effective_at": now, "reverted_at": now,
                        "review_history": _history(c, {"action": "revert", "by": actor, "note": reason})})
        restored = (c.get("raw_data") or {}).get("supersedes")
        if restored:
            cur.execute("SELECT * FROM metadata_correction_candidates WHERE id = %s FOR UPDATE", [restored])
            prev = cur.fetchone()
            if prev and prev["status"] == "superseded":
                prev = dict(prev)
                back_to = (prev.get("raw_data") or {}).get("status_before_supersede") or "approved"
                _set(cur, prev["id"], status=back_to, raw_patch={"effective_at": now, "superseded_by": None})
        new_value = _resolved_value(cur, c["case_uid"], c["field_name"])
        _log(cur, c, mode="revert", old_value=c["suggested_value"], new_value=new_value, actor=actor, reason=reason)
    return get(correction_uid)


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

_LIST_COLUMNS = """
    c.correction_uid, c.case_uid, c.field_name, c.current_value, c.suggested_value, c.confidence,
    c.reason, c.status, c.conflict_status, c.auto_apply_eligible, c.created_at, c.reviewed_at,
    c.applied_at, c.applied_by, c.source,
    c.raw_data->>'correction_class' AS correction_class,
    c.raw_data->>'model_version' AS model_version,
    c.raw_data->>'policy_version' AS policy_version,
    (c.raw_data->>'source_version_no')::int AS source_version_no,
    lc.case_title AS raw_case_title
"""

STATUS_FILTERS = {
    "pending": ("pending", "needs_review"),
    "needs_investigation": ("needs_investigation",),
    "auto_applied": ("auto_applied", "auto_approved"),
    "approved": ("approved",),
    "rejected": ("rejected",),
    "reverted": ("reverted",),
    "superseded": ("superseded",),
}


def list_corrections(
    *,
    status: str | None = "pending",
    field: str | None = None,
    correction_class: str | None = None,
    source_version_no: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """The review queue, most consequential first.

    Order: fields that change who the case is about, then proposals with
    conflicting evidence, then the least confident, then the oldest.
    """
    where, params = ["c.source = %s"], [SOURCE]
    if status:
        if status not in STATUS_FILTERS:
            raise CorrectionError(f"Unknown status filter {status!r}.")
        where.append("c.status = ANY(%s)")
        params.append(list(STATUS_FILTERS[status]))
    if field:
        where.append("c.field_name = %s")
        params.append(field)
    if correction_class:
        where.append("c.raw_data->>'correction_class' = %s")
        params.append(correction_class)
    if source_version_no is not None:
        where.append("(c.raw_data->>'source_version_no')::int = %s")
        params.append(source_version_no)
    impact = " ".join(f"WHEN '{k}' THEN {v}" for k, v in F.FIELD_IMPACT.items())
    clause = " AND ".join(where)
    rows = fetch_all(
        f"""
        SELECT {_LIST_COLUMNS}
        FROM metadata_correction_candidates c
        LEFT JOIN legal_cases lc ON lc.id = c.case_id
        WHERE {clause}
        ORDER BY CASE c.field_name {impact} ELSE 9 END,
                 (c.conflict_status = 'conflicting') DESC,
                 c.confidence ASC NULLS FIRST,
                 c.created_at ASC
        LIMIT %s OFFSET %s
        """,
        [*params, limit, offset],
    )
    total = fetch_one(
        f"SELECT count(*) AS n FROM metadata_correction_candidates c WHERE {clause}", params
    )["n"]
    counts = {
        name: fetch_one(
            "SELECT count(*) AS n FROM metadata_correction_candidates WHERE source = %s AND status = ANY(%s)",
            [SOURCE, list(statuses)],
        )["n"]
        for name, statuses in STATUS_FILTERS.items()
    }
    return {"results": [to_jsonable(r) for r in rows], "total": total, "counts": counts}


def get(correction_uid: str) -> dict[str, Any] | None:
    """One correction with its evidence, the values either side, and its full audit trail."""
    row = fetch_one(
        f"""
        SELECT {_LIST_COLUMNS}, c.id, c.case_id, c.evidence, c.raw_data, c.reviewed_by_user_id
        FROM metadata_correction_candidates c
        LEFT JOIN legal_cases lc ON lc.id = c.case_id
        WHERE c.correction_uid = %s
        """,
        [correction_uid],
    )
    if not row:
        return None
    field = row["field_name"]
    values = fetch_one(
        f"SELECT raw_{field} AS original, resolved_{field} AS effective FROM v_resolved_cases WHERE case_uid = %s",
        [row["case_uid"]],
    ) if field in F.HEALABLE_FIELDS else None
    audit = fetch_all(
        """
        SELECT application_mode, old_value, new_value, applied_by, reason, created_at
        FROM metadata_application_log WHERE correction_id = %s ORDER BY created_at, id
        """,
        [row["id"]],
    )
    raw = row.pop("raw_data") or {}
    row.pop("id", None)
    return to_jsonable({
        **row,
        "field_label": F.FIELD_LABELS.get(field, field),
        # Always shown, whatever happened to the correction: the value ingestion
        # extracted is never hidden by an approval.
        "original_value": (values or {}).get("original"),
        "effective_value": (values or {}).get("effective"),
        "policy": raw.get("policy"),
        "review_history": raw.get("review_history") or [],
        "rejection_reason": raw.get("rejection_reason"),
        "source_content_hash": raw.get("source_content_hash"),
        "audit": audit,
    })


def case_health(case_uid: str) -> dict[str, Any]:
    """The small status the Research screen shows beside a judgment.

    `state` is the one line a lawyer might care about — or `none`, in which case
    nothing is shown at all.
    """
    job = fetch_one(
        """
        SELECT status, result, finished_at FROM model_jobs
        WHERE case_uid = %s AND job_type = 'metadata_heal'
        ORDER BY updated_at DESC LIMIT 1
        """,
        [case_uid],
    )
    open_count = fetch_one(
        "SELECT count(*) AS n FROM metadata_correction_candidates WHERE case_uid = %s AND source = %s AND status = ANY(%s)",
        [case_uid, SOURCE, list(OPEN)],
    )["n"]
    corrected = fetch_all(
        """
        SELECT c.field_name, c.suggested_value AS value, c.status, c.applied_at
        FROM v_latest_approved_metadata_corrections c WHERE c.case_uid = %s
        """,
        [case_uid],
    )
    originals = {}
    if corrected:
        raw = fetch_one(
            f"SELECT {', '.join('raw_' + f for f in F.HEALABLE_FIELDS)} FROM v_resolved_cases WHERE case_uid = %s",
            [case_uid],
        ) or {}
        originals = {f: raw.get(f"raw_{f}") for f in F.HEALABLE_FIELDS}

    if open_count:
        state = "needs_review"
    elif job and job["status"] in ("queued", "running", "retryable"):
        state = "queued" if job["status"] != "running" else "running"
    elif job and job["status"] in ("completed", "skipped"):
        state = "completed"
    else:
        state = "none"
    return to_jsonable({
        "case_uid": case_uid,
        "state": state,
        "open_corrections": open_count,
        "corrected_fields": [
            {"field": c["field_name"], "label": F.FIELD_LABELS.get(c["field_name"], c["field_name"]),
             "value": c["value"], "original": originals.get(c["field_name"]), "status": c["status"]}
            for c in corrected if c["field_name"] in F.HEALABLE_FIELDS
        ],
    })
