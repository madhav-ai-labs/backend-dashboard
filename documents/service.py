from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Sequence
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

#: What a document can be. The classifier guesses one of the first eight from
#: the name and the opening text; a lawyer can set any of them, and a type a
#: lawyer set is never overwritten by a later guess (`details.type_set_by`).
DOCUMENT_TYPES: tuple[str, ...] = (
    "fir", "charge_sheet", "affidavit", "contract", "petition", "court_order", "notice", "document",
    "complaint", "police_report", "judgment", "bail_application", "written_statement", "reply",
    "medical_report", "forensic_report", "witness_statement", "evidence", "legal_notice", "correspondence",
    "annexure", "photo", "video", "audio", "other",
)

#: The details a lawyer may record about a document (`metadata.details`).
DETAIL_FIELDS: tuple[str, ...] = ("document_date", "source", "author", "description", "tags")

#: How a document list may be ordered.
SORTS: dict[str, str] = {"uploaded": "d.created_at", "title": "lower(d.title)", "type": "d.document_type",
                         "size": "d.file_size_bytes"}

_IMAGE_KINDS = ("image/png", "image/jpeg", "image/tiff", "image/bmp", "image/webp")


class DuplicateDocument(Exception):
    """The same file is already in this matter, and the caller asked to be told
    rather than to store it twice. Answers 409 with the existing document."""

    def __init__(self, existing: list[dict[str, Any]]):
        super().__init__("This file is already in this matter.")
        self.existing = existing


class DocumentError(Exception):
    """Something that cannot be done to a document as it stands."""

    def __init__(self, code: str, message: str, *, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ---------------------------------------------------------------------------
# What state a document is in
# ---------------------------------------------------------------------------
#
# "Uploaded" and "understood" are different things, and a screen must be able
# to tell them apart. The stages a document goes through are recorded on it as
# they happen (`metadata.processing`); `processing_view` turns them into one
# answer on every read. Nothing here says a document was read when it was not.

#: Whether Madhav has read a document into its matter (`processing.reading.state`).
READING_STATES: tuple[str, ...] = ("not_applicable", "not_started", "queued", "reading", "read", "partly_read",
                                   "waiting", "not_queued")

#: What a lawyer is told about a paper of theirs.
#:
#: ⚠️ **These are read by a lawyer, not by an engineer**, and until 23 Dec 2026
#: they did not sound like it. Four of the nine opened with "Processed." --
#: which tells a lawyer nothing about their own case -- and two said a page had
#: "no text layer", which is a term out of the PDF format and means nothing at a
#: desk. A scanned page is a **scan**: that is the word, and what follows from it
#: is that its words cannot be searched until somebody types them.
#:
#: The distinctions underneath are real and are kept. "Kept but not read",
#: "read in part" and "read" are three different states of a lawyer's paper and
#: they act differently on each; only the words changed.
_STATE_LABELS = {
    "processing": "Being opened.",
    "failed": "This file could not be opened.",
    "stored": "Kept on the file. This kind of file is not read for its text.",
    "no_text": "A scan — no text in it to search. Kept on the file.",
    # ⚠️ **Neither of these two may say "Read", and saying it was a real defect.**
    # `indexed` is stored and searchable and **not** read; `partial` is about how
    # much of the paper's *text* came out, not about Madhav reading it. An
    # earlier pass here reworded `indexed` to "Read. Its text can be searched."
    # and the contradiction showed up in a browser within the hour: the Documents
    # screen called all six papers "Read." while every record section said those
    # same six "have not been read yet". Both were true in their own vocabulary
    # and flatly contradictory in English. Only `read`, `reading` and
    # `partly_read` below are about reading.
    "partial": "Part of its text is on the file — some pages are scans.",
    "indexed": "On the file and searchable. Not yet read for what it says.",
    "reading": "Madhav is going through it.",
    "read": "Read.",
    "partly_read": "Madhav read part of it.",
}


def processing_view(row: dict[str, Any]) -> dict[str, Any]:
    """One answer to "what has happened to this document so far"."""
    from Backend.documents import ocr

    meta = row.get("metadata") or {}
    proc = meta.get("processing") or {}
    reading = proc.get("reading") or {}
    status = row.get("extraction_status") or "pending"
    without = int(proc.get("pages_without_text_count") or 0)
    pages = proc.get("pages")
    if status == "pending":
        state = "processing"
    elif status == "failed":
        state = "failed"
    elif status == "empty":
        state = "no_text" if pages or (row.get("mime_type") or "") in _IMAGE_KINDS else "stored"
    elif without:
        state = "partial"
    elif reading.get("state") in ("reading", "queued"):
        state = "reading"
    elif reading.get("state") in ("read", "partly_read"):
        state = reading["state"]
    else:
        state = "indexed"
    label = _STATE_LABELS[state]
    if state in ("no_text", "partial") and not ocr.available():
        label += " " + ocr.status()["reason"]
    return {
        "state": state,
        "label": meta.get("parse_error") if state == "failed" and meta.get("parse_error") else label,
        "pages": pages,
        "pages_without_text": without,
        "truncated": bool(meta.get("extraction_truncated")),
        # Whether its words can be found, and whether its meaning can.
        "searchable": status == "completed",
        "semantic": bool(proc.get("embedded")),
        "reading": {
            "state": reading.get("state") or ("not_started" if status == "completed" else "not_applicable"),
            "pages_read": reading.get("pages_read"),
            "complete": reading.get("complete"),
            "recorded": int(reading.get("recorded") or 0) + int((proc.get("scan") or {}).get("recorded") or 0),
            "proposed": int(reading.get("proposed") or 0) + int((proc.get("scan") or {}).get("proposed") or 0),
            "reason": reading.get("reason"),
        },
    }


def _shaped(row: dict[str, Any]) -> dict[str, Any]:
    """A document row as the API returns it: with its state and its details."""
    out = dict(row)
    meta = out.get("metadata") or {}
    out["processing"] = processing_view(out)
    out["details"] = {k: meta.get("details", {}).get(k) for k in DETAIL_FIELDS}
    out["supersedes"] = meta.get("supersedes")
    out["superseded_by"] = meta.get("superseded_by")
    return out


def _set_processing(cur, document_id: int, patch: dict[str, Any]) -> None:
    """Merge into `metadata.processing`, on the caller's cursor."""
    cur.execute(
        "UPDATE workspace_documents SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{processing}', "
        "COALESCE(metadata -> 'processing', '{}'::jsonb) || %s::jsonb), updated_at = NOW() WHERE id = %s",
        [as_jsonb(patch), document_id])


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
                      feature: str = "documents", classification: str | None = None,
                      duplicates: str = "keep", supersedes: str | None = None,
                      origin: str | None = None) -> dict[str, Any]:
    """Store the file and its document row now; extract in the background.

    Storing is fast and synchronous, so the caller gets the document back at
    once. Text extraction, chunking and the timeline/issue candidates are the
    `documents.ingest` workflow — HEAVY work that used to hold the upload request
    open. The response carries `workflow_id` / `job_id` to follow; the document's
    `extraction_status` is `pending` until the workflow finishes it.

    `duplicate_of` lists documents already in the same matter with exactly
    these bytes. With `duplicates="refuse"` such an upload is not stored at all
    (`DuplicateDocument`); by default it is, and says so.
    """
    from Backend.orchestration import request_manager as rm

    stored, same = await _store_upload(file, matter_uid, feature=feature, classification=classification,
                                       duplicates=duplicates, supersedes=supersedes, origin=origin)
    if not rm.enforced():
        done = _legacy_ingest(stored)
        done["duplicate_of"] = same
        return done
    handle = rm.submit("documents.ingest", {"document_uid": stored["document_uid"]}, idempotency_key=idempotency_key)
    result = to_jsonable(_shaped(stored))
    result["duplicate_of"] = same
    result["workflow_id"] = str(handle.workflow["workflow_uid"])
    result["job_id"] = handle.job_uid
    result["links"] = handle.accepted()["links"]
    return result


