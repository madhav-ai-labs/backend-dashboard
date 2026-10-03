"""`POST /research` -- the unified research endpoint of doc section 21 -- and the
Research Archive it now reads from and writes to."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from Backend.authz import guard
from Backend.research import archive, source_version
from Backend.research.presets import PRESET_IDS, PRESETS, resolve as resolve_preset
from Backend.research.service import UnknownPreset, run_research
from Backend.utils.sanitize import mask_case_uid_in_text, remove_case_uid_recursive

router = APIRouter(prefix="/research", tags=["Research Mode"])


class ResearchRequest(BaseModel):
    query: str
    #: Omit it and the response comes back as `needs_case_selection` with ranked
    #: candidates, rather than the server guessing which judgment was meant.
    case_uid: str | None = None
    preset: str | None = None
    limit: int = Field(default=10, ge=1, le=24)
    #: Generate a new analysis version even though one is archived. The old one
    #: is kept, and stays current until the new one has generated successfully.
    refresh: bool = False
    # There is no client `priority` field any more: priority is computed by the
    # platform (orchestration §14). Refresh-all is `POST /research/refresh`, a
    # background workflow. A client still sending `priority` is simply ignored.


class RefreshRequest(BaseModel):
    case_uid: str
    #: Which presets to regenerate. Omitted: every stale or critical one.
    presets: list[str] | None = None


def _user_id() -> int | None:
    try:
        from Backend.auth.context import get_current_context

        return get_current_context().get("user_id")
    except Exception:
        return None


def _preset_or_404(preset_id: str):
    preset = resolve_preset(preset_id)
    if not preset:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown preset '{preset_id}'. Expected one of: {', '.join(PRESET_IDS)}",
        )
    return preset


@router.get("/presets")
def list_presets():
    """The nine presets. The frontend's tab ids are these keys."""
    return {
        "presets": [
            {
                "id": p.id,
                "label": p.label,
                "objective": p.objective,
                # `analysis` presets reason beyond the judgment (doc section 20);
                # the UI can say so before the reader trusts the output.
                "grounding": p.grounding,
            }
            for p in (PRESETS[pid] for pid in PRESET_IDS)
        ]
    }


@router.post("")
@router.post("/")
def research(payload: ResearchRequest, request: Request):
    """One research request, run as a `research.preset` job (attached).

    The response body is unchanged; it additionally carries `job_id`, and
    `degradation` when the answer came from a lower rung of the ladder.
    """
    from Backend.orchestration import request_manager as rm

    if not rm.enforced():
        return _legacy_research(payload)
    _, outcome = rm.run(
        "research.preset",
        {"query": payload.query, "case_uid": payload.case_uid, "preset": payload.preset,
         "limit": payload.limit, "refresh": payload.refresh},
        idempotency_key=rm.idempotency_key_from(request),
    )
    return outcome.get("result") if outcome.get("result") is not None else outcome


def _legacy_research(payload: ResearchRequest):
    """ORCHESTRATION_ENFORCED=false only: the pre-orchestration direct path."""
    try:
        return run_research(
            payload.query,
            case_uid=payload.case_uid,
            preset_id=payload.preset,
            limit=payload.limit,
            refresh=payload.refresh,
            user_id=_user_id(),
        )
    except UnknownPreset as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown preset '{exc}'. Expected one of: {', '.join(PRESET_IDS)}",
        )


def _loader():
    """The loader, or a 404 when orchestration is switched off.

    `ORCHESTRATION_ENFORCED=false` is the rollback switch: with it off there are
    no jobs, so there is nothing for the loader to report. A 404 is what the
    Research screen falls back on — one blocking request per tab, as before.
    """
    from Backend.orchestration import request_manager as rm
    from Backend.research import loader

    if not rm.enforced():
        raise HTTPException(status_code=404, detail="The Research loader is not enabled on this backend.")
    return loader


@router.post("/refresh", status_code=202)
def refresh_stale(payload: RefreshRequest):
    """Refresh-all: regenerate stale presets at user priority, through the loader.

    202 Accepted with what each preset turned into (created · promoted ·
    attached · ready) and the case's loading status. Each preset is its own
    background job, so the lawyer can close the tab and the analyses still land;
    the Research screen follows them by polling `GET /research/status`.
    """
    return _loader().refresh_stale(payload.case_uid, payload.presets)


