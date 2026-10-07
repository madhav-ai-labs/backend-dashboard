from __future__ import annotations

import hashlib
import logging
import secrets
from pathlib import Path
from typing import Any

from fastapi import UploadFile

from Backend.authz import guard, registry, resources as res
from Backend.config import get_settings
from Backend.db import as_jsonb, db_cursor, execute, fetch_all, fetch_one, rows_to_jsonable, to_jsonable
from Backend.documents.chunker import chunk_text
from Backend.documents.classifier import classify_document
from Backend.documents.evidence_extractor import extract_issue_candidates, extract_timeline_candidates
from Backend.documents import sandbox
from Backend.notifications import producers
from Backend.auth.context import get_current_context
from Backend.security import filetype

log = logging.getLogger("madhav.documents")

#: What extraction is attempted on. Anything else is stored and served as a
#: download, and reading it as text would only produce noise.
_EXTRACTABLE = ("application/pdf", filetype.DOCX, "text/plain", "text/csv", "application/json",
                "application/rtf")

READ_CHUNK_SIZE = 1024 * 1024  # 1 MB


DOCUMENT_FEATURES = ("documents", "evidence", "strategy")


def _resolve_matter(matter_uid: str | None, feature: str = "documents") -> int | None:
    """
    The matter row id for a uid, or None when no matter was asked for — after
    authorizing the upload there (or in the context, for no matter).

    A uid the caller cannot reach answers exactly like one that does not exist
    (AccessDenied → 404) rather than falling back to None: an upload aimed at a
    matter is never silently stored practice-wide.
    """
    matter = guard.create_in("document", matter_uid, feature=feature)
    return matter.id if matter else None


def stored_file_path(path: str | None) -> Path | None:
    """The stored original, only if it is a file inside the storage root.

    A path read from the database is still checked: nothing outside
    `storage/uploads` is ever served, whatever a row says.
    """
    if not path:
        return None
    root = (get_settings().storage_path / "uploads").resolve()
    try:
        candidate = Path(path).resolve()
    except (OSError, RuntimeError):
        return None
    if root not in candidate.parents or not candidate.is_file():
        return None
    return candidate


