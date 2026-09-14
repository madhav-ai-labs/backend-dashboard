"""The Research Archive — research once, reuse many times, never overwrite.

The first time a preset of a judgment is researched, the analysis is kept in
`research_analyses` against the judgment, not the user. Every later request for
the same judgment and preset reads it back with no model call at all.

Four rules shape everything below:

1. **Never overwrite.** A refresh inserts a new row. Only when that row has
   generated and passed the guard does the previous `current` become
   `historical`, in the same transaction. A failed refresh leaves the previous
   analysis exactly where it was.

2. **Staleness is derived, never stored.** An analysis is compared on read with
   the case's current source version and with the corrections approved since it
   was generated. A stored "stale" flag would be wrong the moment a source
   changed and nothing went round updating it.

3. **One generation per claim.** A `generating` row is a claim, enforced by a
   partial unique index. Two users opening the same unarchived tab get one model
   run: the second waits on the first's claim instead of paying again.

4. **Only a guarded answer is archived.** `insufficient_evidence` and "the model
   is unavailable" are not analyses; storing them would deny every later user a
   retry.
"""
from __future__ import annotations

import hashlib
import inspect
import logging
import time
from typing import Any

import psycopg2

from Backend.config import get_settings
from Backend.db import as_jsonb, db_cursor, execute, fetch_all, fetch_one, to_jsonable
from Backend.research import context as context_builder
from Backend.research.presets import PRESET_IDS, Preset
from Backend.research.source_version import HEALABLE_FIELDS, version_numbers

log = logging.getLogger("madhav.research.archive")

#: A correction to one of these changes WHO or WHAT the analysis is about, so an
#: analysis generated before it is critically stale, not merely stale.
IDENTITY_FIELDS: frozenset[str] = frozenset(HEALABLE_FIELDS) | {
    "primary_citation", "neutral_citation", "court_code", "judgment_year",
}

#: Correction statuses whose effect on the resolved view post-dates an analysis.
_EFFECTIVE_STATUSES = ("approved", "auto_approved", "auto_applied", "reverted")

#: How long a `generating` claim may sit before it is presumed abandoned (a
#: crashed worker, a killed request). Twice the model's own read timeout.
def _claim_ttl_seconds() -> int:
    return max(60, int(get_settings().llm_timeout_seconds) * 2)


# ---------------------------------------------------------------------------
# Versions of the thing that produced an analysis
# ---------------------------------------------------------------------------

