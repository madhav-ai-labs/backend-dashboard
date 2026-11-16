from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from Backend.artifacts.exporters import (
    ExportUnavailable,
    export_docx,
    export_docx_for,
    export_markdown,
    export_plain_text,
    remove_export,
)
from Backend.artifacts.service import (
    ArtifactChanged,
    RESTORE_ORIGINS,
    count_artifacts,
    create_artifact,
    get_artifact,
    list_artifacts,
    people_with_access,
    revert_artifact,
    set_classification,
    update_artifact,
    update_artifact_content_json,
)

router = APIRouter(prefix="/artifacts", tags=["Artifacts"])


class ArtifactCreate(BaseModel):
    title: str
    content: str = ""
    artifact_type: str = "draft"
    matter_uid: Optional[str] = None
    session_uid: Optional[str] = None
    content_json: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ArtifactPatch(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    status: Optional[str] = None
    classification: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    # The `content_version` the editor last had from the server. Sent with new
    # content, it makes the save conditional: if the stored text has moved on
    # since (another tab, a colleague, a refinement), the save is refused
    # rather than silently replacing their work. Omitted, the save is
    # unconditional — which is also how "keep mine" is said.
    base_version: Optional[str] = Field(default=None, max_length=80)


def _with_version(art: dict[str, Any]) -> dict[str, Any]:
    """The artifact, with the version of its text an editor saves against."""
    from Backend.drafting.content import content_version

    return {**art, "content_version": content_version(art.get("content") or "")}


def _conflict(current: dict[str, Any]) -> HTTPException:
    from Backend.drafting.content import content_version

    return HTTPException(status_code=409, detail={
        "code": "edit_conflict",
        "message": "This draft was changed somewhere else after you opened it, so your changes were not saved.",
        "current_version": content_version(current.get("content") or ""),
        "updated_at": current.get("updated_at"),
    })


@router.post("")
def create(payload: ArtifactCreate):
    return create_artifact(payload.title, payload.content, payload.artifact_type, payload.matter_uid, payload.session_uid, payload.content_json, payload.metadata)


@router.get("")
def list_(
    matter_uid: str | None = None,
    session_uid: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    count_only: bool = Query(False, description="Return only the count, with no rows and no limit"),
    standalone: bool = Query(False, description="Only drafts that belong to no matter (the studio's own list)"),
):
    if standalone and matter_uid:
        raise HTTPException(status_code=422, detail={
            "code": "invalid", "message": "A list cannot be of one matter and of no matter at once."})
    if count_only:
        return {"count": count_artifacts(matter_uid, session_uid, standalone=standalone)}
    return {"results": list_artifacts(matter_uid, session_uid, limit, offset, standalone=standalone)}


@router.get("/{artifact_uid}")
def get(artifact_uid: str):
    art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")
    return _with_version(art)


@router.patch("/{artifact_uid}")
def patch(artifact_uid: str, payload: ArtifactPatch):
    art = None
    if payload.classification is not None:
        try:
            art = set_classification(artifact_uid, payload.classification)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    if any(v is not None for v in (payload.title, payload.content, payload.status)) or payload.metadata:
        expected = None
        if payload.content is not None and payload.base_version:
            from Backend.drafting.content import content_version

            current = get_artifact(artifact_uid, "edit")
            if not current:
                raise HTTPException(status_code=404, detail="Not found.")
            if content_version(current.get("content") or "") != payload.base_version:
                raise _conflict(current)
            # Compared a moment ago; the write itself is conditional on the
            # same text, so a save that lands in between still loses cleanly.
            expected = current.get("content") or ""
        try:
            art = update_artifact(artifact_uid, title=payload.title, content=payload.content, status=payload.status,
                                  metadata=payload.metadata, expected_content=expected)
        except ArtifactChanged:
            raise _conflict(get_artifact(artifact_uid) or {}) from None
    if art is None:
        art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")
    return _with_version(art)


class ArtifactRevert(BaseModel):
    version_id: str


@router.post("/{artifact_uid}/revert")
def revert(artifact_uid: str, payload: ArtifactRevert):
    """Restore a previous version of a draft.

    The counterpart to a refine: the endpoint returns a `version_id` for the
    state it replaced, and this is what turns that id into a real undo. The
    current content is snapshotted first, so the revert is itself undoable.
    """
    try:
        art = revert_artifact(artifact_uid, payload.version_id)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"Artifact '{artifact_uid}' has no version '{payload.version_id}'.",
        )
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")
    return art