def _same_file(digest: str, matter_id: int | None, organization_id: int) -> list[dict[str, Any]]:
    """Documents the caller can see, in the same place, with exactly these bytes."""
    from Backend.retention.service import listed

    where, params = guard.scope("document", "view", "d")
    rows = fetch_all(
        f"""
        SELECT d.document_uid::text AS document_uid, d.title, d.created_at
        FROM workspace_documents d
        WHERE {where} AND d.organization_id = %s AND d.storage_hash = %s AND d.is_deleted = false
              AND {listed('d')} AND d.matter_id IS NOT DISTINCT FROM %s
        ORDER BY d.created_at
        """,
        [*params, organization_id, digest, matter_id],
    )
    return rows_to_jsonable(rows)


async def _store_upload(file: UploadFile, matter_uid: str | None, *, feature: str = "documents",
                        classification: str | None = None, duplicates: str = "keep",
                        supersedes: str | None = None,
                        origin: str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    s = get_settings()
    ctx = get_current_context()
    if feature not in DOCUMENT_FEATURES:
        raise ValueError("Unknown document kind.")
    if origin is not None and (origin not in ORIGINS or matter_uid):
        # Study material is a person's own, outside every matter. A file in a
        # matter is that matter's, and is never also this.
        raise ValueError("Study material is not stored in a matter.")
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
    if duplicates not in ("keep", "refuse"):
        raise ValueError("'duplicates' is 'keep' or 'refuse'.")
    same = _same_file(digest, matter_id, int(ctx["organization_id"]))
    if same and duplicates == "refuse":
        # Before anything is written: a refused upload leaves no file behind.
        raise DuplicateDocument(same)
    dest_dir = s.storage_path / "uploads" / str(ctx["organization_id"])
    dest_dir.mkdir(parents=True, exist_ok=True)
    # An internal key: the client's filename can carry a party's name, and has
    # no business in a path on disk. It is kept in the row, for display only.
    # Unique per upload, so removing one document never removes another's file.
    path = dest_dir / f"{digest[:32]}-{secrets.token_hex(4)}{detected.extension}"
    path.write_bytes(content)
    declared = (file.content_type or "").split(";")[0].strip().lower()
    upload_meta: dict[str, Any] = {"detected_kind": detected.kind}
    if declared and declared != detected.mime:
        upload_meta["declared_mime"] = declared[:120]
    if supersedes:
        upload_meta["supersedes"] = supersedes
    if origin:
        upload_meta["origin"] = origin

    from Backend.authz import audit as authz_audit

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO workspace_documents(organization_id, matter_id, uploaded_by_user_id, document_type, title, file_name, mime_type, file_size_bytes, storage_path, storage_hash, extracted_text, extraction_status, metadata, feature, classification)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '', 'pending', %s, %s, %s)
            RETURNING id, document_uid::text, organization_id, matter_id, uploaded_by_user_id, document_type, title, file_name, mime_type, file_size_bytes, extraction_status, feature, classification, metadata, created_at, updated_at
            """,
            [ctx["organization_id"], matter_id, ctx["user_id"], classify_document(safe_name, ""), safe_name, safe_name,
             detected.mime, len(content), str(path), digest, as_jsonb(upload_meta), feature, classification],
        )
        row = dict(cur.fetchone())
        # In the same transaction as the row: an upload is part of its matter's
        # history from the moment it exists. The name is not recorded here; it
        # is on the document, and goes when the document does.
        authz_audit.change(cur, p, "DOCUMENT_UPLOADED", organization_id=int(ctx["organization_id"]),
                           resource_type="document", resource_id=row["document_uid"], action="document.upload",
                           matter_id=matter_id, feature=feature,
                           metadata={"bytes": len(content), "kind": detected.kind, "duplicate": bool(same),
                                     "replaces": bool(supersedes)})
    return row, same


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
    from Backend.documents import ocr

    truncated = False
    mime = doc.get("mime_type") or ""
    # A picture of a page is read only where an OCR engine is installed.
    if mime not in _EXTRACTABLE and not (mime in _IMAGE_KINDS and ocr.available()):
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

    from Backend.documents.chunker import ocr_pages, page_stats

    existing = doc.get("metadata") or {}
    # A type a lawyer set stands. The classifier only ever fills in a guess.
    by_lawyer = bool((existing.get("details") or {}).get("type_set_by"))
    doc_type = doc["document_type"] if by_lawyer else classify_document(doc["file_name"], text)
    paged = mime == "application/pdf" or mime in _IMAGE_KINDS
    chunks = chunk_text(text, paged=paged)
    pages, without_text = page_stats(text) if paged else (0, [])
    by_ocr = ocr_pages(text) if paged else []
    if paged and pages and len(without_text) == pages:
        # Every page is a picture of a page. There is no text to keep, and
        # "completed" would claim the document had been read.
        status = "empty" if status == "completed" else status
    if by_ocr:
        how = "done" if not without_text else "partial"
    elif without_text or (mime in _IMAGE_KINDS and not text):
        # Never "done" unless an engine actually produced text.
        how = "found_nothing" if ocr.available() else "not_available"
    else:
        how = "not_needed"
    processing = {
        **(existing.get("processing") or {}),
        "pages": pages or None,
        "pages_without_text": without_text[:200],
        "pages_without_text_count": len(without_text),
        "ocr": how,
        "ocr_pages": by_ocr[:200],
        "chunks": len(chunks),
        "embedded": 0,
        "extracted_at": _now(),
    }
    processing.pop("reading", None)          # the text changed: what was read of the old text no longer applies
    processing.pop("scan", None)
    if before_commit is not None:
        before_commit()
    metadata = {**existing, "processing": processing}
    metadata.pop("parse_error", None)
    metadata.pop("extraction_truncated", None)
    if parse_error:
        metadata["parse_error"] = parse_error
    if truncated:
        metadata["extraction_truncated"] = True
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE workspace_documents SET extracted_text = %s, extraction_status = %s, document_type = %s,
                   metadata = %s, updated_at = NOW()
            WHERE id = %s
            """,
            [text, status, doc_type, as_jsonb(metadata), doc["id"]],
        )
        for c in chunks:
            cur.execute(
                """
                INSERT INTO workspace_document_chunks(document_id, organization_id, matter_id, chunk_index, page_number, chunk_text, chunk_type, token_count, word_count, metadata)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(document_id, chunk_index) DO UPDATE
                SET chunk_text = EXCLUDED.chunk_text,
                    page_number = EXCLUDED.page_number,
                    chunk_type = EXCLUDED.chunk_type,
                    token_count = EXCLUDED.token_count,
                    word_count = EXCLUDED.word_count,
                    embedding_json = NULL,
                    embedding_model = NULL,
                    metadata = EXCLUDED.metadata
                """,
                [doc["id"], doc["organization_id"], doc["matter_id"], c["chunk_index"], c["page_number"],
                 c["chunk_text"], c["chunk_type"], c["token_count"], c["word_count"], as_jsonb({})],
            )
        # Read again with fewer passages than before: the old tail must not
        # stay behind as text of a document that no longer says it.
        cur.execute("DELETE FROM workspace_document_chunks WHERE document_id = %s AND chunk_index >= %s",
                    [doc["id"], len(chunks)])
    return {"extraction_status": status, "document_type": doc_type, "chunks_created": len(chunks),
            "text_length": len(text), "parse_error": parse_error, "pages": pages or None,
            "pages_without_text": len(without_text)}


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def embed_document(document_uid: str) -> dict[str, Any]:
    """Index a document's passages by meaning, on this machine.

    The embedding model is local (`retrieval/embedder.py`): the text is turned
    into numbers here and nowhere else. The numbers live on the passage rows,
    are read only through a matter scope, and go when the passages go. Where
    embeddings are switched off (`ENABLE_EMBEDDINGS`) or the model cannot be
    loaded, the document is still searchable by its words, and says which.
    """
    doc = _document_row(document_uid)
    if not doc or doc["is_deleted"]:
        raise LookupError(f"Document {document_uid} no longer exists")
    rows = fetch_all("SELECT id, chunk_text FROM workspace_document_chunks WHERE document_id = %s ORDER BY chunk_index",
                     [doc["id"]])
    reason = None
    vectors = None
    windows: list[int] = []
    if not rows:
        reason = "no_text"
    elif not get_settings().enable_embeddings:
        reason = "switched_off"
    else:
        from Backend.retrieval.embedder import embed_texts_windowed

        done = embed_texts_windowed([r["chunk_text"] for r in rows])
        if done is None:
            reason = "model_unavailable"
        else:
            vectors, windows = done
    model = get_settings().embedding_model if vectors else None
    # How many windows each passage had to be read in. A passage longer than the
    # model's window is read in several and pooled, rather than cut off at the
    # window and the rest silently dropped -- see `retrieval/embedder.py`. The
    # count is stored so a passage indexed whole can be told from one indexed
    # before that was true, which no reader could otherwise see.
    widest = max(windows) if vectors and windows else 1
    pooled = sum(1 for n in (windows if vectors else []) if n > 1)
    with db_cursor(commit=True) as cur:
        for row, vector in zip(rows, vectors or []):
            cur.execute("UPDATE workspace_document_chunks SET embedding_json = %s, embedding_model = %s WHERE id = %s",
                        [as_jsonb(vector), model, row["id"]])
        _set_processing(cur, int(doc["id"]), {"embedded": len(vectors or []), "embedding_model": model,
                                              "embedding_skipped": reason, "indexed_at": _now(),
                                              "embedding_pooled": pooled, "embedding_widest": widest})
    return {"embedded": len(vectors or []), "skipped": reason, "pooled": pooled, "widest": widest}


