from __future__ import annotations

import json
import time
from collections import OrderedDict
from typing import Any, Callable


from Backend.config import get_settings
from Backend.db import fetch_all, rows_to_jsonable
from Backend.models import SearchFilters
from Backend.orchestration.cache import MemoryCache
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

#: How many judgments one search ranks. A page is a slice of that list, so this
#: is also how deep paging can go; a search that matches more says so
#: (`total_is_floor`) rather than pretending the list is complete.
CANDIDATE_CASES = 1000
#: Passages kept per judgment: the best one is the result's snippet, the rest
#: are what "N passages" on a result row is counted from.
PASSAGES_PER_CASE = 3
#: Passage-level strategies (a quoted phrase, a proximity pair) are bounded in
#: passages, not judgments.
CANDIDATE_PASSAGES = 300
#: How long a ranked list answers further pages of the same search.
RANKED_TTL_S = 600.0

# The ranked list of one search, kept so that page two is a slice and not a
# second search. Its own small cache, not the shared one: an entry is a thousand
# judgments, and the shared cache counts entries, not bytes. Keyed by the query,
# the filters and whether passages were searched, and by nothing about the
# caller: the corpus is public, and the only learned input (aliases) is used
# only once reviewed, so one tenant's list is every tenant's list.
_ranked_lists = MemoryCache(max_entries=64)


def clear_ranked_cache() -> None:
    _ranked_lists.clear()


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


def _passage(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "paragraph_id": row.get("paragraph_id"),
        "paragraph_number": row.get("paragraph_number"),
        "page_number": row.get("page_number"),
        "score": row.get("score"),
        "snippet": row.get("snippet") or row.get("para_text"),
    }


