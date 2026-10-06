from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Callable


from Backend.config import get_settings
from Backend.db import fetch_all, rows_to_jsonable
from Backend.models import SearchFilters
from Backend.search.case_match_booster import boost_case_name_matches
from Backend.search.citation_search import citation_search
from Backend.search.fuzzy_title_search import fuzzy_title_search
from Backend.search.intent_classifier import detect_research_intent
from Backend.search.party_search import party_search
from Backend.search.phrase_search import exact_phrase_search
from Backend.search.proximity_search import proximity_search
from Backend.search.query_normalizer import normalize_research_query
from Backend.search.query_parser import parse_query
from Backend.search.reranker import rerank_search_results
from Backend.search.search_filters import build_case_filter_sql
from Backend.services.alias_learning_service import find_alias_matches
from Backend.utils.text import short_snippet

settings = get_settings()


def _strategy_failed(diagnostics: dict[str, Any], strategy: str, exc: BaseException) -> None:
    """Record that one strategy failed, without handing the client its error.

    A driver message names tables, columns and sometimes the query text. The
    response says which strategy did not run; the log says why.
    """
    import logging

    from Backend.security.errors import reference

    logging.getLogger("madhav.search").warning(
        "search strategy %s failed [ref %s]: %s: %s", strategy, reference() or "-", type(exc).__name__, exc)
    diagnostics[f"{strategy}_error"] = "failed"


def _row_key(row: dict[str, Any]) -> str:
    return f"{row.get('case_uid')}:{row.get('paragraph_id') or ''}:{row.get('match_type') or ''}"