def indexed_passages(*, matter_uid: str | None = None) -> list[dict[str, Any]]:
    """Every passage of a matter's documents that carries a vector.

    For maintenance that has to re-index them — `scripts/embedding_rewindow.py`
    rewrites the vectors of passages embedded before a long one was read in
    windows rather than truncated at the model's window.

    ⛔ **It lives here because chunks are read in three places and this is one of
    them.** `authz_leakage_check` holds `workspace_document_chunks` to
    `documents/service.py`, `admin/service.py` and `casespace/scope.py`, which is
    tighter than the rule on documents generally and deliberately so: a chunk is
    the document's text. A maintenance script does not need to know the table's
    shape, and adding it to that set to save a function would have widened the
    narrowest rule in the file.

    ⚠️ **No principal is checked, and no caller may serve this to a reader.** It
    is the same standing as `scripts/authz_backfill.py`: a hand-run maintenance
    read over every organization at once. `casespace/scope.py` is the door a
    *reader's* passages come through.
    """
    where = "c.embedding_json IS NOT NULL AND d.is_deleted = false"
    params: list[Any] = []
    if matter_uid:
        where += " AND m.matter_uid::text = %s"
        params.append(matter_uid)
    return [dict(r) for r in fetch_all(
        "SELECT c.id, c.chunk_text, c.embedding_model, c.token_count, d.document_uid::text AS document_uid "
        "FROM workspace_document_chunks c "
        "JOIN workspace_documents d ON d.id = c.document_id "
        "LEFT JOIN workspace_matters m ON m.id = c.matter_id "
        f"WHERE {where} ORDER BY c.id", params)]