@router.get("/{artifact_uid}/versions")
def versions(artifact_uid: str):
    """The restore points available for a draft, newest first.

    Content is deliberately omitted — this is a picker, and a full history of a
    long pleading is a large response nobody asked for. `POST /revert` reads the
    content server-side.
    """
    art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")
    rows = (art.get("metadata") or {}).get("versions") or []
    return {
        "results": [
            {
                "version_id": v.get("version_id"),
                "origin": v.get("origin"),
                "seq": v.get("seq"),
                "title": v.get("title"),
                "updated_at": v.get("updated_at"),
                "restore_point": v.get("origin") in RESTORE_ORIGINS,
            }
            for v in reversed(rows)
            if v.get("version_id")
        ]
    }


@router.get("/{artifact_uid}/collaborators")
def collaborators(artifact_uid: str):
    """The people who can open this draft.

    Computed by the authorization engine for each member — assignment, team,
    grant, profile — so the list is exactly who has access, not "everyone in
    the organization". `via` says why.
    """
    people = people_with_access(artifact_uid)
    return {"results": people, "count": len(people), "scope": "access"}


@router.get("/{artifact_uid}/format")
def document_format(artifact_uid: str):
    """The resolved presentation rules for this draft.

    The editor renders its page from this, the print stylesheet sizes itself from
    it and the DOCX writer writes from it, so there is one answer to "what is
    this document" rather than the four there used to be.

    It is resolved from what the draft was *generated* under — its template and
    its court, both already in `content_json` — rather than from anything the
    caller passes, so reopening a draft a year later gives the same page it was
    written on.
    """
    art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")

    from Backend.drafting.docmodel import profile as docprofile
    from Backend.drafting.docmodel.geometry import PaperError, UnitError
    from Backend.drafting.templates_registry import TEMPLATES

    content_json = art.get("content_json") or {}
    template_key = content_json.get("template_key") or art.get("artifact_type") or ""
    tmpl = TEMPLATES.get(template_key) or {}
    try:
        answer = docprofile.resolve_document_format(
            # A draft whose template is not in the registry (an older row, or a
            # research export) still gets a page: the house profile covers every
            # field, and the family simply does not narrow the ladder.
            document_family=tmpl.get("family") or "*",
            document_type=tmpl.get("document_type") or template_key,
            court_name=content_json.get("court"),
            state=content_json.get("jurisdiction"),
            law_version="current",
            # Rung 4. Resolved here as well as at export time, or the page the
            # editor shows and the page the .docx carries would differ for any
            # firm that has a template.
            type_profile=_type_profile(tmpl.get("family") or "*", template_key),
            firm_profile=_firm_profile(),
            overrides=content_json.get("format_overrides") or None,
        )
    except (docprofile.ProfileError, PaperError, UnitError) as exc:
        # A stored override that no longer resolves is the document's problem,
        # not the server's, and saying so beats serving a page it did not ask for.
        raise HTTPException(status_code=422, detail=str(exc)) from None
    answer["artifact_uid"] = artifact_uid
    answer["template_key"] = template_key or None
    # What it was generated under, so a screen can say the format moved since.
    answer["generated_under"] = content_json.get("format_spec_id")
    # Sent back on a page change, so two people changing margins is a 409 rather
    # than a silent overwrite.
    answer["format_version"] = _format_version(content_json)
    return answer


