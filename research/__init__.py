"""Research Mode: case-scoped, preset-driven retrieval over the legal knowledge base.

See research-mode-architecture.md at the repo root. The short version:

    existing judgment -> semantic chunks -> PostgreSQL/pgvector
    -> exact case resolution -> case-scoped RAG -> preset-specific analysis
    -> LLM -> cited, grounded research result

This package is deliberately separate from `Backend/rag/`, which serves broad
corpus-wide questions. Research Mode always answers *about one identified
judgment*, so `case_uid` is a hard retrieval boundary here, never a ranking
hint.
"""