# --- The Progressive Loader --------------------------------------------------

class PresetRequest(BaseModel):
    #: click · refresh · refresh_all · retry — see `loader.request_preset`.
    reason: str = "click"


@router.post("/cases/{case_uid}/open")
def open_case(case_uid: str):
    """The judgment was opened: queue its missing presets in the background, tiered.

    Idempotent. Returns the same body as `GET /research/status`; when `pending`
    is non-zero the screen polls it. Archived presets come from
    `GET /research/archive/{case_uid}` — nothing here calls a model.
    """
    return _loader().open_case(case_uid)


@router.get("/status")
def research_status(case_uid: str):
    """Every preset's loading state for one judgment. Cheap; safe to poll.

    Carries no job ids, priorities, users or organisations: the archive is
    shared, and whose work a generation is stays private. Authentication is
    enforced by the middleware (401 without a session); an unknown case is 404.
    """
    return _loader().status(case_uid)


@router.post("/cases/{case_uid}/presets/{preset_id}/request")
def request_preset(case_uid: str, preset_id: str, payload: PresetRequest | None = None):
    """A lawyer asked for this preset: promote its queued job, attach to the
    running one, or create one at user priority. Never a second generation."""
    return _loader().request_preset(case_uid, preset_id, (payload or PresetRequest()).reason)


@router.get("/archive/{case_uid}")
def archive_summary(case_uid: str, include_content: bool = True):
    """Every preset's archive state for one judgment, in tab order.

    What the Research screen reads when a case opens, so archived sections render
    immediately and only missing ones cost a model run. No model is called here.

    Corpus analysis, shared by every tenant by design — but it still carries
    generation metadata, so the caller must be able to work in their context.
    """
    guard.require_active_principal()
    source = source_version.current_source_version(case_uid)
    if source is None:
        raise HTTPException(status_code=404, detail="Case not found.")
    return archive.summary(case_uid, source, include_content=include_content)


@router.get("/archive/{case_uid}/{preset_id}")
def archive_current(case_uid: str, preset_id: str):
    """One preset's current analysis — what the screen fetches when a preset turns ready."""
    preset = _preset_or_404(preset_id)
    source = source_version.current_source_version(case_uid)
    if source is None:
        raise HTTPException(status_code=404, detail="Case not found.")
    row = archive.get_current(case_uid, preset.id)
    if not row:
        raise HTTPException(status_code=404, detail="This analysis has not been generated yet.")
    return _analysis_payload(row, source)


def _analysis_payload(row: dict, source: dict) -> dict:
    prov = archive.provenance(row, source, archive.corrections_since(row["case_uid"]))
    return {
        "preset": row["preset"],
        "answer": mask_case_uid_in_text(row.get("answer") or ""),
        "evidence": remove_case_uid_recursive(row.get("evidence") or []),
        "verification": remove_case_uid_recursive(row.get("verification")),
        "provenance": prov,
    }


@router.get("/archive/{case_uid}/{preset_id}/versions")
def archive_versions(case_uid: str, preset_id: str):
    """Every analysis version of one preset, newest first — history is never deleted."""
    preset = _preset_or_404(preset_id)
    source = source_version.current_source_version(case_uid)
    if source is None:
        raise HTTPException(status_code=404, detail="Case not found.")
    corrections = archive.corrections_since(case_uid)
    rows = archive.list_versions(case_uid, preset.id)
    labels = source_version.version_numbers([r.get("source_version_id") for r in rows] + [source.get("id")])
    return {
        "preset": preset.id,
        "versions": [archive.provenance(r, source, corrections, labels=labels) for r in rows],
    }


@router.get("/archive/{case_uid}/{preset_id}/versions/{analysis_version}")
def archive_version(case_uid: str, preset_id: str, analysis_version: int):
    """One specific analysis version, current or historical, read-only."""
    preset = _preset_or_404(preset_id)
    source = source_version.current_source_version(case_uid)
    if source is None:
        raise HTTPException(status_code=404, detail="Case not found.")
    row = archive.get_version(case_uid, preset.id, analysis_version)
    if not row:
        raise HTTPException(status_code=404, detail="No such analysis version.")
    return _analysis_payload(row, source)