def _merge(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    # First we collapse identical row-level duplicates (same case, paragraph, match_type)
    merged: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for row in rows:
        key = _row_key(row)
        existing = merged.get(key)
        if existing:
            existing["score"] = max(float(existing.get("score") or 0), float(row.get("score") or 0))
            tags = set(existing.get("match_types") or [existing.get("match_type")])
            tags.add(row.get("match_type"))
            existing["match_types"] = sorted(t for t in tags if t)
        else:
            row.setdefault("match_types", [row.get("match_type")])
            merged[key] = row

    # Now group results by case_uid so the same case doesn't appear multiple times
    by_case: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for r in sorted(merged.values(), key=lambda r: (float(r.get("score") or 0), r.get("judgment_year") or 0), reverse=True):
        case_uid = r.get("case_uid") or ""
        if not case_uid:
            # fallback to row-level if no case_uid present
            compound_key = f"no_case::{r.get('case_title') or r.get('primary_citation') or ''}"
            case_uid = compound_key

        existing = by_case.get(case_uid)
        if existing:
            existing["score"] = max(float(existing.get("score") or 0), float(r.get("score") or 0))
            existing_tags = set(existing.get("match_types") or [])
            existing_tags.update(r.get("match_types") or [])
            existing["match_types"] = sorted(t for t in existing_tags if t)
            # collect paragraph hits
            if r.get("paragraph_id"):
                paragraphs = existing.setdefault("paragraphs", [])
                paragraphs.append({
                    "paragraph_id": r.get("paragraph_id"),
                    "paragraph_number": r.get("paragraph_number"),
                    "page_number": r.get("page_number"),
                    "score": r.get("score"),
                    "snippet": r.get("snippet") or r.get("para_text"),
                })
        else:
            # create a shallow copy and move paragraph info into a list
            entry = dict(r)
            if r.get("paragraph_id"):
                entry["paragraphs"] = [
                    {
                        "paragraph_id": r.get("paragraph_id"),
                        "paragraph_number": r.get("paragraph_number"),
                        "page_number": r.get("page_number"),
                        "score": r.get("score"),
                        "snippet": r.get("snippet") or r.get("para_text"),
                    }
                ]
            by_case[case_uid] = entry

    # Return up to `limit` distinct cases
    return list(by_case.values())[:limit]




def _has_confident_identity_hit(rows: list[dict[str, Any]], *, min_score: float = 0.98) -> bool:
    """Return True when search already found a canonical identity hit.

    Used to avoid 5-7 extra DB round-trips for exact citation or learned alias
    lookups.  Only direct identity-style matches qualify; fuzzy/paragraph matches
    never short-circuit.
    """
    identity_types = {"citation", "case_alias", "query_mapping", "resolved_title_alias"}
    for row in rows:
        try:
            score = float(row.get("score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        if score >= min_score and row.get("match_type") in identity_types and row.get("case_uid"):
            return True
    return False


def _metadata_search(query: str, filters: SearchFilters | None, limit: int, offset: int) -> list[dict[str, Any]]:
    fsql, fparams = build_case_filter_sql(filters, "c")
    rows = fetch_all(
        f"""
        SELECT
            c.id AS case_id,
            c.case_uid,
            c.case_title,
            c.court_name,
            c.court_code,
            c.judgment_year,
            c.judgment_date,
            c.primary_citation,
            c.neutral_citation,
            c.petitioner,
            c.respondent,
            c.acts,
            c.sections,
            c.subjects,
            c.judges,
            COALESCE(a.authority_score, 0)::float AS authority_score,
            a.precedent_status,
            (ts_rank_cd(
                to_tsvector('english', concat_ws(' ', c.case_title, c.petitioner, c.respondent, c.summary, c.primary_citation, c.neutral_citation)),
                websearch_to_tsquery('english', %s)
            ) + COALESCE(a.authority_score,0) * 0.05)::float AS score,
            'metadata_fts' AS match_type,
            c.summary AS snippet
        FROM legal_cases c
        LEFT JOIN case_authority_scores a ON a.case_id = c.id
        WHERE to_tsvector('english', concat_ws(' ', c.case_title, c.petitioner, c.respondent, c.summary, c.primary_citation, c.neutral_citation))
              @@ websearch_to_tsquery('english', %s)
        {fsql}
        ORDER BY score DESC NULLS LAST, c.judgment_year DESC NULLS LAST
        LIMIT %s OFFSET %s
        """,
        [query, query, *fparams, limit, offset],
    )
    return rows_to_jsonable(rows)


def _paragraph_search(query: str, filters: SearchFilters | None, limit: int, offset: int) -> list[dict[str, Any]]:
    fsql, fparams = build_case_filter_sql(filters, "c")
    rows = fetch_all(
        f"""
        SELECT
            c.id AS case_id,
            c.case_uid,
            c.case_title,
            c.court_name,
            c.court_code,
            c.judgment_year,
            c.primary_citation,
            c.neutral_citation,
            c.petitioner,
            c.respondent,
            p.id AS paragraph_id,
            p.paragraph_number,
            p.page_number,
            (ts_rank_cd(to_tsvector('english', COALESCE(p.clean_text, p.para_text, '')), websearch_to_tsquery('english', %s))
              + COALESCE(p.importance_score,0) * 0.15)::float AS score,
            'paragraph_fts' AS match_type,
            p.para_text
        FROM legal_paragraphs p
        JOIN legal_cases c ON c.id = p.case_id
        WHERE to_tsvector('english', COALESCE(p.clean_text, p.para_text, '')) @@ websearch_to_tsquery('english', %s)
        {fsql}
        ORDER BY score DESC NULLS LAST, c.judgment_year DESC NULLS LAST
        LIMIT %s OFFSET %s
        """,
        [query, query, *fparams, limit, offset],
    )
    out = []
    for r in rows_to_jsonable(rows):
        r["snippet"] = short_snippet(r.get("para_text"))
        out.append(r)
    return out


def search(query: str, filters: SearchFilters | None = None, *, mode: str = "research", limit: int = 20,
           offset: int = 0, include_paragraphs: bool = True,
           on_phase: Callable[[str], None] | None = None) -> dict[str, Any]:
    """One corpus search.

    A search is not one query: it is this sequence of independent strategies,
    any of which may be skipped for a given query. `on_phase` is called with the
    name of each strategy as it starts, which is what lets a caller report which
    part of the corpus is being searched instead of an elapsed second count.

    Exceptions from `on_phase` are deliberately NOT swallowed. The reporter a job
    passes is `JobContext.stage`, which raises `JobCancelled` once the user has
    pressed Stop, and propagating it is how a cancel takes effect and releases
    the heavy database slot. The phase boundaries are therefore also the
    cancellation points.

    Either way the timings land in `diagnostics["phase_ms"]`, so where the time
    actually went is answerable from any response.
    """
    normalized_query = normalize_research_query(query)
    parsed, effective_filters = parse_query(normalized_query, filters)
    rows: list[dict[str, Any]] = []
    diagnostics = {
        "normalized_query": parsed.normalized,
        "phrases": parsed.phrases,
        "negative_terms": parsed.negative_terms,
        "field_filters": parsed.field_filters,
        "proximity": parsed.proximity,
        "looks_like_citation": parsed.looks_like_citation,
        "looks_like_case_title": parsed.looks_like_case_title,
        "intent": detect_research_intent(normalized_query, case_name=None),
    }
    # Held by reference in `diagnostics`, so every return path below reports the
    # timings without having to remember to attach them.
    phase_ms: dict[str, float] = {}
    diagnostics["phase_ms"] = phase_ms
    running: list[Any] = [None, 0.0]

    def phase(name: str | None) -> None:
        """Close the running strategy's timing and open `name` (None just closes)."""
        previous, started = running
        if previous is not None:
            phase_ms[previous] = round((time.monotonic() - started) * 1000, 2)
        running[0] = name
        running[1] = time.monotonic()
        if name is not None and on_phase is not None:
            on_phase(name)

    # Self-healing alias/query mapping gets first priority.
    phase("alias_lookup")
    try:
        alias_rows = find_alias_matches(query, limit=min(limit, 10))
        rows.extend(alias_rows)
        if offset == 0 and _has_confident_identity_hit(alias_rows):
            diagnostics["early_exit"] = "alias_or_query_mapping"
            final = _merge(rows, limit)
            phase(None)
            return {
                "query": query,
                "mode": mode,
                "total_returned": len(final),
                "results": final,
                "diagnostics": diagnostics,
            }
    except Exception as exc:
        _strategy_failed(diagnostics, "alias_lookup", exc)

    if parsed.looks_like_citation or effective_filters.citation:
        phase("citation")
        citation_rows = citation_search(effective_filters.citation or query, effective_filters, limit=limit, offset=offset)
        rows.extend(citation_rows)
        if offset == 0 and _has_confident_identity_hit(citation_rows):
            diagnostics["early_exit"] = "exact_citation"
            final = _merge(rows, limit)
            phase(None)
            return {
                "query": query,
                "mode": mode,
                "total_returned": len(final),
                "results": final,
                "diagnostics": diagnostics,
            }

    if parsed.looks_like_case_title or len(query.split()) <= 8:
        phase("fuzzy_title")
        try:
            rows.extend(fuzzy_title_search(query, effective_filters, limit=limit, offset=offset))
        except Exception as exc:
            _strategy_failed(diagnostics, "fuzzy_title", exc)

    if effective_filters.party or effective_filters.petitioner or effective_filters.respondent:
        phase("party")
        rows.extend(party_search(effective_filters.party or effective_filters.petitioner or effective_filters.respondent or query, effective_filters, limit=limit, offset=offset))

    if parsed.cleaned_query:
        phase("metadata")
        try:
            rows.extend(_metadata_search(parsed.cleaned_query, effective_filters, limit=limit, offset=offset))
        except Exception as exc:
            _strategy_failed(diagnostics, "metadata_search", exc)
        if include_paragraphs:
            phase("paragraph")
            try:
                rows.extend(_paragraph_search(parsed.cleaned_query, effective_filters, limit=limit, offset=offset))
            except Exception as exc:
                _strategy_failed(diagnostics, "paragraph_search", exc)

    if parsed.phrases:
        phase("exact_phrase")
    for phrase_text in parsed.phrases:
        rows.extend(exact_phrase_search(phrase_text, effective_filters, limit=limit, offset=offset))

    if parsed.proximity:
        phase("proximity")
    for left, right, dist, ordered in parsed.proximity:
        rows.extend(proximity_search(left, right, dist, ordered, effective_filters, limit=limit, offset=offset))

    if not rows and query:
        # Safe fallback for short/odd queries that websearch_to_tsquery may not like.
        phase("fallback")
        try:
            rows.extend(fuzzy_title_search(query, effective_filters, limit=limit, offset=offset))
        except Exception as exc:
            _strategy_failed(diagnostics, "fallback", exc)

    phase("ranking")
    final = _merge(rows, limit)
    boosted = boost_case_name_matches(normalized_query, final)
    reranked = rerank_search_results(boosted)
    phase(None)
    diagnostics["intent"] = detect_research_intent(normalized_query, case_name=(boosted[0].get("case_title") if boosted and isinstance(boosted[0], dict) else getattr(boosted[0], "case_name", None) if boosted else None))
    return {
        "query": query,
        "mode": mode,
        "total_returned": len(reranked),
        "results": reranked,
        "diagnostics": diagnostics,
    }
