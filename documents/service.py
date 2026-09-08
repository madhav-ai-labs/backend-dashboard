from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from fastapi import UploadFile

from Backend.config import get_settings
from Backend.db import as_jsonb, execute, fetch_all, fetch_one, rows_to_jsonable, to_jsonable
from Backend.documents.chunker import chunk_text
from Backend.documents.classifier import classify_document
from Backend.documents.evidence_extractor import extract_issue_candidates, extract_timeline_candidates
from Backend.documents.parser import extract_text
from Backend.notifications import producers
from Backend.auth.context import get_current_context

READ_CHUNK_SIZE = 1024 * 1024  # 1 MB


def _resolve_matter(matter_uid: str | None, org_id: int) -> int | None:
    """
    The matter row id for a uid, or None when no matter was asked for.

    A uid that does not resolve raises rather than returning None. Silently
    falling back to None meant an upload aimed at a matter — a stale active
    matter, a deleted one, a typo — was stored practice-wide and answered 200,
    so the caller had no way to know the file had not gone where it said.
    """
    if not matter_uid:
        return None
    row = fetch_one("SELECT id FROM workspace_matters WHERE matter_uid = %s AND organization_id = %s", [matter_uid, org_id])
    if not row:
        raise LookupError(f"Matter {matter_uid} does not exist in this organization")
    return row["id"]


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


async def save_upload(file: UploadFile, matter_uid: str | None = None) -> dict[str, Any]:
    s = get_settings()
    ctx = get_current_context()
    # Resolved first: a bad matter_uid must fail before anything is written to
    # disk, or a rejected upload still leaves a file behind.
    matter_id = _resolve_matter(matter_uid, int(ctx["organization_id"]))
    max_bytes = s.max_upload_mb * 1024 * 1024
    content = await _read_upload_limited(file, max_bytes)

    digest = hashlib.sha256(content).hexdigest()
    safe_name = Path(file.filename or f"upload-{digest[:8]}").name
    dest_dir = s.storage_path / "uploads" / str(ctx["organization_id"])
    dest_dir.mkdir(parents=True, exist_ok=True)
    path = dest_dir / f"{digest[:16]}-{safe_name}"
    path.write_bytes(content)

    try:
        text = extract_text(path, file.content_type)
        status = "completed" if text else "empty"
    except Exception as exc:
        text = ""
        status = "failed"
        parse_error = str(exc)
    else:
        parse_error = None

    doc_type = classify_document(safe_name, text)
    rows = execute(
        """
        INSERT INTO workspace_documents(organization_id, matter_id, uploaded_by_user_id, document_type, title, file_name, mime_type, file_size_bytes, storage_path, storage_hash, extracted_text, extraction_status, metadata)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id, document_uid::text, organization_id, matter_id, uploaded_by_user_id, document_type, title, file_name, mime_type, file_size_bytes, storage_path, storage_hash, extraction_status, metadata, created_at, updated_at
        """,
        [ctx["organization_id"], matter_id, ctx["user_id"], doc_type, safe_name, safe_name, file.content_type, len(content), str(path), digest, text, status, as_jsonb({"parse_error": parse_error} if parse_error else {})],
        returning=True,
    )
    doc = rows[0]
    chunks = chunk_text(text)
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
            [doc["id"], ctx["organization_id"], matter_id, c["chunk_index"], c["chunk_text"], c["chunk_type"], c["token_count"], c["word_count"], as_jsonb({})],
        )
    result = to_jsonable(doc)
    result["chunks_created"] = len(chunks)
    result["document_intelligence"] = {
        "timeline_candidates": extract_timeline_candidates(text),
        "issue_candidates": extract_issue_candidates(text),
        "text_length": len(text),
    }
    producers.document_uploaded(result)
    return result


def _document_filters(matter_uid: str | None) -> tuple[str, list[Any]]:
    """The WHERE shared by the list and the count, so the two cannot disagree."""
    ctx = get_current_context()
    params: list[Any] = [ctx["organization_id"]]
    where = "d.organization_id = %s AND d.is_deleted = false"
    if matter_uid:
        where += " AND m.matter_uid = %s"
        params.append(matter_uid)
    return where, params


def count_documents(matter_uid: str | None = None) -> dict[str, Any]:
    """
    An exact document count, plus the same count broken down by `document_type`.

    The breakdown is here because "Court Orders" is a SUBSET of documents that the
    frontend picks out by matching `document_type`, and a bare integer cannot
    express that. Returning the raw type counts lets the frontend keep applying
    its own rule -- moving the "what counts as a court order" vocabulary into the
    backend is exactly how the design language got split before.
    """
    where, params = _document_filters(matter_uid)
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


def list_documents(matter_uid: str | None = None, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    where, params = _document_filters(matter_uid)
    params.extend([limit, offset])
    rows = fetch_all(
        f"""
        SELECT d.id, d.document_uid::text, d.document_type, d.title, d.file_name, d.mime_type, d.file_size_bytes, d.extraction_status, d.metadata, d.created_at, d.updated_at,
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


def get_document(document_uid: str, include_text: bool = False) -> dict[str, Any] | None:
    ctx = get_current_context()
    cols = "d.extracted_text," if include_text else ""
    row = fetch_one(
        f"""
        SELECT d.id, d.document_uid::text, d.document_type, d.title, d.file_name, d.mime_type, d.file_size_bytes,
               d.storage_path, d.storage_hash, {cols} d.extraction_status, d.metadata, d.created_at, d.updated_at,
               m.matter_uid::text
        FROM workspace_documents d
        LEFT JOIN workspace_matters m ON m.id = d.matter_id
        WHERE d.document_uid = %s AND d.organization_id = %s AND d.is_deleted = false
        """,
        [document_uid, ctx["organization_id"]],
    )
    return to_jsonable(row) if row else None


def get_document_chunks(document_uid: str, limit: int = 100) -> list[dict[str, Any]]:
    ctx = get_current_context()
    doc = fetch_one("SELECT id FROM workspace_documents WHERE document_uid = %s AND organization_id = %s", [document_uid, ctx["organization_id"]])
    if not doc:
        return []
    rows = fetch_all(
        """
        SELECT id, chunk_index, page_number, chunk_text, chunk_type, token_count, word_count, metadata, created_at
        FROM workspace_document_chunks
        WHERE document_id = %s
        ORDER BY chunk_index
        LIMIT %s
        """,
        [doc["id"], limit],
    )
    return rows_to_jsonable(rows)
