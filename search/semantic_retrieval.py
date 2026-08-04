from __future__ import annotations

from typing import TYPE_CHECKING, Any

from Backend.config import get_settings
from Backend.db import fetch_all

if TYPE_CHECKING:
    from embeddings.embedding_generator import EmbeddingGenerator


def _semantic_enabled() -> bool:
    settings = get_settings()
    return bool(settings.enable_embeddings)


def _get_embedder() -> EmbeddingGenerator:
    # sentence-transformers is optional.  Import it only when semantic search
    # is explicitly enabled so ordinary search/RAG and their tests do not
    # require a local embedding-model installation.
    from embeddings.embedding_generator import EmbeddingGenerator

    if not hasattr(_get_embedder, "_generator"):
        _get_embedder._generator = EmbeddingGenerator(
            model_name="sentence-transformers/all-MiniLM-L6-v2",
            normalize_embeddings=True,
            batch_size=16,
            show_progress_bar=False,
            raise_on_empty=False,
        )
    return _get_embedder._generator


def search_semantic_chunks(query: str, *, limit: int = 5) -> list[dict[str, Any]]:
    """Perform semantic chunk retrieval when embeddings are enabled."""
    if not _semantic_enabled():
        return []

    try:
        embedder = _get_embedder()
        query_vector = embedder.to_pgvector(embedder.embed_text(query))
        rows = fetch_all(
            """
            SELECT
                c.case_uid,
                c.case_title,
                ch.id AS chunk_id,
                ch.chunk_uid,
                ch.chunk_text,
                ch.chunk_type,
                (1 - (ch.embedding <=> %s::vector))::float AS similarity
            FROM legal_semantic_chunks ch
            JOIN legal_cases c ON c.id = ch.case_id
            WHERE ch.embedding IS NOT NULL
              AND ch.chunk_text IS NOT NULL
            ORDER BY ch.embedding <=> %s::vector
            LIMIT %s
            """,
            [query_vector, query_vector, max(1, limit)],
        )
    except Exception:
        return []

    return [
        {
            "case_uid": row.get("case_uid"),
            "case_title": row.get("case_title"),
            "chunk_id": row.get("chunk_id"),
            "chunk_uid": row.get("chunk_uid"),
            "text": row.get("chunk_text"),
            "chunk_type": row.get("chunk_type"),
            "similarity": row.get("similarity"),
            "source": "semantic_chunk",
        }
        for row in rows
    ]