def indexed_passage_models() -> list[dict[str, Any]]:
    """How many indexed passages stand under each embedding model name."""
    return [dict(r) for r in fetch_all(
        "SELECT embedding_model, count(*) AS n FROM workspace_document_chunks "
        "WHERE embedding_model IS NOT NULL AND embedding_json IS NOT NULL "
        "GROUP BY embedding_model ORDER BY 1")]


def store_passage_vectors(pairs: Sequence[tuple[int, list[float]]], model: str) -> int:
    """Write recomputed vectors onto passages, and change nothing else.

    `embedding_json` and `embedding_model` only — no passage text, no
    `chunk_index`, no page number. A fact or a record that cites a passage goes
    on citing the same one.
    """
    with db_cursor(commit=True) as cur:
        for chunk_id, vector in pairs:
            cur.execute("UPDATE workspace_document_chunks SET embedding_json = %s, embedding_model = %s "
                        "WHERE id = %s", [as_jsonb(vector), model, int(chunk_id)])
    return len(pairs)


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
    # Merged, not replaced: other steps of the same upload write their own keys
    # (`processing`) and must not be undone by a copy read a moment earlier.
    execute("UPDATE workspace_documents SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb, "
            "updated_at = NOW() WHERE id = %s", [as_jsonb({"document_intelligence": intelligence}), doc["id"]])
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


# ---------------------------------------------------------------------------
# Being read into a matter (casespace/reading.py)
# ---------------------------------------------------------------------------

def matter_of(document_uid: str) -> dict[str, Any] | None:
    """The matter a document is in, and the hash of its current bytes. None for
    a document in no matter, which nothing reads into anything."""
    row = fetch_one(
        "SELECT d.id, d.storage_hash, d.extraction_status, m.matter_uid::text AS matter_uid "
        "FROM workspace_documents d JOIN workspace_matters m ON m.id = d.matter_id "
        "WHERE d.document_uid::text = %s AND d.is_deleted = false", [document_uid])
    return dict(row) if row else None


def reading_progress(document_uid: str) -> dict[str, Any]:
    row = fetch_one("SELECT metadata -> 'processing' -> 'reading' AS reading FROM workspace_documents "
                    "WHERE document_uid::text = %s", [document_uid])
    return dict((row or {}).get("reading") or {})