def preset_version(preset: Preset) -> str:
    """Hash of everything that decides what the model is asked for this preset.

    The objective, its guardrails and grounding, the prompt template, and the
    system prompt it runs under. Hashing the template's source rather than a
    hand-bumped constant means an edit to the prompt cannot ship without the
    version moving — nobody has to remember.
    """
    from Backend.llm.adapter import STYLE_PRESETS

    parts = [
        preset.id,
        preset.objective,
        preset.grounding,
        "\n".join(preset.guardrails),
        inspect.getsource(context_builder.build_prompt),
        STYLE_PRESETS["research_preset"].system_prompt,
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def model_version() -> str:
    settings = get_settings()
    return f"{settings.llm_provider}:{settings.ollama_model}".strip(":")


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

_ROW = """
    id, analysis_uid, case_id, case_uid, preset, analysis_version, status,
    source_version_id, source_content_hash, preset_version, model_version,
    answer, evidence, verification, evidence_paragraph_ids, evidence_chunk_ids,
    error, priority, created_at, generated_at, superseded_by
"""


def get_current(case_uid: str, preset: str) -> dict[str, Any] | None:
    return fetch_one(
        f"SELECT {_ROW} FROM research_analyses WHERE case_uid = %s AND preset = %s AND status = 'current'",
        [case_uid, preset],
    )


def get_generating(case_uid: str, preset: str) -> dict[str, Any] | None:
    return fetch_one(
        f"SELECT {_ROW} FROM research_analyses WHERE case_uid = %s AND preset = %s AND status = 'generating'",
        [case_uid, preset],
    )


def list_versions(case_uid: str, preset: str) -> list[dict[str, Any]]:
    """Every analysis of this preset that produced something, newest first."""
    return fetch_all(
        f"""
        SELECT {_ROW} FROM research_analyses
        WHERE case_uid = %s AND preset = %s AND status IN ('current', 'historical')
        ORDER BY analysis_version DESC
        """,
        [case_uid, preset],
    )


def get_version(case_uid: str, preset: str, analysis_version: int) -> dict[str, Any] | None:
    return fetch_one(
        f"""
        SELECT {_ROW} FROM research_analyses
        WHERE case_uid = %s AND preset = %s AND analysis_version = %s
          AND status IN ('current', 'historical')
        """,
        [case_uid, preset, analysis_version],
    )


# ---------------------------------------------------------------------------
# Staleness — derived on read
# ---------------------------------------------------------------------------

NONE, STALE, CRITICAL = "none", "stale", "critical"


def corrections_since(case_uid: str) -> list[dict[str, Any]]:
    """Every correction whose effect on the resolved view is on record.

    Loaded once per request and filtered per analysis in Python, so a nine-preset
    archive summary costs one query rather than nine.
    """
    return fetch_all(
        """
        SELECT field_name, status,
               COALESCE(raw_data->>'correction_class', 'substantive') AS correction_class,
               -- When it changed what the resolved view shows. Recorded
               -- explicitly by healing/corrections.py on approve, auto-apply and
               -- revert — NOT `updated_at`, which any unrelated touch would move
               -- and so fake a stale analysis.
               COALESCE((raw_data->>'effective_at')::timestamptz, applied_at, reviewed_at) AS effective_at
        FROM metadata_correction_candidates
        WHERE case_uid = %s AND status = ANY(%s)
        """,
        [case_uid, list(_EFFECTIVE_STATUSES)],
    )


def staleness(
    analysis: dict[str, Any],
    current_source: dict[str, Any] | None,
    corrections: list[dict[str, Any]],
) -> dict[str, Any]:
    """How far this analysis is from the judgment as it stands now.

    CRITICAL  the judgment text it read has changed, or a correction has since
              changed who or what the case is. It cannot be presented as current.
    STALE     a correction has changed metadata that is not identity.
    NONE      nothing it depends on has moved.

    A formatting-class correction ("State of X" -> "The State of X") changes
    nothing a reader relies on, and deliberately does not mark anything stale —
    the phase-2 brief's own example of a correction that needs no regeneration.
    """
    if current_source and analysis.get("source_content_hash") != current_source.get("source_content_hash"):
        return {
            "level": CRITICAL,
            "reason": "The judgment text this analysis was generated from has changed since.",
        }

    generated_at = analysis.get("generated_at")
    level, reasons = NONE, []
    for c in corrections:
        if c.get("correction_class") == "formatting" or not generated_at:
            continue
        if not c.get("effective_at") or c["effective_at"] <= generated_at:
            continue
        field = c.get("field_name") or "metadata"
        verb = "reverted" if c.get("status") == "reverted" else "corrected"
        if field in IDENTITY_FIELDS:
            level = CRITICAL
            reasons.append(f"The case's {field.replace('_', ' ')} was {verb} after this analysis was generated.")
        elif level != CRITICAL:
            level = STALE
            reasons.append(f"The case's {field.replace('_', ' ')} was {verb} after this analysis was generated.")
    return {"level": level, "reason": " ".join(dict.fromkeys(reasons)) or None}


# ---------------------------------------------------------------------------
# Claim / commit
# ---------------------------------------------------------------------------

def reap_abandoned(case_uid: str, preset: str) -> None:
    """A claim older than the TTL belongs to a request that is not coming back."""
    execute(
        """
        UPDATE research_analyses
        SET status = 'failed', error = COALESCE(error, 'Abandoned: generation did not finish')
        WHERE case_uid = %s AND preset = %s AND status = 'generating'
          AND created_at < NOW() - make_interval(secs => %s)
        """,
        [case_uid, preset, _claim_ttl_seconds()],
    )


def claim(
    *,
    case_uid: str,
    case_id: int | None,
    preset: Preset,
    source: dict[str, Any],
    priority: int,
    user_id: int | None,
) -> dict[str, Any] | None:
    """Claim the next analysis version of this preset. None if someone holds one."""
    reap_abandoned(case_uid, preset.id)
    try:
        rows = execute(
            f"""
            INSERT INTO research_analyses (
                case_id, case_uid, preset, analysis_version, status,
                source_version_id, source_content_hash, preset_version, model_version,
                requested_by_user_id, priority
            )
            SELECT %s, %s, %s, COALESCE(MAX(analysis_version), 0) + 1, 'generating',
                   %s, %s, %s, %s, %s, %s
            FROM research_analyses WHERE case_uid = %s AND preset = %s
            RETURNING {_ROW}
            """,
            [
                case_id, case_uid, preset.id,
                source.get("id"), source.get("source_content_hash"), preset_version(preset), model_version(),
                user_id, priority,
                case_uid, preset.id,
            ],
        )
    except psycopg2.errors.UniqueViolation:
        # Either the generating index (someone is already generating this) or
        # the version key (someone claimed the same number a moment earlier).
        return None
    return rows[0] if rows else None


def commit(claimed: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Promote a claim to `current`, demoting the previous current, atomically.

    Order matters: the partial unique index allows one `current` per preset, so
    the old one is demoted before the new one is promoted — inside one
    transaction, so no reader ever sees zero current analyses or two.
    """
    evidence = result.get("evidence") or []
    paragraph_ids = sorted({str(e["paragraph_id"]) for e in evidence if e.get("paragraph_id")})
    chunk_ids = sorted({str(e["chunk_uid"]) for e in evidence if e.get("chunk_uid")})
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE research_analyses SET status = 'historical', superseded_by = %s
            WHERE case_uid = %s AND preset = %s AND status = 'current'
            """,
            [claimed["id"], claimed["case_uid"], claimed["preset"]],
        )
        cur.execute(
            f"""
            UPDATE research_analyses
            SET status = 'current', answer = %s, evidence = %s, verification = %s,
                evidence_paragraph_ids = %s, evidence_chunk_ids = %s, generated_at = NOW(), error = NULL
            WHERE id = %s AND status = 'generating'
            RETURNING {_ROW}
            """,
            [
                result.get("answer"), as_jsonb(to_jsonable(evidence)), as_jsonb(to_jsonable(result.get("verification"))),
                paragraph_ids, chunk_ids, claimed["id"],
            ],
        )
        row = cur.fetchone()
    if not row:
        raise RuntimeError("The analysis claim was lost before it could be committed.")
    return dict(row)


def fail(claimed: dict[str, Any], error: str) -> None:
    """A generation that errored. Kept, for diagnosis; the previous current stays."""
    execute(
        "UPDATE research_analyses SET status = 'failed', error = %s WHERE id = %s AND status = 'generating'",
        [error[:2000], claimed["id"]],
    )


def release(claimed: dict[str, Any]) -> None:
    """A claim that produced nothing worth keeping (insufficient, model unavailable).

    Deleted rather than failed: nothing was generated, so there is no analysis
    to preserve, and a later user should simply be able to try.
    """
    execute("DELETE FROM research_analyses WHERE id = %s AND status = 'generating'", [claimed["id"]])


def wait_for_claim(case_uid: str, preset: str, *, poll: float = 1.5) -> dict[str, Any] | None:
    """Wait for someone else's generation of this preset, then return its result.

    Bounded by the claim TTL. Returns the resulting `current` (None if their
    generation produced nothing, in which case the caller may try itself).
    """
    deadline = time.monotonic() + _claim_ttl_seconds()
    while time.monotonic() < deadline:
        if not get_generating(case_uid, preset):
            return get_current(case_uid, preset)
        time.sleep(poll)
    reap_abandoned(case_uid, preset)
    return get_current(case_uid, preset)


# ---------------------------------------------------------------------------
# Presentation
# ---------------------------------------------------------------------------

def provenance(
    analysis: dict[str, Any],
    current_source: dict[str, Any] | None,
    corrections: list[dict[str, Any]],
    *,
    labels: dict[int, int] | None = None,
) -> dict[str, Any]:
    """What a reader needs to judge whether to trust a stored analysis."""
    labels = labels if labels is not None else version_numbers(
        [analysis.get("source_version_id"), (current_source or {}).get("id")]
    )
    return {
        "analysis_uid": str(analysis["analysis_uid"]),
        "analysis_version": analysis["analysis_version"],
        "status": analysis["status"],
        "generated_at": to_jsonable(analysis.get("generated_at")),
        "model_version": analysis.get("model_version"),
        "preset_version": analysis.get("preset_version"),
        "source": {
            "generated_from": labels.get(analysis.get("source_version_id") or 0),
            "current": (current_source or {}).get("version_no"),
            "generated_hash": analysis.get("source_content_hash"),
            "current_hash": (current_source or {}).get("source_content_hash"),
        },
        "staleness": staleness(analysis, current_source, corrections),
    }


def summary(
    case_uid: str, current_source: dict[str, Any] | None, *, include_content: bool = False
) -> dict[str, Any]:
    """The archive for one judgment: every preset's state, in tab order.

    One query for the analyses, one for corrections, one for version labels —
    regardless of how many presets are archived.

    `include_content` carries each current analysis's answer and evidence too, so
    a Research screen opening the case can render every archived tab from this
    one response — the phase-2 brief's "the nine sections should be available
    without waiting for nine separate calls".
    """
    rows = fetch_all(
        f"""
        SELECT {_ROW} FROM research_analyses
        WHERE case_uid = %s AND status IN ('current', 'generating')
        """,
        [case_uid],
    )
    corrections = corrections_since(case_uid)
    labels = version_numbers(
        [r.get("source_version_id") for r in rows] + [(current_source or {}).get("id")]
    )
    by_preset: dict[str, dict[str, dict[str, Any]]] = {}
    for r in rows:
        by_preset.setdefault(r["preset"], {})[r["status"]] = r

    presets = []
    for pid in PRESET_IDS:
        entry = by_preset.get(pid, {})
        current = entry.get("current")
        generating = bool(entry.get("generating"))
        if not current:
            presets.append({"preset": pid, "state": "generating" if generating else "missing"})
            continue
        prov = provenance(current, current_source, corrections, labels=labels)
        level = prov["staleness"]["level"]
        entry_out: dict[str, Any] = {
            "preset": pid,
            "state": {NONE: "current", STALE: "stale", CRITICAL: "critical"}[level],
            "refreshing": generating,
            "provenance": prov,
        }
        if include_content:
            from Backend.utils.sanitize import mask_case_uid_in_text, remove_case_uid_recursive

            entry_out["analysis"] = {
                "answer": mask_case_uid_in_text(current.get("answer") or ""),
                "evidence": remove_case_uid_recursive(current.get("evidence") or []),
                "verification": remove_case_uid_recursive(current.get("verification")),
            }
        presets.append(entry_out)
    return {"case_uid": case_uid, "source_version": (current_source or {}).get("version_no"), "presets": presets}