async def _read_upload_limited(file: UploadFile, max_bytes: int) -> bytes:
    """Read an UploadFile in chunks and reject as soon as it exceeds max_bytes."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(READ_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"File exceeds {max_bytes // (1024 * 1024)} MB limit")
        chunks.append(chunk)
    return b"".join(chunks)


async def save_upload(file: UploadFile, matter_uid: str | None = None, *, idempotency_key: str | None = None,
                      feature: str = "documents", classification: str | None = None) -> dict[str, Any]:
    """Store the file and its document row now; extract in the background.

    Storing is fast and synchronous, so the caller gets the document back at
    once. Text extraction, chunking and the timeline/issue candidates are the
    `documents.ingest` workflow — HEAVY work that used to hold the upload request
    open. The response carries `workflow_id` / `job_id` to follow; the document's
    `extraction_status` is `pending` until the workflow finishes it.
    """
    from Backend.orchestration import request_manager as rm

    stored = await _store_upload(file, matter_uid, feature=feature, classification=classification)
    if not rm.enforced():
        return _legacy_ingest(stored)
    handle = rm.submit("documents.ingest", {"document_uid": stored["document_uid"]}, idempotency_key=idempotency_key)
    result = to_jsonable(stored)
    result["workflow_id"] = str(handle.workflow["workflow_uid"])
    result["job_id"] = handle.job_uid
    result["links"] = handle.accepted()["links"]
    return result


async def _store_upload(file: UploadFile, matter_uid: str | None, *, feature: str = "documents",
                        classification: str | None = None) -> dict[str, Any]:
    s = get_settings()
    ctx = get_current_context()
    if feature not in DOCUMENT_FEATURES:
        raise ValueError("Unknown document kind.")
    classification = classification or "internal"
    if classification not in registry.CLASSIFICATIONS:
        raise ValueError("Unknown classification.")
    # Resolved (and authorized) first: a bad matter_uid must fail before
    # anything is written to disk, or a rejected upload still leaves a file behind.
    matter_id = _resolve_matter(matter_uid, feature)
    p = guard.principal()
    if not p.personal_owner and not registry.at_most(classification, p.snapshot.rules.get("clearance")):
        raise ValueError("You can't classify a document above your own clearance.")
    max_bytes = s.max_upload_mb * 1024 * 1024
    content = await _read_upload_limited(file, max_bytes)

    digest = hashlib.sha256(content).hexdigest()
    safe_name = Path(file.filename or f"upload-{digest[:8]}").name
    # What the bytes are, not what the browser said. A blocked type raises
    # here, before anything is written (BlockedFile is a ValueError).
    detected = filetype.sniff(content, safe_name)
    dest_dir = s.storage_path / "uploads" / str(ctx["organization_id"])
    dest_dir.mkdir(parents=True, exist_ok=True)
    # An internal key: the client's filename can carry a party's name, and has
    # no business in a path on disk. It is kept in the row, for display only.
    # Unique per upload, so removing one document never removes another's file.
    path = dest_dir / f"{digest[:32]}-{secrets.token_hex(4)}{detected.extension}"
    path.write_bytes(content)
    declared = (file.content_type or "").split(";")[0].strip().lower()
    upload_meta = {"detected_kind": detected.kind}
    if declared and declared != detected.mime:
        upload_meta["declared_mime"] = declared[:120]

    rows = execute(
        """
        INSERT INTO workspace_documents(organization_id, matter_id, uploaded_by_user_id, document_type, title, file_name, mime_type, file_size_bytes, storage_path, storage_hash, extracted_text, extraction_status, metadata, feature, classification)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '', 'pending', %s, %s, %s)
        RETURNING id, document_uid::text, organization_id, matter_id, uploaded_by_user_id, document_type, title, file_name, mime_type, file_size_bytes, extraction_status, feature, classification, metadata, created_at, updated_at
        """,
        [ctx["organization_id"], matter_id, ctx["user_id"], classify_document(safe_name, ""), safe_name, safe_name,
         detected.mime, len(content), str(path), digest, as_jsonb(upload_meta), feature, classification],
        returning=True,
    )
    return rows[0]


# ---------------------------------------------------------------------------
# The ingest workflow's steps (orchestration/operations/documents.py)
# ---------------------------------------------------------------------------

def _document_row(document_uid: str) -> dict[str, Any] | None:
    ctx = get_current_context()
    return fetch_one(
        """
        SELECT id, document_uid::text, organization_id, matter_id, file_name, mime_type, storage_path, extracted_text,
               extraction_status, document_type, metadata, is_deleted
        FROM workspace_documents WHERE document_uid::text = %s AND organization_id = %s
        """,
        [document_uid, ctx["organization_id"]],
    )


def extract_document(document_uid: str, *, before_commit=None) -> dict[str, Any]:
    """Step 1: text, classification and chunks. Returns a small summary, never the text."""
    doc = _document_row(document_uid)
    if not doc or doc["is_deleted"]:
        raise LookupError(f"Document {document_uid} no longer exists")
    truncated = False
    if (doc.get("mime_type") or "") not in _EXTRACTABLE:
        text, status, parse_error = "", "empty", None
    else:
        try:
            extracted = sandbox.extract(Path(doc["storage_path"]), doc["mime_type"])
            text, truncated = extracted.text, extracted.truncated
            status = "completed" if text else "empty"
            parse_error = None
        except sandbox.ExtractionRefused as refused:
            # A sentence written for the uploader, never the parser's own.
            text, status, parse_error = "", "failed", refused.message
        except Exception as exc:
            log.error("document %s could not be read: %s: %s", document_uid, type(exc).__name__, exc)
            text, status, parse_error = "", "failed", "This document could not be read."

    doc_type = classify_document(doc["file_name"], text)
    chunks = chunk_text(text)
    if before_commit is not None:
        before_commit()
    metadata = {**(doc.get("metadata") or {}), **({"parse_error": parse_error} if parse_error else {}),
                **({"extraction_truncated": True} if truncated else {})}
    execute(
        """
        UPDATE workspace_documents SET extracted_text = %s, extraction_status = %s, document_type = %s,
               metadata = %s, updated_at = NOW()
        WHERE id = %s
        """,
        [text, status, doc_type, as_jsonb(metadata), doc["id"]],
    )
    for c in chunks:
        execute(
            """
            INSERT INTO workspace_document_chunks(document_id, organization_id, matter_id, chunk_index, chunk_text, chunk_type, token_count, word_count, metadata)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(document_id, chunk_index) DO UPDATE
            SET chunk_text = EXCLUDED.chunk_text,
                chunk_type = EXCLUDED.chunk_type,
                token_count = EXCLUDED.token_count,
                word_count = EXCLUDED.word_count,
                metadata = EXCLUDED.metadata
            """,
            [doc["id"], doc["organization_id"], doc["matter_id"], c["chunk_index"], c["chunk_text"], c["chunk_type"],
             c["token_count"], c["word_count"], as_jsonb({})],
        )
    return {"extraction_status": status, "document_type": doc_type, "chunks_created": len(chunks),
            "text_length": len(text), "parse_error": parse_error}


def timeline_candidates(document_uid: str) -> dict[str, Any]:
    doc = _document_row(document_uid)
    return {"timeline_candidates": extract_timeline_candidates((doc or {}).get("extracted_text") or "")}


def issue_candidates(document_uid: str) -> dict[str, Any]:
    doc = _document_row(document_uid)
    return {"issue_candidates": extract_issue_candidates((doc or {}).get("extracted_text") or "")}


def finalise_document(document_uid: str, inputs: dict[str, Any], *, before_commit=None) -> dict[str, Any]:
    """Fan-in: record the document intelligence and tell the uploader it is ready."""
    doc = _document_row(document_uid)
    if not doc or doc["is_deleted"]:
        raise LookupError(f"Document {document_uid} no longer exists")
    extract = (inputs.get("extract") or {})
    intelligence = {
        "timeline_candidates": (inputs.get("timeline") or {}).get("timeline_candidates", []),
        "issue_candidates": (inputs.get("issues") or {}).get("issue_candidates", []),
        "text_length": extract.get("text_length", len(doc.get("extracted_text") or "")),
    }
    if before_commit is not None:
        before_commit()
    metadata = {**(doc.get("metadata") or {}), "document_intelligence": intelligence}
    execute("UPDATE workspace_documents SET metadata = %s, updated_at = NOW() WHERE id = %s",
            [as_jsonb(metadata), doc["id"]])
    result = to_jsonable({**{k: v for k, v in doc.items() if k not in ("extracted_text", "is_deleted", "storage_path")},
                          "extraction_status": extract.get("extraction_status", doc["extraction_status"]),
                          "document_type": extract.get("document_type", doc["document_type"]),
                          "metadata": metadata})
    result["chunks_created"] = extract.get("chunks_created", 0)
    result["document_intelligence"] = intelligence
    producers.document_uploaded(result)
    return result


def _legacy_ingest(stored: dict[str, Any]) -> dict[str, Any]:
    """ORCHESTRATION_ENFORCED=false only: the whole ingest inline, as it used to be."""
    uid = stored["document_uid"]
    extract = extract_document(uid)
    return finalise_document(uid, {"extract": extract, "timeline": timeline_candidates(uid),
                                   "issues": issue_candidates(uid)})


def _document_filters(matter_uid: str | None, feature: str | None = None) -> tuple[str, list[Any]]:
    """The WHERE shared by the list and the count, so the two cannot disagree —
    and both only ever over the documents the caller may read."""
    from Backend.retention.service import listed

    where, scope_params = guard.scope("document", "view", "d")
    params: list[Any] = list(scope_params)
    where += f" AND d.is_deleted = false AND {listed('d')}"
    if matter_uid:
        where += " AND m.matter_uid::text = %s"
        params.append(matter_uid)
    if feature:
        where += " AND d.feature = %s"
        params.append(feature)
    return where, params


def count_documents(matter_uid: str | None = None, feature: str | None = None) -> dict[str, Any]:
    """
    An exact document count, plus the same count broken down by `document_type`.

    The breakdown is here because "Court Orders" is a SUBSET of documents that the
    frontend picks out by matching `document_type`, and a bare integer cannot
    express that. Returning the raw type counts lets the frontend keep applying
    its own rule -- moving the "what counts as a court order" vocabulary into the
    backend is exactly how the design language got split before.
    """
    where, params = _document_filters(matter_uid, feature)
    rows = fetch_all(
        f"""
        SELECT COALESCE(d.document_type, 'unknown') AS document_type, COUNT(*) AS count
        FROM workspace_documents d
        LEFT JOIN workspace_matters m ON m.id = d.matter_id
        WHERE {where}
        GROUP BY 1
        """,
        params,
    )
    by_type = {str(r["document_type"]): int(r["count"]) for r in rows}
    return {"count": sum(by_type.values()), "by_type": by_type}


def count_documents_by_matter(matter_uids: list[str]) -> dict[str, int]:
    """How many readable documents each of these matters holds, in one query.

    The Dashboard needs a number per matter, and asking for it a matter at a
    time was one request each. The predicate here is the same `guard.scope`
    + `is_deleted` pair `_document_filters` builds, so a per-matter count can
    never include a document the caller may not read -- it is the single-matter
    count, grouped.

    A matter with nothing readable in it is absent from the result; callers
    report it as 0 rather than as unknown.
    """
    uids = [u for u in dict.fromkeys(matter_uids) if u]
    if not uids:
        return {}
    from Backend.retention.service import listed

    where, params = guard.scope("document", "view", "d")
    params = [*params, uids]
    rows = fetch_all(
        f"""
        SELECT m.matter_uid::text AS matter_uid, COUNT(*) AS count
        FROM workspace_documents d
        JOIN workspace_matters m ON m.id = d.matter_id
        WHERE {where} AND d.is_deleted = false AND {listed('d')} AND m.matter_uid::text = ANY(%s)
        GROUP BY 1
        """,
        params,
    )
    return {str(r["matter_uid"]): int(r["count"]) for r in rows}


def list_documents(matter_uid: str | None = None, limit: int = 50, offset: int = 0,
                   feature: str | None = None) -> list[dict[str, Any]]:
    where, params = _document_filters(matter_uid, feature)
    params.extend([limit, offset])
    rows = fetch_all(
        f"""
        SELECT d.id, d.document_uid::text, d.document_type, d.title, d.file_name, d.mime_type, d.file_size_bytes, d.extraction_status, d.feature, d.classification, d.metadata, d.created_at, d.updated_at,
               m.matter_uid::text
        FROM workspace_documents d
        LEFT JOIN workspace_matters m ON m.id = d.matter_id
        WHERE {where}
        ORDER BY d.created_at DESC
        LIMIT %s OFFSET %s
        """,
        params,
    )
    return rows_to_jsonable(rows)


def get_document(document_uid: str, include_text: bool = False, verb: str = "view") -> dict[str, Any] | None:
    """The document, if the caller may `verb` it. Where the file is stored is
    never part of the answer."""
    guard.document_or_404(document_uid, verb)
    ctx = get_current_context()
    cols = "d.extracted_text," if include_text else ""
    row = fetch_one(
        f"""
        SELECT d.id, d.document_uid::text, d.document_type, d.title, d.file_name, d.mime_type, d.file_size_bytes,
               {cols} d.extraction_status, d.feature, d.classification, d.metadata, d.created_at, d.updated_at,
               m.matter_uid::text
        FROM workspace_documents d
        LEFT JOIN workspace_matters m ON m.id = d.matter_id
        WHERE d.document_uid::text = %s AND d.organization_id = %s AND d.is_deleted = false
        """,
        [document_uid, ctx["organization_id"]],
    )
    return to_jsonable(row) if row else None


def document_file(document_uid: str, *, download: bool) -> dict[str, Any] | None:
    """The stored original: inline needs `view`, an attachment needs `download`
    (its own permission, always audited)."""
    guard.document_or_404(document_uid, "download" if download else "view")
    ctx = get_current_context()
    row = fetch_one(
        "SELECT storage_path, mime_type, file_name FROM workspace_documents "
        "WHERE document_uid::text = %s AND organization_id = %s AND is_deleted = false",
        [document_uid, ctx["organization_id"]],
    )
    if not row:
        return None
    return {"path": stored_file_path(row.get("storage_path")), "mime_type": row.get("mime_type"),
            "file_name": row.get("file_name")}


def update_document(document_uid: str, *, classification: str | None = None, feature: str | None = None,
                    title: str | None = None) -> dict[str, Any] | None:
    """Rename (edit), move between documents/evidence/strategy (classify — it
    changes who can read it) or reclassify (classify)."""
    from Backend.authz.principal import bump_versions

    target = res.document(document_uid)
    if classification is not None or feature is not None:
        guard.require("document.classify", target)
        p = guard.principal()
        if classification is not None:
            if classification not in registry.CLASSIFICATIONS:
                raise ValueError("Unknown classification.")
            if not p.personal_owner and not registry.at_most(classification, p.snapshot.rules.get("clearance")):
                raise ValueError("You can't classify a document above your own clearance.")
        if feature is not None:
            if feature not in DOCUMENT_FEATURES:
                raise ValueError("Unknown document kind.")
            # Moving it must land somewhere the caller could have put it.
            matter = res.matter(id=target.matter_id) if target.matter_id else None
            guard.require("document.create", res.in_matter(matter, "document", feature=feature) if matter
                          else res.in_context(target.org_id, "document", feature=feature, creator=p.user_id))
    if title is not None:
        guard.require("document.edit", target)
    sets, params = [], []
    for column, value in (("classification", classification), ("feature", feature), ("title", title)):
        if value is not None:
            sets.append(f"{column} = %s")
            params.append(value)
    if sets:
        with db_cursor(commit=True) as cur:
            cur.execute(f"UPDATE workspace_documents SET {', '.join(sets)}, updated_at = NOW() "
                        f"WHERE id = %s AND organization_id = %s", [*params, target.id, target.org_id])
            if classification is not None or feature is not None:
                bump_versions(cur, f"org:{target.org_id}")
    return get_document(document_uid)


def get_document_chunks(document_uid: str, limit: int = 100) -> list[dict[str, Any]]:
    guard.document_or_404(document_uid)
    ctx = get_current_context()
    doc = fetch_one("SELECT id FROM workspace_documents WHERE document_uid::text = %s AND organization_id = %s "
                    "AND is_deleted = false", [document_uid, ctx["organization_id"]])
    if not doc:
        return []
    rows = fetch_all(
        """
        SELECT id, chunk_index, page_number, chunk_text, chunk_type, token_count, word_count, metadata, created_at
        FROM workspace_document_chunks
        WHERE document_id = %s AND organization_id = %s
        ORDER BY chunk_index
        LIMIT %s
        """,
        [doc["id"], ctx["organization_id"], limit],
    )
    return rows_to_jsonable(rows)


def purge_derived(document_id: int) -> dict[str, Any]:
    """Remove what was computed from a document and kept beside it.

    The timeline and issue candidates in its metadata are sentences lifted
    from the text, so they are the text. Called by the deletion walk
    (`retention/deletion.py`) after the payload itself has gone.
    """
    execute("UPDATE workspace_documents SET metadata = '{}'::jsonb WHERE id = %s", [document_id])
    return {"document_intelligence": True}


def purge_chunks(document_id: int) -> dict[str, Any]:
    """Remove every chunk of a document, and report that none is left.

    Chunks are what retrieval reads and what an embedding would be computed
    from. `purge_payload` already removes them; this is the deletion walk's own
    stop for them, so a purge that resumed half way still ends with a count of
    zero written down rather than assumed.
    """
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM workspace_document_chunks WHERE document_id = %s RETURNING id", [document_id])
        removed = len(cur.fetchall())
    remaining = fetch_one("SELECT count(*) AS n FROM workspace_document_chunks WHERE document_id = %s",
                          [document_id])
    return {"chunks_removed": removed, "chunks_remaining": int((remaining or {}).get("n") or 0)}


def purge_payload(document_id: int) -> dict[str, Any]:
    """Remove a document's content, keeping its row as a tombstone.

    Called by `retention/service.py` once it has established that the purge is
    authorized, scheduled, due and not under a legal hold. The knowledge of
    what a document is *made of* — the file on disk, the extracted text, the
    chunks that were derived from it — belongs here, in the module that owns
    those tables, rather than being duplicated into the retention layer. A copy
    left behind would mean the deletion did not happen.
    """
    removed: dict[str, Any] = {}
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT storage_path, file_size_bytes FROM workspace_documents WHERE id = %s",
                    [document_id])
        row = cur.fetchone() or {}
        cur.execute("DELETE FROM workspace_document_chunks WHERE document_id = %s RETURNING id", [document_id])
        removed["chunks"] = len(cur.fetchall())
        # The name goes with the content: a file is usually called what it is
        # about ("Sharma bail order.pdf"), and the row outlives the purge.
        cur.execute(
            "UPDATE workspace_documents SET extracted_text = NULL, storage_path = NULL, storage_hash = NULL, "
            "is_deleted = true, file_size_bytes = 0, title = 'Deleted document', file_name = NULL "
            "WHERE id = %s", [document_id])
        removed["bytes"] = int(row.get("file_size_bytes") or 0)
    path = stored_file_path(row.get("storage_path")) if row.get("storage_path") else None
    if path is not None:
        try:
            path.unlink(missing_ok=True)
            removed["file"] = True
        except OSError:
            removed["file"] = False
    return removed
