"""`POST /research` -- the unified research endpoint of doc section 21."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from Backend.research.presets import PRESET_IDS, PRESETS
from Backend.research.service import UnknownPreset, run_research

router = APIRouter(prefix="/research", tags=["Research Mode"])


class ResearchRequest(BaseModel):
    query: str
    #: Omit it and the response comes back as `needs_case_selection` with ranked
    #: candidates, rather than the server guessing which judgment was meant.
    case_uid: str | None = None
    preset: str | None = None
    limit: int = Field(default=10, ge=1, le=24)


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
        )
    except UnknownPreset as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown preset '{exc}'. Expected one of: {', '.join(PRESET_IDS)}",
        )
