from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from Backend.config import get_settings
from Backend.db import fetch_all

if TYPE_CHECKING:
    from Backend.embeddings.embedding_generator import EmbeddingGenerator

log = logging.getLogger("madhav.search.semantic")

"""
Semantic retrieval over `legal_semantic_chunks`.

Two bugs lived here and are fixed:

1. The query selected `ch.embedding`, a column that does not exist in this
   database -- the ingestion pipeline wrote the vectors to `embedding_json`
   because pgvector was never installed. Every call therefore raised, and the
   bare `except Exception: return []` swallowed it, so semantic retrieval
   silently returned nothing while appearing to work. The exception is now
   logged, and `Backend/scripts/backfill_chunk_vectors.py` populates the real
   `vector(384)` column the pipeline always intended.

2. There was no `case_uid` filter. Architecture rule 6 makes `case_uid` a hard
   retrieval boundary once a judgment is identified, so passages from an
   unrelated but semantically similar judgment could be returned as evidence
   about the case the user had open. `case_uid` is now an accepted argument.
   Research Mode's own retrieval (`Backend/research/retrieval.py`) always
   passes it; this module keeps the unscoped path for broad corpus search.
"""


def _semantic_enabled() -> bool:
    settings = get_settings()
    return bool(settings.enable_embeddings)


def _get_embedder() -> EmbeddingGenerator:
    # sentence-transformers is optional (requirements-optional.txt).  Import it
    # only when semantic search is explicitly enabled so ordinary search/RAG and
    # their tests do not require a local embedding-model installation.
    from Backend.embeddings.embedding_generator import EmbeddingGenerator

    if not hasattr(_get_embedder, "_generator"):
        _get_embedder._generator = EmbeddingGenerator(
            model_name="sentence-transformers/all-MiniLM-L6-v2",
            normalize_embeddings=True,
            batch_size=16,
            show_progress_bar=False,
            raise_on_empty=False,
        )
    return _get_embedder._generator


def embed_query(text: str) -> str | None:
    """Embed free text into pgvector's literal form, or None if unavailable.

    The stored vectors are all-MiniLM-L6-v2 (384-dim), so the query has to be
    embedded by the same model -- there is no substitute that lands in the same
    space. Returning None rather than raising lets callers fall back to lexical
    ranking instead of failing the request.
    """
    if not _semantic_enabled() or not (text or "").strip():
        return None
    try:
        embedder = _get_embedder()
        return embedder.to_pgvector(embedder.embed_text(text))
    except ImportError:
        log.info(
            "sentence-transformers is not installed; semantic ranking is off. "
            "Install it with: pip install -r Backend/requirements-optional.txt"
        )
        return None
    except Exception as exc:
        log.warning("Query embedding failed: %s", exc)
        return None


def search_semantic_chunks(
    query: str,
    *,
    limit: int = 5,
    case_uid: str | None = None,
) -> list[dict[str, Any]]:
    """Semantic chunk retrieval.

    `case_uid` is the architecture's hard retrieval boundary (rule 6). Pass it
    whenever a specific judgment is under analysis; leave it out only for broad
    corpus-wide search, where identifying the case is the point of the query.
    """
    query_vector = embed_query(query)
    if query_vector is None:
        return []

    scope_sql = "AND ch.case_uid = %s" if case_uid else ""
    params: list[Any] = [query_vector]
    if case_uid:
        params.append(case_uid)
    params.extend([query_vector, max(1, limit)])

    try:
        rows = fetch_all(
            f"""
            SELECT
                ch.case_uid,
                c.case_title,
                ch.id AS chunk_id,
                ch.chunk_uid,
                ch.chunk_text,
                ch.chunk_type,
                ch.page_start,
                ch.page_end,
                ch.paragraph_numbers,
                (1 - (ch.embedding <=> %s::vector))::float AS similarity
            FROM legal_semantic_chunks ch
            LEFT JOIN legal_cases c ON c.case_uid = ch.case_uid
            WHERE ch.embedding IS NOT NULL
              AND ch.chunk_text IS NOT NULL
              {scope_sql}
            ORDER BY ch.embedding <=> %s::vector
            LIMIT %s
            """,
            params,
        )
    except Exception as exc:
        # Logged, not swallowed. The most likely cause is that pgvector or the
        # `embedding` column is missing -- run scripts/backfill_chunk_vectors.py.
        log.warning("Semantic chunk search failed: %s", exc)
        return []

    return [
        {
            "case_uid": row.get("case_uid"),
            "case_title": row.get("case_title"),
            "chunk_id": row.get("chunk_id"),
            "chunk_uid": row.get("chunk_uid"),
            "text": row.get("chunk_text"),
            "chunk_type": row.get("chunk_type"),
            "page_start": row.get("page_start"),
            "page_end": row.get("page_end"),
            "paragraph_numbers": list(row.get("paragraph_numbers") or []),
            "similarity": row.get("similarity"),
            "source": "semantic_chunk",
        }
        for row in rows
    ]