def _merge(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every strategy's rows as one list of judgments, best first.

    A judgment found by several strategies is one result: it takes its best
    score and the row that earned it, remembers every way it matched, and
    collects the passages that matched (the best `PASSAGES_PER_CASE` of them).
    The order is total — score, then year, then the case's id — so the same
    search always produces the same list and a page is a stable slice of it.
    """
    def order(r: dict[str, Any]) -> tuple:
        return (-float(r.get("score") or 0), -int(r.get("judgment_year") or 0), int(r.get("case_id") or 0))

    by_case: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for r in sorted(rows, key=order):
        case_uid = r.get("case_uid") or f"no_case::{r.get('case_title') or r.get('primary_citation') or ''}"
        tags = set(r.get("match_types") or [r.get("match_type")])
        passages = list(r.get("paragraphs") or ([_passage(r)] if r.get("paragraph_id") else []))
        entry = by_case.get(case_uid)
        if entry is None:
            entry = dict(r)
            entry["match_types"] = sorted(t for t in tags if t)
            if passages:
                entry["paragraphs"] = passages
            by_case[case_uid] = entry
            continue
        entry["score"] = max(float(entry.get("score") or 0), float(r.get("score") or 0))
        entry["match_types"] = sorted(set(entry.get("match_types") or []) | {t for t in tags if t})
        if passages:
            known = {p.get("paragraph_id") for p in entry.get("paragraphs") or []}
            entry.setdefault("paragraphs", []).extend(p for p in passages if p.get("paragraph_id") not in known)
        if r.get("passage_count"):
            entry["passage_count"] = max(int(entry.get("passage_count") or 0), int(r["passage_count"]))

    merged = list(by_case.values())
    for entry in merged:
        if entry.get("paragraphs"):
            entry["paragraphs"] = sorted(entry["paragraphs"], key=lambda p: -float(p.get("score") or 0))[:PASSAGES_PER_CASE]
            entry["passage_count"] = max(int(entry.get("passage_count") or 0), len(entry["paragraphs"]))
    return merged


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


# Both full-text strategies match and rank on a stored, indexed column
# (`legal_cases.case_search_vector`, `legal_paragraphs.search_vector`). Building
# the vector inline instead — `to_tsvector('english', …)` in the WHERE clause —
# returns the same rows and cannot use the index: it tokenises every paragraph
# in the corpus on every search, which is what a 40-second search was. The query
# is unaccented the way the stored columns are.
_TSQUERY = "websearch_to_tsquery('english', immutable_unaccent(%s))"


def _metadata_search(query: str, filters: SearchFilters | None, limit: int) -> list[dict[str, Any]]:
    fsql, fparams = build_case_filter_sql(filters, "c")
    rows = fetch_all(
        f"""
        WITH q AS (SELECT {_TSQUERY} AS tsq)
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
            (ts_rank_cd(c.case_search_vector, q.tsq) + COALESCE(a.authority_score,0) * 0.05)::float AS score,
            'metadata_fts' AS match_type,
            c.summary AS snippet
        FROM legal_cases c
        CROSS JOIN q
        LEFT JOIN case_authority_scores a ON a.case_id = c.id
        WHERE c.case_search_vector @@ q.tsq
        {fsql}
        ORDER BY score DESC NULLS LAST, c.judgment_year DESC NULLS LAST, c.id
        LIMIT %s
        """,
        [query, *fparams, limit],
    )
    return rows_to_jsonable(rows)


def _paragraph_search(query: str, filters: SearchFilters | None, limit: int) -> tuple[list[dict[str, Any]], int]:
    """The judgments whose paragraphs match, best first, and how many there are in all.

    `limit` counts judgments. Limiting the matching *passages* instead, and
    grouping afterwards, is what made a page of 100 hold 52 judgments one time
    and 67 the next, and made a broader query return fewer of them than a
    narrower one. Each judgment comes back as one row carrying its best passages
    and the number that matched; the total is counted by the same statement, so
    knowing it costs no second pass.
    """
    fsql, fparams = build_case_filter_sql(filters, "c")
    rows = rows_to_jsonable(fetch_all(
        f"""
        WITH q AS (SELECT {_TSQUERY} AS tsq),
        hits AS (
            SELECT p.case_id, p.id AS paragraph_id, p.paragraph_number, p.page_number,
                   (ts_rank_cd(p.search_vector, q.tsq) + COALESCE(p.importance_score,0) * 0.15)::float AS score
            FROM legal_paragraphs p
            CROSS JOIN q
            WHERE p.search_vector @@ q.tsq
        ),
        placed AS (
            SELECT h.*,
                   row_number() OVER (PARTITION BY h.case_id ORDER BY h.score DESC, h.paragraph_id) AS place,
                   count(*) OVER (PARTITION BY h.case_id) AS passage_count
            FROM hits h
        ),
        matched AS (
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
                b.score AS best,
                b.passage_count,
                count(*) OVER () AS total_cases
            FROM placed b
            JOIN legal_cases c ON c.id = b.case_id
            WHERE b.place = 1
            {fsql}
        ),
        top AS (
            SELECT * FROM matched
            ORDER BY best DESC, judgment_year DESC NULLS LAST, case_id
            LIMIT %s
        )
        SELECT t.*, pl.paragraph_id, pl.paragraph_number, pl.page_number, pl.score, pl.place,
               left(p.para_text, 4000) AS para_text
        FROM top t
        JOIN placed pl ON pl.case_id = t.case_id AND pl.place <= %s
        JOIN legal_paragraphs p ON p.id = pl.paragraph_id
        ORDER BY t.best DESC, t.judgment_year DESC NULLS LAST, t.case_id, pl.place
        """,
        [query, *fparams, limit, PASSAGES_PER_CASE],
    ))
    total = int(rows[0]["total_cases"]) if rows else 0
    cases: OrderedDict[int, dict[str, Any]] = OrderedDict()
    for r in rows:
        snippet = short_snippet(r.pop("para_text", None))
        passage = {"paragraph_id": r["paragraph_id"], "paragraph_number": r["paragraph_number"],
                   "page_number": r["page_number"], "score": r["score"], "snippet": snippet}
        entry = cases.get(r["case_id"])
        if entry is None:
            entry = {k: v for k, v in r.items() if k not in ("best", "place", "total_cases")}
            entry.update(score=r["best"], match_type="paragraph_fts", snippet=snippet,
                         passage_count=int(r["passage_count"]), paragraphs=[])
            cases[r["case_id"]] = entry
        entry["paragraphs"].append(passage)
    return list(cases.values()), total


def _cache_key(query: str, filters: SearchFilters, include_paragraphs: bool) -> str:
    return json.dumps([query.strip(), filters.model_dump(exclude_none=True, mode="json"), bool(include_paragraphs)],
                      sort_keys=True, default=str)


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

    **What comes back is a page of one ranked list.** The strategies run once
    and are merged into a single ordered list of judgments; `limit` and `offset`
    cut a page out of it. So `limit` counts judgments, pages never overlap, and
    the response says where the list ends (`has_more`, `next_offset`) and how
    many judgments matched (`total_cases`, a floor when `total_is_floor`). The
    list is kept for a few minutes, which makes a further page a slice rather
    than another search; a page asked for after that rebuilds the same list in
    the same order.
    """
    normalized_query = normalize_research_query(query)
    parsed, effective_filters = parse_query(normalized_query, filters)
    diagnostics: dict[str, Any] = {
        "normalized_query": parsed.normalized,
        "phrases": parsed.phrases,
        "negative_terms": parsed.negative_terms,
        "field_filters": parsed.field_filters,
        "proximity": parsed.proximity,
        "looks_like_citation": parsed.looks_like_citation,
        "looks_like_case_title": parsed.looks_like_case_title,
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

    key = _cache_key(query, effective_filters, include_paragraphs)
    hit, ranked = _ranked_lists.get(key)
    if hit:
        # Nothing is searched, but a caller watching the job still gets a frame
        # (and with it the job's id) and a cancellation point.
        phase("ranking")
        phase(None)
    else:
        ranked = _rank(query, normalized_query, parsed, effective_filters, include_paragraphs, diagnostics, phase)
        # A list missing a strategy that failed is not the search's answer, and
        # must not go on answering for the next ten minutes.
        if not any(name.endswith("_error") for name in diagnostics):
            _ranked_lists.set(key, ranked, RANKED_TTL_S)
    diagnostics["ranked_list"] = "reused" if hit else "built"
    if ranked.get("early_exit"):
        diagnostics["early_exit"] = ranked["early_exit"]

    cases: list[dict[str, Any]] = ranked["cases"]
    page = [dict(row) for row in cases[offset:offset + limit]]
    has_more = offset + len(page) < len(cases)
    top_title = cases[0].get("case_title") if cases else None
    diagnostics["intent"] = detect_research_intent(normalized_query, case_name=top_title)
    return {
        "query": query,
        "mode": mode,
        "total_returned": len(page),
        "results": page,
        # Where the list ends, said rather than left to be inferred from a short page.
        "has_more": has_more,
        "next_offset": offset + len(page) if has_more else None,
        # Judgments matched in all. A floor when some strategy found more than it
        # was allowed to return: the list stops at the best `CANDIDATE_CASES`.
        "total_cases": ranked["total_cases"],
        "total_is_floor": ranked["total_is_floor"],
        "diagnostics": diagnostics,
    }


def _rank(query: str, normalized_query: str, parsed, effective_filters: SearchFilters, include_paragraphs: bool,
          diagnostics: dict[str, Any], phase: Callable[[str | None], None]) -> dict[str, Any]:
    """Run the strategies and build the one ordered list of judgments a search answers from."""
    rows: list[dict[str, Any]] = []
    truncated = False
    paragraph_total = 0

    def finish(early_exit: str | None = None) -> dict[str, Any]:
        phase("ranking")
        merged = _merge(rows)
        # An identity hit ended the search: the list is those hits as they
        # scored. Reranking is for a search that had to weigh candidates.
        cases = merged if early_exit else rerank_search_results(boost_case_name_matches(normalized_query, merged))
        phase(None)
        return {"cases": cases, "early_exit": early_exit,
                "total_cases": max(len(cases), paragraph_total),
                "total_is_floor": truncated}

    # Self-healing alias/query mapping gets first priority.
    phase("alias_lookup")
    try:
        alias_rows = find_alias_matches(query, limit=10)
        rows.extend(alias_rows)
        if _has_confident_identity_hit(alias_rows):
            return finish("alias_or_query_mapping")
    except Exception as exc:
        _strategy_failed(diagnostics, "alias_lookup", exc)

    if parsed.looks_like_citation or effective_filters.citation:
        phase("citation")
        citation_rows = citation_search(effective_filters.citation or query, effective_filters, limit=CANDIDATE_CASES)
        truncated = truncated or len(citation_rows) >= CANDIDATE_CASES
        rows.extend(citation_rows)
        if _has_confident_identity_hit(citation_rows):
            return finish("exact_citation")

    if parsed.looks_like_case_title or len(query.split()) <= 8:
        phase("fuzzy_title")
        try:
            # Resemblance (a misspelt party) only for a query that names a case.
            # For a topic it adds judgments as words are added; see the function.
            titles = fuzzy_title_search(query, effective_filters, limit=CANDIDATE_CASES,
                                        trigram=parsed.looks_like_case_title)
            truncated = truncated or len(titles) >= CANDIDATE_CASES
            rows.extend(titles)
        except Exception as exc:
            _strategy_failed(diagnostics, "fuzzy_title", exc)

    if effective_filters.party or effective_filters.petitioner or effective_filters.respondent:
        phase("party")
        parties = party_search(effective_filters.party or effective_filters.petitioner or effective_filters.respondent or query,
                               effective_filters, limit=CANDIDATE_CASES)
        truncated = truncated or len(parties) >= CANDIDATE_CASES
        rows.extend(parties)

    if parsed.cleaned_query:
        phase("metadata")
        try:
            metadata = _metadata_search(parsed.cleaned_query, effective_filters, CANDIDATE_CASES)
            truncated = truncated or len(metadata) >= CANDIDATE_CASES
            rows.extend(metadata)
        except Exception as exc:
            _strategy_failed(diagnostics, "metadata_search", exc)
        if include_paragraphs:
            phase("paragraph")
            try:
                matched, paragraph_total = _paragraph_search(parsed.cleaned_query, effective_filters, CANDIDATE_CASES)
                truncated = truncated or paragraph_total > len(matched)
                rows.extend(matched)
            except Exception as exc:
                _strategy_failed(diagnostics, "paragraph_search", exc)

    if parsed.phrases:
        phase("exact_phrase")
    for phrase_text in parsed.phrases:
        phrase_rows = exact_phrase_search(phrase_text, effective_filters, limit=CANDIDATE_PASSAGES)
        truncated = truncated or len(phrase_rows) >= CANDIDATE_PASSAGES
        rows.extend(phrase_rows)

    if parsed.proximity:
        phase("proximity")
    for left, right, dist, ordered in parsed.proximity:
        near = proximity_search(left, right, dist, ordered, effective_filters, limit=CANDIDATE_PASSAGES)
        truncated = truncated or len(near) >= CANDIDATE_PASSAGES
        rows.extend(near)

    if not rows and query:
        # Safe fallback for short/odd queries that websearch_to_tsquery may not like.
        # Nothing else matched, so resemblance is allowed here: this is where a
        # misspelt name that is not written as "A v. B" is still found.
        phase("fallback")
        try:
            rows.extend(fuzzy_title_search(query, effective_filters, limit=CANDIDATE_CASES))
        except Exception as exc:
            _strategy_failed(diagnostics, "fallback", exc)

    return finish()
