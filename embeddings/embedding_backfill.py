from __future__ import annotations
import sys
from pathlib import Path
import argparse
import json
import logging
from typing import Any, Dict, List, Sequence

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from core.db import get_connection
from core.logging_utils import configure_logging
from .embedding_generator import EmbeddingGenerator

logger = logging.getLogger(__name__)
 

_FETCH_CHUNKS_SQL = """
    SELECT
        id,
        chunk_text AS text
    FROM legal_semantic_chunks
    WHERE embedding IS NULL
      AND chunk_text IS NOT NULL
      AND LENGTH(TRIM(chunk_text)) > 20
    ORDER BY id
    LIMIT %s;
"""

_UPDATE_CHUNKS_SQL = """
    UPDATE legal_semantic_chunks
    SET
        embedding       = %s::vector,
        embedding_json  = %s,
        embedding_model = %s
    WHERE id = %s;
"""


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------


class EmbeddingBackfill:

    def __init__(
        self,
        model_name: str = "sentence-transformers/all-MiniLM-L6-v2",
        batch_size: int = 64,
        device: str | None = None,
    ) -> None:
        self.batch_size = batch_size
        self.generator = EmbeddingGenerator(
            model_name=model_name,
            device=device,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def backfill_chunks(self, limit: int = 1000) -> int:

        rows = self._fetch_chunks(limit)
        if not rows:
            logger.info("No chunks found without embeddings.")
            return 0

        ids: List[int] = [row["id"] for row in rows]
        texts: List[str] = [row["text"] for row in rows]

        embeddings = self.generator.embed_texts(texts, batch_size=self.batch_size)
        self._update_chunks(ids, embeddings)

        logger.info("Backfilled %d chunk embeddings.", len(ids))
        return len(ids)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _fetch_chunks(self, limit: int) -> List[Dict[str, Any]]:

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(_FETCH_CHUNKS_SQL, (limit,))
                rows = cur.fetchall()
        return [{"id": row["id"], "text": row["text"]} for row in rows]

    def _update_chunks(
        self,
        ids: Sequence[int],
        embeddings: Sequence[Sequence[float]],
    ) -> None:

        for emb in embeddings:
            if len(emb) != self.generator.dimension:
                raise ValueError(
                    f"Embedding dimension mismatch. Expected {self.generator.dimension}, got {len(emb)}"
                )

        model_name = self.generator.model_name
        params = [
            (
                EmbeddingGenerator.to_pgvector(emb),
                json(emb),
                model_name,
                row_id,
            )
            for row_id, emb in zip(ids, embeddings)
        ]
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(_UPDATE_CHUNKS_SQL, params)
            conn.commit()


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------


def setup_logging() -> None:
    """Configure root logger for human-readable console output and file capture."""
    configure_logging(
        level=logging.INFO,
        script_name=Path(__file__).stem,
        log_dir=ROOT_DIR / "logs",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Backfill missing vector embeddings for legal_semantic_chunks.\n\n"
            "Example:\n"
            "  python -m database.embeddings.embedding_backfill "
            "--limit 1000 --loop"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--model",
        default="sentence-transformers/all-MiniLM-L6-v2",
        help="SentenceTransformer model name or path.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=64,
        help="Batch size for embedding generation (default: 64).",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Device for embedding model (e.g. 'cpu', 'cuda:0'; default: auto-detect).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=1000,
        help="Maximum rows to process per loop iteration (default: 1000).",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Run continuously until no more rows are pending.",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    setup_logging()
    args = parse_args()

    backfiller = EmbeddingBackfill(
        model_name=args.model,
        batch_size=args.batch_size,
        device=args.device,
    )

    while True:
        total = backfiller.backfill_chunks(limit=args.limit)

        if not args.loop or total == 0:
            logger.info("Embedding backfill complete.")
            break


if __name__ == "__main__":
    main()