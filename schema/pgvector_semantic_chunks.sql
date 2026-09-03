-- pgvector column for legal_semantic_chunks.
--
-- The ingestion pipeline (embeddings/embedding_backfill.py) always wrote BOTH
-- `embedding = %s::vector` and `embedding_json`, so a pgvector column was
-- always intended -- it simply never got created in this database. The result
-- was that search/semantic_retrieval.py queried a column that did not exist,
-- its exception was swallowed, and semantic retrieval silently returned
-- nothing on every call.
--
-- The vectors themselves are fine: all 560,581 chunks hold a real 384-dim
-- all-MiniLM-L6-v2 embedding in `embedding_json`. So the backfill is a cast,
-- not a re-embedding run (see scripts/backfill_chunk_vectors.py).
--
-- Prerequisite, run once as a superuser (pgvector reports trusted=false here,
-- so the `madhav` role cannot do it):
--     psql -U postgres -d madhav_db -c "CREATE EXTENSION IF NOT EXISTS vector;"

-- Nullable with no default: instant in PG11+, no table rewrite on 9.3 GB.
ALTER TABLE legal_semantic_chunks
    ADD COLUMN IF NOT EXISTS embedding vector(384);

-- The ANN index serves the GLOBAL semantic path only. Research Mode's
-- case-scoped retrieval filters on case_uid first (idx_chunks_case_uid) and
-- then distance-sorts a few dozen rows, where an exact scan already wins.
--
-- Build it AFTER the backfill, and raise maintenance_work_mem for the session
-- first -- this server runs the 64MB default, which makes an HNSW build over
-- 560k vectors spill to disk:
--     SET maintenance_work_mem = '2GB';
--     CREATE INDEX CONCURRENTLY idx_chunks_embedding_hnsw
--         ON legal_semantic_chunks USING hnsw (embedding vector_cosine_ops);