@router.post("/import-docx")
async def import_docx_file(
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
    matter_uid: Optional[str] = Form(None),
    accept_tracked: bool = Form(False),
):
    """Open a Word document as a draft.

    A lawyer's existing work is in `.docx`, and asking them to retype it is
    asking them not to use the product. The body becomes canonical HTML, the
    page setup becomes this document's format overrides, and the response says
    plainly what could not be brought across — counted and named, never
    silently dropped.
    """
    import tempfile
    from pathlib import Path

    from Backend.documents.sandbox import ExtractionRefused, inspect_archive
    from Backend.drafting.docmodel.docx_import import (
        DocxImportError,
        DocxImportRefused,
        import_docx,
    )

    data = await file.read()
    if not data:
        raise HTTPException(status_code=422, detail="That file is empty.")

    # An uploaded .docx is a zip from outside, so it goes through the same
    # guard every uploaded document does before anything opens it: a package
    # that expands to more than a document could be is refused, not parsed.
    with tempfile.TemporaryDirectory(prefix="madhav-import-") as folder:
        path = Path(folder) / "upload.docx"
        path.write_bytes(data)
        try:
            inspect_archive(path)
        except ExtractionRefused as exc:
            # `.message` is the sentence written for a reader; `args` holds only
            # that one value, so indexing past it is how a refusal became a 500.
            raise HTTPException(status_code=422, detail=exc.message) from None

    try:
        opened = import_docx(data, accept_tracked=accept_tracked)
    except DocxImportRefused as exc:
        # 422 with something the lawyer can act on, not a generic failure.
        raise HTTPException(
            status_code=422,
            detail={"code": "tracked_changes", "message": str(exc)},
        ) from None
    except DocxImportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    name = (title or opened["title"] or file.filename or "Imported document").rsplit(".docx", 1)[0]
    artifact = create_artifact(
        name,
        opened["content"],
        "imported",
        matter_uid,
        None,
        {
            "imported_from": file.filename,
            # Stored so the editor opens the page the document was written on,
            # not the house page.
            "format_overrides": opened["format_overrides"],
            "import_report": opened["report"],
        },
        {},
    )
    # Keep the package itself, so exporting can patch it rather than rebuild
    # it — that is what lets a header, a custom style or a numbering definition
    # this editor cannot express survive a round trip. Absent on a deployment
    # without `schema/document_format.sql`: importing still works, it simply
    # cannot offer the original-fidelity export afterwards.
    from Backend.format_profiles import service as sources

    kept = sources.store_source(
        data=data,
        filename=file.filename or "imported.docx",
        census=opened["report"],
        artifact_id=artifact.get("id"),
        # The body-level content that could not be modelled, stashed beside the
        # package and anchored in the draft, so an original-fidelity export can
        # put each piece back where it was.
        preserved=opened.get("preserved") or [],
    )

    return {
        **artifact,
        "report": opened["report"],
        "format_overrides": opened["format_overrides"],
        # Whether a later export can keep the original's own formatting.
        "keeps_original": bool(kept),
        "preserved": len(opened.get("preserved") or []),
    }


@router.get("/{artifact_uid}/authorities")
def authorities(artifact_uid: str):
    """What this draft cites, and where.

    Found in the document's own words, never guessed and never looked up: a
    table of authorities is a list of what the document cites, which the
    document can answer by itself. Whether those authorities say what the draft
    claims is the research side's question, and it can actually read them.
    """
    art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")

    from Backend.drafting.docmodel import authorities as toa

    found = toa.collect(art.get("content") or "")
    return {
        **found,
        "html": toa.as_html(found),
        "total": sum(len(rows) for rows in found.values()),
    }


class FormatOverrides(BaseModel):
    """What a lawyer changed about this document's page, and what they changed it from."""

    overrides: dict[str, Any] = Field(default_factory=dict)
    # The `format_version` the editor was showing. A save over someone else's
    # newer one answers 409 rather than overwriting it — the same bargain
    # `base_version` strikes for the text. Without it, two people changing
    # margins is last-write-wins in silence, because `content_json` is written
    # by a path that deliberately makes no version snapshot.
    base_format_version: Optional[str] = None


