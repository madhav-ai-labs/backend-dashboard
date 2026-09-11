"""Copy legal_semantic_chunks.embedding_json into a real pgvector column.

This is a cast, not a re-embedding run. Every chunk already holds a 384-dim
all-MiniLM-L6-v2 vector as a jsonb array; it just was never written to a
`vector` column because the pgvector extension was missing when the corpus was
ingested. So no model, no GPU and no sentence-transformers install is needed
here -- PostgreSQL does the whole conversion.

Batched and idempotent: each batch is its own transaction and only touches rows
where `embedding IS NULL`, so a killed run is resumed by re-running it.

Usage (from the repo root):
    python Backend/scripts/backfill_chunk_vectors.py
    python Backend/scripts/backfill_chunk_vectors.py --batch-size 20000
    python Backend/scripts/backfill_chunk_vectors.py --index      # build HNSW after
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import psycopg2

from Backend.config import get_settings


def _connect():
    s = get_settings()
    return psycopg2.connect(**s.db_kwargs())


def _require_extension(cur) -> None:
    cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
    if cur.fetchone():
        return
    raise SystemExit(
        "pgvector is not installed in this database.\n"
        "It is not a trusted extension here, so it needs a superuser:\n"
        '    psql -U postgres -d madhav_db -c "CREATE EXTENSION IF NOT EXISTS vector;"'
    )


def _ensure_column(conn) -> None:
    """Apply schema/pgvector_semantic_chunks.sql (ADD COLUMN IF NOT EXISTS)."""
    with conn.cursor() as cur:
        _require_extension(cur)
        cur.execute(
            "ALTER TABLE legal_semantic_chunks "
            "ADD COLUMN IF NOT EXISTS embedding vector(384)"
        )
    conn.commit()


def backfill(batch_size: int) -> int:
    conn = _connect()
    conn.autocommit = False
    _ensure_column(conn)

    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM legal_semantic_chunks "
            "WHERE embedding IS NULL AND embedding_json IS NOT NULL"
        )
        remaining = cur.fetchone()[0]
    print(f"rows to convert: {remaining:,}")
    if not remaining:
        conn.close()
        return 0

    done = 0
    started = time.time()
    while True:
        with conn.cursor() as cur:
            # Bound the batch by primary key so each statement is a small,
            # index-driven update rather than a scan of the 9.3 GB table.
            cur.execute(
                """
                WITH batch AS (
                    SELECT id
                    FROM legal_semantic_chunks
                    WHERE embedding IS NULL AND embedding_json IS NOT NULL
                    ORDER BY id
                    LIMIT %s
                )
                UPDATE legal_semantic_chunks c
                SET embedding = c.embedding_json::text::vector
                FROM batch
                WHERE c.id = batch.id
                """,
                [batch_size],
            )
            n = cur.rowcount
        conn.commit()
        if not n:
            break
        done += n
        rate = done / max(time.time() - started, 0.001)
        print(f"  {done:,} / {remaining:,}  ({rate:,.0f} rows/s)", flush=True)

    conn.close()
    return done


def analyze() -> None:
    conn = _connect()
    conn.autocommit = True  # VACUUM cannot run inside a transaction block
    with conn.cursor() as cur:
        print("VACUUM ANALYZE legal_semantic_chunks ...", flush=True)
        cur.execute("VACUUM ANALYZE legal_semantic_chunks")
    conn.close()


def build_index() -> None:
    """HNSW for the global semantic path. Case-scoped retrieval does not need it."""
    conn = _connect()
    conn.autocommit = True  # CREATE INDEX CONCURRENTLY cannot be transactional
    with conn.cursor() as cur:
        # Session-level, USERSET: no restart and no superuser. The 64MB server
        # default makes this build spill to disk over 560k vectors.
        # 1GB, not 2GB: PostgreSQL caps this parameter at 2097151 kB, one kB
        # short of a round 2GB, so '2GB' is rejected outright. Still 16x the
        # 64MB server default, which is what matters for the build.
        cur.execute("SET maintenance_work_mem = '1GB'")
        print("building idx_chunks_embedding_hnsw (this takes a while) ...", flush=True)
        cur.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_chunks_embedding_hnsw "
            "ON legal_semantic_chunks USING hnsw (embedding vector_cosine_ops)"
        )
    conn.close()
    print("index built")


def verify() -> None:
    conn = _connect()
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*) AS total,
                   count(embedding) AS with_vector,
                   count(*) FILTER (WHERE embedding_json IS NOT NULL) AS with_json
            FROM legal_semantic_chunks
            """
        )
        total, with_vector, with_json = cur.fetchone()
        print(f"total={total:,}  embedding={with_vector:,}  embedding_json={with_json:,}")
        if with_vector:
            cur.execute(
                "SELECT vector_dims(embedding) FROM legal_semantic_chunks "
                "WHERE embedding IS NOT NULL LIMIT 1"
            )
            print("vector_dims =", cur.fetchone()[0])
    conn.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--batch-size", type=int, default=20_000)
    ap.add_argument("--index", action="store_true", help="build the HNSW index afterwards")
    ap.add_argument("--verify-only", action="store_true")
    args = ap.parse_args()

    if args.verify_only:
        verify()
        return

    converted = backfill(args.batch_size)
    if converted:
        analyze()
    if args.index:
        build_index()
    verify()


if __name__ == "__main__":
    main()
