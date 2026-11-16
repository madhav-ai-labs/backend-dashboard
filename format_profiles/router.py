"""`/format-profiles` — the resolved presentation rules, for every consumer.

Three consumers read the same answer from here: the editor (which renders the
page from it), the print stylesheet, and the DOCX writer. That is the whole
point — the measured state before this existed was four different answers to
"what is this document", because the profile was consulted by the PDF renderer
alone:

    editor on screen   no page at all, Inter 18px, ragged right
    browser print      A4, 2cm margins
    DOCX export        US Letter, Word's own default font
    the profile said   A4, 1in/1.25in, Cambria 12pt, justified

Nothing here touches draft content, and nothing here can: the resolver is never
handed the words (see `docmodel/profile.py`).
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile

from Backend.drafting import format_spec
from Backend.drafting.docmodel import profile as docprofile
from Backend.drafting.docmodel.geometry import ORIENTATIONS, PAGE_SIZES, PaperError, UnitError

router = APIRouter(prefix="/format-profiles", tags=["Document format"])


@router.get("/vocabulary")
def vocabulary() -> dict[str, Any]:
    """Every value a format profile may carry, so a consumer cannot invent one.

    This is the drift guard. The frontend builds its editor and its stylesheet
    from these names, and `contract-check.mjs` compares the two lists — the same
    device that already keeps the drafting template keys and the Study
    vocabularies from drifting apart.
    """
    house = format_spec.GENERIC_INDIA.formatting
    schemes = (house.get("numbering") or {}).get("schemes") or {}
    return {
        "contract_version": docprofile.FORMAT_CONTRACT_VERSION,
        "schema_version": docprofile.FORMAT_SCHEMA_VERSION,
        "rungs": list(docprofile.RUNGS),
        "papers": sorted(PAGE_SIZES),
        "orientations": list(ORIENTATIONS),
        "units": ["twip", "pt", "pc", "in", "mm", "cm", "px"],
        "alignments": ["left", "right", "center", "justified"],
        "styles": [
            {"name": one["name"], "label": one["label"], "html": one["html"],
             "docx_style": one["docx_style"],
             "numbering": one.get("numbering")}
            for one in (house.get("styles") or [])
        ],
        "numbering_schemes": [
            {"name": name, "label": scheme.get("label"),
             "levels": [one["level"] for one in scheme.get("levels") or []],
             "formats": [one["format"] for one in scheme.get("levels") or []]}
            for name, scheme in schemes.items()
        ],
        # Paths a length is served at, as `{twips, css}` rather than a string.
        # Published so the frontend never has to guess which fields to unwrap.
        "length_paths": list(docprofile._LENGTH_PATHS),
        "confidence_levels": [format_spec.HIGH, format_spec.MEDIUM, format_spec.LOW,
                              format_spec.UNKNOWN],
        "requires_verification": format_spec.REQUIRES_VERIFICATION,
    }


@router.get("/resolve")
def resolve(
    document_type: str = Query(..., description="A drafting template key, e.g. bail_regular."),
    document_family: Optional[str] = Query(None, description="Derived from the template if omitted."),
    court: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    district: Optional[str] = Query(None),
    law_version: str = Query("current"),
) -> dict[str, Any]:
    """The resolved format for a document that does not exist yet.

    The New-draft screens need the page before there is a draft to hang it on;
    once there is one, `GET /artifacts/{uid}/format` is the route, because it can
    also read what that draft was generated under.
    """
    from Backend.drafting.templates_registry import TEMPLATES
    from Backend.drafting.template_matcher import is_acceptable, resolve_template

    match = resolve_template(document_type)
    if not is_acceptable(match):
        raise HTTPException(status_code=404, detail=f"Unknown document_type '{document_type}'.")
    tmpl = TEMPLATES[match.template_key]
    return _resolved(
        document_family=document_family or tmpl["family"],
        document_type=tmpl["document_type"],
        court_name=court,
        state=state,
        district=district,
        law_version=law_version,
        type_profile=_type_profile(document_family or tmpl["family"], match.template_key),
        firm_profile=_firm_profile(),
        template_key=match.template_key,
    )


def _type_profile(document_family: str, document_type: str) -> dict[str, Any] | None:
    """A stored profile for this kind of pleading, rung 3 of the ladder."""
    from Backend.format_profiles import service

    found = service.type_profile(document_family, document_type)
    return (
        {"format_profile_uid": found["format_profile_uid"], "formatting": found["spec"]}
        if found
        else None
    )


def _firm_profile() -> dict[str, Any] | None:
    """The organization's default template, rung 4 of the ladder."""
    from Backend.format_profiles import service

    found = service.default_profile()
    return (
        {"format_profile_uid": found["format_profile_uid"], "formatting": found["spec"]}
        if found
        else None
    )


