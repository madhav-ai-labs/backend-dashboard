"""Case-scoped hybrid retrieval -- architecture doc sections 13, 14 and 15.

The one rule everything here exists to enforce (doc rule 6):

    When a specific judgment is identified, `case_uid` is a HARD retrieval
    boundary, not a ranking signal.

Every query below carries `WHERE case_uid = %s`. Semantic similarity decides
which passages of *that* judgment are relevant; it never decides which judgment
we are reading (rule 7).

Two rankers, merged:

  * Lexical  -- `chunk_search_vector`, populated on all 560,581 chunks and
                GIN-indexed (`idx_chunks_fts`). Always available: no extension,
                no model, no optional dependency.
  * Semantic -- `embedding <=> query_vector`. Needs pgvector installed AND
                sentence-transformers available to embed the query. Either
                being absent drops the semantic weight to zero and the lexical
                ranker carries the request on its own.

That degradation is deliberate. A local model install failing should narrow the
quality of retrieval, not take Research Mode offline.

Three tiers of source material, in order of preference:

  1. `legal_semantic_chunks` -- the real knowledge base (17,752 cases).
  2. `legal_paragraphs`      -- for the 24,874 cases that were paragraphed but
                                never chunked.
  3. The first N paragraphs  -- what the old code did unconditionally. Kept only
                                as a floor so no case retrieves worse than before.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from Backend.db import fetch_all
from Backend.research.presets import Preset

log = logging.getLogger("madhav.research.retrieval")

#: Ranking weights for the hybrid merge (doc section 15). Lexical is weighted a
#: little higher because the preset expansion terms are themselves lexical: the
#: whole point of "followed / distinguished / overruled" is that those words
#: appear in the passage we want.
W_LEXICAL = 0.55
W_SEMANTIC = 0.45

#: How many candidates each ranker contributes before the merge.
CANDIDATES_PER_RANKER = 20

#: tsquery lexemes must be single words; a multi-word expansion term such as
#: "relied upon" is split and both halves contribute.
_WORD = re.compile(r"[a-z]{3,}")

#: Words that carry no retrieval signal in a corpus that is entirely judgments.
_STOP = {
    "the", "and", "for", "was", "were", "that", "this", "with", "from", "has",
    "have", "had", "been", "are", "not", "case", "court", "judgment",
    "what", "which", "did", "does", "how", "why", "who", "whom", "its",
}


def _lexemes(text: str) -> list[str]:
    """Distinct, ordered search words from free text."""
    seen: list[str] = []
    for word in _WORD.findall((text or "").lower()):
        if word not in _STOP and word not in seen:
            seen.append(word)
    return seen


def build_tsquery(query: str, preset: Preset | None) -> str:
    """OR-join the user's terms with the preset's expansion vocabulary.

    OR, not AND: `websearch_to_tsquery` and `plainto_tsquery` both AND their
    terms, and a nine-word expansion ANDed together matches nothing. Verified
    against the live corpus -- every preset returned zero rows before this.
    """
    terms = _lexemes(query)
    if preset:
        for phrase in preset.expansion:
            terms.extend(w for w in _lexemes(phrase) if w not in terms)
    return " | ".join(terms)


def _semantic_query_text(query: str, preset: Preset | None) -> str:
    """What we embed: the user's question plus the preset's research objective.

    Embedding the objective rather than the bare tab label is what makes the
    semantic half preset-aware -- "Legal Test" as two words is a far weaker
    query vector than a sentence describing what a legal test looks like.
    """
    if not preset:
        return query
    return f"{query}. {preset.objective}"


# ---------------------------------------------------------------------------
# Optional semantic ranker
# ---------------------------------------------------------------------------

_VECTOR_READY: bool | None = None


def vector_column_available() -> bool:
    """True when pgvector is installed AND legal_semantic_chunks.embedding exists.

    Cached: this is a schema fact, and it is checked on every retrieval.
    """
    global _VECTOR_READY
    if _VECTOR_READY is not None:
        return _VECTOR_READY
    try:
        rows = fetch_all(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_name = 'legal_semantic_chunks' AND column_name = 'embedding'
            """
        )
        _VECTOR_READY = bool(rows)
    except Exception as exc:
        log.warning("Could not determine whether the embedding column exists: %s", exc)
        _VECTOR_READY = False
    if not _VECTOR_READY:
        log.info(
            "legal_semantic_chunks.embedding is absent -- retrieval is lexical only. "
            "Run Backend/scripts/backfill_chunk_vectors.py to enable semantic ranking."
        )
    return _VECTOR_READY


