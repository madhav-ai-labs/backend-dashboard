"""`POST /research` -- the unified research endpoint of doc section 21 -- and the
Research Archive it now reads from and writes to."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from Backend.llm.scheduler import P0, P1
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
    #: `background` for work the reader is not waiting on (Refresh All). A
    #: client can only lower its own priority: there is nothing above `user`.
    priority: Literal["user", "background"] = "user"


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
def research(payload: ResearchRequest):
    try:
        return run_research(
            payload.query,
            case_uid=payload.case_uid,
            preset_id=payload.preset,
            limit=payload.limit,
            refresh=payload.refresh,
            priority=P1 if payload.priority == "background" else P0,
            user_id=_user_id(),
        )
    except UnknownPreset as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown preset '{exc}'. Expected one of: {', '.join(PRESET_IDS)}",
        )


@router.get("/archive/{case_uid}")
def archive_summary(case_uid: str, include_content: bool = True):
    """Every preset's archive state for one judgment, in tab order.

    What the Research screen reads when a case opens, so archived sections render
    immediately and only missing ones cost a model run. No model is called here.
    """
    source = source_version.current_source_version(case_uid)
    if source is None:
        raise HTTPException(status_code=404, detail="Case not found.")
    return archive.summary(case_uid, source, include_content=include_content)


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