@router.get("")
def list_firm_profiles() -> dict[str, Any]:
    """This organization's own formatting templates. Empty where none is set up."""
    from Backend.format_profiles import service

    return {"results": service.list_profiles(), "available": service.available()}


@router.post("/from-docx")
async def profile_from_upload(
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    make_default: bool = Form(False),
    document_type: Optional[str] = Form(None),
):
    """Read a firm's own Word document as a reusable formatting template.

    Its page setup, typography and alignment become rung 4 of the ladder — a
    firm template overrides only the leaves it names, so a firm that cares
    about margins and nothing else says only that, and keeps the house format
    for the rest.

    **The body is thrown away.** A template is how the firm's documents look,
    not what one of them says.
    """
    import tempfile
    from pathlib import Path

    from Backend.documents.sandbox import ExtractionRefused, inspect_archive
    from Backend.drafting.docmodel.docx_export import profile_from_docx
    from Backend.drafting.docmodel.docx_import import DocxImportError
    from Backend.format_profiles import service

    if not service.available():
        raise HTTPException(
            status_code=501,
            detail="Firm formatting templates are not set up on this deployment.",
        )

    data = await file.read()
    if not data:
        raise HTTPException(status_code=422, detail="That file is empty.")
    with tempfile.TemporaryDirectory(prefix="madhav-template-") as folder:
        path = Path(folder) / "template.docx"
        path.write_bytes(data)
        try:
            inspect_archive(path)
        except ExtractionRefused as exc:
            raise HTTPException(status_code=422, detail=exc.message) from None

    try:
        read = profile_from_docx(data)
    except DocxImportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    profile = service.create_profile(
        name=name or (file.filename or "Firm template").rsplit(".docx", 1)[0],
        spec=read["spec"],
        # A firm's own document is professional precedent, never a court's
        # prescribed format, and the profile says so — so every resolution
        # built on it still reports LOW confidence.
        source={
            "type": format_spec.SOURCE_PROFESSIONAL,
            "title": f"Extracted from {file.filename}",
            "url": None,
            "verified": False,
            "verified_at": None,
        },
        unsupported=read["unsupported"],
        # Named a document type, this becomes rung 3 — "our bail applications
        # are laid out like this" — rather than the firm's default for
        # everything, which is rung 4.
        kind="document_type" if document_type else "firm_template",
        document_family=document_type or "*",
        make_default=make_default and not document_type,
    )
    service.store_source(data=data, filename=file.filename or "template.docx",
                         census=read["census"])
    return {**profile, "unsupported": read["unsupported"]}


@router.post("/{profile_uid}/default")
def make_default(profile_uid: str) -> dict[str, Any]:
    from Backend.format_profiles import service

    updated = service.set_default(profile_uid)
    if not updated:
        raise HTTPException(status_code=404, detail="Not found.")
    return updated


@router.delete("/{profile_uid}")
def remove_profile(profile_uid: str) -> dict[str, Any]:
    from Backend.format_profiles import service

    if not service.delete_profile(profile_uid):
        raise HTTPException(status_code=404, detail="Not found.")
    return {"removed": True}


def _resolved(*, template_key: str | None = None, **kwargs: Any) -> dict[str, Any]:
    """Resolve, and turn a bad profile into a 422 rather than a 500."""
    try:
        answer = docprofile.resolve_document_format(**kwargs)
    except (docprofile.ProfileError, PaperError, UnitError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if template_key:
        answer["template_key"] = template_key
    return answer