def _embed(text: str) -> str | None:
    """Embed the query, or None when the embedder is unavailable.

    Returns pgvector's text form so the caller can hand it straight to `::vector`.
    """
    try:
        from Backend.search.semantic_retrieval import embed_query
    except Exception:
        return None
    return embed_query(text)


# ---------------------------------------------------------------------------
# Rankers
# ---------------------------------------------------------------------------

_CHUNK_COLUMNS = """
    s.chunk_uid,
    s.chunk_index,
    s.chunk_text,
    s.chunk_type,
    s.page_start,
    s.page_end,
    s.paragraph_numbers
"""


def _lexical_chunks(case_uid: str, tsquery: str, limit: int) -> list[dict[str, Any]]:
    if not tsquery:
        return []
    return fetch_all(
        f"""
        SELECT {_CHUNK_COLUMNS},
               ts_rank_cd(s.chunk_search_vector, to_tsquery('english', %s))::float AS lex_score
        FROM legal_semantic_chunks s
        WHERE s.case_uid = %s
          AND s.chunk_search_vector @@ to_tsquery('english', %s)
        ORDER BY lex_score DESC, s.chunk_uid
        LIMIT %s
        """,
        [tsquery, case_uid, tsquery, limit],
    )


def _semantic_chunks(case_uid: str, query_vector: str, limit: int) -> list[dict[str, Any]]:
    return fetch_all(
        f"""
        SELECT {_CHUNK_COLUMNS},
               (1 - (s.embedding <=> %s::vector))::float AS sem_score
        FROM legal_semantic_chunks s
        WHERE s.case_uid = %s
          AND s.embedding IS NOT NULL
        ORDER BY s.embedding <=> %s::vector
        LIMIT %s
        """,
        [query_vector, case_uid, query_vector, limit],
    )


def _lexical_paragraphs(case_uid: str, tsquery: str, limit: int) -> list[dict[str, Any]]:
    """Tier 2: cases that were paragraphed but never chunked."""
    if not tsquery:
        return []
    return fetch_all(
        """
        SELECT p.paragraph_uid,
               p.id AS paragraph_row_id,
               p.paragraph_number,
               p.page_number,
               COALESCE(p.clean_text, p.para_text) AS text,
               ts_rank_cd(p.search_vector, to_tsquery('english', %s))::float AS lex_score
        FROM legal_paragraphs p
        WHERE p.case_uid = %s
          AND p.search_vector @@ to_tsquery('english', %s)
          AND COALESCE(p.clean_text, p.para_text) IS NOT NULL
        ORDER BY lex_score DESC, p.paragraph_number NULLS LAST
        LIMIT %s
        """,
        [tsquery, case_uid, tsquery, limit],
    )


def _leading_paragraphs(case_uid: str, limit: int) -> list[dict[str, Any]]:
    """Tier 3 -- the old unconditional behaviour, now only a floor.

    Ordering by paragraph_number means the caption, appearances and procedural
    preamble. That is the wrong evidence for almost every preset, which is why
    it is last rather than first.
    """
    return fetch_all(
        """
        SELECT p.paragraph_uid,
               p.id AS paragraph_row_id,
               p.paragraph_number,
               p.page_number,
               COALESCE(p.clean_text, p.para_text) AS text
        FROM legal_paragraphs p
        WHERE p.case_uid = %s
          AND COALESCE(p.clean_text, p.para_text) IS NOT NULL
        ORDER BY p.paragraph_number NULLS LAST, p.id
        LIMIT %s
        """,
        [case_uid, limit],
    )


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------

def _normalise(rows: list[dict[str, Any]], key: str) -> dict[str, float]:
    """Scale one ranker's scores into 0..1 so the two are comparable.

    ts_rank_cd is unbounded and cosine similarity is not, so raw addition would
    let whichever ranker happens to produce bigger numbers dominate the merge.
    """
    values = [float(r.get(key) or 0.0) for r in rows]
    top = max(values) if values else 0.0
    if top <= 0:
        return {}
    return {r["chunk_uid"]: float(r.get(key) or 0.0) / top for r in rows}


