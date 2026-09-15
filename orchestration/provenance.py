"""§27 — AI provenance: every AI result can say what it was derived from.

A row in `ai_provenance` per AI result — a research analysis, a RAG answer, a
generated or refined draft version, a review — linking the result to its job
and recording the model, the version snapshot, the source documents, chunks and
paragraphs, the retrieval method, the citations, the validation status and the
degradation level. Written in the same transaction that finishes the job, so a
result never exists without its provenance.

Executors supply what only they know (which passages they actually used) through
`ExecutorResult.provenance`; everything else comes from the job context.
"""
from __future__ import annotations

from typing import Any

from Backend.db import as_jsonb, fetch_all, to_jsonable


def _strings(values: Any) -> list[str]:
    return [str(v) for v in (values or []) if v not in (None, "")]


def record(cur, ctx, result) -> int:
    extra: dict[str, Any] = dict(result.provenance or {})
    snapshot = ctx.job.get("version_snapshot") or {}
    ref = result.result_ref or {}
    cur.execute(
        """
        INSERT INTO ai_provenance (job_id, organization_id, operation, result_type, result_id, model, model_version,
                                   prompt_version, pipeline_version, version_snapshot, source_documents,
                                   source_chunks, source_paragraphs, retrieval_method, citations,
                                   validation_status, degradation_level)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        [ctx.job["id"], ctx.tenant.organization_id, ctx.op.name, ref.get("type") or "result",
         None if ref.get("id") is None else str(ref["id"]),
         ctx.model_used or extra.get("model"), extra.get("model_version") or snapshot.get("model_version"),
         extra.get("prompt_version"), snapshot.get("pipeline_version") or ctx.op.pipeline_version,
         as_jsonb(to_jsonable(snapshot)), _strings(extra.get("source_documents")),
         _strings(extra.get("source_chunks")), _strings(extra.get("source_paragraphs")),
         extra.get("retrieval_method") or ctx.op.retrieval_method,
         as_jsonb(to_jsonable(extra.get("citations") or [])),
         result.validation_status, (ctx.degradation or {}).get("level")],
    )
    row = cur.fetchone()
    return int(row["id"] if isinstance(row, dict) else row[0])


def for_result(result_type: str, result_id: str, organization_id: int) -> list[dict[str, Any]]:
    return fetch_all(
        """
        SELECT provenance_uid::text, operation, result_type, result_id, model, model_version, prompt_version,
               pipeline_version, version_snapshot, source_documents, source_chunks, source_paragraphs,
               retrieval_method, citations, validation_status, degradation_level, generated_at
        FROM ai_provenance WHERE result_type = %s AND result_id = %s AND organization_id = %s
        ORDER BY id DESC
        """,
        [result_type, str(result_id), organization_id],
    )