def _format_version(content_json: dict[str, Any]) -> str:
    """A stable id for a document's page settings."""
    import hashlib
    import json

    raw = json.dumps(content_json.get("format_overrides") or {}, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@router.put("/{artifact_uid}/format")
def set_document_format(artifact_uid: str, payload: FormatOverrides):
    """Change this document's page: margins, paper, orientation.

    Only presentation is accepted, and only keys a profile actually has. An
    override is stored, never a whole resolved profile — so a document keeps
    following its house format for everything it has not deliberately changed,
    and a later change to that format reaches it.
    """
    from Backend.drafting.docmodel import profile as docprofile
    from Backend.drafting.docmodel.geometry import PaperError, UnitError

    current = get_artifact(artifact_uid, "edit")
    if not current:
        raise HTTPException(status_code=404, detail="Not found.")
    content_json = current.get("content_json") or {}

    served = _format_version(content_json)
    if payload.base_format_version and payload.base_format_version != served:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "format_conflict",
                "message": "Someone else changed this document's page while you were editing it.",
                "format_version": served,
            },
        )

    merged = {**(content_json.get("format_overrides") or {})}
    for key, value in (payload.overrides or {}).items():
        # Shallow-merge each section so changing a margin does not drop the
        # paper size somebody set a moment ago.
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value

    tmpl = content_json.get("template_key") or current.get("artifact_type") or ""
    try:
        from Backend.drafting.templates_registry import TEMPLATES

        template = TEMPLATES.get(tmpl) or {}
        # Resolved before it is stored: an override that cannot be laid out is
        # refused here, not discovered by the editor the next time it opens.
        resolved = docprofile.resolve_document_format(
            document_family=template.get("family") or "*",
            document_type=template.get("document_type") or tmpl,
            court_name=content_json.get("court"),
            state=content_json.get("jurisdiction"),
            overrides=merged or None,
        )
    except (docprofile.ProfileError, PaperError, UnitError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    updated = update_artifact_content_json(artifact_uid, {"format_overrides": merged})
    if not updated:
        raise HTTPException(status_code=404, detail="Not found.")
    resolved["artifact_uid"] = artifact_uid
    resolved["template_key"] = tmpl or None
    resolved["generated_under"] = content_json.get("format_spec_id")
    resolved["format_version"] = _format_version(updated.get("content_json") or {})
    return resolved


@router.get("/{artifact_uid}/export/{fmt}")
def export(artifact_uid: str, fmt: str, fidelity: str = Query("auto")):
    """Export a draft. `export` is its own permission (and an organization can
    turn exports off); every export is audited. The file is written to a
    private temporary directory and removed once it has been sent.

    For `docx`, `fidelity` chooses how it is written:

    * `original` patches the Word file the draft was imported from — only the
      body is replaced, so headers, footers, custom styles, numbering
      definitions, the theme and the fonts all survive, because nothing
      rebuilds them.
    * `house` builds a new document from the resolved format profile.
    * `auto` (the default) takes the original where there is one.

    Which route was taken is sent back in `X-Madhav-Fidelity`, so a screen can
    say it rather than leave a lawyer wondering why two exports differ.
    """
    # One writer per format. `txt` used to fall into the `else` with `md` and be
    # served a Markdown file under a `.txt` request, and `export_plain_text` was
    # wired to nothing — so the only honest fix is a table, not another branch.
    writers = {
        "docx": export_docx,
        "md": export_markdown,
        "markdown": export_markdown,
        "txt": export_plain_text,
    }
    writer = writers.get(fmt.lower())
    if not writer:
        raise HTTPException(
            status_code=400, detail=f"Supported exports: {', '.join(sorted(writers))}."
        )
    art = get_artifact(artifact_uid, "export")
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")
    title = art.get("title") or "artifact"
    content = art.get("content") or ""
    took = "house"
    try:
        if fmt.lower() == "docx":
            path, took = export_docx_for(
                title,
                content,
                artifact_id=art.get("id"),
                formatting=_resolved_formatting(art),
                fidelity=fidelity if fidelity in ("auto", "house", "original") else "auto",
            )
        else:
            path = writer(title, content)
    except ExportUnavailable as exc:
        # 501, not 500: the request was fine and the deployment cannot answer it.
        # Never answered with a different format — see `exporters` docstring.
        raise HTTPException(status_code=501, detail=exc.reason) from None
    return FileResponse(
        path,
        filename=path.name,
        headers={"Cache-Control": "no-store", "X-Madhav-Fidelity": took},
        background=BackgroundTask(remove_export, path),
    )


def _resolved_formatting(art: dict[str, Any]) -> dict[str, Any] | None:
    """This draft's own resolved page, for the house writer.

    So an export uses the same margins and typography the editor showed —
    including a firm template and anything the lawyer changed — rather than
    falling back to the house profile and quietly producing a different page.
    """
    from Backend.drafting.docmodel import profile as docprofile
    from Backend.drafting.templates_registry import TEMPLATES

    content_json = art.get("content_json") or {}
    key = content_json.get("template_key") or art.get("artifact_type") or ""
    template = TEMPLATES.get(key) or {}
    try:
        resolved = docprofile.resolve_document_format(
            document_family=template.get("family") or "*",
            document_type=template.get("document_type") or key,
            court_name=content_json.get("court"),
            state=content_json.get("jurisdiction"),
            type_profile=_type_profile(template.get("family") or "*", key),
            firm_profile=_firm_profile(),
            overrides=content_json.get("format_overrides") or None,
        )
    except Exception:
        # An export must not fail over a page it cannot resolve; the house
        # profile is a worse page than the right one and a far better outcome
        # than no file.
        return None
    return resolved["formatting"]


def _firm_profile() -> dict[str, Any] | None:
    """The organization's default format profile, if it has one. Rung 4."""
    try:
        from Backend.format_profiles import service as profiles

        found = profiles.default_profile()
        return {"format_profile_uid": found["format_profile_uid"],
                "formatting": found["spec"]} if found else None
    except Exception:
        return None


def _type_profile(document_family: str, document_type: str) -> dict[str, Any] | None:
    """A stored profile for this kind of pleading. Rung 3."""
    try:
        from Backend.format_profiles import service as profiles

        found = profiles.type_profile(document_family, document_type)
        return {"format_profile_uid": found["format_profile_uid"],
                "formatting": found["spec"]} if found else None
    except Exception:
        return None