def record_reading(document_uid: str, state: dict[str, Any], *, finished: bool = False, key: str = "reading") -> None:
    """Write down how far the reading of a document has got, on the document."""
    patch = {**state, "updated_at": _now(), **({"finished_at": _now()} if finished else {})}
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE workspace_documents SET metadata = jsonb_set(jsonb_set(COALESCE(metadata, '{}'::jsonb), "
            "'{processing}', COALESCE(metadata -> 'processing', '{}'::jsonb)), ARRAY['processing', %s], "
            "COALESCE(metadata -> 'processing' -> %s, '{}'::jsonb) || %s::jsonb), updated_at = NOW() "
            "WHERE document_uid::text = %s", [key, key, as_jsonb(patch), document_uid])


def reading_finished(document_uid: str, result: dict[str, Any]) -> None:
    """Say, once, what reading a document produced: in the matter's history and
    to the person who uploaded it. Counts only; the values are in the matter."""
    from Backend.authz import audit as authz_audit

    row = fetch_one("SELECT d.id, d.organization_id, d.matter_id, d.uploaded_by_user_id, d.title, d.file_name, "
                    "d.feature, m.matter_uid::text AS matter_uid FROM workspace_documents d "
                    "LEFT JOIN workspace_matters m ON m.id = d.matter_id WHERE d.document_uid::text = %s",
                    [document_uid])
    if not row:
        return
    with db_cursor(commit=True) as cur:
        authz_audit.change(cur, None, "DOCUMENT_READ", organization_id=int(row["organization_id"]),
                           resource_type="document", resource_id=document_uid, action="document.read",
                           matter_id=row.get("matter_id"), feature=row.get("feature") or "documents",
                           metadata={"recorded": result.get("recorded", 0), "proposed": result.get("proposed", 0),
                                     "dropped": sum((result.get("dropped") or {}).values()),
                                     "complete": bool(result.get("complete")), "version": result.get("version")})
    recorded, proposed = int(result.get("recorded") or 0), int(result.get("proposed") or 0)
    if not (recorded or proposed) or row.get("uploaded_by_user_id") is None:
        return                                   # nothing to tell anyone
    from Backend.notifications.service import notify

    parts = []
    if recorded:
        parts.append(f"{recorded} {'detail' if recorded == 1 else 'details'} recorded")
    if proposed:
        parts.append(f"{proposed} for your review")
    notify("document", "Madhav read a document",
           body=f"{row.get('file_name') or row.get('title') or 'A document'}: " + ", ".join(parts) + ".",
           href="/workspace/cases/" + str(row.get("matter_uid") or ""),
           entity_type="workspace_document", entity_uid=document_uid,
           organization_id=int(row["organization_id"]), user_id=int(row["uploaded_by_user_id"]),
           # "Upload processed" already exists for this document; this is a
           # second, different thing to say about it, once per reading.
           dedupe=False)


def _document_filters(matter_uid: str | None, feature: str | None = None) -> tuple[str, list[Any]]:
    """The WHERE shared by the list and the count, so the two cannot disagree —
    and both only ever over the documents the caller may read."""
    from Backend.retention.service import listed

    where, scope_params = guard.scope("document", "view", "d")
    params: list[Any] = list(scope_params)
    # Something a person attached to a study question is theirs to study from.
    # It is not one of the workspace's documents and is not listed among them.
    where += f" AND d.is_deleted = false AND {listed('d')} AND COALESCE(d.metadata->>'origin', '') <> 'study'"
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


def list_page(matter_uid: str | None = None, limit: int = 50, offset: int = 0, feature: str | None = None, *,
              document_type: str | None = None, q: str | None = None, archived: str = "include",
              sort: str = "uploaded", order: str = "desc") -> dict[str, Any]:
    """A page of documents the caller may read, and how many match in all.

    A large case file is hundreds of documents: the list is paged, filtered and
    ordered on the server, and each row says what state the document is in
    (`processing`). `q` matches the title and the file name, not the contents;
    searching inside a matter's documents is the case-scoped search.
    """
    where, params = _document_filters(matter_uid, feature)
    if document_type:
        where += " AND d.document_type = %s"
        params.append(document_type)
    if q and q.strip():
        where += " AND (d.title ILIKE %s OR d.file_name ILIKE %s)"
        like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        params.extend([like, like])
    if archived == "exclude":
        where += " AND d.retention_state <> 'archived'"
    elif archived == "only":
        where += " AND d.retention_state = 'archived'"
    elif archived != "include":
        raise ValueError("'archived' is 'include', 'exclude' or 'only'.")
    if sort not in SORTS or order not in ("asc", "desc"):
        raise ValueError("Unknown sort.")
    total = fetch_one(f"SELECT count(*) AS n FROM workspace_documents d "
                      f"LEFT JOIN workspace_matters m ON m.id = d.matter_id WHERE {where}", params)
    rows = fetch_all(
        f"""
        SELECT d.id, d.document_uid::text, d.document_type, d.title, d.file_name, d.mime_type, d.file_size_bytes, d.extraction_status, d.feature, d.classification, d.retention_state, d.metadata, d.created_at, d.updated_at,
               m.matter_uid::text, u.full_name AS uploaded_by
        FROM workspace_documents d
        LEFT JOIN workspace_matters m ON m.id = d.matter_id
        LEFT JOIN app_users u ON u.id = d.uploaded_by_user_id
        WHERE {where}
        ORDER BY {SORTS[sort]} {order.upper()}, d.id DESC
        LIMIT %s OFFSET %s
        """,
        [*params, limit, offset],
    )
    count = int((total or {}).get("n") or 0)
    return {"results": [_shaped(r) for r in rows_to_jsonable(rows)], "total": count,
            "has_more": offset + len(rows) < count}


def get_document(document_uid: str, include_text: bool = False, verb: str = "view") -> dict[str, Any] | None:
    """The document, if the caller may `verb` it. Where the file is stored is
    never part of the answer."""
    guard.document_or_404(document_uid, verb)
    ctx = get_current_context()
    cols = "d.extracted_text," if include_text else ""
    row = fetch_one(
        f"""
        SELECT d.id, d.document_uid::text, d.document_type, d.title, d.file_name, d.mime_type, d.file_size_bytes,
               {cols} d.extraction_status, d.feature, d.classification, d.retention_state, d.metadata,
               d.created_at, d.updated_at, m.matter_uid::text, u.full_name AS uploaded_by
        FROM workspace_documents d
        LEFT JOIN workspace_matters m ON m.id = d.matter_id
        LEFT JOIN app_users u ON u.id = d.uploaded_by_user_id
        WHERE d.document_uid::text = %s AND d.organization_id = %s AND d.is_deleted = false
        """,
        [document_uid, ctx["organization_id"]],
    )
    return _shaped(to_jsonable(row)) if row else None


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


def _clean_details(details: dict[str, Any]) -> dict[str, Any]:
    """The details a lawyer records about a document, checked. An empty string
    clears a detail; a key that is not a detail is refused."""
    from Backend.casespace.fields import parse_date

    unknown = sorted(set(details) - set(DETAIL_FIELDS))
    if unknown:
        raise ValueError(f"'{unknown[0]}' is not a detail of a document.")
    out: dict[str, Any] = {}
    for key, value in details.items():
        if value is None:
            continue
        if key == "tags":
            if not isinstance(value, list) or len(value) > 30:
                raise ValueError("Tags are a list of at most 30.")
            tags = list(dict.fromkeys(" ".join(str(t).split())[:60] for t in value if str(t).strip()))
            out[key] = tags
            continue
        text = " ".join(str(value).split())
        if key == "document_date" and text:
            # Kept as written, with the date it was understood as beside it.
            out["document_date_iso"] = parse_date(text)
        if len(text) > (2000 if key == "description" else 300):
            raise ValueError(f"That {key.replace('_', ' ')} is too long.")
        out[key] = text or None
    return out


def update_document(document_uid: str, *, classification: str | None = None, feature: str | None = None,
                    title: str | None = None, document_type: str | None = None,
                    details: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Rename or describe (edit), move between documents/evidence/strategy
    (classify — it changes who can read it) or reclassify (classify).

    `document_type` and `details` (its date, source, author, description and
    tags) are what a lawyer knows about the document that the file does not
    say. A type set here is kept: reading the document again never replaces it.
    """
    from Backend.authz import audit as authz_audit
    from Backend.authz.principal import bump_versions

    target = res.document(document_uid)
    if document_type is not None and document_type not in DOCUMENT_TYPES:
        raise ValueError("Unknown document type.")
    cleaned = _clean_details(details) if details else {}
    if title is not None and not title.strip():
        raise ValueError("A document needs a name.")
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
    if title is not None or document_type is not None or cleaned:
        guard.require("document.edit", target)
    sets, params = [], []
    for column, value in (("classification", classification), ("feature", feature), ("title", title),
                          ("document_type", document_type)):
        if value is not None:
            sets.append(f"{column} = %s")
            params.append(value.strip() if column == "title" else value)
    if document_type is not None:
        cleaned["type_set_by"] = guard.principal().user_id
    if cleaned:
        sets.append("metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{details}', "
                    "COALESCE(metadata -> 'details', '{}'::jsonb) || %s::jsonb)")
        params.append(as_jsonb(cleaned))
    if sets:
        with db_cursor(commit=True) as cur:
            cur.execute(f"UPDATE workspace_documents SET {', '.join(sets)}, updated_at = NOW() "
                        f"WHERE id = %s AND organization_id = %s", [*params, target.id, target.org_id])
            if classification is not None or feature is not None:
                bump_versions(cur, f"org:{target.org_id}")
            # Which things about it changed. Not what they were changed to.
            changed = [name for name, value in (("classification", classification), ("kind", feature),
                                                ("name", title), ("type", document_type)) if value is not None]
            changed += sorted(k for k in cleaned if k in DETAIL_FIELDS)
            authz_audit.change(cur, guard.principal(), "DOCUMENT_UPDATED", organization_id=target.org_id,
                               resource_type="document", resource_id=target.uid, action="document.update",
                               matter_id=target.matter_id, feature=target.feature, metadata={"changed": changed})
    return get_document(document_uid)


# ---------------------------------------------------------------------------
# Lifecycle: what depends on it, delete, archive, replace, read again
# ---------------------------------------------------------------------------

def dependents(document_uid: str) -> dict[str, Any]:
    """What rests on this document, for the person about to delete it.

    Deleting a document removes its words everywhere, so the things that quote
    it change: values read from it lose their passage, and the ones nobody
    confirmed leave the matter. This says how many, before it happens.
    """
    target = guard.document_or_404(document_uid)
    out = {"document_uid": target.uid, "values_confirmed": 0, "values_unconfirmed": 0, "proposals_pending": 0,
           "shares": 0, "may_delete": guard.check("document.delete", target).allowed,
           "legal_hold": bool((target.state or {}).get("legal_hold"))}
    from Backend.casespace import retention as casespace_retention

    out.update(casespace_retention.document_dependents(int(target.id)))
    shares = fetch_one("SELECT count(*) AS n FROM resource_shares WHERE resource_type = 'document' "
                       "AND resource_id = %s AND status = 'active'", [target.id]) or {}
    out["shares"] = int(shares.get("n") or 0)
    parts = []
    if out["values_unconfirmed"]:
        n = out["values_unconfirmed"]
        parts.append(f"{n} {'detail' if n == 1 else 'details'} read from it and not yet confirmed will leave the matter")
    if out["values_confirmed"]:
        n = out["values_confirmed"]
        parts.append(f"{n} confirmed {'detail' if n == 1 else 'details'} will stay, without the passage "
                     f"{'it was' if n == 1 else 'they were'} read from")
    if out["proposals_pending"]:
        n = out["proposals_pending"]
        parts.append(f"{n} {'suggestion' if n == 1 else 'suggestions'} waiting for review will be removed")
    if out["shares"]:
        n = out["shares"]
        parts.append(f"{n} shared {'link' if n == 1 else 'links'} will stop working")
    out["message"] = ("Deleting this document removes it from the matter"
                      + (": " + "; ".join(parts) + "." if parts else ". Nothing else in the matter rests on it.")
                      + " It can be restored until it is permanently removed.")
    return out


def delete_document(document_uid: str, *, reason: str = "") -> dict[str, Any]:
    """Schedule a document for deletion, like a matter or a draft: hidden at
    once, restorable through the grace period, then removed with everything
    derived from it. A legal hold refuses it."""
    from Backend.retention import deletion

    guard.document_or_404(document_uid)
    return deletion.request(guard.principal(), "document", document_uid, reason=reason)


def set_archived(document_uid: str, archived: bool) -> dict[str, Any] | None:
    """Put a document aside without deleting it, or bring it back. An archived
    document stays readable and stays the source of what was read from it; it
    is simply no longer among the working papers."""
    from Backend.retention import service as retention

    guard.document_or_404(document_uid)
    retention.schedule(guard.principal(), "document", document_uid, state="archived" if archived else "active",
                       reason="archived from the matter" if archived else "restored to the matter")
    return get_document(document_uid)


async def replace_document(document_uid: str, file: UploadFile, *, idempotency_key: str | None = None
                           ) -> dict[str, Any]:
    """A new version of a document.

    An uploaded file is never changed in place: what was read from it was read
    from those bytes. Replacing it stores the new file as a new document that
    says which one it supersedes, and puts the old one aside (archived, still
    readable, still the source of what it was the source of). Reading the new
    one may then propose updates, which a lawyer reviews like any other.
    """
    old = guard.document_or_404(document_uid, "edit")
    matter = res.matter(id=old.matter_id) if old.matter_id else None
    row = fetch_one("SELECT title, document_type, classification, feature, metadata FROM workspace_documents "
                    "WHERE id = %s", [old.id]) or {}
    new = await save_upload(file, matter.uid if matter else None, idempotency_key=idempotency_key,
                            feature=row.get("feature") or "documents", classification=row.get("classification"),
                            supersedes=old.uid)
    details = (row.get("metadata") or {}).get("details") or {}
    with db_cursor(commit=True) as cur:
        # The new version starts with what the lawyer had said about the old one.
        cur.execute("UPDATE workspace_documents SET title = %s, document_type = %s, metadata = jsonb_set("
                    "COALESCE(metadata, '{}'::jsonb), '{details}', %s::jsonb) WHERE document_uid::text = %s",
                    [row.get("title"), row.get("document_type"), as_jsonb(details), new["document_uid"]])
        cur.execute("UPDATE workspace_documents SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb "
                    "WHERE id = %s", [as_jsonb({"superseded_by": new["document_uid"]}), old.id])
    try:
        set_archived(old.uid, True)
    except Exception as exc:                     # the new version is stored either way
        log.info("document %s was replaced but could not be archived: %s", old.uid, type(exc).__name__)
    return {**(get_document(new["document_uid"]) or {}), "workflow_id": new.get("workflow_id"),
            "job_id": new.get("job_id"), "duplicate_of": new.get("duplicate_of", [])}


def versions(document_uid: str) -> list[dict[str, Any]]:
    """This document and the ones it replaced or was replaced by, oldest first,
    as far as the caller may read them."""
    guard.document_or_404(document_uid)
    where, params = guard.scope("document", "view", "d")
    seen: dict[str, dict[str, Any]] = {}
    frontier = [document_uid]
    while frontier and len(seen) < 50:
        rows = fetch_all(
            f"""
            SELECT d.document_uid::text AS document_uid, d.title, d.file_name, d.file_size_bytes, d.retention_state,
                   d.created_at, d.metadata ->> 'supersedes' AS supersedes,
                   d.metadata ->> 'superseded_by' AS superseded_by, u.full_name AS uploaded_by
            FROM workspace_documents d LEFT JOIN app_users u ON u.id = d.uploaded_by_user_id
            WHERE {where} AND d.is_deleted = false AND d.document_uid::text = ANY(%s)
            """,
            [*params, frontier])
        frontier = []
        for row in rows:
            if row["document_uid"] in seen:
                continue
            seen[row["document_uid"]] = row
            frontier += [u for u in (row.get("supersedes"), row.get("superseded_by")) if u and u not in seen]
    ordered = sorted(seen.values(), key=lambda r: r["created_at"])
    return rows_to_jsonable([{**r, "current": not r.get("superseded_by")} for r in ordered])


def reprocess(document_uid: str) -> dict[str, Any]:
    """Read a document again from its stored file: after a failure, or after an
    OCR engine was installed. Nothing already recorded from it is removed; what
    the new reading finds is weighed against it like any other source."""
    from Backend.orchestration import request_manager as rm

    target = guard.document_or_404(document_uid, "edit")
    row = fetch_one("SELECT storage_path FROM workspace_documents WHERE id = %s", [target.id]) or {}
    if stored_file_path(row.get("storage_path")) is None:
        raise DocumentError("no_file", "The stored file for this document is no longer available.")
    execute("UPDATE workspace_documents SET extraction_status = 'pending', updated_at = NOW() WHERE id = %s",
            [target.id])
    handle = rm.submit("documents.ingest", {"document_uid": target.uid, "again": _now()})
    out = get_document(document_uid) or {}
    out["workflow_id"] = str(handle.workflow["workflow_uid"])
    out["job_id"] = handle.job_uid
    return out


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


#: Where an upload came from, when it is not one of the workspace's documents.
ORIGINS: tuple[str, ...] = ("study",)
#: How much of a file reaches a study question. More than this is narrowed by the caller.
STUDY_MATERIAL_CHUNKS = 400


def study_material(document_uid: str) -> dict[str, Any] | None:
    """The text of a file a person attached to a study question, page by page.

    The one way a document's text leaves this service for Study Mode, and it
    answers for three kinds of document only by returning None: one that is in
    a matter, one that was not uploaded as study material, and one that is
    somebody else's. A matter's document can therefore never be study
    material, whoever asks and however it is named. `passages` is empty, with
    a `reason`, while the file is still being read or when no text could be
    read from it.
    """
    from Backend.retention.service import listed

    try:
        guard.document_or_404(document_uid)
    except guard.AccessDenied:
        return None
    ctx = get_current_context()
    doc = fetch_one(
        f"SELECT d.id, d.document_uid::text AS document_uid, d.title, d.mime_type, d.extraction_status, d.metadata, "
        f"d.created_at FROM workspace_documents d WHERE d.document_uid::text = %s AND d.organization_id = %s "
        f"AND d.is_deleted = false AND {listed('d')} AND d.matter_id IS NULL AND d.uploaded_by_user_id = %s "
        f"AND d.metadata->>'origin' = 'study'",
        [str(document_uid), ctx["organization_id"], ctx["user_id"]])
    if not doc:
        return None
    view = processing_view(doc)
    out = {"document_uid": doc["document_uid"], "title": doc["title"], "state": view["state"], "label": view["label"],
           "pages": view["pages"], "complete": view["state"] != "partial" and not view["truncated"],
           "created_at": to_jsonable(doc["created_at"]), "passages": [], "reason": None}
    if view["state"] == "processing":
        return {**out, "reason": "That file is still being read. Try again in a moment."}
    rows = fetch_all(
        "SELECT chunk_index, page_number, chunk_text FROM workspace_document_chunks WHERE document_id = %s "
        "AND organization_id = %s ORDER BY chunk_index LIMIT %s",
        [doc["id"], ctx["organization_id"], STUDY_MATERIAL_CHUNKS])
    out["passages"] = [{"text": r["chunk_text"], "page_number": r.get("page_number")} for r in rows if r.get("chunk_text")]
    if not out["passages"]:
        out["reason"] = view["label"]
    return out


def study_materials(limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """The study files the caller may see: their own, newest first.

    A study file is private to whoever attached it, so for almost everyone
    this is a list of their own. Where the organization's policy makes study
    files reviewable, it also holds the files of others that the caller's role
    or grants let them view, each marked `mine: false` and naming who attached
    it. Which is which is decided by `guard.scope`, as for every list here.
    """
    from Backend.retention.service import listed

    where, params = guard.scope("document", "view", "d")
    me = get_current_context()["user_id"]
    base = (f"FROM workspace_documents d LEFT JOIN app_users u ON u.id = d.uploaded_by_user_id "
            f"WHERE {where} AND d.matter_id IS NULL AND d.metadata->>'origin' = 'study' AND {listed('d')}")
    total = fetch_one(f"SELECT count(*) AS n {base}", params) or {}
    rows = fetch_all(
        f"SELECT d.document_uid::text AS document_uid, d.title, d.mime_type, d.extraction_status, d.metadata, "
        f"d.created_at, d.uploaded_by_user_id, u.full_name AS uploaded_by {base} "
        f"ORDER BY d.created_at DESC, d.id DESC LIMIT %s OFFSET %s", [*params, limit, offset])
    out = []
    for row in rows:
        view = processing_view(row)
        mine = row.get("uploaded_by_user_id") == me
        out.append({"document_uid": row["document_uid"], "title": row["title"], "state": view["state"],
                    "label": view["label"], "pages": view["pages"], "created_at": to_jsonable(row["created_at"]),
                    "mine": mine, "uploaded_by": None if mine else row.get("uploaded_by")})
    n = int(total.get("n") or 0)
    return {"results": out, "total": n, "has_more": offset + len(out) < n}


def study_files_of(user_id: int, *, except_organization: int | None = None) -> list[dict[str, Any]]:
    """Every study file one person attached, in every workspace but one: id, uid and organization.

    For the account-deletion walk only, which runs as nobody (the account is
    going), so there is no caller to authorize. It returns no name and no
    content: enough to schedule each for removal and nothing more. The files
    of a Personal workspace go with that workspace, which is why it is left out.
    """
    return fetch_all(
        "SELECT id, document_uid::text AS uid, organization_id FROM workspace_documents "
        "WHERE uploaded_by_user_id = %s AND matter_id IS NULL AND metadata->>'origin' = 'study' "
        "AND organization_id IS DISTINCT FROM %s AND retention_state <> 'deleted' ORDER BY id",
        [user_id, except_organization])


def purge_derived(document_id: int) -> dict[str, Any]:
    """Remove what was computed from a document and kept beside it.

    The timeline and issue candidates in its metadata are sentences lifted
    from the text, so they are the text. Called by the deletion walk
    (`retention/deletion.py`) after the payload itself has gone.
    """
    # What it was attached as is not content, and is what keeps the emptied row
    # of a study file private to its uploader: it stays.
    execute("UPDATE workspace_documents SET metadata = CASE WHEN metadata->>'origin' = ANY(%s) "
            "THEN jsonb_build_object('origin', metadata->>'origin') ELSE '{}'::jsonb END WHERE id = %s",
            [list(ORIGINS), document_id])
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