def _merge_chunks(
    lexical: list[dict[str, Any]],
    semantic: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    lex_norm = _normalise(lexical, "lex_score")
    sem_norm = _normalise(semantic, "sem_score")

    by_uid: dict[str, dict[str, Any]] = {}
    for row in [*lexical, *semantic]:
        by_uid.setdefault(row["chunk_uid"], row)

    scored: list[dict[str, Any]] = []
    for uid, row in by_uid.items():
        lex = lex_norm.get(uid, 0.0)
        sem = sem_norm.get(uid, 0.0)
        # With no semantic ranker the lexical score passes through unchanged,
        # rather than being scaled down by an absent second component.
        score = lex if not sem_norm else (W_LEXICAL * lex + W_SEMANTIC * sem)
        scored.append({**row, "lex_score": lex, "sem_score": sem, "score": score})

    scored.sort(key=lambda r: (-r["score"], r.get("chunk_uid") or ""))
    return scored[:limit]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def retrieve_evidence(
    case_uid: str,
    query: str,
    preset: Preset | None,
    *,
    limit: int = 10,
) -> dict[str, Any]:
    """Preset-specific, case-scoped evidence for one judgment.

    Returns `{"passages": [...], "diagnostics": {...}}`. Passages are ranked
    best-first and each carries the metadata the citation layer needs
    (`chunk_uid` or `paragraph_uid`, page range, paragraph numbers).

    Diagnostics say which tier and which rankers actually ran -- when an answer
    looks thin, that is the first thing worth knowing.
    """
    limit = max(1, min(limit, 24))
    tsquery = build_tsquery(query, preset)
    diagnostics: dict[str, Any] = {
        "case_uid": case_uid,
        "preset": preset.id if preset else None,
        "tsquery": tsquery,
        "semantic": "unavailable",
        "tier": None,
    }

    # --- Tier 1: semantic chunks ------------------------------------------
    lexical = _lexical_chunks(case_uid, tsquery, CANDIDATES_PER_RANKER)

    semantic: list[dict[str, Any]] = []
    if vector_column_available():
        query_vector = _embed(_semantic_query_text(query, preset))
        if query_vector:
            try:
                semantic = _semantic_chunks(case_uid, query_vector, CANDIDATES_PER_RANKER)
                diagnostics["semantic"] = "ok"
            except Exception as exc:
                # Surface it rather than silently returning nothing -- swallowing
                # this exact error is what hid the missing column for so long.
                log.warning("Semantic chunk retrieval failed for %s: %s", case_uid, exc)
                diagnostics["semantic"] = f"error: {exc}"
        else:
            diagnostics["semantic"] = "no embedder (install sentence-transformers)"
    else:
        diagnostics["semantic"] = "no embedding column (run backfill_chunk_vectors.py)"

    merged = _merge_chunks(lexical, semantic, limit)
    if merged:
        diagnostics.update(
            tier="chunks",
            lexical_candidates=len(lexical),
            semantic_candidates=len(semantic),
        )
        return {"passages": [_chunk_passage(r) for r in merged], "diagnostics": diagnostics}

    # --- Tier 2: paragraph-level retrieval --------------------------------
    paragraphs = _lexical_paragraphs(case_uid, tsquery, limit)
    if paragraphs:
        diagnostics.update(tier="paragraphs", lexical_candidates=len(paragraphs))
        return {
            "passages": [_paragraph_passage(r) for r in paragraphs],
            "diagnostics": diagnostics,
        }

    # --- Tier 3: floor ----------------------------------------------------
    leading = _leading_paragraphs(case_uid, limit)
    diagnostics.update(tier="leading_paragraphs" if leading else "empty")
    if not leading:
        diagnostics["reason"] = "No chunks or paragraphs are stored for this case."
    return {"passages": [_paragraph_passage(r) for r in leading], "diagnostics": diagnostics}


def _chunk_passage(row: dict[str, Any]) -> dict[str, Any]:
    numbers = row.get("paragraph_numbers") or []
    return {
        "source": "chunk",
        "chunk_uid": row.get("chunk_uid"),
        # chunk_index is NOT unique per case (index 14 occurs 90 times for
        # Maneka Gandhi), so it is metadata only -- never an identifier.
        "chunk_index": row.get("chunk_index"),
        "section": row.get("chunk_type"),
        "page_start": row.get("page_start"),
        "page_end": row.get("page_end"),
        "paragraph_numbers": list(numbers),
        "paragraph_number": numbers[0] if numbers else None,
        "text": row.get("chunk_text") or "",
        "score": row.get("score"),
        "lex_score": row.get("lex_score"),
        "sem_score": row.get("sem_score"),
    }


def _paragraph_passage(row: dict[str, Any]) -> dict[str, Any]:
    number = row.get("paragraph_number")
    return {
        "source": "paragraph",
        "paragraph_uid": row.get("paragraph_uid"),
        "paragraph_row_id": row.get("paragraph_row_id"),
        "section": None,
        "page_start": row.get("page_number"),
        "page_end": row.get("page_number"),
        "paragraph_numbers": [number] if number is not None else [],
        "paragraph_number": number,
        "text": row.get("text") or "",
        "score": row.get("lex_score"),
        "lex_score": row.get("lex_score"),
        "sem_score": None,
    }
